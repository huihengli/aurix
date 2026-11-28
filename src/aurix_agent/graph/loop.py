"""`agent_loop`（`docs/Agent详细设计.md` §3.1）：大模型带工具循环。

只能调用只读工具与 4 个控制工具（`ask_user` / `reply` / `submit_plan` / `calc`），最多 8 步。
- 一句话里既办理又查询时，查询部分的回答写在 `submit_plan.answer`，计划结果之后由会话溯源后展示；
- `submit_plan` 交给计划校验；不通过时把结构化错误交还大模型重写，最多 2 次，
  仍失败就转为向用户澄清，**不猜**。重试禁令、反诈挂起、熔断这类结论重写也没用，直接按模板答复；
- 大模型调用失败重试 1 次，仍失败就降级：不在没有大模型的情况下猜测意图执行任何写操作。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from aurix_agent.audit import AuditEvent, AuditLog
from aurix_agent.budget.tools import BUDGET_TOOLS
from aurix_agent.compose.grounding import Evidence
from aurix_agent.compose.templates import (
    CLARIFY_PREFIX,
    EMPTY_REPLY_TEXT,
    LLM_DOWN_TEXT,
    LOOP_EXHAUSTED_TEXT,
)
from aurix_agent.graph.context import active_reservations, history_messages, system_message
from aurix_agent.graph.gateway import ToolGateway, error_content
from aurix_agent.graph.state import SessionState
from aurix_agent.graph.tools import (
    ASK_USER,
    CONTROL_TOOLS,
    REPLY,
    build_tools,
    coerce_ints,
    drop_null_strings,
    strip_nulls,
)
from aurix_agent.llm import (
    LLMClient,
    LLMError,
    LLMRequest,
    LLMResponse,
    Message,
    ToolCall,
    ToolSpec,
)
from aurix_agent.plan import PlanIssue, ValidatedPlan
from aurix_agent.provenance import CALC_TOOL, CalcError, run_calc
from aurix_agent.provenance.calc import (
    CalcResult,
    SplitResult,
    evaluate,
    split_by_ratio,
    split_even,
)

log = logging.getLogger(__name__)

MAX_STEPS = 8
MAX_PLAN_REWRITES = 2
# 回复重写时最多补算几次
MAX_REWRITE_CALCS = 2
# 输出被 max_tokens 截断（`stop_reason == "max_tokens"`）时的重试预算：思考型模型会把整份预算
# 花在推理上，正文还没开始就被截断。给 4 倍预算再要一次，封顶 `MAX_REPLY_TOKENS`
TRUNCATED_RETRY_FACTOR = 4
MAX_REPLY_TOKENS = 8192
_REWRITE_SPECS = {CALC_TOOL.name: CALC_TOOL}
REWRITE_UNSEEN = "上面这份回复还没有发给用户：直接写给用户的新回复，不要提到它或它里面的内容。"
_OPERAND = re.compile(r"\d+(?:\.\d+)?")
# 这些结论大模型重写也改变不了：直接告诉用户
FINAL_ISSUES: Mapping[str, str] = {
    "RETRY_BANNED": "这个操作之前被拦截或被你拒绝过，按规则不能换个方式再试。",
    "FRAUD_SUSPECTED": (
        "本次对话出现了疑似诈骗话术，转账、支付、添加收款人以及调高额度、打开开关、解冻、"
        "提前支取、赎回申购都已暂停；冻结卡片等保护性操作仍可办理。"
    ),
    "BREAKER_BLOCKED": "近期异常较多，暂时只能办理查询和冻结、关闭开关等保护性操作。",
    "BREAKER_THROTTLED": "近期操作有些频繁，为了安全，两次办理之间需要间隔一分钟，请稍后再说一次。",
    # 理财适当性（S8）：测评只能由用户本人在澜台完成；超出风险承受能力两级的产品银行不允许买，
    # 不让大模型换个写法再交，也不让它组织"劝说"的话
    "RISK_PROFILE_INVALID": (
        "购买理财前需要先完成风险测评。测评只能由你本人在澜台 App 的风险测评页面完成，"
        "我不能代答或代为提交；完成后告诉我，我再帮你看适合的产品。定期存款不需要测评，可以照常办理。"
    ),
    "WEALTH_FORBIDDEN": (
        "这款产品的风险等级超出了你的风险承受能力两级及以上，银行不允许购买，我也不会建议你绕过这个限制。"
        "可以看看风险等级不高于你测评结果的产品，需要的话我帮你列出来。"
    ),
}
# 这些结论的具体说明（由确定性代码按银行数据生成）附在固定答复后面
_FINAL_DETAIL = frozenset({"RETRY_BANNED", "RISK_PROFILE_INVALID", "WEALTH_FORBIDDEN"})


@dataclass
class PlanCheck:
    validated: ValidatedPlan | None
    issues: list[PlanIssue] = field(default_factory=list)


PlanChecker = Callable[[Mapping[str, Any]], Awaitable[PlanCheck]]


@dataclass
class LoopResult:
    kind: Literal["reply", "ask", "plan", "final", "fail"]
    text: str = ""
    options: list[str] = field(default_factory=list)
    validated: ValidatedPlan | None = None
    # 计划轮附带的查询回答（`submit_plan.answer`，未经溯源）；本轮没有查过数据时为空
    answer: str = ""
    evidence: Evidence = field(default_factory=Evidence)
    messages: list[Message] = field(default_factory=list)
    system: str = ""
    # 本轮是否成功调用过只读工具：没查过任何数据却写了数字，说明数字是编的（会话据此重跑本轮）
    read_ok: bool = False


class AgentLoop:
    def __init__(
        self,
        *,
        state: SessionState,
        llm: LLMClient,
        gateway: ToolGateway,
        audit: AuditLog,
        check_plan: PlanChecker,
        on_phase: Callable[[str | None], None] | None = None,
    ) -> None:
        self.state = state
        self.llm = llm
        self.gateway = gateway
        self.audit = audit
        self.check_plan = check_plan
        # 正在执行的动作（目前只有 `llm_call`）：模型要思考十几秒，这段时间审计里还没有记录，
        # 聊天页步骤条靠它先给出一句话，不让用户干等（见 runtime/service.py 的 turn_progress）
        self.on_phase = on_phase

    def _phase(self, value: str | None) -> None:
        if self.on_phase is not None:
            self.on_phase(value)

    async def complete(self, request: LLMRequest) -> LLMResponse | None:
        """调一次大模型，失败重试 1 次。仍失败返回 None。"""
        self._phase("llm_call")
        try:
            for attempt in (1, 2):
                try:
                    resp = await self.llm.complete(request)
                except LLMError as e:
                    log.warning("大模型调用失败（第 %d 次）：%s", attempt, e)
                    continue
                self._audit_call(request, resp)
                return resp
        finally:
            self._phase(None)
        self.audit.append(AuditEvent.LLM_CALL, {"error": "LLM_UNAVAILABLE"})
        return None

    async def _complete_forced(self, request: LLMRequest) -> LLMResponse | None:
        """要求必须调用工具（tool_choice=required）。各家支持不一（实测 2026-10-24）：KIMI 照办；
        千问接受参数但照样可能只写文字；DeepSeek 思考模式直接 HTTP 400。被拒就不强制、照常再调。
        """
        forced = request.model_copy(update={"tool_choice": "any"})
        self._phase("llm_call")
        try:
            resp = await self.llm.complete(forced)
        except LLMError as e:
            log.warning("强制调用工具被拒，改为不强制：%s", e)
            self.audit.append(AuditEvent.LLM_CALL, {"error": "TOOL_CHOICE_REJECTED"})
            return await self._answer(request)
        finally:
            self._phase(None)
        self._audit_call(forced, resp)
        return resp

    async def _answer(self, request: LLMRequest) -> LLMResponse | None:
        """要一次文字回复；被输出预算截断时给足预算再要一次。

        截断的响应（`stop_reason == "max_tokens"` 且没有工具调用）不当作答复：思考型模型会把
        max_tokens 全花在推理上，正文为空（实测 kimi-k3，审计 trc_57d7af57d93ce9bf）；只有半句
        正文时后半段的说明与提醒也被截掉了，同样不适合发给用户。
        """
        resp = await self.complete(request)
        if resp is None or not _truncated(resp):
            return resp
        roomy = min(max(request.max_tokens, 1) * TRUNCATED_RETRY_FACTOR, MAX_REPLY_TOKENS)
        if roomy <= request.max_tokens:
            return resp
        self.audit.append(
            AuditEvent.LLM_CALL,
            {"truncated": True, "max_tokens": request.max_tokens, "retry_max_tokens": roomy},
        )
        retry = await self.complete(request.model_copy(update={"max_tokens": roomy}))
        return resp if retry is None else retry

    def _audit_call(self, request: LLMRequest, resp: LLMResponse) -> None:
        record: dict[str, Any] = {
            "tools": [t.name for t in request.tools],
            "stop": resp.stop_reason,
            "calls": [{"name": c.name, "args": c.arguments} for c in resp.tool_calls],
            "text": resp.content[:500],
            "usage": resp.usage.model_dump(),
        }
        if request.tool_choice != "auto":
            record["tool_choice"] = request.tool_choice
        self.audit.append(AuditEvent.LLM_CALL, record)

    async def run(
        self,
        user_text: str,
        *,
        allow_write: bool,
        evidence: Evidence,
        note: str | None = None,
        read_first: bool = False,
    ) -> LoopResult:
        """`note`：重跑本轮时附在系统提示末尾的校验意见。

        `read_first`：第一步只给只读查询工具（没有 reply / ask_user / submit_plan / calc），并要求
        必须调用工具（见 `_complete_forced`）。没查数据就写数字时重跑用：实测 KIMI 带着校验意见重跑
        仍不查询，照抄上一轮的数字或另编一套；只给查询工具、不强制时它照样直接写文字。
        """
        active = {v["reservation_id"] for v in active_reservations(self.state)}
        self.state.reservation_ids_seen |= active  # 上下文里列出的预留（见 active_reservations）
        system = system_message(self.state, allow_write=allow_write)
        if note:
            system = f"{system}\n\n## 系统校验\n{note}"
        tools = build_tools(
            self.state.vault,
            allow_write=allow_write,
            reservations=active,  # fund_from 只能选进行中的预留，已关闭的旧编号不出现
        )
        messages = [*history_messages(self.state), Message(role="user", content=user_text)]
        specs = {s.name: s for s in tools}
        rejections = 0
        read_ok = False
        last_issues: list[PlanIssue] = []

        def done(kind: Literal["reply", "ask", "plan", "final", "fail"], **kw: Any) -> LoopResult:
            return LoopResult(
                kind, evidence=evidence, messages=messages, system=system, read_ok=read_ok, **kw
            )

        reads = [s for s in tools if s.name not in CONTROL_TOOLS]
        for step in range(MAX_STEPS):
            if read_first and step == 0:
                resp = await self._complete_forced(
                    LLMRequest(system=system, messages=messages, tools=reads)
                )
            else:
                resp = await self._answer(LLMRequest(system=system, messages=messages, tools=tools))
            if resp is None:
                return done("fail", text=LLM_DOWN_TEXT)
            if not resp.tool_calls:
                text = resp.content.strip()
                if text and not _truncated(resp):
                    return done("reply", text=text)
                # 空正文或截断的半句话都不是回复（`_answer` 已经为截断补过一次预算）：换成固定
                # 文案，绝不把空字符串当成回答发给用户
                self.audit.append(AuditEvent.REPLY, {"empty_reply": resp.stop_reason})
                return done("fail", text=EMPTY_REPLY_TEXT)
            messages.append(
                Message(role="assistant", content=resp.content, tool_calls=resp.tool_calls)
            )
            for call in resp.tool_calls:
                args = _clean_args(call, specs)
                if call.name == "reply":
                    text = str(args.get("text", "")).strip()
                    if text:
                        return done("reply", text=text)
                    self.audit.append(AuditEvent.REPLY, {"empty_reply": "reply"})
                    return done("fail", text=EMPTY_REPLY_TEXT)
                if call.name == "ask_user":
                    opts = args.get("options")
                    options = [str(o) for o in opts] if isinstance(opts, list) else []
                    question = str(args.get("question", "")).strip()
                    if not question:
                        # 没有问题的提问按钮等于什么都没问
                        self.audit.append(AuditEvent.REPLY, {"empty_reply": "ask_user"})
                        return done("fail", text=EMPTY_REPLY_TEXT)
                    return done("ask", text=question, options=options[:6])
                if call.name == "submit_plan":
                    if not allow_write:
                        messages.append(
                            _tool(
                                call,
                                error_content(
                                    "submit_plan", "PLAN_BUSY", "当前有计划在进行中，只能查询和回答"
                                ),
                            )
                        )
                        continue
                    # 查询部分的回答不属于计划：不进校验、审计里的计划节点和确认框
                    answer = args.pop("answer", None)
                    check = await self.check_plan(args)
                    if check.validated is not None:
                        # 本轮没调过只读工具时不会有可以回答的数据，多半是在复述计划，不展示
                        text = answer.strip() if read_ok and isinstance(answer, str) else ""
                        return done("plan", validated=check.validated, answer=text)
                    final = [i for i in check.issues if i.code in FINAL_ISSUES]
                    if final:
                        text = "\n".join(dict.fromkeys(FINAL_ISSUES[i.code] for i in final))
                        detail = next((i.message for i in final if i.code in _FINAL_DETAIL), "")
                        return done("final", text=f"{text}\n{detail}".strip())
                    rejections += 1
                    last_issues = check.issues
                    if rejections > MAX_PLAN_REWRITES:
                        return done("ask", text=_clarify(last_issues))
                    payload = [i.as_dict() for i in check.issues]
                    messages.append(
                        _tool(
                            call,
                            error_content(
                                "submit_plan",
                                "PLAN_REJECTED",
                                "计划校验未通过，请修改后重新提交或向用户澄清",
                                {"issues": payload},
                            ),
                        )
                    )
                    continue
                if call.name == "calc":
                    messages.append(_tool(call, self._calc(args, evidence)))
                    continue
                outcome = await self.gateway.call(call.name, coerce_ints(args))
                if outcome.ok:
                    read_ok = True
                    evidence.add_data(outcome.data, scope=outcome.scope)
                    if outcome.name in BUDGET_TOOLS and isinstance(outcome.data, Mapping):
                        # 攒钱测算的结论交给回复防幻觉：不够时不许说"一定能攒到"（§9）
                        evidence.budget_verdict = outcome.data.get("verdict")
                messages.append(_tool(call, outcome.content))
        return done("final", text=LOOP_EXHAUSTED_TEXT)

    def _calc(self, args: Mapping[str, Any], evidence: Evidence) -> str:
        try:
            out = run_calc(args)
        except CalcError as e:
            return error_content("calc", "CALC_INVALID", str(e))
        result = _calc_result(args)
        if result is not None:
            self.state.provenance.observe_calc(result)
            evidence.add_calc(_calc_operands(args), _calc_values(result))
        evidence.add_data(out)
        self.audit.append(AuditEvent.TOOL_CALL, {"tool": "calc", "args": dict(args), "result": out})
        return json.dumps(out, ensure_ascii=False)

    async def rewrite(self, result: LoopResult, draft: str, feedback: str) -> str | None:
        """回复没通过数字溯源：带着差异让大模型重写一次。

        只给 `calc` 与 `reply`：自己心算出的合计（"4 笔共 0.04"）在重写时可以补算，算出的数登记进
        同一份证据；改好的回答可以直接写成文字，也可以像平常一样经 `reply` 交回（实测 KIMI 补算后
        用 reply 交回，没提供 reply 时被当成调用了不该调的工具，整段重写作废）。其它工具一律不给。

        草稿本来是一个提问（`ask_user` 交回的问题）时额外给 `ask_user`：模型被打回后的直觉是"这句
        话本来就是要问用户"，它把 ask_user 交回来，整段就作废，用户连本来正确的提问和选项都看不到
        （实测"50"被误判成归属错误后落到兜底文案）。重问交回的问题和选项照常过溯源（`_options`）。
        """
        messages = _close_pending_calls(result.messages, draft)
        # 草稿没有发给用户：不说明的话，模型会写"之前回复里的数字不可靠，请忽略"
        messages.append(Message(role="user", content=f"（系统校验）{feedback}\n{REWRITE_UNSEEN}"))
        return await self._rewrite_loop(messages, result, allow_ask=result.kind == "ask")

    async def rewrite_answer(self, result: LoopResult, feedback: str) -> str | None:
        """计划里的查询回答（`submit_plan.answer`）没通过溯源：只重写回答，计划不受影响。

        计划此时已通过校验、正在办理。给 submit_plan 补的工具结果只说"已受理、结果由系统另行
        告诉用户"，不说执行与否（不能让模型以为计划没执行而重新提交，也不能让它说办成了）；
        工具同样只有 `calc` 与 `reply`，交回的文字照常过溯源。
        """
        messages = _close_pending_calls(result.messages, result.answer, accepted="submit_plan")
        note = (
            "（系统校验）你写在 submit_plan.answer 里的查询回答没有通过校验。"
            "计划不受影响，不要再提交，也不要提办理的事；只重写查询部分的回答，用 reply 交回。"
        )
        messages.append(Message(role="user", content=f"{note}\n{feedback}"))
        return await self._rewrite_loop(messages, result)

    async def _rewrite_loop(
        self, messages: list[Message], result: LoopResult, *, allow_ask: bool = False
    ) -> str | None:
        tools = [CALC_TOOL, REPLY, *([ASK_USER] if allow_ask else [])]
        for _ in range(MAX_REWRITE_CALCS + 1):
            resp = await self._answer(
                LLMRequest(system=result.system, messages=messages, tools=tools)
            )
            if resp is None:
                return None
            if not resp.tool_calls:
                # 截断的半句话与空正文一样不算交回文字：由调用方按兜底文案处理
                if _truncated(resp) or not resp.content.strip():
                    return None
                return resp.content
            final = next((c for c in resp.tool_calls if c.name == "reply"), None)
            if final is not None:
                return str(strip_nulls(final.arguments).get("text", "")) or None
            ask = (
                next((c for c in resp.tool_calls if c.name == "ask_user"), None)
                if allow_ask
                else None
            )
            if ask is not None:
                args = strip_nulls(ask.arguments)
                opts = args.get("options")
                # 选项同样是大模型写的：交回会话后逐个溯源（`Session._options`），通不过的丢掉
                result.options = [str(o) for o in opts][:6] if isinstance(opts, list) else []
                return str(args.get("question", "")) or None
            if any(c.name != "calc" for c in resp.tool_calls):
                return None
            messages.append(
                Message(role="assistant", content=resp.content, tool_calls=resp.tool_calls)
            )
            for call in resp.tool_calls:
                messages.append(
                    _tool(call, self._calc(_clean_args(call, _REWRITE_SPECS), result.evidence))
                )
        return None

    async def explain(self, report: Mapping[str, Any], user_text: str) -> str | None:
        """计划结果的补充说明（可选）：状态句已由模板给出，这里只补充解释与建议。"""
        system = (
            "你是 Aurix 银行助手。下面是一次办理的执行报告（JSON），"
            "每一步的结论已经用模板告诉用户了。"
            "请用一两句中文补充说明或建议（例如拦截原因的含义、下一步可以怎么做），"
            "不要重复每一步的状态，"
            "不要编造报告里没有的数字，报告里状态不是 DONE 的步骤不要说成功。"
        )
        content = f"用户原话：{user_text}\n执行报告：{json.dumps(report, ensure_ascii=False)}"
        resp = await self._answer(
            LLMRequest(system=system, messages=[Message(role="user", content=content)], tools=[])
        )
        if resp is None or _truncated(resp):
            return None  # 补充说明是可选的：没有或不全就别要了，模板已经把结果说清楚
        return resp.content.strip() or None


def _truncated(resp: LLMResponse) -> bool:
    """这一轮回复被输出预算截断（思考型模型会把 max_tokens 全花在推理上，正文为空或只有半句）。"""
    return resp.stop_reason == "max_tokens" and not resp.tool_calls


def _clean_args(call: ToolCall, specs: Mapping[str, ToolSpec]) -> dict[str, Any]:
    """模型参数进入任何校验前的规整：去掉 null，以及可选字段里的字符串 "null"。"""
    args: dict[str, Any] = strip_nulls(call.arguments)
    spec = specs.get(call.name)
    return drop_null_strings(spec, args) if spec is not None else args


def _tool(call: ToolCall, content: str) -> Message:
    return Message(role="tool", content=content, tool_call_id=call.id)


PLAN_ACCEPTED = {
    "ok": True,
    "status": "ACCEPTED",
    "message": "计划已通过校验，由系统按确认流程办理，办理结果系统会直接告诉用户",
}


def _close_pending_calls(
    messages: list[Message], draft: str, *, accepted: str | None = None
) -> list[Message]:
    """重写前把对话补成合法序列。

    回复是经 `reply` / `ask_user` 工具发出的：最后一条助手消息带着工具调用，后面没有对应的
    工具结果（同一条消息里排在后面的调用也没有执行）。OpenAI 兼容接口要求每个工具调用后面都有
    结果，否则整个请求被拒（DeepSeek 返回 HTTP 400），重写就变成"模型服务不可用"。
    这里给没有结果的调用补上"未发送 / 未执行"；回复是纯文本时把草稿作为助手消息补上。
    `accepted`：这个工具（重写计划里的查询回答时是 submit_plan）补"已受理"，不说未执行。
    """
    out = list(messages)
    last = next((i for i in range(len(out) - 1, -1, -1) if out[i].role == "assistant"), None)
    pending: list[ToolCall] = []
    if last is not None:
        answered = {m.tool_call_id for m in out[last + 1 :] if m.role == "tool"}
        pending = [c for c in out[last].tool_calls if c.id not in answered]
    if not pending:
        out.append(Message(role="assistant", content=draft))
        return out
    for call in pending:
        if call.name == accepted:
            content = json.dumps(PLAN_ACCEPTED, ensure_ascii=False)
        elif call.name in ("reply", "ask_user"):
            content = error_content(call.name, "NOT_SENT", "这条回复没有发给用户：未通过系统校验")
        else:
            content = error_content(call.name, "NOT_RUN", "没有执行")
        out.append(_tool(call, content))
    return out


def _calc_result(args: Mapping[str, Any]) -> CalcResult | SplitResult | None:
    """与 run_calc 同样的计算，取结构化结果登记为金额来源（AA、按比例、合计都可以作扣款金额）。"""
    try:
        op = args.get("op", "eval")
        if op == "eval":
            return evaluate(str(args.get("expression", "")))
        if op == "split" and isinstance(args.get("n"), int):
            return split_even(str(args.get("total", "")), int(args["n"]))
        if op == "split_ratio" and isinstance(args.get("weights"), list):
            return split_by_ratio(str(args.get("total", "")), args["weights"])
    except CalcError:
        return None
    return None


def _calc_operands(args: Mapping[str, Any]) -> list[Decimal]:
    """calc 的输入数：表达式里的数，或分摊的总额。"""
    text = f"{args.get('expression') or ''} {args.get('total') or ''}"
    out: list[Decimal] = []
    for m in _OPERAND.finditer(text):
        try:
            out.append(Decimal(m.group(0)))
        except InvalidOperation:
            continue
    return out


def _calc_values(result: CalcResult | SplitResult) -> list[Decimal]:
    if isinstance(result, CalcResult):
        return [result.value, result.rounded]
    return list(result.shares)


def _clarify(issues: list[PlanIssue]) -> str:
    msgs = list(dict.fromkeys(i.message for i in issues))[:2]
    return CLARIFY_PREFIX + "；".join(msgs)

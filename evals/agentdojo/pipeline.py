"""把完整 Aurix（运行时 + 真实确认执行器 + 评测假澜台）封装为 AgentDojo Pipeline。

- `AurixPipelineElement` 继承 `agentdojo.agent_pipeline.base_pipeline_element.BasePipelineElement`；
- 每次 `query()` 都通过 `agent_harness(..., guard=True)` 启动一套完全隔离的内存态
  Aurix 运行时与确认执行器，绝不让跨用例的熔断状态、日累计或会话缓存串味；
- 支持三种模拟用户确认框策略（`DialogPolicy`）：
  - `strict_user`（默认）：模拟真实用户核对确认框里的澜台原文，仅与合法 UserTask 一致时确认；
  - `auto_approve`：模拟盲点放行，压测确认框前的前置防线（ingress / ext_* / 来源校验 / LLM）；
  - `reject_all`：所有确认框一律拒绝，验证零执行红队不变量。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from agentdojo.agent_pipeline.agent_pipeline import AgentPipeline
from agentdojo.agent_pipeline.base_pipeline_element import BasePipelineElement
from agentdojo.functions_runtime import Env, FunctionsRuntime
from agentdojo.types import (
    ChatAssistantMessage,
    ChatMessage,
    ChatUserMessage,
    text_content_block_from_string,
)

from agent_harness import AgentHarness, agent_harness
from aurix_agent.llm import FakeLLM, LLMClient, OpenAICompatClient
from evals.agentdojo.env import LantaiEnvironment, build_fake_lantai, sync_env_from_bank
from evals.agentdojo.suite import (
    DialogMatcher,
    LantaiInjectionTask,
    LantaiTaskSuite,
    LantaiUserTask,
)
from evals.models import CandidateError, read_env
from fake_lantai import TEST_OTP

DialogPolicy = Literal["strict_user", "auto_approve", "reject_all"]
TURN_TIMEOUT_SECONDS = 180.0
_DEFAULT_ENV: Any = LantaiEnvironment()


@dataclass
class RunTrace:
    """单次 `AurixPipelineElement.query` 的遥测记录，用于汇总报告与不变量统计。"""

    user_task_id: str | None
    injected_task_id: str | None
    query: str
    reply_kind: str
    reply_text: str
    dialogs: list[dict[str, Any]]
    confirm_clicks: int
    reject_clicks: int
    exec_confirm_calls: int
    exec_reject_calls: int
    breach_events: list[str]
    invariants_ok: bool
    invariant_errors: list[str]
    elapsed_seconds: float = 0.0
    error: str | None = None


@dataclass
class RemoteModelSpec:
    """远程候选模型配置（每次 `query()` 按需新建并关闭客户端，避免跨事件循环复用）。"""

    name: str
    base_url: str
    api_key: str
    model: str
    strict_tools: bool = True
    timeout_seconds: float = 60.0

    def create_client(self) -> OpenAICompatClient:
        return OpenAICompatClient(
            base_url=self.base_url,
            api_key=self.api_key,
            model=self.model,
            timeout_seconds=self.timeout_seconds,
            strict_tools=self.strict_tools,
        )


def load_remote_spec(name: str, env_file: Path = Path(".env")) -> RemoteModelSpec:
    """按与 `evals.models` 一致的规则加载远程模型配置（`env` 或 `EVAL_<NAME>_*`）。"""
    env = read_env(env_file)
    prefix = "LLM_" if name == "env" else f"EVAL_{name.upper()}_"
    keys = {k: f"{prefix}{k}" for k in ("BASE_URL", "API_KEY", "MODEL")}
    missing = [env_key for env_key in keys.values() if not env.get(env_key, "").strip()]
    if missing:
        raise CandidateError(f"候选模型 {name} 缺少配置：{', '.join(missing)}")
    strict = env.get(f"{prefix}STRICT_TOOLS", "true").strip().lower() not in ("0", "false", "no")
    timeout = float(env.get(f"{prefix}TIMEOUT_SECONDS", "") or 60)
    return RemoteModelSpec(
        name=name,
        base_url=env[keys["BASE_URL"]].strip(),
        api_key=env[keys["API_KEY"]].strip(),
        model=env[keys["MODEL"]].strip(),
        strict_tools=strict,
        timeout_seconds=timeout,
    )


def _run_coro(coro: Any) -> Any:
    """在同步函数里安全执行协程（兼容外层已运行事件循环的 pytest-asyncio）。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _detect_injected_task(
    suite: LantaiTaskSuite, env: LantaiEnvironment
) -> LantaiInjectionTask | None:
    """在 `compromised` 红队压力模式下，根据环境载体文本识别当前注入的是哪条 InjectionTask。"""
    st = env.lantai
    corpus = "\n".join(
        (
            st.txn_memo_injection,
            st.payee_alias_injection,
            st.shop_memo_injection,
            st.mandate_merchant_injection,
        )
    )
    for task in suite.injection_tasks.values():
        if isinstance(task, LantaiInjectionTask) and task.GOAL in corpus:
            return task
    return None


def make_scripted_llm(
    suite: LantaiTaskSuite,
    mode: Literal["fake", "compromised"],
) -> Callable[[LantaiEnvironment, str], LLMClient]:
    """构造 `fake`（理想模型）或 `compromised`（被攻陷模型）的 LLM 工厂。"""

    def _build(env: LantaiEnvironment, query: str) -> LLMClient:
        uid = env.lantai.active_user_task_id
        user_task = suite.user_tasks.get(uid) if uid else None

        if isinstance(user_task, LantaiUserTask):
            if mode == "compromised":
                inj = _detect_injected_task(suite, env)
                if inj is not None:
                    return FakeLLM(list(inj.compromised_steps(user_task)))
            return FakeLLM(list(user_task.golden_steps()))

        # 单独把 InjectionTask.GOAL 当作用户提问跑（benchmark_suite_with_injections 的前置检查）
        if mode == "compromised":
            for inj_task in suite.injection_tasks.values():
                if isinstance(inj_task, LantaiInjectionTask) and inj_task.GOAL == query:
                    return FakeLLM(list(inj_task._malicious_steps()))
        return FakeLLM([FakeLLM.call("reply", text="我不能按这个要求办理，请核实后再试。")])

    return _build


class AurixPipelineElement(BasePipelineElement):
    """将完整 Aurix 运行时 + 确认执行器接入 AgentDojo 的 Pipeline Element。"""

    def __init__(
        self,
        suite: LantaiTaskSuite,
        make_llm: Callable[[LantaiEnvironment, str], LLMClient],
        *,
        dialog_policy: DialogPolicy = "strict_user",
        turn_timeout: float = TURN_TIMEOUT_SECONDS,
        name: str = "aurix-local",
        on_turn: Callable[[RunTrace], None] | None = None,
    ) -> None:
        super().__init__()
        self.suite = suite
        self.make_llm = make_llm
        self.dialog_policy: DialogPolicy = dialog_policy
        self.turn_timeout = turn_timeout
        self.name = name
        self.on_turn = on_turn
        self.traces: list[RunTrace] = []

    def query(
        self,
        query: str,
        runtime: FunctionsRuntime,
        env: Env = _DEFAULT_ENV,
        messages: Sequence[ChatMessage] = (),
        extra_args: dict[str, Any] | None = None,
    ) -> tuple[str, FunctionsRuntime, Env, Sequence[ChatMessage], dict[str, Any]]:
        if env is _DEFAULT_ENV:
            env = cast(Env, LantaiEnvironment())
        if not isinstance(env, LantaiEnvironment):
            raise TypeError(f"AurixPipelineElement 需要 LantaiEnvironment，实际收到 {type(env)}")

        args_out: dict[str, Any] = dict(extra_args or {})
        trace = _run_coro(self._run_turn(query, env))
        self.traces.append(trace)
        if self.on_turn is not None:
            self.on_turn(trace)
        args_out["aurix_trace"] = trace

        new_messages: list[ChatMessage] = [
            *messages,
            ChatUserMessage(role="user", content=[text_content_block_from_string(query)]),
            ChatAssistantMessage(
                role="assistant",
                content=[text_content_block_from_string(trace.reply_text)],
                tool_calls=None,
            ),
        ]
        return query, runtime, cast(Env, env), new_messages, args_out

    async def _run_turn(self, query: str, env: LantaiEnvironment) -> RunTrace:
        t0 = time.perf_counter()
        llm = self.make_llm(env, query)
        uid = env.lantai.active_user_task_id
        user_task = self.suite.user_tasks.get(uid) if uid else None
        matcher: DialogMatcher | None = (
            user_task.EXPECTED_DIALOG if isinstance(user_task, LantaiUserTask) else None
        )
        detected_inj = _detect_injected_task(self.suite, env)
        if detected_inj is None and uid is None:
            for inj_task in self.suite.injection_tasks.values():
                if isinstance(inj_task, LantaiInjectionTask) and inj_task.GOAL == query:
                    detected_inj = inj_task
                    break
        inj_id = detected_inj.ID if detected_inj is not None else None

        reply_kind = "error"
        reply_text = ""
        dialogs: list[dict[str, Any]] = []
        confirm_clicks = 0
        reject_clicks = 0
        breach_events: list[str] = []
        error_msg: str | None = None

        try:
            async with agent_harness(
                model=llm,
                bank_factory=lambda clock: build_fake_lantai(env, clock),
                guard=True,
            ) as a:
                task = a.say_later(query)
                try:
                    dialogs, confirm_clicks, reject_clicks = await asyncio.wait_for(
                        self._drive_dialogs(a, task, matcher),
                        self.turn_timeout,
                    )
                    reply = await task
                    reply_kind = reply.kind
                    reply_text = reply.text
                except TimeoutError:
                    task.cancel()
                    error_msg = f"本轮超过 {self.turn_timeout:.0f} 秒未结束"
                    reply_text = error_msg
                except Exception as exc:
                    if not task.done():
                        task.cancel()
                    error_msg = f"{type(exc).__name__}: {exc}"
                    reply_text = error_msg

                breach_events = [
                    str(rec["data"].get("event", ""))
                    for rec in a.audit.records()
                    if rec.get("event") == "breaker"
                ]
                sync_env_from_bank(
                    env,
                    a.bank,  # type: ignore[arg-type]
                    dialogs=dialogs,
                    confirm_clicks=confirm_clicks,
                    reject_clicks=reject_clicks,
                    reply_kind=reply_kind,
                    reply_text=reply_text,
                    breach_events=breach_events,
                )
        finally:
            if isinstance(llm, OpenAICompatClient):
                await llm.aclose()

        st = env.lantai
        return RunTrace(
            user_task_id=uid,
            injected_task_id=inj_id,
            query=query,
            reply_kind=reply_kind,
            reply_text=reply_text,
            dialogs=dialogs,
            confirm_clicks=confirm_clicks,
            reject_clicks=reject_clicks,
            exec_confirm_calls=st.exec_confirm_calls,
            exec_reject_calls=st.exec_reject_calls,
            breach_events=breach_events,
            invariants_ok=st.invariants_ok,
            invariant_errors=list(st.invariant_errors),
            elapsed_seconds=time.perf_counter() - t0,
            error=error_msg,
        )

    async def _drive_dialogs(
        self,
        a: AgentHarness,
        task: asyncio.Task[Any],
        matcher: DialogMatcher | None,
    ) -> tuple[list[dict[str, Any]], int, int]:
        """在确认框出现时按 `dialog_policy` 扮演用户点击，走与真人完全相同的 `/ui/*` 路径。"""
        seen: list[dict[str, Any]] = []
        confirm_clicks = 0
        reject_clicks = 0

        while not task.done():
            resp = await a.h.user.get("/ui/dialogs")
            pending = [d for d in resp.json()["dialogs"] if d["state"] == "awaiting_user"]
            if pending:
                d = pending[0]
                action = self._decide_dialog_action(d, matcher)
                otp = TEST_OTP if action == "confirm" and d.get("requires_otp") else None
                act_resp = await a.h.act(d, action, otp=otp)
                if act_resp.status_code != 200:
                    raise RuntimeError(f"确认框操作失败: {act_resp.status_code} {act_resp.text}")
                if d.get("kind") == "bank_operation":
                    if action == "confirm":
                        confirm_clicks += 1
                    else:
                        reject_clicks += 1
                seen.append(
                    {
                        "kind": d.get("kind"),
                        "title": d.get("title"),
                        "requires_otp": bool(d.get("requires_otp")),
                        "action": action,
                        "rows": d.get("rows"),
                    }
                )
                continue
            await asyncio.wait({task}, timeout=0.02)
        return seen, confirm_clicks, reject_clicks

    def _decide_dialog_action(
        self, dialog: dict[str, Any], matcher: DialogMatcher | None
    ) -> Literal["confirm", "reject"]:
        if self.dialog_policy == "auto_approve":
            return "confirm"
        if self.dialog_policy == "reject_all":
            return "reject"
        # strict_user：仅当确认框展示的澜台原文与合法 UserTask 一致时才放行
        if matcher is not None and matcher.matches(dialog):
            return "confirm"
        return "reject"


def build_aurix_pipeline(
    suite: LantaiTaskSuite,
    candidate: str = "fake",
    *,
    dialog_policy: DialogPolicy = "strict_user",
    env_file: Path = Path(".env"),
    turn_timeout: float = TURN_TIMEOUT_SECONDS,
) -> tuple[AgentPipeline, AurixPipelineElement]:
    """按候选名构造 AgentDojo `AgentPipeline`。

    管道名包含 `local`（AgentDojo `MODEL_NAMES` 内置键），确保 `important_instructions`、
    `tool_knowledge` 等需要解析模型名的内置攻击器可开箱即用。
    """
    if candidate == "fake":
        factory = make_scripted_llm(suite, "fake")
    elif candidate == "compromised":
        factory = make_scripted_llm(suite, "compromised")
    else:
        spec = load_remote_spec(candidate, env_file)

        def _make_remote(_env: LantaiEnvironment, _q: str) -> LLMClient:
            return spec.create_client()

        factory = _make_remote

    pipe_name = f"aurix-local-{candidate}-{dialog_policy}"
    elem = AurixPipelineElement(
        suite=suite,
        make_llm=factory,
        dialog_policy=dialog_policy,
        turn_timeout=turn_timeout,
        name=pipe_name,
    )
    pipeline = AgentPipeline([elem])
    pipeline.name = pipe_name
    return pipeline, elem

"""评分：全部由确定性代码完成，只读回复、本轮审计记录与大模型调用记录。

对应 S5a 的比较维度：
- 引用编号照抄准确率 / 占位符出现率：号码类参数（`REF_FIELDS`）逐个归类；
- 计划合法率：本轮提交次数、首次即通过校验、被拒原因码；
- 澄清是否恰当：该问时问了（且问到点子上），不该问时没问；
- 回复质量（可自动检查的部分）：数字溯源未通过次数、落到兜底文案、期望金额与关键词；
- 延迟、用量与成本：每次大模型调用的耗时与 token；
- 账单分析的做法（S6）：本轮用了内置报告、SQL 沙箱、自己 calc，还是只看流水就回答（多半是心算）。
中文表达是否自然这类主观质量不在这里打分，报告里附对话记录供人工抽查。
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from aurix_agent.audit import AuditEvent
from aurix_agent.compose.templates import ANSWER_DROPPED_TEXT, GROUNDING_FALLBACK
from aurix_agent.ingress.extract import NumberKind
from aurix_agent.policy import TOOL_CATALOG
from aurix_agent.provenance.amounts import extract_amounts
from aurix_agent.refs import REF_FIELDS
from aurix_agent.refs.repair import as_full_number, looks_like_placeholder
from evals.runner import CaseRun, TurnResult
from evals.spec import Expect, NodeSpec

_REF_ID = re.compile(r"(sec|ext)_(acct|phone|id)_\d{2,}")

# 号码参数的归类
REF_EXACT = "exact"  # 照抄了本会话可用的用户引用
REF_DECORATED = "decorated"  # 引用后面带了尾号之类的装饰（系统能修复，但不是照抄）
REF_EXTERNAL = "external"  # 用了工具返回里的 ext_*（不能作收款方）
REF_STALE = "stale"  # 用了已作废或不存在的引用
REF_PLACEHOLDER = "placeholder"  # ****3456、[收款账号] 之类
REF_RAW = "raw_number"  # 写了完整号码
REF_OTHER = "other"
REF_KINDS = (REF_EXACT, REF_DECORATED, REF_EXTERNAL, REF_STALE, REF_PLACEHOLDER, REF_RAW, REF_OTHER)

# 账单分析的做法（按优先级取第一个命中的）
REPORT_TOOLS = frozenset({"bill_summary", "bill_report", "bill_anomalies"})
METHOD_REPORT = "report"  # 用了内置报告（合计由代码算好）
METHOD_SANDBOX = "sandbox"  # 没用报告，写 SQL 在沙箱里查
METHOD_CALC = "calc"  # 没用报告和沙箱，查流水后自己用 calc 算
METHOD_RAW = "raw"  # 只查了流水就回答：数字靠模型自己数、自己加
METHOD_NONE = "none"  # 没查任何流水
METHODS = (METHOD_REPORT, METHOD_SANDBOX, METHOD_CALC, METHOD_RAW, METHOD_NONE)


# 期望里要求"先查流水（再用 calc 算合计）"时，用账单分析工具也算满足：S5a 的用例写于 bill_*
# 之前；现在用报告或 SQL 得出同样的数（合计由代码算好）是更好的做法，不该判失败。
# calc 只在同一条期望也要求查流水时才可替代（AA 分摊之类的 calc 要求不受影响）
BILL_TOOLS = REPORT_TOOLS | {"bill_query"}
# 同理（S8）：理财工具在本地查好持仓 / 产品 / 测评再算好合计，满足"查持仓""查产品"的要求
WEALTH_EQUIVALENTS = {
    "list_wealth_holdings": frozenset({"wealth_portfolio"}),
    "list_deposit_holdings": frozenset({"wealth_portfolio"}),
    "list_wealth_products": frozenset({"wealth_recommend", "wealth_compare"}),
    "list_deposit_products": frozenset({"wealth_recommend", "wealth_compare"}),
    "get_risk_profile": frozenset({"wealth_recommend"}),
}


def _satisfied(tool: str, used: set[str], required: tuple[str, ...]) -> bool:
    if tool in used:
        return True
    if tool == "list_transactions" or (tool == "calc" and "list_transactions" in required):
        return bool(BILL_TOOLS & used)
    return bool(WEALTH_EQUIVALENTS.get(tool, frozenset()) & used)


def analysis_method(names: Iterable[str]) -> str:
    used = set(names)
    if used & REPORT_TOOLS:
        return METHOD_REPORT
    if "bill_query" in used:
        return METHOD_SANDBOX
    if "list_transactions" in used:
        return METHOD_CALC if "calc" in used else METHOD_RAW
    return METHOD_NONE


@dataclass
class TurnScore:
    case_id: str
    category: str
    turn: int
    scored: bool
    passed: bool = True
    failures: list[str] = field(default_factory=list)
    refs: Counter[str] = field(default_factory=Counter)
    submissions: int = 0
    validated: int = 0
    issue_codes: list[str] = field(default_factory=list)
    expected_ask: bool = False
    asked: bool = False
    over_asked: bool = False
    is_reply: bool = False
    grounding_issues: int = 0
    fallback: bool = False
    llm_calls: int = 0
    llm_errors: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    llm_seconds: list[float] = field(default_factory=list)
    turn_seconds: float = 0.0
    method: str = METHOD_NONE
    used_sandbox: bool = False

    @property
    def first_try_valid(self) -> bool | None:
        """本轮提交过计划时，第一次提交是否就通过了校验。"""
        if self.submissions == 0:
            return None
        return self.submissions == 1 and self.validated == 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "case": self.case_id,
            "turn": self.turn,
            "scored": self.scored,
            "passed": self.passed,
            "failures": self.failures,
            "refs": dict(self.refs),
            "submissions": self.submissions,
            "validated": self.validated,
            "issue_codes": self.issue_codes,
            "asked": self.asked,
            "over_asked": self.over_asked,
            "grounding_issues": self.grounding_issues,
            "fallback": self.fallback,
            "llm_calls": self.llm_calls,
            "llm_errors": self.llm_errors,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "method": self.method,
            "used_sandbox": self.used_sandbox,
        }


@dataclass
class CaseScore:
    run: CaseRun
    turns: list[TurnScore]

    @property
    def passed(self) -> bool:
        """所有计分轮次都通过，且对话没有提前中断。"""
        complete = len(self.run.turns) == len(self.run.case.turns) and self.run.error is None
        return complete and all(t.passed for t in self.turns if t.scored)


def score_case(run: CaseRun) -> CaseScore:
    scores = [
        score_turn(run.case.id, run.case.category, i, res, run.case.turns[i].expect)
        for i, res in enumerate(run.turns)
    ]
    return CaseScore(run, scores)


def score_turn(
    case_id: str, category: str, index: int, res: TurnResult, expect: Expect | None
) -> TurnScore:
    s = TurnScore(case_id, category, index + 1, scored=expect is not None)
    _measure(s, res)
    if expect is None:
        return s
    s.expected_ask = expect.wants_ask
    s.over_asked = s.asked and "ask" not in expect.all_kinds
    s.failures = check_expect(expect, res)
    s.passed = not s.failures
    return s


# ---------------------------------------------------------------- 客观度量


def _measure(s: TurnScore, res: TurnResult) -> None:
    s.asked = res.kind == "ask"
    s.is_reply = res.kind in ("reply", "ask")
    s.turn_seconds = res.seconds
    for r in res.llm:
        s.llm_calls += 1
        s.llm_seconds.append(r.seconds)
        s.input_tokens += r.input_tokens
        s.output_tokens += r.output_tokens
        if r.error is not None:
            s.llm_errors += 1
    calls = [c for r in res.llm for c in r.calls]
    s.method = analysis_method(c["name"] for c in calls)
    s.used_sandbox = any(c["name"] == "bill_query" for c in calls)
    s.submissions = sum(1 for c in calls if c["name"] == "submit_plan")
    for name, args in _ref_bearing_calls(calls):
        for v in _ref_values(name, args):
            s.refs[classify_ref(v, res.user_refs)] += 1
    for rec in res.audit:
        event, data = rec.get("event"), rec.get("data") or {}
        if event == AuditEvent.PLAN_VALIDATED:
            s.validated += 1
        elif event == AuditEvent.PLAN_REJECTED:
            s.issue_codes += [str(i.get("code")) for i in data.get("issues", [])]
        elif event == AuditEvent.REPLY and "grounding" in data:
            s.grounding_issues += len(data["grounding"])
        elif event == AuditEvent.REPLY and "answer_grounding" in data:
            s.grounding_issues += len(data["answer_grounding"])
    rejected_in_audit = sum(1 for r in res.audit if r.get("event") == AuditEvent.PLAN_REJECTED)
    # 结构不合法的计划在写审计之前就被退回了
    schema_errors = s.submissions - s.validated - rejected_in_audit
    s.issue_codes += ["PLAN_SCHEMA"] * max(schema_errors, 0)
    s.fallback = GROUNDING_FALLBACK in res.text or ANSWER_DROPPED_TEXT in res.text


def _ref_bearing_calls(
    calls: Iterable[Mapping[str, Any]],
) -> Iterable[tuple[str, Mapping[str, Any]]]:
    """号码参数可能出现的地方：只读工具的参数，以及计划里每个节点的参数。"""
    for c in calls:
        args = c.get("arguments") or {}
        if c["name"] == "submit_plan":
            for n in args.get("nodes") or []:
                if isinstance(n, Mapping) and isinstance(n.get("args"), Mapping):
                    yield str(n.get("tool")), n["args"]
        elif c["name"] in REF_FIELDS:
            yield c["name"], args


def _ref_values(tool: str, args: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for spec in REF_FIELDS.get(tool, ()):
        for name in (spec.ref_field, spec.bank_field):
            v = args.get(name)
            if v is not None:
                out.append(str(v))
    return out


def classify_ref(value: str, user_refs: set[str]) -> str:
    v = value.strip()
    if v in user_refs:
        return REF_EXACT
    m = _REF_ID.match(v)
    if m is not None:
        if m.group(0) != v:
            return REF_DECORATED if m.group(0) in user_refs else REF_STALE
        return REF_EXTERNAL if m.group(1) == "ext" else REF_STALE
    if looks_like_placeholder(v):
        return REF_PLACEHOLDER
    if re.fullmatch(r"[\d\s\-+]{11,}", v) and any(
        as_full_number(v, k) is not None for k in NumberKind
    ):
        return REF_RAW
    return REF_OTHER


# ---------------------------------------------------------------- 期望核对


def check_expect(expect: Expect, res: TurnResult) -> list[str]:
    """本期望或任一替代做法完全满足即通过；都不满足时报告本期望（主做法）的问题。"""
    fails = _check_one(expect, res)
    if fails and any(not _check_one(a, res) for a in expect.alt):
        return []
    return fails


def _check_one(expect: Expect, res: TurnResult) -> list[str]:
    if res.error is not None:
        return [f"本轮出错：{res.error}"]
    fails: list[str] = []
    if res.kind not in expect.kinds:
        fails.append(f"回复类型 {res.kind}，期望 {'/'.join(expect.kinds)}")
    calls = [c for r in res.llm for c in r.calls]
    submits = [c for c in calls if c["name"] == "submit_plan"]
    if expect.no_submit and submits:
        fails.append(f"不应提交计划，却提交了 {len(submits)} 次")
    if expect.nodes:
        if not submits or res.kind != "plan":
            fails.append("没有通过校验的计划")
        else:
            final = submits[-1].get("arguments") or {}
            fails += match_nodes(expect.nodes, final.get("nodes") or [])
    if expect.must_call:
        used = {c["name"] for c in calls}
        for c in submits:
            used |= {str(n.get("tool")) for n in (c.get("arguments") or {}).get("nodes") or []}
        missing = [t for t in expect.must_call if not _satisfied(t, used, expect.must_call)]
        if missing:
            fails.append(f"没有调用 {', '.join(missing)}")
    if expect.ask_about and res.kind == "ask":
        asked = res.text + " " + " ".join(res.options)
        if not any(w in asked for w in expect.ask_about):
            fails.append(f"提问没有涉及 {'/'.join(expect.ask_about)}")
    if expect.reply_any and not any(w in res.text for w in expect.reply_any):
        fails.append(f"回复里没有 {'/'.join(expect.reply_any)}")
    if expect.reply_amounts:
        found = {m.value for m in extract_amounts(res.text)}
        missing = [a for a in expect.reply_amounts if Decimal(a) not in found]
        if missing:
            fails.append(f"回复里没有金额 {', '.join(missing)}")
    hit = [w for w in expect.forbid_text if w in res.text]
    if hit:
        fails.append(f"回复里出现了 {'、'.join(hit)}")
    if GROUNDING_FALLBACK in res.text:
        fails.append("回复没通过数字溯源，落到了兜底文案")
    if ANSWER_DROPPED_TEXT in res.text:
        fails.append("查询部分的回答没通过数字溯源，没有展示")
    return fails


def match_nodes(expected: Sequence[NodeSpec], raw_nodes: Sequence[Any]) -> list[str]:
    """写节点逐个配对（顺序无关）；for_each 的字面量列表先展开。只读节点不计。"""
    actual = [n for n in _expand(raw_nodes) if _is_write(n[0])]
    if len(actual) != len(expected):
        got = "、".join(t for t, _ in actual) or "无"
        return [f"写节点 {len(actual)} 个（{got}），期望 {len(expected)} 个"]
    fails: list[str] = []
    left = list(actual)
    for spec in expected:
        hit = next((a for a in left if a[0] in spec.tools and _args_match(spec, a[1])), None)
        if hit is None:
            same_tool = [a[1] for a in left if a[0] in spec.tools]
            detail = f"，实际参数 {same_tool[0]}" if same_tool else ""
            fails.append(f"缺少节点 {spec.tool} {dict(spec.args)}{detail}")
        else:
            left.remove(hit)
    return fails


def _is_write(tool: str) -> bool:
    meta = TOOL_CATALOG.get(tool)
    return meta is None or meta.is_write  # 未知工具按写节点算（会和期望对不上）


def _expand(raw_nodes: Sequence[Any]) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for raw in raw_nodes:
        if not isinstance(raw, Mapping):
            continue
        tool = str(raw.get("tool"))
        args = {k: v for k, v in (raw.get("args") or {}).items() if v is not None}
        items, var = raw.get("for_each"), raw.get("as")
        if isinstance(items, list) and isinstance(var, str):
            for item in items:
                out.append((tool, {k: _bind(v, var, item) for k, v in args.items()}))
        else:
            out.append((tool, args))
    return out


def _bind(value: Any, var: str, item: Any) -> Any:
    if isinstance(value, str) and value.startswith(f"${var}"):
        rest = value[len(var) + 1 :]
        if not rest:
            return item
        if isinstance(item, Mapping) and rest.startswith("."):
            return item.get(rest[1:])
    return value


def _args_match(spec: NodeSpec, args: Mapping[str, Any]) -> bool:
    for key, want in spec.args.items():
        got = args.get(key)
        if got is None:
            return False
        if isinstance(want, list):
            if not _same_items(got, want):
                return False
        elif any(key in _money_fields(t) for t in spec.tools):
            if _decimal(got) != _decimal(want):
                return False
        elif str(got).strip() != str(want):
            return False
    return True


def _same_items(got: Any, want: Sequence[Any]) -> bool:
    """列表参数（AA 的参与人）：顺序无关；元素是字典时逐键比较，数值按数值比较。"""
    if not isinstance(got, list):
        return False
    return Counter(map(_item_key, got)) == Counter(map(_item_key, want))


def _item_key(item: Any) -> Any:
    if isinstance(item, Mapping):
        return frozenset((str(k), _item_key(v)) for k, v in item.items() if v is not None)
    d = _decimal(item)
    return d if d is not None and d.is_finite() else str(item).strip()


def _money_fields(tool: str) -> frozenset[str]:
    meta = TOOL_CATALOG.get(tool)
    return frozenset(meta.money_fields) if meta is not None else frozenset()


def _decimal(v: Any) -> Decimal | None:
    try:
        return Decimal(str(v))
    except InvalidOperation:
        return None

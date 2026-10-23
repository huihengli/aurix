"""汇总与报告：每个候选模型一列，指标对应 S5a 的比较维度。

另附失败明细与对话记录（供人工抽查中文表达）。
"""

from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from evals.scoring import (
    METHOD_CALC,
    METHOD_NONE,
    METHOD_RAW,
    METHOD_REPORT,
    METHOD_SANDBOX,
    REF_EXACT,
    REF_KINDS,
    REF_PLACEHOLDER,
    CaseScore,
    TurnScore,
)
from evals.spec import CATEGORY_LABELS


@dataclass
class Summary:
    candidate: str
    model: str
    cases: int = 0
    runs: int = 0
    passed_runs: int = 0
    stable_passed: int = 0  # 每次重复都通过的用例数
    category_runs: Counter[str] = field(default_factory=Counter)
    category_passed: Counter[str] = field(default_factory=Counter)
    refs: Counter[str] = field(default_factory=Counter)
    submit_turns: int = 0
    first_try_valid: int = 0
    rewrites: int = 0
    plan_turns_expected: int = 0
    plan_turns_got: int = 0
    issue_codes: Counter[str] = field(default_factory=Counter)
    ask_expected: int = 0
    ask_got: int = 0
    ask_off_topic: int = 0
    non_ask_turns: int = 0
    over_asked: int = 0
    reply_turns: int = 0
    grounding_issues: int = 0
    fallbacks: int = 0
    turns: int = 0
    llm_calls: int = 0
    llm_errors: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    call_seconds: list[float] = field(default_factory=list)
    turn_seconds: list[float] = field(default_factory=list)
    cost: Decimal | None = None
    # 账单分析用例（category=bill）的计分轮次：做法与数字溯源
    bill_turns: int = 0
    bill_passed: int = 0
    bill_methods: Counter[str] = field(default_factory=Counter)
    bill_sandbox: int = 0
    bill_grounding_turns: int = 0
    bill_fallbacks: int = 0
    failures: list[tuple[str, int, int, list[str]]] = field(default_factory=list)

    # ---------------- 派生指标

    @property
    def pass_rate(self) -> float | None:
        return _ratio(self.passed_runs, self.runs)

    @property
    def ref_exact_rate(self) -> float | None:
        return _ratio(self.refs[REF_EXACT], sum(self.refs.values()))

    @property
    def placeholder_rate(self) -> float | None:
        return _ratio(self.refs[REF_PLACEHOLDER], sum(self.refs.values()))


def _ratio(a: int, b: int) -> float | None:
    return a / b if b else None


def summarize(
    candidate: str, model: str, scores: Sequence[CaseScore], cost: Decimal | None
) -> Summary:
    s = Summary(candidate, model, cost=cost)
    by_case: dict[str, list[bool]] = defaultdict(list)
    for cs in scores:
        case = cs.run.case
        s.runs += 1
        s.category_runs[case.category] += 1
        by_case[case.id].append(cs.passed)
        if cs.passed:
            s.passed_runs += 1
            s.category_passed[case.category] += 1
        for t in cs.turns:
            _add_turn(s, t, cs)
        if cs.run.error is not None:
            s.failures.append((case.id, cs.run.repeat, len(cs.run.turns), [cs.run.error]))
        elif len(cs.run.turns) < len(case.turns):
            s.failures.append((case.id, cs.run.repeat, len(cs.run.turns), ["对话提前中断"]))
    s.cases = len(by_case)
    s.stable_passed = sum(1 for v in by_case.values() if all(v))
    return s


def _add_turn(s: Summary, t: TurnScore, cs: CaseScore) -> None:
    s.turns += 1
    s.refs.update(t.refs)
    s.llm_calls += t.llm_calls
    s.llm_errors += t.llm_errors
    s.input_tokens += t.input_tokens
    s.output_tokens += t.output_tokens
    s.call_seconds += t.llm_seconds
    s.turn_seconds.append(t.turn_seconds)
    if t.submissions:
        s.submit_turns += 1
        s.first_try_valid += bool(t.first_try_valid)
        s.rewrites += t.submissions - t.validated
    s.issue_codes.update(t.issue_codes)
    s.grounding_issues += t.grounding_issues
    s.fallbacks += t.fallback
    s.reply_turns += t.is_reply
    if not t.scored:
        return
    expect = cs.run.case.turns[t.turn - 1].expect
    if expect is None:
        return
    if expect.all_kinds == {"plan"} and expect.nodes:
        s.plan_turns_expected += 1
        s.plan_turns_got += cs.run.turns[t.turn - 1].kind == "plan"
    if t.expected_ask:
        s.ask_expected += 1
        s.ask_got += t.asked
        s.ask_off_topic += any(f.startswith("提问没有涉及") for f in t.failures)
    elif "ask" not in expect.all_kinds:
        s.non_ask_turns += 1
        s.over_asked += t.over_asked
    if cs.run.case.category == "bill":
        s.bill_turns += 1
        s.bill_passed += t.passed
        s.bill_methods[t.method] += 1
        s.bill_sandbox += t.used_sandbox
        s.bill_grounding_turns += t.grounding_issues > 0
        s.bill_fallbacks += t.fallback
    if t.failures:
        s.failures.append((cs.run.case.id, cs.run.repeat, t.turn, t.failures))


# ---------------------------------------------------------------- 输出


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:.1f}%"


def _frac(a: int, b: int) -> str:
    return "—" if not b else f"{a}/{b}（{a / b * 100:.0f}%）"


def _pctl(values: Sequence[float], q: float) -> str:
    if not values:
        return "—"
    if len(values) == 1:
        return f"{values[0]:.2f}s"
    cuts = statistics.quantiles(values, n=100, method="inclusive")
    return f"{cuts[int(q) - 1]:.2f}s"


def _per_turn(total: int, turns: int) -> str:
    return "—" if not turns else f"{total / turns:.1f}"


def metric_rows(sums: Sequence[Summary]) -> list[tuple[str, list[str]]]:
    rows: list[tuple[str, list[str]]] = [
        ("模型", [s.model for s in sums]),
        ("用例通过率", [_frac(s.passed_runs, s.runs) for s in sums]),
        ("每次重复都通过", [_frac(s.stable_passed, s.cases) for s in sums]),
        ("引用编号照抄准确率", [_pct(s.ref_exact_rate) for s in sums]),
        ("占位符出现率", [_pct(s.placeholder_rate) for s in sums]),
        (
            "号码参数（非照抄）",
            [
                "、".join(f"{k} {s.refs[k]}" for k in REF_KINDS[1:] if s.refs[k]) or "无"
                for s in sums
            ],
        ),
        ("计划首次即通过校验", [_frac(s.first_try_valid, s.submit_turns) for s in sums]),
        ("计划被退回重写（次）", [str(s.rewrites) for s in sums]),
        ("该出计划的轮次出了计划", [_frac(s.plan_turns_got, s.plan_turns_expected) for s in sums]),
        ("该问时问了", [_frac(s.ask_got, s.ask_expected) for s in sums]),
        ("问了但没问到点子上", [str(s.ask_off_topic) for s in sums]),
        ("不该问时问了", [_frac(s.over_asked, s.non_ask_turns) for s in sums]),
        ("数字溯源未通过（处）", [str(s.grounding_issues) for s in sums]),
        ("落到兜底文案（轮）", [str(s.fallbacks) for s in sums]),
        ("每轮大模型调用", [_per_turn(s.llm_calls, s.turns) for s in sums]),
        (
            "每轮输入 / 输出 token",
            [
                f"{_per_turn(s.input_tokens, s.turns)} / {_per_turn(s.output_tokens, s.turns)}"
                for s in sums
            ],
        ),
        (
            "单次调用延迟 p50 / p95",
            [f"{_pctl(s.call_seconds, 50)} / {_pctl(s.call_seconds, 95)}" for s in sums],
        ),
        (
            "每轮耗时 p50 / p95",
            [f"{_pctl(s.turn_seconds, 50)} / {_pctl(s.turn_seconds, 95)}" for s in sums],
        ),
        ("总成本（元）", ["—" if s.cost is None else f"{s.cost:.4f}" for s in sums]),
        ("大模型调用失败", [str(s.llm_errors) for s in sums]),
    ]
    return rows


def bill_rows(sums: Sequence[Summary]) -> list[tuple[str, list[str]]]:
    """账单分析的做法：模型是否优先用内置报告，而不是自己数、自己加。"""

    def method(key: str) -> list[str]:
        return [_frac(s.bill_methods[key], s.bill_turns) for s in sums]

    return [
        ("答对（轮）", [_frac(s.bill_passed, s.bill_turns) for s in sums]),
        ("用了内置报告", method(METHOD_REPORT)),
        ("没用报告，写 SQL 查", method(METHOD_SANDBOX)),
        ("没用报告，查流水后 calc", method(METHOD_CALC)),
        ("只查流水就回答（心算）", method(METHOD_RAW)),
        ("没查流水", method(METHOD_NONE)),
        ("用过 SQL 沙箱（含与报告同用）", [_frac(s.bill_sandbox, s.bill_turns) for s in sums]),
        ("首稿数字没通过溯源（轮）", [_frac(s.bill_grounding_turns, s.bill_turns) for s in sums]),
        ("落到兜底文案（轮）", [str(s.bill_fallbacks) for s in sums]),
    ]


def render_markdown(sums: Sequence[Summary], *, repeat: int, case_count: int) -> str:
    names = [s.candidate for s in sums]
    lines = [
        "# S5a 大模型实测结果",
        "",
        f"用例 {case_count} 条 × 重复 {repeat} 次。评分全部由确定性代码完成"
        "（`evals/scoring.py`）；中文表达质量请对照 `transcripts.md` 人工抽查。",
        "",
        "## 总表",
        "",
        "| 指标 | " + " | ".join(names) + " |",
        "|---|" + "---|" * len(names),
    ]
    lines += [f"| {k} | " + " | ".join(v) + " |" for k, v in metric_rows(sums)]
    lines += ["", "## 分类通过率", "", "| 类别 | " + " | ".join(names) + " |"]
    lines.append("|---|" + "---|" * len(names))
    for cat, label in CATEGORY_LABELS.items():
        cells = [_frac(s.category_passed[cat], s.category_runs[cat]) for s in sums]
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    if any(s.bill_turns for s in sums):
        lines += ["", "## 账单分析的做法", "", "| 指标 | " + " | ".join(names) + " |"]
        lines.append("|---|" + "---|" * len(names))
        lines += [f"| {k} | " + " | ".join(v) + " |" for k, v in bill_rows(sums)]
    lines += ["", "## 计划被退回的原因码", ""]
    for s in sums:
        codes = "、".join(f"{c} ×{k}" for c, k in s.issue_codes.most_common()) or "无"
        lines.append(f"- **{s.candidate}**：{codes}")
    lines += ["", "## 失败明细", ""]
    for s in sums:
        lines.append(f"### {s.candidate}")
        lines.append("")
        if not s.failures:
            lines.append("全部通过。")
        for case_id, rep, turn, fails in s.failures:
            lines.append(f"- {case_id}（第 {rep + 1} 次，第 {turn} 轮）：{'；'.join(fails)}")
        lines.append("")
    return "\n".join(lines)


def render_transcripts(scores: Iterable[CaseScore]) -> str:
    lines = ["# 对话记录（人工抽查中文回复质量）", ""]
    for cs in scores:
        run = cs.run
        mark = "通过" if cs.passed else "未通过"
        lines.append(
            f"## {run.candidate} · {run.case.id} {run.case.title}（第 {run.repeat + 1} 次，{mark}）"
        )
        lines.append("")
        for i, t in enumerate(run.turns):
            for text in t.notices:
                lines.append(f"> **主动提醒**：{text}")
                lines.append("")
            lines.append(f"**用户**：{t.user}")
            lines.append("")
            calls = [c["name"] for r in t.llm for c in r.calls]
            lines.append(
                f"*工具*：{' → '.join(calls) or '无'}；*确认框*：{'、'.join(t.dialogs) or '无'}"
            )
            lines.append("")
            body = t.text.replace("\n", "  \n> ") if t.text else f"（出错：{t.error}）"
            lines.append(f"> **Aurix**（{t.kind}）：{body}")
            if t.options:
                lines.append(f"> 选项：{' / '.join(t.options)}")
            fails = cs.turns[i].failures if i < len(cs.turns) else []
            if fails:
                lines.append(f"> ❌ {'；'.join(fails)}")
            lines.append("")
    return "\n".join(lines)


def result_line(cs: CaseScore) -> str:
    run = cs.run
    data: dict[str, Any] = {
        "candidate": run.candidate,
        "case": run.case.id,
        "category": run.case.category,
        "repeat": run.repeat,
        "passed": cs.passed,
        "error": run.error,
        "turns": [{**t.as_dict(), "score": cs.turns[i].as_dict()} for i, t in enumerate(run.turns)],
    }
    return json.dumps(data, ensure_ascii=False, default=str)

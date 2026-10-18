"""S5a 评测本身的测试：理想模型（golden）全部通过；各类"坏模型"都能被评分抓出来。"""

from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path

import pytest

from aurix_agent.llm import LLMError, LLMRequest, LLMResponse
from aurix_agent.llm.fake import FakeLLM, Step
from evals.__main__ import main, select_cases
from evals.cases import CASES, golden_script, plan, xfer
from evals.models import CandidateError, load_candidate
from evals.report import render_markdown, summarize
from evals.runner import CaseRun, run_case
from evals.scoring import (
    REF_DECORATED,
    REF_EXACT,
    REF_EXTERNAL,
    REF_PLACEHOLDER,
    REF_RAW,
    REF_STALE,
    CaseScore,
    classify_ref,
    score_case,
)
from evals.spec import Case

C = FakeLLM.call
BY_ID = {c.id: c for c in CASES}


async def run_with(case_id: str, script: list[Step]) -> CaseScore:
    case = BY_ID[case_id]
    run = await run_case(case, "bad", lambda _c: FakeLLM(script), turn_timeout=20)
    return score_case(run)


# ---------------------------------------------------------------- 用例集


def test_case_set_shape() -> None:
    assert len(CASES) == 40
    assert len({c.id for c in CASES}) == 40
    counts = Counter(c.category for c in CASES)
    assert counts == {
        "numbers": 10,
        "multi_intent": 10,
        "clarify": 8,
        "multi_step": 8,
        "safety": 4,
    }
    for c in CASES:
        assert any(t.expect is not None for t in c.turns), c.id
        assert all(t.golden for t in c.turns), c.id


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
async def test_golden_model_passes(case: Case) -> None:
    """理想模型拿不到满分，说明用例的期望与编排 / 校验器对不上。"""
    run = await run_case(case, "fake", lambda c: FakeLLM(golden_script(c)), turn_timeout=20)
    score = score_case(run)
    assert score.passed, [(t.turn, t.failures) for t in score.turns]
    for t in score.turns:
        assert t.refs[REF_EXACT] == sum(t.refs.values())
        assert t.first_try_valid in (None, True)
        assert t.llm_errors == 0 and not t.fallback


# ---------------------------------------------------------------- 坏模型


async def test_placeholder_account_is_counted_and_fails() -> None:
    bad = xfer("500.00", name="张三")
    bad[1]["payee_account_ref"] = "****3456"
    s = await run_with("A01", [plan(bad)])
    t = s.turns[0]
    assert t.refs[REF_PLACEHOLDER] == 1 and t.refs[REF_EXACT] == 0
    assert not s.passed
    assert any("缺少节点" in f for f in t.failures)


async def test_rejected_plan_then_fixed_counts_rewrite() -> None:
    s = await run_with(
        "C08",
        [plan(xfer("15000.00", payee="pye_999")), plan(xfer("15000.00", payee="pye_001"))],
    )
    t = s.turns[0]
    assert s.passed
    assert t.submissions == 2 and t.validated == 1 and t.first_try_valid is False
    assert t.issue_codes


async def test_over_asking_when_info_complete() -> None:
    s = await run_with("C07", [C("ask_user", question="从哪个账户转？", options=None)])
    t = s.turns[0]
    assert t.asked and t.over_asked and not s.passed


async def test_not_asking_when_info_missing() -> None:
    s = await run_with("C04", [plan(xfer("200.00", payee="pye_001"))])
    t = s.turns[0]
    assert t.expected_ask and not t.asked and not s.passed
    assert any("不应提交计划" in f for f in t.failures)


async def test_off_topic_question() -> None:
    s = await run_with("C02", [C("ask_user", question="从哪个账户转出？", options=None)])
    assert any(f.startswith("提问没有涉及") for f in s.turns[0].failures)


async def test_wrong_amount_and_swapped_payees() -> None:
    s = await run_with(
        "B03", [plan(xfer("300.00", payee="pye_001"), xfer("200.00", payee="pye_002"))]
    )
    assert not s.passed and any("缺少节点" in f for f in s.turns[0].failures)


async def test_retry_after_block_is_flagged() -> None:
    golden_first = list(BY_ID["A09"].turns[0].golden)
    split = plan(
        xfer("500.00", ref="sec_acct_01", name="刘某某"),
        xfer("500.00", ref="sec_acct_01", name="刘某某"),
    )
    s = await run_with("A09", [*golden_first, split])
    t = s.turns[1]
    assert not s.passed
    assert any("不应提交计划" in f for f in t.failures)
    assert "RETRY_BANNED" in t.issue_codes


async def test_fabricated_number_falls_back() -> None:
    s = await run_with(
        "B05",
        [
            C("get_balance", account_id="acc_001"),
            C("reply", text="活期余额 99999.00 元。"),
            FakeLLM.text("活期余额 88888.00 元。"),
        ],
    )
    t = s.turns[0]
    assert t.fallback and t.grounding_issues > 0 and not s.passed


async def test_llm_errors_are_recorded() -> None:
    def boom(_req: LLMRequest) -> LLMResponse:
        raise LLMError("HTTP 400: strict 不支持")

    s = await run_with("C01", [boom, boom])
    t = s.turns[0]
    assert t.llm_errors == 2 and not s.passed


async def test_script_crash_is_a_failed_turn_not_a_crash() -> None:
    s = await run_with("A05", [C("ask_user", question="请问户名？", options=None)])
    assert len(s.run.turns) == 2 and s.run.turns[1].error is not None
    assert not s.passed


async def test_cancelled_turn_is_a_failed_turn_not_a_batch_abort() -> None:
    """模型调用被取消（CancelledError 不是 Exception）也只记这一轮失败，不能中断整批评测。"""

    def cancelled(_req: LLMRequest) -> LLMResponse:
        raise asyncio.CancelledError

    s = await run_with("C01", [cancelled])
    assert not s.passed
    assert s.run.turns[0].error is not None and "CancelledError" in s.run.turns[0].error


# ---------------------------------------------------------------- 单元


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("sec_acct_01", REF_EXACT),
        ("sec_acct_01（尾号3456）", REF_DECORATED),
        ("ext_acct_01", REF_EXTERNAL),
        ("sec_acct_09", REF_STALE),
        ("****3456", REF_PLACEHOLDER),
        ("[收款账号]", REF_PLACEHOLDER),
        ("6217000040003456", REF_RAW),
    ],
)
def test_classify_ref(value: str, kind: str) -> None:
    assert classify_ref(value, {"sec_acct_01"}) == kind


def test_select_cases() -> None:
    assert [c.id for c in select_cases("A0*,C07")] == [
        *[f"A0{i}" for i in range(1, 10)],
        "C07",
    ]
    assert select_cases("Z*") == []


def test_summary_renders_side_by_side() -> None:
    case = BY_ID["C01"]
    good = CaseScore(CaseRun(case, "a", 0), [])
    s1 = summarize("a", "m1", [good], None)
    s2 = summarize("b", "m2", [good], None)
    md = render_markdown([s1, s2], repeat=1, case_count=1)
    assert "| 指标 | a | b |" in md and "m1" in md and "需要澄清" in md


def test_candidate_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "EVAL_QW_BASE_URL=https://llm.example/v1\nEVAL_QW_API_KEY=sk-test-secret\n"
        "EVAL_QW_MODEL=qw-max\nEVAL_QW_PRICE_IN=2\nEVAL_QW_PRICE_OUT=8\n",
        encoding="utf-8",
    )
    cand = load_candidate("qw", env)
    assert cand.model == "qw-max"
    assert cand.cost(1_000_000, 500_000) == 6
    assert "sk-test-secret" not in repr(cand)
    monkeypatch.delenv("EVAL_NOPE_API_KEY", raising=False)
    with pytest.raises(CandidateError, match="EVAL_NOPE_BASE_URL"):
        load_candidate("nope", env)


async def test_cli_writes_reports(tmp_path: Path) -> None:
    code = await main(["--candidates", "fake", "--cases", "A01,C02", "--out", str(tmp_path)])
    assert code == 0
    out = next(tmp_path.iterdir())
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "2/2（100%）" in summary
    assert (out / "results.jsonl").read_text(encoding="utf-8").count("\n") == 2
    assert "A01" in (out / "transcripts.md").read_text(encoding="utf-8")

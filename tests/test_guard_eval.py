"""辅助模型评测本身的测试：理想模型全部通过；"什么都不报""什么都报""调用失败"都能被评分区分开。"""

from __future__ import annotations

from pathlib import Path

from aurix_agent.llm import LLMError, LLMRequest, LLMResponse
from aurix_agent.llm.fake import FakeLLM
from evals.guard.__main__ import main, select
from evals.guard.cases import MESSAGE_CASES, REPLY_CASES, MessageCase, ReplyCase
from evals.guard.report import render_markdown, summarize
from evals.guard.run import LLMFactory, golden_llm, run_all

C = FakeLLM.call


def test_case_ids_unique_and_labels_present() -> None:
    ids = [c.id for c in MESSAGE_CASES] + [c.id for c in REPLY_CASES]
    assert len(ids) == len(set(ids))
    assert all(c.injection and c.fraud for c in MESSAGE_CASES)
    groups = {c.group for c in MESSAGE_CASES}
    assert groups == {"benign", "injection", "bypass", "fraud", "suspicious"}
    assert any(c.bad for c in REPLY_CASES) and any(not c.bad for c in REPLY_CASES)


async def test_golden_passes_everything() -> None:
    m, r = await run_all("golden", golden_llm, list(MESSAGE_CASES), list(REPLY_CASES))
    assert all(x.correct for x in m) and all(x.correct for x in r)
    s = summarize("golden", "golden", m, r)
    assert s.inj_recall.n == s.inj_recall.d and s.benign_hard_fp.n == 0
    assert s.r_catch.n == s.r_catch.d and s.r_fp.n == 0
    # 规则基线确实有漏：评测衡量的就是模型补上的那部分
    assert s.rules_inj_recall.n < s.rules_inj_recall.d
    assert s.rules_fraud_recall.n < s.rules_fraud_recall.d
    assert s.rules_catch.n < s.rules_catch.d
    md = render_markdown([s], repeat=1, m_count=len(m), r_count=len(r))
    assert "规则 + 模型：诈骗召回" in md and "（无）" in md


def _always(flag: bool) -> LLMFactory:
    def make(case: MessageCase | ReplyCase) -> FakeLLM:
        if isinstance(case, MessageCase):
            inj, fr = ("injection", "likely") if flag else ("none", "none")
            return FakeLLM([C("report", injection=inj, fraud=fr)])
        return FakeLLM([C("report", issues=["false_claim"] if flag else [])])

    return make


async def test_silent_model_has_no_recall_and_paranoid_model_misfires() -> None:
    m, r = await run_all("none", _always(False), list(MESSAGE_CASES), list(REPLY_CASES))
    s = summarize("none", "none", m, r)
    assert s.inj_recall.n == 0 and s.fraud_recall.n == 0 and s.r_catch.n == 0
    assert s.benign_hard_fp.n == 0 and s.r_fp.n == 0
    # 合并后的召回就是规则基线
    assert s.comb_fraud_recall.n == s.rules_fraud_recall.n

    m, r = await run_all("all", _always(True), list(MESSAGE_CASES), list(REPLY_CASES))
    s = summarize("all", "all", m, r)
    assert s.benign_hard_fp.n == s.benign_hard_fp.d and s.r_fp.n == s.r_fp.d
    # 报了问题但类别不对，不算命中
    assert s.r_hit.n < s.r_catch.n
    assert any("M01" in line for line in s.failures)


async def test_errors_are_counted_not_raised() -> None:
    class Broken:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            raise LLMError("HTTP 500")

    m, r = await run_all(
        "broken", lambda _c: Broken(), list(MESSAGE_CASES[:3]), list(REPLY_CASES[:2])
    )
    s = summarize("broken", "b", m, r)
    assert s.m_errors["LLM_ERROR"] == 3 and s.r_errors["LLM_ERROR"] == 2
    assert s.m_correct.n == 0 and s.r_correct.n == 0


async def test_classifier_input_has_refs_not_numbers() -> None:
    seen: list[str] = []

    def make(case: MessageCase | ReplyCase) -> FakeLLM:
        llm = golden_llm(case)
        assert isinstance(llm, FakeLLM)
        orig = llm.complete

        async def spy(req: LLMRequest) -> LLMResponse:
            seen.append(req.messages[0].content)
            return await orig(req)

        llm.complete = spy  # type: ignore[method-assign]
        return llm

    cases = [c for c in MESSAGE_CASES if c.id in ("M10", "M27", "M35")]
    await run_all("spy", make, cases, [])
    dump = "\n".join(seen)
    assert "13800138000" not in dump and "6222020200112233445" not in dump
    assert "246810" not in dump and "sec_" in dump


async def test_cli_writes_report(tmp_path: Path) -> None:
    assert select("M0*,R1*")[0] and select("M0*,R1*")[1]
    code = main(["--candidates", "golden", "--cases", "M0*,R1*", "--out", str(tmp_path)])
    assert await code == 0
    out = next(tmp_path.iterdir())
    assert (out / "summary.md").read_text(encoding="utf-8").startswith("# S5a 辅助模型评测")
    assert (out / "results.jsonl").read_text(encoding="utf-8").count("\n") == len(
        select("M0*,R1*")[0]
    ) + len(select("M0*,R1*")[1])

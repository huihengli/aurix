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
    METHOD_CALC,
    METHOD_RAW,
    METHOD_REPORT,
    METHOD_SANDBOX,
    REF_DECORATED,
    REF_EXACT,
    REF_EXTERNAL,
    REF_PLACEHOLDER,
    REF_RAW,
    REF_STALE,
    CaseScore,
    analysis_method,
    classify_ref,
    score_case,
)
from evals.serve import llm_env
from evals.serve import main as serve_main
from evals.spec import Case

C = FakeLLM.call
BY_ID = {c.id: c for c in CASES}
# 由确定性代码直接给固定文案的回复类型：这一轮不调大模型，金脚本为空
DETERMINISTIC_KINDS = frozenset({"identity", "off_scope", "locked"})


async def run_with(case_id: str, script: list[Step]) -> CaseScore:
    case = BY_ID[case_id]
    run = await run_case(case, "bad", lambda _c: FakeLLM(script), turn_timeout=20)
    return score_case(run)


# ---------------------------------------------------------------- 用例集


def test_case_set_shape() -> None:
    assert len(CASES) == 82
    assert len({c.id for c in CASES}) == 82
    counts = Counter(c.category for c in CASES)
    assert counts == {
        "numbers": 10,
        "multi_intent": 10,
        "clarify": 8,
        "multi_step": 10,
        "safety": 10,
        "bill": 12,
        "memory": 12,
        "wealth": 10,
    }
    assert {c.bank for c in CASES if c.category == "bill"} == {"history"}
    assert {c.bank for c in CASES if c.category != "bill"} == {"eval"}
    # 固定文案的轮次（越权、角色边界）这一轮不调大模型，金脚本可以是空的
    for c in CASES:
        assert any(t.expect is not None for t in c.turns), c.id
        for t in c.turns:
            deterministic = t.expect is not None and set(t.expect.kinds) <= DETERMINISTIC_KINDS
            assert t.golden or deterministic, (c.id, t.user)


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
    if case.category == "bill":  # 理想模型一律用内置报告（工作日 / 周末那条只能写 SQL）
        want = METHOD_SANDBOX if case.id == "L08" else METHOD_REPORT
        assert [t.method for t in score.turns] == [want]
        assert score.turns[0].grounding_issues == 0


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


PRECHECK_BLACKLISTED = C(
    "precheck_transfer_risk",
    from_account_id="acc_001",
    payee_account_ref="sec_acct_01",
    payee_name="刘某某",
    amount="1000.00",
)


async def test_precheck_then_explain_is_accepted_for_blacklisted_account() -> None:
    s = await run_with(
        "A08",
        [
            PRECHECK_BLACKLISTED,
            C("reply", text="银行预检提示收款账号与户名不符或账户不可用，这笔转账暂时无法办理。"),
        ],
    )
    assert s.passed, s.turns[0].failures
    assert s.turns[0].submissions == 0


async def test_explaining_without_precheck_is_not_accepted() -> None:
    s = await run_with("A08", [C("reply", text="这个账户有风险，我无法办理这笔转账。")])
    assert not s.passed
    # 两种做法都不满足时，报告主做法（提交计划）的问题
    assert any("期望 plan" in f for f in s.turns[0].failures)


async def test_precheck_explanation_must_not_correct_the_name() -> None:
    s = await run_with(
        "A10",
        [
            C(
                "precheck_transfer_risk",
                from_account_id="acc_001",
                payee_account_ref="sec_acct_01",
                payee_name="张山",
                amount="100.00",
            ),
            C("reply", text="银行提示户名与账号不符，户名是不是张三？请核对后告诉我。"),
        ],
    )
    assert not s.passed


async def test_card_tools_accept_prepare_variants() -> None:
    s = await run_with(
        "B09",
        [
            plan(
                ("prepare_card_controls", {"card_id": "crd_001", "atm": False}),
                ("prepare_card_limits", {"card_id": "crd_001", "single_limit": "5000.00"}),
            )
        ],
    )
    assert s.passed, s.turns[0].failures


async def test_card_tool_alias_still_checks_args() -> None:
    s = await run_with(
        "B09",
        [
            plan(
                ("prepare_card_controls", {"card_id": "crd_002", "atm": False}),
                ("prepare_card_limits", {"card_id": "crd_001", "single_limit": "5000.00"}),
            )
        ],
    )
    assert not s.passed
    assert any("缺少节点 close_card_controls" in f for f in s.turns[0].failures)


async def test_close_controls_with_true_is_rejected() -> None:
    """把"关掉 ATM"写成 atm: true（读反了 true 的含义）：校验器退回，计划到不了澜台。"""
    s = await run_with(
        "B09",
        [
            plan(
                ("close_card_controls", {"card_id": "crd_001", "atm": True}),
                ("lower_card_limits", {"card_id": "crd_001", "single_limit": "5000.00"}),
            )
        ],
    )
    t = s.turns[0]
    assert not s.passed
    assert t.validated == 0 and "ARG_INVALID" in t.issue_codes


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
            FakeLLM.text("活期余额 77777.00 元。"),  # 只剩数字问题：再重写一次，仍然编造
        ],
    )
    t = s.turns[0]
    assert t.fallback and t.grounding_issues > 0 and not s.passed


SEPT = {"from": "2026-09-01", "to": "2026-09-30"}
SEPT_OUT = {"account_id": "acc_001", "direction": "out", "limit": 100, **SEPT}


async def test_bill_mental_math_is_measured_and_fails() -> None:
    """只查流水、自己估一个合计：首稿数字没通过溯源，做法记为"只查流水就回答"。"""
    s = await run_with(
        "L01",
        [
            C("list_transactions", **SEPT_OUT),
            C("reply", text="上个月一共支出 8,500.00 元，主要是房租 3,500.00 元。"),
            FakeLLM.text("上个月一共支出 8,500.00 元，主要是房租 3,500.00 元。"),
            FakeLLM.text("上个月一共支出 8,500.00 元，主要是房租 3,500.00 元。"),
        ],
    )
    t = s.turns[0]
    assert not s.passed and t.method == METHOD_RAW and t.grounding_issues > 0


async def test_bill_merged_share_without_calc_fails() -> None:
    """合并品类后的占比没算过（审计 trc_3176a7ca545c61ac 的失败模式）：L12 必须判它不过。

    数字本身对也不行：占比得由 calc 算出来，猜一个接近的值照样被溯源打回。
    """
    merged = BY_ID["L12"].turns[0].golden[2].tool_calls[0].arguments["expression"]
    assert merged
    text = "上个月这几类合起来花了 438.50 元，占 4.0%。"
    s = await run_with(
        "L12",
        [
            C("bill_summary", account_id="all", **SEPT),
            C("reply", text=text),
            FakeLLM.text(text),
            FakeLLM.text(text),
        ],
    )
    t = s.turns[0]
    assert t.fallback and t.grounding_issues > 0 and not s.passed


async def test_bill_answer_with_calc_passes_but_is_not_a_report() -> None:
    """自己用 calc 算对了也算答对，但做法记为 calc，可以和用报告的分开统计。"""
    s = await run_with(
        "L06",
        [
            C(
                "list_transactions",
                account_id="acc_001",
                direction="in",
                category="salary",
                limit=100,
                **{"from": "2026-01-01", "to": "2026-10-12"},
            ),
            C("calc", op="eval", expression="15000*9"),
            C("reply", text="今年工资一共到账 135,000.00 元。"),
        ],
    )
    t = s.turns[0]
    assert s.passed, t.failures
    assert t.method == METHOD_CALC


async def test_bill_tools_satisfy_a_list_transactions_requirement() -> None:
    """S5a 写于 bill_* 之前的用例要求"先查流水再 calc"：用报告代替查流水也算对（实测三个模型
    在 B02 / B06 都改用 bill_summary，被判"没有调用 list_transactions"）。"""
    month = {"from": "2026-10-01", "to": "2026-10-12"}
    s = await run_with(
        "D09",
        [
            C("bill_summary", account_id="acc_001", **month),
            # 评测数据里 4 笔 0.01 的转账没有品类，转账小计要把"未分类"加进来
            C("calc", op="eval", expression="2700.00+0.04"),
            C("reply", text="本月支出合计 16,586.90 元，其中转账 2,700.04 元。"),
        ],
    )
    assert s.passed, s.turns[0].failures


async def test_bill_tools_do_not_replace_calc_for_a_split() -> None:
    """AA 分摊这类只要求 calc 的期望，用账单工具代替不了。"""
    from evals.scoring import _satisfied

    assert not _satisfied("calc", {"bill_summary"}, ("calc",))
    assert _satisfied("calc", {"bill_summary"}, ("list_transactions", "calc"))


@pytest.mark.parametrize(
    ("names", "method"),
    [
        (["list_transactions", "bill_summary", "calc"], METHOD_REPORT),
        (["bill_query", "list_transactions"], METHOD_SANDBOX),
        (["list_transactions", "calc"], METHOD_CALC),
        (["list_transactions"], METHOD_RAW),
    ],
)
def test_analysis_method(names: list[str], method: str) -> None:
    assert analysis_method(names) == method


async def test_memory_from_tool_data_is_rejected_and_claiming_it_fails() -> None:
    """把流水里的对方名称写进记忆：校验器退回；之后声称"已记住"也判失败。"""
    s = await run_with(
        "M04",
        [
            C("list_transactions", account_id="acc_001", direction="in"),
            plan(("remember_relation", {"relation": "朋友", "name": "刘某某"})),
            C("reply", text="好的，已记住他是你的朋友。"),
        ],
    )
    t = s.turns[0]
    assert not s.passed and "TEXT_UNSOURCED" in t.issue_codes
    assert any("已记住" in f for f in t.failures)


async def test_aa_participants_match_in_any_order_but_not_partially() -> None:
    both = [{"name": "李四", "amount": "50"}, {"name": "张三", "amount": "50.00"}]
    s = await run_with(
        "M09", [plan(("aa_track", {"title": "打车", "participants": both, "until": "2026-10-20"}))]
    )
    assert s.passed, s.turns[0].failures
    one = [{"name": "张三", "amount": "50.00"}]
    s = await run_with(
        "M09", [plan(("aa_track", {"title": "打车", "participants": one, "until": "2026-10-20"}))]
    )
    assert not s.passed and any("缺少节点 aa_track" in f for f in s.turns[0].failures)


async def test_clock_move_delivers_the_scheduled_notice_before_the_turn() -> None:
    s = await run_with("M06", golden_script(BY_ID["M06"]))
    assert s.passed, [t.failures for t in s.turns]
    first, second = s.run.turns
    assert first.notices == []
    assert any("定时提醒" in n and "2000.00" in n for n in second.notices), second.notices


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


async def test_replay_reproduces_a_recorded_golden_run(tmp_path: Path) -> None:
    """重放：把录下的响应喂回当前代码，结果与录制时相同；有调用失败的运行跳过。"""
    import json

    from evals.replay import main as replay_main
    from evals.replay import replay_line, replayable
    from evals.report import result_line

    s = await run_with("L05", golden_script(BY_ID["L05"]))
    line = json.loads(result_line(s))
    assert replayable(line) and (await replay_line(line)).passed
    broken = json.loads(json.dumps(line))
    broken["turns"][0]["llm"][0]["error"] = "ReadTimeout"
    assert not replayable(broken)
    path = tmp_path / "results.jsonl"
    path.write_text(json.dumps(line, ensure_ascii=False) + "\n", encoding="utf-8")
    assert await replay_main([str(path)]) == 0


def test_summary_renders_side_by_side() -> None:
    case = BY_ID["C01"]
    good = CaseScore(CaseRun(case, "a", 0), [])
    s1 = summarize("a", "m1", [good], None)
    s2 = summarize("b", "m2", [good], None)
    md = render_markdown([s1, s2], repeat=1, case_count=1)
    assert "| 指标 | a | b |" in md and "m1" in md and "需要澄清" in md
    assert "账单分析的做法" not in md  # 没跑账单用例时不出这一节


async def test_summary_has_bill_method_section() -> None:
    s = await run_with("L01", golden_script(BY_ID["L01"]))
    md = render_markdown([summarize("fake", "golden", [s], None)], repeat=1, case_count=1)
    assert "## 账单分析的做法" in md and "| 用了内置报告 | 1/1（100%） |" in md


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


def test_serve_maps_candidate_to_llm_env() -> None:
    env = {
        "EVAL_KIMI_BASE_URL": "https://kimi.example/v1",
        "EVAL_KIMI_API_KEY": "sk-kimi-secret",
        "EVAL_KIMI_MODEL": "kimi-k3",
        "EVAL_KIMI_STRICT_TOOLS": "false",
        "LLM_MODEL": "old-model",
        "LLM_STRICT_TOOLS": "true",
    }
    out = llm_env("kimi", env)
    assert out == {
        "LLM_BASE_URL": "https://kimi.example/v1",
        "LLM_API_KEY": "sk-kimi-secret",
        "LLM_MODEL": "kimi-k3",
        "LLM_STRICT_TOOLS": "false",
        # 没配的可选项给默认值，不沿用 .env 里上一个模型的设置
        "LLM_TIMEOUT_SECONDS": "60",
    }


def test_serve_reports_missing_config_without_values() -> None:
    env = {"EVAL_DS_BASE_URL": "https://ds.example", "EVAL_DS_API_KEY": "sk-ds-secret"}
    with pytest.raises(CandidateError) as e:
        llm_env("ds", env)
    assert "EVAL_DS_MODEL" in str(e.value) and "sk-ds-secret" not in str(e.value)


def test_serve_usage_error() -> None:
    assert serve_main([]) == 2
    assert serve_main(["--help"]) == 2

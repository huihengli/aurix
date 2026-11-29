"""自动存钱的参数来源规则与工具登记（`docs/自动存钱设计.md` §5、§6）。

与每月固定收入同一套写法：用途、目标金额、截止日、付款账户都只认用户自己说过的话；
**每期金额与期数不在这里**——那是 `savings/planner.py` 算的，模型填不进来（参数白名单里没有）。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from aurix_agent.bank import AgentTier
from aurix_agent.bank.registry import IdRegistry
from aurix_agent.graph.tools import READ_TOOLS, build_tools
from aurix_agent.plan.local_rules import LocalFacts, cadence_mentioned, check_local_args
from aurix_agent.policy import ConfirmKind, ToolMeta, decide, tool_meta
from aurix_agent.provenance import ProvenanceContext
from aurix_agent.refs import RefVault
from aurix_common.clock import FixedClock
from executor_harness import PLUS1

TODAY = date(2026, 11, 1)
NOW = FixedClock(__import__("datetime").datetime(2026, 11, 1, 9, 0, tzinfo=PLUS1))
TEXT = "11月11日之前我要攒出200元买手机，每天存20"


def _check(
    tool: str, args: dict[str, Any], *texts: str, facts: LocalFacts | None = None
) -> set[str]:
    ids = IdRegistry()
    ids.register_response("list_accounts", [{"id": "acc_001"}])
    prov = ProvenanceContext(ids)
    for i, t in enumerate(texts):
        prov.observe_user_text(t, i)
    codes: set[str] = set()
    check_local_args(
        tool,
        args,
        prov=prov,
        facts=facts or LocalFacts(),
        today=TODAY,
        add=lambda code, _msg, _f: codes.add(code),
    )
    return codes


def _args(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "account_id": "acc_001",
        "target_amount": "200",
        "deadline": "2026-11-11",
        "purpose": "买手机",
    }
    return {**base, **over}


def test_well_formed_request_passes() -> None:
    assert _check("savings_create", _args(), TEXT) == set()


def test_purpose_must_be_quoted_by_the_user() -> None:
    assert "TEXT_UNSOURCED" in _check("savings_create", _args(purpose="买电脑"), TEXT)


def test_amount_and_deadline_must_come_from_the_user() -> None:
    assert "AMOUNT_UNSOURCED" in _check("savings_create", _args(target_amount="300"), TEXT)
    assert "DATE_UNSOURCED" in _check("savings_create", _args(deadline="2026-11-20"), TEXT)


def test_deadline_must_be_in_the_future() -> None:
    # 今天就要用的钱不是"攒"，应当改成资金预留
    assert "DATE_INVALID" in _check(
        "savings_create", _args(deadline="2026-11-01"), TEXT, "11月1日要用200元买手机"
    )
    assert "DATE_INVALID" in _check(
        "savings_create", _args(deadline="2026-10-20"), TEXT, "10月20日之前攒出200元买手机"
    )


def test_cadence_must_be_said_by_the_user() -> None:
    assert "DATE_UNSOURCED" in _check("savings_create", _args(cadence_days=3), TEXT)
    assert (
        _check(
            "savings_create",
            _args(cadence_days=3),
            "11月11日之前攒出200元买手机，每3天存一次",
        )
        == set()
    )
    assert "ARG_INVALID" in _check(
        "savings_create",
        _args(cadence_days=31),
        "11月11日之前攒出200元买手机，每31天存一次",
    )


def test_cadence_mention_helper() -> None:
    assert cadence_mentioned(1, ["每天存 20"])
    assert cadence_mentioned(3, ["每3天存一次"]) and cadence_mentioned(3, ["每 三 天存一次"])
    assert cadence_mentioned(7, ["每周存一次"]) and not cadence_mentioned(7, ["每天存一次"])


def test_account_must_be_seen_in_this_session() -> None:
    assert "ID_UNSEEN" in _check("savings_create", _args(account_id="acc_999"), TEXT)


def test_plan_quotas() -> None:
    full_account = LocalFacts(savings_by_account={"acc_001": 5})
    assert "SAVINGS_QUOTA" in _check("savings_create", _args(), TEXT, facts=full_account)
    full_user = LocalFacts(active_savings=10)
    assert "SAVINGS_QUOTA" in _check("savings_create", _args(), TEXT, facts=full_user)


def test_schedule_that_cannot_be_split_is_rejected_early() -> None:
    """每期上限 1000 元：20000 元摊到 10 天 = 每天 2000，直接判掉并给出改法。"""
    codes = _check("savings_create", _args(target_amount="20000"), "11月11日之前攒出20000元买手机")
    assert "AMOUNT_TOO_LARGE" in codes


def test_cancel_needs_a_plan_seen_in_this_session() -> None:
    assert "SAVINGS_UNSEEN" in _check("savings_cancel", {"plan_id": "svp_1"}, "停掉存钱")
    seen = LocalFacts(savings_ids=frozenset({"svp_1"}))
    assert _check("savings_cancel", {"plan_id": "svp_1"}, "停掉存钱", facts=seen) == set()


def test_tiers_and_confirmation() -> None:
    for name in ("savings_create", "savings_adjust", "savings_cancel"):
        meta = tool_meta(name)
        assert isinstance(meta, ToolMeta)
        assert meta.agent_tier is AgentTier.YELLOW  # 本地账本变更：黄色、用户确认
        assert decide(meta.name).confirm is ConfirmKind.AGENT_ACTION
    assert tool_meta("savings_list") is not None
    assert tool_meta("savings_list").agent_tier is AgentTier.GREEN
    assert "savings_list" in READ_TOOLS


def test_adjust_rules() -> None:
    """调整计划：编号要见过，新目标金额与新截止日照旧只认用户原话。"""
    seen = LocalFacts(savings_ids=frozenset({"svp_1"}))
    text = "把这笔存钱改成到11月20日攒出300元"
    ok = {"plan_id": "svp_1", "target_amount": "300", "deadline": "2026-11-20"}
    assert _check("savings_adjust", ok, text, facts=seen) == set()
    # 编号没见过 / 两个都没给
    assert "SAVINGS_UNSEEN" in _check("savings_adjust", {**ok, "plan_id": "svp_x"}, text)
    assert "ARG_MISSING" in _check("savings_adjust", {"plan_id": "svp_1"}, text, facts=seen)
    # 金额与日期都只认用户原话
    assert "AMOUNT_UNSOURCED" in _check(
        "savings_adjust", {**ok, "target_amount": "500"}, text, facts=seen
    )
    assert "DATE_UNSOURCED" in _check(
        "savings_adjust", {**ok, "deadline": "2026-11-25"}, text, facts=seen
    )
    # 新的截止日必须在今天之后
    assert "DATE_INVALID" in _check(
        "savings_adjust",
        {"plan_id": "svp_1", "deadline": "2026-11-01"},
        "改到11月1日",
        facts=seen,
    )


def test_model_cannot_fill_in_the_installment_schedule() -> None:
    """分摊结果只能由代码算：`per_amount` / `installments` 根本不在参数白名单里。"""
    meta = tool_meta("savings_create")
    assert meta is not None
    assert meta.args == frozenset(
        {"account_id", "target_amount", "deadline", "purpose", "cadence_days"}
    )
    assert not {"per_amount", "installments", "last_amount", "start_date"} & meta.args


def test_plan_branch_schema() -> None:
    tools = {t.name: t for t in build_tools(RefVault(NOW), allow_write=True)}
    branches = tools["submit_plan"].input_schema["properties"]["nodes"]["items"]["anyOf"]
    by_tool = {b["properties"]["tool"]["enum"][0]: b for b in branches}
    assert {"savings_create", "savings_adjust", "savings_cancel"} <= by_tool.keys()
    assert "savings_list" not in by_tool  # 只读工具不能进计划
    adjust_args = by_tool["savings_adjust"]["properties"]["args"]
    assert set(adjust_args["required"]) == {"deadline", "plan_id", "target_amount"}
    assert "per_amount" not in adjust_args["properties"]
    args = by_tool["savings_create"]["properties"]["args"]
    # 严格模式：所有字段都必填，可选字段允许 null
    assert set(args["required"]) == {
        "account_id",
        "cadence_days",
        "deadline",
        "purpose",
        "target_amount",
    }
    assert args["properties"]["cadence_days"]["type"] == ["integer", "null"]
    assert "per_amount" not in args["properties"]
    cancel_args = by_tool["savings_cancel"]["properties"]["args"]
    assert set(cancel_args["required"]) == {"plan_id"}

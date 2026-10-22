"""S6 账单场景回归：14 个月历史流水上的查询（内置报告与沙箱在后续分支补上）。"""

from __future__ import annotations

from decimal import Decimal

from aurix_common.clock import FixedClock
from executor_harness import T0
from scenario_bank import BIG_PURCHASE_ID, NIGHT_OVERSEAS_ID, ScenarioLantai
from scenario_kit import C, assert_invariants, scenario


async def test_year_history_is_paged_and_trimmed_for_the_llm() -> None:
    """一页 100 条：网关只给大模型前 20 条 + 统计，`next_cursor` 原样带回。"""
    async with scenario() as a:
        a.script(
            [
                C("list_transactions", account_id="acc_001", limit=100),
                C("reply", text="我先看了最近的一页流水。"),
            ]
        )
        r = await a.say("看看我最近的流水")
        tool_msg = next(m for m in a.llm.requests[1].messages if m.role == "tool")
        assert '"truncated"' in (tool_msg.content or "")
        assert '"next_cursor": 100' in (tool_msg.content or "")
        assert_invariants(a, r)


async def test_large_purchase_found_by_min_amount_filter() -> None:
    """金额下限来自用户原话（没说数字时 `min_amount` 无出处，网关会拒绝这次查询）。"""
    async with scenario() as a:
        a.script(
            [
                C(
                    "list_transactions",
                    account_id="acc_001",
                    direction="out",
                    min_amount="5000",
                    **{"from": "2025-09-01", "to": "2026-10-12"},
                ),
                C(
                    "reply",
                    text="过去一年里超过 5000 元的支出只有 1 笔，是笔记本电脑 12,888.00 元。",
                ),
            ]
        )
        r = await a.say("这一年有没有超过5000的消费")
        assert "12,888.00" in r.text
        assert_invariants(a, r)


def test_history_has_the_seeded_anomalies() -> None:
    b = ScenarioLantai(FixedClock(T0))
    ids = {t["id"] for t in b.transactions}
    assert {BIG_PURCHASE_ID, NIGHT_OVERSEAS_ID} <= ids
    months = {t["occurred_at"][:7] for t in b.transactions}
    assert len(months) == 14
    month_start = T0.date().replace(day=1).isoformat()
    history = [t for t in b.transactions if t["id"].startswith("txn_h")]
    assert all(t["occurred_at"][:10] < month_start for t in history)  # 不影响本月与日累计
    assert sum(Decimal(t["amount"]) for t in history if t["category"] == "salary") == Decimal(
        "195000"
    )

"""攒钱测算工具（`docs/实施计划.md` S12.2）：参数来源、口径与给大模型的视图。

参数不合法时一律报错让大模型回来问用户——金额不是用户说的、日子不是用户说的、账户没见过、
只给日期却没说金额，都不猜。视图里的数字全部来自 `budget/projection.py`。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from aurix_agent.budget.tools import BudgetToolError, run_budget_tool
from aurix_agent.local_change import LocalApproval, change_hash
from aurix_agent.provenance.amounts import AmountSources
from aurix_agent.reserve import ReservationLedger
from aurix_agent.reserve.ledger import LedgerApproval, create_payload
from aurix_agent.reserve.ledger import change_hash as ledger_change_hash
from aurix_agent.savings import SavingsStore, savings_change
from aurix_agent.triggers import TriggerStore
from aurix_common.clock import FixedClock

D = Decimal
TODAY = "2026-10-12"
USER = "u_test"
SAYS = "我 12 月 20 号想买台 6000 元的手机，到时候能攒出这笔钱吗"
MANDATES = [
    ("apy_001", "房东", "3500.00", "2026-11-01"),
    ("apy_002", "信用卡中心", "2000.00", "2026-10-25"),
    ("apy_003", "澜视频会员", "25.00", "2026-10-20"),
    ("apy_004", "澜云盘", "9.00", "2026-10-18"),
    ("apy_005", "澜音乐", "15.00", "2026-10-28"),
]


def clock() -> FixedClock:
    return FixedClock(datetime.fromisoformat(f"{TODAY}T09:00:00+08:00"))


async def read(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    if tool == "list_accounts":
        return {
            "items": [
                {"id": "acc_001", "account_no_masked": "****1001"},
                {"id": "acc_002", "account_no_masked": "****2002"},
            ]
        }
    if tool == "get_balance":
        available = "50800.00" if args["account_id"] == "acc_001" else "120000.00"
        return {"id": args["account_id"], "available": available}
    if tool == "list_mandates":
        return {
            "items": [
                {
                    "id": i,
                    "merchant": name,
                    "amount": amount,
                    "cycle": "monthly",
                    "next_debit_date": day,
                    "account_id": "acc_001",
                    "status": "active",
                }
                for i, name, amount, day in MANDATES
            ]
        }
    raise AssertionError(f"没预料到的只读调用：{tool}")


def amounts(*texts: str) -> AmountSources:
    registry = AmountSources()
    for turn, text in enumerate(texts, start=1):
        registry.add_user_text(text, turn)
    return registry


async def run(args: dict[str, Any], *, texts: tuple[str, ...] = (SAYS,)) -> dict[str, Any]:
    return await run_budget_tool(
        "budget_goal_check",
        args,
        read=read,
        today=datetime.fromisoformat(f"{TODAY}T09:00:00+08:00").date(),
        user_id=USER,
        triggers=TriggerStore(clock()),
        ledger=ReservationLedger(clock()),
        texts=texts,
        amounts=amounts(*texts),
    )


async def run_with_occupancy(
    args: dict[str, Any],
    *,
    reservation: str | None,
    savings: bool,
    texts: tuple[str, ...] = (SAYS,),
) -> dict[str, Any]:
    """带一笔资金预留和/或一个已占用一期的存钱计划跑一次，核对三个占用数怎么分。"""
    clk = clock()
    ledger = ReservationLedger(clk)
    store = SavingsStore(clk)
    today = clk.now().date()
    if reservation is not None:
        payload = create_payload("acc_001", D(reservation), "买手机", None)
        ledger.create(
            approval=LedgerApproval(
                "reserve_create", "pln_t", "n1", ledger_change_hash("reserve_create", payload)
            ),
            user_id=USER,
            account_id="acc_001",
            amount=D(reservation),
            purpose="买手机",
            until=None,
            bank_available=D("50800.00"),
            created_from="t",
        )
    if savings:
        change = savings_change(
            {
                "account_id": "acc_001",
                "target_amount": "200",
                "deadline": (today + timedelta(days=10)).isoformat(),
                "purpose": "买手机",
            },
            today,
        )
        plan = store.create(
            approval=LocalApproval(
                "savings_create", "pln_t", "n1", change_hash("savings_create", change)
            ),
            user_id=USER,
            payload=change,
            available=D("40000.00"),
            created_from="t",
        )
        store.hold(plan.id, today, D("1000.00"), limit=3)
    return await run_budget_tool(
        "budget_goal_check",
        args,
        read=read,
        today=today,
        user_id=USER,
        triggers=TriggerStore(clk),
        ledger=ledger,
        texts=texts,
        amounts=amounts(*texts),
        savings=store,
    )


async def test_goal_check_reports_the_numbers_of_the_budget_calendar() -> None:
    data = await run({"account_id": "acc_001", "amount": "6000", "date": "2026-12-20"})
    assert data["verdict"] == "ok"
    assert data["from"] == TODAY and data["to"] == "2026-12-20"
    assert data["amount_target"] == "6000.00"
    # 50,800 − 期间代扣（10 月 2,049 + 11 月 5,549 + 12 月 3,534）= 39,668
    assert data["total_out"] == "11132.00"
    assert data["available_on_target"] == "39668.00"
    assert data["max_affordable"] == "39668.00"
    assert data["shortfall"] == "0.00"
    assert data["min_available_date"] == "2026-12-20"
    assert data["checked_days"] == 70
    assert data["earliest_date"] is None
    assert data["needs_income"] == []
    # 账户、期间与方向都写在数据里：回复里"12 月 20 日""这个账户"才核对得到维度
    assert data["account_id"] == "acc_001" and data["account"]
    assert len(data["bills"]) == 12 and data["bills_total"] == 12
    first = data["bills"][0]
    assert first["direction"] == "out" and first["account_id"] == "acc_001"
    assert set(first) >= {"date", "name", "amount", "source"}


async def test_goal_check_says_short_and_gives_the_ceiling() -> None:
    says = (SAYS, "要是 12 月 20 号要花 45000 元呢")
    data = await run({"account_id": "acc_001", "amount": "45000", "date": "2026-12-20"}, texts=says)
    assert data["verdict"] == "short"
    assert data["shortfall"] == "5332.00"
    assert data["shortfall_with_income"] == "5332.00"
    assert data["max_affordable"] == "39668.00"
    assert any("不够" in note for note in data["notes"])


async def test_goal_check_keeps_reservations_and_savings_apart() -> None:
    """三个占用数分开报：`reserved_now` 只算资金预留，自动存钱单独给两个数。

    两者都从可支配里扣（所以 `available_on_target` 一起变），但语义不同：预留是锁住的钱，
    存钱是自己的钱挪进信封——回复里不能把后者说成"预留"。
    """
    data = await run_with_occupancy(
        {"account_id": "acc_001", "amount": "6000", "date": "2026-12-20"},
        reservation="10200",
        savings=True,
    )
    assert data["reserved_now"] == "10200.00"  # 只有预留
    assert data["savings_held_now"] == "20.00"  # 今天已占用的那一期
    assert data["savings_today"] == "20.00"
    assert data["savings_in_window"] == "200.00" and data["savings_days"] == 10
    assert any("savings_held_now" in note for note in data["notes"])
    # 存钱计划 10 天后到期释放，预留一直占着：到 12-20 只剩预留的扣减
    assert data["available_on_target"] == "29468.00"


async def test_goal_check_without_savings_reports_zero_savings() -> None:
    data = await run_with_occupancy(
        {"account_id": "acc_001", "amount": "6000", "date": "2026-12-20"},
        reservation="10200",
        savings=False,
    )
    assert data["reserved_now"] == "10200.00"
    assert data["savings_held_now"] == "0.00" and data["savings_today"] == "0.00"
    assert data["savings_days"] == 0
    assert not any("自动存钱占用" in note for note in data["notes"])


async def test_goal_check_with_only_a_date_answers_the_ceiling() -> None:
    data = await run({"account_id": "acc_001", "amount": None, "date": "2026-12-20"})
    assert data["verdict"] is None
    assert data["amount_target"] is None
    assert data["max_affordable"] == "39668.00"


async def test_goal_check_with_only_an_amount_searches_the_window() -> None:
    data = await run({"account_id": "acc_001", "amount": "6000", "date": None})
    # 今天就能拿出 6,000（期间代扣还没发生），所以最早就是今天
    assert data["earliest_date"] == TODAY
    assert data["verdict"] == "ok"


async def test_missing_and_invalid_arguments_are_refused() -> None:
    with pytest.raises(BudgetToolError) as both:
        await run({"account_id": "acc_001", "amount": None, "date": None})
    assert both.value.code == "ARG_MISSING"

    with pytest.raises(BudgetToolError) as no_account:
        await run({"amount": "6000", "date": "2026-12-20"})
    assert no_account.value.code == "ARG_MISSING"

    with pytest.raises(BudgetToolError) as all_accounts:
        await run({"account_id": "all", "amount": "6000", "date": "2026-12-20"})
    assert all_accounts.value.code == "ARG_INVALID"


async def test_amount_must_come_from_the_user() -> None:
    with pytest.raises(BudgetToolError) as unsourced:
        await run({"account_id": "acc_001", "amount": "9999", "date": "2026-12-20"})
    assert unsourced.value.code == "AMOUNT_UNSOURCED"


async def test_date_must_be_a_day_the_user_mentioned() -> None:
    with pytest.raises(BudgetToolError) as unsourced:
        await run({"account_id": "acc_001", "amount": "6000", "date": "2026-12-25"})
    assert unsourced.value.code == "DATE_UNSOURCED"


async def test_past_and_too_far_dates_are_refused() -> None:
    with pytest.raises(BudgetToolError) as past:
        await run({"account_id": "acc_001", "amount": "6000", "date": "2026-10-11"})
    assert past.value.code == "DATE_INVALID"
    far = datetime.fromisoformat(f"{TODAY}T09:00:00+08:00") + timedelta(days=400)
    with pytest.raises(BudgetToolError) as too_far:
        await run({"account_id": "acc_001", "amount": "6000", "date": far.date().isoformat()})
    assert too_far.value.code == "DATE_INVALID"


async def test_unknown_account_is_refused() -> None:
    with pytest.raises(BudgetToolError) as unknown:
        await run({"account_id": "acc_999", "amount": "6000", "date": "2026-12-20"})
    assert unknown.value.code == "ID_UNKNOWN"


async def test_goal_check_is_refused_without_the_trigger_store() -> None:
    with pytest.raises(BudgetToolError) as unavailable:
        await run_budget_tool(
            "budget_goal_check",
            {"account_id": "acc_001", "amount": "6000", "date": "2026-12-20"},
            read=read,
            today=datetime.fromisoformat(f"{TODAY}T09:00:00+08:00").date(),
            user_id=USER,
            triggers=None,
            ledger=ReservationLedger(clock()),
            texts=(SAYS,),
            amounts=amounts(SAYS),
        )
    assert unavailable.value.code == "TOOL_UNAVAILABLE"

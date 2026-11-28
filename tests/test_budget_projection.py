"""预算日历推算内核（`docs/实施计划.md` S12.1）。

这些用例把口径钉死在确定性代码里：安全口径不含预计入账、预留到期当天释放、账户未知的账单
不计入余额、未终态扣款占用可支配、按月重复的月末对齐，以及 `verdict` 的三种结论。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from aurix_agent.budget import (
    Flow,
    Held,
    Snapshot,
    assess,
    money,
    occurrences,
    project,
)
from aurix_agent.budget.snapshot import next_on_or_after

D = Decimal
TODAY = date(2026, 11, 29)


def flow(
    *,
    date_: date,
    amount: str,
    direction: str = "out",
    monthly: bool = False,
    account: str = "acc",
    name: str = "房租",
) -> Flow:
    return Flow(
        id=f"f_{date_}{amount}",
        date=date_,
        amount=D(amount),
        account_id=account,
        name=name,
        source="澜台代扣",
        direction=direction,  # type: ignore[arg-type]
        monthly=monthly,
    )


def snapshot(**kwargs: object) -> Snapshot:
    base: dict[str, object] = {"today": TODAY, "accounts": {"acc": D("1000.00")}}
    base.update(kwargs)
    return Snapshot(**base)  # type: ignore[arg-type]


# ---------------- 发生日展开 ----------------


def test_monthly_flow_keeps_month_end_alignment() -> None:
    """每月 31 日的代扣：2 月落在月末，3 月又回到 31 日（每次都从原始日期推算）。"""
    rent = flow(date_=date(2026, 12, 31), amount="100", monthly=True)
    days = occurrences(rent, date(2027, 1, 15), date(2027, 4, 30))
    assert days == (
        date(2027, 1, 31),
        date(2027, 2, 28),
        date(2027, 3, 31),
        date(2027, 4, 30),
    )


def test_monthly_flow_on_leap_day_falls_on_february_29() -> None:
    rent = flow(date_=date(2028, 1, 31), amount="100", monthly=True)
    assert date(2028, 2, 29) in occurrences(rent, date(2028, 2, 1), date(2028, 2, 29))


def test_monthly_flow_crosses_the_year() -> None:
    salary = flow(date_=date(2026, 12, 15), amount="8000", direction="in", monthly=True)
    assert occurrences(salary, date(2026, 12, 20), date(2027, 2, 28)) == (
        date(2027, 1, 15),
        date(2027, 2, 15),
    )


def test_one_off_flow_outside_the_window_has_no_occurrence() -> None:
    bill = flow(date_=date(2026, 12, 10), amount="100")
    assert occurrences(bill, TODAY, date(2026, 12, 9)) == ()
    assert occurrences(bill, TODAY, date(2026, 12, 10)) == (date(2026, 12, 10),)


def test_next_on_or_after_rolls_a_stale_monthly_date_forward() -> None:
    assert next_on_or_after(date(2026, 12, 15), TODAY) == date(2026, 12, 15)
    # 银行的"下次扣款日"已经过去：按周期推算到不早于今天
    assert next_on_or_after(date(2026, 10, 20), TODAY) == date(2026, 12, 20)
    # 月末对齐：2 月没有 31 日
    assert next_on_or_after(date(2027, 1, 31), date(2027, 2, 1)) == date(2027, 2, 28)


# ---------------- 逐日推算 ----------------


def test_monthly_bill_is_charged_every_month_within_the_window() -> None:
    rent = flow(date_=date(2026, 12, 1), amount="300", monthly=True)
    days = project(snapshot(flows=(rent,)), "acc", date(2027, 2, 15))
    charged = [day.date for day in days if day.outgoing > D("0")]
    assert charged == [date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1)]
    assert days[-1].balance == D("100.00")


def test_projected_income_never_enters_the_safe_number() -> None:
    """没到账的工资只进展示口径（§10.7）：安全口径与不设固定收入时完全一样。"""
    salary = flow(date_=date(2026, 12, 10), amount="8000", direction="in", monthly=True)
    days = project(snapshot(flows=(salary,)), "acc", date(2026, 12, 20))
    on_payday = next(day for day in days if day.date == date(2026, 12, 10))
    after = next(day for day in days if day.date == date(2026, 12, 11))
    assert on_payday.spendable == D("1000.00") and after.spendable == D("1000.00")
    assert on_payday.income == D("8000.00")
    assert on_payday.spendable_with_income == D("9000.00")
    # 展示口径只在入账当天有效：第二天没有新的预计入账
    assert after.spendable_with_income == D("1000.00")
    assert on_payday.net == D("8000.00")


def test_hold_is_reserved_until_its_release_day() -> None:
    """预留按 remaining 占用可支配，到期释放日当天释放（与账本 expire_due 一致）。"""
    hold = Held(
        id="rsv_1", account_id="acc", name="交通备用金", amount=D("200.00"), until=date(2026, 12, 3)
    )
    days = project(snapshot(holds=(hold,)), "acc", date(2026, 12, 5))
    assert (days[0].reserved, days[0].spendable) == (D("200.00"), D("800.00"))
    # 到期前一天仍占用，且没有"释放"
    assert (days[3].reserved, days[3].released, days[3].spendable) == (
        D("200.00"),
        D("0.00"),
        D("800.00"),
    )
    # 到期当天释放：可支配回到全额，当天净额为正
    assert (days[4].reserved, days[4].released, days[4].spendable) == (
        D("0.00"),
        D("200.00"),
        D("1000.00"),
    )
    assert days[4].net == D("200.00")
    assert days[4].released_holds == (hold,)


def test_savings_installment_occupies_from_its_own_day_until_the_deadline() -> None:
    """自动存钱的一期就是一段 `[since, until)`：只减可支配、不减余额、不进当天净额。

    期次之间不重叠，所以"每天存 20"的合计等于"目标总额"，不会重复计（`docs/自动存钱设计.md` §3.2）。
    """
    deadline = date(2026, 12, 4)
    installments = tuple(
        Held(
            id=f"svp_1#{seq}",
            account_id="acc",
            name="买手机",
            amount=D("20.00"),
            until=deadline,
            since=date(2026, 11, 29) + timedelta(days=seq - 1),
        )
        for seq in (1, 2, 3)
    )
    days = project(snapshot(holds=installments), "acc", deadline)
    # 今天：只有第一期开始占用；`reserved` 只算资金预留，存钱单列（模型不会把两者说成一件事）
    assert (days[0].savings, days[0].savings_held, days[0].reserved, days[0].spendable) == (
        D("20.00"),
        D("20.00"),
        D("0.00"),
        D("980.00"),
    )
    # 余额不被存钱改变，当天净额也不受影响（这不是花掉）
    assert (days[0].balance, days[0].net) == (D("1000.00"), D("0.00"))
    # 三期末尾：三期合计 60 元被占住，仍然不重复计（当天只新增一期）
    assert (days[2].savings, days[2].savings_held, days[2].reserved, days[2].spendable) == (
        D("20.00"),
        D("60.00"),
        D("0.00"),
        D("940.00"),
    )
    # 截止日当天整体释放（与预留 until 同一口径）
    assert (days[-1].savings, days[-1].savings_held, days[-1].reserved, days[-1].spendable) == (
        D("0.00"),
        D("0.00"),
        D("0.00"),
        D("1000.00"),
    )


def test_savings_occupation_is_reported_separately_from_reservations() -> None:
    """预留与自动存钱都占可支配，但数量分开报：`reserved` 只算预留，存钱进 `savings_held`。"""
    reserve = Held(
        id="rsv_1", account_id="acc", name="备用金", amount=D("100.00"), until=date(2026, 12, 5)
    )
    saving = Held(
        id="svp_1#1",
        account_id="acc",
        name="买手机",
        amount=D("200.00"),
        until=date(2026, 12, 3),
        since=TODAY,
    )
    day = project(snapshot(holds=(reserve, saving)), "acc", TODAY)[0]
    assert day.reserved == D("100.00")
    assert day.savings == D("200.00") and day.savings_held == D("200.00")
    assert day.spendable == D("700.00")  # 两者合计 300 元仍然要从可支配里扣掉


def test_unmapped_bill_shows_but_does_not_touch_the_account_balance() -> None:
    """扣款账户未知的账单列在日历上，但不计入该账户的余额（与前端 forecast 同一口径）。"""
    bill = flow(date_=date(2026, 12, 1), amount="25", account="")
    day = project(snapshot(flows=(bill,)), "acc", date(2026, 12, 1))[-1]
    assert day.date == date(2026, 12, 1)
    assert (day.outgoing, day.balance, day.spendable) == (D("0.00"), D("1000.00"), D("1000.00"))
    assert day.scheduled_out == D("25.00") and day.net == D("-25.00")
    assert day.unmapped_outflows == (bill,)


def test_pending_debits_take_away_spendable() -> None:
    """无 fund_from 的未终态扣款占用可支配（§17.3 的 Aurix 可用口径）。"""
    days = project(snapshot(pending={"acc": D("300.00")}), "acc", TODAY)
    assert days[0].pending == D("300.00")
    assert days[0].balance == D("1000.00") and days[0].spendable == D("700.00")


def test_other_accounts_do_not_pollute_the_projection() -> None:
    other = flow(date_=date(2026, 12, 1), amount="900", account="acc2")
    days = project(
        snapshot(flows=(other,), accounts={"acc": D("1000.00"), "acc2": D("5000.00")}), "acc", TODAY
    )
    assert days[0].outgoing == D("0.00") and days[0].spendable == D("1000.00")


# ---------------- 目标判定 ----------------


def test_verdict_ok_when_safe_number_already_covers_it() -> None:
    goal = assess(snapshot(), "acc", amount=D("600.00"), on=date(2026, 12, 20))
    assert goal.verdict == "ok"
    assert goal.available_on_target == D("1000.00")
    assert (goal.shortfall, goal.shortfall_with_income) == (D("0.00"), D("0.00"))
    assert goal.needs_income == ()
    assert goal.max_affordable == D("1000.00")


def test_verdict_needs_income_and_lists_the_income_it_depends_on() -> None:
    salary = flow(date_=date(2026, 12, 10), amount="8000", direction="in", monthly=True)
    goal = assess(
        snapshot(flows=(salary,)),
        "acc",
        amount=D("6000.00"),
        on=date(2026, 12, 20),
    )
    assert goal.verdict == "ok_with_income"
    assert goal.available_on_target == D("1000.00")
    assert goal.available_on_target_with_income == D("9000.00")
    assert goal.shortfall == D("5000.00") and goal.shortfall_with_income == D("0.00")
    assert [f.id for f in goal.needs_income] == [salary.id]
    # 可替代目标按安全口径给：不能把没到账的钱算成"那天最多能拿出多少"
    assert goal.max_affordable == D("1000.00")


def test_verdict_short_when_both_numbers_fall_behind() -> None:
    salary = flow(date_=date(2026, 12, 10), amount="1000", direction="in", monthly=True)
    goal = assess(snapshot(flows=(salary,)), "acc", amount=D("6000.00"), on=date(2026, 12, 20))
    assert goal.verdict == "short"
    assert (goal.shortfall, goal.shortfall_with_income) == (D("5000.00"), D("4000.00"))


def test_lowest_point_before_the_target_is_reported() -> None:
    rent = flow(date_=date(2026, 12, 1), amount="1200", monthly=True)
    goal = assess(snapshot(flows=(rent,)), "acc", amount=D("100.00"), on=date(2026, 12, 20))
    assert goal.min_available == D("-200.00")
    assert goal.min_available_date == date(2026, 12, 1)
    assert goal.verdict == "short"  # 目标日当天已经欠着钱，更拿不出这 100


def test_earliest_date_when_only_the_amount_is_known() -> None:
    """只给金额：在窗口里找最早够用的那天（这里靠预留到期释放把钱还回可支配）。"""
    hold = Held(
        id="rsv_1", account_id="acc", name="备用金", amount=D("300.00"), until=date(2026, 12, 4)
    )
    goal = assess(snapshot(holds=(hold,)), "acc", amount=D("900.00"))
    assert goal.earliest_date == date(2026, 12, 4)
    assert goal.target == date(2026, 12, 4)
    assert goal.verdict == "ok"


def test_earliest_date_is_none_when_the_window_never_affords_it() -> None:
    goal = assess(snapshot(), "acc", amount=D("5000.00"))
    assert goal.earliest_date is None
    assert goal.verdict == "short"
    # 没找到就落到窗口末端：今天 + 366 天
    assert goal.target == date(2026, 11, 29) + timedelta(days=366)
    assert goal.horizon_days == 366


def test_date_only_reports_the_ceiling_without_a_verdict() -> None:
    goal = assess(snapshot(), "acc", on=date(2026, 12, 3))
    assert goal.verdict is None
    assert goal.amount is None
    assert goal.max_affordable == D("1000.00")
    assert (goal.shortfall, goal.shortfall_with_income) == (D("0.00"), D("0.00"))
    assert len(goal.days) == 5  # 含今天到目标日


def test_target_date_and_amount_are_both_required() -> None:
    with pytest.raises(ValueError):
        assess(snapshot(), "acc")


def test_past_and_too_far_dates_are_refused() -> None:
    with pytest.raises(ValueError):
        assess(snapshot(), "acc", amount=D("1"), on=date(2026, 11, 28))
    with pytest.raises(ValueError):
        assess(snapshot(), "acc", amount=D("1"), on=date(2028, 1, 1))
    with pytest.raises(ValueError):
        project(snapshot(), "acc", date(2028, 1, 1))


def test_unknown_account_is_refused() -> None:
    with pytest.raises(KeyError):
        project(snapshot(), "acc_999", TODAY)


def test_money_is_always_two_decimals() -> None:
    assert money(D("8000")) == "8000.00"
    assert money(D("68.5")) == "68.50"
    assert money(D("0")) == "0.00"


# ---------------- 与页面同口径（前端 `forecast()` 的样例数据） ----------------


def test_demo_calendar_numbers_match_the_frontend_fixture() -> None:
    """把 `web/tests/cashCalendar.test.ts` 的样例数据在 Python 侧再算一遍。

    页面（TS `forecast`）与对话（本内核）必须逐日算出同样的数字，否则同一个日历会有两套结论。
    """
    data = Snapshot(
        today=date(2026, 11, 29),
        accounts={"demo": D("4640")},
        holds=(
            Held(
                id="travel",
                account_id="demo",
                name="交通备用金",
                amount=D("200"),
                until=date(2026, 12, 3),
            ),
        ),
        flows=(
            flow(date_=date(2026, 12, 1), amount="3800", account="demo", name="房租"),
            flow(date_=date(2026, 12, 3), amount="1260", account="demo", name="信用卡还款"),
            flow(date_=date(2026, 12, 5), amount="68", account="demo", name="会员续费"),
            flow(
                date_=date(2026, 12, 10), amount="8000", direction="in", account="demo", name="工资"
            ),
        ),
    )
    days = project(data, "demo", date(2026, 12, 28))
    by_day = {day.date: day for day in days}
    assert (by_day[date(2026, 12, 1)].balance, by_day[date(2026, 12, 1)].reserved) == (
        D("840"),
        D("200"),
    )
    assert by_day[date(2026, 12, 1)].spendable == D("640")
    assert by_day[date(2026, 12, 3)].balance == D("-420") and by_day[
        date(2026, 12, 3)
    ].released == D("200")
    assert by_day[date(2026, 12, 3)].net == D("-1060")
    # 一笔预留只在一个日期上出现：释放日的次日既不再占用，也没有"释放"
    assert all(
        day.released == D("0") and day.reserved == D("0")
        for day in days
        if day.date > date(2026, 12, 3)
    )
    # 预计入账只进当天净额与展示口径：工资当天到账，安全口径仍是账户里的钱（-488）
    payday = by_day[date(2026, 12, 10)]
    assert payday.net == D("8000") and payday.spendable == D("-488")
    assert payday.spendable_with_income == D("7512")

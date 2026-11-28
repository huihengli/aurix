"""自动存钱的分摊算法单测（`docs/自动存钱设计.md` §3.1）。

分摊结果只能由 `savings/planner.py` 算：目标日、每期金额、期数、末期补差都是确定性代码，
大模型交不进这些值（它只能交目标金额、截止日、账户与用途）。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from aurix_agent.savings import MAX_DAYS, schedule
from aurix_agent.savings.planner import SavingsError


def _sched(today: date, days: int, target: str, cadence: int = 1) -> list[tuple[str, str]]:
    s = schedule(today, today + timedelta(days=days), Decimal(target), cadence)
    return [(i.due_date.isoformat(), f"{i.amount:.2f}") for i in s.items]


def test_ten_days_two_hundred_is_twenty_a_day() -> None:
    """用户那句"十天之后我要攒出 200 元，每天扣 20"：10 期、每期 20、末期也在截止日之前。"""
    today = date(2026, 11, 1)
    s = schedule(today, today + timedelta(days=10), Decimal("200"))
    assert s.count == 10 and s.per_amount == Decimal("20.00")
    assert s.last_amount == Decimal("20.00") and s.total == Decimal("200.00")
    assert s.items[0].due_date == today
    assert s.items[-1].due_date == date(2026, 11, 10)  # 截止日当天已攒满、占用已释放
    assert all(i.due_date < s.deadline for i in s.items)


def test_last_installment_absorbs_the_rounding_remainder() -> None:
    """向上取整到分，末期补差：6000 / 19 期 = 每期 315.79，末期 315.78。"""
    today = date(2026, 11, 1)
    s = schedule(today, date(2026, 11, 20), Decimal("6000"))
    assert s.count == 19
    assert f"{s.per_amount:.2f}" == "315.79" and f"{s.last_amount:.2f}" == "315.78"
    assert s.total == Decimal("6000.00")


def test_tiny_target_falls_back_to_floor_when_ceiling_overshoots() -> None:
    """0.10 元 9 期：向上取整会把末期压成负数，改用向下取整（末期变大）。"""
    s = schedule(date(2026, 11, 1), date(2026, 11, 10), Decimal("0.10"))
    assert s.count == 9
    assert f"{s.per_amount:.2f}" == "0.01" and f"{s.last_amount:.2f}" == "0.02"
    assert s.total == Decimal("0.10")


def test_cadence_days_spreads_the_dates() -> None:
    """每 3 天存一次：期数 = ceil(天数 / 3)，日期等差，末期仍在截止日之前。"""
    today = date(2026, 11, 1)
    s = schedule(today, today + timedelta(days=10), Decimal("400"), 3)
    assert s.count == 4
    assert [i.due_date.isoformat() for i in s.items] == [
        "2026-11-01",
        "2026-11-04",
        "2026-11-07",
        "2026-11-10",
    ]
    assert s.total == Decimal("400.00")


def test_single_installment_when_the_deadline_is_tomorrow() -> None:
    today = date(2026, 11, 1)
    s = schedule(today, today + timedelta(days=1), Decimal("1000"))
    assert s.count == 1 and s.per_amount == Decimal("1000.00")


@pytest.mark.parametrize(
    ("days", "target", "cadence", "code"),
    [
        (0, "200", 1, "DATE_INVALID"),  # 截止日就是今天：一次性，改走资金预留
        (-1, "200", 1, "DATE_INVALID"),
        (MAX_DAYS + 1, "200", 1, "DATE_INVALID"),  # 超过 366 天
        (10, "200", 0, "ARG_INVALID"),
        (10, "200", 31, "ARG_INVALID"),
        (10, "20000", 1, "AMOUNT_TOO_LARGE"),  # 每期 2000 > 单期上限 1000
        (10, "0", 1, "AMOUNT_INVALID"),
        (10, "0.001", 1, "AMOUNT_INVALID"),  # 不是两位小数
    ],
)
def test_rejects_what_it_cannot_split(days: int, target: str, cadence: int, code: str) -> None:
    today = date(2026, 11, 1)
    with pytest.raises(SavingsError) as e:
        schedule(today, today + timedelta(days=days), Decimal(target), cadence)
    assert e.value.code == code


def test_max_horizon_is_allowed() -> None:
    today = date(2026, 11, 1)
    s = schedule(today, today + timedelta(days=MAX_DAYS), Decimal("366"))
    assert s.count == MAX_DAYS
    assert f"{s.per_amount:.2f}" == "1.00"


def test_every_installment_never_exceeds_the_cap() -> None:
    """单期上限既挡每期金额，也挡末期：目标 1000.01 元两期会被拒（末期 500 元左右不会超）。"""
    today = date(2026, 11, 1)
    s = schedule(today, today + timedelta(days=2), Decimal("1000.01"))
    assert s.count == 2 and s.per_amount <= Decimal("1000.00")
    assert s.total == Decimal("1000.01")
    with pytest.raises(SavingsError) as e:
        schedule(today, today + timedelta(days=1), Decimal("1000.01"))
    assert e.value.code == "AMOUNT_TOO_LARGE"

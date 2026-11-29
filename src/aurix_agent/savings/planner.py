"""分期分摊：把"某个日子攒出某笔钱"拆成逐期金额与日期（纯函数，无 I/O）。

`docs/自动存钱设计.md` §3.1。**分摊结果只能由这里算**，大模型提交的只有"目标金额 + 截止日 +
付款账户 + 用途（+ 可选每 N 天）"，每期金额、期数、日期一律不接受模型填写（`savings/planner.py`
是确定性的，`plan/local_rules.py` 会把多写的 `per_amount` 判成 `ARG_UNKNOWN`）。

口径（逐条单测，改这里要同时改文档）：

- 首期落在**今天**，之后每 `cadence_days` 天一期，末期最迟是 `deadline - 1`——目标日当天这笔钱
  已经攒满、占用也已经释放，日历上与用户在银行看到的余额对得上；
- 每期向上取整到分，**末期补差**（可能少几分钱）；向上取整后末期不为正时改用向下取整（末期变大）；
- 单期上限 1000 元（与赛题日累计阈值同值，防止本地账本变成绕过风控的通道）、期限 ≤ 366 天。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
MAX_DAYS = 366  # 与 reserve.ledger.MAX_DAYS、budget.MAX_HORIZON_DAYS 一致
MAX_CADENCE_DAYS = 30
MAX_PER_INSTALLMENT = Decimal("1000.00")
MIN_PER_INSTALLMENT = CENT


class SavingsError(Exception):
    """分摊算不出来：错误码与网关的 `tool_error` 约定一致，文案给大模型回来问用户。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class InstallmentPlan:
    seq: int  # 1 起
    due_date: date
    amount: Decimal


@dataclass(frozen=True)
class Schedule:
    """一份分期日程：总额、每期、期数与逐期日期。"""

    start: date
    deadline: date
    target: Decimal
    cadence_days: int
    per_amount: Decimal
    last_amount: Decimal
    items: tuple[InstallmentPlan, ...]

    @property
    def count(self) -> int:
        return len(self.items)

    @property
    def total(self) -> Decimal:
        return sum((item.amount for item in self.items), ZERO)


def money(value: Decimal) -> str:
    """对外金额：两位小数的字符串（与 `triggers.store.money` 同一写法）。"""
    return f"{value.quantize(CENT):.2f}"


def schedule(today: date, deadline: date, target: Decimal, cadence_days: int = 1) -> Schedule:
    """把 `target` 分摊到今天到 `deadline` 之间的若干期。算不出来时抛 `SavingsError`。"""
    if not target.is_finite() or target <= ZERO or target != target.quantize(CENT):
        raise SavingsError("AMOUNT_INVALID", "目标金额须大于 0 且最多两位小数")
    if isinstance(cadence_days, bool) or not isinstance(cadence_days, int):
        raise SavingsError("ARG_INVALID", "cadence_days 须为整数")
    if not 1 <= cadence_days <= MAX_CADENCE_DAYS:
        raise SavingsError("ARG_INVALID", f"每 N 天存一次的 N 须在 1–{MAX_CADENCE_DAYS} 之间")
    if deadline <= today:
        raise SavingsError(
            "DATE_INVALID", "这个日期就在今天或更早，攒不出钱来；当天就要用的钱请改成资金预留"
        )
    days = (deadline - today).days
    if days > MAX_DAYS:
        raise SavingsError("DATE_INVALID", f"最多只能攒 {MAX_DAYS} 天以内的目标")

    count = (days + cadence_days - 1) // cadence_days
    per = (target / count).quantize(CENT, rounding=ROUND_CEILING)
    last = target - per * (count - 1)
    if last <= ZERO:  # 向上取整把末期抹平了：改成向下取整，末期变大
        per = (target / count).quantize(CENT, rounding=ROUND_FLOOR)
        last = target - per * (count - 1)
    if per > MAX_PER_INSTALLMENT:
        raise SavingsError(
            "AMOUNT_TOO_LARGE",
            f"每期要存 {money(per)} 元，超过单期上限 {money(MAX_PER_INSTALLMENT)} 元；"
            "把期限拉长一些，或改成资金预留",
        )
    if per < MIN_PER_INSTALLMENT:
        raise SavingsError("AMOUNT_INVALID", "分摊到每期不足 0.01 元，请把目标金额调大一些")

    items = tuple(
        InstallmentPlan(
            seq=i + 1,
            due_date=today + timedelta(days=i * cadence_days),
            amount=last if i == count - 1 else per,
        )
        for i in range(count)
    )
    return Schedule(
        start=today,
        deadline=deadline,
        target=target,
        cadence_days=cadence_days,
        per_amount=per,
        last_amount=last,
        items=items,
    )

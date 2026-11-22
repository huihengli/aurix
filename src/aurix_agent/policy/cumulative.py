"""日累计（`docs/Agent架构设计.md` §4.2）。

    累计 = Σ get_balance.today_transferred_out（各账户）
         + 今日已执行的商户支付（list_transactions 当日 out、category=other）
         + 本会话尚未终态的转账/支付 prepare 金额
         + 本用户其它会话尚未终态的转账/支付 prepare 金额（`policy/inflight.py`）
         + 本计划内全部转账/支付节点金额

大于 1000 即红色。计划内的每一笔都按"整个计划合计"判定，所以拆单（3×400）与 DAG 内多笔
全部升红；`today_transferred_out` 来自澜台，自然覆盖其它会话里已执行的转账；其它会话里
已 prepare、尚未执行的金额由按用户共享的在途扣款表补上（跨会话累计）。
"今日"以银行时钟与银行时区为准。

银行数据有效期 1 分钟（`DailyBaseline.max_age`）；计划执行器在某笔转账/支付 EXECUTED 后
必须重新拉取，否则这笔既不在待处理表里、也还不在旧的基线里，会被漏算。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from aurix_agent.bank.registry import PendingOperations
from aurix_agent.policy.catalog import tool_meta
from aurix_agent.policy.tiers import DAILY_THRESHOLD
from aurix_common.clock import Clock

ZERO = Decimal("0")
BASELINE_MAX_AGE = timedelta(minutes=1)

# 商户支付在流水里的形态：direction=out、category=other（澜台 payments.execute）。
# 线下刷卡也是这一类，同样算作商户支付；代扣（autopay）、理财（wealth_out）不计入。
MERCHANT_CATEGORY = "other"


def _money(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() and d >= 0 else None


def sum_transferred_out(balances: Iterable[Mapping[str, Any]]) -> Decimal:
    """各账户 get_balance 的 today_transferred_out 之和；字段缺失或不合法时报错，不当作 0。"""
    total = ZERO
    for b in balances:
        v = _money(b.get("today_transferred_out"))
        if v is None:
            raise ValueError("get_balance 缺少 today_transferred_out")
        total += v
    return total


def merchant_paid_today(transactions: Iterable[Mapping[str, Any]], today: date) -> Decimal:
    """当日（银行日期）已执行的商户支付合计。流水时间带银行偏移，直接取其日期。"""
    total = ZERO
    for t in transactions:
        if t.get("direction") != "out" or t.get("category") != MERCHANT_CATEGORY:
            continue
        try:
            at = datetime.fromisoformat(str(t.get("occurred_at")))
        except ValueError:
            continue
        amount = _money(t.get("amount"))
        if at.date() == today and amount is not None:
            total += amount
    return total


@dataclass(frozen=True)
class DailyBaseline:
    """一次从澜台读到的当日已发生金额。"""

    transferred_out_today: Decimal
    merchant_paid_today: Decimal
    as_of: datetime  # 银行时间
    max_age: timedelta = BASELINE_MAX_AGE

    @property
    def bank_day(self) -> date:
        return self.as_of.date()

    def is_fresh(self, now: datetime) -> bool:
        return now.date() == self.bank_day and timedelta(0) <= now - self.as_of <= self.max_age


def pending_debits(pending: PendingOperations, exclude: Iterable[str] = ()) -> Decimal:
    """本会话 Aurix 发起、尚未终态的转账/支付金额。"""
    skip = set(exclude)
    total = ZERO
    for op in pending.active():
        meta = tool_meta(op.tool)
        if op.operation_id in skip or meta is None or not meta.counts_daily_cumulative:
            continue
        if op.amount is not None:
            total += op.amount
    return total


@dataclass(frozen=True)
class CumulativeBreakdown:
    transferred_out_today: Decimal
    merchant_paid_today: Decimal
    pending: Decimal
    plan: Decimal
    pending_elsewhere: Decimal = ZERO  # 本用户其它会话的在途金额

    @property
    def before(self) -> Decimal:
        """本计划之前已占用的部分。"""
        return (
            self.transferred_out_today
            + self.merchant_paid_today
            + self.pending
            + self.pending_elsewhere
        )

    @property
    def total(self) -> Decimal:
        return self.before + self.plan

    @property
    def is_red(self) -> bool:
        return self.total > DAILY_THRESHOLD

    def as_dict(self) -> dict[str, str]:
        """写审计用：分级明细。"""
        return {
            "transferred_out_today": str(self.transferred_out_today),
            "merchant_paid_today": str(self.merchant_paid_today),
            "pending": str(self.pending),
            "pending_elsewhere": str(self.pending_elsewhere),
            "plan": str(self.plan),
            "total": str(self.total),
            "threshold": str(DAILY_THRESHOLD),
        }


class StaleBaselineError(Exception):
    code = "CUMULATIVE_UNKNOWN"


def compute(
    baseline: DailyBaseline | None,
    clock: Clock,
    *,
    pending: PendingOperations,
    plan_amounts: Iterable[Decimal],
    exclude_pending: Iterable[str] = (),
    pending_elsewhere: Decimal = ZERO,
) -> CumulativeBreakdown:
    """计算日累计；基线缺失、过期或跨日时报错（调用方先 get_balance / list_transactions）。"""
    if baseline is None or not baseline.is_fresh(clock.now()):
        raise StaleBaselineError("日累计需要本轮最新的 get_balance 与当日流水")
    return CumulativeBreakdown(
        transferred_out_today=baseline.transferred_out_today,
        merchant_paid_today=baseline.merchant_paid_today,
        pending=pending_debits(pending, exclude_pending),
        plan=sum(plan_amounts, ZERO),
        pending_elsewhere=pending_elsewhere,
    )

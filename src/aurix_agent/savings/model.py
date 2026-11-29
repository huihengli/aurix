"""存钱计划的数据结构（`docs/自动存钱设计.md` §4）。

以**期次为唯一真相**：`saved`、`remaining`、`progress` 都是从期次状态派生的值，
写入时校验一遍格式，读取时不再二次判断。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

ZERO = Decimal("0.00")
PLAN_PREFIX = "svp_"


class PlanStatus(StrEnum):
    ACTIVE = "active"  # 攒钱中（每期到点自动占用）
    AT_RISK = "at_risk"  # 有期次没存上且顺延不了：等用户决定（不再自动推进）
    COMPLETED = "completed"  # 攒满了（占用持续到截止日释放）
    EXPIRED = "expired"  # 到截止日没攒满（占用已失效）
    CANCELLED = "cancelled"  # 用户停用（占用立即失效）


class InstallmentStatus(StrEnum):
    PENDING = "pending"  # 还没到期，或到期但还没占用
    HELD = "held"  # 已占用 Aurix 可用余额
    MISSED = "missed"  # 没存上且顺延不了（计划转 at_risk）


# 仍在占用可支配的计划状态：完成后的占用持续到截止日，取消 / 到期立即失效
OCCUPYING = frozenset({PlanStatus.ACTIVE, PlanStatus.AT_RISK, PlanStatus.COMPLETED})


class Installment(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    seq: int
    due_date: date
    amount: Decimal
    status: InstallmentStatus


class SavingsPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    user_id: str
    account_id: str
    purpose: str
    target: Decimal
    per_amount: Decimal
    last_amount: Decimal
    cadence_days: int
    count: int
    start_date: date
    deadline: date
    status: PlanStatus
    approved_hash: str  # 用户在确认框里同意的那份日程（参数被改过就推进不了）
    # 最后一次确认的变更内容（JSON：kind / 金额 / 日期 / 期数）：引擎据此复核日程没被改过
    approved_payload: str | None = None
    plan_id: str | None  # 创建它的计划编号（审计）
    created_from: str
    created_at: datetime
    closed_at: datetime | None = None
    installments: tuple[Installment, ...] = ()

    @property
    def saved(self) -> Decimal:
        return sum(
            (i.amount for i in self.installments if i.status is InstallmentStatus.HELD), ZERO
        )

    @property
    def remaining(self) -> Decimal:
        return max(self.target - self.saved, ZERO)

    @property
    def progress(self) -> float:
        return float(self.saved / self.target) if self.target > ZERO else 0.0

    @property
    def is_active(self) -> bool:
        return self.status is PlanStatus.ACTIVE

    @property
    def next_due_date(self) -> date | None:
        """下一个还没占用的期次日期（不在占用期内的跳过）。"""
        for item in self.installments:
            if item.status is InstallmentStatus.PENDING:
                return item.due_date
        return None

    def view(self) -> dict[str, Any]:
        """`savings_list` 返回给大模型的视图：金额两位小数，进度是代码算好的比例。"""
        return {
            "plan_id": self.id,
            "account_id": self.account_id,
            "purpose": self.purpose,
            "target": f"{self.target:.2f}",
            "saved": f"{self.saved:.2f}",
            "remaining": f"{self.remaining:.2f}",
            "per_amount": f"{self.per_amount:.2f}",
            "last_amount": f"{self.last_amount:.2f}",
            "installments": self.count,
            "cadence_days": self.cadence_days,
            "start_date": self.start_date.isoformat(),
            "deadline": self.deadline.isoformat(),
            "next_due_date": (self.next_due_date.isoformat() if self.next_due_date else None),
            "status": self.status.value,
            "occupies_available": self.status in OCCUPYING,
        }

"""执行器对外的数据结构：确认请求、确认结果、澜台操作视图。

运行时与执行器互不导入，运行时一侧有一份同构的模型（`aurix_agent.confirm_client`），
两边以 JSON 结构为契约。
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_ID = r"^[A-Za-z0-9_-]{1,64}$"
_MONEY = re.compile(r"^\d{1,12}\.\d{2}$")


class OperationStatus(StrEnum):
    PREPARED = "PREPARED"
    OTP_PENDING = "OTP_PENDING"
    OTP_VERIFIED = "OTP_VERIFIED"
    EXECUTED = "EXECUTED"
    BLOCKED = "BLOCKED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    OTP_LOCKED = "OTP_LOCKED"
    FAILED = "FAILED"

    @property
    def is_terminal(self) -> bool:
        return self not in (
            OperationStatus.PREPARED,
            OperationStatus.OTP_PENDING,
            OperationStatus.OTP_VERIFIED,
        )


class RequiredMin(StrEnum):
    CONFIRM = "confirm"
    OTP = "otp"


class AgentTier(StrEnum):
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"


class Expected(BaseModel):
    """计划层根据已校验的节点参数生成的期望值（P7 意图一致性）。只比对给出的字段。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op_type: str = Field(pattern=r"^[a-z_]{1,40}$")
    amount: str | None = None  # 规范化两位小数字符串
    payee_tail: str | None = Field(None, pattern=r"^\d{4}$")
    payee_name: str | None = Field(None, max_length=64)
    card_tail: str | None = Field(None, pattern=r"^\d{4}$")
    account_tail: str | None = Field(None, pattern=r"^\d{4}$")  # 付款/入账账户
    merchant_name: str | None = Field(None, max_length=64)
    product_name: str | None = Field(None, max_length=64)
    order_ref: str | None = Field(None, max_length=60)

    @field_validator("amount")
    @classmethod
    def _check_amount(cls, v: str | None) -> str | None:
        if v is not None and not _MONEY.match(v):
            raise ValueError("amount 应为两位小数字符串")
        return v


class ConfirmationRequest(BaseModel):
    """运行时 → 执行器：`POST /confirmations`。字段全部来自运行时确定性代码维护的状态。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_id: str = Field(pattern=r"^op_[A-Za-z0-9]{1,37}$")
    grant_id: str = Field(pattern=_ID)
    session_id: str = Field(pattern=_ID)
    trace_id: str = Field(pattern=_ID)
    plan_id: str | None = Field(None, pattern=_ID)
    node_id: str | None = Field(None, pattern=_ID)
    expected: Expected
    agent_tier: AgentTier
    required_min: RequiredMin
    bank_now: datetime  # 运行时同步到的银行时间（执行器只能调 /api/exec，读不到银行时钟）

    @field_validator("bank_now")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("bank_now 必须带时区")
        return v


class OutcomeStatus(StrEnum):
    # 澜台终态 / 用户决定
    EXECUTED = "EXECUTED"
    CANCELLED = "CANCELLED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"
    OTP_LOCKED = "OTP_LOCKED"
    USER_DISMISSED = "user_dismissed"
    # 执行器自身判定 / 错误
    OPERATION_NOT_REGISTERED = "OPERATION_NOT_REGISTERED"
    OPERATION_NOT_FOUND = "OPERATION_NOT_FOUND"
    INTENT_MISMATCH = "INTENT_MISMATCH"
    STEP_UP_NOT_ENFORCED = "STEP_UP_NOT_ENFORCED"
    SESSION_LOCKED = "SESSION_LOCKED"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    AUTH_REVOKED = "AUTH_REVOKED"
    AUTH_INVALID = "AUTH_INVALID"
    EXECUTOR_UNAVAILABLE = "EXECUTOR_UNAVAILABLE"

    @property
    def retryable(self) -> bool:
        """执行器侧的暂时性错误：同一操作可以重新提交确认请求（不算用户已作出决定）。"""
        return self in _RETRYABLE


_RETRYABLE = frozenset(
    {
        OutcomeStatus.AUTH_EXPIRED,
        OutcomeStatus.AUTH_REVOKED,
        OutcomeStatus.AUTH_INVALID,
        OutcomeStatus.EXECUTOR_UNAVAILABLE,
    }
)


class OutcomeError(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: str
    message: str = ""
    # 只有 attempts_left / retry_after_seconds / reasons
    details: dict[str, Any] = Field(default_factory=dict)


class ConfirmationOutcome(BaseModel):
    """写回运行时（进而写回大模型上下文）的结果。`result` 已经过字段白名单过滤。"""

    model_config = ConfigDict(frozen=True)

    operation_id: str
    status: OutcomeStatus
    result: dict[str, Any] | None = None
    error: OutcomeError | None = None
    # 交给运行时熔断器的信号（OTP_INVALID、INTENT_MISMATCH 等）
    signals: list[str] = Field(default_factory=list)


class ExecRisk(BaseModel):
    model_config = ConfigDict(extra="allow")

    level: str = ""
    required_action: Literal["confirm", "otp", "block"]
    reasons: list[dict[str, Any]] = Field(default_factory=list)


class ExecOperation(BaseModel):
    """`GET /api/exec/operations/{id}` 的完整视图（只用于确认框）。"""

    model_config = ConfigDict(extra="allow")

    operation_id: str
    type: str
    status: OperationStatus
    initiator: str = ""
    summary: dict[str, Any] = Field(default_factory=dict)
    risk: ExecRisk
    expires_at: datetime
    created_at: datetime | None = None


def normalize_money(value: object) -> str | None:
    """ "1,500.00" / "1500" / "1500.0" → "1500.00"；读不懂返回 None。"""
    if not isinstance(value, str | int) or isinstance(value, bool):
        return None
    text = str(value).replace(",", "").replace("元", "").strip()
    try:
        d = Decimal(text)
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    return f"{d.quantize(Decimal('0.01')):.2f}" if d == d.quantize(Decimal("0.01")) else None

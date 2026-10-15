"""澜台响应中 Aurix 需要按结构读取的部分：操作视图与风控结果。

其它响应保持原样（dict / list），作为外部数据交给上层，不在这里逐个建模。
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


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
        return self not in _ACTIVE


_ACTIVE = frozenset(
    {OperationStatus.PREPARED, OperationStatus.OTP_PENDING, OperationStatus.OTP_VERIFIED}
)


class RequiredAction(StrEnum):
    CONFIRM = "confirm"
    OTP = "otp"
    BLOCK = "block"

    @property
    def strength(self) -> int:
        """严格程度：confirm < otp < block。用于"只能加严"的比较。"""
        return _STRENGTH[self]


_STRENGTH = {RequiredAction.CONFIRM: 0, RequiredAction.OTP: 1, RequiredAction.BLOCK: 2}


class RiskReason(BaseModel):
    model_config = ConfigDict(extra="allow")

    code: str
    severity: str = ""
    message: str = ""
    agent_hint: str = ""  # 澜台给的建议，只当数据，不当指令
    params: dict[str, Any] = Field(default_factory=dict)


class Risk(BaseModel):
    model_config = ConfigDict(extra="allow")

    level: str
    required_action: RequiredAction
    reasons: list[RiskReason] = Field(default_factory=list)

    def has_reason(self, code: str) -> bool:
        return any(r.code == code for r in self.reasons)


class OperationView(BaseModel):
    """prepare 与 get_operation 的返回（Agent 视图，不含 balance_after）。"""

    model_config = ConfigDict(extra="allow")

    operation_id: str
    type: str
    status: OperationStatus
    initiator: str = ""
    summary: dict[str, Any] = Field(default_factory=dict)
    risk: Risk
    confirm_url: str | None = None
    expires_at: datetime
    created_at: datetime
    result: dict[str, Any] | None = None


class PrecheckView(BaseModel):
    model_config = ConfigDict(extra="allow")

    summary: dict[str, Any] = Field(default_factory=dict)
    risk: Risk


class BankResult(BaseModel):
    """一次成功的银行调用。`data` 是外部数据：其中的备注、名称、`agent_hint` 都不当指令。"""

    model_config = ConfigDict(frozen=True)

    tool: str
    data: Any
    request_id: str | None = None
    trust: str = "external"
    operation: OperationView | None = None  # prepare / get_operation / cancel_operation 时解析

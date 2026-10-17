"""运行时一侧的确认数据结构，与执行器 `aurix_executor.models` / `approvals` 以 JSON 为契约同构。

两个包互不导入（进程隔离），所以各自维护一份；字段改动要两边一起改。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Expected(BaseModel):
    """P7 意图一致性的期望值：由已校验的节点参数生成，不来自大模型的自由文本。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op_type: str
    amount: str | None = None
    payee_tail: str | None = None
    payee_name: str | None = None
    card_tail: str | None = None
    account_tail: str | None = None
    merchant_name: str | None = None
    product_name: str | None = None
    order_ref: str | None = None


class OutcomeStatus(StrEnum):
    EXECUTED = "EXECUTED"
    CANCELLED = "CANCELLED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"
    OTP_LOCKED = "OTP_LOCKED"
    USER_DISMISSED = "user_dismissed"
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
    def user_declined(self) -> bool:
        """用户拒绝或关闭：除非用户再次主动提出，不得重新发起同一操作。"""
        return self in (OutcomeStatus.CANCELLED, OutcomeStatus.USER_DISMISSED)


class OutcomeError(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: str
    message: str = ""
    details: dict[str, Any] = Field(default_factory=dict)


class ConfirmationOutcome(BaseModel):
    """执行器写回的结果：已按 Agent 视图裁剪并经白名单过滤，可以进入大模型上下文。"""

    model_config = ConfigDict(frozen=True, extra="ignore")

    operation_id: str
    status: OutcomeStatus
    result: dict[str, Any] | None = None
    error: OutcomeError | None = None
    signals: list[str] = Field(default_factory=list)

    @property
    def succeeded(self) -> bool:
        """只有 EXECUTED 才能对用户说"成功 / 已完成"。"""
        return self.status is OutcomeStatus.EXECUTED


AgentKind = Literal["agent_action", "plan_approval", "memory_write"]


class AgentOutcomeStatus(StrEnum):
    APPROVED = "APPROVED"
    CANCELLED = "CANCELLED"
    USER_DISMISSED = "user_dismissed"
    SESSION_LOCKED = "SESSION_LOCKED"
    EXECUTOR_UNAVAILABLE = "EXECUTOR_UNAVAILABLE"  # 运行时本地判定：执行器连不上


class AgentConfirmationOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    kind: AgentKind
    status: AgentOutcomeStatus
    approval_token: str | None = Field(None, repr=False)
    expires_at: datetime | None = None
    signals: list[str] = Field(default_factory=list)


class FundFrom(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    purpose: str
    amount: str


class AgentStep(BaseModel):
    """计划 / 单个直接生效操作的展示形式：工具名 + 已渲染成尾号形式的参数值。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    node_id: str
    tool: str
    params: dict[str, str] = Field(default_factory=dict)
    bank_confirm: bool = False
    otp: bool = False
    irreversible: bool = False
    fund_from: FundFrom | None = None


class WitnessReceipt(BaseModel):
    """执行器见证运行时审计链头后的回执：外部锚定要展示给用户记下的值。"""

    model_config = ConfigDict(frozen=True, extra="ignore")

    witnessed: bool
    executor_seq: int | None = None
    key_id: str | None = None  # 执行器本段审计的公钥指纹（授权接入时也给用户看过）
    checkpoint_seq: int | None = None
    checkpoint_hash: str | None = None  # 这次见证后签的检查点记录的哈希


def payload_hash(payload: Any) -> str:
    """规范化 JSON 的 sha256（与执行器同一算法）。核销时对**当前**参数重新计算。"""
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()

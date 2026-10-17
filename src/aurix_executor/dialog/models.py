"""确认框模型与 nonce。

确认框里只有两类内容：澜台完整视图里的数据（按模板渲染），以及执行器自己的固定文案。
不显示 `agent_hint`、大模型的解释或对话内容。渠道适配器（命令行、网页）只负责把这个模型画出来。
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

FIXED_NOTICE = "此操作由助手发起，只有你本人可以确认或拒绝"
OTP_HINT = "验证码已发送，请在澜台 App 中查看"
OTP_LENGTH = 6


class DialogKind(StrEnum):
    BANK_OPERATION = "bank_operation"
    AGENT_ACTION = "agent_action"
    PLAN_APPROVAL = "plan_approval"
    MEMORY_WRITE = "memory_write"


class DialogState(StrEnum):
    AWAITING_USER = "awaiting_user"
    PROCESSING = "processing"  # 有一个后端请求在途
    CLOSED = "closed"


class DialogRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str
    value: str
    # 助手填写的自由文本（附言、备注名、用途…）：标签已带"（助手填写）"，UI 应另加样式区分
    free_text: bool = False


class DialogRisk(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: str
    severity: str  # 拦截 / 高 / 中 / 低
    message: str  # 澜台 risk.reasons[].message 原文，不截断


class DialogStep(BaseModel):
    """计划确认框里的一步。"""

    model_config = ConfigDict(frozen=True)

    title: str
    rows: list[DialogRow] = Field(default_factory=list)
    # 固定文案：之后还需银行确认、需验证码、不可撤销…
    notes: list[str] = Field(default_factory=list)


class Dialog(BaseModel):
    """`GET /ui/dialogs/{id}` 返回给确认 UI 的模型。"""

    confirmation_id: str
    kind: DialogKind
    state: DialogState
    title: str
    notice: str = FIXED_NOTICE
    style: str = "normal"  # normal / urgent（紧急冻结的一键确认样式）
    rows: list[DialogRow] = Field(default_factory=list)
    risks: list[DialogRisk] = Field(default_factory=list)
    steps: list[DialogStep] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    requires_otp: bool = False
    otp_length: int = OTP_LENGTH
    otp_hint: str | None = None
    attempts_left: int | None = None
    message: str | None = None  # 框内提示（验证码错误、请稍后再试…），固定模板
    expires_at: datetime
    remaining_seconds: int
    nonce: str | None = None  # 仅在等待用户操作时给出
    closed_status: str | None = None


def new_nonce() -> str:
    return secrets.token_urlsafe(24)


def nonce_hash(nonce: str) -> str:
    """审计只记 nonce 的哈希。"""
    return hashlib.sha256(nonce.encode()).hexdigest()[:16]


def content_hash(dialog: Dialog) -> str:
    """显示内容的哈希（不含 nonce、倒计时与状态），审计用来证明"用户看到了什么"。"""
    body = dialog.model_dump(
        mode="json",
        include={"kind", "title", "notice", "rows", "risks", "steps", "notes", "requires_otp"},
    )
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()

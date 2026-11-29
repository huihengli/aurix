"""Agent 侧确认与放行凭证（确认执行器设计 §15）。

银行操作以外"需要用户点头"的三类确认也走执行器的确认框：
- `agent_action`：黄色直接生效操作（冻结、关开关、调低额度、收款人管理、Aurix 预留创建 / 释放）；
- `plan_approval`：含多个写节点的计划；
- `memory_write`：写入长期记忆。

确认框内容只来自执行器的模板：运行时传工具名 + 已渲染成尾号形式的参数值，
标题、标签、说明文字都由执行器决定，大模型写的文字（包括计划的 goal）进不来。

用户点确认后签发一次性放行凭证：
`ApprovalToken = HMAC(executor_secret,
                      kind | grant | session | plan | node | payload_hash | nonce | expires_at)`。
计划执行器调用对应接口或写记忆之前，拿凭证和**当前**参数哈希来 `POST /approvals/verify` 核销：
哈希不一致、过期、已用过、伪造一律失败。密钥只在执行器进程内（每次启动重新生成），
运行时只能核销，无法自己生成。`plan_approval` 凭证对计划里的每个节点各可核销一次。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from aurix_common.clock import Clock
from aurix_executor.audit import AuditLog
from aurix_executor.breaker import ExecutorBreaker
from aurix_executor.dialog import (
    Dialog,
    DialogKind,
    DialogRow,
    DialogState,
    DialogStep,
    content_hash,
    new_nonce,
    nonce_hash,
)
from aurix_executor.dialog.templates import (
    AGENT_ACTION_TOOLS,
    FREE_TEXT_NOTE,
    INCOME_NOTICE,
    MEMORY_LABELS,
    NOTE_BANK_CONFIRM,
    NOTE_BANK_OTP,
    NOTE_IRREVERSIBLE,
    PARAM_LABELS,
    PLAN_STEP_TOOLS,
    RESERVE_CREATE_NOTICE,
    SAVINGS_ADJUST_NOTICE,
    SAVINGS_CANCEL_NOTICE,
    SAVINGS_CREATE_NOTICE,
    SCHEDULE_NOTICE,
    TemplateError,
    check_value,
    format_money,
    has_free_text,
    param_rows,
)
from aurix_executor.workflow import DialogActionError, UserAction

_ID = r"^[A-Za-z0-9_-]{1,64}$"
TOKEN_PREFIX = "apv_"  # noqa: S105 放行凭证前缀，不是密钥
# 凭证有效期：单个操作 / 记忆在确认后 5 分钟内使用；计划要覆盖各步骤的银行确认
TOKEN_TTL = {
    "agent_action": timedelta(minutes=5),
    "memory_write": timedelta(minutes=5),
    "plan_approval": timedelta(minutes=30),
}
PLAN_NOTICE = "确认后按顺序执行；需要银行确认的步骤会再单独弹出确认框"

Kind = Literal["agent_action", "plan_approval", "memory_write"]
# 凭证与确认框的有效期是相对时长，用执行器自己的单调时钟计时：运行时报的 bank_now 影响不到它们
Monotonic = Callable[[], float]


class FundFrom(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    purpose: str = Field(min_length=1, max_length=40)  # 预留用途：来自用户原话
    amount: str = Field(pattern=r"^\d{1,12}\.\d{2}$")


class AgentStep(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    node_id: str = Field(pattern=_ID)
    tool: str = Field(pattern=r"^[a-z_]{1,40}$")
    params: dict[str, str] = Field(default_factory=dict, max_length=12)
    bank_confirm: bool = False  # 之后还要走银行确认框
    otp: bool = False  # 银行确认时需要验证码
    irreversible: bool = False
    fund_from: FundFrom | None = None


class AgentConfirmationRequest(BaseModel):
    """运行时 → 执行器：`POST /agent-confirmations`。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Kind
    grant_id: str = Field(pattern=_ID)
    session_id: str = Field(pattern=_ID)
    trace_id: str = Field(pattern=_ID)
    plan_id: str | None = Field(None, pattern=_ID)
    node_id: str | None = Field(None, pattern=_ID)
    steps: list[AgentStep] = Field(default_factory=list, max_length=12)
    memory: dict[str, str] | None = None
    payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    ttl_seconds: int = Field(120, ge=30, le=300)
    urgent: bool = False  # 紧急冻结：一键确认样式
    bank_now: datetime  # 只写审计；执行器不据此调整时钟

    @field_validator("bank_now")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("bank_now 必须带时区")
        return v

    @model_validator(mode="after")
    def _shape(self) -> AgentConfirmationRequest:
        if self.kind == "agent_action":
            if len(self.steps) != 1 or self.memory is not None:
                raise ValueError("agent_action 只能有一个步骤")
            if self.steps[0].tool not in AGENT_ACTION_TOOLS:
                raise ValueError("该工具不走 agent_action 确认")
            if self.node_id is None or self.steps[0].node_id != self.node_id:
                raise ValueError("node_id 与步骤不一致")
        elif self.kind == "plan_approval":
            if not self.steps or self.memory is not None or self.plan_id is None:
                raise ValueError("plan_approval 需要 plan_id 和步骤")
            if any(s.tool not in PLAN_STEP_TOOLS for s in self.steps):
                raise ValueError("计划里有不支持的工具")
            if len({s.node_id for s in self.steps}) != len(self.steps):
                raise ValueError("计划里有重复的 node_id")
        elif self.memory is None or self.steps:
            raise ValueError("memory_write 只能带 memory")
        return self


class AgentOutcomeStatus(StrEnum):
    APPROVED = "APPROVED"
    CANCELLED = "CANCELLED"
    USER_DISMISSED = "user_dismissed"
    SESSION_LOCKED = "SESSION_LOCKED"


class AgentConfirmationOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Kind
    status: AgentOutcomeStatus
    approval_token: str | None = None
    expires_at: datetime | None = None  # 凭证有效期
    signals: list[str] = Field(default_factory=list)


class VerifyRequest(BaseModel):
    """`POST /approvals/verify`：核销放行凭证。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    token: str = Field(max_length=2000)
    kind: Kind
    session_id: str = Field(pattern=_ID)
    plan_id: str | None = Field(None, pattern=_ID)
    node_id: str | None = Field(None, pattern=_ID)
    payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class VerifyResult(BaseModel):
    valid: bool
    code: str  # OK / TOKEN_INVALID / TOKEN_EXPIRED / TOKEN_USED / PAYLOAD_MISMATCH / SCOPE_MISMATCH


def payload_hash(payload: Any) -> str:
    """规范化 JSON 的 sha256。运行时一侧有同样的实现（两边以此为契约）。"""
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class ApprovalSigner:
    """放行凭证的签发与核销。密钥每次进程启动重新生成，重启后旧凭证全部失效。"""

    def __init__(
        self,
        clock: Clock,
        secret: bytes | None = None,
        monotonic: Monotonic = time.monotonic,
    ) -> None:
        self._clock = clock
        self._secret = secret or secrets.token_bytes(32)
        self._monotonic = monotonic
        self._used: set[str] = set()
        self._deadlines: dict[str, float] = {}  # nonce → 单调时钟截止时间

    def issue(self, req: AgentConfirmationRequest, grant_id: str) -> tuple[str, datetime]:
        ttl = TOKEN_TTL[req.kind]
        expires_at = self._clock.now() + ttl  # 只用于展示；判定看单调时钟截止时间
        nonce = secrets.token_hex(16)
        self._deadlines[nonce] = self._monotonic() + ttl.total_seconds()
        body = {
            "k": req.kind,
            "g": grant_id,
            "s": req.session_id,
            "p": req.plan_id,
            "n": req.node_id,
            "h": req.payload_hash,
            "nodes": [s.node_id for s in req.steps] if req.kind == "plan_approval" else [],
            "nonce": nonce,
            "exp": expires_at.isoformat(),
        }
        raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        sig = hmac.new(self._secret, raw, hashlib.sha256).hexdigest()
        return f"{TOKEN_PREFIX}{_b64(raw)}.{sig}", expires_at

    def verify(self, req: VerifyRequest, grant_id: str) -> VerifyResult:
        body = self._decode(req.token)
        if body is None:
            return VerifyResult(valid=False, code="TOKEN_INVALID")
        if (
            body.get("g") != grant_id
            or body.get("k") != req.kind
            or body.get("s") != req.session_id
        ):
            return VerifyResult(valid=False, code="SCOPE_MISMATCH")
        if body.get("p") != req.plan_id:
            return VerifyResult(valid=False, code="SCOPE_MISMATCH")
        if req.kind == "plan_approval":
            if req.node_id not in (body.get("nodes") or []):
                return VerifyResult(valid=False, code="SCOPE_MISMATCH")
        elif body.get("n") != req.node_id:
            return VerifyResult(valid=False, code="SCOPE_MISMATCH")
        if not hmac.compare_digest(str(body.get("h")), req.payload_hash):
            return VerifyResult(valid=False, code="PAYLOAD_MISMATCH")
        deadline = self._deadlines.get(str(body.get("nonce")))
        if deadline is None:  # 不是本进程签发的
            return VerifyResult(valid=False, code="TOKEN_INVALID")
        if self._monotonic() >= deadline:
            return VerifyResult(valid=False, code="TOKEN_EXPIRED")
        use_key = f"{body.get('nonce')}:{req.node_id if req.kind == 'plan_approval' else ''}"
        if use_key in self._used:
            return VerifyResult(valid=False, code="TOKEN_USED")
        self._used.add(use_key)
        return VerifyResult(valid=True, code="OK")

    def _decode(self, token: str) -> dict[str, Any] | None:
        if not token.startswith(TOKEN_PREFIX) or token.count(".") != 1:
            return None
        payload, sig = token[len(TOKEN_PREFIX) :].split(".")
        try:
            raw = _unb64(payload)
        except (binascii.Error, ValueError):
            return None
        expected = hmac.new(self._secret, raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        try:
            body = json.loads(raw)
        except ValueError:
            return None
        return body if isinstance(body, dict) else None


# ---------------- 确认会话 ----------------


@dataclass
class AgentConfirmation:
    id: str
    request: AgentConfirmationRequest
    user_id: str
    grant_id: str
    expires_at: datetime  # 展示用
    deadline: float  # 单调时钟截止时间，判定用
    dialog: Dialog
    nonce: str | None = None
    used_nonces: set[str] = field(default_factory=set)
    outcome: AgentConfirmationOutcome | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def is_open(self) -> bool:
        return self.outcome is None

    @property
    def dedup_key(self) -> tuple[str, ...]:
        r = self.request
        return (r.session_id, r.kind, r.plan_id or "", r.node_id or "", r.payload_hash)

    def audit_ctx(self) -> dict[str, Any]:
        r = self.request
        return {
            "confirmation_id": self.id,
            "kind": r.kind,
            "grant_id": self.grant_id,
            "session_id": r.session_id,
            "trace_id": r.trace_id,
            "plan_id": r.plan_id,
            "node_id": r.node_id,
            "payload_hash": r.payload_hash,
        }


def _step_rows(step: AgentStep) -> DialogStep:
    title = PLAN_STEP_TOOLS[step.tool]
    rows = param_rows(step.params, PARAM_LABELS)
    notes: list[str] = []
    if step.fund_from is not None:
        purpose = check_value("purpose", step.fund_from.purpose)
        notes.append(f"从预留「{purpose}」中支出 {format_money(step.fund_from.amount)}")
    if step.bank_confirm:
        notes.append(NOTE_BANK_OTP if step.otp else NOTE_BANK_CONFIRM)
    if step.irreversible:
        notes.append(NOTE_IRREVERSIBLE)
    if step.tool == "reserve_create":
        notes.append(RESERVE_CREATE_NOTICE)
    if step.tool == "schedule_create":
        notes.append(SCHEDULE_NOTICE)
    if step.tool == "income_create":
        notes.append(INCOME_NOTICE)
    if step.tool == "savings_create":
        notes.append(SAVINGS_CREATE_NOTICE)
    if step.tool == "savings_adjust":
        notes.append(SAVINGS_ADJUST_NOTICE)
    if step.tool == "savings_cancel":
        notes.append(SAVINGS_CANCEL_NOTICE)
    return DialogStep(title=title, rows=rows, notes=notes)


def _free_text_notes(rows: list[DialogRow]) -> list[str]:
    return [FREE_TEXT_NOTE] if has_free_text(rows) else []


def render_agent_dialog(cid: str, req: AgentConfirmationRequest, expires_at: datetime) -> Dialog:
    """按模板渲染；参数不符合模板时抛 TemplateError（请求被拒绝，不弹框）。"""
    kind = DialogKind(req.kind)
    common: dict[str, Any] = {
        "confirmation_id": cid,
        "kind": kind,
        "state": DialogState.AWAITING_USER,
        "expires_at": expires_at,
        "remaining_seconds": req.ttl_seconds,
    }
    if req.kind == "agent_action":
        step = _step_rows(req.steps[0])
        urgent = req.urgent and req.steps[0].tool == "freeze_card"
        return Dialog(
            **common,
            title=f"请确认以下操作：{step.title}",
            style="urgent" if urgent else "normal",
            rows=step.rows,
            notes=[*step.notes, *_free_text_notes(step.rows)],
        )
    if req.kind == "plan_approval":
        steps = [
            _step_rows(s).model_copy(update={"title": f"{i}. {PLAN_STEP_TOOLS[s.tool]}"})
            for i, s in enumerate(req.steps, start=1)
        ]
        return Dialog(
            **common,
            title=f"请确认以下计划（共 {len(steps)} 步）",
            steps=steps,
            notes=[PLAN_NOTICE, *_free_text_notes([r for s in steps for r in s.rows])],
        )
    rows = param_rows(req.memory or {}, MEMORY_LABELS)
    # 忘掉一条记忆只能单独确认：同一个框里不能既记又忘
    if "forget" in (req.memory or {}):
        if len(req.memory or {}) != 1:
            raise TemplateError("忘掉记忆的确认只能有一项")
        title = "要我忘掉以下信息吗？"
    else:
        title = "要我记住以下信息吗？"
    return Dialog(**common, title=title, rows=rows, notes=_free_text_notes(rows))


class AgentConfirmationManager:
    def __init__(
        self,
        signer: ApprovalSigner,
        breaker: ExecutorBreaker,
        audit: AuditLog,
        clock: Clock,
        monotonic: Monotonic = time.monotonic,
    ) -> None:
        self._signer = signer
        self._monotonic = monotonic
        self._breaker = breaker
        self._audit = audit
        self._clock = clock
        self._by_id: dict[str, AgentConfirmation] = {}
        self._by_key: dict[tuple[str, ...], AgentConfirmation] = {}
        breaker.add_listener(lambda session_id, _reason: self.lock_session(session_id))
        breaker.add_grant_listener(lambda grant_id, _reason: self.lock_grant(grant_id))

    def submit(self, req: AgentConfirmationRequest, user_id: str) -> AgentConfirmation:
        key = (req.session_id, req.kind, req.plan_id or "", req.node_id or "", req.payload_hash)
        existing = self._by_key.get(key)
        if existing is not None:
            # 同一内容已有框：挂到已有框上；已被拒绝 / 关闭过：直接给上次结果，不反复弹框
            self._audit.append("request_received", **existing.audit_ctx(), attached=True)
            return existing
        cid = "acf_" + secrets.token_hex(8)
        expires_at = self._clock.now() + timedelta(seconds=req.ttl_seconds)
        dialog = render_agent_dialog(cid, req, expires_at)  # 不合模板直接抛错
        deadline = self._monotonic() + req.ttl_seconds
        conf = AgentConfirmation(cid, req, user_id, req.grant_id, expires_at, deadline, dialog)
        self._by_id[cid] = conf
        self._by_key[key] = conf
        self._audit.append(
            "request_received", **conf.audit_ctx(), steps=[s.tool for s in req.steps]
        )
        if self._breaker.is_locked(req.session_id, req.grant_id):
            self._audit.append("precheck", **conf.audit_ctx(), check="P4", passed=False)
            self._close(conf, AgentOutcomeStatus.SESSION_LOCKED)
            return conf
        self._show(conf)
        return conf

    async def wait(self, cid: str, timeout: float) -> AgentConfirmation | None:
        conf = self._by_id.get(cid)
        if conf is None:
            return None
        self.sweep()
        if conf.is_open and timeout > 0:
            remaining = conf.deadline - self._monotonic()
            try:
                await asyncio.wait_for(conf.done.wait(), max(0.0, min(timeout, remaining)))
            except TimeoutError:
                pass
            self.sweep()
        return conf

    def abort(self, cid: str) -> AgentConfirmation | None:
        conf = self._by_id.get(cid)
        if conf is not None and conf.is_open:
            self._audit.append("abort", **conf.audit_ctx())
            self._close(conf, AgentOutcomeStatus.CANCELLED)
        return conf

    def lock_session(self, session_id: str) -> None:
        for conf in self._by_id.values():
            if conf.request.session_id == session_id and conf.is_open:
                self._close(conf, AgentOutcomeStatus.SESSION_LOCKED)

    def lock_grant(self, grant_id: str) -> None:
        for conf in self._by_id.values():
            if conf.grant_id == grant_id and conf.is_open:
                self._close(conf, AgentOutcomeStatus.SESSION_LOCKED)

    def get(self, cid: str) -> AgentConfirmation | None:
        return self._by_id.get(cid)

    def dialog(self, cid: str, user_id: str) -> Dialog | None:
        self.sweep()
        conf = self._by_id.get(cid)
        if conf is None or conf.user_id != user_id:
            return None
        return self._render(conf)

    def open_dialogs(self, user_id: str) -> list[Dialog]:
        self.sweep()
        return [self._render(c) for c in self._by_id.values() if c.user_id == user_id and c.is_open]

    async def act(self, cid: str, user_id: str, nonce: str, action: UserAction) -> Dialog:
        conf = self._by_id.get(cid)
        if conf is None or conf.user_id != user_id:
            raise DialogActionError("DIALOG_NOT_FOUND", "确认框不存在", 404)
        async with conf.lock:
            self.sweep()
            if not conf.is_open:
                self._audit.append(
                    "user_action",
                    **conf.audit_ctx(),
                    action=action,
                    nonce_valid=False,
                    reason="closed",
                )
                raise DialogActionError("DIALOG_CLOSED", "确认框已关闭")
            if (
                conf.nonce is None
                or not secrets.compare_digest(nonce, conf.nonce)
                or (nonce_hash(nonce) in conf.used_nonces)
            ):
                self._audit.append(
                    "user_action",
                    **conf.audit_ctx(),
                    action=action,
                    nonce_valid=False,
                    reason="bad_nonce",
                )
                raise DialogActionError("NONCE_INVALID", "确认框已过期或已刷新，请重新打开", 403)
            conf.used_nonces.add(nonce_hash(nonce))
            conf.nonce = None
            self._audit.append(
                "user_action",
                **conf.audit_ctx(),
                action=action,
                nonce_valid=True,
                nonce_hash=nonce_hash(nonce),
            )
            if action == "confirm":
                token, exp = self._signer.issue(conf.request, conf.grant_id)
                self._close(conf, AgentOutcomeStatus.APPROVED, token=token, token_expires_at=exp)
            elif action == "reject":
                self._close(conf, AgentOutcomeStatus.CANCELLED)
            else:
                self._signal(conf, "user_dismissed")
                self._close(conf, AgentOutcomeStatus.USER_DISMISSED)
            return self._render(conf)

    def sweep(self) -> None:
        now = self._monotonic()
        for conf in self._by_id.values():
            if conf.is_open and now >= conf.deadline:
                self._close(conf, AgentOutcomeStatus.USER_DISMISSED, timed_out=True)

    def verify(self, req: VerifyRequest, grant_id: str) -> VerifyResult:
        result = self._signer.verify(req, grant_id)
        self._audit.append(
            "approval_verify",
            kind=req.kind,
            grant_id=grant_id,
            session_id=req.session_id,
            plan_id=req.plan_id,
            node_id=req.node_id,
            payload_hash=req.payload_hash,
            result=result.code,
        )
        return result

    # ---- 内部 ----

    def _show(self, conf: AgentConfirmation) -> None:
        conf.nonce = new_nonce()
        self._audit.append(
            "dialog_shown",
            **conf.audit_ctx(),
            content_hash=content_hash(conf.dialog),
            nonce_hash=nonce_hash(conf.nonce),
        )

    def _render(self, conf: AgentConfirmation) -> Dialog:
        open_ = conf.is_open
        return conf.dialog.model_copy(
            update={
                "state": DialogState.AWAITING_USER if open_ else DialogState.CLOSED,
                "nonce": conf.nonce if open_ else None,
                "remaining_seconds": max(0, int(conf.deadline - self._monotonic())),
                "closed_status": conf.outcome.status.value if conf.outcome else None,
            }
        )

    def _close(
        self,
        conf: AgentConfirmation,
        status: AgentOutcomeStatus,
        *,
        token: str | None = None,
        token_expires_at: datetime | None = None,
        timed_out: bool = False,
    ) -> None:
        signals = ["user_dismissed"] if status is AgentOutcomeStatus.USER_DISMISSED else []
        conf.outcome = AgentConfirmationOutcome(
            kind=conf.request.kind,
            status=status,
            approval_token=token,
            expires_at=token_expires_at,
            signals=signals,
        )
        conf.nonce = None
        conf.done.set()
        self._audit.append(
            "outcome",
            **conf.audit_ctx(),
            status=status.value,
            timed_out=timed_out,
            token_issued=token is not None,
        )

    def _signal(self, conf: AgentConfirmation, signal: str) -> None:
        self._breaker.record(conf.request.session_id, signal)


def parse_agent_request(body: Any) -> AgentConfirmationRequest:
    """校验请求结构与模板；任何不合规都抛 ValueError（HTTP 层转 422）。"""
    try:
        req = AgentConfirmationRequest.model_validate(body)
    except ValidationError as e:
        raise ValueError("请求结构不合法") from e
    try:
        render_agent_dialog("acf_check", req, req.bank_now)
    except TemplateError as e:
        raise ValueError(str(e)) from e
    return req

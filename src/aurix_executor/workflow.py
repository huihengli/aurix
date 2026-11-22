"""单个银行操作确认会话的状态机（确认执行器设计 §5、§8）。

```
NEW ─预检失败─▶ CLOSED(error)
 └▶ LOADING ─GET─▶ AWAITING_USER ◀── OTP_INVALID / OTP_REQUIRED / 网络异常
                    │  │  └─ 确认(需 OTP) ─▶ VERIFYING ─成功─▶ CONFIRMING ─▶ CLOSED(…)
                    │  └──── 确认(无需 OTP) ───────────────────▶ CONFIRMING
                    └─ 拒绝 / 关闭 ─▶ REJECTING ─▶ CLOSED(CANCELLED / user_dismissed)
任何状态 ── expires_at 到达 ─▶ CLOSED(user_dismissed，审计记后端 EXPIRED)
任何状态 ── 运行时 abort / 会话锁定 ─▶ REJECTING
```

- 只有确认 UI 通道上、带当前有效 nonce 的点击才会触发 verify-otp / confirm / reject；
  nonce 用一次即作废，框重新渲染时换新的。
- 每个会话用一把锁串行处理用户操作，同一时刻只有一个后端请求在途。
- GET 拿到的完整视图只用来渲染确认框，会话结束就丢弃；写回运行时的只有过滤后的
  verify-otp / confirm / reject 返回。
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Literal

from pydantic import SecretStr, ValidationError

from aurix_common.clock import BackendSyncedClock, Clock
from aurix_executor.audit import AuditLog
from aurix_executor.breaker import ExecutorBreaker
from aurix_executor.debit_book import DebitBook
from aurix_executor.dialog import (
    OTP_HINT,
    Dialog,
    DialogKind,
    DialogState,
    content_hash,
    new_nonce,
    nonce_hash,
)
from aurix_executor.dialog.templates import (
    FREE_TEXT_NOTE,
    has_free_text,
    op_rows,
    op_title,
    risk_items,
)
from aurix_executor.errors import ExecCode, ExecError
from aurix_executor.exec_client import ExecClient
from aurix_executor.models import (
    ConfirmationOutcome,
    ConfirmationRequest,
    ExecOperation,
    OperationStatus,
    OutcomeError,
    OutcomeStatus,
)
from aurix_executor.outcome import error_of, filter_result
from aurix_executor.prechecks import PrecheckFailure, executor_floor, run_view_prechecks
from aurix_executor.vault import CredentialVault

log = logging.getLogger(__name__)

UserAction = Literal["confirm", "reject", "close"]

OPERATION_TTL = timedelta(minutes=5)  # 澜台操作有效期

# 后端终态 → 写回状态
_TERMINAL_OUTCOME = {
    OperationStatus.EXECUTED: OutcomeStatus.EXECUTED,
    OperationStatus.BLOCKED: OutcomeStatus.BLOCKED,
    OperationStatus.EXPIRED: OutcomeStatus.EXPIRED,
    OperationStatus.CANCELLED: OutcomeStatus.CANCELLED,
    OperationStatus.OTP_LOCKED: OutcomeStatus.OTP_LOCKED,
    OperationStatus.FAILED: OutcomeStatus.FAILED,
}
_AUTH_OUTCOME = {
    ExecCode.AUTH_EXPIRED: OutcomeStatus.AUTH_EXPIRED,
    ExecCode.AUTH_REVOKED: OutcomeStatus.AUTH_REVOKED,
    ExecCode.AUTH_INVALID: OutcomeStatus.AUTH_INVALID,
}

MSG_OTP_INVALID = "验证码不正确，还可以再试 {n} 次"
MSG_OTP_EXPIRED = "验证码已过期。确认框无法重发验证码，请拒绝后重新发起，或到澜台确认中心处理"
MSG_OTP_RATE_LIMITED = "验证码错误次数过多，请 {s} 秒后再试"
MSG_OTP_REQUIRED = "该操作需要先输入短信验证码"
MSG_NETWORK = "网络异常，请求未完成，请重试"
MSG_RETRY = "操作未完成（{code}），请重试或拒绝"


class SessionState(StrEnum):
    NEW = "NEW"
    LOADING = "LOADING"
    AWAITING_USER = "AWAITING_USER"
    VERIFYING = "VERIFYING"
    CONFIRMING = "CONFIRMING"
    REJECTING = "REJECTING"
    SUSPENDED = "SUSPENDED"  # 执行器重启后等待用户重新授权
    CLOSED = "CLOSED"


# 确认框已经展示给用户的状态（含处理中的请求在途）
_SHOWN_STATES = frozenset(
    {
        SessionState.AWAITING_USER,
        SessionState.VERIFYING,
        SessionState.CONFIRMING,
        SessionState.REJECTING,
    }
)


class DialogActionError(Exception):
    """确认框操作被拒绝（nonce 无效、框已关闭、参数不对）。错误信息是给 UI 的固定文案。"""

    def __init__(self, code: str, message: str, http_status: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


@dataclass
class ConfirmationSession:
    id: str
    request: ConfirmationRequest
    user_id: str
    grant_id: str
    created_at: datetime
    state: SessionState = SessionState.NEW
    op: ExecOperation | None = None  # 完整视图：只在内存里、只用于渲染
    nonce: str | None = None
    used_nonces: set[str] = field(default_factory=set)
    message: str | None = None
    attempts_left: int | None = None
    outcome: ConfirmationOutcome | None = None
    signals: list[str] = field(default_factory=list)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def operation_id(self) -> str:
        return self.request.operation_id

    @property
    def is_open(self) -> bool:
        return self.state is not SessionState.CLOSED

    def audit_ctx(self) -> dict[str, Any]:
        r = self.request
        return {
            "confirmation_id": self.id,
            "operation_id": r.operation_id,
            "grant_id": self.grant_id,
            "session_id": r.session_id,
            "trace_id": r.trace_id,
            "plan_id": r.plan_id,
            "node_id": r.node_id,
        }


class ConfirmationManager:
    def __init__(
        self,
        exec_client: ExecClient,
        vault: CredentialVault,
        breaker: ExecutorBreaker,
        audit: AuditLog,
        clock: Clock,
        store: Any | None = None,  # SessionStore；放宽类型避免循环导入
    ) -> None:
        self._exec = exec_client
        self._vault = vault
        self._breaker = breaker
        self._audit = audit
        self._clock = clock
        self._store = store
        self._by_id: dict[str, ConfirmationSession] = {}
        self._by_op: dict[str, ConfirmationSession] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._debits = DebitBook()  # P8 的日累计下限：本用户各会话经手的扣款
        breaker.add_listener(self._on_locked)
        breaker.add_grant_listener(self._on_grant_locked)

    # ---------------- 运行时 → 执行器 ----------------

    async def submit(self, req: ConfirmationRequest, user_id: str) -> ConfirmationSession:
        """`POST /confirmations`。同一操作重复提交返回同一个会话（P2 / P3）。"""
        existing = self._by_op.get(req.operation_id)
        if existing is not None and (
            existing.is_open or existing.outcome is None or not existing.outcome.status.retryable
        ):
            self._audit.append(
                "request_received",
                **existing.audit_ctx(),
                attached=True,
                state=existing.state.value,
            )
            return existing

        session = ConfirmationSession(
            id="cfm_" + secrets.token_hex(8),
            request=req,
            user_id=user_id,
            grant_id=req.grant_id,
            created_at=self._clock.now(),
        )
        self._by_id[session.id] = session
        self._by_op[req.operation_id] = session
        self._audit.append(
            "request_received",
            **session.audit_ctx(),
            expected=req.expected.model_dump(exclude_none=True),
            agent_tier=req.agent_tier.value,
            required_min=req.required_min.value,
        )
        async with session.lock:
            # P4：会话已锁定 → 释放操作，不弹框
            if self._breaker.is_locked(req.session_id, req.grant_id):
                self._precheck_audit(session, "P4", passed=False)
                await self._best_effort_reject(session)
                self._close(session, OutcomeStatus.SESSION_LOCKED, error=error_of("SESSION_LOCKED"))
                return session
            await self._load(session)
        return session

    async def wait(self, confirmation_id: str, timeout: float) -> ConfirmationSession | None:
        session = self._by_id.get(confirmation_id)
        if session is None:
            return None
        if session.is_open and timeout > 0:
            try:
                await asyncio.wait_for(session.done.wait(), timeout)
            except TimeoutError:
                pass
        return session

    async def abort(self, confirmation_id: str) -> ConfirmationSession | None:
        """运行时要求取消（用户在对话里说"算了"、计划被中断）：reject 并关框。"""
        session = self._by_id.get(confirmation_id)
        if session is None:
            return None
        async with session.lock:
            if session.is_open:
                self._audit.append("abort", **session.audit_ctx())
                await self._reject(session, OutcomeStatus.CANCELLED, aborted=True)
        return session

    def _on_locked(self, session_id: str, reason: str) -> None:
        """熔断升到会话锁定（执行器自己累计的信号，或运行时要求）：异步释放本会话的操作。"""
        self._audit.append("session_locked", session_id=session_id, reason=reason)
        task = asyncio.get_running_loop().create_task(self.release_session(session_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_grant_locked(self, grant_id: str, reason: str) -> None:
        """授权被锁定：释放该授权下所有会话的操作。"""
        self._audit.append("grant_locked", grant_id=grant_id, reason=reason)
        sessions = {
            s.request.session_id for s in self._by_id.values() if s.request.grant_id == grant_id
        }
        for sid in sessions:
            task = asyncio.get_running_loop().create_task(self.release_session(sid))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def release_session(self, session_id: str) -> None:
        """reject 本会话所有未终态的操作并关框，写回 SESSION_LOCKED。"""
        for s in [s for s in self._by_id.values() if s.request.session_id == session_id]:
            async with s.lock:
                if s.is_open:
                    await self._best_effort_reject(s)
                    self._close(s, OutcomeStatus.SESSION_LOCKED, error=error_of("SESSION_LOCKED"))

    def get(self, confirmation_id: str) -> ConfirmationSession | None:
        return self._by_id.get(confirmation_id)

    async def drain(self) -> None:
        """等待后台任务（熔断锁定后的批量 reject）完成。"""
        while self._tasks:
            await asyncio.gather(*list(self._tasks))

    # ---------------- 确认 UI → 执行器 ----------------

    def dialog(self, confirmation_id: str, user_id: str) -> Dialog | None:
        s = self._by_id.get(confirmation_id)
        if s is None or s.user_id != user_id or s.state is SessionState.SUSPENDED:
            return None
        return self._render(s)

    def open_dialogs(self, user_id: str) -> list[Dialog]:
        """已弹出的确认框。还在预检 / 加载完整视图（或等待重新授权）的会话不列出：
        此时框里没有内容也没有 nonce，UI 拿到也无法操作。"""
        return [
            self._render(s)
            for s in self._by_id.values()
            if s.user_id == user_id and s.state in _SHOWN_STATES
        ]

    async def act(
        self,
        confirmation_id: str,
        user_id: str,
        nonce: str,
        action: UserAction,
        otp: SecretStr | None = None,
    ) -> Dialog:
        s = self._by_id.get(confirmation_id)
        if s is None or s.user_id != user_id:
            raise DialogActionError("DIALOG_NOT_FOUND", "确认框不存在", 404)
        async with s.lock:
            await self._expire_if_due(s)
            if s.state is not SessionState.AWAITING_USER or s.op is None:
                self._audit.append(
                    "user_action",
                    **s.audit_ctx(),
                    action=action,
                    nonce_valid=False,
                    reason="not_awaiting",
                )
                raise DialogActionError("DIALOG_CLOSED", "确认框已关闭或正在处理")
            if (
                s.nonce is None
                or not secrets.compare_digest(nonce, s.nonce)
                or (nonce_hash(nonce) in s.used_nonces)
            ):
                self._audit.append(
                    "user_action",
                    **s.audit_ctx(),
                    action=action,
                    nonce_valid=False,
                    reason="bad_nonce",
                )
                raise DialogActionError("NONCE_INVALID", "确认框已过期或已刷新，请重新打开", 403)
            needs_otp = s.op.status is OperationStatus.OTP_PENDING
            if action == "confirm" and needs_otp:
                code = otp.get_secret_value() if otp is not None else ""
                if not (len(code) == 6 and code.isdigit()):
                    # 不消耗 nonce：确认按钮在验证码未填满 6 位时本就禁用
                    raise DialogActionError("OTP_FORMAT", "请输入 6 位短信验证码", 422)
            s.used_nonces.add(nonce_hash(nonce))
            s.nonce = None
            self._audit.append(
                "user_action",
                **s.audit_ctx(),
                action=action,
                nonce_valid=True,
                nonce_hash=nonce_hash(nonce),
            )
            if action == "confirm":
                await self._confirm(s, otp if needs_otp else None)
            elif action == "reject":
                await self._reject(s, OutcomeStatus.CANCELLED)
            else:
                await self._reject(s, OutcomeStatus.USER_DISMISSED)
            if s.state is SessionState.AWAITING_USER:
                self._show(s)
            return self._render(s)

    # ---------------- 到期与重启恢复 ----------------

    async def sweep(self) -> None:
        """到期前无操作：不调用任何接口，任其过期，写回 user_dismissed（审计记后端 EXPIRED）。"""
        for s in list(self._by_id.values()):
            if s.state is SessionState.AWAITING_USER and not s.lock.locked():
                async with s.lock:
                    await self._expire_if_due(s)

    async def revoke_grant(self, grant_id: str, code: str) -> int:
        """澜台判定这次授权的令牌失效：把这批确认框全关掉，写回对应的 `AUTH_*` 码。

        令牌已经被澜台作废，框里那个"确认"点了也只会失败；留着它只会让用户以为还能办。
        """
        try:
            status = _AUTH_OUTCOME.get(ExecCode(code), OutcomeStatus.AUTH_INVALID)
        except ValueError:  # 未收录的错误码：一律按令牌无效处理（收紧方向）
            status = OutcomeStatus.AUTH_INVALID
        closed = 0
        for s in list(self._by_id.values()):
            if s.grant_id != grant_id or not s.is_open or s.lock.locked():
                continue
            async with s.lock:
                if s.is_open:
                    self._close(s, status, error=error_of(status.value, "授权已失效，请重新授权"))
                    closed += 1
        return closed

    async def _expire_if_due(self, s: ConfirmationSession) -> None:
        if s.state is SessionState.AWAITING_USER and s.op is not None:
            if self._clock.now() >= s.op.expires_at:
                self._close(s, OutcomeStatus.USER_DISMISSED, backend_status="EXPIRED")

    def restore(self, session: ConfirmationSession) -> None:
        """从持久化存储恢复（不含令牌、验证码、完整视图）。未终态的会话等用户重新授权后再加载。"""
        if session.is_open:
            session.state = SessionState.SUSPENDED
        else:
            session.done.set()
        self._by_id[session.id] = session
        self._by_op[session.operation_id] = session

    async def resume_user(self, user_id: str, grant_id: str) -> int:
        """用户重新授权后：重新 GET 最新状态，终态直接写回，非终态重新弹框（新 nonce）。"""
        n = 0
        for s in list(self._by_id.values()):
            if s.user_id == user_id and s.state is SessionState.SUSPENDED:
                async with s.lock:
                    s.grant_id = grant_id
                    self._audit.append("resumed", **s.audit_ctx())
                    await self._load(s)
                    n += 1
        return n

    # ---------------- 内部：加载与预检 ----------------

    async def _load(self, s: ConfirmationSession) -> None:
        s.state = SessionState.LOADING
        view = await self._fetch(s)
        if view is None:
            return
        self._sync_clock(s, view)
        prior = self._debits.prior(s.user_id, view)
        verdict = run_view_prechecks(s.request, view, self._clock.now(), prior)
        if isinstance(verdict, PrecheckFailure):
            self._precheck_audit(s, verdict.check, passed=False, reason=verdict.reason)
            if verdict.reject:
                s.op = view
                await self._best_effort_reject(s)
            signal = verdict.status.value
            self._signal(s, signal)
            self._close(s, verdict.status, error=error_of(verdict.status.value, verdict.reason))
            return
        if isinstance(verdict, OperationStatus):
            self._precheck_audit(s, "P6", passed=False, reason=f"已是终态 {verdict.value}")
            self._debits.open(s.user_id, view)  # 用户已在银行界面确认过：同样计入当日
            self._close(s, _TERMINAL_OUTCOME[verdict], backend_status=verdict.value)
            return
        floor, floor_reason = executor_floor(view, prior)
        self._precheck_audit(
            s,
            "P1-P9",
            passed=True,
            reason=f"执行器下限 {floor.value}（{floor_reason}）" if floor_reason else None,
        )
        s.op = view
        s.state = SessionState.AWAITING_USER
        self._debits.open(s.user_id, view)
        self._show(s)

    def _sync_clock(self, s: ConfirmationSession, view: ExecOperation) -> None:
        """执行器读不到银行时钟，只能用运行时报的 bank_now；但要先夹到这笔操作自己的
        [created_at, expires_at] 区间里（两者都来自澜台），运行时最多在 5 分钟窗口内说谎，
        而操作过期本身由澜台强制执行。"""
        if not isinstance(self._clock, BackendSyncedClock):
            return
        reported = s.request.bank_now
        low = view.created_at or view.expires_at - OPERATION_TTL
        clamped = min(max(reported, low), view.expires_at)
        if clamped != reported:
            self._audit.append(
                "clock_clamped",
                **s.audit_ctx(),
                reported=reported.isoformat(),
                used=clamped.isoformat(),
            )
        self._clock.sync(clamped)

    async def _fetch(self, s: ConfirmationSession) -> ExecOperation | None:
        """P5：GET 完整视图。失败时直接关闭会话并返回 None。"""
        token = self._token_or_close(s)
        if token is None:
            return None
        try:
            resp = await self._exec.get_operation(token, s.operation_id)
            self._exec_audit(s, "get", None, resp.request_id)
        except ExecError as e:
            self._exec_audit(s, "get", e)
            self._close_on_error(s, e)
            return None
        try:
            return ExecOperation.model_validate(resp.data)
        except ValidationError:
            self._close(
                s, OutcomeStatus.EXECUTOR_UNAVAILABLE, error=error_of(ExecCode.BAD_RESPONSE)
            )
            return None

    def _token_or_close(self, s: ConfirmationSession) -> SecretStr | None:
        token = self._vault.token(s.grant_id)
        if token is not None:
            return token
        binding = self._vault.get(s.grant_id)
        reason = binding.invalid_reason if binding is not None else None
        status = OutcomeStatus.AUTH_EXPIRED
        if reason in _AUTH_OUTCOME:
            status = _AUTH_OUTCOME[ExecCode(reason)]
        self._close(s, status, error=error_of(status.value, "授权已失效，请重新授权"))
        return None

    async def _refresh(self, s: ConfirmationSession, error: OutcomeError | None = None) -> bool:
        """重新 GET，按最新状态判断：终态就关闭（附上 error）并返回 False；仍可确认返回 True。"""
        token = self._token_or_close(s)
        if token is None:
            return False
        try:
            resp = await self._exec.get_operation(token, s.operation_id)
            self._exec_audit(s, "get", None, resp.request_id)
            view = ExecOperation.model_validate(resp.data)
        except ExecError as e:
            self._exec_audit(s, "get", e)
            self._close_on_error(s, e)
            return False
        except ValidationError:
            self._close(
                s, OutcomeStatus.EXECUTOR_UNAVAILABLE, error=error_of(ExecCode.BAD_RESPONSE)
            )
            return False
        if view.status.is_terminal:
            self._close(
                s, _TERMINAL_OUTCOME[view.status], error=error, backend_status=view.status.value
            )
            return False
        s.op = view
        return True

    # ---------------- 内部：用户操作 → 后端调用 ----------------

    async def _confirm(self, s: ConfirmationSession, otp: SecretStr | None) -> None:
        token = self._token_or_close(s)
        if token is None or s.op is None:
            return
        if otp is not None:
            s.state = SessionState.VERIFYING
            if not await self._verify(s, token, otp):
                return
        s.state = SessionState.CONFIRMING
        try:
            resp = await self._exec.confirm(token, s.operation_id)
            self._exec_audit(s, "confirm", None, resp.request_id)
        except ExecError as e:
            self._exec_audit(s, "confirm", e)
            await self._on_confirm_error(s, e)
            return
        result = filter_result(resp.data)
        status = str(resp.data.get("status", ""))
        if status == OperationStatus.EXECUTED:
            self._close(s, OutcomeStatus.EXECUTED, result=result)
        elif status == OperationStatus.FAILED:
            self._close(s, OutcomeStatus.FAILED, result=result)
        elif await self._refresh(s):  # 不应出现：确认后仍非终态
            self._await_user(s, MSG_RETRY.format(code=status or "UNKNOWN"))

    async def _verify(self, s: ConfirmationSession, token: SecretStr, otp: SecretStr) -> bool:
        """提交验证码；成功返回 True。验证码本身不进审计、不进日志。"""
        try:
            resp = await self._exec.verify_otp(token, s.operation_id, otp)
            self._exec_audit(s, "verify-otp", None, resp.request_id)
        except ExecError as e:
            self._exec_audit(s, "verify-otp", e)
            code = e.code
            if code == ExecCode.OTP_INVALID:
                self._signal(s, "OTP_INVALID")
                s.attempts_left = e.attempts_left
                left = e.attempts_left if e.attempts_left is not None else 0
                self._await_user(s, MSG_OTP_INVALID.format(n=left))
            elif code == ExecCode.OTP_LOCKED:
                self._signal(s, "OTP_LOCKED")
                self._close(s, OutcomeStatus.OTP_LOCKED, error=error_of(code, e.message))
            elif code == ExecCode.OTP_EXPIRED:
                self._await_user(s, MSG_OTP_EXPIRED)
            elif code == ExecCode.RATE_LIMITED:
                self._signal(s, "RATE_LIMITED")
                self._await_user(s, MSG_OTP_RATE_LIMITED.format(s=e.retry_after_seconds or 60))
            elif code == ExecCode.OPERATION_EXPIRED:
                self._close(s, OutcomeStatus.EXPIRED, error=error_of(code, e.message))
            elif code == ExecCode.NETWORK_ERROR:
                # 不重发验证码：先看状态，已通过就继续确认
                if await self._refresh(s) and s.op is not None:
                    if s.op.status is OperationStatus.OTP_VERIFIED:
                        return True
                    self._await_user(s, MSG_NETWORK)
            elif e.is_auth_error:
                self._close_on_error(s, e)
            elif await self._refresh(s):
                self._await_user(s, MSG_RETRY.format(code=code))
            return False
        status = str(resp.data.get("status", ""))
        if s.op is not None and status == OperationStatus.OTP_VERIFIED:
            s.op = s.op.model_copy(update={"status": OperationStatus.OTP_VERIFIED})
        s.attempts_left = None
        return True

    async def _on_confirm_error(self, s: ConfirmationSession, e: ExecError) -> None:
        code = e.code
        if code == ExecCode.RISK_BLOCKED:
            self._signal(s, "RISK_BLOCKED")
            self._close(s, OutcomeStatus.BLOCKED, error=error_of(code, e.message, e.details))
        elif code == ExecCode.OTP_REQUIRED:
            # 状态不同步（比如验证码刚过期）：重新 GET，回到等待输入验证码，不关框
            if await self._refresh(s):
                self._await_user(s, MSG_OTP_REQUIRED)
        elif code == ExecCode.OTP_LOCKED:
            self._signal(s, "OTP_LOCKED")
            self._close(s, OutcomeStatus.OTP_LOCKED, error=error_of(code, e.message))
        elif code == ExecCode.OPERATION_EXPIRED:
            self._close(s, OutcomeStatus.EXPIRED, error=error_of(code, e.message))
        elif code == ExecCode.OPERATION_STATE_INVALID:
            # 可能是用户同时在银行界面操作了：以后端为准
            if await self._refresh(s):
                self._await_user(s, MSG_RETRY.format(code=code))
        elif code == ExecCode.PARAMS_TAMPERED:
            self._signal(s, "PARAMS_TAMPERED")
            self._close(s, OutcomeStatus.FAILED, error=error_of(code, e.message))
        elif code == ExecCode.NETWORK_ERROR:
            if await self._refresh(s):
                self._await_user(s, MSG_NETWORK)
        elif e.is_auth_error:
            self._close_on_error(s, e)
        elif await self._refresh(s, error=error_of(code, e.message)):
            # 余额不足等：澜台通常已把操作置为 FAILED；仍非终态就让用户决定重试或拒绝
            self._await_user(s, MSG_RETRY.format(code=code))

    async def _reject(
        self, s: ConfirmationSession, status: OutcomeStatus, *, aborted: bool = False
    ) -> None:
        """用户拒绝 / 关闭、运行时 abort：调用 reject 释放操作。"""
        s.state = SessionState.REJECTING
        token = self._vault.token(s.grant_id)
        extra: OutcomeError | None = error_of("ABORTED", "运行时取消") if aborted else None
        if token is None:
            self._close(s, status, error=error_of("AUTH_EXPIRED", "拒绝请求未送达，操作将自动失效"))
            return
        try:
            resp = await self._exec.reject(token, s.operation_id)
            self._exec_audit(s, "reject", None, resp.request_id)
        except ExecError as e:
            self._exec_audit(s, "reject", e)
            if e.code == ExecCode.OPERATION_STATE_INVALID:
                if await self._refresh(s):  # 仍非终态却拒绝失败：按用户决定关闭
                    self._close(s, status, error=error_of(e.code, e.message))
                return
            if e.is_auth_error:
                self._vault.invalidate(s.grant_id, e.code)
            self._close(
                s, status, error=error_of(e.code, "拒绝请求未送达，操作将在有效期后自动失效")
            )
            return
        if status is OutcomeStatus.USER_DISMISSED:
            self._signal(s, "user_dismissed")
        self._close(s, status, result=filter_result(resp.data), error=extra)

    async def _best_effort_reject(self, s: ConfirmationSession) -> None:
        """预检失败 / 会话锁定时释放操作；失败也不影响结论（操作 5 分钟后自然过期）。"""
        token = self._vault.token(s.grant_id)
        if token is None:
            return
        try:
            resp = await self._exec.reject(token, s.operation_id)
            self._exec_audit(s, "reject", None, resp.request_id)
        except ExecError as e:
            self._exec_audit(s, "reject", e)

    # ---------------- 内部：状态与审计 ----------------

    def _await_user(self, s: ConfirmationSession, message: str | None) -> None:
        if s.is_open:
            s.state = SessionState.AWAITING_USER
            s.message = message

    def _show(self, s: ConfirmationSession) -> None:
        """渲染一次确认框：换新 nonce，审计记显示内容的哈希。"""
        s.nonce = new_nonce()
        dialog = self._render(s)
        reasons = [r.get("code") for r in s.op.risk.reasons] if s.op else []
        self._audit.append(
            "dialog_shown",
            **s.audit_ctx(),
            status=s.op.status.value if s.op else None,
            reason_codes=reasons,
            content_hash=content_hash(dialog),
            nonce_hash=nonce_hash(s.nonce),
            message=s.message,
        )
        self._persist(s)

    def _render(self, s: ConfirmationSession) -> Dialog:
        now = self._clock.now()
        op = s.op
        if s.state is SessionState.AWAITING_USER:
            state = DialogState.AWAITING_USER
        elif s.state is SessionState.CLOSED:
            state = DialogState.CLOSED
        else:
            state = DialogState.PROCESSING
        if op is None:
            return Dialog(
                confirmation_id=s.id,
                kind=DialogKind.BANK_OPERATION,
                state=state,
                title=op_title(s.request.expected.op_type),
                expires_at=now,
                remaining_seconds=0,
                closed_status=s.outcome.status.value if s.outcome else None,
            )
        requires_otp = op.status is OperationStatus.OTP_PENDING
        rows = op_rows(op.type, op.summary)
        return Dialog(
            confirmation_id=s.id,
            kind=DialogKind.BANK_OPERATION,
            state=state,
            title=op_title(op.type),
            rows=rows,
            notes=[FREE_TEXT_NOTE] if has_free_text(rows) else [],
            risks=risk_items(op.risk.reasons),
            requires_otp=requires_otp,
            otp_hint=OTP_HINT if requires_otp else None,
            attempts_left=s.attempts_left if requires_otp else None,
            message=s.message,
            expires_at=op.expires_at,
            remaining_seconds=max(0, int((op.expires_at - now).total_seconds())),
            nonce=s.nonce if state is DialogState.AWAITING_USER else None,
            closed_status=s.outcome.status.value if s.outcome else None,
        )

    def _close(
        self,
        s: ConfirmationSession,
        status: OutcomeStatus,
        *,
        result: dict[str, Any] | None = None,
        error: OutcomeError | None = None,
        backend_status: str | None = None,
    ) -> None:
        if s.state is SessionState.CLOSED:
            return
        s.outcome = ConfirmationOutcome(
            operation_id=s.operation_id,
            status=status,
            result=result or None,
            error=error,
            signals=list(s.signals),
        )
        s.state = SessionState.CLOSED
        self._debits.settle(s.operation_id, status)
        s.op = None  # 丢弃完整视图
        s.nonce = None
        s.message = None
        s.done.set()
        self._audit.append(
            "outcome",
            **s.audit_ctx(),
            outcome=s.outcome.model_dump(mode="json"),
            backend_status=backend_status,
        )
        self._persist(s)

    def _close_on_error(self, s: ConfirmationSession, e: ExecError) -> None:
        if e.is_auth_error:
            self._vault.invalidate(s.grant_id, e.code)
            status = _AUTH_OUTCOME[ExecCode(e.code)]
            self._close(s, status, error=error_of(e.code, "授权已失效，请重新授权"))
        elif e.code == ExecCode.OPERATION_NOT_FOUND:
            self._close(s, OutcomeStatus.OPERATION_NOT_FOUND, error=error_of(e.code, e.message))
        else:
            self._close(s, OutcomeStatus.EXECUTOR_UNAVAILABLE, error=error_of(e.code, e.message))

    def _signal(self, s: ConfirmationSession, signal: str) -> None:
        """记熔断信号；若因此锁定，监听器会异步释放本会话其它未终态操作。"""
        s.signals.append(signal)
        self._breaker.record(s.request.session_id, signal)

    def _precheck_audit(
        self, s: ConfirmationSession, check: str, *, passed: bool, reason: str | None = None
    ) -> None:
        self._audit.append("precheck", **s.audit_ctx(), check=check, passed=passed, reason=reason)

    def _exec_audit(
        self,
        s: ConfirmationSession,
        call: str,
        e: ExecError | None,
        request_id: str | None = None,
    ) -> None:
        self._audit.append(
            "exec_call",
            **s.audit_ctx(),
            call=call,
            http_status=e.http_status if e else 200,
            error_code=e.code if e else None,
            request_id=e.request_id if e else request_id,
        )

    def _persist(self, s: ConfirmationSession) -> None:
        if self._store is not None:
            self._store.save(s)

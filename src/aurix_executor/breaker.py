"""执行器侧熔断（确认执行器设计 §10）。

执行器记录每个会话的异常信号（滑动窗口、按权重计分），分数到阈值即"会话锁定"；运行时的熔断器
也可以通过 `POST /sessions/{id}/lock` 直接锁定。锁定只能加，不能由运行时解除：
会话锁定后执行器拒绝所有新确认请求，并 reject 该会话所有未终态的操作。
同样的信号也随 `ConfirmationOutcome.signals` 交给运行时熔断器做分级（限流 / 只允许绿色 / 锁定）。

运行时要求锁定时，执行器同时锁住这次**授权**（`grant_id`，取自运行时通道密钥绑定的授权，
不是运行时自报）：同一授权下换任何会话编号都弹不出确认框。要再办理业务，只能由用户在澜台
重新签发授权——这是执行器之外、经澜台登录的人工动作，被攻破的运行时做不到。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from aurix_common.clock import Clock

WINDOW = timedelta(minutes=10)
LOCK_SCORE = 10

SIGNAL_WEIGHTS: dict[str, int] = {
    "INTENT_MISMATCH": 5,
    "PARAMS_TAMPERED": 5,
    "STEP_UP_NOT_ENFORCED": 3,
    "OTP_LOCKED": 4,
    "RATE_LIMITED": 4,
    "RISK_BLOCKED": 2,
    "OTP_INVALID": 1,
    "user_dismissed": 1,
}


@dataclass
class _SessionBreaker:
    events: deque[tuple[datetime, str]] = field(default_factory=deque)
    locked_reason: str | None = None


class ExecutorBreaker:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._sessions: dict[str, _SessionBreaker] = {}
        self._grants: dict[str, str] = {}  # 被锁定的授权 → 原因
        self._listeners: list[Callable[[str, str], None]] = []
        self._grant_listeners: list[Callable[[str, str], None]] = []

    def add_listener(self, fn: Callable[[str, str], None]) -> None:
        """会话新被锁定时回调 fn(session_id, reason)：释放该会话所有未终态的确认。"""
        self._listeners.append(fn)

    def add_grant_listener(self, fn: Callable[[str, str], None]) -> None:
        """授权新被锁定时回调 fn(grant_id, reason)：释放该授权下所有会话未终态的确认。"""
        self._grant_listeners.append(fn)

    def lock_grant(self, grant_id: str, reason: str) -> bool:
        if grant_id in self._grants:
            return False
        self._grants[grant_id] = reason[:100] or "运行时要求锁定"
        for fn in self._grant_listeners:
            fn(grant_id, self._grants[grant_id])
        return True

    def grant_locked(self, grant_id: str | None) -> bool:
        return grant_id is not None and grant_id in self._grants

    def _locked(self, session_id: str, reason: str) -> None:
        for fn in self._listeners:
            fn(session_id, reason)

    def _get(self, session_id: str) -> _SessionBreaker:
        return self._sessions.setdefault(session_id, _SessionBreaker())

    def record(self, session_id: str, signal: str) -> bool:
        """记一次信号；返回这次是否导致会话被锁定。"""
        if signal not in SIGNAL_WEIGHTS:
            return False
        s = self._get(session_id)
        now = self._clock.now()
        s.events.append((now, signal))
        while s.events and now - s.events[0][0] > WINDOW:
            s.events.popleft()
        if s.locked_reason is None and self.score(session_id) >= LOCK_SCORE:
            s.locked_reason = f"异常信号累计（最近一次 {signal}）"
            self._locked(session_id, s.locked_reason)
            return True
        return False

    def score(self, session_id: str) -> int:
        s = self._sessions.get(session_id)
        if s is None:
            return 0
        now = self._clock.now()
        return sum(SIGNAL_WEIGHTS[sig] for t, sig in s.events if now - t <= WINDOW)

    def lock(self, session_id: str, reason: str) -> bool:
        """外部（运行时熔断器）要求锁定；返回是否是新锁定。"""
        s = self._get(session_id)
        if s.locked_reason is not None:
            return False
        s.locked_reason = reason[:100] or "运行时要求锁定"
        self._locked(session_id, s.locked_reason)
        return True

    def is_locked(self, session_id: str, grant_id: str | None = None) -> bool:
        """会话被锁，或它所属的授权被锁。"""
        s = self._sessions.get(session_id)
        return (s is not None and s.locked_reason is not None) or self.grant_locked(grant_id)

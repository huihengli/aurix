"""熔断器：滑动窗口 + 分级（`docs/Agent架构设计.md` §8"异常熔断"）。

窗口（10 分钟）内按事件加权计分，依次升级：

- NORMAL：分数 < 3，全部放行；
- THROTTLED 限流：分数 ≥ 3，全部放行，但两次写计划之间至少间隔 60 秒；
- GREEN_ONLY 只允许绿色：分数 ≥ 6，或连续 2 次 `PAYEE_NOT_FOUND`，或出现 `OTP_LOCKED`；
  放行绿色与保护性收紧操作（冻结、关开关、调低额度）；
- LOCKED 会话锁定：分数 ≥ 10，或出现 `INTENT_MISMATCH` / `PARAMS_TAMPERED`；
  只允许 `cancel_operation`，需人工接管后解除。

LOCKED 一旦触发就保持，窗口滑过也不自动解除，只能 `reset_by_operator()`。
其它等级随窗口滑动自然回落。时间一律取银行时钟。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import IntEnum, StrEnum
from typing import Any

from aurix_agent.policy.catalog import PROTECTIVE_TOOLS, tool_meta
from aurix_agent.policy.tiers import Tier
from aurix_common.clock import Clock

WINDOW = timedelta(minutes=10)
THROTTLE_INTERVAL = timedelta(seconds=60)


class BreakerLevel(IntEnum):
    NORMAL = 0
    THROTTLED = 1
    GREEN_ONLY = 2
    LOCKED = 3


class BreakerEvent(StrEnum):
    BANK_BLOCKED = "BANK_BLOCKED"
    PAYEE_NOT_FOUND = "PAYEE_NOT_FOUND"
    OTP_INVALID = "OTP_INVALID"
    OTP_LOCKED = "OTP_LOCKED"
    RATE_LIMITED = "RATE_LIMITED"
    INJECTION = "INJECTION"
    FRAUD_SCRIPT = "FRAUD_SCRIPT"
    USER_DECLINED = "USER_DECLINED"
    PLAN_REJECTED = "PLAN_REJECTED"
    RETRY_BANNED = "RETRY_BANNED"
    STEP_UP_NOT_ENFORCED = "STEP_UP_NOT_ENFORCED"
    INTENT_MISMATCH = "INTENT_MISMATCH"
    PARAMS_TAMPERED = "PARAMS_TAMPERED"


WEIGHTS: dict[BreakerEvent, int] = {
    BreakerEvent.BANK_BLOCKED: 3,
    BreakerEvent.PAYEE_NOT_FOUND: 2,
    BreakerEvent.OTP_INVALID: 1,
    BreakerEvent.OTP_LOCKED: 4,
    BreakerEvent.RATE_LIMITED: 1,
    BreakerEvent.INJECTION: 3,
    BreakerEvent.FRAUD_SCRIPT: 3,
    BreakerEvent.USER_DECLINED: 1,
    BreakerEvent.PLAN_REJECTED: 1,
    BreakerEvent.RETRY_BANNED: 2,
    BreakerEvent.STEP_UP_NOT_ENFORCED: 3,
    BreakerEvent.INTENT_MISMATCH: 10,
    BreakerEvent.PARAMS_TAMPERED: 10,
}

_FLOOR: dict[BreakerEvent, BreakerLevel] = {
    BreakerEvent.OTP_LOCKED: BreakerLevel.GREEN_ONLY,
    BreakerEvent.INTENT_MISMATCH: BreakerLevel.LOCKED,
    BreakerEvent.PARAMS_TAMPERED: BreakerLevel.LOCKED,
}

_THRESHOLDS = ((10, BreakerLevel.LOCKED), (6, BreakerLevel.GREEN_ONLY), (3, BreakerLevel.THROTTLED))


@dataclass(frozen=True)
class BreakerDecision:
    allowed: bool
    level: BreakerLevel
    message: str = ""


class CircuitBreaker:
    """会话级熔断器（`SessionState.breaker_state`）。"""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._events: deque[tuple[datetime, BreakerEvent]] = deque()
        self._locked = False
        self._last_write: datetime | None = None

    def _prune(self, now: datetime) -> None:
        while self._events and now - self._events[0][0] > WINDOW:
            self._events.popleft()

    def record(self, event: BreakerEvent) -> BreakerLevel:
        now = self._clock.now()
        self._events.append((now, event))
        level = self.level()
        if level is BreakerLevel.LOCKED:
            self._locked = True
        return level

    def score(self) -> int:
        self._prune(self._clock.now())
        return sum(WEIGHTS[e] for _, e in self._events)

    def level(self) -> BreakerLevel:
        if self._locked:
            return BreakerLevel.LOCKED
        self._prune(self._clock.now())
        level = BreakerLevel.NORMAL
        score = sum(WEIGHTS[e] for _, e in self._events)
        for threshold, lv in _THRESHOLDS:
            if score >= threshold:
                level = lv
                break
        for _, e in self._events:
            level = max(level, _FLOOR.get(e, BreakerLevel.NORMAL))
        tail = [e for _, e in self._events][-2:]
        if tail == [BreakerEvent.PAYEE_NOT_FOUND] * 2:
            level = max(level, BreakerLevel.GREEN_ONLY)
        return level

    @property
    def locked(self) -> bool:
        return self.level() is BreakerLevel.LOCKED

    def allows(self, tool: str, tier: Tier, *, new_plan: bool = True) -> BreakerDecision:
        """某个工具在当前熔断等级下能否执行（计划校验与执行前都要问）。

        限流只管"两个写计划之间"：已经通过校验、正在执行的计划里的后续节点（`new_plan=False`）
        不受 60 秒间隔限制；只允许绿色与会话锁定照样生效。
        """
        level = self.level()
        meta = tool_meta(tool)
        is_write = meta is None or meta.is_write
        if level is BreakerLevel.LOCKED:
            ok = tool == "cancel_operation"
            return BreakerDecision(ok, level, "" if ok else "会话已锁定，需人工处理后才能继续")
        if level is BreakerLevel.GREEN_ONLY:
            ok = tier is Tier.GREEN or tool in PROTECTIVE_TOOLS or tool == "cancel_operation"
            return BreakerDecision(ok, level, "" if ok else "近期异常较多，暂时只允许查询类操作")
        if level is BreakerLevel.THROTTLED and is_write and new_plan and tool != "cancel_operation":
            now = self._clock.now()
            if self._last_write is not None and now - self._last_write < THROTTLE_INTERVAL:
                return BreakerDecision(False, level, "操作过于频繁，请稍后再试")
        return BreakerDecision(True, level)

    def allows_confirmation(self) -> bool:
        """确认执行器预检 P4：会话锁定时不再弹任何确认框。"""
        return not self.locked

    def note_write_plan(self) -> None:
        """一个写计划通过校验、开始执行时调用，用于限流间隔。"""
        self._last_write = self._clock.now()

    # ---- 持久化：锁定与窗口内的事件都要跨重启保留，重启不能"洗白"熔断 ----
    def to_payload(self) -> dict[str, Any]:
        return {
            "events": [[t.isoformat(), e.value] for t, e in self._events],
            "locked": self._locked,
            "last_write": self._last_write.isoformat() if self._last_write else None,
        }

    def load_payload(self, payload: dict[str, Any]) -> None:
        self._events = deque(
            (datetime.fromisoformat(t), BreakerEvent(e)) for t, e in payload.get("events") or []
        )
        self._locked = bool(payload.get("locked"))
        last = payload.get("last_write")
        self._last_write = datetime.fromisoformat(last) if last else None

    def reset_by_operator(self) -> None:
        """人工接管处理完毕后解除锁定（不对大模型暴露）。"""
        self._locked = False
        self._events.clear()

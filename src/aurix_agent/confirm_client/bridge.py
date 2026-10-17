"""确认执行器结果与 S3 策略内核 / 预留账本之间的衔接。

- `breaker_events`：执行器写回的 `signals` / 状态 → 运行时熔断器的 `BreakerEvent`
  （两边命名不同：执行器用澜台的错误码，熔断器用自己的事件名）。
- `ledger_approval`：核销 `agent_action` 放行凭证，通过后才构造账本认可的 `LedgerApproval`。
  请求确认和核销都必须用 `ledger_confirm_payload(kind, payload)` 作为绑定内容，
  这样凭证与账本的 `change_hash` 绑定的是同一份变更。
"""

from __future__ import annotations

from typing import Any

from aurix_agent.confirm_client.client import ConfirmClient
from aurix_agent.confirm_client.models import ConfirmationOutcome, OutcomeStatus
from aurix_agent.policy import BreakerEvent
from aurix_agent.reserve.ledger import LedgerApproval, change_hash

_SIGNAL_EVENTS: dict[str, BreakerEvent] = {
    "OTP_INVALID": BreakerEvent.OTP_INVALID,
    "OTP_LOCKED": BreakerEvent.OTP_LOCKED,
    "RATE_LIMITED": BreakerEvent.RATE_LIMITED,
    "RISK_BLOCKED": BreakerEvent.BANK_BLOCKED,
    "INTENT_MISMATCH": BreakerEvent.INTENT_MISMATCH,
    "PARAMS_TAMPERED": BreakerEvent.PARAMS_TAMPERED,
    "STEP_UP_NOT_ENFORCED": BreakerEvent.STEP_UP_NOT_ENFORCED,
    "user_dismissed": BreakerEvent.USER_DECLINED,
}


def breaker_events(outcome: ConfirmationOutcome) -> list[BreakerEvent]:
    """一次确认结果应计入熔断器的事件（按出现顺序，含重复的 OTP_INVALID）。"""
    events = [_SIGNAL_EVENTS[s] for s in outcome.signals if s in _SIGNAL_EVENTS]
    aborted = outcome.error is not None and outcome.error.code == "ABORTED"
    # 用户点了拒绝：执行器不发信号（关闭才发），这里补记一次"用户拒绝"；运行时主动取消不算
    if outcome.status is OutcomeStatus.CANCELLED and not aborted:
        events.append(BreakerEvent.USER_DECLINED)
    return events


def ledger_confirm_payload(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """预留创建 / 释放确认框绑定的内容：与账本 `change_hash` 用同一份数据。"""
    return {"kind": kind, **payload}


async def ledger_approval(
    client: ConfirmClient,
    token: str,
    *,
    kind: str,
    payload: dict[str, Any],
    session_id: str,
    plan_id: str,
    node_id: str,
) -> LedgerApproval | None:
    """执行器核销通过才返回 `LedgerApproval`；失败、过期、重放、执行器连不上都返回 None。"""
    ok = await client.verify_approval(
        token,
        "agent_action",
        payload=ledger_confirm_payload(kind, payload),
        session_id=session_id,
        plan_id=plan_id,
        node_id=node_id,
    )
    if not ok:
        return None
    return LedgerApproval(
        kind=kind, plan_id=plan_id, node_id=node_id, payload_hash=change_hash(kind, payload)
    )

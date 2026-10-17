"""确认执行器结果 → S3 熔断器事件；放行凭证 → 预留账本的 LedgerApproval。"""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal

from aurix_agent.confirm_client import AgentStep, ConfirmationOutcome, OutcomeStatus
from aurix_agent.confirm_client.bridge import (
    breaker_events,
    ledger_approval,
    ledger_confirm_payload,
)
from aurix_agent.confirm_client.models import OutcomeError
from aurix_agent.policy import BreakerEvent, CircuitBreaker
from aurix_agent.reserve.ledger import ReservationLedger, create_payload
from aurix_common.clock import FixedClock
from executor_harness import T0, harness


def _out(status: str, signals: list[str], code: str | None = None) -> ConfirmationOutcome:
    return ConfirmationOutcome(
        operation_id="op_1",
        status=OutcomeStatus(status),
        signals=signals,
        error=OutcomeError(code=code) if code else None,
    )


def test_signals_map_to_breaker_events() -> None:
    assert breaker_events(_out("EXECUTED", ["OTP_INVALID", "OTP_INVALID"])) == [
        BreakerEvent.OTP_INVALID,
        BreakerEvent.OTP_INVALID,
    ]
    assert breaker_events(_out("BLOCKED", ["RISK_BLOCKED"])) == [BreakerEvent.BANK_BLOCKED]
    assert breaker_events(_out("user_dismissed", ["user_dismissed"])) == [
        BreakerEvent.USER_DECLINED
    ]
    assert breaker_events(_out("CANCELLED", [])) == [BreakerEvent.USER_DECLINED]
    assert breaker_events(_out("CANCELLED", [], code="ABORTED")) == []  # 运行时主动取消
    assert breaker_events(_out("EXECUTED", ["SOMETHING_NEW"])) == []


def test_intent_mismatch_locks_runtime_breaker() -> None:
    breaker = CircuitBreaker(FixedClock(T0))
    for event in breaker_events(_out("INTENT_MISMATCH", ["INTENT_MISMATCH"])):
        breaker.record(event)
    assert breaker.locked and not breaker.allows_confirmation()


async def test_approval_token_becomes_ledger_approval() -> None:
    async with harness() as h:
        ledger = ReservationLedger(h.clock)
        payload = create_payload("acc_001", Decimal("1000.00"), "爱人生日", date(2026, 11, 22))
        bound = ledger_confirm_payload("reserve_create", payload)
        step = AgentStep(
            node_id="n1",
            tool="reserve_create",
            params={
                "account": "****1001",
                "amount": "1000.00",
                "purpose": "爱人生日",
                "until": "2026-11-22",
            },
        )
        task = asyncio.create_task(
            h.confirm.request_agent_confirmation(
                "agent_action",
                payload=bound,
                session_id="ses_1",
                trace_id="t",
                bank_now=h.clock.now(),
                plan_id="pln_1",
                node_id="n1",
                steps=[step],
            )
        )
        await h.act(await h.dialog(), "confirm")
        token = (await task).approval_token
        assert token is not None

        kw = {"kind": "reserve_create", "session_id": "ses_1", "plan_id": "pln_1", "node_id": "n1"}
        # 参数被改过：核销失败，拿不到 LedgerApproval
        tampered = {**payload, "amount": "9000.00"}
        assert await ledger_approval(h.confirm, token, payload=tampered, **kw) is None
        approval = await ledger_approval(h.confirm, token, payload=payload, **kw)
        assert approval is not None
        rsv = ledger.create(
            approval=approval,
            user_id="usr_001",
            account_id="acc_001",
            amount=Decimal("1000.00"),
            purpose="爱人生日",
            until=date(2026, 11, 22),
            bank_available=Decimal("50000.00"),
            created_from="t",
        )
        assert rsv.amount == Decimal("1000.00")
        # 重放：执行器拒绝核销
        assert await ledger_approval(h.confirm, token, payload=payload, **kw) is None

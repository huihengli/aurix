"""执行器的当日扣款账与 P8 日累计下限：只算更早创建的，只会加严。"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from aurix_executor.debit_book import DebitBook
from aurix_executor.models import ExecOperation, OutcomeStatus, RequiredMin
from aurix_executor.prechecks import executor_floor

T0 = datetime.fromisoformat("2026-11-22T10:00:00+08:00")


def _op(
    op_id: str,
    amount: str = "600.00",
    *,
    at: datetime = T0,
    op_type: str = "transfer",
) -> ExecOperation:
    return ExecOperation.model_validate(
        {
            "operation_id": op_id,
            "type": op_type,
            "status": "PREPARED",
            "initiator": "agent",
            "summary": {"amount": amount},
            "risk": {"level": "low", "required_action": "confirm", "reasons": []},
            "expires_at": (at + timedelta(minutes=5)).isoformat(),
            "created_at": at.isoformat(),
        }
    )


def test_prior_counts_only_earlier_open_or_executed_same_day() -> None:
    book = DebitBook()
    book.open("usr_1", _op("op_1", at=T0))
    book.open("usr_1", _op("op_2", "100.00", at=T0 + timedelta(seconds=1)))
    book.open("usr_1", _op("op_late", "900.00", at=T0 + timedelta(minutes=2)))
    book.open("usr_2", _op("op_x", "900.00", at=T0))  # 别的用户
    book.open("usr_1", _op("op_y", "900.00", at=T0 - timedelta(days=1)))  # 前一天
    me = _op("op_me", at=T0 + timedelta(minutes=1))
    assert book.prior("usr_1", me) == Decimal("700.00")
    book.settle("op_2", OutcomeStatus.USER_DISMISSED)
    assert book.prior("usr_1", me) == Decimal("600.00")
    book.settle("op_1", OutcomeStatus.EXECUTED)
    book.settle("op_1", OutcomeStatus.CANCELLED)  # 已执行的不会被后来的结局抹掉
    assert book.prior("usr_1", me) == Decimal("600.00")


def test_prior_ignores_non_debits_and_itself() -> None:
    book = DebitBook()
    book.open("usr_1", _op("op_dep", "5000.00", op_type="deposit_create"))
    me = _op("op_me", at=T0 + timedelta(seconds=5))
    book.open("usr_1", me)
    assert book.prior("usr_1", me) == Decimal("0")


def test_floor_turns_otp_when_prior_plus_amount_exceeds_threshold() -> None:
    op = _op("op_me", "600.00")
    assert executor_floor(op)[0] is RequiredMin.CONFIRM
    assert executor_floor(op, Decimal("400.00"))[0] is RequiredMin.CONFIRM  # 正好 1000
    floor, why = executor_floor(op, Decimal("400.01"))
    assert floor is RequiredMin.OTP and why is not None and "当日" in why

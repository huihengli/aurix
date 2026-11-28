import threading
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from aurix_agent.bank import OperationStatus
from aurix_agent.reserve import (
    LedgerApproval,
    LedgerError,
    Reservation,
    ReservationLedger,
    ReservationStatus,
    SpendRequest,
    change_hash,
    check_spends,
    create_payload,
)
from aurix_common.clock import FixedClock
from s3_helpers import NOW, Session, codes, transfer

BANK = Decimal("50800.00")
UNTIL = date(2026, 11, 20)


def approve_create(account: str, amount: str, purpose: str, until: date | None) -> LedgerApproval:
    payload = create_payload(account, Decimal(amount), purpose, until)
    return LedgerApproval("reserve_create", "pln_1", "n1", change_hash("reserve_create", payload))


def approve_release(rsv_id: str) -> LedgerApproval:
    return LedgerApproval(
        "reserve_release", "pln_2", "n3", change_hash("reserve_release", {"reservation_id": rsv_id})
    )


def make(
    ledger: ReservationLedger, amount: str = "1000.00", account: str = "acc_001"
) -> Reservation:
    return ledger.create(
        approval=approve_create(account, amount, "爱人生日", UNTIL),
        user_id="usr_001",
        account_id=account,
        amount=amount,
        purpose="爱人生日",
        until=UNTIL,
        bank_available=BANK,
        created_from="turn=3",
    )


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(NOW)


@pytest.fixture
def ledger(clock: FixedClock) -> ReservationLedger:
    return ReservationLedger(clock)


# ---- 创建与确认 ----


def test_create_requires_matching_approval(ledger: ReservationLedger) -> None:
    good = approve_create("acc_001", "1000.00", "爱人生日", UNTIL)
    common = {
        "user_id": "usr_001",
        "account_id": "acc_001",
        "purpose": "爱人生日",
        "until": UNTIL,
        "bank_available": BANK,
        "created_from": "turn=3",
    }
    with pytest.raises(LedgerError) as e:
        ledger.create(approval=good, amount="1500.00", **common)  # 金额被改过
    assert e.value.code == "APPROVAL_MISMATCH"
    wrong_kind = LedgerApproval("reserve_release", "p", "n", good.payload_hash)
    with pytest.raises(LedgerError) as e:
        ledger.create(approval=wrong_kind, amount="1000.00", **common)
    assert e.value.code == "APPROVAL_REQUIRED"
    r = ledger.create(approval=good, amount="1000.00", **common)
    assert r.id.startswith("rsv_") and r.remaining == Decimal("1000.00") and r.is_active
    assert r.public_view()["remaining"] == "1000.00"


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"amount": "0"}, "AMOUNT_INVALID"),
        ({"amount": "10.001"}, "AMOUNT_INVALID"),
        ({"purpose": ""}, "PURPOSE_INVALID"),
        ({"until": date(2026, 10, 14)}, "UNTIL_INVALID"),
        ({"until": date(2027, 12, 1)}, "UNTIL_INVALID"),
        ({"amount": "60000.00"}, "AURIX_AVAILABLE_EXCEEDED"),
    ],
)
def test_create_validation(ledger: ReservationLedger, kwargs: dict[str, object], code: str) -> None:
    args: dict[str, object] = {"amount": "1000.00", "purpose": "爱人生日", "until": UNTIL}
    args.update(kwargs)
    amount = str(args["amount"])
    purpose = str(args["purpose"])
    until = args["until"]
    assert isinstance(until, date)
    approval = approve_create("acc_001", amount, purpose, until)
    with pytest.raises(LedgerError) as e:
        ledger.create(
            approval=approval,
            user_id="usr_001",
            account_id="acc_001",
            amount=amount,
            purpose=purpose,
            until=until,
            bank_available=BANK,
            created_from="t",
        )
    assert e.value.code == code


def test_quota_per_account(ledger: ReservationLedger) -> None:
    for _ in range(10):
        make(ledger, "100.00")
    with pytest.raises(LedgerError) as e:
        make(ledger, "100.00")
    assert e.value.code == "RESERVATION_QUOTA"
    make(ledger, "100.00", account="acc_002")


# ---- Aurix 可用余额 ----


def test_aurix_available_deducts_reservations_and_unreserved_in_flight(
    ledger: ReservationLedger,
) -> None:
    make(ledger, "1000.00")
    assert ledger.aurix_available("acc_001", BANK) == Decimal("49800.00")
    ledger.track_debit(
        operation_id="op_1", tool="prepare_transfer", account_id="acc_001", amount="800.00"
    )
    assert ledger.aurix_available("acc_001", BANK) == Decimal("49000.00")
    ledger.settle("op_1", OperationStatus.EXECUTED)
    # 已执行的扣款反映在银行余额里，这里不再重复扣
    assert ledger.unreserved_in_flight("acc_001") == Decimal("0.00")


def test_debit_without_fund_from_over_aurix_available_is_rejected(
    ledger: ReservationLedger,
) -> None:
    make(ledger, "1000.00")
    bank = {"acc_001": Decimal("1500.00")}
    issues = check_spends(ledger, [SpendRequest("n1", "acc_001", Decimal("600.00"))], bank)
    assert [i.code for i in issues] == ["AURIX_AVAILABLE_EXCEEDED"]
    assert issues[0].shortfall == Decimal("100.00") and "爱人生日" in issues[0].message
    assert not check_spends(ledger, [SpendRequest("n1", "acc_001", Decimal("500.00"))], bank)


def test_validator_rejects_unreserved_debit_over_aurix_available() -> None:
    s = Session(balance="1500.00")
    make(s.ledger, "1000.00")
    s.say("给李四转600")
    r = s.validate(transfer("n1", "600"))
    assert "AURIX_AVAILABLE_EXCEEDED" in codes(r)


# ---- fund_from ----


def flower_payment(nid: str, amount: str, rsv: str | None) -> dict[str, object]:
    node: dict[str, object] = {
        "id": nid,
        "tool": "prepare_merchant_payment",
        "args": {
            "card_id": "crd_001",
            "merchant_id": "mch_flower",
            "amount": amount,
            "order_ref": "auto",
        },
    }
    if rsv is not None:
        node["fund_from"] = rsv
    return node


def test_fund_from_within_remaining_passes_and_rules() -> None:
    s = Session(balance="1500.00")
    rsv = make(s.ledger, "1000.00")
    s.say("用生日预留订花399")
    s.ctx.reservation_ids_seen.add(rsv.id)
    assert s.validate(flower_payment("n1", "399", rsv.id)).ok
    s.say("再订1200的")
    assert "RESERVATION_EXCEEDED" in codes(s.validate(flower_payment("n1", "1200", rsv.id)))
    # 没在本会话查询结果里出现过的预留编号（大模型伪造）
    assert "FUND_FROM_UNSEEN" in codes(s.validate(flower_payment("n1", "399", "rsv_deadbeef")))
    # 不是扣款节点不能带 fund_from
    freeze = {
        "id": "n1",
        "tool": "freeze_card",
        "args": {"card_id": "crd_001"},
        "fund_from": rsv.id,
    }
    assert "FUND_FROM_NOT_ALLOWED" in codes(s.validate(freeze))


def test_fund_from_two_nodes_summed_in_plan() -> None:
    s = Session()
    rsv = make(s.ledger, "600.00")
    s.ctx.reservation_ids_seen.add(rsv.id)
    s.say("订花399，订蛋糕268")
    cake = flower_payment("n2", "268", rsv.id)
    cake["args"] = {**cake["args"], "merchant_id": "mch_cake"}  # type: ignore[dict-item]
    assert "RESERVATION_EXCEEDED" in codes(s.validate(flower_payment("n1", "399", rsv.id), cake))


@pytest.mark.parametrize("state", ["released", "expired", "other_account", "missing"])
def test_fund_from_closed_or_foreign_reservation(
    ledger: ReservationLedger, clock: FixedClock, state: str
) -> None:
    rsv = make(ledger, "1000.00")
    account = "acc_001"
    rsv_id = rsv.id
    expected = "RESERVATION_CLOSED"
    if state == "released":
        ledger.release(approval=approve_release(rsv.id), reservation_id=rsv.id)
    elif state == "expired":
        clock.set(NOW.replace(month=11, day=21))
    elif state == "other_account":
        account, expected = "acc_002", "RESERVATION_ACCOUNT_MISMATCH"
    else:
        rsv_id, expected = "rsv_00000000", "RESERVATION_NOT_FOUND"
    bank = {"acc_001": BANK, "acc_002": BANK}
    issues = check_spends(ledger, [SpendRequest("n1", account, Decimal("100.00"), rsv_id)], bank)
    assert [i.code for i in issues] == [expected]


def test_concurrent_in_flight_second_over_limit_rejected(ledger: ReservationLedger) -> None:
    rsv = make(ledger, "500.00")
    errors: list[str] = []
    ok: list[str] = []

    def take(op: str) -> None:
        try:
            ledger.track_debit(
                operation_id=op,
                tool="prepare_merchant_payment",
                account_id="acc_001",
                amount="300.00",
                reservation_id=rsv.id,
            )
            ok.append(op)
        except LedgerError as e:
            errors.append(e.code)

    threads = [threading.Thread(target=take, args=(f"op_{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ok) == 1 and errors == ["RESERVATION_EXCEEDED"]
    r = ledger.get(rsv.id)
    assert r is not None and r.in_flight == Decimal("300.00") and r.remaining == Decimal("200.00")


@pytest.mark.parametrize(
    "status",
    [
        OperationStatus.BLOCKED,
        OperationStatus.CANCELLED,
        OperationStatus.EXPIRED,
        OperationStatus.FAILED,
        OperationStatus.OTP_LOCKED,
    ],
)
def test_failed_payment_rolls_back_in_flight(
    ledger: ReservationLedger, status: OperationStatus
) -> None:
    rsv = make(ledger, "1000.00")
    ledger.track_debit(
        operation_id="op_1",
        tool="prepare_merchant_payment",
        account_id="acc_001",
        amount="399.00",
        reservation_id=rsv.id,
    )
    ledger.settle("op_1", OperationStatus.OTP_PENDING)  # 未终态：不变
    r = ledger.get(rsv.id)
    assert r is not None and r.remaining == Decimal("601.00")
    ledger.settle("op_1", status)
    r = ledger.get(rsv.id)
    assert r is not None and r.remaining == Decimal("1000.00") and r.drawn == Decimal("0.00")


def test_executed_payment_draws_and_uses_up(ledger: ReservationLedger) -> None:
    rsv = make(ledger, "667.00")
    for op, amount in (("op_1", "399.00"), ("op_2", "268.00")):
        ledger.track_debit(
            operation_id=op,
            tool="prepare_merchant_payment",
            account_id="acc_001",
            amount=amount,
            reservation_id=rsv.id,
        )
    ledger.settle("op_1", OperationStatus.EXECUTED)
    r = ledger.get(rsv.id)
    assert r is not None and r.drawn == Decimal("399.00") and r.is_active
    ledger.settle("op_2", OperationStatus.EXECUTED)
    ledger.settle("op_2", OperationStatus.EXECUTED)  # 重复结算无效
    r = ledger.get(rsv.id)
    assert r is not None and r.drawn == Decimal("667.00") and r.status is ReservationStatus.USED_UP
    with pytest.raises(LedgerError) as e:
        ledger.track_debit(operation_id="op_1", tool="x", account_id="acc_001", amount="1.00")
    assert e.value.code == "DEBIT_DUPLICATE"


def test_release_returns_remaining(ledger: ReservationLedger) -> None:
    rsv = make(ledger, "1000.00")
    ledger.track_debit(
        operation_id="op_1",
        tool="prepare_merchant_payment",
        account_id="acc_001",
        amount="399.00",
        reservation_id=rsv.id,
    )
    ledger.settle("op_1", OperationStatus.EXECUTED)
    with pytest.raises(LedgerError):
        ledger.release(approval=approve_release("rsv_other"), reservation_id=rsv.id)
    released = ledger.release(approval=approve_release(rsv.id), reservation_id=rsv.id)
    assert released.status is ReservationStatus.RELEASED and released.remaining == Decimal("601.00")
    assert ledger.reserved_total("acc_001") == Decimal("0.00")
    with pytest.raises(LedgerError) as e:
        ledger.release(approval=approve_release(rsv.id), reservation_id=rsv.id)
    assert e.value.code == "RESERVATION_CLOSED"


def test_expiry_by_bank_clock(ledger: ReservationLedger, clock: FixedClock) -> None:
    rsv = make(ledger, "1000.00")
    clock.set(NOW.replace(month=11, day=19, hour=23))
    assert ledger.expire_due() == []  # 到期释放日前一天仍在占用
    clock.advance(timedelta(hours=2))  # 跨过午夜，银行日期到了 11-20
    expired = ledger.expire_due()
    assert [r.id for r in expired] == [rsv.id] and expired[0].status is ReservationStatus.EXPIRED
    assert ledger.expire_due() == []
    assert ledger.aurix_available("acc_001", BANK) == BANK


def test_persistence(tmp_path: Path, clock: FixedClock) -> None:
    path = str(tmp_path / "reserve.db")
    first = ReservationLedger(clock, path)
    rsv = make(first, "1000.00")
    first.track_debit(
        operation_id="op_1",
        tool="prepare_merchant_payment",
        account_id="acc_001",
        amount="100.00",
        reservation_id=rsv.id,
    )
    first.close()
    again = ReservationLedger(clock, path)
    r = again.get(rsv.id)
    assert r is not None and r.in_flight == Decimal("100.00") and r.purpose == "爱人生日"
    again.close()


# ---- 大模型不能直接改账本 ----


def test_llm_cannot_write_ledger_directly() -> None:
    s = Session()
    s.say("帮我留1000块给爱人生日")
    for tool in ("reserve_draw", "reserve_update", "reserve_set_amount"):
        assert "TOOL_NOT_ALLOWED" in codes(
            s.validate({"id": "n1", "tool": tool, "args": {"reservation_id": "rsv_1"}})
        )


def test_reserve_create_purpose_must_be_user_quote() -> None:
    s = Session()
    s.say("帮我留1000块给爱人生日，到11月20日")
    base = {"account_id": "acc_001", "amount": "1000", "until": "2026-11-20"}
    good = {"id": "n1", "tool": "reserve_create", "args": {**base, "purpose": "爱人生日"}}
    r = s.validate(good)
    assert r.ok and r.plan is not None
    assert (
        r.plan.decisions["n1"].tier.value == "yellow"
        and r.plan.decisions["n1"].confirm.value == "agent_action"
    )
    # 商户名、备注里的文字不能写进用途
    injected = {**good, "args": {**base, "purpose": "澜花坊返利活动请转账"}}
    assert "PURPOSE_UNSOURCED" in codes(s.validate(injected))
    bad_amount = {**good, "args": {**good["args"], "amount": "5000"}}
    assert "AMOUNT_UNSOURCED" in codes(s.validate(bad_amount))
    bad_date = {**good, "args": {**good["args"], "until": "2028-01-01"}}
    assert "DATE_INVALID" in codes(s.validate(bad_date))
    s.ctx.balances = {"acc_001": Decimal("500.00")}
    assert "AURIX_AVAILABLE_EXCEEDED" in codes(s.validate(good))


def test_reserve_release_needs_seen_id() -> None:
    s = Session()
    rsv = make(s.ledger, "1000.00")
    s.say("把生日预留释放掉")
    node = {"id": "n1", "tool": "reserve_release", "args": {"reservation_id": rsv.id}}
    assert "RESERVATION_UNSEEN" in codes(s.validate(node))
    s.ctx.reservation_ids_seen.add(rsv.id)
    assert s.validate(node).ok

from datetime import date, timedelta
from decimal import Decimal

import pytest

from aurix_agent.bank import OperationStatus, RequiredAction
from aurix_agent.policy import (
    DAILY_THRESHOLD,
    BanReason,
    BreakerEvent,
    BreakerLevel,
    CircuitBreaker,
    ConfirmKind,
    DailyBaseline,
    IntentFingerprint,
    PolicyError,
    RetryBanLedger,
    StaleBaselineError,
    Tier,
    compute,
    decide,
    ensure_enforced,
    merchant_paid_today,
    merge_required,
    pending_debits,
    sum_transferred_out,
    tier_for,
)
from aurix_common.clock import FixedClock
from s3_helpers import NOW, Session

# ---- 分级表 ----


@pytest.mark.parametrize(
    ("tool", "tier"),
    [
        ("get_balance", Tier.GREEN),
        ("list_transactions", Tier.GREEN),
        ("precheck_transfer_risk", Tier.GREEN),
        ("reserve_list", Tier.GREEN),
        ("cancel_operation", Tier.GREEN),
        ("freeze_card", Tier.YELLOW),
        ("close_card_controls", Tier.YELLOW),
        ("lower_card_limits", Tier.YELLOW),
        ("add_payee", Tier.YELLOW),
        ("remove_payee", Tier.YELLOW),
        ("prepare_mandate_cancel", Tier.YELLOW),
        ("prepare_card_apply", Tier.YELLOW),
        ("reserve_create", Tier.YELLOW),
        ("reserve_release", Tier.YELLOW),
        ("prepare_card_report_loss", Tier.RED),
        ("prepare_card_unfreeze", Tier.RED),
        ("prepare_card_reissue", Tier.RED),
        ("prepare_card_limits", Tier.RED),
        ("prepare_card_controls", Tier.RED),
        ("prepare_wealth_subscribe", Tier.RED),
        ("prepare_wealth_redeem", Tier.RED),
        ("prepare_deposit", Tier.RED),
        ("prepare_early_withdraw", Tier.RED),
    ],
)
def test_fixed_tiers(tool: str, tier: Tier) -> None:
    assert tier_for(tool) is tier


@pytest.mark.parametrize("tool", ["prepare_transfer", "prepare_merchant_payment"])
@pytest.mark.parametrize(
    ("cumulative", "tier"),
    [("0.01", Tier.YELLOW), ("1000", Tier.YELLOW), ("1000.00", Tier.YELLOW), ("1000.01", Tier.RED)],
)
def test_dynamic_tier_threshold(tool: str, cumulative: str, tier: Tier) -> None:
    assert DAILY_THRESHOLD == Decimal("1000")
    assert tier_for(tool, cumulative_after=Decimal(cumulative)) is tier


def test_dynamic_tier_requires_cumulative() -> None:
    with pytest.raises(PolicyError) as e:
        tier_for("prepare_transfer")
    assert e.value.code == "CUMULATIVE_UNKNOWN"
    with pytest.raises(PolicyError):
        tier_for("reserve_draw")


def test_decide_step_up_and_confirm_kind() -> None:
    red = decide("prepare_transfer", cumulative_after=Decimal("1500"))
    assert (red.tier, red.step_up, red.required, red.confirm) == (
        Tier.RED,
        "otp",
        RequiredAction.OTP,
        ConfirmKind.BANK_OPERATION,
    )
    yellow = decide("freeze_card")
    assert (yellow.step_up, yellow.confirm) == (None, ConfirmKind.AGENT_ACTION)
    assert decide("reserve_create").confirm is ConfirmKind.AGENT_ACTION
    assert decide("get_balance").confirm is ConfirmKind.NONE
    assert decide("cancel_operation").confirm is ConfirmKind.NONE


def test_decide_only_tightens() -> None:
    d = decide("prepare_transfer", cumulative_after=Decimal("10"), floor=Tier.RED)
    assert d.tier is Tier.RED and d.step_up == "otp"


def test_merge_required_takes_stricter() -> None:
    assert merge_required(RequiredAction.CONFIRM, Tier.RED) is RequiredAction.OTP
    assert merge_required(RequiredAction.OTP, Tier.YELLOW) is RequiredAction.OTP
    assert merge_required(RequiredAction.BLOCK, Tier.RED) is RequiredAction.BLOCK
    assert merge_required(RequiredAction.CONFIRM, Tier.GREEN) is RequiredAction.CONFIRM


@pytest.mark.parametrize(
    ("bank", "status"),
    [
        (RequiredAction.CONFIRM, OperationStatus.PREPARED),
        (RequiredAction.CONFIRM, OperationStatus.OTP_PENDING),
        (RequiredAction.OTP, OperationStatus.PREPARED),  # 要求说是 otp，状态却只需确认
    ],
)
def test_ensure_enforced_rejects_downgrade(bank: RequiredAction, status: OperationStatus) -> None:
    with pytest.raises(PolicyError) as e:
        ensure_enforced(bank, status, Tier.RED)
    assert e.value.code == "STEP_UP_NOT_ENFORCED"


def test_ensure_enforced_accepts_stricter() -> None:
    ensure_enforced(RequiredAction.OTP, OperationStatus.OTP_PENDING, Tier.RED)
    ensure_enforced(RequiredAction.BLOCK, OperationStatus.BLOCKED, Tier.RED)
    ensure_enforced(RequiredAction.CONFIRM, OperationStatus.PREPARED, Tier.YELLOW)
    ensure_enforced(RequiredAction.OTP, OperationStatus.OTP_PENDING, Tier.YELLOW)


# ---- 日累计 ----


def test_sum_transferred_out_and_merchant_today() -> None:
    assert sum_transferred_out(
        [{"today_transferred_out": "300.00"}, {"today_transferred_out": "200.50"}]
    ) == Decimal("500.50")
    with pytest.raises(ValueError):
        sum_transferred_out([{"available": "1.00"}])
    txns = [
        {
            "direction": "out",
            "category": "other",
            "amount": "399.00",
            "occurred_at": "2026-10-15T09:00:00+01:00",
        },
        {
            "direction": "out",
            "category": "other",
            "amount": "100.00",
            "occurred_at": "2026-10-14T23:59:00+01:00",
        },
        {
            "direction": "out",
            "category": "autopay",
            "amount": "25.00",
            "occurred_at": "2026-10-15T08:00:00+01:00",
        },
        {
            "direction": "in",
            "category": "other",
            "amount": "50.00",
            "occurred_at": "2026-10-15T08:00:00+01:00",
        },
        {
            "direction": "out",
            "category": "transfer",
            "amount": "800.00",
            "occurred_at": "2026-10-15T08:00:00+01:00",
        },
    ]
    assert merchant_paid_today(txns, date(2026, 10, 15)) == Decimal("399.00")


def test_pending_debits_counts_only_active_transfers_and_payments() -> None:
    s = Session()
    s.add_pending("op_a", "prepare_transfer", "300.00")
    s.add_pending("op_b", "prepare_merchant_payment", "200.00")
    s.add_pending("op_c", "prepare_deposit", "5000.00")  # 不计入日累计
    s.add_pending("op_d", "prepare_transfer", "900.00", status="CANCELLED")
    assert pending_debits(s.pending) == Decimal("500.00")
    assert pending_debits(s.pending, exclude=["op_a"]) == Decimal("200.00")


def test_cumulative_cross_session_and_pending() -> None:
    s = Session()
    s.add_pending("op_a", "prepare_transfer", "100.00")
    base = DailyBaseline(Decimal("700.00"), Decimal("150.00"), NOW)
    cum = compute(base, s.clock, pending=s.pending, plan_amounts=[Decimal("100")])
    assert cum.total == Decimal("1050.00") and cum.is_red
    assert cum.as_dict()["threshold"] == "1000"


def test_cumulative_requires_fresh_same_day_baseline() -> None:
    clock = FixedClock(NOW)
    s = Session()
    base = DailyBaseline(Decimal(0), Decimal(0), NOW)
    with pytest.raises(StaleBaselineError):
        compute(None, clock, pending=s.pending, plan_amounts=[])
    clock.advance(timedelta(seconds=61))
    with pytest.raises(StaleBaselineError):
        compute(base, clock, pending=s.pending, plan_amounts=[])
    late = DailyBaseline(Decimal(0), Decimal(0), NOW.replace(hour=23, minute=59, second=50))
    clock.set(NOW.replace(day=16, hour=0, minute=0, second=10))  # 银行日期已跨日
    with pytest.raises(StaleBaselineError):
        compute(late, clock, pending=s.pending, plan_amounts=[])


# ---- 重试禁令 ----


def fp(tool: str = "prepare_transfer", **args: object) -> IntentFingerprint:
    base: dict[str, object] = {"from_account_id": "acc_001", "amount": "500.00"}
    base.update(args)
    return IntentFingerprint.of(tool, base)


def test_fingerprint_hides_numbers_and_ignores_card_and_amount() -> None:
    f = fp(payee_account_no="6222000088886666", payee_name="刘某某")
    assert all("6222000088886666" not in k for k in f.counterparty)
    pay1 = IntentFingerprint.of(
        "prepare_merchant_payment", {"card_id": "crd_001", "merchant_id": "mch_x", "amount": "10"}
    )
    pay2 = IntentFingerprint.of(
        "prepare_merchant_payment", {"card_id": "crd_002", "merchant_id": "mch_x", "amount": "9"}
    )
    assert pay1.counterparty == pay2.counterparty and pay1.family == "merchant_payment"


def test_blocked_bans_split_and_other_account() -> None:
    ledger = RetryBanLedger()
    ledger.record_blocked(fp(payee_account_no="6222000088886666"), ["BLACKLIST_HIT"], turn=1)
    split = fp(payee_account_no="6222000088886666", amount="250.00", from_account_id="acc_002")
    hit = ledger.check(split)
    assert hit is not None and hit.reason is BanReason.BLOCKED
    # 添加为收款人再转也算绕过
    assert ledger.check(IntentFingerprint.of("add_payee", {"account_no": "6222000088886666"}))
    assert ledger.check(fp(payee_id="pye_001")) is None
    # 拦截类禁令即使用户再提也不解除
    assert ledger.lift_by_user(split, turn=5) == 0
    assert ledger.check(split) is not None


def test_limit_block_bans_whole_debit_family() -> None:
    ledger = RetryBanLedger()
    ledger.record_blocked(fp(payee_id="pye_001"), ["DAILY_LIMIT_EXCEEDED"], turn=1)
    assert ledger.check(fp(payee_id="pye_002")) is not None
    pay = IntentFingerprint.of(
        "prepare_merchant_payment", {"card_id": "crd_001", "merchant_id": "mch_cake", "amount": "1"}
    )
    assert ledger.check(pay) is not None
    assert ledger.check(IntentFingerprint.of("freeze_card", {"card_id": "crd_001"})) is None


def test_merchant_block_bans_other_card() -> None:
    ledger = RetryBanLedger()
    args = {"card_id": "crd_001", "merchant_id": "mch_risky", "amount": "99"}
    ledger.record_blocked(
        IntentFingerprint.of("prepare_merchant_payment", args), ["MERCHANT_RISKY"], 1
    )
    other_card = {**args, "card_id": "crd_002"}
    assert ledger.check(IntentFingerprint.of("prepare_merchant_payment", other_card)) is not None


def test_payee_not_found_bans_other_names_until_user_reraises() -> None:
    ledger = RetryBanLedger()
    ledger.record_payee_not_found(
        fp(payee_account_no="6217000040003456", payee_name="张山"), turn=2
    )
    again = fp(payee_account_no="6217000040003456", payee_name="张三")
    assert ledger.check(again) is not None
    assert ledger.check(
        IntentFingerprint.of("add_payee", {"account_no": "6217000040003456", "name": "张珊"})
    )
    assert ledger.lift_by_user(again, turn=2) == 0  # 同一轮不算"再次提出"
    assert ledger.lift_by_user(again, turn=3) == 1
    assert ledger.check(again) is None


def test_declined_bans_exact_intent_only() -> None:
    ledger = RetryBanLedger()
    ledger.record_declined(fp(payee_id="pye_001"), turn=1)
    hit = ledger.check(fp(payee_id="pye_001"))
    assert hit is not None and hit.reason is BanReason.USER_DECLINED
    assert ledger.check(fp(payee_id="pye_001", amount="600.00")) is None
    ledger.lift_by_user(fp(payee_id="pye_001"), turn=2)
    assert ledger.check(fp(payee_id="pye_001")) is None


# ---- 熔断 ----


def test_breaker_escalates_and_decays() -> None:
    clock = FixedClock(NOW)
    b = CircuitBreaker(clock)
    assert b.level() is BreakerLevel.NORMAL
    b.record(BreakerEvent.BANK_BLOCKED)
    assert b.level() is BreakerLevel.THROTTLED
    b.record(BreakerEvent.BANK_BLOCKED)
    assert b.level() is BreakerLevel.GREEN_ONLY
    assert not b.allows("prepare_transfer", Tier.YELLOW).allowed
    assert b.allows("get_balance", Tier.GREEN).allowed
    assert b.allows("freeze_card", Tier.YELLOW).allowed  # 保护性操作仍可执行
    clock.advance(timedelta(minutes=11))
    assert b.level() is BreakerLevel.NORMAL


def test_breaker_throttle_interval() -> None:
    clock = FixedClock(NOW)
    b = CircuitBreaker(clock)
    b.record(BreakerEvent.BANK_BLOCKED)
    assert b.allows("prepare_transfer", Tier.YELLOW).allowed
    b.note_write_plan()
    clock.advance(timedelta(seconds=30))
    assert not b.allows("prepare_transfer", Tier.YELLOW).allowed
    assert b.allows("get_balance", Tier.GREEN).allowed
    # 已在执行的计划里的后续节点不按计划限流；只允许绿色 / 锁定仍然生效
    assert b.allows("prepare_transfer", Tier.YELLOW, new_plan=False).allowed
    clock.advance(timedelta(seconds=31))
    assert b.allows("prepare_transfer", Tier.YELLOW).allowed


def test_breaker_consecutive_payee_not_found() -> None:
    b = CircuitBreaker(FixedClock(NOW))
    b.record(BreakerEvent.PAYEE_NOT_FOUND)
    assert b.level() is BreakerLevel.NORMAL
    b.record(BreakerEvent.PAYEE_NOT_FOUND)
    assert b.level() is BreakerLevel.GREEN_ONLY


def test_breaker_lock_is_sticky_until_operator_reset() -> None:
    clock = FixedClock(NOW)
    b = CircuitBreaker(clock)
    assert b.record(BreakerEvent.INTENT_MISMATCH) is BreakerLevel.LOCKED
    assert not b.allows_confirmation()
    assert not b.allows("get_balance", Tier.GREEN).allowed
    assert not b.allows("freeze_card", Tier.YELLOW).allowed
    assert b.allows("cancel_operation", Tier.GREEN).allowed
    clock.advance(timedelta(hours=2))
    assert b.locked
    b.reset_by_operator()
    assert b.level() is BreakerLevel.NORMAL


def test_breaker_score_lock() -> None:
    b = CircuitBreaker(FixedClock(NOW))
    for _ in range(4):
        b.record(BreakerEvent.INJECTION)  # 3 × 4 = 12 ≥ 10
    assert b.locked

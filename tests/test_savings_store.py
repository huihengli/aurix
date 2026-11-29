"""存钱计划账本的状态机单测（`docs/自动存钱设计.md` §3.2、§3.3、§4）。

以期次为唯一真相：`saved` / `occupied_total` 都由期次状态算出来。这里逐条钉住
"逐期占用、顺延不改金额、越过截止日不再推进、到期释放、停用释放、哈希绑定"。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from aurix_agent.local_change import LocalApproval, LocalChangeError, change_hash
from aurix_agent.reserve import ReservationLedger
from aurix_agent.reserve.ledger import LedgerApproval, create_payload
from aurix_agent.reserve.ledger import change_hash as ledger_change_hash
from aurix_agent.savings import (
    MAX_PLANS_PER_ACCOUNT,
    InstallmentStatus,
    PlanStatus,
    SavingsError,
    SavingsStore,
    adjust_change,
    cancel_change,
    savings_change,
)
from aurix_common.clock import FixedClock
from executor_harness import PLUS1

START = date(2026, 11, 1)
NOW = datetime(2026, 11, 1, 9, 0, tzinfo=PLUS1)


def _store() -> tuple[SavingsStore, FixedClock]:
    clock = FixedClock(NOW)
    return SavingsStore(clock), clock


def _payload(target: str = "200", days: int = 10, cadence: int | None = None) -> dict[str, Any]:
    args: dict[str, Any] = {
        "account_id": "acc_001",
        "target_amount": target,
        "deadline": (START + timedelta(days=days)).isoformat(),
        "purpose": "买手机",
    }
    if cadence is not None:
        args["cadence_days"] = cadence
    return savings_change(args, START)


def _create(store: SavingsStore, payload: dict[str, Any] | None = None, *, available: str = "1000"):
    change = payload or _payload()
    approval = LocalApproval("savings_create", "pln_t", "n1", change_hash("savings_create", change))
    return store.create(
        approval=approval,
        user_id="u1",
        payload=change,
        available=Decimal(available),
        created_from="t",
    )


def _reserve(ledger: ReservationLedger, amount: str) -> None:
    """用户确认过的一笔资金预留（占住可用余额，与存钱计划合计判断）。"""
    payload = create_payload("acc_001", Decimal(amount), "买手机", None)
    ledger.create(
        approval=LedgerApproval(
            "reserve_create", "pln_t", "n1", ledger_change_hash("reserve_create", payload)
        ),
        user_id="u1",
        account_id="acc_001",
        amount=Decimal(amount),
        purpose="买手机",
        until=None,
        bank_available=Decimal("1000"),
        created_from="t",
    )


# ---------------- 写入必须经过用户确认 ----------------


def test_create_requires_matching_approval() -> None:
    store, _ = _store()
    change = _payload()
    tampered = {**change, "per_amount": "1.00"}
    with pytest.raises(LocalChangeError) as e:
        store.create(
            approval=LocalApproval(
                "savings_create", "pln_t", "n1", change_hash("savings_create", tampered)
            ),
            user_id="u1",
            payload=change,
            available=Decimal("1000"),
            created_from="t",
        )
    assert e.value.code == "APPROVAL_MISMATCH"
    with pytest.raises(LocalChangeError) as e2:
        store.create(
            approval=LocalApproval(
                "savings_cancel", "pln_t", "n1", change_hash("savings_create", change)
            ),
            user_id="u1",
            payload=change,
            available=Decimal("1000"),
            created_from="t",
        )
    assert e2.value.code == "APPROVAL_REQUIRED"
    assert store.find(user_id="u1", active_only=False) == []


def test_create_recomputes_the_schedule_and_rejects_a_doctored_one() -> None:
    """确认框里那句"每天 20 元，共 10 期"不能与目标/截止日对不上。"""
    store, _ = _store()
    change = {**_payload(), "per_amount": "50.00"}
    approval = LocalApproval("savings_create", "pln_t", "n1", change_hash("savings_create", change))
    with pytest.raises(LocalChangeError) as e:
        store.create(
            approval=approval,
            user_id="u1",
            payload=change,
            available=Decimal("1000"),
            created_from="t",
        )
    assert e.value.code == "APPROVAL_MISMATCH"


def test_first_installment_must_fit_the_available_balance() -> None:
    store, _ = _store()
    with pytest.raises(LocalChangeError) as e:
        _create(store, available="10")  # 第一期就要 20 元
    assert e.value.code == "AURIX_AVAILABLE_EXCEEDED"


def test_create_is_fed_aurix_available_not_the_raw_bank_balance() -> None:
    """账本闸门收到的是 **Aurix 可用**：被预留占住的钱不能拿去开始一个新的存钱计划。

    与逐期占用、扣款前检查同一个口径（`docs/自动存钱设计.md` §3.2）；这里把两本账拼起来验证。
    """
    clock = FixedClock(NOW)
    ledger = ReservationLedger(clock)
    savings = SavingsStore(clock)
    _reserve(ledger, "990.00")
    available = ledger.aurix_available(
        "acc_001", Decimal("1000"), savings.occupied_total("acc_001", START)
    )
    assert available == Decimal("10.00")
    with pytest.raises(LocalChangeError) as e:
        _create(savings, available=str(available))  # 第一期就要 20 元，只剩 100 元里的 10 元
    assert e.value.code == "AURIX_AVAILABLE_EXCEEDED"
    assert "预留" in str(e.value)


def test_create_passes_when_the_available_covers_the_first_installment() -> None:
    clock = FixedClock(NOW)
    ledger = ReservationLedger(clock)
    savings = SavingsStore(clock)
    _reserve(ledger, "900.00")
    available = ledger.aurix_available(
        "acc_001", Decimal("1000"), savings.occupied_total("acc_001", START)
    )
    assert available == Decimal("100.00")
    plan = _create(savings, available=str(available))
    assert plan.per_amount == Decimal("20.00")
    # 建计划那一刻一分都不占：第一期要等引擎逐期推进时才占用
    assert savings.occupied_total("acc_001", START) == Decimal("0.00")


def test_plan_quota_per_account() -> None:
    store, _ = _store()
    for _ in range(MAX_PLANS_PER_ACCOUNT):
        _create(store)
    with pytest.raises(LocalChangeError) as e:
        _create(store)
    assert e.value.code == "SAVINGS_QUOTA"


# ---------------- 逐期占用 ----------------


def test_installments_are_held_one_day_at_a_time() -> None:
    store, clock = _store()
    plan = _create(store)
    assert plan.saved == Decimal("0.00") and plan.count == 10
    assert store.occupied_total("acc_001", START) == Decimal("0.00")

    (item,) = store.due_installments(plan.id, START)  # 今天只有第一期到期
    held, left = store.hold(plan.id, START, Decimal("100"), limit=3)
    assert [i.seq for i in held] == [item.seq] and held[0].status is InstallmentStatus.HELD
    assert left == Decimal("80.00")
    assert store.occupied_total("acc_001", START) == Decimal("20.00")

    clock.advance(timedelta(days=1))
    tomorrow = START + timedelta(days=1)
    held2, _ = store.hold(plan.id, tomorrow, Decimal("100"), limit=3)
    assert [i.seq for i in held2] == [2]
    assert store.get(plan.id).saved == Decimal("40.00")
    assert store.occupied_total("acc_001", tomorrow) == Decimal("40.00")


def test_hold_respects_capacity_and_the_catch_up_limit() -> None:
    """额度不够就一期都不占；离线多日一次最多补 3 期（其余留给下一轮）。"""
    store, clock = _store()
    plan = _create(store)
    held, left = store.hold(plan.id, START, Decimal("19.99"), limit=3)
    assert held == [] and left == Decimal("19.99")
    clock.advance(timedelta(days=5))
    today = START + timedelta(days=5)
    held, left = store.hold(plan.id, today, Decimal("1000"), limit=3)
    assert [i.seq for i in held] == [1, 2, 3]  # 多的下一轮再补
    assert left == Decimal("940.00")
    assert store.get(plan.id).saved == Decimal("60.00")


def test_occupied_total_stops_at_the_deadline() -> None:
    store, _ = _store()
    plan = _create(store)
    store.hold(plan.id, START, Decimal("1000"), limit=3)  # 今天只有第一期到期
    deadline = START + timedelta(days=10)
    assert store.occupied_total("acc_001", deadline - timedelta(days=1)) == Decimal("20.00")
    assert store.occupied_total("acc_001", deadline) == Decimal("0.00")  # 当天释放


# ---------------- 没存上：顺延（金额不变）或转 at_risk ----------------


def test_missed_installment_defers_to_a_free_slot_without_changing_amount() -> None:
    """每 3 天存一次时中间有空档：这一天存不上就顺延，金额与期数都不变。"""
    store, _ = _store()
    plan = _create(store, _payload("400", 10, cadence=3))
    assert plan.count == 4
    deferred, missed = store.defer_unaffordable(plan.id, START, affordable=Decimal("0.00"))
    assert missed == [] and len(deferred) == 1
    moved = deferred[0]
    assert moved.due_date == START + timedelta(days=1)  # 下一个空档
    assert moved.amount == Decimal("100.00")  # 金额不变
    assert store.get(plan.id).count == 4


def test_missed_installment_without_a_free_slot_turns_the_plan_at_risk() -> None:
    """每天都存时没有空档可顺延：这一期标 missed，计划转 at_risk，等用户决定。"""
    store, _ = _store()
    plan = _create(store)  # 每天 20，10 期，没有空档
    deferred, missed = store.defer_unaffordable(plan.id, START, affordable=Decimal("0.00"))
    assert deferred == [] and [i.seq for i in missed] == [1]
    assert store.occupied_total("acc_001", START) == Decimal("0.00")
    at_risk = store.mark_at_risk(plan.id)
    assert at_risk is not None and at_risk.status is PlanStatus.AT_RISK
    assert store.find(user_id="u1") == []  # at_risk 不再自动推进


def test_affordable_installments_are_not_deferred() -> None:
    """额度还够的那些别乱顺延：留给下一轮占用，日期不动。"""
    store, _ = _store()
    plan = _create(store)
    deferred, missed = store.defer_unaffordable(plan.id, START, affordable=Decimal("1000"))
    assert (deferred, missed) == ([], [])
    assert store.get(plan.id).installments[0].due_date == START


# ---------------- 攒满与到期释放 ----------------


def test_complete_then_release_on_the_deadline() -> None:
    store, clock = _store()
    plan = _create(store)
    for day in range(10):
        today = START + timedelta(days=day)
        if day:
            clock.advance(timedelta(days=1))
        store.hold(plan.id, today, Decimal("1000"), limit=3)
    full = store.complete_if_done(plan.id)
    assert full is not None and full.saved == full.target
    assert full.status is PlanStatus.COMPLETED
    assert store.occupied_total("acc_001", START + timedelta(days=9)) == Decimal("200.00")

    deadline = START + timedelta(days=10)
    clock.advance(timedelta(days=1))
    released = store.release_due(deadline)
    assert [p.status for p in released] == [PlanStatus.COMPLETED]
    assert store.occupied_total("acc_001", deadline) == Decimal("0.00")
    assert store.release_due(deadline) == []  # 只通知一次


def test_deadline_without_enough_turns_expired() -> None:
    store, clock = _store()
    plan = _create(store)
    store.hold(plan.id, START, Decimal("1000"), limit=3)
    deadline = START + timedelta(days=10)
    clock.advance(timedelta(days=10))
    released = store.release_due(deadline)
    assert [(p.id, p.status) for p in released] == [(plan.id, PlanStatus.EXPIRED)]
    assert store.get(plan.id).saved == Decimal("20.00")


# ---------------- 停用 ----------------


def test_cancel_releases_the_occupation_and_keeps_the_history() -> None:
    store, _ = _store()
    plan = _create(store)
    store.hold(plan.id, START, Decimal("1000"), limit=3)
    change = cancel_change(plan.id)
    cancelled = store.cancel(
        approval=LocalApproval(
            "savings_cancel", "pln_t", "n1", change_hash("savings_cancel", change)
        ),
        plan_id=plan.id,
    )
    assert cancelled.status is PlanStatus.CANCELLED
    assert store.occupied_total("acc_001", START) == Decimal("0.00")
    assert cancelled.saved == Decimal("20.00")  # 历史期次还在
    with pytest.raises(LocalChangeError) as e:
        store.cancel(
            approval=LocalApproval(
                "savings_cancel", "pln_t", "n1", change_hash("savings_cancel", change)
            ),
            plan_id=plan.id,
        )
    assert e.value.code == "SAVINGS_CLOSED"


def test_cancel_requires_matching_approval() -> None:
    store, _ = _store()
    plan = _create(store)
    with pytest.raises(LocalChangeError) as e:
        store.cancel(
            approval=LocalApproval(
                "savings_cancel",
                "pln_t",
                "n1",
                change_hash("savings_cancel", cancel_change("svp_x")),
            ),
            plan_id=plan.id,
        )
    assert e.value.code == "APPROVAL_MISMATCH"
    assert store.get(plan.id).status is PlanStatus.ACTIVE


# ---------------- 调整：只重摊剩下的部分 ----------------


def _adjust(
    store: SavingsStore,
    plan_id: str,
    *,
    target: str | None,
    deadline: str | None,
    available: str = "1000",
    tamper: dict[str, Any] | None = None,
):
    plan = store.get(plan_id)
    assert plan is not None
    args: dict[str, Any] = {"plan_id": plan_id}
    if target is not None:
        args["target_amount"] = target
    if deadline is not None:
        args["deadline"] = deadline
    change = adjust_change(args, plan, START)
    return store.adjust(
        approval=LocalApproval(
            "savings_adjust", "pln_t", "n1", change_hash("savings_adjust", tamper or change)
        ),
        plan_id=plan_id,
        payload=change,
        available=Decimal(available),
        today=START,
    )


def test_adjust_re_splits_only_the_remaining_amount() -> None:
    store, _ = _store()
    plan = _create(store)  # 200 元 / 10 期 / 每天 20 元
    store.hold(plan.id, START, Decimal("1000"), limit=3)  # 已占 1 期 20 元
    adjusted = _adjust(
        store, plan.id, target="500", deadline=(START + timedelta(days=20)).isoformat()
    )
    assert adjusted.target == Decimal("500.00")
    assert adjusted.saved == Decimal("20.00")  # 已攒的不动
    assert adjusted.per_amount == Decimal("24.00")  # 剩 480 元摊到 20 天
    assert adjusted.count == 21  # 1 期已占 + 20 期新日程
    pending = [i for i in adjusted.installments if i.status is InstallmentStatus.PENDING]
    assert len(pending) == 20 and pending[0].due_date == START
    assert adjusted.status is PlanStatus.ACTIVE
    assert store.verify(adjusted) is True


def test_adjust_can_extend_the_deadline_without_changing_the_target() -> None:
    store, _ = _store()
    plan = _create(store)
    longer = _adjust(store, plan.id, target=None, deadline=(START + timedelta(days=20)).isoformat())
    assert longer.target == Decimal("200.00")
    # 200 元摊到 20 天 = 每天 10 元，比原来轻松
    assert longer.per_amount == Decimal("10.00")
    assert longer.deadline == START + timedelta(days=20)


def test_adjust_refuses_a_target_not_above_what_is_already_saved() -> None:
    store, _ = _store()
    plan = _create(store)
    store.hold(plan.id, START, Decimal("1000"), limit=3)  # 已占 20 元
    with pytest.raises(SavingsError) as e:
        _adjust(store, plan.id, target="10", deadline=None)
    assert e.value.code == "SAVINGS_ALREADY_FULL"
    assert "攒满" in str(e.value)
    assert store.get(plan.id).target == Decimal("200.00")  # 没被改动


def test_adjust_revives_an_at_risk_plan() -> None:
    store, _ = _store()
    plan = _create(store)
    store.mark_at_risk(plan.id)
    revived = _adjust(
        store, plan.id, target=None, deadline=(START + timedelta(days=15)).isoformat()
    )
    assert revived.status is PlanStatus.ACTIVE
    assert store.find(user_id="u1") != []  # 又能自动推进了


def test_adjust_requires_matching_approval() -> None:
    store, _ = _store()
    plan = _create(store)
    with pytest.raises(LocalChangeError) as e:
        _adjust(
            store,
            plan.id,
            target="500",
            deadline=None,
            tamper={"kind": "savings_adjust", "plan_id": plan.id, "target_amount": "600.00"},
        )
    assert e.value.code == "APPROVAL_MISMATCH"
    assert store.get(plan.id).target == Decimal("200.00")


def test_adjust_must_fit_the_available_balance() -> None:
    store, _ = _store()
    plan = _create(store)
    with pytest.raises(LocalChangeError) as e:
        _adjust(
            store,
            plan.id,
            target="1000",
            deadline=(START + timedelta(days=1)).isoformat(),
            available="10",
        )
    assert e.value.code == "AURIX_AVAILABLE_EXCEEDED"


# ---------------- 参数被改过就不再推进 ----------------


def test_verify_detects_a_tampered_plan() -> None:
    """哈希绑定的是"目标 + 截止日 + 每期金额 + 期数 + 账户 + 用途"这一整份日程。

    直接改库把目标金额改成 300 元（每期应为 30）后，重算出来的日程与哈希对不上——引擎会暂停它。
    """
    store, _ = _store()
    plan = _create(store)
    assert store.verify(plan) is True
    store._db.execute(  # 直接改库：模拟参数被篡改（正常路径不会走到）
        "UPDATE plans SET target_cents = ? WHERE id = ?",
        (30000, plan.id),
    )
    tampered = store.get(plan.id)
    assert tampered is not None and tampered.target == Decimal("300.00")
    assert store.verify(tampered) is False

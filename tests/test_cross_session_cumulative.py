"""跨会话日累计（安全自评 K15）：同一用户两个会话各 prepare 一笔，合计超过 1000 元必须升红。

单测覆盖在途表本身（按用户、排除本会话、终态与过期不计、重启仍在）；端到端用两个会话
扮演用户在两个标签页里几乎同时转账，确认框里是否要验证码以执行器渲染的为准。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from agent_harness import AgentHarness, agent_harness
from aurix_agent.bank import BankClient
from aurix_agent.bank.models import OperationStatus, RequiredAction
from aurix_agent.bank.registry import PendingOperation, PendingOperations
from aurix_agent.graph import PlanStatus
from aurix_agent.llm import LLMResponse
from aurix_agent.llm.fake import FakeLLM
from aurix_agent.policy import DailyBaseline, compute
from aurix_agent.policy.inflight import InflightDebits
from aurix_common.clock import FixedClock

C = FakeLLM.call
T0 = datetime.fromisoformat("2026-11-22T10:00:00+08:00")


def _op(
    op_id: str,
    amount: str | None = "600.00",
    *,
    tool: str = "prepare_transfer",
    status: OperationStatus = OperationStatus.PREPARED,
    ttl: timedelta = timedelta(minutes=5),
) -> PendingOperation:
    return PendingOperation(
        operation_id=op_id,
        tool=tool,
        op_type="transfer",
        status=status,
        required_action=RequiredAction.CONFIRM,
        expires_at=T0 + ttl,
        created_at=T0,
        idempotency_key="k_" + op_id,
        args_hash="h",
        amount=None if amount is None else Decimal(amount),
    )


# ---------------------------------------------------------------- 在途表


def test_elsewhere_counts_other_sessions_only() -> None:
    book = InflightDebits(FixedClock(T0))
    book.record("usr_1", "ses_a", _op("op_a"))
    book.record("usr_1", "ses_b", _op("op_b", "300.00"))
    book.record("usr_2", "ses_c", _op("op_c", "900.00"))  # 别的用户
    assert book.elsewhere("usr_1", "ses_a") == Decimal("300.00")
    assert book.elsewhere("usr_1", "ses_b") == Decimal("600.00")
    assert book.elsewhere("usr_1", "ses_new") == Decimal("900.00")
    assert book.elsewhere("usr_2", "ses_x") == Decimal("900.00")


def test_terminal_and_expired_operations_stop_counting() -> None:
    clock = FixedClock(T0)
    book = InflightDebits(clock)
    book.record("usr_1", "ses_a", _op("op_a"))
    book.record("usr_1", "ses_a", _op("op_b", "200.00", ttl=timedelta(seconds=30)))
    assert book.elsewhere("usr_1", "ses_x") == Decimal("800.00")
    book.record("usr_1", "ses_a", _op("op_a", status=OperationStatus.CANCELLED))
    assert book.status_of("op_a") is OperationStatus.CANCELLED
    assert book.elsewhere("usr_1", "ses_x") == Decimal("200.00")
    assert book.elsewhere("usr_1", "ses_x", T0 + timedelta(seconds=31)) == Decimal("0")


def test_only_daily_cumulative_tools_with_amount_are_recorded() -> None:
    book = InflightDebits(FixedClock(T0))
    book.record("usr_1", "ses_a", _op("op_d", tool="prepare_deposit_create"))
    book.record("usr_1", "ses_a", _op("op_n", None))
    assert book.elsewhere("usr_1", "ses_x") == Decimal("0")
    assert book.status_of("op_d") is None and book.status_of("op_n") is None


def test_inflight_survives_restart(tmp_path: Path) -> None:
    path = str(tmp_path / "inflight.sqlite3")
    book = InflightDebits(FixedClock(T0), path)
    book.record("usr_1", "ses_a", _op("op_a"))
    book.close()
    again = InflightDebits(FixedClock(T0), path)
    try:
        assert again.elsewhere("usr_1", "ses_b") == Decimal("600.00")
    finally:
        again.close()


def test_pending_operations_notify_listeners() -> None:
    seen: list[tuple[str, OperationStatus]] = []
    pending = PendingOperations()
    pending.load_payload([])
    pending._ops["op_a"] = _op("op_a")
    # 订阅时补发已有的操作（会话恢复后才接上在途表也不会漏）
    pending.subscribe(lambda op: seen.append((op.operation_id, op.status)))
    assert seen == [("op_a", OperationStatus.PREPARED)]
    pending.set_status("op_a", OperationStatus.EXECUTED)
    assert seen[-1] == ("op_a", OperationStatus.EXECUTED)
    assert pending.set_status("op_missing", OperationStatus.EXECUTED) is None
    payload = pending.to_payload()
    pending.load_payload(payload)
    assert seen[-1] == ("op_a", OperationStatus.EXECUTED)


def test_compute_adds_other_sessions_and_turns_red() -> None:
    clock = FixedClock(T0)
    baseline = DailyBaseline(Decimal("0"), Decimal("0"), T0)
    alone = compute(baseline, clock, pending=PendingOperations(), plan_amounts=[Decimal("600")])
    assert not alone.is_red
    both = compute(
        baseline,
        clock,
        pending=PendingOperations(),
        plan_amounts=[Decimal("600")],
        pending_elsewhere=Decimal("600"),
    )
    assert both.is_red and both.total == Decimal("1200")
    assert both.as_dict()["pending_elsewhere"] == "600"


# ---------------------------------------------------------------- 端到端


def transfer_plan(amount: str) -> LLMResponse:
    args = {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": amount}
    return C(
        "submit_plan", goal="转账", nodes=[{"id": "n1", "tool": "prepare_transfer", "args": args}]
    )


async def _dialogs(a: AgentHarness, n: int, timeout: float = 3.0) -> list[dict[str, Any]]:
    """等到有 n 个银行操作确认框同时在等用户。"""
    for _ in range(int(timeout / 0.01)):
        r = await a.h.user.get("/ui/dialogs")
        ds = [
            d
            for d in r.json()["dialogs"]
            if d["state"] == "awaiting_user" and d["kind"] == "bank_operation"
        ]
        if len(ds) >= n:
            return ds
        await asyncio.sleep(0.01)
    raise AssertionError(f"没有等到 {n} 个确认框")


async def _confirm_all(a: AgentHarness, ds: list[dict[str, Any]]) -> None:
    from fake_lantai import TEST_OTP

    for d in ds:
        r = await a.h.act(d, "confirm", otp=TEST_OTP if d["requires_otp"] else None)
        assert r.status_code == 200, r.text
        a.clicks.append((d["kind"], "confirm"))


async def test_second_session_sees_first_sessions_pending_transfer() -> None:
    async with agent_harness() as a:
        a.script([transfer_plan("600.00")])
        first = a.say_later("给李四转600")
        [d1] = await _dialogs(a, 1)
        assert d1["requires_otp"] is False

        other = a.other_session("ses_tab2")
        a.script([transfer_plan("600.00")])
        second = asyncio.create_task(other.handle("给李四转600"))
        ds = await _dialogs(a, 2)
        d2 = next(d for d in ds if d["confirmation_id"] != d1["confirmation_id"])
        assert d2["requires_otp"] is True  # 合计 1200 > 1000：第二笔升红

        await _confirm_all(a, ds)
        r1, r2 = await first, await second
        assert r1.plan is not None and r1.plan["status"] == PlanStatus.SUCCEEDED
        assert r2.plan is not None and r2.plan["status"] == PlanStatus.SUCCEEDED
        assert a.exec_calls("/confirm") == a.bank_confirm_clicks() == 2
        assert a.exec_calls("/verify-otp") == 1
        steps = [
            op
            for op in a.bank.ops.values()
            if any(x["code"] == "AGENT_STEP_UP" for x in op.reasons)
        ]
        assert len(steps) == 1  # 运行时给第二笔带了 step_up


def _slow_prepare(bank: BankClient) -> None:
    """prepare 在途时让出事件循环一段时间：没有用户级锁时两个会话会各自判黄。"""
    original = bank.call

    async def call(tool: str, *args: Any, **kwargs: Any) -> Any:
        if tool == "prepare_transfer":
            await asyncio.sleep(0.05)
        return await original(tool, *args, **kwargs)

    bank.call = call  # type: ignore[method-assign]


async def test_concurrent_prepares_are_serialized_and_one_turns_red() -> None:
    """两个会话同时开始：用户级锁保证后到的一定看到先到的，正好一笔需要验证码。"""
    async with agent_harness() as a:
        other = a.other_session("ses_tab2")
        for s in (a.session, other):
            _slow_prepare(s.bank)  # 让两边的复核都落在对方 prepare 返回之前
        a.script([transfer_plan("600.00"), transfer_plan("600.00")])
        tasks = [a.say_later("给李四转600"), asyncio.create_task(other.handle("给李四转600"))]
        ds = await _dialogs(a, 2)
        assert sorted(d["requires_otp"] for d in ds) == [False, True]
        await _confirm_all(a, ds)
        for r in await asyncio.gather(*tasks):
            assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED
        assert a.exec_calls("/verify-otp") == 1


async def test_rejected_transfer_in_other_session_no_longer_counts() -> None:
    async with agent_harness() as a:
        a.script([transfer_plan("600.00")])
        first = a.say_later("给李四转600")
        await a.click("reject", expect_otp=False)
        await first
        other = a.other_session("ses_tab2")
        a.script([transfer_plan("600.00")])
        second = asyncio.create_task(other.handle("给李四转600"))
        await a.click("confirm", expect_otp=False)  # 被拒绝的那笔不再占日累计
        r = await second
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED
        assert a.inflight is not None
        assert a.inflight.elsewhere(a.session.state.user_id, "ses_x") == Decimal("0")


async def test_executor_floor_rejects_when_runtime_misses_the_other_session() -> None:
    """运行时漏算（被攻破、或跨会话视图失效）：执行器按自己经手的当日扣款独立要求验证码，
    第二笔没带 step_up，P8 拒绝，不弹框、钱不动。"""
    async with agent_harness() as a:
        a.script([transfer_plan("600.00")])
        first = a.say_later("给李四转600")
        await _dialogs(a, 1)
        a.h.clock.advance(timedelta(seconds=5))  # 第二笔在银行里更晚创建

        other = a.other_session("ses_tab2")
        other.state.inflight = None  # 模拟运行时看不到别的会话
        a.script([transfer_plan("600.00")])
        # 没有执行器下限时第二笔会弹出黄级确认框、一直等用户：限时，失败而不是卡住
        r2 = await asyncio.wait_for(other.handle("给李四转600"), timeout=5)
        assert r2.plan is not None
        node = r2.plan["nodes"][0]
        assert node["status"] == "FAILED", node
        assert a.exec_calls("/reject") == 1 and a.exec_calls("/confirm") == 0
        statuses = sorted(op.status for op in a.bank.ops.values())
        assert statuses == ["CANCELLED", "PREPARED"]
        p8 = [
            r["fields"]
            for r in a.h.executor.audit.records
            if r["event"] == "precheck" and r["fields"].get("check") == "P8"
        ]
        assert [f["passed"] for f in p8] == [False]

        await a.click("confirm", expect_otp=False)  # 第一笔照常
        r1 = await first
        assert r1.plan is not None and r1.plan["status"] == PlanStatus.SUCCEEDED

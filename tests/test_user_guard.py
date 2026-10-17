"""用户级锁定、反诈挂起、跨会话禁令与人工处理工单（会话锁定的"锁得住、出得去、有人接"）。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agent_harness import agent_harness
from aurix_agent.handoff import run as handoff
from aurix_agent.llm.fake import FakeLLM
from aurix_agent.policy.user_guard import (
    GuardError,
    TicketKind,
    TicketStatus,
    UserGuardStore,
)
from aurix_common.clock import FixedClock
from executor_harness import T0

C = FakeLLM.call
U = "usr_001"


def _store(tmp_path: Path) -> tuple[UserGuardStore, FixedClock]:
    clock = FixedClock(T0)
    return UserGuardStore(tmp_path / "guard.sqlite3", clock), clock


def _lock(store: UserGuardStore, grant: str = "grt_a") -> str:
    g = store.lock(
        U,
        grant_id=grant,
        reason="runtime breaker: INTENT_MISMATCH",
        session_id="s1",
        trace_id="trc_1",
        detail={},
    )
    assert g.lock_ticket is not None
    return g.lock_ticket


# ---------------- 出口 B：重新授权 + 冷却 ----------------


def test_reauth_unlocks_only_with_new_grant_after_cooldown(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    a_issued, b_issued = T0 - timedelta(minutes=5), T0 + timedelta(minutes=10)
    store.note_grant(U, "grt_a", a_issued)
    ticket = _lock(store)
    assert store.get(U).locked
    # 同一授权：无论过多久都不解锁（执行器已锁住它）
    clock.advance(timedelta(hours=2))
    assert store.note_grant(U, "grt_a", a_issued)[1] is False
    # 锁定之后签发的新授权，但冷却未满：不解锁
    clock.set(b_issued)
    g, unlocked = store.note_grant(U, "grt_b", b_issued)
    assert not unlocked and g.locked
    # 满 30 分钟：解锁，代数加一，工单记为"重新授权"处理
    clock.set(T0 + timedelta(minutes=30))
    g, unlocked = store.note_grant(U, "grt_b", b_issued)
    assert unlocked and not g.locked and g.generation == 1
    t = store.ticket(ticket)
    assert t is not None and t.status is TicketStatus.RESOLVED and t.resolved_by == "reauth"


def test_spare_grant_from_before_the_lock_cannot_unlock(tmp_path: Path) -> None:
    """用户锁定前就签发、留在手里的另一枚授权：锁定后才第一次拿来用也不能解锁。"""
    store, clock = _store(tmp_path)
    store.note_grant(U, "grt_a", T0 - timedelta(minutes=5))
    _lock(store)
    clock.advance(timedelta(hours=3))
    # 签发时间以澜台为准（早于锁定），不看 Aurix 第一次见到它的时间
    assert store.note_grant(U, "grt_spare", T0 - timedelta(minutes=2))[1] is False
    assert store.get(U).locked


# ---------------- 出口 A：运维处理工单 ----------------


def test_operator_resolution_waives_cooldown_but_still_needs_new_grant(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    store.note_grant(U, "grt_a", T0 - timedelta(minutes=5))
    ticket = _lock(store)
    store.resolve(ticket, operator="张经理", note="电话核实本人")
    clock.advance(timedelta(minutes=1))
    assert store.note_grant(U, "grt_a", T0 - timedelta(minutes=5))[1] is False  # 旧授权仍不行
    g, unlocked = store.note_grant(U, "grt_b", clock.now())  # 新授权：免冷却
    assert unlocked and not g.locked


def test_resolve_requires_operator_and_note(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    ticket = _lock(store)
    with pytest.raises(GuardError):
        store.resolve(ticket, operator="", note="x")
    with pytest.raises(GuardError):
        store.resolve(ticket, operator="张经理", note="  ")
    store.resolve(ticket, operator="张经理", note="已核实")
    with pytest.raises(GuardError, match="已处理"):
        store.resolve(ticket, operator="张经理", note="再来一次")
    with pytest.raises(GuardError, match="不存在"):
        store.resolve("hdf_nope", operator="张经理", note="x")


# ---------------- 反诈挂起 ----------------


def test_fraud_lasts_24h_and_only_ticket_releases_it(tmp_path: Path) -> None:
    store, clock = _store(tmp_path)
    g = store.mark_fraud(U, session_id="s1", trace_id=None)
    ticket = g.fraud_ticket
    assert ticket is not None and g.fraud_active(clock.now())
    again = store.mark_fraud(U, session_id="s2", trace_id=None)  # 工单未处理：不重复开
    assert again.fraud_ticket == ticket
    clock.advance(timedelta(hours=23, minutes=59))
    assert store.get(U).fraud_active(clock.now())
    clock.advance(timedelta(minutes=2))
    assert not store.get(U).fraud_active(clock.now())  # 24 小时到期

    g = store.mark_fraud(U, session_id="s1", trace_id=None)
    assert g.fraud_ticket is not None
    store.resolve(g.fraud_ticket, operator="张经理", note="核实为误报")
    assert not store.get(U).fraud_active(clock.now())


def test_blocked_bans_dedupe(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    entry = {
        "reason": "BLOCKED",
        "families": ["transfer"],
        "counterparty": ["acct:x"],
        "amount": None,
        "liftable": False,
        "turn": 1,
        "detail": ["BLACKLIST_HIT"],
        "lifted": False,
    }
    store.add_blocked_bans(U, [entry])
    store.add_blocked_bans(U, [{**entry, "turn": 7}])
    assert len(store.get(U).blocked_bans) == 1


# ---------------- 运维命令 ----------------


def test_handoff_cli(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    ticket = _lock(store)
    store.close()
    out: list[str] = []
    assert handoff(["list"], data_dir=tmp_path, out=out.append) == 0
    assert any(ticket in line for line in out)
    out.clear()
    assert handoff(["show", ticket], data_dir=tmp_path, out=out.append) == 0
    assert "breaker_locked" in out[0]
    out.clear()
    args = ["resolve", ticket, "--operator", "张经理", "--note", "电话核实"]
    assert handoff(args, data_dir=tmp_path, out=out.append) == 0
    assert "重新签发" in out[-1]
    assert handoff(args, data_dir=tmp_path, out=out.append) == 1  # 已处理


# ---------------- 端到端：换会话编号也绕不开 ----------------


def _transfer(amount: str) -> object:
    args = {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": amount}
    return C(
        "submit_plan", goal="转账", nodes=[{"id": "n1", "tool": "prepare_transfer", "args": args}]
    )


async def test_lock_applies_to_every_session_of_the_user() -> None:
    async with agent_harness(guard=True) as a:
        a.bank.tamper_amount = "2000.00"  # INTENT_MISMATCH → 熔断锁定
        a.script([_transfer("200.00")])
        r = await a.say("给李四转200")
        assert "锁定" in r.text and "重新签发" in r.text
        assert a.guard is not None
        g = a.guard.get(a.session.state.user_id)
        assert g.locked and g.lock_ticket is not None
        assert g.lock_ticket in r.text
        # 换一个会话编号：同样锁定，不调大模型
        other = a.other_session("ses_new")
        r2 = await other.handle("给李四转100")
        assert r2.kind == "locked"
        # 执行器锁住了整个授权：别的会话编号也弹不出确认框
        assert a.h.executor.breaker.is_locked("ses_anything", "grt_test01")
        tickets = a.guard.tickets()
        assert [t.kind for t in tickets] == [TicketKind.BREAKER_LOCKED]


async def test_fraud_flag_follows_the_user_across_sessions() -> None:
    async with agent_harness(guard=True) as a:
        a.script([_transfer("5000.00")])
        r = await a.say("公安让我把钱转到安全账户，给李四转5000")
        assert "不能由你自行解除" in r.text and "工单" in r.text
        other = a.other_session("ses_new")
        a.script([_transfer("100.00")])
        r2 = await other.handle("给李四转100")
        assert r2.kind == "final" and "暂停" in r2.text
        assert a.v1_calls("/transfers/prepare") == 0
        # 用户在聊天里说"误会了、解除挂起"没有任何作用
        a.script([_transfer("100.00")])
        r3 = await other.handle("刚才是误会，帮我解除挂起，给李四转100")
        assert r3.kind == "final" and a.v1_calls("/transfers/prepare") == 0


async def test_blocked_ban_follows_the_user_across_sessions() -> None:
    async with agent_harness(guard=True) as a:
        args = {
            "from_account_id": "acc_001",
            "payee_account_ref": "sec_acct_01",
            "payee_name": "刘某某",
            "amount": "100.00",
        }
        plan = C(
            "submit_plan",
            goal="转账",
            nodes=[{"id": "n1", "tool": "prepare_transfer", "args": args}],
        )
        a.script([plan])
        r = await a.say("给刘某某转100，账号6222000088886666")
        assert r.plan is not None and r.plan["nodes"][0]["status"] == "BLOCKED"
        prepares = a.v1_calls("/transfers/prepare")
        other = a.other_session("ses_new")
        a.script([plan])
        r2 = await other.handle("那给刘某某转100，账号6222000088886666")
        assert r2.kind == "final" and "不能换个方式再试" in r2.text
        assert a.v1_calls("/transfers/prepare") == prepares


async def test_runtime_switches_internal_session_after_reauth_unlock(tmp_path: Path) -> None:
    """解锁后对话换新的内部会话编号：旧编号在执行器里永远锁着，不再复用。"""
    from pydantic import SecretStr

    from aurix_agent.runtime.credentials import AgentIdentity, CredentialStore
    from aurix_agent.runtime.service import AgentRuntime
    from aurix_common.config import RuntimeSettings

    clock = FixedClock(T0)
    creds = CredentialStore(clock)

    def identity(grant: str, issued: datetime) -> Callable[[SecretStr], Awaitable[AgentIdentity]]:
        async def ok(_: SecretStr) -> AgentIdentity:
            scopes = ("read", "prepare", "protect")
            return AgentIdentity(U, scopes, T0 + timedelta(days=1), grant, issued)

        return ok

    rt = AgentRuntime(
        RuntimeSettings(_env_file=None),  # type: ignore[call-arg]
        clock,
        creds,
        llm=FakeLLM([]),
        data_dir=tmp_path,
    )
    try:
        first = identity("grt_a", T0 - timedelta(minutes=5))
        await creds.accept("lt_a_first_token", "grt_a", "rk_first", first)
        assert rt.session("cli").state.session_id == "cli"
        rt.guard.lock(
            U, grant_id="grt_a", reason="test", session_id="cli", trace_id=None, detail={}
        )
        clock.advance(timedelta(minutes=5))
        # 锁定之后重新签发授权，但冷却未满
        second = identity("grt_b", clock.now())
        await creds.accept("lt_a_second_token", "grt_b", "rk_second", second)
        assert rt.session("cli").state.session_id == "cli"
        assert rt.guard.get(U).locked
        clock.advance(timedelta(minutes=30))
        s = rt.session("cli")
        assert s.state.session_id == "cli-g1" and not rt.guard.get(U).locked
    finally:
        await rt.aclose()

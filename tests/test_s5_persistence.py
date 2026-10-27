"""S5 会话与计划状态持久化：运行时重启后挂起的计划能恢复。

测试脚本扮演用户：在对话里说话、在确认框或澜台确认中心里确认。"重启"= 关掉第一个
`AgentRuntime`，用同一个数据目录和 `REF_VAULT_KEY` 新建一个；令牌不落盘，重启后由执行器
重新转交（这里沿用 harness 的同一个 CredentialStore，相当于用户已重新授权接入）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from agent_harness import Switch
from aurix_agent.bank import IdRegistry, PendingOperations
from aurix_agent.graph import NodeRun, NodeStatus, PlanRun, PlanStatus, SessionState
from aurix_agent.graph.persist import SessionStore, dump_session, restore_session
from aurix_agent.graph.runner import PlanExecutor
from aurix_agent.graph.state import SuspendReason, Turn
from aurix_agent.ingress.extract import NumberKind
from aurix_agent.llm.fake import FakeLLM
from aurix_agent.plan import Plan, ValidatedPlan
from aurix_agent.plan.validator import NodeDecision
from aurix_agent.policy import (
    BreakerEvent,
    BreakerLevel,
    ConfirmKind,
    IntentFingerprint,
    Tier,
)
from aurix_agent.provenance import ProvenanceContext
from aurix_agent.refs import RefSource, RefVault, new_key
from aurix_agent.reserve import ReservationLedger
from aurix_agent.runtime.service import AgentRuntime
from aurix_common.clock import FixedClock
from aurix_common.config import RuntimeSettings
from executor_harness import T0, Harness, harness
from fake_lantai import AGENT_TOKEN, TEST_OTP
from fake_lantai_v1 import NEW_PAYEE_ACCOUNT, FakeLantaiV1

C = FakeLLM.call


@dataclass
class Restartable:
    h: Harness
    bank: FakeLantaiV1
    data_dir: Path
    key: str
    switch: Switch

    def boot(self, llm: FakeLLM | None = None) -> AgentRuntime:
        """启动一个运行时实例（同一数据目录、同一密钥）。"""
        settings = RuntimeSettings(  # type: ignore[call-arg]
            _env_file=None,
            bank_base_url="http://bank",
            executor_url="http://executor",
            ref_vault_key=self.key,
        )
        return AgentRuntime(
            settings,
            self.h.clock,
            self.h.credentials,
            llm=llm or FakeLLM([]),
            bank_transport=httpx.MockTransport(self.bank),
            executor_transport=self.switch,
            data_dir=self.data_dir,
            explain=False,
        )


@asynccontextmanager
async def restartable(tmp_path: Path) -> AsyncIterator[Restartable]:
    async with harness(bank_factory=FakeLantaiV1) as h:
        assert isinstance(h.bank, FakeLantaiV1) and h.exec_transport is not None
        yield Restartable(h, h.bank, tmp_path, new_key().decode(), Switch(h.exec_transport))


def transfer_to_new_payee(amount: str) -> FakeLLM:
    args = {
        "from_account_id": "acc_001",
        "payee_account_ref": "sec_acct_01",
        "payee_name": "张三",
        "amount": amount,
    }
    return FakeLLM(
        [
            C(
                "submit_plan",
                goal="转账",
                nodes=[{"id": "n1", "tool": "prepare_transfer", "args": args}],
            )
        ]
    )


def transfer_to_payee(amount: str) -> FakeLLM:
    args = {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": amount}
    return FakeLLM(
        [
            C(
                "submit_plan",
                goal="转账",
                nodes=[{"id": "n1", "tool": "prepare_transfer", "args": args}],
            )
        ]
    )


# ---------------------------------------------------------------- 端到端：重启恢复


async def test_executor_down_suspend_restart_then_event_sync_completes(tmp_path: Path) -> None:
    async with restartable(tmp_path) as r:
        r.switch.up = False  # 确认执行器不可用
        rt1 = r.boot(transfer_to_new_payee("200.00"))
        s1 = rt1.session("s1")
        reply = await s1.handle(f"给张三转200，账号{NEW_PAYEE_ACCOUNT}")
        assert reply.plan is not None and reply.plan["status"] == PlanStatus.SUSPENDED
        op = next(iter(r.bank.ops.values()))
        # 只给说法，不给澜台后端的裸链接（那个地址直接打开时没有登录态，只会报错）
        assert "确认中心" in reply.text and "/confirm/" not in reply.text
        await rt1.aclose()  # 运行时停掉

        # 落盘内容里没有号码原文、令牌、余额
        raw = b"".join(p.read_bytes() for p in tmp_path.glob("sessions.sqlite3*"))
        for secret in (NEW_PAYEE_ACCOUNT, AGENT_TOKEN, "50800.00", "张三"):
            assert secret.encode() not in raw

        r.bank.bank_ui_confirm(op.id, otp=TEST_OTP)  # 用户在澜台确认中心自己确认（输入验证码）

        rt2 = r.boot()
        try:
            assert rt2.sessions == {}
            await rt2.poll_events()  # 首次有授权：恢复有未结束计划的会话，再同步事件
            s2 = rt2.sessions["s1"]
            assert s2.outbox and "已执行" in s2.outbox[0]
            assert s2.state.active_run is None
            assert s2.state.last_run is not None
            assert s2.state.last_run.status is PlanStatus.SUCCEEDED
            assert r.bank.balances["acc_001"] == Decimal("50600.00")
            assert r.bank.exec_calls() == []  # Aurix 没有调用 /api/exec
            assert rt2.store.resumable(s2.state.user_id) == []
        finally:
            await rt2.aclose()


async def test_auth_expired_suspend_restart_then_continue(tmp_path: Path) -> None:
    async with restartable(tmp_path) as r:
        r.bank.prepare_auth_error = "AUTH_EXPIRED"
        rt1 = r.boot(transfer_to_payee("200.00"))
        reply = await rt1.session("s1").handle("给李四转200")
        assert reply.plan is not None and reply.plan["status"] == PlanStatus.SUSPENDED
        assert "重新授权" in reply.text
        await rt1.aclose()

        r.bank.prepare_auth_error = None  # 用户重新授权
        rt2 = r.boot()  # 空脚本：恢复后"继续"不经过大模型
        try:
            s2 = rt2.session("s1")
            run = s2.state.active_run
            assert run is not None and run.suspend_reason is SuspendReason.AUTH
            # 来源校验所需的状态都恢复了：ID 登记表、用户原话里的金额
            assert "pye_001" in s2.state.ids
            assert s2.state.provenance.amounts.sources("200.00")
            task = asyncio.create_task(s2.handle("继续"))
            d = await r.h.dialog()
            assert (await r.h.act(d, "confirm")).status_code == 200
            reply2 = await task
            assert "已执行" in reply2.text
            assert len(r.bank.exec_calls("/confirm")) == 1
            assert s2.state.active_run is None
        finally:
            await rt2.aclose()


async def test_restart_with_other_key_starts_fresh(tmp_path: Path) -> None:
    async with restartable(tmp_path) as r:
        r.switch.up = False
        rt1 = r.boot(transfer_to_payee("200.00"))
        await rt1.session("s1").handle("给李四转200")
        await rt1.aclose()
        r.key = new_key().decode()  # 换了密钥：旧快照无法解密，按不存在处理
        rt2 = r.boot()
        try:
            assert rt2.restore_sessions() == []
            assert rt2.session("s1").state.active_run is None
        finally:
            await rt2.aclose()


# ---------------------------------------------------------------- 单元：编解码与收敛


def _state(clock: FixedClock, ledger: ReservationLedger) -> SessionState:
    ids = IdRegistry()
    return SessionState(
        session_id="s1",
        user_id="usr_001",
        clock=clock,
        vault=RefVault(clock),
        ids=ids,
        pending=PendingOperations(),
        provenance=ProvenanceContext(ids),
        ledger=ledger,
    )


def _run(status: PlanStatus, *nodes: NodeRun, approval: bool = False) -> PlanRun:
    plan = Plan.model_validate(
        {
            "plan_id": "pln_x",
            "nodes": [
                {"id": "q1", "tool": "get_balance", "args": {"account_id": "acc_001"}},
                {"id": "n1", "tool": "prepare_transfer", "args": {}},
            ],
        }
    )
    decision = NodeDecision(
        node_id="n1",
        tool="prepare_transfer",
        tier=Tier.YELLOW,
        required=None,
        step_up=None,
        confirm=ConfirmKind.BANK_OPERATION,
        irreversible=True,
        deferred=(),
        for_each_count=None,
        ref_tails={"payee_account_no": "3456"},
        repairs=(),
        bank_args={"payee_account_no": NEW_PAYEE_ACCOUNT, "amount": "200.00"},
    )
    v = ValidatedPlan(plan, ("q1", "n1"), {"n1": decision}, None, "h", approval)
    run = PlanRun(v, trace_id="t", turn=1, user_text="给张三转200", status=status)
    for nr in nodes:
        run.nodes[nr.key] = nr
    run.plan_token = "secret-approval-token"
    return run


def test_snapshot_roundtrip_is_encrypted_and_drops_secrets(tmp_path: Path) -> None:
    clock = FixedClock(T0)
    ledger = ReservationLedger(clock)
    st = _state(clock, ledger)
    st.vault.add(NumberKind.ACCOUNT, NEW_PAYEE_ACCOUNT, RefSource.USER, turn=1)
    st.ids.register_response("list_payees", {"items": [{"id": "pye_001"}]})
    st.provenance.observe_user_text("给张三转200", 1)
    st.provenance.observe_tool_result("get_balance", {"available": "50800.00"})
    st.balances["acc_001"] = Decimal("50800.00")
    st.retry_ban.record_blocked(
        IntentFingerprint.of("prepare_transfer", {"payee_id": "pye_009"}), ["BLACKLIST_HIT"], 1
    )
    st.cb.record(BreakerEvent.INTENT_MISMATCH)
    query = NodeRun("q1", "q1", "get_balance", status=NodeStatus.DONE, result={"available": "1"})
    write = NodeRun(
        "n1",
        "n1",
        "prepare_transfer",
        status=NodeStatus.CONFIRMING,
        operation_id="op_1",
        bank_args={"payee_account_no": NEW_PAYEE_ACCOUNT, "amount": "200.00"},
    )
    st.active_run = _run(PlanStatus.AWAIT_CONFIRM, query, write)
    st.active_run.outputs["q1"] = {"available": "1"}

    store = SessionStore(tmp_path / "s.db", new_key(), clock)
    store.save(st)
    raw = (tmp_path / "s.db").read_bytes()
    assert NEW_PAYEE_ACCOUNT.encode() not in raw and b"secret-approval-token" not in raw

    loaded = store.load("s1", "usr_001")
    assert loaded is not None
    payload, vault = loaded
    assert "50800.00" not in str(payload)  # 余额与余额类金额来源都不落盘
    assert "secret-approval-token" not in str(payload)
    st2 = _state(clock, ledger)
    st2.vault = vault
    restore_session(st2, payload)
    assert vault.usable(NumberKind.ACCOUNT)[0].secret() == NEW_PAYEE_ACCOUNT
    assert "pye_001" in st2.ids
    assert st2.provenance.amounts.sources("200.00")
    assert not st2.provenance.amounts.sources("50800.00")
    assert st2.balances == {}
    assert st2.cb.level() is BreakerLevel.LOCKED  # 重启不能"洗白"熔断
    hit = st2.retry_ban.check(IntentFingerprint.of("prepare_transfer", {"payee_id": "pye_009"}))
    assert hit is not None
    run = st2.active_run
    assert run is not None and run.plan_token is None and run.open_confirmation is None
    assert run.status is PlanStatus.SUSPENDED and run.suspend_reason is SuspendReason.INTERRUPTED
    assert run.nodes["n1"].status is NodeStatus.AWAIT_BANK_UI
    assert run.nodes["n1"].bank_args["payee_account_no"] == NEW_PAYEE_ACCOUNT
    assert run.nodes["q1"].status is NodeStatus.PENDING and run.nodes["q1"].result is None
    assert "q1" not in run.outputs
    assert store.resumable("usr_001") == ["s1"]
    assert store.load("s1", "usr_other") is None  # 换了用户：快照作废
    assert store.load("s1", "usr_001") is None
    store.close()
    ledger.close()


def test_plan_turn_history_survives_restart_and_old_snapshots_load(tmp_path: Path) -> None:
    clock = FixedClock(T0)
    ledger = ReservationLedger(clock)
    st = _state(clock, ledger)
    plan = {
        "call_id": "call_pln_x",
        "args": {"goal": "转账", "nodes": [{"id": "n1", "tool": "prepare_transfer", "args": {}}]},
        "result": {"plan_status": "SUCCEEDED", "nodes": [{"node": "n1", "status": "DONE"}]},
    }
    st.history = [
        Turn("查余额", "余额 50800", trace_id="trc_a"),
        Turn("给李四转200", "办理结果：…", plan, "trc_b"),
    ]
    store = SessionStore(tmp_path / "s.db", new_key(), clock)
    store.save(st)
    loaded = store.load("s1", "usr_001")
    assert loaded is not None
    payload, vault = loaded
    st2 = _state(clock, ledger)
    st2.vault = vault
    restore_session(st2, payload)
    assert [(t.plan, t.trace_id) for t in st2.history] == [(None, "trc_a"), (plan, "trc_b")]
    # 升级前的快照：历史只有 [用户, 助手] 两项
    payload["history"] = [["查余额", "余额 50800"]]
    st3 = _state(clock, ledger)
    restore_session(st3, payload)
    assert st3.history == [Turn("查余额", "余额 50800")]
    # 更早的一版是三项（计划轮，还没有 trace_id）
    payload["history"] = [["给李四转200", "办理结果：…", plan]]
    st4 = _state(clock, ledger)
    restore_session(st4, payload)
    assert st4.history == [Turn("给李四转200", "办理结果：…", plan)]
    store.close()
    ledger.close()


@pytest.mark.parametrize(
    ("status", "node_status", "op", "want"),
    [
        (PlanStatus.RUNNING, NodeStatus.PREPARED, "op_1", NodeStatus.AWAIT_BANK_UI),
        (PlanStatus.RUNNING, NodeStatus.PREPARED, None, NodeStatus.PENDING),
        (PlanStatus.SUSPENDED, NodeStatus.SUSPENDED, None, NodeStatus.SUSPENDED),
    ],
)
def test_settle_interrupted(
    status: PlanStatus, node_status: NodeStatus, op: str | None, want: NodeStatus
) -> None:
    clock = FixedClock(T0)
    ledger = ReservationLedger(clock)
    st = _state(clock, ledger)
    st.active_run = _run(status, NodeRun("n1", "n1", "prepare_transfer", status=node_status))
    st.active_run.nodes["n1"].operation_id = op
    payload = dump_session(st)
    st2 = _state(clock, ledger)
    restore_session(st2, payload)
    assert st2.active_run is not None
    assert st2.active_run.status is PlanStatus.SUSPENDED
    assert st2.active_run.nodes["n1"].status is want
    ledger.close()


def test_interrupted_plan_approval_is_requested_again() -> None:
    clock = FixedClock(T0)
    ledger = ReservationLedger(clock)
    st = _state(clock, ledger)
    st.active_run = _run(PlanStatus.AWAIT_PLAN_APPROVAL, approval=True)
    st2 = _state(clock, ledger)
    restore_session(st2, dump_session(st))
    run = st2.active_run
    assert run is not None and run.status is PlanStatus.SUSPENDED
    # 凭证没有落盘、也没有节点开始过：恢复执行时先重新请求计划确认，不会跳过
    assert PlanExecutor._approval_missing(run)
    ledger.close()

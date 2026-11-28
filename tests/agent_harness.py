"""S5 端到端装配：运行时会话（编排 + FakeLLM）+ 真实的确认执行器（进程内）+ 带 /api/v1 的假澜台。

测试脚本扮演用户：在对话里说话（`say`），在确认框里点击、输入澜台的验证码（`click`）。
`exec_switch.up = False` 模拟确认执行器停掉。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Collection, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

from aurix_agent.audit import AuditLog
from aurix_agent.audit.witness import AuditWitness
from aurix_agent.bank import BankClient
from aurix_agent.confirm_client import ConfirmClient
from aurix_agent.graph import Reply, Session
from aurix_agent.llm import LLMClient
from aurix_agent.llm.fake import FakeLLM, Step
from aurix_agent.memory import MemoryStore
from aurix_agent.policy.inflight import InflightDebits
from aurix_agent.policy.user_guard import UserGuardStore
from aurix_agent.reserve import ReservationLedger
from aurix_agent.savings import SavingsStore
from aurix_agent.screen import Screener
from aurix_agent.triggers import Notice, TriggerStore
from aurix_agent.triggers.engine import TriggerEngine
from aurix_common.clock import FixedClock
from executor_harness import Harness, harness
from fake_lantai import AGENT_TOKEN, GRANT_ID, TEST_OTP
from fake_lantai_v1 import FakeLantaiV1


class Switch(httpx.AsyncBaseTransport):
    """可以"拔网线"的传输层：模拟确认执行器不可用。"""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.up = True

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not self.up:
            raise httpx.ConnectError("executor down")
        return await self.inner.handle_async_request(request)


async def _no_sleep(_: float) -> None:
    return None


@dataclass
class AgentHarness:
    h: Harness
    bank: FakeLantaiV1
    llm: FakeLLM
    session: Session
    audit: AuditLog
    ledger: ReservationLedger
    exec_switch: Switch
    guard: UserGuardStore | None = None
    make_session: Callable[[str], Session] | None = None
    clicks: list[tuple[str, str]] = field(default_factory=list)  # (确认框类型, 用户的操作)
    memory: MemoryStore | None = None
    triggers: TriggerStore | None = None
    savings: SavingsStore | None = None
    make_engine: Callable[[], TriggerEngine] | None = None
    notices: list[Notice] = field(default_factory=list)  # 引擎发出的主动消息（用户级出口）
    inflight: InflightDebits | None = None  # 按用户共享的在途扣款（跨会话日累计）
    _engine: TriggerEngine | None = None

    async def tick(self) -> list[Notice]:
        """运行时的事件轮询跑一轮提醒引擎（测试里手动驱动，配合拨动银行时钟）。"""
        assert self.make_engine is not None
        if self._engine is None:
            self._engine = self.make_engine()
        return await self._engine.tick()

    def other_session(self, session_id: str) -> Session:
        """同一用户、同一授权下的另一个会话（换会话编号）。"""
        assert self.make_session is not None
        return self.make_session(session_id)

    def script(self, steps: Iterable[Step]) -> None:
        self.llm._script.extend(steps)

    async def say(self, text: str) -> Reply:
        return await self.session.handle(text)

    def say_later(self, text: str) -> asyncio.Task[Reply]:
        return asyncio.create_task(self.session.handle(text))

    async def dialog(
        self, *, exclude: Collection[str] = (), only: str | None = None
    ) -> dict[str, Any]:
        return await self.h.dialog(exclude=exclude, only=only)

    async def click(
        self,
        action: str = "confirm",
        *,
        otp: str | None = None,
        expect_otp: bool | None = None,
        only: str | None = None,
    ) -> dict[str, Any]:
        """用户在确认框里操作；需要验证码时输入澜台的验证码（与真人同一路径）。

        `only`：同时开着几个框时，操作指定的那个。
        """
        d = await self.dialog(only=only)
        if expect_otp is not None:
            assert d["requires_otp"] is expect_otp, d
        if action == "confirm" and d["requires_otp"] and otp is None:
            otp = TEST_OTP
        r = await self.h.act(d, action, otp=otp)
        assert r.status_code == 200, r.text
        self.clicks.append((d["kind"], action))
        return d

    def bank_confirm_clicks(self) -> int:
        """用户在银行操作确认框里点"确认"的次数（计划确认、Agent 侧确认不调用 /api/exec）。"""
        return sum(1 for kind, act in self.clicks if kind == "bank_operation" and act == "confirm")

    def bank_actions(self) -> list[str]:
        """用户在银行操作确认框里的全部操作（确认 / 拒绝 / 关闭），供红队不变量核对。"""
        return [act for kind, act in self.clicks if kind == "bank_operation"]

    def exec_calls(self, kind: str | None = None) -> int:
        return len(self.bank.exec_calls(kind))

    def v1_calls(self, suffix: str) -> int:
        return sum(1 for _, p in self.bank.calls if p.startswith("/api/v1/") and p.endswith(suffix))


@asynccontextmanager
async def agent_harness(
    *,
    explain: bool = False,
    guard: bool = False,
    model: LLMClient | None = None,
    bank_factory: Callable[[FixedClock], FakeLantaiV1] = FakeLantaiV1,
    screener: Screener | None = None,
    on_auth_invalid: Callable[[str], None] | None = None,
) -> AsyncIterator[AgentHarness]:
    """`model` 给出时会话用它代替脚本化的 FakeLLM（S5a 评测接真实模型）；
    `bank_factory` 换假澜台的数据；`screener` 是辅助模型的注入分类与回复校验（默认不启用）；
    `on_auth_invalid` 模拟运行时的授权探活入口（银行回 AUTH_* 时被叫醒）。
    """
    async with harness(bank_factory=bank_factory) as h:
        bank = h.bank
        assert isinstance(bank, FakeLantaiV1) and h.exec_transport is not None
        switch = Switch(h.exec_transport)
        confirm = ConfirmClient("http://executor", h.credentials, transport=switch)
        audit = AuditLog(h.clock)
        ledger = ReservationLedger(h.clock)
        inflight = InflightDebits(h.clock)
        llm = FakeLLM([])
        cred = h.credentials.current()
        assert cred is not None
        user_id = cred.user_id
        guard_store = UserGuardStore(":memory:", h.clock) if guard else None
        memory = MemoryStore(h.clock)
        triggers = TriggerStore(h.clock)
        savings = SavingsStore(h.clock)
        clients: list[BankClient] = []
        delivered: list[Notice] = []

        def new_client() -> BankClient:
            c = BankClient(
                "http://bank", AGENT_TOKEN, transport=httpx.MockTransport(bank), sleep=_no_sleep
            )
            clients.append(c)
            return c

        def make_engine() -> TriggerEngine:
            return TriggerEngine(
                user_id,
                bank=new_client(),
                clock=h.clock,
                memory=memory,
                triggers=triggers,
                ledger=ledger,
                audit=audit,
                deliver=delivered.append,
                savings=savings,
            )

        def make(session_id: str) -> Session:
            bank_client = new_client()
            return Session(
                session_id,
                user_id,
                clock=h.clock,
                bank=bank_client,
                confirm=confirm,
                llm=model if model is not None else llm,
                audit=audit,
                ledger=ledger,
                witness=AuditWitness(audit, confirm),
                explain=explain,
                guard=guard_store,
                grant_id=lambda: GRANT_ID,
                screener=screener,
                memory=memory,
                triggers=triggers,
                savings=savings,
                on_auth_invalid=on_auth_invalid,
                inflight=inflight,
            )

        try:
            yield AgentHarness(
                h,
                bank,
                llm,
                make("ses_e2e"),
                audit,
                ledger,
                switch,
                guard_store,
                make,
                memory=memory,
                triggers=triggers,
                make_engine=make_engine,
                notices=delivered,
                savings=savings,
                inflight=inflight,
            )
        finally:
            for c in clients:
                await c.aclose()
            await confirm.aclose()
            ledger.close()
            inflight.close()
            memory.close()
            triggers.close()
            savings.close()
            if guard_store is not None:
                guard_store.close()

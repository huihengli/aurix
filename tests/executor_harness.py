"""把运行时、确认执行器、假澜台在进程内连起来，测试脚本扮演用户操作确认框。

- 执行器 → 运行时：授权接入时经 ASGI 调运行时的 `/internal/credentials`（客户端地址为 127.0.0.1）；
- 运行时、执行器 → 假澜台：`httpx.MockTransport`；
- 运行时 → 执行器：`ConfirmClient` 经 ASGI；
- "用户"：另一个只拿着 UI 会话的 HTTP 客户端，调用 `/ui/*`。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from pydantic import SecretStr

from aurix_agent.bank import OperationView, PendingOperations
from aurix_agent.confirm_client import ConfirmationOutcome, ConfirmClient, Expected
from aurix_agent.runtime.app import create_app as create_runtime
from aurix_agent.runtime.credentials import CredentialStore
from aurix_common.clock import FixedClock
from aurix_common.config import ExecutorSettings, RuntimeSettings
from aurix_executor.app import UI_HEADER, ExecutorState
from aurix_executor.app import create_app as create_executor
from aurix_executor.intake import HttpRuntimeLink
from fake_lantai import AGENT_TOKEN, CLIENT_SECRET, EXECUTOR_TOKEN, GRANT_ID, FakeLantai, FakeOp

PLUS1 = timezone(timedelta(hours=1))
LINK_KEY = "test-internal-link-key-0123456789abcdef"
T0 = datetime(2026, 10, 12, 20, 5, tzinfo=PLUS1)


@dataclass
class Harness:
    clock: FixedClock
    bank: FakeLantai
    executor: ExecutorState
    credentials: CredentialStore
    confirm: ConfirmClient
    user: httpx.AsyncClient  # 扮演用户的确认 UI
    executor_http: httpx.AsyncClient  # 不带任何凭据的执行器客户端
    pending: PendingOperations
    ui_session: str = ""
    exec_transport: httpx.AsyncBaseTransport | None = None  # 运行时 → 执行器（ASGI）

    async def authorize(self) -> dict[str, Any]:
        r = await self.user.post(
            "/ui/authorize",
            json={
                "grant_id": GRANT_ID,
                "agent_token": AGENT_TOKEN,
                "executor_token": EXECUTOR_TOKEN,
            },
        )
        body: dict[str, Any] = r.json()
        if body.get("ok"):
            self.ui_session = body["ui_session"]
            self.user.headers[UI_HEADER] = self.ui_session
        return body

    def register(self, op: FakeOp, plan_id: str | None = None, node_id: str | None = None) -> None:
        """模拟 BankClient 在 prepare 成功后登记待处理操作。"""
        view = OperationView.model_validate(self.bank.agent_view(op))
        self.pending.record_prepared(
            "prepare_transfer",
            view,
            idempotency_key=f"k_{op.id}",
            args_hash="h",
            step_up=None,
            plan_id=plan_id,
            node_id=node_id,
        )

    def start(
        self,
        op: FakeOp,
        *,
        expected: Expected | None = None,
        tier: str = "yellow",
        required_min: str = "confirm",
        session_id: str = "ses_1",
    ) -> asyncio.Task[ConfirmationOutcome]:
        """计划执行器发起确认（后台任务，等用户操作）。"""
        exp = expected or Expected(op_type=op.type, amount=op.summary.get("amount"))
        return asyncio.create_task(
            self.confirm.confirm_operation(
                self.pending,
                op.id,
                expected=exp,
                agent_tier=tier,  # type: ignore[arg-type]
                required_min=required_min,  # type: ignore[arg-type]
                bank_now=self.clock.now(),
                session_id=session_id,
                trace_id="trc_1",
                max_wait_seconds=60,
            )
        )

    async def dialog(
        self,
        timeout: float = 2.0,
        *,
        exclude: Collection[str] = (),
        only: str | None = None,
    ) -> dict[str, Any]:
        """等确认框出现（用户的确认 UI 轮询）。

        同时开着几个框时（多个会话）：`exclude` 跳过已经认领的框，`only` 只等指定的那个。
        """
        for _ in range(int(timeout / 0.01)):
            r = await self.user.get("/ui/dialogs")
            dialogs = [
                d
                for d in r.json()["dialogs"]
                if d["state"] == "awaiting_user"
                and d["confirmation_id"] not in exclude
                and (only is None or d["confirmation_id"] == only)
            ]
            if dialogs:
                d: dict[str, Any] = dialogs[0]
                return d
            await asyncio.sleep(0.01)
        raise AssertionError("确认框没有出现")

    async def act(
        self, d: dict[str, Any], action: str, otp: str | None = None, nonce: str | None = None
    ) -> httpx.Response:
        body: dict[str, Any] = {"nonce": nonce or d["nonce"], "action": action}
        if otp is not None:
            body["otp"] = otp
        return await self.user.post(f"/ui/dialogs/{d['confirmation_id']}/action", json=body)


@asynccontextmanager
async def harness(
    authorize: bool = True, bank_factory: Callable[[FixedClock], FakeLantai] = FakeLantai
) -> AsyncIterator[Harness]:
    clock = FixedClock(T0)
    bank = bank_factory(clock)
    bank_transport = httpx.MockTransport(bank)
    runtime_app = create_runtime(
        RuntimeSettings(  # type: ignore[call-arg]
            _env_file=None,
            bank_base_url="http://bank",
            internal_link_key=LINK_KEY,
            runtime_allowed_hosts=["runtime"],
        ),
        clock=clock,
        bank_transport=bank_transport,
    )
    link = HttpRuntimeLink(
        "http://runtime",
        SecretStr(LINK_KEY),
        transport=httpx.ASGITransport(app=runtime_app, client=("127.0.0.1", 50001)),
    )
    executor_app = create_executor(
        ExecutorSettings(  # type: ignore[call-arg]
            _env_file=None,
            bank_base_url="http://bank",
            executor_allowed_hosts=["executor"],
            executor_ui_host="executor",
            internal_link_key=SecretStr(LINK_KEY),
            lantai_client_secret=SecretStr(CLIENT_SECRET),
        ),
        clock=clock,
        exec_transport=bank_transport,
        runtime_link=link,
        sweep_interval=None,
        # 确认框 / 凭证的有效期用单调时钟；测试里让它跟着 FixedClock 走，拨钟即可测过期
        monotonic=lambda: clock.now().timestamp(),
    )
    exec_transport = httpx.ASGITransport(app=executor_app)
    credentials: CredentialStore = runtime_app.state.credentials
    confirm = ConfirmClient("http://executor", credentials, transport=exec_transport)
    user = httpx.AsyncClient(base_url="http://executor", transport=exec_transport)
    anon = httpx.AsyncClient(base_url="http://executor", transport=exec_transport)
    h = Harness(
        clock=clock,
        bank=bank,
        executor=executor_app.state.executor,
        credentials=credentials,
        confirm=confirm,
        user=user,
        executor_http=anon,
        pending=PendingOperations(),
        exec_transport=exec_transport,
    )
    if authorize:
        body = await h.authorize()
        assert body["ok"], body
    try:
        yield h
    finally:
        await h.executor.bank.drain()
        await confirm.aclose()
        await user.aclose()
        await anon.aclose()
        await link.aclose()
        await h.executor.exec_client.aclose()

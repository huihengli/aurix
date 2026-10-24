"""对真实澜台联调确认执行器用的装配：运行时与执行器在进程内，银行是本地澜台。

测试脚本扮演用户：在授权接入页粘贴用户本人签发的令牌，在确认框里点击、输入澜台的保底验证码。
放在 `tests/integration/` 之外，因为那里的源码不允许出现确认 UI 的路径字符串（见 test_services）。
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import SecretStr

from aurix_agent.confirm_client import ConfirmClient
from aurix_agent.runtime.app import create_app as create_runtime
from aurix_agent.runtime.credentials import CredentialStore
from aurix_common.clock import BackendSyncedClock
from aurix_common.config import ExecutorSettings, RuntimeSettings
from aurix_executor.app import UI_HEADER, ExecutorState
from aurix_executor.app import create_app as create_executor
from aurix_executor.intake import HttpRuntimeLink


@dataclass
class LiveApps:
    executor: ExecutorState
    credentials: CredentialStore
    confirm: ConfirmClient
    user: httpx.AsyncClient

    async def authorize(self, grant_id: str, agent_token: str, executor_token: str) -> None:
        r = await self.user.post(
            "/ui/authorize",
            json={
                "grant_id": grant_id,
                "agent_token": agent_token,
                "executor_token": executor_token,
            },
        )
        body = r.json()
        if not body.get("ok"):
            raise AssertionError(f"授权接入失败：{body.get('code')}")
        self.user.headers[UI_HEADER] = body["ui_session"]

    async def dialog(self, timeout: float = 10) -> dict[str, Any]:
        for _ in range(int(timeout / 0.05)):
            dialogs = [
                d
                for d in (await self.user.get("/ui/dialogs")).json()["dialogs"]
                if d["state"] == "awaiting_user"
            ]
            if dialogs:
                d: dict[str, Any] = dialogs[0]
                return d
            await asyncio.sleep(0.05)
        raise AssertionError("确认框没有出现")

    async def act(self, d: dict[str, Any], action: str, otp: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"nonce": d["nonce"], "action": action}
        if otp is not None:
            body["otp"] = otp
        r = await self.user.post(f"/ui/dialogs/{d['confirmation_id']}/action", json=body)
        out: dict[str, Any] = r.json()
        return out


@asynccontextmanager
async def live_apps(bank_base_url: str, clock: BackendSyncedClock) -> AsyncIterator[LiveApps]:
    link_key = secrets.token_urlsafe(32)  # 进程内装配：每次运行临时生成
    runtime_app = create_runtime(
        RuntimeSettings(  # type: ignore[call-arg]
            _env_file=None,
            bank_base_url=bank_base_url,
            internal_link_key=link_key,
            runtime_allowed_hosts=["runtime"],
        ),
        clock=clock,
    )
    link = HttpRuntimeLink(
        "http://runtime",
        SecretStr(link_key),
        transport=httpx.ASGITransport(app=runtime_app, client=("127.0.0.1", 50002)),
    )
    executor_app = create_executor(
        ExecutorSettings(  # type: ignore[call-arg]
            _env_file=None,
            bank_base_url=bank_base_url,
            executor_allowed_hosts=["executor"],
            executor_ui_host="executor",
        ),
        clock=clock,
        runtime_link=link,
        sweep_interval=None,
    )
    transport = httpx.ASGITransport(app=executor_app)
    credentials: CredentialStore = runtime_app.state.credentials
    confirm = ConfirmClient("http://executor", credentials, transport=transport)
    user = httpx.AsyncClient(base_url="http://executor", transport=transport)
    apps = LiveApps(executor_app.state.executor, credentials, confirm, user)
    try:
        yield apps
    finally:
        await apps.executor.bank.drain()
        await confirm.aclose()
        await user.aclose()
        await link.aclose()
        await apps.executor.exec_client.aclose()

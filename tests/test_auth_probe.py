"""授权探活（`docs/前端设计.md` §6 缺口 #15）。

起因：令牌只在运行时 / 执行器的进程内存里。用户在澜台**撤销**授权后，内存里那枚令牌不会自己
消失——两边都只看"有没有令牌"，界面就一直显示"已授权"，直到用户开口办业务才被澜台拒绝，
而且顶栏没有重新接入的入口，用户只能重启服务。

- 运行时 `AuthProbe`：定期 `GET /api/v1/me` 核对；`AUTH_*` 立刻作废授权，`/status` 报
  `authorized=false` + `auth_state`；网络错误只记 `unknown`，**不作废**；
- 对话里撞到 `AUTH_*` 只叫醒探活，不自己作废（一次 401 不足以判定整枚令牌失效）；
- 执行器 `probe_bank`：定期 `GET /api/exec/me` 核对；失效就作废绑定并关掉确认框，
  `/health` 的 `link` 不再说 `ok`。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import SecretStr

from agent_harness import agent_harness
from aurix_agent.llm import LLMResponse
from aurix_agent.llm.fake import FakeLLM
from aurix_agent.runtime.app import create_app
from aurix_agent.runtime.auth_probe import AuthProbe
from aurix_agent.runtime.credentials import (
    AgentIdentity,
    AuthState,
    CredentialError,
    CredentialStore,
)
from aurix_common.clock import FixedClock
from aurix_common.config import RuntimeSettings
from fake_lantai import AGENT_TOKEN, GRANT_ID, USER_ID

PLUS1 = timezone(timedelta(hours=1))
T0 = datetime(2026, 10, 12, 20, 5, tzinfo=PLUS1)
RUNTIME_KEY = "rk_" + "0" * 32
SCOPES = ("read", "prepare", "protect")


def transfer_plan() -> LLMResponse:
    return FakeLLM.call(
        "submit_plan",
        goal="转账",
        nodes=[
            {
                "id": "n1",
                "tool": "prepare_transfer",
                "args": {
                    "from_account_id": "acc_001",
                    "payee_id": "pye_001",
                    "amount": "200.00",
                },
            }
        ],
    )


async def authorized_store() -> CredentialStore:
    store = CredentialStore(FixedClock(T0))

    async def ok(_: SecretStr) -> AgentIdentity:
        return AgentIdentity(USER_ID, SCOPES, T0 + timedelta(hours=1), GRANT_ID, T0)

    await store.accept(AGENT_TOKEN, GRANT_ID, RUNTIME_KEY, ok)
    return store


def identity(grant_id: str = GRANT_ID) -> AgentIdentity:
    return AgentIdentity(USER_ID, SCOPES, T0 + timedelta(hours=1), grant_id, T0)


async def test_probe_revokes_authorization_when_bank_says_so() -> None:
    """澜台回 AUTH_REVOKED：立刻作废，不必等到下一轮对话被拒。"""
    store = await authorized_store()
    calls: list[str] = []

    async def revoked(token: SecretStr) -> AgentIdentity:
        calls.append(token.get_secret_value())
        raise CredentialError("AUTH_REVOKED", "授权已被撤销")

    probe = AuthProbe(store, revoked)
    assert await probe.check() is AuthState.REVOKED
    assert store.current() is None  # 顶栏据此显示"授权已失效 · 去接入"
    assert store.state() is AuthState.REVOKED
    assert store.error == "AUTH_REVOKED"
    assert calls == [AGENT_TOKEN]
    # 再探一次结论不变，但不算"新失效"（界面提示只出现一次）
    assert await probe.check() is AuthState.REVOKED
    assert store.invalidate("AUTH_REVOKED") is False


@pytest.mark.parametrize(
    ("code", "want"),
    [("AUTH_EXPIRED", AuthState.EXPIRED), ("AUTH_INVALID", AuthState.INVALID)],
)
async def test_probe_maps_other_auth_codes(code: str, want: AuthState) -> None:
    store = await authorized_store()

    async def failed(_: SecretStr) -> AgentIdentity:
        raise CredentialError(code, "令牌失效")

    assert await AuthProbe(store, failed).check() is want
    assert store.current() is None


async def test_probe_keeps_authorization_when_bank_is_unreachable() -> None:
    """连不上澜台只记"没有结论"：澜台重启一次就把用户踢下线，比晚几十秒发现更糟。"""
    store = await authorized_store()

    async def offline(_: SecretStr) -> AgentIdentity:
        raise CredentialError("NETWORK_ERROR", "无法连接澜台")

    assert await AuthProbe(store, offline).check() is AuthState.UNKNOWN
    assert store.current() is not None  # 仍然算已授权
    assert store.error is None

    async def back(_: SecretStr) -> AgentIdentity:
        return identity()

    assert await AuthProbe(store, back).check() is AuthState.OK


async def test_probe_never_raises_on_unexpected_error() -> None:
    store = await authorized_store()

    async def boom(_: SecretStr) -> AgentIdentity:
        raise RuntimeError("不该把定时器打挂")

    assert await AuthProbe(store, boom).check() is AuthState.UNKNOWN
    assert store.current() is not None


async def test_probe_treats_grant_mismatch_as_lost() -> None:
    """同一枚令牌核出别的授权编号：不可能是同一枚令牌，按失效处理。"""
    store = await authorized_store()

    async def other_grant(_: SecretStr) -> AgentIdentity:
        return identity("grt_other")

    assert await AuthProbe(store, other_grant).check() is AuthState.INVALID
    assert store.current() is None


async def test_probe_does_nothing_before_authorization() -> None:
    """没完成授权接入：一次请求都不发，那不是"澜台不认"，而是"还没接入"。"""
    store = CredentialStore(FixedClock(T0))
    hits = 0

    async def counted(_: SecretStr) -> AgentIdentity:
        nonlocal hits
        hits += 1
        return identity()

    assert await AuthProbe(store, counted).check() is AuthState.UNKNOWN
    assert hits == 0


async def test_status_reports_revoked_authorization() -> None:
    """`GET /status` 是顶栏的唯一数据源：撤销后必须报 authorized=false 与原因。"""
    bank = FakeBank(revoked=False)
    app = create_app(
        RuntimeSettings(  # type: ignore[call-arg]
            _env_file=None,
            bank_base_url="http://bank",
            executor_url="http://executor",
            runtime_allowed_hosts=["runtime"],
        ),
        clock=FixedClock(T0),
        bank_transport=httpx.MockTransport(bank),
        executor_transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"status": "ok"})
        ),
        event_poll_seconds=None,
    )
    await app.state.credentials.accept(AGENT_TOKEN, GRANT_ID, RUNTIME_KEY, app_validate)
    probe: AuthProbe = app.state.auth_probe
    rt = httpx.AsyncClient(
        base_url="http://runtime",
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50009)),
    )
    try:
        await probe.check()
        body = (await rt.get("/status")).json()
        assert body["authorized"] is True
        assert body["auth_state"] == "ok"
        assert body["auth_error"] is None

        bank.revoked = True  # 用户在澜台点"撤销授权"
        await probe.check()
        body = (await rt.get("/status")).json()
        assert body["authorized"] is False
        assert body["auth_state"] == "revoked"
        assert body["auth_error"] == "AUTH_REVOKED"
        assert body["grant_id"] is None
        # 撤销后不再有可用授权：对话接口明确拒绝，而不是继续拿死令牌去撞澜台
        chat = await rt.post("/chat", json={"session_id": "s1", "text": "余额多少"})
        assert chat.status_code == 409 and chat.json()["code"] == "NOT_AUTHORIZED"
    finally:
        await rt.aclose()
        await probe.aclose()


class FakeBank:
    """只实现 `GET /api/v1/me`：`revoked` 一置真就回 AUTH_REVOKED。"""

    def __init__(self, *, revoked: bool) -> None:
        self.revoked = revoked
        self.hits = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/me", request.url.path
        self.hits += 1
        if self.revoked:
            return httpx.Response(
                401,
                json={"ok": False, "error": {"code": "AUTH_REVOKED", "message": "授权已被撤销"}},
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "data": {
                    "user_id": USER_ID,
                    "token_kind": "agent_token",
                    "scopes": list(SCOPES),
                    "grant_id": GRANT_ID,
                    "token_issued_at": T0.isoformat(),
                    "token_expires_at": (T0 + timedelta(hours=1)).isoformat(),
                },
            },
        )


async def app_validate(token: SecretStr) -> AgentIdentity:
    return identity()


async def test_auth_error_in_turn_asks_probe_instead_of_revoking_locally() -> None:
    """对话里撞到 AUTH_*：只叫醒探活，不自己作废——一次业务调用的 401 不足以判定令牌失效。"""
    poked: list[str] = []
    async with agent_harness(on_auth_invalid=poked.append) as a:
        a.bank.prepare_auth_error = "AUTH_EXPIRED"
        a.script([transfer_plan()])
        r = await a.say("给李四转200")
        assert r.plan is not None and r.plan["status"] == "SUSPENDED"
        assert "重新授权" in r.text
        assert poked == ["AUTH_EXPIRED"]
        # 授权还在（真伪由 GET /api/v1/me 决定）：澜台恢复后用户说「继续」照样能办完
        assert a.h.credentials.current() is not None
        a.bank.prepare_auth_error = None
        task = a.say_later("继续")
        await a.click("confirm")
        r2 = await task
        assert "已执行" in r2.text

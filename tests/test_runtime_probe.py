"""确认执行器探活（`docs/前端设计.md` §6 缺口 #14）。

起因：Agent 令牌与通道密钥只存在运行时进程内存里，执行器进程退出（或重启后内存里的绑定
没了）它们都不会失效，`/status` 只看令牌就会一直报"已授权"，而确认框其实已经弹不出来。

- 执行器 `GET /health`：不带密钥只说进程活着（不泄露授权信息），带上通道密钥多回 `link`；
- 运行时 `ExecutorHealth`：连续失败才算"不在了"，没有授权接入时不发任何请求；
- `GET /status` 把结论报给聊天页：执行器停了就不能再显示"已授权"。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
from pydantic import SecretStr

from aurix_agent.confirm_client.health import ExecutorHealth
from aurix_agent.runtime.app import create_app
from aurix_agent.runtime.credentials import AgentIdentity, CredentialStore
from aurix_common.clock import FixedClock
from aurix_common.config import RuntimeSettings
from executor_harness import harness
from fake_lantai import AGENT_TOKEN, GRANT_ID, USER_ID

PLUS1 = timezone(timedelta(hours=1))
T0 = datetime(2026, 10, 12, 20, 5, tzinfo=PLUS1)
RUNTIME_KEY = "rk_" + "0" * 32


class FakeExecutor:
    """假执行器：可控地"挂掉"或"重启过"，并记下探活请求带的密钥。"""

    def __init__(self, *, down: bool = False, link: str = "ok") -> None:
        self.down = down
        self.link = link
        self.hits = 0
        self.keys: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.hits += 1
        self.keys.append(request.headers.get("authorization"))
        if self.down:
            raise httpx.ConnectError("连接被拒绝", request=request)
        return httpx.Response(200, json={"status": "ok", "service": "executor", "link": self.link})


async def authorized_store() -> CredentialStore:
    store = CredentialStore(FixedClock(T0))

    async def ok(_: SecretStr) -> AgentIdentity:
        return AgentIdentity(
            USER_ID, ("read", "prepare", "protect"), T0 + timedelta(hours=1), GRANT_ID, T0
        )

    await store.accept(AGENT_TOKEN, GRANT_ID, RUNTIME_KEY, ok)
    return store


async def test_executor_health_route_only_reports_link_for_a_known_key() -> None:
    async with harness() as h:
        plain = await h.executor_http.get("/health")
        assert plain.status_code == 200
        # 不带密钥：只说进程活着，不含任何授权信息
        assert plain.json() == {"status": "ok", "service": "executor"}
        cred = h.credentials.current()
        assert cred is not None
        key = cred.executor_key.get_secret_value()
        ok = await h.executor_http.get("/health", headers={"Authorization": f"Bearer {key}"})
        assert ok.json()["link"] == "ok"
        # 执行器重启后内存里的绑定就没了：这枚密钥它不认识（运行时据此提示重新接入）
        bad = await h.executor_http.get(
            "/health", headers={"Authorization": "Bearer rk_not-a-real-key"}
        )
        assert bad.json()["link"] == "unknown"


async def test_probe_is_online_and_linked_when_executor_answers() -> None:
    fake = FakeExecutor()
    health = ExecutorHealth(
        "http://executor",
        await authorized_store(),
        transport=httpx.MockTransport(fake),
        interval=0.01,
    )
    try:
        await health.check()
        snap = health.snapshot()
        assert snap.online and snap.linked
        # 探活出示的是授权接入拿到的通道密钥（不带任何令牌）
        assert fake.keys == [f"Bearer {RUNTIME_KEY}"]
        assert health.last_ok_at is not None
    finally:
        await health.aclose()


async def test_probe_goes_offline_after_consecutive_failures() -> None:
    fake = FakeExecutor()
    health = ExecutorHealth(
        "http://executor",
        await authorized_store(),
        transport=httpx.MockTransport(fake),
        interval=0.01,
    )
    try:
        await health.check()
        fake.down = True
        await health.check()
        # 单次抖动不算：执行器正忙、连接排队时顶栏不该闪
        assert health.snapshot().online is True
        await health.check()
        snap = health.snapshot()
        assert snap.online is False and snap.linked is False
        # 恢复后立刻回到在线（不必等失败计数自然过期）
        fake.down = False
        await health.check()
        assert health.snapshot().online is True
    finally:
        await health.aclose()


async def test_probe_reports_relink_when_executor_restarted() -> None:
    """执行器重启过：进程在，但这枚通道密钥它不认了——只能由用户重新接入。"""
    fake = FakeExecutor(link="unknown")
    health = ExecutorHealth(
        "http://executor",
        await authorized_store(),
        transport=httpx.MockTransport(fake),
        interval=0.01,
    )
    try:
        await health.check()
        snap = health.snapshot()
        assert snap.online is True and snap.linked is False
    finally:
        await health.aclose()


async def test_probe_does_nothing_before_authorization() -> None:
    """没完成授权接入：那不是"执行器挂了"，一次请求都不发。"""
    fake = FakeExecutor()
    health = ExecutorHealth(
        "http://executor",
        CredentialStore(FixedClock(T0)),
        transport=httpx.MockTransport(fake),
        interval=0.01,
    )
    try:
        await health.check()
        assert fake.hits == 0
        assert health.snapshot().online is True
    finally:
        await health.aclose()


async def test_status_reports_probe_result() -> None:
    fake = FakeExecutor()
    app = create_app(
        RuntimeSettings(  # type: ignore[call-arg]
            _env_file=None,
            bank_base_url="http://bank",
            executor_url="http://executor",
            runtime_allowed_hosts=["runtime"],
        ),
        clock=FixedClock(T0),
        bank_transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})),
        executor_transport=httpx.MockTransport(fake),
        event_poll_seconds=None,
    )

    async def ok(_: SecretStr) -> AgentIdentity:
        return AgentIdentity(
            USER_ID, ("read", "prepare", "protect"), T0 + timedelta(hours=1), GRANT_ID, T0
        )

    await app.state.credentials.accept(AGENT_TOKEN, GRANT_ID, RUNTIME_KEY, ok)
    health: ExecutorHealth = app.state.executor_health
    rt = httpx.AsyncClient(
        base_url="http://runtime",
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50003)),
    )
    try:
        await health.check()
        body = (await rt.get("/status")).json()
        assert body["authorized"] is True
        assert body["executor_online"] is True and body["executor_linked"] is True
        # 执行器进程没了：令牌还在，但不能再显示"已授权"
        fake.down = True
        await health.check()
        await health.check()
        body = (await rt.get("/status")).json()
        assert body["authorized"] is True
        assert body["executor_online"] is False
    finally:
        await rt.aclose()
        await health.aclose()

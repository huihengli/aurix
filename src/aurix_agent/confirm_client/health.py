"""确认执行器探活：定时 `GET <EXECUTOR_URL>/health`，把"链路还通不通"单独报给聊天页。

为什么需要：Agent 令牌与通道密钥都只存在运行时进程内存里，执行器进程退出（或者重启后
内存里的绑定没了）它们都不会失效，`/status` 只看令牌就会一直报"已授权"，而实际上确认框
弹不出来、涉及资金的操作只能挂起。探活提供两个判据：

- `online`：执行器进程还活着（连接成功、回 `status=ok`）；
- `linked`：执行器还认这次授权接入的通道密钥（重启后为假，只能由用户重新粘贴令牌）。

两者都只是"状态"，不含任何凭据；探活出错一律当作"没连上"，绝不抛出。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from aurix_agent.runtime.credentials import CredentialStore

log = logging.getLogger(__name__)

# 探活间隔（秒）：执行器停掉后顶栏最多这么久就会变
PROBE_SECONDS = 3.0
# 单次探活超时：本机服务，连不上会立刻 refused，超时只用来兜住卡死的进程
PROBE_TIMEOUT_SECONDS = 2.0
# 连续失败几次才算"不在了"：一次抖动（执行器正忙、连接排队）不该让顶栏闪一下
FAILURES_BEFORE_OFFLINE = 2


@dataclass(frozen=True)
class HealthSnapshot:
    """一次探活看到的结论。`linked` 只在已授权接入时有意义。"""

    online: bool
    linked: bool


class ExecutorHealth:
    """执行器探活的状态机。由运行时的 lifespan 起一个循环，`/status` 读它的结论。"""

    def __init__(
        self,
        base_url: str,
        credentials: CredentialStore,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        interval: float = PROBE_SECONDS,
        timeout: float = PROBE_TIMEOUT_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._credentials = credentials
        self._http = httpx.AsyncClient(base_url=base_url, timeout=timeout, transport=transport)
        self._interval = interval
        self._monotonic = monotonic
        self._failures = 0
        self._linked = True  # 还没探过：按旧行为乐观处理，第一次探活会改过来
        self._last_ok: float | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    def snapshot(self) -> HealthSnapshot:
        online = self._failures < FAILURES_BEFORE_OFFLINE
        # 进程都不在了就谈不上"认不认这枚密钥"：`linked` 只在 online 时有意义
        return HealthSnapshot(online=online, linked=online and self._linked)

    @property
    def last_ok_at(self) -> float | None:
        """最近一次探活成功的时刻（单调时钟），运维排查用。"""
        return self._last_ok

    async def check(self) -> None:
        """探一次。没有授权接入时什么都不探：那不是"执行器挂了"，而是"还没接入"。"""
        cred = self._credentials.current()
        if cred is None:
            self._failures = 0
            self._linked = True
            return
        headers = {"Authorization": f"Bearer {cred.executor_key.get_secret_value()}"}
        try:
            resp = await self._http.get("/health", headers=headers)
            data = resp.json() if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            data = None
        if not isinstance(data, dict) or data.get("status") != "ok":
            self._failures += 1
            log.debug("执行器探活失败（连续 %d 次）", self._failures)
            return
        self._failures = 0
        self._last_ok = self._monotonic()
        # 执行器重启后内存里的绑定就没了（`unknown`）；它自己也可能已经发现这枚令牌被澜台
        # 判为失效（`invalid`）或绑定到期（`expired`）。三种都不再是"链路还通"。
        self._linked = str(data.get("link") or "ok") == "ok"

    async def run(self) -> None:
        """探活循环，由 lifespan 创建并在关闭时取消。"""
        while True:
            await self.check()
            await asyncio.sleep(self._interval)

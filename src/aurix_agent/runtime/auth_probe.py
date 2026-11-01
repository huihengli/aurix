"""授权探活：定期用 Agent 令牌向澜台核对这次授权还在不在（`GET /api/v1/me`）。

为什么需要：令牌只在运行时进程内存里，用户在澜台**撤销**授权、或授权到期之后，内存里那枚
令牌不会自己消失——`GET /status` 只看"有没有令牌"就会一直报"已授权"，顶栏照旧显示剩余时间，
直到用户开口办业务才被澜台拒绝（`docs/前端设计.md` §6 缺口 #16）。中间这段时间里界面在骗人。

探活每 `AUTH_PROBE_SECONDS`（默认 30 秒）核对一次，结论写进 `CredentialStore`：

- 澜台回 `AUTH_REVOKED / AUTH_EXPIRED / AUTH_INVALID` → 立刻作废本次授权（`current()` 变 None），
  `GET /status` 随之报 `authorized=false` 与失效原因，聊天页把顶栏换成"授权已失效 · 去接入"；
- 连不上、被限频、返回结构不对 → 只记 `unknown`，**绝不作废**（澜台重启一次就踢人下线更糟）；
- 没完成授权接入时一次请求都不发。

只有 `GET /api/v1/me` 这一个只读接口，不碰确认会话、不产生任何副作用；探活本身不带任何凭据
进出本进程（令牌只在请求头里发给澜台）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from aurix_agent.bank.errors import AUTH_ERRORS
from aurix_agent.runtime.credentials import AuthState, CredentialError, CredentialStore, Validator

log = logging.getLogger(__name__)

# 探活间隔（秒）：澜台撤销授权后，顶栏最多这么久就会变。设 0 关闭探活（测试用）
AUTH_PROBE_SECONDS = 30.0


class AuthProbe:
    """授权探活的状态机。由运行时的 lifespan 起一个循环，`/status` 读它的结论。"""

    def __init__(
        self,
        credentials: CredentialStore,
        validate: Validator,
        *,
        interval: float = AUTH_PROBE_SECONDS,
    ) -> None:
        self._credentials = credentials
        self._validate = validate
        self._interval = interval
        self._pending: asyncio.Task[AuthState] | None = None

    async def check(self) -> AuthState:
        """核对一次，返回核对后的授权状态。任何异常都不外抛。"""
        cred = self._credentials.current()
        if cred is None:
            # 没授权（或本地已判失效）：不发请求，那不是"澜台不认"，而是"还没接入"
            return self._credentials.state()
        try:
            identity = await self._validate(cred.agent_token)
        except CredentialError as e:
            if e.code in AUTH_ERRORS:
                if self._credentials.invalidate(e.code):
                    log.warning("澜台判定本次授权已失效（%s）：需要用户重新授权", e.code)
            else:
                self._credentials.note_unknown()
                log.debug("授权探活没有结论（%s），下一轮再试", e.code)
            return self._credentials.state()
        except Exception:  # 定时器不能因单次异常停掉，也不能因此作废授权
            self._credentials.note_unknown()
            log.exception("授权探活异常")
            return self._credentials.state()
        if identity.grant_id != cred.grant_id:
            # 同一枚令牌核出别的授权编号：不可能是同一枚令牌，按失效处理
            self._credentials.invalidate("GRANT_MISMATCH")
            log.warning("授权探活得到的授权编号与本次接入不符，按失效处理")
        else:
            self._credentials.note_ok()
        return self._credentials.state()

    def poke(self, code: str = "") -> None:
        """有事发生（对话里撞到 `AUTH_*`）：立刻核对一次，不等下一个周期。

        业务接口上的 401 只是"这一次调用被拒"，真正有资格判定"授权还在不在"的是 `/api/v1/me`，
        所以对话层只叫醒探活，不自己作废授权（一次偶发的 401 不该把用户踢下线）。
        `code` 只是这次被拒的错误码，用来记一行排查日志——作废与否一律看探活结果。
        """
        if code:
            log.info("业务接口回了 %s，立刻核对一次授权", code)
        if self._pending is not None and not self._pending.done():
            return  # 已经在探：一次就够
        try:
            self._pending = asyncio.create_task(self.check())
        except RuntimeError:  # 没有事件循环（同步调用方）：下一轮定时探活会覆盖
            log.debug("没有事件循环，跳过即时探活")

    async def run(self) -> None:
        """探活循环，由 lifespan 创建并在关闭时取消。"""
        while True:
            await self.check()
            await asyncio.sleep(self._interval)

    async def aclose(self) -> None:
        task = self._pending
        self._pending = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

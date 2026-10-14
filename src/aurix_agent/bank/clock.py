"""银行时钟同步：GET /api/v1/clock（scope: read）。

调用方在每轮对话开始、计划每一步之前、事件轮询每次之前调用 `BankClockSync.ensure_fresh()`。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx

from aurix_common.clock import BackendSyncedClock

CLOCK_PATH = "/api/v1/clock"


class BankClockError(RuntimeError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


def parse_bank_time(body: Any) -> datetime:
    """解析统一响应 {"ok": true, "data": {"now": ...}}；也接受文档示例中的 {"now": ...}。"""
    if not isinstance(body, dict):
        raise BankClockError("BAD_RESPONSE", "响应不是 JSON 对象")
    if body.get("ok") is False:
        err = body.get("error") or {}
        raise BankClockError(str(err.get("code", "UNKNOWN")), str(err.get("message", "")))
    payload = body.get("data", body)
    raw = payload.get("now") if isinstance(payload, dict) else None
    if not isinstance(raw, str):
        raise BankClockError("BAD_RESPONSE", "缺少 now 字段")
    try:
        now = datetime.fromisoformat(raw)
    except ValueError as e:
        raise BankClockError("BAD_RESPONSE", f"时间格式错误: {raw!r}") from e
    if now.tzinfo is None:
        raise BankClockError("BAD_RESPONSE", "银行时间缺少时区偏移")
    return now


async def fetch_bank_time(http: httpx.AsyncClient) -> datetime:
    """`http` 需已配置 base_url 与 Agent 令牌（由 S1 的 BankClient 提供）。"""
    resp = await http.get(CLOCK_PATH)
    try:
        body = resp.json()
    except ValueError as e:
        raise BankClockError("BAD_RESPONSE", f"HTTP {resp.status_code}") from e
    return parse_bank_time(body)


class BankClockSync:
    def __init__(
        self,
        clock: BackendSyncedClock,
        fetch: Callable[[], Awaitable[datetime]],
        max_age_seconds: float = 30.0,
    ) -> None:
        self._clock = clock
        self._fetch = fetch
        self._max_age = max_age_seconds

    async def ensure_fresh(self, *, force: bool = False) -> datetime:
        """超过 max_age 未同步（或 force）时重新拉取银行时间，返回当前银行时间。"""
        if force or self._clock.age_seconds() > self._max_age:
            self._clock.sync(await self._fetch())
        return self._clock.now()

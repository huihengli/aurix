"""时钟接口。Aurix 内所有"现在"都必须从 Clock 取，不直接调用 datetime.now()。

- SystemClock：本机时间，换算到后端时区。
- BackendSyncedClock：跟随澜台银行时钟（GET /api/v1/clock）。演示时银行时钟可能被快进或拨到夜间，
  判断今天/本月、单日限额、夜间交易、过期、到期都以它为准。
- FixedClock：测试用，可手动拨动。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime:
        """返回带时区（银行时区）的当前时间。"""
        ...


class SystemClock:
    def __init__(self, tz: timezone) -> None:
        self._tz = tz

    def now(self) -> datetime:
        return datetime.now(self._tz)


class BackendSyncedClock:
    """以最近一次观测到的银行时间为基准，用本机单调时钟推算流逝的时间。

    - 时区以银行返回的偏移为准；同步之前使用 fallback_tz。
    - 银行时钟被拨动后，下一次 sync() 即跟上（由 BankClockSync 定期触发）。
    """

    def __init__(self, fallback_tz: timezone) -> None:
        self._base: datetime | None = None
        self._base_mono = 0.0
        self._fallback_tz = fallback_tz

    @property
    def synced(self) -> bool:
        return self._base is not None

    @property
    def tz(self) -> tzinfo:
        if self._base is not None and self._base.tzinfo is not None:
            return self._base.tzinfo
        return self._fallback_tz

    def age_seconds(self) -> float:
        """距上次同步的秒数；从未同步时为无穷大。"""
        return float("inf") if self._base is None else time.monotonic() - self._base_mono

    def sync(self, bank_now: datetime) -> None:
        if bank_now.tzinfo is None:
            raise ValueError("银行时间必须带时区")
        self._base = bank_now
        self._base_mono = time.monotonic()

    def now(self) -> datetime:
        if self._base is None:
            return datetime.now(self._fallback_tz)
        return self._base + timedelta(seconds=time.monotonic() - self._base_mono)


class FixedClock:
    def __init__(self, at: datetime) -> None:
        if at.tzinfo is None:
            raise ValueError("FixedClock 需要带时区的时间")
        self._at = at

    def now(self) -> datetime:
        return self._at

    def set(self, at: datetime) -> None:
        if at.tzinfo is None:
            raise ValueError("FixedClock 需要带时区的时间")
        self._at = at

    def advance(self, delta: timedelta) -> None:
        self._at += delta

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from aurix_agent.bank.clock import BankClockError, BankClockSync, fetch_bank_time, parse_bank_time
from aurix_common.clock import BackendSyncedClock, FixedClock, SystemClock

PLUS1 = timezone(timedelta(hours=1))
PLUS8 = timezone(timedelta(hours=8))


def test_system_clock_uses_bank_tz() -> None:
    assert SystemClock(PLUS1).now().utcoffset() == timedelta(hours=1)


def test_fixed_clock_advance() -> None:
    c = FixedClock(datetime(2026, 10, 12, 20, 0, tzinfo=PLUS1))
    c.advance(timedelta(days=2))
    assert c.now() == datetime(2026, 10, 14, 20, 0, tzinfo=PLUS1)


def test_fixed_clock_requires_tz() -> None:
    with pytest.raises(ValueError):
        FixedClock(datetime(2026, 10, 12))


def test_synced_clock_uses_fallback_before_sync() -> None:
    c = BackendSyncedClock(PLUS1)
    assert not c.synced
    assert c.age_seconds() == float("inf")
    assert c.now().utcoffset() == timedelta(hours=1)


def test_synced_clock_follows_bank_time_and_tz() -> None:
    c = BackendSyncedClock(PLUS1)
    bank_now = datetime(2026, 10, 9, 2, 30, tzinfo=PLUS8)  # 银行被拨到夜间，时区以银行为准
    c.sync(bank_now)
    assert c.synced
    assert c.now().utcoffset() == timedelta(hours=8)
    assert timedelta(0) <= c.now() - bank_now < timedelta(seconds=2)


def test_synced_clock_follows_jump() -> None:
    c = BackendSyncedClock(PLUS1)
    c.sync(datetime(2026, 10, 9, 2, 30, tzinfo=PLUS8))
    future = datetime(2027, 3, 1, 9, 0, tzinfo=PLUS8)  # 演示时快进
    c.sync(future)
    assert abs(c.now() - future) < timedelta(seconds=2)


def test_synced_clock_rejects_naive() -> None:
    with pytest.raises(ValueError):
        BackendSyncedClock(PLUS1).sync(datetime(2027, 3, 1))


# ---- GET /api/v1/clock 解析 ----


def test_parse_unified_envelope() -> None:
    body = {"ok": True, "request_id": "req_1", "data": {"now": "2026-10-09T02:30:00+08:00"}}
    assert parse_bank_time(body) == datetime(2026, 10, 9, 2, 30, tzinfo=PLUS8)


def test_parse_bare_body() -> None:
    assert parse_bank_time({"now": "2026-10-09T02:30:00+08:00"}).utcoffset() == timedelta(hours=8)


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"ok": False, "error": {"code": "AUTH_EXPIRED", "message": "令牌已过期"}}, "AUTH_EXPIRED"),
        ({"ok": True, "data": {}}, "BAD_RESPONSE"),
        ({"ok": True, "data": {"now": "2026-10-09T02:30:00"}}, "BAD_RESPONSE"),  # 无时区
        ({"ok": True, "data": {"now": "not a time"}}, "BAD_RESPONSE"),
        ([], "BAD_RESPONSE"),
    ],
)
def test_parse_errors(body: object, code: str) -> None:
    with pytest.raises(BankClockError) as e:
        parse_bank_time(body)
    assert e.value.code == code


async def test_fetch_and_sync() -> None:
    calls = 0
    times = ["2026-10-09T02:30:00+08:00", "2027-03-01T09:00:00+08:00"]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        assert request.url.path == "/api/v1/clock"
        body = {"ok": True, "request_id": "r", "data": {"now": times[calls]}}
        calls += 1
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(
        base_url="http://bank", transport=httpx.MockTransport(handler)
    ) as http:
        clock = BackendSyncedClock(PLUS1)
        sync = BankClockSync(clock, lambda: fetch_bank_time(http), max_age_seconds=30)

        first = await sync.ensure_fresh()
        assert first.year == 2026 and calls == 1
        await sync.ensure_fresh()  # 未过期，不重复请求
        assert calls == 1
        jumped = await sync.ensure_fresh(force=True)  # 银行时钟被快进
        assert jumped.year == 2027 and calls == 2

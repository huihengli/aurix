from datetime import date, datetime, timedelta, timezone

import pytest

from aurix_agent.provenance import (
    DateProvenanceError,
    DateSpan,
    add_months,
    bank_today,
    parse_date_expr,
    verify_date,
)
from aurix_common.clock import FixedClock

# 银行时钟：2026-10-15（周四）
TODAY = date(2026, 10, 15)
ANCHORS = {"生日": date(2026, 11, 22)}


def d(s: str) -> date:
    return date.fromisoformat(s)


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("今天", "2026-10-15"),
        ("明天", "2026-10-16"),
        ("后天", "2026-10-17"),
        ("大后天", "2026-10-18"),
        ("昨天", "2026-10-14"),
        ("前天", "2026-10-13"),
        ("2026-11-22", "2026-11-22"),
        ("2026/11/22", "2026-11-22"),
        ("2026年11月22日", "2026-11-22"),
        ("１１月２２日", "2026-11-22"),
        ("11月22日", "2026-11-22"),
        ("11-22", "2026-11-22"),
        ("十一月二十二号", "2026-11-22"),
        ("3月1日", "2027-03-01"),  # 已过去：取将来最近的那天
        ("22号", "2026-10-22"),
        ("10号", "2026-11-10"),
        ("本月10号", "2026-10-10"),
        ("3天后", "2026-10-18"),
        ("三天前", "2026-10-12"),
        ("两周后", "2026-10-29"),
        ("一个月后", "2026-11-15"),
        ("一年后", "2027-10-15"),
        ("过三天", "2026-10-18"),
        ("半个月后", "2026-10-30"),
        ("周五", "2026-10-16"),
        ("周三", "2026-10-21"),  # 本周三已过：下一个周三
        ("本周三", "2026-10-14"),
        ("这个星期五", "2026-10-16"),
        ("下周五", "2026-10-23"),
        ("下个星期一", "2026-10-19"),
        ("下下周一", "2026-10-26"),
        ("上周三", "2026-10-07"),
        ("礼拜天", "2026-10-18"),
        ("月初", "2026-11-01"),
        ("月底", "2026-10-31"),
        ("下个月初", "2026-11-01"),
        ("下月底", "2026-11-30"),
        ("上月底", "2026-09-30"),
        ("年初", "2026-01-01"),
        ("年底", "2026-12-31"),
        ("明年初", "2027-01-01"),
        ("生日前两天", "2026-11-20"),
        ("生日后3天", "2026-11-25"),
        ("生日", "2026-11-22"),
        ("生日那天", "2026-11-22"),
    ],
)
def test_single_day(expr: str, expected: str) -> None:
    span = parse_date_expr(expr, TODAY, anchors=ANCHORS)
    assert span == DateSpan.day(d(expected))


@pytest.mark.parametrize(
    ("expr", "start", "end"),
    [
        ("本周", "2026-10-12", "2026-10-18"),
        ("上周", "2026-10-05", "2026-10-11"),
        ("下周", "2026-10-19", "2026-10-25"),
        ("周末", "2026-10-17", "2026-10-18"),
        ("下周末", "2026-10-24", "2026-10-25"),
        ("本月", "2026-10-01", "2026-10-31"),
        ("这个月", "2026-10-01", "2026-10-31"),
        ("上个月", "2026-09-01", "2026-09-30"),
        ("下个月", "2026-11-01", "2026-11-30"),
        ("今年", "2026-01-01", "2026-12-31"),
        ("去年", "2025-01-01", "2025-12-31"),
        ("最近7天", "2026-10-09", "2026-10-15"),
        ("近三个月", "2026-07-16", "2026-10-15"),
        ("过去两周", "2026-10-02", "2026-10-15"),
    ],
)
def test_ranges(expr: str, start: str, end: str) -> None:
    assert parse_date_expr(expr, TODAY) == DateSpan(d(start), d(end))


@pytest.mark.parametrize(
    ("expr", "expected"),
    [("3月1日", "2026-03-01"), ("周五", "2026-10-09"), ("20号", "2026-09-20")],
)
def test_prefer_past(expr: str, expected: str) -> None:
    assert parse_date_expr(expr, TODAY, prefer="past") == DateSpan.day(d(expected))


@pytest.mark.parametrize(
    "expr",
    ["", "三天", "下午", "生日前两天", "2月30日", "13月1日", "随便哪天", "周八", "1月31日后一个月"],
)
def test_unparseable(expr: str) -> None:
    # 没有锚点时"生日前两天"也读不懂
    assert parse_date_expr(expr, TODAY) is None


def test_add_months_clamps() -> None:
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert add_months(date(2026, 12, 15), 1) == date(2027, 1, 15)
    assert add_months(date(2026, 3, 31), -1) == date(2026, 2, 28)


def test_bank_today_uses_bank_timezone() -> None:
    # 银行时区 +01:00 已到 10-16，UTC 还是 10-15
    clock = FixedClock(datetime(2026, 10, 16, 0, 30, tzinfo=timezone(timedelta(hours=1))))
    assert bank_today(clock) == date(2026, 10, 16)


def test_verify_date() -> None:
    assert verify_date("2026-10-23", "下周五", TODAY) == d("2026-10-23")
    assert verify_date("2026-11-20", "生日前两天", TODAY, anchors=ANCHORS) == d("2026-11-20")
    assert verify_date("2026-10-20", "下周", TODAY) == d("2026-10-20")


@pytest.mark.parametrize(
    ("value", "expr"),
    [
        ("2026-10-16", "下周五"),  # 大模型把"下周五"当成本周五
        ("2026-11-21", "生日前两天"),
        ("2026-10-26", "下周"),
        ("10/23", "下周五"),  # 不是 ISO
        ("2026-10-23", "随便哪天"),
    ],
)
def test_verify_date_rejects(value: str, expr: str) -> None:
    with pytest.raises(DateProvenanceError):
        verify_date(value, expr, TODAY, anchors=ANCHORS)

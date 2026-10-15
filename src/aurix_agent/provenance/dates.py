"""相对日期解析（`docs/Agent详细设计.md` §1.6、§7）。

大模型只负责认出"是哪种表达"并给出 ISO 日期，这里用确定性代码按**银行时钟**的"今天"复核。
支持的写法：
- 绝对：`2026-11-22` `2026/11/22` `2026年11月22日` `11月22日` `11-22` `22号`
- 相对日：今天 明天 后天 大后天 昨天 前天 大前天；`3天后` `三天前` `两周后` `一个月后` `一年后`
- 星期：`周五` `本周五` `这个星期五` `下周五` `下下周一` `上周三`；`周末`
- 区间：本周 上周 下周、本月 上个月 下个月、今年 去年 明年、`最近7天` `近三个月`
- 月/年的边界：月初 月底 下个月初 下月底 上月底 年初 年底
- 锚点：`生日前两天` `生日后3天` `生日`（锚点日期由记忆提供）

读不懂就返回 None，不猜。没有年份的"11月22日"、只有日的"22号"、不带"本/这"的"周五"，
按 `prefer`（默认 future）取最近的将来（或过去）那一天。
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from aurix_agent.ingress.normalize import to_halfwidth
from aurix_agent.provenance.amounts import parse_amount
from aurix_common.clock import Clock

Prefer = Literal["future", "past"]


@dataclass(frozen=True)
class DateSpan:
    start: date
    end: date  # 含当天

    @property
    def is_single(self) -> bool:
        return self.start == self.end

    def __contains__(self, d: object) -> bool:
        return isinstance(d, date) and self.start <= d <= self.end

    @classmethod
    def day(cls, d: date) -> DateSpan:
        return cls(d, d)


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def bank_today(clock: Clock) -> date:
    """银行时区的今天。"""
    return clock.now().date()


_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6, "七": 6}
_W = "周|星期|礼拜"
_N = r"\d+|[零一二两三四五六七八九十百]+"

_RELATIVE_DAYS = {
    "今天": 0,
    "今日": 0,
    "明天": 1,
    "明日": 1,
    "后天": 2,
    "大后天": 3,
    "昨天": -1,
    "昨日": -1,
    "前天": -2,
    "大前天": -3,
}

_ISO = re.compile(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})[日号]?")
_MONTH_DAY = re.compile(
    r"(\d{1,2}|[一二三四五六七八九十]+)(?:月|-|/)(\d{1,2}|[一二三四五六七八九十]+)[日号]?"
)
_DAY_ONLY = re.compile(r"(?:本月|这个月|当月)?(\d{1,2}|[一二三四五六七八九十]+)[日号]")
_OFFSET = re.compile(
    rf"(?:过)?({_N}|半)(?:个)?(天|日|周|星期|礼拜|月|年)(以后|之后|后|以前|之前|前)?"
)
_WEEK_DAY = re.compile(rf"(下下|下个?|上上|上个?|本|这个?)?(?:{_W})([一二三四五六日天七])")
_WEEK = re.compile(rf"(下下|下个?|上上|上个?|本|这个?)(?:{_W})")
_MONTH = re.compile(r"(下下|下个?|上上|上个?|本|这个?|当)月")
_MONTH_EDGE = re.compile(r"(下个?|上个?|本|这个?)?月(初|底|末)")
_YEAR_EDGE = re.compile(r"(明|去|今)?年(初|底|末)")
_RECENT = re.compile(rf"(?:最近|近|过去)({_N})(?:个)?(天|日|周|星期|月)")
_ANCHOR = re.compile(rf"(.+?)(?:那天)?(?:的)?(前|后|之前|之后|以前|以后)({_N})天")

_FILLER = re.compile(r"(?:那天|当天|的时候|的那天|左右|前后)$")


def _int(s: str) -> int | None:
    if s.isdigit():
        return int(s)
    v = parse_amount(s)
    if v is None or v != v.to_integral():
        return None
    return int(v)


def _week_shift(prefix: str | None) -> int | None:
    if prefix is None or prefix.startswith(("本", "这")):
        return 0
    if prefix == "下下":
        return 2
    if prefix == "上上":
        return -2
    if prefix.startswith("下"):
        return 1
    if prefix.startswith("上"):
        return -1
    return None


def _month_shift(prefix: str | None) -> int:
    if prefix in (None, "本", "这", "这个", "当"):
        return 0
    if prefix == "下下":
        return 2
    if prefix == "上上":
        return -2
    return 1 if prefix.startswith("下") else -1


def _roll(candidate: date, today: date, prefer: Prefer, step: str) -> date:
    """没有给全的日期：future 时已过去就往后推一个周期，past 时在将来就往前推。"""
    if prefer == "future" and candidate < today:
        return add_months(candidate, 12 if step == "year" else 1)
    if prefer == "past" and candidate > today:
        return add_months(candidate, -12 if step == "year" else -1)
    return candidate


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def parse_date_expr(
    expr: str,
    today: date,
    *,
    anchors: Mapping[str, date] | None = None,
    prefer: Prefer = "future",
) -> DateSpan | None:
    s = _FILLER.sub("", to_halfwidth(expr).strip().replace(" ", ""))
    if not s:
        return None

    if s in _RELATIVE_DAYS:
        return DateSpan.day(today + timedelta(days=_RELATIVE_DAYS[s]))

    if m := _ISO.fullmatch(s):
        d = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return DateSpan.day(d) if d else None

    if m := _MONTH_DAY.fullmatch(s):
        mo, dd = _int(m.group(1)), _int(m.group(2))
        if mo is None or dd is None:
            return None
        d = _safe_date(today.year, mo, dd)
        return DateSpan.day(_roll(d, today, prefer, "year")) if d else None

    if m := _DAY_ONLY.fullmatch(s):
        dd = _int(m.group(1))
        d = _safe_date(today.year, today.month, dd) if dd else None
        if d is None:
            return None
        explicit_this_month = s.startswith(("本月", "这个月", "当月"))
        return DateSpan.day(d if explicit_this_month else _roll(d, today, prefer, "month"))

    if m := _OFFSET.fullmatch(s):
        return _offset(m, today)

    if m := _WEEK_DAY.fullmatch(s):
        shift = _week_shift(m.group(1))
        if shift is None:
            return None
        monday = today - timedelta(days=today.weekday())
        d = monday + timedelta(weeks=shift, days=_WEEKDAY[m.group(2)])
        if m.group(1) is None:  # 只说"周五"
            if prefer == "future" and d < today:
                d += timedelta(weeks=1)
            elif prefer == "past" and d > today:
                d -= timedelta(weeks=1)
        return DateSpan.day(d)

    if s in ("周末", "这周末", "本周末", "下周末"):
        monday = today - timedelta(days=today.weekday()) + timedelta(weeks=s.startswith("下"))
        return DateSpan(monday + timedelta(days=5), monday + timedelta(days=6))

    if m := _WEEK.fullmatch(s):
        shift = _week_shift(m.group(1))
        if shift is None:
            return None
        monday = today - timedelta(days=today.weekday()) + timedelta(weeks=shift)
        return DateSpan(monday, monday + timedelta(days=6))

    if m := _MONTH_EDGE.fullmatch(s):
        base = add_months(today.replace(day=1), _month_shift(m.group(1)))
        d = base if m.group(2) == "初" else month_end(base)
        if m.group(1) is None:  # 只说"月初/月底"
            d = _roll(d, today, prefer, "month")
            d = d if m.group(2) == "初" else month_end(d)
        return DateSpan.day(d)

    if m := _MONTH.fullmatch(s):
        first = add_months(today.replace(day=1), _month_shift(m.group(1)))
        return DateSpan(first, month_end(first))

    if s in ("今年", "本年", "去年", "明年"):
        year = today.year + {"今年": 0, "本年": 0, "去年": -1, "明年": 1}[s]
        return DateSpan(date(year, 1, 1), date(year, 12, 31))

    if m := _YEAR_EDGE.fullmatch(s):
        year = today.year + {"明": 1, "去": -1, "今": 0, None: 0}[m.group(1)]
        return DateSpan.day(date(year, 1, 1) if m.group(2) == "初" else date(year, 12, 31))

    if m := _RECENT.fullmatch(s):
        n = _int(m.group(1))
        if not n or n > 3660:
            return None
        unit = m.group(2)
        if unit in ("天", "日"):
            start = today - timedelta(days=n - 1)
        elif unit in ("周", "星期"):
            start = today - timedelta(weeks=n) + timedelta(days=1)
        else:
            start = add_months(today, -n) + timedelta(days=1)
        return DateSpan(start, today)

    if anchors:
        if s in anchors:
            return DateSpan.day(anchors[s])
        if m := _ANCHOR.fullmatch(s):
            name, direction, n_text = m.groups()
            n = _int(n_text)
            if name in anchors and n is not None:
                sign = -1 if direction.endswith("前") else 1
                return DateSpan.day(anchors[name] + timedelta(days=sign * n))
    return None


def _offset(m: re.Match[str], today: date) -> DateSpan | None:
    raw, unit, direction = m.groups()
    if raw == "半":
        if unit not in ("月", "年"):
            return None
        days = 15 if unit == "月" else 0
        months = 0 if unit == "月" else 6
    else:
        n = _int(raw)
        if n is None or n > 3660:
            return None
        days = n if unit in ("天", "日") else 7 * n if unit in ("周", "星期", "礼拜") else 0
        months = n if unit == "月" else 12 * n if unit == "年" else 0
    if direction is None and not m.group(0).startswith("过"):
        return None  # "三天" 只是时长，不是日期
    sign = -1 if direction and direction.endswith("前") else 1
    d = add_months(today, sign * months) + timedelta(days=sign * days)
    return DateSpan.day(d)


class DateProvenanceError(Exception):
    code = "DATE_MISMATCH"


def verify_date(
    value: str | date,
    expr: str,
    today: date,
    *,
    anchors: Mapping[str, date] | None = None,
    prefer: Prefer = "future",
) -> date:
    """复核大模型给出的日期：必须落在用户原话表达式解析出的日期（区间）里。"""
    try:
        d = value if isinstance(value, date) else date.fromisoformat(str(value))
    except ValueError as e:
        raise DateProvenanceError("日期必须是 ISO 格式（YYYY-MM-DD）") from e
    span = parse_date_expr(expr, today, anchors=anchors, prefer=prefer)
    if span is None:
        raise DateProvenanceError("无法理解用户说的日期，请向用户确认具体日期")
    if d not in span:
        raise DateProvenanceError(
            f"日期与用户说的「{expr}」不一致，应为 {span.start.isoformat()}"
            + ("" if span.is_single else f" 至 {span.end.isoformat()}")
        )
    return d

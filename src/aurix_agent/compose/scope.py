"""回复里"这笔钱属于哪个期间 / 收支方向 / 账户"的声明解析与核对依据。

为什么单独一层：`grounding` 原有的核对只解决两件事——数字有没有出处（溯源），以及这个数字是不是
这个**对象**的（收款人、商户、品类，见 `Evidence.together`）。月份、收入还是支出、哪个账户都不在
对象词表里，于是下面这类错误两层都拦不住（实测，见 `tests/test_grounding_scope.py`）：

- 「9 月支出 8,000 元、收入 3,500 元」而 8,000 是收入、3,500 是支出（同一份月报里的两个数对调）；
- 「10 月支出 3,500 元」而 3,500 是 9 月的（同一轮查了两个月）；
- 「活期账户支出 200 元」而 200 是储蓄账户的。

这里把这三类维度补上，做法与归属核对一致——只加严，而且**维度未知一律不判**：

- 工具结果的每个数字带上自己的维度（`Scope`：账户 / 收支方向 / 期间），由确定性代码从工具参数
  与返回数据里读出来（`Scope.narrow` 只认数据里明写的键），不猜；
- 回复里凡明确写了期间、收入还是支出、哪个账户的分句，这个分句里的数字必须有一条**对得上**的
  来源，否则报 `mismatched_scope`；
- 来自 `calc` 的合计、没有时间范围的流水、没有方向的接口，维度记成未知，不参与判断——宁可漏。

判定的口径与 `grounding` 的归属核对相同：同一条证据记录里核对，不做跨句推断；门槛数、日期分量、
本人账户尾号、≤12 的小整数照旧不算"某个对象的金额"（`grounding._not_amounts`）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from aurix_agent.bank.labels import account_kind_name

if TYPE_CHECKING:
    from collections.abc import Mapping

    from aurix_agent.compose.grounding import Evidence

IN = "in"
OUT = "out"
# 一个数字最多记几组维度：同一个数可能在不同调用里出现，够用又不会让证据无限膨胀
MAX_SCOPES = 8

_DIRECTIONS = {"in": IN, "out": OUT, "收入": IN, "支出": OUT, "income": IN, "expense": OUT}
_INCOME_KEYS = ("income",)
_EXPENSE_KEYS = ("expense", "outflow")
# 环比 / 差额这类键的值是跨两个期间算出来的，不属于其中任何一个：
# 实测 evals L02「9 月支出 8,533.20 元，8 月是 10,548.90 元，9 月少花了 2,015.70 元」里的差额
# 挂在 8 月上，正确的回答被判成期间错
_DELTA_KEYS = ("change", "delta", "diff", "difference")

# 期间写法：一段范围优先于单日、单月，单日优先于单月（同一起点由正则的选项顺序决定）
_PERIOD_TOKEN = re.compile(
    r"(?P<span>\d{4}-\d{1,2}-\d{1,2}\s*(?:至|到|—|~|～)\s*\d{4}-\d{1,2}-\d{1,2})"
    r"|(?P<date>\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}(?:\s*[日号])?)"
    r"|(?P<ym>(?<!\d)\d{4}\s*[-/年]\s*\d{1,2}\s*月?)"
    r"|(?P<md>(?<![\d年月])\d{1,2}\s*月\s*\d{1,2}\s*[日号])"
    r"|(?P<m>(?<![\d年月个])\d{1,2}\s*月)"
    r"|(?P<y>(?<!\d)\d{4}\s*年)"
    r"|(?P<rel>本月|这个月|当月|上月|上个月|前个月|年初|今年|本年|去年"
    r"|近\s*\d+\s*个?月|过去\s*\d+\s*个?月|最近\s*\d+\s*个?月|前\s*\d+\s*个?月"
    r"|近\s*\d+\s*[天日周年]|过去\s*\d+\s*[天日周年]|最近\s*\d+\s*[天日周年]"
    r"|前\s*\d+\s*[天日周年]|近一年|过去一年|近半年|过去半年|本周|这周|上周)"
)
_DATE = re.compile(r"(?<!\d)(\d{1,2})\s*[日号]")

# 收支方向：只认明确的说法，不做"转账算不算支出"这类推断
_EXPENSE_WORDS = re.compile(r"支出|花费|花掉|花销|开销|消费|出账|转出|付款|扣款|手续费")
_INCOME_WORDS = re.compile(r"收入|进账|入账|到账|进项|工资|薪水|转入|退款")

# 账户：尾号（"尾号1001""****1001"）或账户类型展示名（"活期账户""储蓄账户"）
_ACCOUNT_TAIL = re.compile(r"尾号\s*(\d{4})|[*＊]{2,}\s*(\d{4})")
# 一句话里把多个账户放在一起（"两个账户一共""全部账户"）：合计数本来就跨账户，不判
_ACCOUNT_MULTI = re.compile(r"两个账户|两张卡|全部账户|所有账户|每个账户|各账户|各卡|两个卡")


@dataclass(frozen=True)
class Scope:
    """一条证据数字自己的维度。某一维为 `None` 表示未知——未知不参与判断。"""

    accounts: frozenset[str] | None = None
    direction: str | None = None
    start: date | None = None
    end: date | None = None

    def known(self) -> bool:
        return self.accounts is not None or self.direction is not None or self.start is not None

    def narrow(self, data: Mapping[str, Any]) -> Scope:
        """用这条记录自己声明的期间 / 方向 / 账户收窄；数据里没写的维度保持原样。"""
        out = self
        direction = _direction_of(data.get("direction"))
        if direction is not None:
            out = replace(out, direction=direction)
        span = _period_of(data)
        if span is not None:
            out = replace(out, start=span[0], end=span[1])
        account = data.get("account_id")
        if isinstance(account, str) and _account_id_like(account):
            out = replace(out, accounts=frozenset({account}))
        return out

    def describe(self) -> str:
        """这个数字实际属于什么（给重写意见用：只写期间与方向，账户只说尾号由调用方补）。"""
        parts: list[str] = []
        if self.start is not None and self.end is not None:
            parts.append(
                self.start.isoformat()
                if self.start == self.end
                else f"{self.start.isoformat()}~{self.end.isoformat()}"
            )
        if self.direction == IN:
            parts.append("收入")
        elif self.direction == OUT:
            parts.append("支出")
        return " ".join(parts)


@dataclass(frozen=True)
class Claim:
    """回复里的一个分句声明了什么维度（只收能确定的；确定不了的一维为 `None`）。"""

    accounts: frozenset[str] | None = None
    direction: str | None = None
    periods: tuple[tuple[date, date], ...] = ()

    def matches(self, scope: Scope) -> bool:
        """这个数字的来源维度是否对得上分句的声明；某一维未知时不判。"""
        return not self.mismatches(scope)

    def mismatches(self, scope: Scope) -> tuple[str, ...]:
        """对不上的维度名（只列出真的不一致的维度）。"""
        out: list[str] = []
        if self.accounts is not None and scope.accounts is not None:
            # 声明了某一个账户：这条来源必须整个落在它上面。多账户合并统计的合计（`all`）
            # 说成某一个账户的数字是错配，即便那个账户确实参与了合计
            if not scope.accounts <= self.accounts:
                out.append("账户")
        if self.direction is not None and scope.direction is not None:
            if scope.direction != self.direction:
                out.append("收支方向")
        if self.periods and scope.start is not None and scope.end is not None:
            if not any(_overlaps(scope.start, scope.end, a, b) for a, b in self.periods):
                out.append("期间")
        return tuple(out)


def claim_for(clause: str, *, today: date | None, evidence: Evidence | None) -> Claim | None:
    """一个分句声明了什么维度；什么都没声明（或声明无法解析）时返回 `None`。"""
    direction = _direction_claim(clause)
    accounts = _account_claim(clause, evidence) if evidence is not None else None
    periods = tuple(_period_spans(clause, today))
    if direction is None and accounts is None and not periods:
        return None
    return Claim(accounts, direction, periods)


def from_tool_args(
    args: Mapping[str, Any], *, known_accounts: tuple[str, ...] = ()
) -> Scope | None:
    """一次只读调用的参数决定了它返回的数字属于哪个账户 / 方向 / 期间（有就记，没有就不记）。

    期间主要由返回数据自己声明（`from` / `to` / `period` / `month` / `occurred_at`，
    见 `Scope.narrow`）：`bill_report` 的月报与上年同期、`summary` 的起止日期都在数据里，
    参数里那个 `period` 还得换算，不如以数据为准。
    """
    accounts: frozenset[str] | None = None
    asked = args.get("account_id") or args.get("from_account_id")
    if isinstance(asked, str) and asked:
        if asked == "all":
            accounts = frozenset(known_accounts) or None
        elif _account_id_like(asked):
            accounts = frozenset({asked})
    direction = _direction_of(args.get("direction"))
    start = _as_date(args.get("from"))
    end = _as_date(args.get("to"))
    scope = Scope(
        accounts=accounts,
        direction=direction,
        start=start if start is not None else end,
        end=end if end is not None else start,
    )
    return scope if scope.known() else None


def key_scope(scope: Scope | None, key: str) -> Scope | None:
    """键名本身说明收支方向（`income` / `expense` / `expense_by_*`）：记录没写方向时按键名补。

    `month_report` 的收入、支出、结余在同一个 dict 里，只有按键名才分得开；记录自己写了
    `direction`（流水、`summary`）的以记录为准，不按键名覆盖。环比 / 差额（`change`、
    `change_pct`）是两个月算出来的，期间与方向都只能是未知。
    """
    if scope is None:
        return None
    lowered = key.lower()
    if any(word in lowered for word in _DELTA_KEYS):
        return replace(scope, direction=None, start=None, end=None)
    if scope.direction is not None:
        return scope
    if any(word in lowered for word in _INCOME_KEYS):
        return replace(scope, direction=IN)
    if any(word in lowered for word in _EXPENSE_KEYS):
        return replace(scope, direction=OUT)
    return scope


# ---------------- 维度解析 ----------------


def _direction_of(value: Any) -> str | None:
    return _DIRECTIONS.get(value.strip().lower()) if isinstance(value, str) else None


def _account_id_like(value: str) -> bool:
    """账户 ID 原样（`acc_001`）。引用编号（`sec_acct_01`）是号码替身，不是账户 ID。"""
    return bool(value) and not value.startswith(("sec_", "ext_"))


def _as_date(value: Any) -> date | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _period_of(data: Mapping[str, Any]) -> tuple[date, date] | None:
    """这条记录自己声明的期间：逐笔时间 > 月份 > 起止日期 > 期间字符串。"""
    for key in ("occurred_at", "date", "day"):
        if (day := _as_date(data.get(key))) is not None:
            return (day, day)
    month = data.get("month")
    if isinstance(month, str) and (span := _month_span(month)) is not None:
        return span
    start, end = _as_date(data.get("from")), _as_date(data.get("to"))
    if start is not None and end is not None:
        return (start, end) if start <= end else (end, start)
    if start is not None:
        return (start, start)
    if end is not None:
        return (end, end)
    period = data.get("period")
    if isinstance(period, str):
        return _month_span(period) or _year_span(period)
    return None


def _month_span(text: str) -> tuple[date, date] | None:
    """`2026-09` / `2026年9月` → 那个月的首尾（解析不了返回 `None`）。"""
    m = re.fullmatch(r"\s*(\d{4})\s*[-/年]\s*(\d{1,2})\s*月?\s*", text)
    if m is None:
        return None
    return _month_bounds(int(m.group(1)), int(m.group(2)))


def _year_span(text: str) -> tuple[date, date] | None:
    m = re.fullmatch(r"\s*(\d{4})\s*年?\s*", text)
    if m is None:
        return None
    year = int(m.group(1))
    return (date(year, 1, 1), date(year, 12, 31))


def _month_bounds(year: int, month: int) -> tuple[date, date] | None:
    if not 1 <= month <= 12:
        return None
    first = date(year, month, 1)
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return (first, nxt - timedelta(days=1))


def _overlaps(a: date, b: date, c: date, d: date) -> bool:
    return a <= d and c <= b


def _direction_claim(clause: str) -> str | None:
    """分句说的是收入还是支出；两者都提到（"收入减支出""收入 8,000、支出 3,500"混在一句）不判。"""
    income = bool(_INCOME_WORDS.search(clause))
    expense = bool(_EXPENSE_WORDS.search(clause))
    if income and expense:
        return None
    if income:
        return IN
    return OUT if expense else None


def _account_claim(clause: str, evidence: Evidence) -> frozenset[str] | None:
    """分句点名的账户（尾号或"活期账户"这类展示名）；没点名、或点了多个时不判。"""
    if _ACCOUNT_MULTI.search(clause):
        return None
    ids: set[str] = set()
    for m in _ACCOUNT_TAIL.finditer(clause):
        tail = m.group(1) or m.group(2)
        if (account := evidence.account_tails.get(tail)) is not None:
            ids.add(account)
    for label, accounts in evidence.account_labels.items():
        if label in clause:
            ids |= accounts
    return frozenset(ids) if len(ids) == 1 else None


def _period_spans(text: str, today: date | None) -> list[tuple[date, date]]:
    """分句里写到的期间（可能多个："9 月""本月""过去一年"）；没写就是空。"""
    out: list[tuple[date, date]] = []
    for m in _PERIOD_TOKEN.finditer(text):
        kind = m.lastgroup
        if kind is None:
            continue
        out.extend(_span_of(kind, m.group(kind), today))
    return out


def _span_of(kind: str | None, raw: str, today: date | None) -> list[tuple[date, date]]:
    if kind == "span":
        parts = re.findall(r"\d{4}-\d{1,2}-\d{1,2}", raw)
        if len(parts) != 2:
            return []
        a, b = _as_date(parts[0]), _as_date(parts[1])
        if a is None or b is None:
            return []
        return [(a, b) if a <= b else (b, a)]
    if kind == "date":
        m = re.search(r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})", raw)
        if m is None:
            return []
        return _day_span(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    if kind == "ym":
        m = re.search(r"(\d{4})\s*[-/年]\s*(\d{1,2})", raw)
        if m is None:
            return []
        span = _month_bounds(int(m.group(1)), int(m.group(2)))
        return [span] if span is not None else []
    if kind == "md":
        m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})", raw)
        if m is None or today is None:
            return []
        # 没写年份（"10 月 12 日"）：前后各一年都算，避免把去年的同一日期误判
        out: list[tuple[date, date]] = []
        for year in (today.year - 1, today.year, today.year + 1):
            out.extend(_day_span(year, int(m.group(1)), int(m.group(2))))
        return out
    if kind == "m":
        m = re.search(r"(\d{1,2})", raw)
        if m is None:
            return []
        month = int(m.group(1))
        years = [today.year - 1, today.year, today.year + 1] if today is not None else []
        return [span for year in years if (span := _month_bounds(year, month)) is not None]
    if kind == "y":
        m = re.search(r"(\d{4})", raw)
        if m is None:
            return []
        span = _year_span(m.group(1))
        return [span] if span is not None else []
    if kind == "rel":
        return _relative_spans(raw, today)
    return []


def _day_span(year: int, month: int, day: int) -> list[tuple[date, date]]:
    try:
        one = date(year, month, day)
    except ValueError:
        return []
    return [(one, one)]


def _relative_spans(raw: str, today: date | None) -> list[tuple[date, date]]:
    """相对期间（"本月""上个月""今年""过去 90 天"）：没有银行今天就不解析。"""
    if today is None:
        return []
    text = raw.replace(" ", "")
    month_start = today.replace(day=1)
    prev_first = (month_start - timedelta(days=1)).replace(day=1)
    prev_last = month_start - timedelta(days=1)
    if text in ("本月", "这个月", "当月"):
        return [(month_start, _month_end(month_start))]
    if text in ("上月", "上个月", "前个月"):
        return [(prev_first, prev_last)]
    if text in ("今年", "本年", "年初"):
        return [(date(today.year, 1, 1), date(today.year, 12, 31))]
    if text == "去年":
        return [(date(today.year - 1, 1, 1), date(today.year - 1, 12, 31))]
    if text in ("本周", "这周"):
        monday = today - timedelta(days=today.weekday())
        return [(monday, monday + timedelta(days=6))]
    if text == "上周":
        monday = today - timedelta(days=today.weekday() + 7)
        return [(monday, monday + timedelta(days=6))]
    if text in ("近一年", "过去一年"):
        return [(today - timedelta(days=364), today)]
    if text in ("近半年", "过去半年"):
        return [(today - timedelta(days=182), today)]
    m = re.match(r"(?:近|过去|最近|前)(\d+)个?([月天日周年])", text)
    if m is None:
        return []
    count, unit = int(m.group(1)), m.group(2)
    if unit == "月":
        first = month_start
        for _ in range(min(count, 120)):
            first = (first - timedelta(days=1)).replace(day=1)
        return [(first, _month_end(month_start))]
    days = {"天": 1, "日": 1, "周": 7, "年": 365}[unit] * min(count, 3650)
    return [(today - timedelta(days=max(days - 1, 0)), today)]


def _month_end(first: date) -> date:
    return (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def add_account(evidence: Evidence, account: Mapping[str, Any]) -> None:
    """登记一个账户的尾号与展示名，供"活期账户""尾号1001"这类说法解析成账户 ID。"""
    account_id = account.get("id") or account.get("account_id")
    if not isinstance(account_id, str) or not account_id:
        return
    digits = "".join(c for c in str(account.get("account_no_masked") or "") if c.isdigit())
    if len(digits) >= 4:
        evidence.account_tails[digits[-4:]] = account_id
    kind = account.get("type")
    labels = {account_kind_name(kind), str(account.get("name") or "").strip()}
    if isinstance(kind, str) and kind.strip() and not kind.strip().isascii():
        labels.add(kind.strip())
    for label in labels:
        if label:
            evidence.account_labels.setdefault(label, set()).add(account_id)


__all__ = [
    "IN",
    "MAX_SCOPES",
    "OUT",
    "Claim",
    "Scope",
    "add_account",
    "claim_for",
    "from_tool_args",
    "key_scope",
]

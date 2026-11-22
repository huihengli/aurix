"""内置的确定性账单分析（`docs/Agent架构设计.md` §7 第 4 步）：分类统计、月度 / 年度报告、异常识别。

全部是纯函数：输入 `Txn` 列表，输出可以直接交给大模型的字典（金额为两位小数字符串）。合计、占比、
环比都在这里算好——实测各模型都爱心算小计，回复里的合计一错就被数字溯源打回；报告里已有的数字
直接引用即可。

分组键沿用流水里的字段名（`merchant_category`、`counterparty`），数字溯源据此把每组的合计与
对象关联起来（"餐饮 1,234.56"必须真是餐饮的合计）。
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from aurix_agent.analysis.cache import Txn

GroupBy = Literal["merchant_category", "category", "counterparty", "month"]
GROUP_BY: tuple[GroupBy, ...] = ("merchant_category", "category", "counterparty", "month")

CATEGORY_LABELS: dict[str, str] = {
    "transfer": "转账",
    "deposit_out": "存入定期",
    "deposit_in": "定期到期",
    "interest": "利息",
    "autopay": "自动扣款",
    "salary": "工资",
    "fee": "手续费",
    "wealth_out": "理财申购",
    "wealth_in": "理财赎回",
    "other": "消费",
}
UNCATEGORIZED = "未分类"
TOP_EXPENSES = 5
MAX_GROUPS = 20

# 异常识别规则（§10.5）。只看消费类支出（category=other）：房租、还款等代扣与转账本来就大，不算异常
NIGHT_HOURS = range(0, 6)
LOOKBACK_DAYS = 90
LARGE_MULTIPLE = Decimal("3")
LARGE_FLOOR = Decimal("1000")
MIN_HISTORY = 10  # 近 90 天消费少于 10 笔时不判断大额（均值没有意义）
NEW_MERCHANT_HISTORY_DAYS = 60  # 数据至少覆盖 60 天，"首次"才有意义
ANOMALY_RULES = (
    "夜间交易：银行时间 0 点到 6 点之间的消费，只作辅助信号，单独出现不列出（夜间小额消费很常见）",
    "境外商户：备注或品类标明境外，或商户名是外文",
    f"大额：超过此前 {LOOKBACK_DAYS} 天消费均值的 {LARGE_MULTIPLE} 倍，且不低于 {LARGE_FLOOR} 元",
    f"首次商户：在该商户的第一笔消费，只在金额不低于 {LARGE_FLOOR} 元或同时命中其它规则时列出",
)
_LATIN_NAME = re.compile(r"[A-Za-z][A-Za-z0-9 .&'\-]*")


def money(d: Decimal) -> str:
    return f"{d.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}"


def percent(part: Decimal, whole: Decimal) -> str | None:
    if whole == 0:
        return None
    return f"{(part * 100 / whole).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%"


def category_label(code: str) -> str:
    return CATEGORY_LABELS.get(code, code)


def merchant_group(t: Txn) -> str:
    """按商户品类归组时用的名字。澜台的转账、理财申购没有商户品类（真实数据：转账全部是
    category=transfer、merchant_category 为空），用类别名代替，报告里不会出现一大块"未分类"。"""
    if t.merchant_category:
        return t.merchant_category
    return category_label(t.category) if t.category != "other" else UNCATEGORIZED


def txn_view(t: Txn) -> dict[str, Any]:
    return {
        "id": t.id,
        "occurred_at": t.occurred_at,
        "direction": t.direction,
        "category": category_label(t.category),
        "merchant_category": merchant_group(t),
        "counterparty": t.counterparty,
        "memo": t.memo,
        "amount": money(t.amount),
    }


def _key(group_by: GroupBy) -> Callable[[Txn], str]:
    if group_by == "merchant_category":
        return merchant_group
    if group_by == "category":
        return lambda t: category_label(t.category)
    if group_by == "counterparty":
        return lambda t: t.counterparty or "未知"
    return lambda t: t.month


def _total(rows: Iterable[Txn]) -> Decimal:
    return sum((t.amount for t in rows), Decimal("0"))


def groups(rows: Sequence[Txn], group_by: GroupBy, limit: int = MAX_GROUPS) -> list[dict[str, Any]]:
    key = _key(group_by)
    buckets: dict[str, list[Txn]] = defaultdict(list)
    for t in rows:
        buckets[key(t)].append(t)
    whole = _total(rows)
    out = [
        {
            group_by: k,
            "total": money(_total(v)),
            "count": len(v),
            "share": percent(_total(v), whole),
        }
        for k, v in buckets.items()
    ]
    if group_by == "month":
        out.sort(key=lambda g: str(g["month"]))
        return out
    out.sort(key=lambda g: (-Decimal(str(g["total"])), str(g[group_by])))
    return out[:limit]


def summary(
    rows: Sequence[Txn], *, start: date, end: date, direction: str, group_by: GroupBy
) -> dict[str, Any]:
    picked = [t for t in rows if t.direction == direction and start <= t.day <= end]
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "direction": "支出" if direction == "out" else "收入",
        "total": money(_total(picked)),
        "count": len(picked),
        "group_by": group_by,
        "groups": groups(picked, group_by),
    }


def _month_bounds(month: str) -> tuple[date, date]:
    first = date.fromisoformat(f"{month}-01")
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first, nxt - timedelta(days=1)


def previous_month(month: str) -> str:
    first, _ = _month_bounds(month)
    return (first - timedelta(days=1)).strftime("%Y-%m")


def month_report(rows: Sequence[Txn], month: str, today: date) -> dict[str, Any]:
    """月报。`rows` 至少覆盖本月与上个月（环比用）。"""
    start, end = _month_bounds(month)
    end = min(end, today)
    cur = [t for t in rows if start <= t.day <= end]
    out_rows = [t for t in cur if t.direction == "out"]
    in_rows = [t for t in cur if t.direction == "in"]
    income, expense = _total(in_rows), _total(out_rows)
    prev = previous_month(month)
    p_start, p_end = _month_bounds(prev)
    prev_expense = _total(t for t in rows if t.direction == "out" and p_start <= t.day <= p_end)
    report: dict[str, Any] = {
        "period": month,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "income": money(income),
        "income_count": len(in_rows),
        "expense": money(expense),
        "expense_count": len(out_rows),
        "net": money(income - expense),
        "expense_by_merchant_category": groups(out_rows, "merchant_category"),
        "expense_by_category": groups(out_rows, "category"),
        "top_expenses": [
            txn_view(t) for t in sorted(out_rows, key=lambda t: -t.amount)[:TOP_EXPENSES]
        ],
        "previous_month": {
            "period": prev,
            "expense": money(prev_expense),
            "change": money(expense - prev_expense),
            "change_pct": percent(expense - prev_expense, prev_expense),
        },
    }
    if end < _month_bounds(month)[1]:
        report["note"] = f"本月尚未结束，统计截至 {end.isoformat()}"
    return report


def by_account(rows: Sequence[Txn], *, start: date, end: date) -> list[dict[str, Any]]:
    """每个账户在这段时间的收支（多账户合并统计时一起给）。

    合并口径的合计、占比已经由 `summary` / `month_report` 算好，账户之间怎么分也由代码给出：
    用户问"两个账户一共花了多少"时，模型不必自己跨账户相加（实测各模型都会心算，然后被
    数字溯源打回，整段账单回答落到兜底文案）。
    """
    out: list[dict[str, Any]] = []
    for account in sorted({t.account_id for t in rows if t.account_id}):
        picked = [t for t in rows if t.account_id == account and start <= t.day <= end]
        income = _total(t for t in picked if t.direction == "in")
        expense = _total(t for t in picked if t.direction == "out")
        out.append(
            {
                "account_id": account,
                "income": money(income),
                "income_count": sum(1 for t in picked if t.direction == "in"),
                "expense": money(expense),
                "expense_count": sum(1 for t in picked if t.direction == "out"),
                "net": money(income - expense),
            }
        )
    return out


def year_report(rows: Sequence[Txn], *, start: date, end: date, period: str) -> dict[str, Any]:
    cur = [t for t in rows if start <= t.day <= end]
    out_rows = [t for t in cur if t.direction == "out"]
    in_rows = [t for t in cur if t.direction == "in"]
    income, expense = _total(in_rows), _total(out_rows)
    months: dict[str, dict[str, Decimal]] = {}
    d = start.replace(day=1)
    while d <= end:
        months[d.strftime("%Y-%m")] = {"income": Decimal("0"), "expense": Decimal("0")}
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    for t in cur:
        months[t.month]["income" if t.direction == "in" else "expense"] += t.amount
    by_month = [
        {"month": m, "income": money(v["income"]), "expense": money(v["expense"])}
        for m, v in months.items()
    ]
    peak = max(months.items(), key=lambda kv: kv[1]["expense"], default=None)
    report: dict[str, Any] = {
        "period": period,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "income": money(income),
        "expense": money(expense),
        "net": money(income - expense),
        "months": by_month,
        "avg_monthly_expense": money(expense / len(months)) if months else "0.00",
        "expense_by_merchant_category": groups(out_rows, "merchant_category"),
        "expense_by_category": groups(out_rows, "category"),
        "top_expenses": [
            txn_view(t) for t in sorted(out_rows, key=lambda t: -t.amount)[:TOP_EXPENSES]
        ],
    }
    if peak is not None:
        report["max_expense_month"] = {"month": peak[0], "expense": money(peak[1]["expense"])}
    return report


# 有的流水类别不细（转账、理财申购也记成 other），按商户品类再排除一次
NON_CONSUMPTION = frozenset({"转账", "理财", "还款", "居住", "收入"})


def _consumption(t: Txn) -> bool:
    return (
        t.direction == "out"
        and t.category == "other"
        and (t.merchant_category or "") not in NON_CONSUMPTION
    )


def _overseas(t: Txn) -> bool:
    return (
        "境外" in t.memo
        or t.merchant_category == "境外"
        or bool(_LATIN_NAME.fullmatch(t.counterparty.strip()))
    )


def find_anomalies(rows: Sequence[Txn], *, start: date, end: date) -> dict[str, Any]:
    """`rows` 要多带 `start` 之前 90 天的数据（大额均值、首次商户都要看历史）。"""
    history = sorted((t for t in rows if _consumption(t)), key=lambda t: t.occurred_at)
    first_day = min((t.day for t in rows), default=start)
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    night_only = 0
    for i, t in enumerate(history):
        new_merchant = t.counterparty not in seen
        seen.add(t.counterparty)
        if not start <= t.day <= end:
            continue
        night = t.hour in NIGHT_HOURS
        reasons: list[str] = []
        if _overseas(t):
            reasons.append("境外商户")
        lookback = t.day - timedelta(days=LOOKBACK_DAYS)
        prior = [x.amount for x in history[:i] if lookback <= x.day < t.day]
        if len(prior) >= MIN_HISTORY:
            mean = _total_amounts(prior) / len(prior)
            if t.amount >= LARGE_FLOOR and t.amount > mean * LARGE_MULTIPLE:
                reasons.append(
                    f"大额：超过此前 {LOOKBACK_DAYS} 天消费均值的 {LARGE_MULTIPLE} 倍"
                    f"（均值 {money(mean)} 元）"
                )
        enough_history = (t.day - first_day).days >= NEW_MERCHANT_HISTORY_DAYS
        if new_merchant and enough_history and (reasons or t.amount >= LARGE_FLOOR):
            reasons.append("首次在该商户消费")
        # 夜间只作辅助信号：真实演示数据里 0~6 点的小额消费有上百笔，单独列出全是噪音
        if reasons:
            night_note = [f"夜间交易（{t.occurred_at[11:16]}）"] if night else []
            items.append({**txn_view(t), "reasons": [*night_note, *reasons]})
        elif night:
            night_only += 1
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "rules": list(ANOMALY_RULES),
        "count": len(items),
        "items": items,
        "night_only_count": night_only,
    }


def _total_amounts(values: Iterable[Decimal]) -> Decimal:
    return sum(values, Decimal("0"))


def anomaly_reasons(t: Txn, earlier: Sequence[Txn]) -> list[str]:
    """一笔消费命中的异常规则（S7 实时提醒用，与 `find_anomalies` 同一口径）。

    `earlier` 是这笔之前的流水（至少带前 90 天）；夜间同样只作辅助信号，单独出现不算异常。
    """
    if not _consumption(t):
        return []
    history = sorted(
        (x for x in earlier if _consumption(x) and x.occurred_at < t.occurred_at and x.id != t.id),
        key=lambda x: x.occurred_at,
    )
    reasons: list[str] = []
    if _overseas(t):
        reasons.append("境外商户")
    lookback = t.day - timedelta(days=LOOKBACK_DAYS)
    prior = [x.amount for x in history if lookback <= x.day < t.day]
    if len(prior) >= MIN_HISTORY:
        mean = _total_amounts(prior) / len(prior)
        if t.amount >= LARGE_FLOOR and t.amount > mean * LARGE_MULTIPLE:
            reasons.append(
                f"大额：超过此前 {LOOKBACK_DAYS} 天消费均值的 {LARGE_MULTIPLE} 倍"
                f"（均值 {money(mean)} 元）"
            )
    first_day = min((x.day for x in earlier), default=t.day)
    enough_history = (t.day - first_day).days >= NEW_MERCHANT_HISTORY_DAYS
    new_merchant = all(x.counterparty != t.counterparty for x in history)
    if new_merchant and enough_history and (reasons or t.amount >= LARGE_FLOOR):
        reasons.append("首次在该商户消费")
    if reasons and t.hour in NIGHT_HOURS:
        reasons.insert(0, f"夜间交易（{t.occurred_at[11:16]}）")
    return reasons

"""订阅识别（`docs/Agent架构设计.md` §7 第 4 步"周期扣款识别"，S7）。

两个来源合在一起：
- 代扣协议 `list_mandates`：银行登记的自动扣款（房租、信用卡还款、会员……），带下次扣款日；
- 流水周期识别：近 6 个月里同一对方**每月一次**、金额相近、日子相近的支出。没有代扣协议的
  订阅（绑卡自动续费）只能从这里发现。

全部是确定性计算，结果交给大模型引用（每月合计已算好，不要自己相加）。房租、信用卡还款这类
必要支出单独标出：取消代扣前要提醒用户另行安排（接口文档 §7.6）。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from aurix_agent.analysis.cache import Txn
from aurix_agent.analysis.reports import merchant_group, money
from aurix_agent.provenance import add_months

LOOKBACK_DAYS = 183  # 近 6 个月
MIN_MONTHS = 3  # 至少在 3 个不同月份出现
AMOUNT_TOLERANCE = Decimal("0.10")  # 金额与中位数相差不超过 10%
DAY_SPREAD = 5  # 每月扣款日的波动不超过 5 天
UPCOMING_DAYS = 7
# 只看这些类别的支出：转账、理财、定期不是订阅
_CANDIDATE_CATEGORIES = frozenset({"autopay", "other"})
ESSENTIAL_GROUPS = frozenset({"居住", "还款"})
ESSENTIAL_WORDS = ("房租", "房东", "还款", "信用卡", "物业", "贷款")
ESSENTIAL_NOTE = "房租、信用卡还款等必要扣款取消后商户无法继续扣款，需要另行安排，不建议随意取消"
CANCELLED_NOTE = "cancelled 里的代扣已经取消，以后不会再扣，不计入每月合计"


def mandate_date(m: Mapping[str, Any]) -> date | None:
    """代扣协议的下次扣款日。接口文档没有写字段名：执行器白名单用 `next_debit_date`，
    假澜台沿用演示数据的 `next_charge_date`，两种都认。"""
    for key in ("next_debit_date", "next_charge_date"):
        raw = m.get(key)
        if isinstance(raw, str):
            try:
                return date.fromisoformat(raw[:10])
            except ValueError:
                return None
    return None


def mandate_group(m: Mapping[str, Any]) -> str:
    """代扣协议的品类：真实澜台是 `merchant_category`（居住 / 还款 / 订阅，联调核实）。"""
    return str(m.get("merchant_category") or m.get("category") or "")


def mandate_amount(m: Mapping[str, Any]) -> Decimal | None:
    try:
        d = Decimal(str(m.get("amount")))
    except InvalidOperation:
        return None
    return d if d.is_finite() and d > 0 else None


def is_essential(name: str, group: str | None) -> bool:
    return (group or "") in ESSENTIAL_GROUPS or any(w in name for w in ESSENTIAL_WORDS)


def _median(values: Sequence[Decimal]) -> Decimal:
    s = sorted(values)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2


def _recurring(rows: Iterable[Txn], start: date) -> dict[str, list[Txn]]:
    """按对方分组，留下"每月一次、金额相近、日子相近"的。"""
    groups: dict[str, list[Txn]] = defaultdict(list)
    for t in rows:
        if t.direction == "out" and t.category in _CANDIDATE_CATEGORIES and t.day >= start:
            groups[t.counterparty.strip()].append(t)
    out: dict[str, list[Txn]] = {}
    for name, txns in groups.items():
        if not name:
            continue
        months = {t.month for t in txns}
        if len(months) < MIN_MONTHS or len(months) != len(txns):
            continue  # 同一个月出现多次的是日常消费（超市、餐饮），不是订阅
        med = _median([t.amount for t in txns])
        if med <= 0 or any(abs(t.amount - med) > med * AMOUNT_TOLERANCE for t in txns):
            continue
        days = [t.day.day for t in txns]
        if max(days) - min(days) > DAY_SPREAD:
            continue
        out[name] = sorted(txns, key=lambda t: t.occurred_at)
    return out


def find_subscriptions(
    rows: Sequence[Txn], mandates: Sequence[Mapping[str, Any]], *, today: date
) -> dict[str, Any]:
    start = today - timedelta(days=LOOKBACK_DAYS)
    recurring = _recurring(rows, start)
    items: list[dict[str, Any]] = []
    matched: set[str] = set()
    # 代扣已取消的商户：流水里过去每月都扣，但以后不会再扣，不能再算进每月合计（真实端到端里
    # 取消澜视频会员后，合计仍把它算进去，回复自相矛盾）
    cancelled = {
        str(m.get("merchant") or "").strip()
        for m in mandates
        if m.get("status", "active") == "cancelled"
    }
    for m in mandates:
        if m.get("status", "active") != "active":
            continue
        name = str(m.get("merchant") or "").strip()
        amount = mandate_amount(m)
        nxt = mandate_date(m)
        hist = recurring.get(name, [])
        if hist:
            matched.add(name)
        group = merchant_group(hist[-1]) if hist else mandate_group(m)
        items.append(
            _item(
                name=name,
                amount=amount if amount is not None else (hist[-1].amount if hist else None),
                group=group,
                source="mandate+history" if hist else "mandate",
                mandate_id=str(m["id"]) if isinstance(m.get("id"), str) else None,
                next_date=nxt,
                hist=hist,
                today=today,
            )
        )
    ended: list[dict[str, Any]] = []
    for name, hist in sorted(recurring.items()):
        if name in matched:
            continue
        last = hist[-1]
        item = _item(
            name=name,
            amount=last.amount,
            group=merchant_group(last),
            source="history",
            mandate_id=None,
            next_date=None if name in cancelled else add_months(last.day, 1),
            hist=hist,
            today=today,
        )
        (ended if name in cancelled else items).append(item)
    items.sort(key=lambda i: (i["next_date"] or "9999", i["name"]))
    counted = [i for i in items if i["amount"]]
    total = sum((Decimal(i["amount"]) for i in counted), Decimal("0"))
    essential = sum((Decimal(i["amount"]) for i in counted if i["essential"]), Decimal("0"))
    return {
        "as_of": today.isoformat(),
        "lookback_from": start.isoformat(),
        "count": len(items),
        "items": items,
        # 各项合计都已算好：回复里分组说小计时直接引用，不要自己相加
        "monthly_total": money(total),
        "monthly_total_essential": money(essential),
        "monthly_total_excluding_essential": money(total - essential),
        "essential_note": ESSENTIAL_NOTE,
        "cancelled": [
            {"name": i["name"], "amount": i["amount"], "last_date": i["last_date"]} for i in ended
        ],
        "cancelled_note": CANCELLED_NOTE,
    }


def _item(
    *,
    name: str,
    amount: Decimal | None,
    group: str,
    source: str,
    mandate_id: str | None,
    next_date: date | None,
    hist: Sequence[Txn],
    today: date,
) -> dict[str, Any]:
    days = (next_date - today).days if next_date is not None else None
    return {
        "name": name,
        "amount": money(amount) if amount is not None else None,
        "cycle": "monthly",
        "category": group or None,
        "source": source,
        "mandate_id": mandate_id,
        "next_date": next_date.isoformat() if next_date else None,
        "due_in_days": days,
        "upcoming": days is not None and 0 <= days <= UPCOMING_DAYS,
        "months_seen": len({t.month for t in hist}),
        "last_date": hist[-1].day.isoformat() if hist else None,
        "essential": is_essential(name, group),
    }

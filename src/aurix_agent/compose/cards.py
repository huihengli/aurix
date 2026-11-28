"""服务卡片：把本轮只读工具的结果原样整理成前端可画的结构（docs/前端UIUX优化方案v2.md §6 P2）。

为什么单独一条通道：账单、余额这类数字如果只放在正文里，要靠大模型转述，再由 grounding 逐个
核对；卡片里的数字直接取自工具结果，不经过大模型，天然与工具结果一致（AGENTS.md §4.6）。

最小披露：每种卡片只取白名单字段，并逐个校验格式（金额、百分比、月份、短标签）；
任何字段不合格就丢掉该字段，整张卡没有核心数字就不出卡。不带流水明细、对方名称、备注——
那些是外部数据，可能夹带注入文本，也可能含号码。账户只给尾号。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from aurix_agent.bank.labels import account_kind_name

_MONEY = re.compile(r"^-?\d{1,12}(\.\d{1,2})?$")
_PERCENT = re.compile(r"^-?\d{1,5}(\.\d)?%$")
_MONTH = re.compile(r"^\d{4}-\d{2}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PERIOD = re.compile(r"^(\d{4}(-\d{2})?|近12个月)$")
_LABEL_MAX = 12
MAX_CATEGORIES = 6
MAX_CARDS = 3


def _money(v: Any) -> str | None:
    return v if isinstance(v, str) and _MONEY.match(v) else None


def _percent(v: Any) -> str | None:
    return v if isinstance(v, str) and _PERCENT.match(v) else None


def _label(v: Any) -> str | None:
    """品类名：澜台固定词表（餐饮 / 交通…）或 Aurix 的类别名，短、无数字。"""
    if not isinstance(v, str) or not v or len(v) > _LABEL_MAX:
        return None
    return None if any(c.isdigit() for c in v) else v


def _tail(v: Any) -> str | None:
    digits = "".join(c for c in str(v or "") if c.isdigit())
    return digits[-4:] if len(digits) >= 4 else None


def _account(card: dict[str, Any], account: Mapping[str, Any] | None) -> None:
    """标出卡片属于哪个账户：尾号与账户名（名称来自 list_accounts，如「活期账户」）。

    一轮里常对每个账户各查一次（"上个月钱都花哪了"会把两个账户都查一遍），不标账户的话
    两张卡看起来一样，去重时还会互相覆盖。
    """
    if account is None:
        return
    if "account_tail" not in card and (tail := _tail(account.get("account_no_masked"))):
        card["account_tail"] = tail
    if (name := _account_name(account)) is not None:
        card["account_name"] = name


def _account_name(account: Mapping[str, Any]) -> str | None:
    """账户名：有 `name` 用 `name`；澜台的账户记录通常只有英文 `type`（demand / savings），
    换成「活期账户」「储蓄账户」（与澜台自己在摘要里的叫法一致）。都按短标签校验。"""
    if (name := _label(account.get("name"))) is not None:
        return name
    return _label(account_kind_name(account.get("type")))


def balance_card(data: Any, account: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """`get_balance` → 余额卡。余额只来自本轮 get_balance（AGENTS.md §4.6）。"""
    if not isinstance(data, Mapping):
        return None
    balance, available = _money(data.get("balance")), _money(data.get("available"))
    if balance is None and available is None:
        return None
    card: dict[str, Any] = {"type": "balance"}
    if tail := _tail(data.get("account_no_masked")):
        card["account_tail"] = tail
    _account(card, account)
    for key in ("balance", "available", "today_transferred_out", "daily_remaining", "daily_limit"):
        if (v := _money(data.get(key))) is not None:
            card[key] = v
    return card


def _categories(groups: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for g in groups if isinstance(groups, list) else []:
        if not isinstance(g, Mapping):
            continue
        label, total = _label(g.get("merchant_category")), _money(g.get("total"))
        if label is None or total is None:
            continue
        item = {"label": label, "total": total}
        if (share := _percent(g.get("share"))) is not None:
            item["share"] = share
        out.append(item)
        if len(out) >= MAX_CATEGORIES:
            break
    return out


def bill_card(data: Any, account: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """`bill_report` → 账单卡（月报或年度 / 近 12 个月）。"""
    if not isinstance(data, Mapping):
        return None
    income, expense = _money(data.get("income")), _money(data.get("expense"))
    period = data.get("period")
    if income is None or expense is None:
        return None
    if not isinstance(period, str) or not _PERIOD.match(period):
        return None
    card: dict[str, Any] = {"type": "bill", "period": period, "income": income, "expense": expense}
    _account(card, account)
    for key in ("from", "to"):
        if isinstance(v := data.get(key), str) and _DATE.match(v):
            card[key] = v
    if (net := _money(data.get("net"))) is not None:
        card["net"] = net
    card["categories"] = _categories(data.get("expense_by_merchant_category"))
    months = []
    raw_months = data.get("months")
    for m in raw_months if isinstance(raw_months, list) else []:
        if not isinstance(m, Mapping):
            continue
        month, m_in, m_out = m.get("month"), _money(m.get("income")), _money(m.get("expense"))
        if m_in is None or m_out is None:
            continue
        if isinstance(month, str) and _MONTH.match(month):
            months.append({"month": month, "income": m_in, "expense": m_out})
    if months:
        card["months"] = months
    prev = data.get("previous_month")
    if isinstance(prev, Mapping) and (p_exp := _money(prev.get("expense"))) is not None:
        p_period = prev.get("period")
        if isinstance(p_period, str) and _MONTH.match(p_period):
            card["previous"] = {"period": p_period, "expense": p_exp}
            if (pct := _percent(prev.get("change_pct"))) is not None:
                card["previous"]["change_pct"] = pct
    # 只认运行时自己写的两种说明，不透传其它文本
    note = data.get("note")
    if isinstance(note, str) and (note.startswith("本月尚未结束") or note.startswith("流水太多")):
        card["partial"] = True
    return card


def savings_card(data: Any, account: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """`savings_list` 的一条计划 → 存钱计划卡：目标、已攒、每期、下一期与截止日。

    数字全部来自本地账本（`savings/model.py` 的 `view()`），不经大模型；用途是用户原话，
    和品类名一样按短标签校验（可能被丢掉，但金额照常显示）。
    """
    if not isinstance(data, Mapping):
        return None
    target, saved = _money(data.get("target")), _money(data.get("saved"))
    if target is None or saved is None:
        return None
    card: dict[str, Any] = {"type": "savings", "target": target, "saved": saved}
    if (purpose := _label(data.get("purpose"))) is not None:
        card["purpose"] = purpose
    if (per := _money(data.get("per_amount"))) is not None:
        card["per_amount"] = per
    # `savings_list` 的视图里叫 next_due_date；卡片对外统一叫 next_date
    for key, raw in (
        ("next_date", data.get("next_due_date") or data.get("next_date")),
        ("deadline", data.get("deadline")),
    ):
        if isinstance(raw, str) and _DATE.match(raw):
            card[key] = raw
    for key, low, high in (("installments", 1, 366), ("cadence_days", 1, 30)):
        v = data.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and low <= v <= high:
            card[key] = v
    status = data.get("status")
    if status in _SAVINGS_STATUS:
        card["status"] = status
    _account(card, account)
    return card


_SAVINGS_STATUS = frozenset({"active", "at_risk", "completed", "expired", "cancelled"})

_BUILDERS = {
    "get_balance": balance_card,
    "bill_report": bill_card,
    "savings_list": savings_card,
}


def card_from_tool(
    tool: str, data: Any, account: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    builder = _BUILDERS.get(tool)
    return builder(data, account) if builder is not None else None


def card_key(card: Mapping[str, Any]) -> str:
    """同一轮里同一账户的余额、同一账户同一期间的账单只留最后一张（不同账户各留各的）。

    存钱计划按"账户 + 截止日 + 用途"区分：同一账户可以同时有几个计划（比如攒手机与攒学费）。
    """
    tail = card.get("account_tail", "")
    if card.get("type") == "balance":
        return f"balance:{tail}"
    if card.get("type") == "savings":
        return f"savings:{tail}:{card.get('deadline', '')}:{card.get('purpose', '')}"
    return f"bill:{tail}:{card.get('period', '')}:{card.get('from', '')}"


class TurnCards:
    """一轮里收集到的卡片（按 card_key 去重，最多 MAX_CARDS 张，后到的覆盖先到的）。"""

    def __init__(self) -> None:
        self._cards: dict[str, dict[str, Any]] = {}

    def clear(self) -> None:
        self._cards.clear()

    def add(self, tool: str, data: Any, account: Mapping[str, Any] | None = None) -> None:
        card = card_from_tool(tool, data, account)
        if card is None:
            return
        key = card_key(card)
        self._cards.pop(key, None)
        self._cards[key] = card
        while len(self._cards) > MAX_CARDS:
            self._cards.pop(next(iter(self._cards)))

    def snapshot(self) -> list[dict[str, Any]]:
        return [dict(c) for c in self._cards.values()]

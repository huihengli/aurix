"""流水本地缓存（`docs/Agent架构设计.md` §7 第 1 步）。

分析工具要的是整段时间的全部流水，而大模型直接调 `list_transactions` 一页最多 100 条、网关还会裁到
20 条。这里由确定性代码按游标把一段时间的流水拉全，规范化成 `Txn`，供内置报告与 SQL 沙箱使用。

- 只缓存一轮：每轮开始清空，本轮办理的转账、支付也不会被旧数据挡住；同一轮里多次分析只拉一次。
- 只存分析需要的字段，不含余额；备注、对方名称是银行数据，输出给大模型前同样要过号码替换。
- 最多拉 `MAX_PAGES` 页，超过就标记截断，报告里如实说明。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

PAGE_SIZE = 100
MAX_PAGES = 30
MAX_SPAN_DAYS = 430  # 14 个月多一点

Fetch = Callable[[dict[str, Any]], Awaitable[Any]]


class AnalysisError(Exception):
    """分析工具的参数或数据问题；`code` 原样交还大模型。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class Txn:
    id: str
    account_id: str
    occurred_at: str  # 澜台返回的原样时间（带银行时区偏移）
    day: date  # 银行本地日期
    hour: int  # 银行本地小时
    direction: str  # in / out
    category: str
    merchant_category: str | None
    counterparty: str
    memo: str
    amount: Decimal

    @property
    def month(self) -> str:
        return self.day.strftime("%Y-%m")


def parse_txn(raw: Mapping[str, Any]) -> Txn | None:
    """规范化一条流水；缺关键字段或金额不合法的跳过（不猜）。"""
    try:
        at = str(raw["occurred_at"])
        amount = Decimal(str(raw["amount"]))
        day = date.fromisoformat(at[:10])
        hour = int(at[11:13]) if len(at) >= 13 and at[11:13].isdigit() else 0
    except (KeyError, ValueError, InvalidOperation):
        return None
    if not amount.is_finite() or raw.get("direction") not in ("in", "out"):
        return None
    mc = raw.get("merchant_category")
    return Txn(
        id=str(raw.get("id") or ""),
        account_id=str(raw.get("account_id") or ""),
        occurred_at=at,
        day=day,
        hour=hour,
        direction=str(raw["direction"]),
        category=str(raw.get("category") or "other"),
        merchant_category=mc if isinstance(mc, str) and mc else None,
        counterparty=str(raw.get("counterparty") or ""),
        memo=str(raw.get("memo") or ""),
        amount=amount,
    )


@dataclass
class Window:
    rows: list[Txn]
    truncated: bool


@dataclass
class TxnCache:
    """按账户缓存一段时间的流水；`clear()` 在每轮开始调用。"""

    _store: dict[str, tuple[date, date, Window]] = field(default_factory=dict)
    fetches: int = 0  # 拉取页数（测试与审计用）

    def clear(self) -> None:
        self._store.clear()

    async def window(self, account_id: str, start: date, end: date, fetch: Fetch) -> Window:
        if start > end:
            raise AnalysisError("DATE_RANGE_INVALID", "起始日期晚于截止日期")
        if (end - start).days > MAX_SPAN_DAYS:
            raise AnalysisError("DATE_RANGE_TOO_LONG", "一次最多分析 14 个月的流水")
        hit = self._store.get(account_id)
        if hit is not None and hit[0] <= start and end <= hit[1]:
            w = hit[2]
            return Window([t for t in w.rows if start <= t.day <= end], w.truncated)
        w = await self._load(account_id, start, end, fetch)
        self._store[account_id] = (start, end, w)
        return w

    async def _load(self, account_id: str, start: date, end: date, fetch: Fetch) -> Window:
        rows: list[Txn] = []
        cursor: int | None = 0
        pages = 0
        while cursor is not None and pages < MAX_PAGES:
            args: dict[str, Any] = {
                "account_id": account_id,
                "from": start.isoformat(),
                "to": end.isoformat(),
                "limit": PAGE_SIZE,
            }
            if cursor:
                args["cursor"] = cursor
            data = await fetch(args)
            pages += 1
            self.fetches += 1
            items = data.get("items") if isinstance(data, Mapping) else None
            for raw in items if isinstance(items, list) else []:
                if isinstance(raw, Mapping) and (t := parse_txn(raw)) is not None:
                    rows.append(t)
            nxt = data.get("next_cursor") if isinstance(data, Mapping) else None
            cursor = nxt if isinstance(nxt, int) and not isinstance(nxt, bool) else None
        # 去重（翻页期间有新流水时同一条可能出现两次），按时间正序
        unique = {t.id or f"{t.occurred_at}|{t.amount}|{t.counterparty}": t for t in rows}
        ordered = sorted(unique.values(), key=lambda t: t.occurred_at)
        return Window(ordered, truncated=cursor is not None)

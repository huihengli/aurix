"""预算日历的 HTTP 视图：把 `Snapshot` 摊成页面要的 30 天 JSON。

数据装配在 `budget/snapshot.py`，逐日推算在 `budget/projection.py`——对话里的"某个日子能不能
攒出这笔钱"与这里用同一份数据、同一套口径（`docs/实施计划.md` S12）。

`bills`（预计支出）与 `incomes`（预计入账）是两类东西：后者只作展示口径，不进 `spendable`
（`docs/前端设计.md` 预算日历）。
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from typing import Any

from aurix_agent.budget.projection import ZERO, Flow
from aurix_agent.budget.snapshot import load_snapshot
from aurix_agent.triggers.engine import TriggerEngine

WINDOW_DAYS = 30


async def cash_calendar(engine: TriggerEngine) -> dict[str, Any]:
    await engine.ensure_clock()
    today = engine.clock.now().date()
    snapshot = await load_snapshot(
        engine.read_bank,
        today=today,
        user_id=engine.user_id,
        triggers=engine.triggers,
        ledger=engine.ledger,
    )
    end = today + timedelta(days=WINDOW_DAYS)
    window = [flow for flow in snapshot.flows if today <= flow.date < end]
    bills = [_bill(flow) for flow in window if flow.direction == "out"]
    incomes = [_income(flow) for flow in window if flow.direction == "in"]
    reminder_sources = engine.triggers.calendar_reminder_sources(engine.user_id)
    for bill in bills:
        reminder_key = sha256(f"{bill['source']}:{bill['id']}:{bill['date']}".encode()).hexdigest()[
            :16
        ]
        bill["reminderKey"] = reminder_key
        bill["reminderSet"] = f"calendar:{reminder_key}" in reminder_sources
    return {
        "today": today.isoformat(),
        "accounts": [
            {
                "id": account_id,
                "name": snapshot.account_labels.get(account_id, account_id),
                "available": format(available.normalize(), "f"),
                # 无 fund_from 的未终态扣款（已 prepare、等用户在确认框里处理）：占用可支配，
                # 但钱还没出去，银行余额里不减它（§17.3 的 Aurix 可用口径）
                "pending": format(snapshot.pending.get(account_id, ZERO).normalize(), "f"),
            }
            for account_id, available in snapshot.accounts.items()
        ],
        "bills": bills,
        "incomes": incomes,
        "reservations": [
            {
                "id": hold.id,
                "account": hold.account_id,
                "name": hold.name,
                "amount": _amount_text(hold.amount, fixed=True),
                "until": hold.until.isoformat() if hold.until else None,
            }
            for hold in snapshot.holds
        ],
        "mandateSummary": {
            "received": snapshot.mandate_received,
            "unusable": snapshot.mandate_unusable,
        },
    }


def _bill(flow: Flow) -> dict[str, Any]:
    bill: dict[str, Any] = {
        "id": flow.id,
        "account": flow.account_id,
        "date": flow.date.isoformat(),
        "amount": _amount_text(flow.amount, fixed=flow.remind_only),
        "name": flow.name,
        "source": flow.source,
    }
    if flow.remind_only:
        # 定时提醒到点只提醒，钱不会自己转出去：它不是预留，也没有扣过款。
        # 释放预留不会取消这条提醒，日历上也必须让用户一眼看出这一点。
        bill["remindOnly"] = True
    else:
        bill["projected"] = flow.projected
    return bill


def _income(flow: Flow) -> dict[str, Any]:
    return {
        "id": flow.id,
        "account": flow.account_id,
        "date": flow.date.isoformat(),
        "amount": _amount_text(flow.amount, fixed=True),
        "name": flow.name,
        "source": flow.source,
        "projected": flow.projected,
    }


def _amount_text(amount: Decimal, *, fixed: bool) -> str:
    """金额字符串。代扣沿用银行原值写法（`8000`、`68.5`），本地提醒 / 固定收入 / 预留是两位小数。

    两者前端都按同一套 `cents()` 解析；保留两种写法只是为了不改变既有的日历返回。
    """
    return f"{amount:.2f}" if fixed else format(amount.normalize(), "f")

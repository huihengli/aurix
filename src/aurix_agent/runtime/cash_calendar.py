"""从当前授权读取预算日历所需的最小数据。

`bills`（银行代扣、Aurix 定时转账提醒）与 `incomes`（每月固定收入）是两类东西：前者是预计支出，
后者是**预计入账**，只用于展示，不参与可用余额、预留与可支配的推算（`docs/前端设计.md` 预算日历）。
"""

from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any

from aurix_agent.analysis.subscriptions import mandate_amount, mandate_date
from aurix_agent.provenance import add_months
from aurix_agent.triggers.engine import TriggerEngine, safe_name


async def cash_calendar(engine: TriggerEngine) -> dict[str, Any]:
    await engine.ensure_clock()
    today = engine.clock.now().date()
    end = today + timedelta(days=30)
    accounts = await engine.read_bank("list_accounts", {})
    mandates = await engine.read_bank("list_mandates", {"status": "active"})
    bills: list[dict[str, Any]] = []
    items = mandates.get("items")
    received = len(items) if isinstance(items, list) else None
    unusable = 0
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
            unusable += 1
            continue
        day, amount = mandate_date(item), mandate_amount(item)
        if item.get("status", "active") != "active":
            continue
        if day is None or amount is None:
            unusable += 1
            continue
        monthly = item.get("cycle") == "monthly"
        projected = day < today and monthly
        if projected:
            offset = (today.year - day.year) * 12 + today.month - day.month
            occurrence = add_months(day, offset)
            day = occurrence if occurrence >= today else add_months(day, offset + 1)
        if today <= day < end:
            bills.append(
                {
                    "id": item["id"],
                    "account": str(item.get("account_id") or ""),
                    "date": day.isoformat(),
                    "amount": format(amount.normalize(), "f"),
                    "name": safe_name(item.get("merchant")),
                    "source": "澜台代扣",
                    "projected": projected,
                }
            )
    for schedule in engine.triggers.schedules(engine.user_id):
        if schedule.kind == "transfer" and today <= schedule.next_date < end:
            bills.append(
                {
                    "id": schedule.id,
                    "account": schedule.account_id or "",
                    "date": schedule.next_date.isoformat(),
                    "amount": schedule.amount or "0",
                    "name": schedule.note or "定时转账",
                    "source": "Aurix 定时转账提醒",
                    # 定时提醒到点只提醒，钱不会自己转出去：它不是预留，也没有扣过款。
                    # 释放预留不会取消这条提醒，日历上也必须让用户一眼看出这一点。
                    "remindOnly": True,
                }
            )

    # 每月固定收入（工资、收租）：只作"预计入账"展示，**不**进入 bills，也不参与下面任何
    # 可用余额 / 预留 / 可支配的推算——否则没到账的钱会被当成能花。前端同理（`spendable` 不含它）。
    incomes: list[dict[str, Any]] = []
    for schedule in engine.triggers.incomes(engine.user_id):
        if schedule.amount is None or schedule.day_of_month is None:
            continue
        day = schedule.next_date
        projected = False
        if day < today:
            # 调度器还没扫过（离线过一段时间）：按月推算下一次入账，与代扣的推算同一口径
            offset = (today.year - day.year) * 12 + today.month - day.month
            occurrence = add_months(day, offset)
            day = occurrence if occurrence >= today else add_months(day, offset + 1)
            projected = True
        if today <= day < end:
            incomes.append(
                {
                    "id": schedule.id,
                    "account": schedule.account_id or "",
                    "date": day.isoformat(),
                    "amount": schedule.amount,
                    "name": safe_name(schedule.note),
                    "source": "Aurix 固定收入",
                    "projected": projected,
                }
            )

    balances = []
    for index, account in enumerate(accounts.get("items", []), start=1):
        if not isinstance(account, Mapping) or not isinstance(account.get("id"), str):
            continue
        account_id = account["id"]
        balance = await engine.read_bank("get_balance", {"account_id": account_id})
        try:
            available = Decimal(str(balance.get("available")))
        except InvalidOperation:
            continue
        if available.is_finite():
            balances.append(
                {
                    "id": account_id,
                    "name": account.get("account_no_masked") or f"账户 {index}",
                    "available": format(available.normalize(), "f"),
                }
            )
    # 有效预留照常列出；今天到期释放的那笔即使已经被调度器关闭也要带上——
    # 否则日历上"到期当天释放"这件事会在引擎扫过之后就消失。
    reservations = [
        {
            "id": entry.id,
            "account": entry.account_id,
            "name": safe_name(entry.purpose),
            "amount": f"{entry.remaining:.2f}",
            "until": entry.until.isoformat() if entry.until else None,
        }
        for entry in engine.ledger.find(user_id=engine.user_id, active_only=False)
        if entry.remaining > 0
        and (
            (entry.is_active and (entry.until is None or entry.until >= today))
            # 到期释放日当天：调度器已经关闭了这笔预留，也要让日历显示这一次释放
            or (
                entry.until == today
                and entry.closed_at is not None
                and entry.closed_at.date() == today
            )
        )
    ]
    reminder_sources = engine.triggers.calendar_reminder_sources(engine.user_id)
    for bill in bills:
        key = f"{bill['source']}:{bill['id']}:{bill['date']}"
        reminder_key = sha256(key.encode()).hexdigest()[:16]
        bill["reminderKey"] = reminder_key
        bill["reminderSet"] = f"calendar:{reminder_key}" in reminder_sources
    return {
        "today": today.isoformat(),
        "accounts": balances,
        "bills": bills,
        "incomes": incomes,
        "reservations": reservations,
        "mandateSummary": {"received": received, "unusable": unusable},
    }

"""把银行与本地数据装成预算日历所需的 `Snapshot`（页面与对话共用这一处装配）。

只有这里知道"日历上的预计收支从哪来"：银行代扣（`list_mandates`）、Aurix 定时转账提醒与
每月固定收入（`triggers`）、资金预留账本、自动存钱计划的期次、各账户可用余额。
`runtime/cash_calendar.py` 与 `budget/tools.py` 都从这里取，口径因此只有一份
（`docs/实施计划.md` S12.1、`docs/自动存钱设计.md` §3.2）。

代扣与固定收入的"下次发生日"可能已经过去（离线一段时间、或银行数据本身滞后）：按月周期推算
到不早于今天，与日历页原来的算法一致，并标 `projected=True` 让界面注明"按月推算"。

自动存钱的每一期都装成一个 `Held`（`since` = 该期日期、`until` = 计划截止日）：它只减可支配、
不减银行余额，且只在 `[该期, 截止日)` 里占用。**不重复计**因此天然成立——每期占用自己那一段，
截止日当天整体释放。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from aurix_agent.analysis.subscriptions import mandate_amount, mandate_date
from aurix_agent.budget.projection import ZERO, Flow, Held, Snapshot
from aurix_agent.provenance import add_months
from aurix_agent.reserve import ReservationLedger
from aurix_agent.savings import InstallmentStatus, SavingsStore
from aurix_agent.savings.model import OCCUPYING
from aurix_agent.triggers.store import TriggerStore, safe_name

# 只读查询：运行时的 `TriggerEngine.read_bank`（列表已包成 `{"items": …}`）与网关的 `internal`
# （原样返回，可能是 list）都满足这个签名
ReadFn = Callable[[str, dict[str, Any]], Awaitable[Any]]


def next_on_or_after(day: date, today: date) -> date:
    """代扣 / 固定收入的下次发生日：银行或本地记的日子已过去时，按月推算到不早于今天。

    月末的日子按目标月最后一天对齐（`add_months` 的口径）。推算不出（数据坏）时原样返回。
    """
    if day >= today:
        return day
    offset = (today.year - day.year) * 12 + today.month - day.month
    occurrence = add_months(day, offset)
    return occurrence if occurrence >= today else add_months(day, offset + 1)


async def load_snapshot(
    read: ReadFn,
    *,
    today: date,
    user_id: str,
    triggers: TriggerStore,
    ledger: ReservationLedger,
    savings: SavingsStore | None = None,
) -> Snapshot:
    """读一次澜台与本地数据，装成推算用的 `Snapshot`。只调只读接口。"""
    accounts_data = await read("list_accounts", {})
    available: dict[str, Decimal] = {}
    labels: dict[str, str] = {}
    pending: dict[str, Decimal] = {}
    for index, account in enumerate(_items(accounts_data), start=1):
        if not isinstance(account, Mapping):
            continue
        account_id = account.get("id")
        if not isinstance(account_id, str):
            continue
        balance = await read("get_balance", {"account_id": account_id})
        value = _decimal(balance.get("available") if isinstance(balance, Mapping) else None)
        if value is None:  # 账户在列表里但读不到可用余额：不参与预测
            continue
        available[account_id] = value
        labels[account_id] = str(account.get("account_no_masked") or f"账户 {index}")
        pending[account_id] = ledger.unreserved_in_flight(account_id)

    flows: list[Flow] = []
    mandates = await read("list_mandates", {"status": "active"})
    raw_items = mandates.get("items") if isinstance(mandates, Mapping) else mandates
    received = len(raw_items) if isinstance(raw_items, list) else None
    unusable = 0
    for item in _items(mandates):
        mandate_id = item.get("id") if isinstance(item, Mapping) else None
        if not isinstance(item, Mapping) or not isinstance(mandate_id, str):
            unusable += 1
            continue
        if item.get("status", "active") != "active":
            continue
        day, amount = mandate_date(item), mandate_amount(item)
        if day is None or amount is None:
            unusable += 1
            continue
        monthly = item.get("cycle") == "monthly"
        projected = day < today and monthly
        if projected:
            day = next_on_or_after(day, today)
        flows.append(
            Flow(
                id=mandate_id,
                date=day,
                amount=amount,
                account_id=str(item.get("account_id") or ""),
                name=safe_name(item.get("merchant")),
                source="澜台代扣",
                direction="out",
                monthly=monthly,
                projected=projected,
            )
        )

    for schedule in triggers.schedules(user_id):
        # 一次性提醒的日子已经过了就不再计入未来：它到点已经提醒过了
        if schedule.kind != "transfer" or schedule.next_date < today:
            continue
        flows.append(
            Flow(
                id=schedule.id,
                date=schedule.next_date,
                amount=_decimal(schedule.amount) or ZERO,
                account_id=schedule.account_id or "",
                name=schedule.note or "定时转账",
                source="Aurix 定时转账提醒",
                direction="out",
                remind_only=True,
            )
        )

    for schedule in triggers.incomes(user_id):
        if schedule.amount is None or schedule.day_of_month is None:
            continue
        day = schedule.next_date
        projected = day < today
        if projected:
            day = next_on_or_after(day, today)
        flows.append(
            Flow(
                id=schedule.id,
                date=day,
                amount=_decimal(schedule.amount) or ZERO,
                account_id=schedule.account_id or "",
                name=safe_name(schedule.note),
                source="Aurix 固定收入",
                direction="in",
                monthly=True,
                projected=projected,
            )
        )

    holds: list[Held] = []
    # 有效预留照常列出；今天到期释放的那笔即使已经被调度器关闭也要带上——
    # 否则日历上"到期当天释放"这件事会在引擎扫过之后就消失。
    for entry in ledger.find(user_id=user_id, active_only=False):
        if entry.remaining <= 0:
            continue
        active = entry.is_active and (entry.until is None or entry.until >= today)
        closing_today = (
            entry.until == today and entry.closed_at is not None and entry.closed_at.date() == today
        )
        if not (active or closing_today):
            continue
        holds.append(
            Held(
                id=entry.id,
                account_id=entry.account_id,
                name=safe_name(entry.purpose),
                amount=entry.remaining,
                until=entry.until,
            )
        )

    # 自动存钱的期次：每期一段 [due_date, deadline)，只减可支配、不减银行余额。
    # 没存上的期次（missed）不再计入——那笔钱已经不属于这个计划。
    if savings is not None:
        for plan in savings.find(user_id=user_id, states=tuple(OCCUPYING)):
            if plan.deadline <= today:
                continue  # 今天到期释放：占用当天起失效，日历上不再显示
            for item in plan.installments:
                if item.status is InstallmentStatus.MISSED:
                    continue
                holds.append(
                    Held(
                        id=f"{plan.id}#{item.seq}",
                        account_id=plan.account_id,
                        name=safe_name(plan.purpose),
                        amount=item.amount,
                        until=plan.deadline,
                        since=item.due_date,
                    )
                )

    return Snapshot(
        today=today,
        accounts=available,
        account_labels=labels,
        flows=tuple(flows),
        holds=tuple(holds),
        pending=pending,
        mandate_received=received,
        mandate_unusable=unusable,
    )


def _items(data: Any) -> list[Any]:
    """列表型返回的条目：`internal` 原样返回 list，`read_bank` 包成 `{"items": …}`。

    坏数据原样留着，由调用方决定算不算"用不了"。
    """
    if isinstance(data, list):
        return data
    if isinstance(data, Mapping):
        items = data.get("items")
        return items if isinstance(items, list) else []
    return []


def _decimal(value: Any) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None

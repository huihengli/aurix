"""预算日历的只读工具 `budget_goal_check`（绿色，大模型可直接调用，不进计划）。

用户说"12 月 20 号想买台 6000 的手机，到那时能攒出吗"时，大模型只能调它：`verdict`、差额、
那天最多能拿出多少都由 `budget/projection.py` 算出（`docs/实施计划.md` S12.2）。它自己不
加减，回复里的数字因此都有出处。

参数来源照旧（`docs/Agent详细设计.md` §1.6）：

- `amount` 必须来自用户原话或 `calc`，不能拿工具返回里的余额当目标金额；
- `date` 必须是用户原话里说过的日子（`month_day_mentioned` / `day_mentioned`）；
- `account_id` 必须是本会话 `list_accounts` 见过的账户（网关先校验）；只算一个账户，
  没有跨账户调拨。

任何一项不满足就报错让大模型回来问用户——不猜、不纠正、不补全。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from aurix_agent.budget.projection import (
    MAX_HORIZON_DAYS,
    ZERO,
    Day,
    Flow,
    Goal,
    Snapshot,
    assess,
    money,
)
from aurix_agent.budget.snapshot import ReadFn, load_snapshot
from aurix_agent.llm import ToolSpec
from aurix_agent.plan.local_rules import day_mentioned, month_day_mentioned
from aurix_agent.provenance.amounts import AmountProvenanceError, AmountSources
from aurix_agent.reserve import ReservationLedger
from aurix_agent.savings import SavingsStore
from aurix_agent.triggers.store import TriggerStore

BUDGET_TOOLS = ("budget_goal_check",)
# 给大模型的流水条数上限：整月的代扣重复展开后可能几十条，够它解释就够了
MAX_ITEMS = 30

_MONEY_PATTERN = r"^\d{1,12}(\.\d{1,2})?$"
_AMOUNT_SCHEMA: dict[str, Any] = {
    "type": ["string", "null"],
    "pattern": _MONEY_PATTERN,
    "description": "目标金额（用户原话里的数，或 calc 的结果）；只问日期时可为 null",
}
_DATE_SCHEMA: dict[str, Any] = {
    "type": ["string", "null"],
    "description": "目标日期 YYYY-MM-DD（银行日期，用户原话里说过的日子）；只问金额时可为 null",
}

BUDGET_SPECS: Mapping[str, ToolSpec] = {
    "budget_goal_check": ToolSpec(
        name="budget_goal_check",
        description=(
            "[只读] 攒钱测算：按预算日历里的预计收支（银行代扣、Aurix 定时转账提醒、资金预留、"
            "每月固定收入、自动存钱的逐期占用）逐日推算到目标日，回答这笔钱到时能不能攒出。"
            "给了金额与日期 → 那天够不够；只给金额 → 最早哪天够；只给日期 → 那天最多能拿出多少。"
            "verdict 是系统算好的结论（ok / ok_with_income / short），照它回答、不要自己加减："
            "ok_with_income 表示只有预计入账（未到账）按时到账才够，必须说明这一点；short 要说清"
            "差多少、那天最多能拿出多少（max_affordable）。三个占用数要分开说："
            "reserved_now 是你的资金预留，savings_held_now 是自动存钱正在占着的额度，"
            "savings_today 是今天新存的一期——后两者不是花掉的钱、也不是预留，到期会释放。"
            "这是按当前安排的推算，不能保证一定攒到。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "account_id": {
                    "type": "string",
                    "description": "付款账户 ID，必须来自本会话的查询结果（如 list_accounts）",
                },
                "amount": _AMOUNT_SCHEMA,
                "date": _DATE_SCHEMA,
            },
            "required": ["account_id", "amount", "date"],
            "additionalProperties": False,
        },
    )
}


class BudgetToolError(Exception):
    """参数来源校验或日期范围不合法：错误码与 `error_content` 的约定一致。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


async def run_budget_tool(
    name: str,
    args: Mapping[str, Any],
    *,
    read: ReadFn,
    today: date,
    user_id: str,
    triggers: TriggerStore | None,
    ledger: ReservationLedger,
    texts: Sequence[str],
    amounts: AmountSources,
    savings: SavingsStore | None = None,
) -> dict[str, Any]:
    """算完一次攒钱测算。参数不合法时抛 `BudgetToolError`（由网关转成 `tool_error`）。"""
    if name not in BUDGET_TOOLS:
        raise BudgetToolError("TOOL_UNKNOWN", f"不是预算工具：{name}")
    if triggers is None:
        raise BudgetToolError("TOOL_UNAVAILABLE", "预算日历还没准备好（提醒存储未初始化）")
    account = args.get("account_id")
    if not isinstance(account, str) or not account:
        raise BudgetToolError("ARG_MISSING", "需要付款账户 account_id（用户没说时先问用户）")
    if account == "all":
        raise BudgetToolError(
            "ARG_INVALID", "攒钱测算只算一个账户：请按用户说的账户分别测算，或问用户从哪个账户出"
        )
    amount = _target_amount(args.get("amount"), amounts)
    on = _target_date(args.get("date"), today, texts)
    if amount is None and on is None:
        raise BudgetToolError("ARG_MISSING", "需要目标金额或目标日期中的至少一个")

    snapshot = await load_snapshot(
        read,
        today=today,
        user_id=user_id,
        triggers=triggers,
        ledger=ledger,
        savings=savings,
    )
    if account not in snapshot.accounts:
        raise BudgetToolError(
            "ID_UNKNOWN", "account_id 必须是本会话查询结果里的账户（如 list_accounts）"
        )
    goal = assess(snapshot, account, amount=amount, on=on)
    return _view(snapshot, goal, account)


def _target_amount(raw: Any, amounts: AmountSources) -> Decimal | None:
    if raw is None:
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation as e:
        raise BudgetToolError("AMOUNT_INVALID", "目标金额格式不合法") from e
    if not value.is_finite() or value <= 0:
        raise BudgetToolError("AMOUNT_INVALID", "目标金额必须大于 0")
    try:
        amounts.check(str(raw))
    except AmountProvenanceError as e:
        raise BudgetToolError(e.code, "目标金额必须来自用户原话或 calc 结果，请向用户确认") from e
    return value


def _target_date(raw: Any, today: date, texts: Sequence[str]) -> date | None:
    if raw is None:
        return None
    try:
        on = date.fromisoformat(str(raw)[:10])
    except ValueError as e:
        raise BudgetToolError("DATE_INVALID", "目标日期必须是 YYYY-MM-DD") from e
    if on < today:
        raise BudgetToolError("DATE_INVALID", "目标日期已经过去了，请向用户确认是哪一天")
    if (on - today).days > MAX_HORIZON_DAYS:
        raise BudgetToolError("DATE_INVALID", f"只能推算未来 {MAX_HORIZON_DAYS} 天以内的日子")
    if not (month_day_mentioned(on.month, on.day, texts) or day_mentioned(on.day, texts)):
        raise BudgetToolError(
            "DATE_UNSOURCED", "目标日期必须是用户原话里说过的日子，请先向用户确认哪天"
        )
    return on


def _view(snapshot: Snapshot, goal: Goal, account: str) -> dict[str, Any]:
    """交给大模型的视图：数字全部由确定性代码算出，`from` / `to` / `account_id` 供溯源核对维度。"""
    first = goal.days[0]
    bills = [flow for day in goal.days for flow in day.outflows]
    incomes = [flow for day in goal.days for flow in day.inflows]
    unmapped = [flow for day in goal.days for flow in day.unmapped_outflows]
    # 自动存钱：窗口内新占用的期次合计（自己的钱挪进信封，不是花掉，所以不在 bills 里）
    savings_days = [day for day in goal.days if day.savings > ZERO]
    savings_total = sum((day.savings for day in savings_days), Decimal("0.00"))
    data: dict[str, Any] = {
        "account_id": account,
        "account": snapshot.account_labels.get(account, account),
        "today": goal.today.isoformat(),
        "from": goal.today.isoformat(),
        "to": goal.target.isoformat(),
        "target_date": goal.target.isoformat(),
        "verdict": goal.verdict,
        "amount_target": _money(goal.amount),
        "max_affordable": money(goal.max_affordable),
        "available_on_target": money(goal.available_on_target),
        "available_on_target_with_income": money(goal.available_on_target_with_income),
        "shortfall": money(goal.shortfall),
        "shortfall_with_income": money(goal.shortfall_with_income),
        "min_available": money(goal.min_available),
        "min_available_date": goal.min_available_date.isoformat(),
        "min_available_with_income": money(goal.min_available_with_income),
        "min_available_with_income_date": goal.min_available_with_income_date.isoformat(),
        "earliest_date": goal.earliest_date.isoformat() if goal.earliest_date else None,
        "checked_days": len(goal.days),
        "horizon_days": (goal.target - goal.today).days,
        "balance_today": money(snapshot.accounts[account]),
        # 三个数分开给，别让回复把"存钱占用"说成"预留"（`docs/自动存钱设计.md` §3.4）：
        # 今天仍占着的资金预留 / 今天仍占着的自动存钱 / 今天新开始占用的存钱
        "reserved_now": money(first.reserved),
        "savings_held_now": money(first.savings_held),
        "savings_today": money(first.savings),
        "savings_in_window": money(savings_total),
        "savings_days": len(savings_days),
        "pending_debits": money(first.pending),
        "total_out": money(sum((day.outgoing for day in goal.days), Decimal("0.00"))),
        "total_in": money(sum((day.income for day in goal.days), Decimal("0.00"))),
        "unmapped_out": money(sum((flow.amount for flow in unmapped), Decimal("0.00"))),
        "unmapped_count": len(unmapped),
        "needs_income": [_flow(f) for f in goal.needs_income[:MAX_ITEMS]],
        "bills": [_flow(f) for f in bills[:MAX_ITEMS]],
        "incomes": [_flow(f) for f in incomes[:MAX_ITEMS]],
        "bills_total": len(bills),
        "notes": _notes(
            goal,
            bills,
            incomes,
            unmapped,
            savings_days,
            savings_total,
            savings_held=first.savings_held,
        ),
    }
    return data


def _flow(flow: Flow) -> dict[str, Any]:
    item: dict[str, Any] = {
        "date": flow.date.isoformat(),
        "name": flow.name,
        "amount": money(flow.amount),
        "source": flow.source,
        "direction": flow.direction,
        "account_id": flow.account_id or None,
        "monthly": flow.monthly,
    }
    if flow.projected:
        item["projected"] = True
    if flow.remind_only:
        # 定时转账提醒不是预留，也没有扣过款：到点只提醒，确认后才转出
        item["remind_only"] = True
    return item


def _notes(
    goal: Goal,
    bills: list[Flow],
    incomes: list[Flow],
    unmapped: list[Flow],
    savings_days: list[Day] | None = None,
    savings_total: Decimal = Decimal("0.00"),
    *,
    savings_held: Decimal = Decimal("0.00"),
) -> list[str]:
    """固定口径说明：由确定性代码给出，回复里可以直接引用，不必自己组织。"""
    notes = ["这是按当前安排（代扣、预留、已登记的固定收入、自动存钱）推算的结果，不是承诺"]
    if goal.verdict == "ok_with_income":
        notes.append("只有预计入账按时到账才够；没到账的钱不能当成已经有的钱")
    if goal.verdict == "short":
        notes.append("按当前安排不够，可以少花一点、换个日子，或先攒一段时间")
    if goal.min_available < 0:
        notes.append(
            f"{goal.min_available_date.isoformat()} 的可支配会变成负数，"
            "即使不动目标这笔钱也需要先补上"
        )
    if incomes:
        notes.append("预计入账尚未到账，是否到账以流水为准")
    if any(flow.remind_only for flow in bills):
        notes.append("定时转账提醒到点只会提醒，确认后才会转出")
    if savings_held > ZERO:
        notes.append(
            f"今天的可支配里还扣着自动存钱占用 {money(savings_held)} 元"
            "（reserved_now 是资金预留，savings_held_now 是自动存钱，两者别混着说）"
        )
    if savings_days:
        total = money(savings_total)
        notes.append(
            f"其中 {len(savings_days)} 天有你在 Aurix 的自动存钱（合计 {total} 元）："
            "那是你自己的钱挪进存钱计划，不是花掉，到期会释放回可用余额；"
            "钱不在银行被冻结，刷卡与代扣仍可能用到它"
        )
    if unmapped:
        notes.append(f"有 {len(unmapped)} 笔流水的账户未知，没有计入这个账户的预测")
    return notes


def _money(value: Decimal | None) -> str | None:
    return None if value is None else money(value)

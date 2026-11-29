"""策略视角的工具表：澜台银行工具 + Aurix 本地工具（资金预留）。

分级、计划校验、熔断都按这张表判断，不看大模型怎么描述工具。
- 银行工具的元数据来自 `bank.tools.BANK_TOOLS`；
- 本地工具：账单分析（`bill_*`）与理财推荐、对比、持仓概览（`wealth_*`），绿色只读，不进计划；
  Aurix 资金预留（`docs/Agent详细设计.md` §17.6）：`reserve_list` 绿色只读；
  `reserve_create` / `reserve_release` 黄色，只能作为计划节点，
  经 `agent_action` 确认后由计划执行器执行。
  账本没有其它写入口：大模型提交 `reserve_draw`、`reserve_update` 之类的工具一律视为未知工具。
- 长期记忆（§11）：`remember_relation` / `remember_preference` / `forget_memory` 黄色计划节点，
  经 `memory_write` 确认框写入；没有直接读写记忆的工具，记忆由运行时放进上下文。
- 定时提醒与 AA 跟踪（§10）：`trigger_list` 绿色只读；`schedule_create` / `aa_track` /
  `trigger_cancel` 黄色计划节点，经 `agent_action` 确认。到点只提醒，不会自动办理任何写操作。
- 每月固定收入（§10.7）：`income_create` 黄色计划节点，经 `agent_action` 确认；只作为预算日历
  里的"预计入账"展示，不进资金预留账本、不参与可用余额与扣款金额判断，到点也不办理任何操作。
- 攒钱测算（§10.8）：`budget_goal_check` 绿色只读，只能直接调用、不能进计划；结论（`verdict`）
  由确定性代码判定，大模型只负责解释。要锁定资金仍走 `reserve_create`。
- 自动存钱（`docs/自动存钱设计.md`）：`savings_list` 绿色只读、不能进计划；
  `savings_create` / `savings_cancel` 黄色，只能作为计划节点，经 `agent_action` 确认后由计划
  执行器写本地账本。逐期占用与到期释放由调度引擎按用户确认过的日程推进（大模型没有直接写账本的
  工具）；每期金额、期数、日期由代码算，模型只能交目标金额、截止日、账户与用途。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from aurix_agent.bank.tools import BANK_TOOLS, AgentTier, BankTool, Category


class ToolOrigin(StrEnum):
    BANK = "bank"
    LOCAL = "local"


@dataclass(frozen=True)
class ToolMeta:
    name: str
    origin: ToolOrigin
    category: Category
    agent_tier: AgentTier
    args: frozenset[str]
    required: tuple[str, ...] = ()
    money_fields: tuple[str, ...] = ()
    reversible: bool = True
    counts_daily_cumulative: bool = False
    bank: BankTool | None = None

    @property
    def is_write(self) -> bool:
        return self.category is not Category.QUERY

    @property
    def is_prepare(self) -> bool:
        return self.category is Category.PREPARE


# 扣款节点：金额要过 Aurix 可用余额检查，可以带 fund_from（§17.4）
DEBIT_TOOLS: frozenset[str] = frozenset(
    {"prepare_transfer", "prepare_merchant_payment", "prepare_deposit", "prepare_wealth_subscribe"}
)

# 只收紧、可恢复的保护性操作：熔断到"只允许绿色"时仍放行（"卡丢了"要能马上冻结）
PROTECTIVE_TOOLS: frozenset[str] = frozenset(
    {"freeze_card", "close_card_controls", "lower_card_limits", "lower_account_limits"}
)

# 账单分析（`analysis/`）：本地只读工具，大模型直接调用，不进计划
ANALYSIS_TOOL_ARGS: Mapping[str, frozenset[str]] = {
    "bill_summary": frozenset({"account_id", "from", "to", "direction", "group_by"}),
    "bill_report": frozenset({"account_id", "period"}),
    "bill_anomalies": frozenset({"account_id", "from", "to"}),
    "bill_query": frozenset({"account_id", "from", "to", "sql"}),
    "bill_subscriptions": frozenset({"account_id"}),
}

# 理财推荐、对比、持仓概览（`wealth/`）：本地只读工具，大模型直接调用，不进计划
WEALTH_TOOL_ARGS: Mapping[str, frozenset[str]] = {
    "wealth_recommend": frozenset({"amount", "max_risk", "horizon_months"}),
    "wealth_compare": frozenset({"product_ids", "amount"}),
    "wealth_portfolio": frozenset(),
}

# 长期记忆的写工具：走 `memory_write` 确认框（不进计划确认框，每条记忆单独确认）
MEMORY_TOOLS: frozenset[str] = frozenset(
    {"remember_relation", "remember_preference", "forget_memory"}
)
# 定时提醒、AA 跟踪、固定收入的写工具：走 `agent_action` 确认（计划确认可覆盖）
TRIGGER_WRITE_TOOLS: frozenset[str] = frozenset(
    {"schedule_create", "income_create", "aa_track", "trigger_cancel"}
)
# 自动存钱的写工具：同样走 `agent_action` 确认。每期金额 / 期数 / 日期由代码分摊，模型填不进来
SAVINGS_WRITE_TOOLS: frozenset[str] = frozenset(
    {"savings_create", "savings_adjust", "savings_cancel"}
)

# 不能出现在计划里的工具：取消操作只由计划执行器在中断/补偿时调用；分析工具、提醒列表、
# 攒钱测算与存钱计划列表只在对话里直接调用
NOT_PLANNABLE: frozenset[str] = frozenset(
    {
        "cancel_operation",
        "trigger_list",
        "savings_list",
        "budget_goal_check",
        *ANALYSIS_TOOL_ARGS,
        *WEALTH_TOOL_ARGS,
    }
)

_LOCAL: tuple[ToolMeta, ...] = (
    ToolMeta(
        "reserve_list",
        ToolOrigin.LOCAL,
        Category.QUERY,
        AgentTier.GREEN,
        frozenset({"account_id", "include_closed"}),
    ),
    ToolMeta(
        "reserve_create",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset({"account_id", "amount", "purpose", "until"}),
        required=("account_id", "amount", "purpose"),
        money_fields=("amount",),
        reversible=True,  # 可以 reserve_release，同样要用户确认
    ),
    ToolMeta(
        "reserve_release",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset({"reservation_id"}),
        required=("reservation_id",),
        reversible=False,  # 释放后要重新创建并再次确认
    ),
    ToolMeta(
        "remember_relation",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset({"relation", "payee_id", "name", "birthday"}),
        required=("relation",),
    ),
    ToolMeta(
        "remember_preference",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset({"key", "value"}),
        required=("key", "value"),
    ),
    ToolMeta(
        "forget_memory",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset({"relation", "preference"}),
    ),
    ToolMeta("trigger_list", ToolOrigin.LOCAL, Category.QUERY, AgentTier.GREEN, frozenset()),
    # 自动存钱：清单只读；创建与停用都是本地账本变更（可撤销、不动真实资金），黄色、
    # `target_amount` 进 `money_fields` 只为做金额来源校验（用户原话或 calc）
    ToolMeta(
        "savings_list",
        ToolOrigin.LOCAL,
        Category.QUERY,
        AgentTier.GREEN,
        frozenset({"account_id", "include_closed"}),
    ),
    ToolMeta(
        "savings_create",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset({"account_id", "target_amount", "deadline", "purpose", "cadence_days"}),
        required=("account_id", "target_amount", "deadline", "purpose"),
        money_fields=("target_amount",),
        reversible=True,  # 可以 savings_cancel，同样要用户确认
    ),
    ToolMeta(
        "savings_cancel",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset({"plan_id"}),
        required=("plan_id",),
        reversible=False,  # 停用后要重新创建并再次确认
    ),
    # 调整计划：改目标 / 截止日，已占用的期次不动、剩余金额重摊。同样黄色、要重新确认
    ToolMeta(
        "savings_adjust",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset({"plan_id", "target_amount", "deadline"}),
        required=("plan_id",),
        money_fields=("target_amount",),
        reversible=True,
    ),
    # 攒钱测算：绿色只读。`amount` 进 `money_fields` 只为做金额来源校验（用户原话或 calc），
    # 它不是扣款金额，不参与任何可用性判断
    ToolMeta(
        "budget_goal_check",
        ToolOrigin.LOCAL,
        Category.QUERY,
        AgentTier.GREEN,
        frozenset({"account_id", "amount", "date"}),
        required=("account_id",),
        money_fields=("amount",),
    ),
    ToolMeta(
        "schedule_create",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset(
            {"kind", "payee_id", "amount", "from_account_id", "day_of_month", "date", "note"}
        ),
        required=("kind", "note"),
        money_fields=("amount",),
    ),
    ToolMeta(
        "aa_track",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset({"title", "participants", "until"}),
        required=("title", "participants"),
    ),
    # 每月固定收入（工资、收租）：只进预算日历的"预计入账"，不写账本、不产生扣款，
    # 因此 `money_fields` 只用于金额来源校验，不参与任何可用性判断
    ToolMeta(
        "income_create",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset({"name", "amount", "day_of_month", "account_id"}),
        required=("name", "amount", "day_of_month"),
        money_fields=("amount",),
    ),
    ToolMeta(
        "trigger_cancel",
        ToolOrigin.LOCAL,
        Category.DIRECT,
        AgentTier.YELLOW,
        frozenset({"trigger_id"}),
        required=("trigger_id",),
    ),
)


_ANALYSIS: tuple[ToolMeta, ...] = tuple(
    ToolMeta(
        name, ToolOrigin.LOCAL, Category.QUERY, AgentTier.GREEN, args, required=("account_id",)
    )
    for name, args in sorted(ANALYSIS_TOOL_ARGS.items())
)
_WEALTH: tuple[ToolMeta, ...] = tuple(
    ToolMeta(name, ToolOrigin.LOCAL, Category.QUERY, AgentTier.GREEN, args)
    for name, args in sorted(WEALTH_TOOL_ARGS.items())
)


def _from_bank(t: BankTool) -> ToolMeta:
    return ToolMeta(
        t.name,
        ToolOrigin.BANK,
        t.category,
        t.agent_tier,
        t.all_args,
        required=(*t.path_params, *t.required),
        money_fields=t.money_fields,
        reversible=t.reversible,
        counts_daily_cumulative=t.counts_daily_cumulative,
        bank=t,
    )


TOOL_CATALOG: Mapping[str, ToolMeta] = {
    **{name: _from_bank(t) for name, t in BANK_TOOLS.items()},
    **{t.name: t for t in (*_LOCAL, *_ANALYSIS, *_WEALTH)},
}

LOCAL_TOOLS: frozenset[str] = frozenset(t.name for t in (*_LOCAL, *_ANALYSIS, *_WEALTH))


def tool_meta(name: str) -> ToolMeta | None:
    return TOOL_CATALOG.get(name)

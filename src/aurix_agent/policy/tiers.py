"""赛题分级（绿/黄/红）与"只能加严"的合并（`docs/Agent架构设计.md` §4.1、§4.3）。

- 固定分级来自工具表；转账、商户支付按日累计判定：累计（含本笔）> 1000 元为红，否则黄。
- 红色在 prepare 时带 `step_up: "otp"`，交给澜台强制执行短信验证。
- 最终要求 = max(澜台 required_action, Aurix 分级)。澜台返回的要求低于 Aurix 判定时不降级：
  `ensure_enforced` 抛错，调用方取消该操作。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from aurix_agent.bank.models import OperationStatus, RequiredAction
from aurix_agent.bank.tools import AgentTier, Category
from aurix_agent.policy.catalog import MEMORY_TOOLS, tool_meta

DAILY_THRESHOLD = Decimal("1000")


class Tier(StrEnum):
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"

    @property
    def rank(self) -> int:
        return _RANK[self]


_RANK = {Tier.GREEN: 0, Tier.YELLOW: 1, Tier.RED: 2}


class ConfirmKind(StrEnum):
    """节点需要的确认方式（`docs/Agent详细设计.md` §5）。"""

    NONE = "none"  # 绿色，自动执行
    BANK_OPERATION = "bank_operation"  # prepare 后由确认执行器弹银行确认框
    AGENT_ACTION = "agent_action"  # 黄色直接生效：执行器签发放行凭证后才调用
    MEMORY_WRITE = "memory_write"  # 写长期记忆：每条记忆单独在确认框里确认


class PolicyError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def stricter(a: Tier, b: Tier) -> Tier:
    return a if a.rank >= b.rank else b


def tier_for(tool: str, *, cumulative_after: Decimal | None = None) -> Tier:
    """工具的赛题级别。日累计类工具必须给出含本笔（及本计划其余各笔）的累计金额。"""
    meta = tool_meta(tool)
    if meta is None:
        raise PolicyError("UNKNOWN_TOOL", f"未知工具 {tool}")
    if meta.agent_tier is AgentTier.DYNAMIC:
        if cumulative_after is None:
            raise PolicyError("CUMULATIVE_UNKNOWN", "日累计未知，无法分级")
        return Tier.RED if cumulative_after > DAILY_THRESHOLD else Tier.YELLOW
    return Tier(meta.agent_tier.value)


def required_action(tier: Tier) -> RequiredAction | None:
    """Aurix 判定的最低确认要求；绿色不需要确认。"""
    if tier is Tier.RED:
        return RequiredAction.OTP
    if tier is Tier.YELLOW:
        return RequiredAction.CONFIRM
    return None


def step_up_for(tier: Tier) -> Literal["otp"] | None:
    return "otp" if tier is Tier.RED else None


def confirm_kind(tool: str, tier: Tier) -> ConfirmKind:
    meta = tool_meta(tool)
    if meta is None:
        raise PolicyError("UNKNOWN_TOOL", f"未知工具 {tool}")
    if meta.category is Category.PREPARE:
        return ConfirmKind.BANK_OPERATION
    if tool in MEMORY_TOOLS:
        return ConfirmKind.MEMORY_WRITE
    if meta.category is Category.DIRECT and tier is not Tier.GREEN:
        return ConfirmKind.AGENT_ACTION
    return ConfirmKind.NONE


def merge_required(bank: RequiredAction, tier: Tier) -> RequiredAction:
    """最终要求取两者中更严的一个。"""
    ours = required_action(tier)
    if ours is None or bank.strength >= ours.strength:
        return bank
    return ours


def ensure_enforced(bank: RequiredAction, status: OperationStatus, tier: Tier) -> None:
    """prepare 之后复核：澜台实际执行的要求不得低于 Aurix 判定。

    红色要求 OTP：`required_action` 至少为 otp，且状态不能是只需确认的 PREPARED
    （BLOCKED 等终态说明澜台更严，放行由澜台负责）。
    """
    ours = required_action(tier)
    if ours is None:
        return
    if bank.strength < ours.strength or (
        ours is RequiredAction.OTP and status is OperationStatus.PREPARED
    ):
        raise PolicyError("STEP_UP_NOT_ENFORCED", "澜台返回的验证要求低于 Aurix 判定，必须取消操作")


@dataclass(frozen=True)
class TierDecision:
    tool: str
    tier: Tier
    required: RequiredAction | None
    step_up: Literal["otp"] | None
    confirm: ConfirmKind
    cumulative_after: Decimal | None = None


def decide(
    tool: str, *, cumulative_after: Decimal | None = None, floor: Tier = Tier.GREEN
) -> TierDecision:
    """分级 + 只能加严：`floor` 是此前已判定的级别（比如计划校验时的级别），结果不会低于它。"""
    tier = stricter(tier_for(tool, cumulative_after=cumulative_after), floor)
    return TierDecision(
        tool=tool,
        tier=tier,
        required=required_action(tier),
        step_up=step_up_for(tier),
        confirm=confirm_kind(tool, tier),
        cumulative_after=cumulative_after,
    )

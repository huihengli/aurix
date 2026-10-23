"""理财的只读工具（绿色，大模型可直接调用，经网关执行，不能进计划）。

| 工具 | 用途 |
|---|---|
| `wealth_recommend` | 按风险测评过滤后的可选产品（理财 + 定期），高一级、高两级的单列，不进推荐 |
| `wealth_compare` | 几款产品并排对比（理财与定期可以混着比），给了金额时算好定期的预计利息 |
| `wealth_portfolio` | 理财持仓与定期持有概览：市值、盈亏、到期利息、提前支取损失，合计已算好 |

数据由网关按需查询澜台（测评、产品、持仓，产品与持仓 ID 随之登记），在本地计算。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from aurix_agent.llm import ToolSpec
from aurix_agent.wealth.advisor import compare, portfolio, recommend
from aurix_agent.wealth.facts import WealthFacts, to_decimal

WEALTH_TOOLS = ("wealth_compare", "wealth_portfolio", "wealth_recommend")
MAX_COMPARE = 6
# 由网关调用的只读银行查询（结果登记进 WealthFacts，ID 由 BankClient 登记）
Fetch = Callable[[str], Awaitable[Any]]


class WealthToolError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": props,
        "required": sorted(props),
        "additionalProperties": False,
    }


_AMOUNT = {
    "type": ["string", "null"],
    "description": "用户打算投入的金额（用户原话里的数，可省略）；给了会判断起购额并算好定期利息",
}

WEALTH_SPECS: Mapping[str, ToolSpec] = {
    "wealth_recommend": ToolSpec(
        name="wealth_recommend",
        description=(
            "[只读] 理财推荐：先查用户风险测评，只从风险等级不高于测评结果、银行判为适合的产品里"
            "给出可选项（按风险从低到高），另附定期存款（不需要测评）。"
            "高于风险承受能力的产品单列在 "
            "needs_extra_confirmation / not_allowed，不要推荐。测评未完成或过期时 "
            "assessment_required=true，只能推荐定期，并引导用户去澜台 App 完成测评。"
            "「有什么理财适合我」「一万块买什么」优先用它。"
        ),
        input_schema=_obj(
            {
                "amount": _AMOUNT,
                "max_risk": {
                    "type": ["integer", "null"],
                    "minimum": 1,
                    "maximum": 5,
                    "description": "用户想要的最高风险等级（如只要低风险填 2）；不能超过测评结果",
                },
                "horizon_months": {
                    "type": ["integer", "null"],
                    "minimum": 1,
                    "maximum": 120,
                    "description": "资金能放多久（月），只影响定期期限的筛选；用户没说就省略",
                },
            }
        ),
    ),
    "wealth_compare": ToolSpec(
        name="wealth_compare",
        description=(
            "[只读] 产品对比：几款理财产品（wp_ 开头）或定期产品（prd_ 开头）并排列出风险等级、"
            "是否保本、净值或年化利率、期限与到账时间、起购额、是否适合用户；给了金额时算好定期的"
            "预计利息。对比结果直接引用，不要自己算收益。"
        ),
        input_schema=_obj(
            {
                "product_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 2,
                    "maxItems": MAX_COMPARE,
                    "description": "要对比的产品 ID，来自产品列表或 wealth_recommend",
                },
                "amount": _AMOUNT,
            }
        ),
    ),
    "wealth_portfolio": ToolSpec(
        name="wealth_portfolio",
        description=(
            "[只读] 我的理财与定期：每笔持仓的份额、市值、成本、盈亏，"
            "全部赎回的预计金额与实现盈亏；"
            "每笔定期的本金、到期日、到期利息、现在提前支取的利息与损失；合计已算好，直接引用。"
            "「理财赚了多少」「定期什么时候到期」「现在取出来亏多少」用它。"
        ),
        input_schema=_obj({}),
    ),
}


def _amount(args: Mapping[str, Any]) -> Decimal | None:
    raw = args.get("amount")
    if raw is None:
        return None
    d = to_decimal(raw)
    if d is None or d <= 0 or d != d.quantize(Decimal("0.01")):
        raise WealthToolError("ARG_INVALID", "amount 必须是大于 0、最多两位小数的金额")
    return d


def _int(args: Mapping[str, Any], name: str, low: int, high: int) -> int | None:
    raw = args.get(name)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        raise WealthToolError("ARG_INVALID", f"{name} 必须是 {low}–{high} 的整数")
    return raw


async def run_wealth_tool(
    tool: str, args: Mapping[str, Any], facts: WealthFacts, *, fetch: Fetch, today: date
) -> dict[str, Any]:
    """执行一个理财工具。`fetch` 由网关提供：查询结果会写进 `facts`。"""
    if tool == "wealth_recommend":
        amount = _amount(args)
        max_risk = _int(args, "max_risk", 1, 5)
        horizon = _int(args, "horizon_months", 1, 120)
        for t in ("get_risk_profile", "list_wealth_products", "list_deposit_products"):
            await fetch(t)
        return recommend(
            facts.profile,
            facts.products.values(),
            facts.deposit_products.values(),
            amount=amount,
            max_risk=max_risk,
            horizon_months=horizon,
        )
    if tool == "wealth_compare":
        ids = args.get("product_ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise WealthToolError("ARG_INVALID", "product_ids 必须是产品 ID 列表")
        unique = list(dict.fromkeys(ids))
        if not 2 <= len(unique) <= MAX_COMPARE:
            raise WealthToolError("ARG_INVALID", f"一次对比 2–{MAX_COMPARE} 款不同的产品")
        amount = _amount(args)
        if any(i.startswith("wp_") for i in unique):
            await fetch("list_wealth_products")
        if any(i.startswith("prd_") for i in unique):
            await fetch("list_deposit_products")
        unknown = [i for i in unique if i not in facts.products and i not in facts.deposit_products]
        if unknown:
            raise WealthToolError(
                "ID_UNKNOWN",
                "这些产品 ID 不在澜台产品列表里：" + "、".join(unknown[:MAX_COMPARE]),
            )
        return compare(unique, facts.products, facts.deposit_products, amount=amount)
    if tool == "wealth_portfolio":
        for t in ("list_wealth_holdings", "list_deposit_holdings", "list_wealth_products"):
            await fetch(t)
        return portfolio(
            facts.holdings.values(),
            facts.deposit_holdings.values(),
            facts.products,
            today=today,
        )
    raise WealthToolError("TOOL_NOT_ALLOWED", f"未知理财工具 {tool}")

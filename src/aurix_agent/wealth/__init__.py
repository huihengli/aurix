"""理财与定期（S8）：会话事实、确定性的推荐 / 对比 / 持仓概览，以及对应的只读工具。

安全相关的判定（测评有效、适合度、起购额、赎回份额）在 `plan/constraints.py` 的业务规则里，
本包只负责把澜台数据读准、把数字算好。
"""

from __future__ import annotations

from aurix_agent.wealth.facts import (
    DepositHolding,
    DepositProduct,
    RiskProfile,
    WealthFacts,
    WealthHolding,
    WealthProduct,
)
from aurix_agent.wealth.tools import (
    WEALTH_SPECS,
    WEALTH_TOOLS,
    WealthToolError,
    run_wealth_tool,
)

__all__ = [
    "WEALTH_SPECS",
    "WEALTH_TOOLS",
    "DepositHolding",
    "DepositProduct",
    "RiskProfile",
    "WealthFacts",
    "WealthHolding",
    "WealthProduct",
    "WealthToolError",
    "run_wealth_tool",
]

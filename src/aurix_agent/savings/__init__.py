"""自动存钱（存钱计划 / 小荷包）：分期分摊与本地占用账本。

`docs/自动存钱设计.md`。这里只有账本与算法，没有银行写操作：每期只在本地占用额度，
真实资金划转仍走既有转账流程 + 银行确认框。
"""

from aurix_agent.savings.model import (
    OCCUPYING,
    PLAN_PREFIX,
    Installment,
    InstallmentStatus,
    PlanStatus,
    SavingsPlan,
)
from aurix_agent.savings.planner import (
    MAX_CADENCE_DAYS,
    MAX_DAYS,
    MAX_PER_INSTALLMENT,
    InstallmentPlan,
    SavingsError,
    Schedule,
    schedule,
)
from aurix_agent.savings.store import (
    MAX_PLANS_PER_ACCOUNT,
    MAX_PLANS_PER_USER,
    MAX_PURPOSE_LEN,
    SavingsStore,
    adjust_change,
    adjust_payload,
    cancel_change,
    payload_of,
    savings_change,
)

__all__ = [
    "MAX_CADENCE_DAYS",
    "MAX_DAYS",
    "MAX_PER_INSTALLMENT",
    "MAX_PLANS_PER_ACCOUNT",
    "MAX_PLANS_PER_USER",
    "MAX_PURPOSE_LEN",
    "OCCUPYING",
    "PLAN_PREFIX",
    "Installment",
    "InstallmentPlan",
    "InstallmentStatus",
    "PlanStatus",
    "SavingsError",
    "SavingsPlan",
    "SavingsStore",
    "Schedule",
    "adjust_change",
    "adjust_payload",
    "cancel_change",
    "payload_of",
    "savings_change",
    "schedule",
]

"""预算日历的推算内核与数据装配（`docs/实施计划.md` S12、`docs/Agent详细设计.md` §10.8）。

- `projection`：纯计算。逐日余额、可支配（安全口径 / 含预计收入口径），以及"某个日子能不能
  攒出这笔钱"的判定。没有 I/O，金额全程 `Decimal`；
- `snapshot`：把银行代扣、定时转账提醒、每月固定收入、资金预留装成推算用的 `Snapshot`，
  预算日历页与对话工具共用这一处装配，口径只有一份。

判定由这里的确定性代码给出，大模型只负责解释（`docs/Agent详细设计.md` §9）。它只是"按当前
安排的推算"，不是承诺：固定收入可能不到账，刷卡与代扣不经过 Aurix（§17.1）。
"""

from aurix_agent.budget.projection import (
    MAX_HORIZON_DAYS,
    Day,
    Flow,
    Goal,
    Held,
    Snapshot,
    assess,
    money,
    occurrences,
    project,
)
from aurix_agent.budget.snapshot import load_snapshot, next_on_or_after

__all__ = [
    "MAX_HORIZON_DAYS",
    "Day",
    "Flow",
    "Goal",
    "Held",
    "Snapshot",
    "assess",
    "load_snapshot",
    "money",
    "next_on_or_after",
    "occurrences",
    "project",
]

"""会话状态（`docs/Agent详细设计.md` §2）与计划运行状态（`docs/Agent架构设计.md` §5.3）。

全部由确定性代码维护；大模型只能读到经过脱敏、引用替换的摘要。
号码原文只在 Ref Vault 与 `NodeRun.bank_args` 里，后者不进入任何报告、审计或上下文；
持久化时整份快照加密落盘（`graph/persist.py`）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any

from aurix_agent.bank import IdRegistry, PendingOperations
from aurix_agent.confirm_client import Expected
from aurix_agent.memory import MemoryStore
from aurix_agent.plan import PlanContext, ValidatedPlan
from aurix_agent.plan.local_rules import LocalFacts
from aurix_agent.policy import CircuitBreaker, DailyBaseline, RetryBanLedger
from aurix_agent.provenance import ProvenanceContext
from aurix_agent.refs import RefVault
from aurix_agent.reserve import ReservationLedger
from aurix_agent.triggers import TriggerStore
from aurix_agent.wealth import WealthFacts
from aurix_common.clock import Clock


class NodeStatus(StrEnum):
    PENDING = "PENDING"
    PREPARED = "PREPARED"
    CONFIRMING = "CONFIRMING"
    DONE = "DONE"
    BLOCKED = "BLOCKED"
    REJECTED = "REJECTED"  # 用户拒绝或关闭了确认框
    CANCELLED = "CANCELLED"  # 计划被中断
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    COMPENSATED = "COMPENSATED"
    AWAIT_BANK_UI = "AWAIT_BANK_UI"  # 执行器不可用，等用户到澜台确认中心确认
    SUSPENDED = "SUSPENDED"  # 授权失效等，等恢复

    @property
    def waiting(self) -> bool:
        return self in (NodeStatus.AWAIT_BANK_UI, NodeStatus.SUSPENDED)

    @property
    def finished(self) -> bool:
        return self not in (
            NodeStatus.PENDING,
            NodeStatus.PREPARED,
            NodeStatus.CONFIRMING,
            NodeStatus.AWAIT_BANK_UI,
            NodeStatus.SUSPENDED,
        )


class PlanStatus(StrEnum):
    VALIDATED = "VALIDATED"
    AWAIT_PLAN_APPROVAL = "AWAIT_PLAN_APPROVAL"
    RUNNING = "RUNNING"
    AWAIT_CONFIRM = "AWAIT_CONFIRM"
    SUSPENDED = "SUSPENDED"
    SUCCEEDED = "SUCCEEDED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    HANDED_OFF = "HANDED_OFF"

    @property
    def terminal(self) -> bool:
        return self in (
            PlanStatus.SUCCEEDED,
            PlanStatus.PARTIAL,
            PlanStatus.FAILED,
            PlanStatus.CANCELLED,
            PlanStatus.HANDED_OFF,
        )


class SuspendReason(StrEnum):
    EXECUTOR_UNAVAILABLE = "executor_unavailable"
    AUTH = "auth"
    INTERRUPTED = "interrupted"  # 运行时重启打断了进行中的计划（`graph/persist.py`）


@dataclass
class NodeRun:
    """一个节点的一次执行（for_each 的每一项各一个）。"""

    key: str  # n1 / n1-0（for_each）——也用作执行器与澜台审计里的节点编号
    node_id: str
    tool: str
    index: int | None = None
    status: NodeStatus = NodeStatus.PENDING
    attempt: int = 1  # 操作过期后重新 prepare 时加一，幂等键随之改变
    tier: str | None = None
    operation_id: str | None = None
    confirm_url: str | None = None
    outcome: str | None = None  # 执行器写回的状态
    code: str | None = None
    message: str | None = None  # 澜台 message 原文或固定文案
    reasons: list[dict[str, str]] = field(default_factory=list)
    result: dict[str, Any] | None = None  # 裁剪后的结果（不含余额），作为下游 `$` 引用的输出
    changed: bool | None = None
    display: dict[str, str] = field(default_factory=dict)  # 模板用：金额、收款方尾号等
    bank_args: dict[str, Any] = field(default_factory=dict, repr=False)  # 含号码原文，不外传
    expected: Expected | None = field(default=None, repr=False)

    @property
    def exec_node_id(self) -> str:
        """传给澜台（幂等键）与执行器的节点编号；重新 prepare 时换一个，避免撞上过期的旧操作。"""
        return self.key if self.attempt == 1 else f"{self.key}-r{self.attempt}"

    def report(self) -> dict[str, Any]:
        """写审计 / 交给回复生成的视图：不含号码原文。"""
        return {
            "node": self.key,
            "tool": self.tool,
            "status": self.status.value,
            "tier": self.tier,
            "operation_id": self.operation_id,
            "outcome": self.outcome,
            "code": self.code,
            "message": self.message,
            "reasons": self.reasons,
            "changed": self.changed,
            "display": self.display,
            "confirm_url": self.confirm_url,
        }


@dataclass
class PlanRun:
    validated: ValidatedPlan
    trace_id: str
    turn: int
    user_text: str  # 发起计划的那句用户原话（已替换引用）
    status: PlanStatus = PlanStatus.VALIDATED
    nodes: dict[str, NodeRun] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    plan_token: str | None = field(default=None, repr=False)
    approval_outcome: str | None = None
    suspend_reason: SuspendReason | None = None
    cancel_requested: bool = False
    open_confirmation: tuple[str, str] | None = None  # ("bank" | "agent", 确认会话编号)

    @property
    def plan_id(self) -> str:
        return self.validated.plan.plan_id

    def report(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "status": self.status.value,
            "approval": self.approval_outcome,
            "suspend_reason": self.suspend_reason.value if self.suspend_reason else None,
            "nodes": [n.report() for n in self.nodes.values()],
        }


@dataclass
class Turn:
    user: str  # 已替换引用
    assistant: str  # 渲染前（仍是引用编号）
    # 计划轮：当时提交的 submit_plan 参数与执行结果摘要，历史里按工具调用 + 工具结果还原
    plan: dict[str, Any] | None = None


@dataclass
class SessionState:
    session_id: str
    user_id: str
    clock: Clock
    vault: RefVault
    ids: IdRegistry
    pending: PendingOperations
    provenance: ProvenanceContext
    ledger: ReservationLedger
    retry_ban: RetryBanLedger = field(default_factory=RetryBanLedger)
    breaker: CircuitBreaker | None = None
    turn: int = 0
    history: list[Turn] = field(default_factory=list)
    # ---- 从只读工具结果里提取的事实（策略与模板用） ----
    profile: dict[str, Any] = field(default_factory=dict)  # get_me 摘要
    accounts: dict[str, dict[str, Any]] = field(default_factory=dict)  # 不含余额
    payees: dict[str, dict[str, Any]] = field(default_factory=dict)
    cards: dict[str, dict[str, Any]] = field(default_factory=dict)
    merchants: dict[str, str] = field(default_factory=dict)
    balances: dict[str, Decimal] = field(default_factory=dict)  # 澜台 available
    baseline: DailyBaseline | None = None
    risk_profile_status: str | None = None
    wealth: WealthFacts = field(default_factory=WealthFacts)  # 测评、产品、持仓（S8）
    reservation_ids_seen: set[str] = field(default_factory=set)
    trigger_ids_seen: set[str] = field(default_factory=set)  # 上下文或 trigger_list 里给过的
    fraud_suspected: bool = False
    bootstrapped: bool = False
    # ---- 计划与事件 ----
    active_run: PlanRun | None = None
    last_run: PlanRun | None = None
    event_cursor: int = 0
    handoff_ticket: str | None = None
    locked_notified: bool = False
    # ---- 跨会话的本地存储（按用户；与预留账本一样由运行时共享） ----
    memory: MemoryStore | None = None
    triggers: TriggerStore | None = None

    def __post_init__(self) -> None:
        if self.breaker is None:
            self.breaker = CircuitBreaker(self.clock)

    @property
    def cb(self) -> CircuitBreaker:
        if self.breaker is None:  # __post_init__ 已保证
            raise RuntimeError("熔断器未初始化")
        return self.breaker

    def plan_context(self) -> PlanContext:
        return PlanContext(
            clock=self.clock,
            vault=self.vault,
            provenance=self.provenance,
            ledger=self.ledger,
            pending=self.pending,
            retry_ban=self.retry_ban,
            breaker=self.cb,
            baseline=self.baseline,
            balances=dict(self.balances),
            card_accounts={
                cid: str(c["account_id"]) for cid, c in self.cards.items() if c.get("account_id")
            },
            card_status={cid: str(c["status"]) for cid, c in self.cards.items() if c.get("status")},
            risk_profile_status=self.risk_profile_status,
            wealth=self.wealth,
            reservation_ids_seen=set(self.reservation_ids_seen),
            fraud_suspected=self.fraud_suspected,
            local=self.local_facts(),
        )

    def local_facts(self) -> LocalFacts:
        mem = self.memory.view(self.user_id) if self.memory is not None else {}
        schedules = self.triggers.schedules(self.user_id) if self.triggers is not None else []
        aa = self.triggers.aa_trackers(self.user_id) if self.triggers is not None else []
        return LocalFacts(
            relations=frozenset(r["relation"] for r in mem.get("relations", [])),
            preferences=frozenset(mem.get("preferences", {})),
            trigger_ids=frozenset(self.trigger_ids_seen),
            active_schedules=len(schedules),
            active_aa=len(aa),
        )

    def plan_busy(self) -> bool:
        """有未结束的计划时，不接受新的写计划（同一时间只允许一个活动计划）。"""
        return self.active_run is not None and not self.active_run.status.terminal

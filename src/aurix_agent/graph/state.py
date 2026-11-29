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
from aurix_agent.policy import CircuitBreaker, DailyBaseline, RetryBanLedger, tool_meta
from aurix_agent.policy.inflight import InflightDebits
from aurix_agent.policy.tiers import DAILY_THRESHOLD
from aurix_agent.provenance import ProvenanceContext
from aurix_agent.refs import RefVault
from aurix_agent.reserve import ReservationLedger
from aurix_agent.savings import OCCUPYING, SavingsStore
from aurix_agent.triggers import TriggerStore
from aurix_agent.wealth import WealthFacts
from aurix_common.clock import Clock

# 结果卡（docs/前端UIUX优化方案v2.md §4.5）能显示的执行结果字段：澜台接口文档 §4.2.1 白名单的子集。
# 不含余额（Agent 视图本来就没有）、不含内部编号（holding_id / card_id 等对用户没有意义）
RECEIPT_KEYS = (
    "transaction_id",
    "executed_at",
    "fee",
    "order_ref",
    "maturity_date",
    "principal",
    "interest",
    "shares",
    "nav",
    "amount",
    "pnl",
    "status_text",
)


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
    # 澜台给的确认页地址：只记在审计与快照里（事后核对这笔操作落在哪），
    # 不给用户也不给大模型——那个地址直接打开时没有澜台登录态，只会报错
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


def is_write_tool(tool: str) -> bool:
    """写操作（含本地写）：查不到元数据的按写处理，宁可多当一次写。"""
    meta = tool_meta(tool)
    return meta is None or meta.is_write


def run_view(r: NodeRun) -> dict[str, Any]:
    """前端计划卡 / 结果卡用的一次运行视图（不含号码原文）。

    `effect` 只在写操作办成（DONE）后出现，且只按确定性事实给：澜台操作 `EXECUTED` → executed；
    直接生效接口按澜台的 `changed` → changed / unchanged。
    AGENTS.md §4.6：只有这两种情况能说办成了。
    `result` 只带 RECEIPT_KEYS 里的标量字段，统一转成字符串。
    """
    out: dict[str, Any] = {"key": r.key, "status": r.status.value, "display": dict(r.display)}
    if r.status is not NodeStatus.DONE or not is_write_tool(r.tool):
        return out
    if r.outcome == "EXECUTED":
        out["effect"] = "executed"
    elif r.changed is True:
        out["effect"] = "changed"
    elif r.changed is False:
        out["effect"] = "unchanged"
    receipt = {
        k: str(v)
        for k in RECEIPT_KEYS
        if isinstance(v := (r.result or {}).get(k), str | int) and not isinstance(v, bool)
    }
    if receipt:
        out["result"] = receipt
    return out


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

    def view(self) -> dict[str, Any]:
        """计划预览（PlanView，`docs/前端设计.md` §6 缺口 #3）：节点、依赖边、分级与日累计。

        只取确定性代码产出的字段：分级、依赖、状态与模板用的脱敏展示值；
        不含参数原文、号码，也不含大模型写的 goal / rationale。
        """
        v = self.validated
        runs: dict[str, list[NodeRun]] = {}
        for r in self.nodes.values():
            runs.setdefault(r.node_id, []).append(r)
        nodes = []
        for node in v.plan.nodes:
            d = v.decisions.get(node.id)
            nodes.append(
                {
                    "id": node.id,
                    "tool": node.tool,
                    "depends_on": list(node.depends_on),
                    "fund_from": node.fund_from,
                    "for_each": node.for_each is not None,
                    "tier": d.tier.value if d else None,
                    "required": d.required.value if d and d.required else None,
                    "step_up": d.step_up if d else None,
                    "confirm": d.confirm.value if d else None,
                    "irreversible": d.irreversible if d else False,
                    "runs": [run_view(r) for r in runs.get(node.id, [])],
                }
            )
        c = v.cumulative
        return {
            "plan_id": self.plan_id,
            "status": self.status.value,
            "max_tier": v.max_tier.value,
            "needs_plan_approval": v.needs_plan_approval,
            "order": list(v.order),
            "nodes": nodes,
            "cumulative": None
            if c is None
            else {
                "before": str(c.before),
                "plan": str(c.plan),
                "after": str(c.total),
                "threshold": str(DAILY_THRESHOLD),
                "red": c.is_red,
            },
        }


@dataclass
class Turn:
    user: str  # 已替换引用
    assistant: str  # 渲染前（仍是引用编号）
    # 计划轮：当时提交的 submit_plan 参数与执行结果摘要，历史里按工具调用 + 工具结果还原
    plan: dict[str, Any] | None = None
    # 这一轮的 trace：聊天页回看历史时据此跳到审计回放（旧快照里没有这一项）
    trace_id: str | None = None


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
    savings_ids_seen: set[str] = field(default_factory=set)  # 上下文或 savings_list 里给过的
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
    savings: SavingsStore | None = None
    inflight: InflightDebits | None = None  # 按用户共享的在途扣款（跨会话日累计）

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
            pending_elsewhere=self.pending_elsewhere(),
            savings=self.savings,
        )

    def pending_elsewhere(self) -> Decimal:
        if self.inflight is None:
            return Decimal("0")
        return self.inflight.elsewhere(self.user_id, self.session_id, self.clock.now())

    def local_facts(self) -> LocalFacts:
        mem = self.memory.view(self.user_id) if self.memory is not None else {}
        schedules = self.triggers.schedules(self.user_id) if self.triggers is not None else []
        aa = self.triggers.aa_trackers(self.user_id) if self.triggers is not None else []
        plans = (
            [
                p
                for p in self.savings.find(user_id=self.user_id, active_only=False)
                if p.status in OCCUPYING and p.deadline > self.clock.now().date()
            ]
            if self.savings is not None
            else []
        )
        by_account: dict[str, int] = {}
        for plan in plans:
            by_account[plan.account_id] = by_account.get(plan.account_id, 0) + 1
        return LocalFacts(
            relations=frozenset(r["relation"] for r in mem.get("relations", [])),
            preferences=frozenset(mem.get("preferences", {})),
            trigger_ids=frozenset(self.trigger_ids_seen),
            active_schedules=len(schedules),
            active_aa=len(aa),
            savings_ids=frozenset(self.savings_ids_seen),
            active_savings=len(plans),
            savings_by_account=by_account,
        )

    def plan_busy(self) -> bool:
        """有未结束的计划时，不接受新的写计划（同一时间只允许一个活动计划）。"""
        return self.active_run is not None and not self.active_run.status.terminal

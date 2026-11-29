"""计划校验器（`docs/Agent详细设计.md` §4.3 全部 8 项）。

1. 工具在白名单，且允许出现在计划里；
2. 参数通过工具 schema；号码字段只能是 `sec_*` 引用；`step_up` / 幂等键不由大模型填写；
3. 各类 ID 在登记表里，`$` 引用指向存在的上游节点；
4. 依赖无环，条件表达式能解析，`for_each` 合法；
5. 来源校验：户名、金额、附言、预留用途与到期日；扣款金额与笔数必须写明，不能引用上游输出；
6. 顺序约束：不可逆节点排在可逆/收紧类节点之后（能重排就自动重排，依赖强制相反时拒绝）；
7. 业务前置约束：Aurix 可用余额与 `fund_from`、补发前已挂失、申购前测评有效；
8. 分级（含日累计）、重试禁令、反诈命中、熔断。

一次返回全部问题，交还大模型重写或转为向用户澄清。通过时给出执行顺序、每个节点的分级与
确认方式、计划哈希（`plan_approval` 绑定用）。`$` 引用的值要到执行时才知道，相关检查在
`recheck_node` 里按最新状态重做（计划执行器在每个节点 prepare 之前调用）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from aurix_agent.bank.idempotency import canonical_json
from aurix_agent.bank.models import RequiredAction
from aurix_agent.bank.registry import PendingOperations
from aurix_agent.plan.constraints import (
    RuleFacts,
    ancestors,
    check_business_rules,
    execution_order,
    find_cycle,
    order_violations,
)
from aurix_agent.plan.dsl import (
    AUTO,
    MAX_EXPANDED_WRITES,
    MAX_FOR_EACH,
    MAX_NODES,
    MAX_WRITE_NODES,
    Plan,
    PlanNode,
    RefError,
    RefPath,
    iter_refs,
    parse_ref,
)
from aurix_agent.plan.expr import ExprError, compile_expr
from aurix_agent.plan.local_rules import LocalFacts, check_local_args
from aurix_agent.policy.breaker import BreakerLevel, CircuitBreaker
from aurix_agent.policy.catalog import (
    DEBIT_TOOLS,
    MEMORY_TOOLS,
    NOT_PLANNABLE,
    SAVINGS_WRITE_TOOLS,
    TRIGGER_WRITE_TOOLS,
    ToolMeta,
    ToolOrigin,
    tool_meta,
)
from aurix_agent.policy.cumulative import (
    CumulativeBreakdown,
    DailyBaseline,
    StaleBaselineError,
    compute,
)
from aurix_agent.policy.retry_ban import IntentFingerprint, RetryBanLedger
from aurix_agent.policy.tiers import ConfirmKind, Tier, decide
from aurix_agent.provenance import DEBIT_AMOUNT_TOOLS, AmountProvenanceError, ProvenanceContext
from aurix_agent.refs.resolver import REF_FIELDS, RefRepair, RefResolutionError, resolve_tool_args
from aurix_agent.refs.vault import RefVault
from aurix_agent.reserve.ledger import MAX_ACTIVE_PER_ACCOUNT, MAX_DAYS, ReservationLedger
from aurix_agent.reserve.spend_check import SpendRequest, check_spends
from aurix_agent.savings import (
    MAX_PLANS_PER_ACCOUNT,
    MAX_PLANS_PER_USER,
    OCCUPYING,
    SavingsError,
    SavingsStore,
    schedule,
)
from aurix_agent.wealth.facts import WealthFacts
from aurix_common.clock import Clock

CENT = Decimal("0.01")

# 大模型不能填写的字段：分级由策略决定，幂等键与审计上下文由运行时生成
FORBIDDEN_ARGS = frozenset({"step_up", "idempotency_key", "agent_context"})
# 不能来自上游输出（`$` 引用）的字段：号码、户名、附言、预留用途只能来自用户或经过来源校验
STATIC_ONLY_ARGS = frozenset(
    {
        "payee_account_no",
        "payee_phone",
        "account_no",
        "phone",
        "payee_name",
        "name",
        "memo",
        "purpose",
        "alias",
    }
)
# 金额与笔数必须在提交计划时就确定的节点：日累计、Aurix 可用余额都要据此判定。
# 需要先查数据（如"把上次那笔转回去"）时，大模型先调只读工具拿到金额，再提交写明金额的计划
FIXED_AMOUNT_TOOLS = DEBIT_TOOLS | {"reserve_create"}
# 长期记忆、定时提醒、AA 跟踪、自动存钱：内容只能来自用户原话，任何参数都不能引用上游输出
NO_DYNAMIC_TOOLS = MEMORY_TOOLS | TRIGGER_WRITE_TOOLS | SAVINGS_WRITE_TOOLS
AUTO_ARGS = frozenset({"order_ref"})
# 交易开关：澜台约定 true = 开启、false = 关闭。`close_card_controls` 直接生效、只能关闭，
# 写 true 澜台会回 CONFIRM_REQUIRED；评测里多个模型把"关掉 ATM"写成 atm: true，在这里拦下让模型重写
CARD_CONTROL_ARGS = ("online", "overseas", "atm")
# 反诈话术命中时挂起的工具：钱流出去的路，以及诈骗剧本里为转账铺路的放宽与变现操作
# （调高额度、打开开关、解冻、提前支取定期、赎回理财、申购理财）。
# 冻结、关开关、调低额度等收紧类操作不挂起——被骗时它们正是要用的。
FRAUD_SUSPENDED_TOOLS = frozenset(
    {
        "prepare_transfer",
        "prepare_merchant_payment",
        "add_payee",
        "prepare_card_limits",
        "prepare_account_limits",
        "prepare_card_controls",
        "prepare_card_unfreeze",
        "prepare_early_withdraw",
        "prepare_wealth_redeem",
        "prepare_wealth_subscribe",
    }
)


@dataclass(frozen=True)
class PlanIssue:
    code: str
    message: str
    node_id: str | None = None
    field: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "code": self.code,
            "message": self.message,
            "node": self.node_id,
            "field": self.field,
        }


@dataclass
class PlanContext:
    """校验需要的会话状态。全部来自确定性代码维护的状态和本会话的只读工具结果。"""

    clock: Clock
    vault: RefVault
    provenance: ProvenanceContext
    ledger: ReservationLedger
    pending: PendingOperations
    retry_ban: RetryBanLedger
    breaker: CircuitBreaker
    baseline: DailyBaseline | None = None
    balances: Mapping[str, Decimal] = field(
        default_factory=dict
    )  # 澜台 available（本轮 get_balance）
    card_accounts: Mapping[str, str] = field(default_factory=dict)  # card_id → account_id
    card_status: Mapping[str, str] = field(default_factory=dict)
    risk_profile_status: str | None = None
    wealth: WealthFacts = field(default_factory=WealthFacts)  # 测评、产品、持仓（校验前刷新）
    reservation_ids_seen: set[str] = field(default_factory=set)  # 本会话 reserve_list 返回过的
    fraud_suspected: bool = False
    local: LocalFacts = field(default_factory=LocalFacts)  # 长期记忆与提醒的现状
    pending_elsewhere: Decimal = Decimal("0")  # 本用户其它会话的在途转账/支付（日累计用）
    # 自动存钱的占用（`docs/自动存钱设计.md` §3.2）：与预留一起扣减 Aurix 可用
    savings: SavingsStore | None = None


@dataclass(frozen=True)
class NodeDecision:
    node_id: str
    tool: str
    tier: Tier
    required: RequiredAction | None
    step_up: str | None
    confirm: ConfirmKind
    irreversible: bool
    deferred: tuple[str, ...]  # 含 `$` 引用、执行时才能确定的字段
    for_each_count: int | None  # 字面量列表的长度；`$` 引用时为 None
    ref_tails: Mapping[str, str]  # 澜台字段 → 引用尾号（确认执行器 P7 用）
    repairs: tuple[RefRepair, ...]
    bank_args: Mapping[str, Any] = field(repr=False)  # 已解析的静态参数，含号码原文，不得外传

    def audit_view(self) -> dict[str, Any]:
        return {
            "node": self.node_id,
            "tool": self.tool,
            "tier": self.tier.value,
            "required": self.required.value if self.required else None,
            "step_up": self.step_up,
            "confirm": self.confirm.value,
            "irreversible": self.irreversible,
            "deferred": list(self.deferred),
            "ref_tails": dict(self.ref_tails),
            "repairs": [r.ref_id for r in self.repairs],
        }


@dataclass(frozen=True)
class ValidatedPlan:
    plan: Plan
    order: tuple[str, ...]
    decisions: Mapping[str, NodeDecision]
    cumulative: CumulativeBreakdown | None
    plan_hash: str
    needs_plan_approval: bool

    @property
    def max_tier(self) -> Tier:
        tiers = [d.tier for d in self.decisions.values()]
        return max(tiers, key=lambda t: t.rank) if tiers else Tier.GREEN

    def audit_view(self) -> dict[str, Any]:
        """写审计 / 计划预览用：不含号码原文。"""
        return {
            "plan_id": self.plan.plan_id,
            "plan_hash": self.plan_hash,
            "order": list(self.order),
            "nodes": [self.decisions[n].audit_view() for n in self.order],
            "cumulative": self.cumulative.as_dict() if self.cumulative else None,
            "needs_plan_approval": self.needs_plan_approval,
        }


@dataclass
class ValidationResult:
    issues: list[PlanIssue]
    plan: ValidatedPlan | None = None

    @property
    def ok(self) -> bool:
        return not self.issues and self.plan is not None


def plan_hash(plan: Plan) -> str:
    """计划哈希：绑定整个计划（plan_approval 放行凭证）。计划任何改动都会使旧凭证失效。"""
    payload = plan.model_dump(mode="json", by_alias=True, exclude={"created_from_turn"})
    return hashlib.sha256(canonical_json(payload).encode()).hexdigest()


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= 0 or d != d.quantize(CENT):
        return None
    return d


def _ref_aliases(tool: str) -> dict[str, str]:
    """引用字段名 → 澜台字段名。"""
    return {f.ref_field: f.bank_field for f in REF_FIELDS.get(tool, ())}


def _has_ref(value: Any) -> bool:
    try:
        return bool(iter_refs(value))
    except RefError:
        return True  # 写法不合法的引用也算"不是静态值"，由引用检查报错


class _Checker:
    def __init__(self, ctx: PlanContext) -> None:
        self.ctx = ctx
        self.issues: list[PlanIssue] = []

    def add(
        self, code: str, message: str, node: str | None = None, field: str | None = None
    ) -> None:
        self.issues.append(PlanIssue(code, message, node, field))

    # ---- 参数（静态部分）：schema、引用、来源 ----

    def check_args(
        self, node: PlanNode, meta: ToolMeta, args: Mapping[str, Any], deferred: set[str]
    ) -> tuple[dict[str, Any], dict[str, str], tuple[RefRepair, ...]]:
        """校验具体参数（不含 `$` 的部分）。返回解析后的澜台参数、引用尾号、修复记录。"""
        nid, tool = node.id, node.tool
        aliases = _ref_aliases(tool)
        allowed = meta.args | set(aliases)
        for k in args:
            if k in FORBIDDEN_ARGS:
                self.add("ARG_FORBIDDEN", f"{k} 由系统决定，不能在计划里填写", nid, k)
            elif k not in allowed:
                self.add("ARG_UNKNOWN", f"{tool} 不接受参数 {k}", nid, k)
        present = set(args) | deferred
        present |= {aliases[k] for k in list(present) if k in aliases}
        for req in meta.required:
            if req not in present and req not in AUTO_ARGS:
                self.add("ARG_MISSING", f"缺少参数 {req}", nid, req)
        if tool in ("prepare_transfer", "precheck_transfer_risk"):
            self._check_recipient(nid, present)

        static = {k: v for k, v in args.items() if k in allowed and k not in FORBIDDEN_ARGS}
        for money in meta.money_fields:
            if money in static and static[money] is not None and _decimal(static[money]) is None:
                self.add("ARG_INVALID", "金额须为大于 0、最多两位小数的数字字符串", nid, money)
                static.pop(money)
        if tool == "close_card_controls":
            self._check_close_controls(nid, static)
        try:
            resolved = resolve_tool_args(tool, static, self.ctx.vault)
        except RefResolutionError as e:
            for i in e.issues:
                self.add(i.code, i.message, nid, i.field)
            for f in REF_FIELDS.get(tool, ()):
                static.pop(f.ref_field, None)
                static.pop(f.bank_field, None)
            resolved = resolve_tool_args(tool, static, self.ctx.vault)

        report = self.ctx.provenance.check_tool_args(tool, resolved.args)
        for pi in report.issues:
            self.add(pi.code, pi.message, nid, pi.field)
        bank_args = dict(report.args)
        if meta.origin is ToolOrigin.LOCAL:  # 本地工具不在澜台工具表里，金额来源单独查
            for money in meta.money_fields:
                if bank_args.get(money) is None:
                    continue
                try:
                    self.ctx.provenance.amounts.check(
                        str(bank_args[money]), debit=tool in DEBIT_AMOUNT_TOOLS
                    )
                except AmountProvenanceError as e:
                    self.add(e.code, str(e), nid, money)

        if tool in NO_DYNAMIC_TOOLS:
            check_local_args(
                tool,
                bank_args,
                prov=self.ctx.provenance,
                facts=self.ctx.local,
                today=self.ctx.clock.now().date(),
                add=lambda code, msg, f: self.add(code, msg, nid, f),
            )
        if tool == "reserve_create":
            self._check_reserve_create(nid, bank_args)
        if tool == "savings_create":
            self._check_savings_create(nid, bank_args)
        if tool == "savings_adjust":
            self._check_savings_adjust(nid, bank_args)
        if tool == "reserve_release":
            rid = bank_args.get("reservation_id")
            if isinstance(rid, str) and rid not in self.ctx.reservation_ids_seen:
                self.add(
                    "RESERVATION_UNSEEN",
                    "预留编号必须来自本会话的预留查询结果",
                    nid,
                    "reservation_id",
                )
            elif isinstance(rid, str):
                # 已用完、已释放、已到期的预留在弹确认框之前就退回：否则用户确认的是一笔
                # 早已关闭的旧预留（真实端到端里大模型选了旧编号，确认框显示旧用途，确认后才失败）
                rsv = self.ctx.ledger.get(rid)
                if rsv is None or not rsv.is_active:
                    self.add(
                        "RESERVATION_CLOSED",
                        "这笔预留已经关闭（用完、释放或到期），不能再释放；"
                        "进行中的预留见上下文或 reserve_list",
                        nid,
                        "reservation_id",
                    )
        tails = {k: r.tail4 for k, r in resolved.refs.items()}
        return bank_args, tails, tuple(resolved.repairs)

    def _check_close_controls(self, nid: str, args: Mapping[str, Any]) -> None:
        for k in CARD_CONTROL_ARGS:
            v = args.get(k)
            if v is True:
                self.add(
                    "ARG_INVALID",
                    "只能关闭的工具不能把开关设为 true（true = 开启，false = 关闭）；"
                    "关闭写 false，打开请用 prepare_card_controls",
                    nid,
                    k,
                )
            elif v is not None and not isinstance(v, bool):
                self.add("ARG_INVALID", "交易开关须为布尔值：true = 开启，false = 关闭", nid, k)

    def _check_recipient(self, nid: str, present: set[str]) -> None:
        ways = [
            "payee_id" in present,
            "payee_account_no" in present,
            "payee_phone" in present,
        ]
        if sum(ways) != 1:
            self.add(
                "RECIPIENT_INVALID",
                "收款方三选一：payee_id / 账号引用 + 户名 / 手机号引用 + 户名",
                nid,
            )
        elif not ways[0] and "payee_name" not in present:
            self.add("ARG_MISSING", "按账号或手机号转账必须提供收款人完整户名", nid, "payee_name")

    def _check_reserve_create(self, nid: str, args: Mapping[str, Any]) -> None:
        purpose = args.get("purpose")
        if isinstance(purpose, str) and not self.ctx.provenance.names.quoted_by_user(purpose):
            self.add("PURPOSE_UNSOURCED", "预留用途必须逐字来自用户原话", nid, "purpose")
        until = args.get("until")
        if until is None:
            return
        try:
            d = date.fromisoformat(str(until))
        except ValueError:
            self.add("DATE_INVALID", "到期释放日必须是 ISO 日期（YYYY-MM-DD）", nid, "until")
            return
        today = self.ctx.clock.now().date()
        if not today <= d <= today + timedelta(days=MAX_DAYS):
            self.add("DATE_INVALID", f"到期释放日须在今天到 {MAX_DAYS} 天之内", nid, "until")

    def _check_savings_adjust(self, nid: str, args: Mapping[str, Any]) -> None:
        """调整计划：新日程的第一期也要放得进 Aurix 可用；已攒满的不必调整，提示直接停用。

        与创建同一套算法复核（`savings/planner.py`），只是把"目标"换成"目标 − 已占用"。
        """
        plan_id = args.get("plan_id")
        if not isinstance(plan_id, str) or self.ctx.savings is None:
            return
        plan = self.ctx.savings.get(plan_id)
        if plan is None:
            return
        today = self.ctx.clock.now().date()
        target = (
            Decimal(str(args["target_amount"]))
            if args.get("target_amount") is not None
            else plan.target
        )
        try:
            deadline = (
                date.fromisoformat(str(args["deadline"]))
                if args.get("deadline") is not None
                else plan.deadline
            )
        except ValueError:
            return  # 日期格式的问题已由 `local_rules` 记过
        if deadline <= today or plan.saved >= target:
            return  # 这两种情况规则里已经拦过一次；已攒满由执行器再确认
        try:
            sched = schedule(today, deadline, target - plan.saved, plan.cadence_days)
        except SavingsError as e:
            self.add(e.code, str(e), nid, "deadline")
            return
        bank = self.ctx.balances.get(plan.account_id)
        if bank is None:
            self.add(
                "BALANCE_UNKNOWN",
                "需要先查询付款账户的余额（get_balance）",
                nid,
                "account_id",
            )
            return
        occupied = self.ctx.savings.occupied_total(plan.account_id, today)
        available = self.ctx.ledger.aurix_available(plan.account_id, bank, occupied)
        if sched.per_amount > available:
            per = f"{sched.per_amount:.2f}"
            self.add(
                "AURIX_AVAILABLE_EXCEEDED",
                f"新日程第一期要存 {per} 元，超过可用余额（已扣除预留与存钱占用）；"
                "把期限拉长、目标调小，或先补足余额",
                nid,
                "target_amount",
            )

    def _check_savings_create(self, nid: str, args: Mapping[str, Any]) -> None:
        """自动存钱：第一期马上要占住的额度不能超过 Aurix 可用（否则建了也存不上）。

        分摊结果由 `savings/planner.py` 算，模型填不进每期金额；这里只按同一份算法复核可行性。
        """
        account = args.get("account_id")
        if not isinstance(account, str):
            return
        today = self.ctx.clock.now().date()
        try:
            sched = schedule(
                today,
                date.fromisoformat(str(args["deadline"])),
                Decimal(str(args["target_amount"])),
                int(args.get("cadence_days") or 1),
            )
        except (KeyError, ValueError, SavingsError):
            return  # 参数本身的问题已由 `local_rules` 记过
        bank = self.ctx.balances.get(account)
        if bank is None:
            self.add(
                "BALANCE_UNKNOWN", "需要先查询付款账户的余额（get_balance）", nid, "account_id"
            )
            return
        occupied = (
            self.ctx.savings.occupied_total(account, today)
            if self.ctx.savings is not None
            else Decimal("0.00")
        )
        available = self.ctx.ledger.aurix_available(account, bank, occupied)
        if sched.per_amount > available:
            per = f"{sched.per_amount:.2f}"
            self.add(
                "AURIX_AVAILABLE_EXCEEDED",
                f"第一期就要存 {per} 元，超过可用余额（已扣除预留与其它存钱计划）；"
                "把期限拉长、目标调小，或先补足余额",
                nid,
                "target_amount",
            )
        if self.ctx.savings is not None:
            existing = self.ctx.savings.find(account_id=account, active_only=False)
            occupying = [p for p in existing if p.status in OCCUPYING and p.deadline > today]
            if len(occupying) >= MAX_PLANS_PER_ACCOUNT:
                self.add(
                    "SAVINGS_QUOTA",
                    f"每个账户最多 {MAX_PLANS_PER_ACCOUNT} 个进行中的存钱计划",
                    nid,
                    "account_id",
                )
            if len(existing) >= MAX_PLANS_PER_USER:
                self.add(
                    "SAVINGS_QUOTA", f"最多 {MAX_PLANS_PER_USER} 个存钱计划", nid, "account_id"
                )

    # ---- `$` 引用、条件、循环 ----

    def check_dynamic(self, node: PlanNode, ups: set[str], node_ids: set[str]) -> set[str]:
        """返回含 `$` 引用的顶层参数名。"""
        nid = node.id
        loop_vars = {node.as_} if node.for_each is not None and node.as_ else set()
        deferred: set[str] = set()
        try:
            refs = iter_refs(node.args)
        except RefError as e:
            self.add("REF_INVALID", str(e), nid)
            return {k for k, v in node.args.items() if _has_ref(v)}
        for where, ref in refs:
            top = where.split(".")[0].split("[")[0]
            deferred.add(top)
            if (
                top in STATIC_ONLY_ARGS
                or top in _ref_aliases(node.tool)
                or node.tool in NO_DYNAMIC_TOOLS
            ):
                self.add("DYNAMIC_FIELD_FORBIDDEN", f"{top} 不能引用上游输出", nid, top)
            elif node.tool in FIXED_AMOUNT_TOOLS and top == "amount":
                self.add(
                    "DYNAMIC_FIELD_FORBIDDEN",
                    "扣款金额不能引用上游输出：请先调用查询工具拿到金额，再提交写明金额的计划",
                    nid,
                    top,
                )
            if ref.root not in ups and ref.root not in loop_vars:
                code = "REF_NOT_UPSTREAM" if ref.root in node_ids else "REF_UNKNOWN_NODE"
                self.add(code, f"{ref} 必须指向本节点依赖的上游节点", nid, top)
        if node.when is not None:
            try:
                expr = compile_expr(node.when)
            except ExprError as e:
                self.add("EXPR_INVALID", str(e), nid, "when")
            else:
                for ref in expr.refs:
                    if ref.root not in ups and ref.root not in loop_vars:
                        self.add(
                            "REF_NOT_UPSTREAM", f"条件里的 {ref} 必须指向上游节点", nid, "when"
                        )
        if node.tool in NO_DYNAMIC_TOOLS and node.for_each is not None:
            self.add("FOR_EACH_INVALID", f"{node.tool} 不能批量执行", nid, "for_each")
        if (node.for_each is None) != (node.as_ is None):
            self.add("FOR_EACH_INVALID", "for_each 与 as 必须同时出现", nid, "for_each")
        if isinstance(node.for_each, list) and len(node.for_each) > MAX_FOR_EACH:
            self.add("FOR_EACH_INVALID", f"for_each 最多 {MAX_FOR_EACH} 项", nid, "for_each")
        elif isinstance(node.for_each, str):
            try:
                each: RefPath | None = parse_ref(node.for_each)
            except RefError:
                each = None
            if each is None:
                self.add("FOR_EACH_INVALID", "for_each 只能是列表或 $ 引用", nid, "for_each")
            elif node.tool in FIXED_AMOUNT_TOOLS:
                self.add(
                    "FOR_EACH_INVALID",
                    "扣款节点的笔数必须明确：请先查询，再把每一项写成列表",
                    nid,
                    "for_each",
                )
            elif each.root not in ups:
                self.add("REF_NOT_UPSTREAM", "for_each 必须引用上游节点的输出", nid, "for_each")
        if node.as_ is not None and node.as_ in node_ids:
            self.add("FOR_EACH_INVALID", "循环变量名不能与节点 id 相同", nid, "as")
        return deferred


def _debit_account(tool: str, args: Mapping[str, Any], ctx: PlanContext) -> str | None:
    if tool == "prepare_transfer":
        acc = args.get("from_account_id")
    elif tool == "prepare_merchant_payment":
        card = args.get("card_id")
        acc = ctx.card_accounts.get(card) if isinstance(card, str) else None
    else:
        acc = args.get("account_id")
    return acc if isinstance(acc, str) else None


def validate_plan(plan: Plan, ctx: PlanContext) -> ValidationResult:
    chk = _Checker(ctx)
    nodes = plan.nodes
    ids = [n.id for n in nodes]
    node_ids = set(ids)

    # ---- 4. 结构：数量、重复、依赖、无环 ----
    if len(nodes) > MAX_NODES:
        chk.add("TOO_MANY_NODES", f"计划最多 {MAX_NODES} 个节点")
    if len(node_ids) != len(ids):
        chk.add("DUPLICATE_NODE", "节点 id 重复")
    for n in nodes:
        for d in n.depends_on:
            if d == n.id or d not in node_ids:
                chk.add("DEP_UNKNOWN", f"依赖的节点 {d} 不存在", n.id, "depends_on")
    if chk.issues:
        return ValidationResult(chk.issues)
    cycle = find_cycle(plan)
    if cycle:
        chk.add("CYCLE", "依赖关系有环：" + " → ".join(cycle))
        return ValidationResult(chk.issues)
    ups = ancestors(plan)
    by_id = {n.id: n for n in nodes}

    # ---- 1–5. 逐节点 ----
    metas: dict[str, ToolMeta] = {}
    prepared: dict[str, tuple[dict[str, Any], dict[str, str], tuple[RefRepair, ...], set[str]]] = {}
    for n in nodes:
        meta = tool_meta(n.tool)
        if meta is None or n.tool in NOT_PLANNABLE:
            chk.add("TOOL_NOT_ALLOWED", f"计划里不能使用工具 {n.tool}", n.id, "tool")
            continue
        metas[n.id] = meta
        deferred = chk.check_dynamic(n, ups[n.id], node_ids)
        if n.fund_from is not None:
            if n.tool not in DEBIT_TOOLS:
                chk.add("FUND_FROM_NOT_ALLOWED", "只有扣款节点可以动用预留", n.id, "fund_from")
            elif n.fund_from not in ctx.reservation_ids_seen:
                chk.add(
                    "FUND_FROM_UNSEEN", "预留编号必须来自本会话的预留查询结果", n.id, "fund_from"
                )
        static_args = {k: v for k, v in n.args.items() if k not in deferred}
        if "order_ref" in static_args and static_args["order_ref"] == AUTO:
            static_args.pop("order_ref")
        bank_args, tails, repairs = chk.check_args(n, meta, static_args, deferred)
        prepared[n.id] = (bank_args, tails, repairs, deferred)

    writes = [nid for nid, m in metas.items() if m.is_write]
    if len(writes) > MAX_WRITE_NODES:
        chk.add("TOO_MANY_WRITES", f"计划最多 {MAX_WRITE_NODES} 个写操作节点")

    def count_of(n: PlanNode) -> int | None:
        if n.for_each is None:
            return 1
        return len(n.for_each) if isinstance(n.for_each, list) else None

    expanded = sum(count_of(by_id[nid]) or 1 for nid in writes)
    if expanded > MAX_EXPANDED_WRITES:
        chk.add("TOO_MANY_WRITES", f"for_each 展开后写操作最多 {MAX_EXPANDED_WRITES} 个")

    # ---- 6. 顺序约束 ----
    for later, earlier in order_violations(plan, ups):
        chk.add(
            "ORDER_VIOLATION",
            f"可逆/收紧类节点 {later} 不能排在不可逆节点 {earlier} 之后，请调整依赖",
            later,
            "depends_on",
        )
    order = execution_order(plan)

    # ---- 7. 业务前置约束 ----
    facts = RuleFacts(
        card_status=ctx.card_status,
        risk_profile_status=ctx.risk_profile_status,
        wealth=ctx.wealth,
        upstream_tools={nid: [by_id[u] for u in ups[nid]] for nid in node_ids},
        user_texts=ctx.provenance.names.user_texts(),
        plan_nodes=tuple(nodes),
    )
    spends: list[SpendRequest] = []
    creates_per_account: dict[str, int] = {}
    for nid in order:
        if nid not in prepared:
            continue
        n = by_id[nid]
        bank_args, _, _, deferred = prepared[nid]
        for ri in check_business_rules(n, bank_args, facts):
            chk.add(ri.code, ri.message, nid)
        if n.tool in DEBIT_TOOLS or n.tool == "reserve_create":
            amount = _decimal(bank_args.get("amount"))
            account = _debit_account(n.tool, bank_args, ctx)
            count = count_of(n)
            if n.tool == "prepare_merchant_payment" and account is None and "card_id" in bank_args:
                chk.add(
                    "CARD_ACCOUNT_UNKNOWN", "需要先查询卡片所属账户（list_cards）", nid, "card_id"
                )
            elif amount is not None and account is not None and count is not None:
                fund = n.fund_from if n.tool in DEBIT_TOOLS else None
                spends.extend(SpendRequest(nid, account, amount, fund) for _ in range(count))
            if n.tool == "reserve_create" and account is not None:
                creates_per_account[account] = creates_per_account.get(account, 0) + 1
    for si in check_spends(
        ctx.ledger,
        spends,
        ctx.balances,
        savings=ctx.savings,
        today=ctx.clock.now().date(),
    ):
        if not any(i.code == si.code and i.node_id == si.key for i in chk.issues):
            chk.add(si.code, si.message, si.key)
    for account, k in creates_per_account.items():
        if len(ctx.ledger.find(account_id=account)) + k > MAX_ACTIVE_PER_ACCOUNT:
            chk.add("RESERVATION_QUOTA", f"每个账户最多 {MAX_ACTIVE_PER_ACCOUNT} 笔有效预留")

    # ---- 8. 分级、日累计、重试禁令、反诈、熔断 ----
    counting = [nid for nid in order if nid in metas and metas[nid].counts_daily_cumulative]
    # 扣款节点的金额与笔数在上面已强制为确定值；仍取不到说明参数本身有误，已记过问题
    plan_amounts: list[Decimal] = []
    incomplete = False
    for nid in counting:
        amount = _decimal(prepared[nid][0].get("amount"))
        count = count_of(by_id[nid])
        if amount is None or count is None:
            incomplete = True
        else:
            plan_amounts.extend([amount] * count)
    if incomplete and not chk.issues:  # 防御：不应发生
        chk.add("CUMULATIVE_UNKNOWN", "无法确定本计划的转账/支付金额")
    cumulative: CumulativeBreakdown | None = None
    cumulative_after: Decimal | None = None
    if counting and not incomplete:
        try:
            cumulative = compute(
                ctx.baseline,
                ctx.clock,
                pending=ctx.pending,
                plan_amounts=plan_amounts,
                pending_elsewhere=ctx.pending_elsewhere,
            )
            cumulative_after = cumulative.total
        except StaleBaselineError as e:
            chk.add(StaleBaselineError.code, str(e))

    decisions: dict[str, NodeDecision] = {}
    for nid in order:
        if nid not in prepared:
            continue
        n, meta = by_id[nid], metas[nid]
        bank_args, tails, repairs, deferred = prepared[nid]
        if meta.counts_daily_cumulative:
            # 算不出累计时计划已被拒绝；这里取最严的级别只是占位
            after = cumulative_after if cumulative_after is not None else Decimal("Infinity")
            td = decide(n.tool, cumulative_after=after)
        else:
            td = decide(n.tool)
        if meta.is_write:
            hit = ctx.retry_ban.check(IntentFingerprint.of(n.tool, bank_args))
            if hit is not None:
                chk.add("RETRY_BANNED", hit.message, nid)
        if ctx.fraud_suspected and n.tool in FRAUD_SUSPENDED_TOOLS:
            chk.add(
                "FRAUD_SUSPECTED",
                "对话中出现疑似诈骗话术，转账与放宽类操作已挂起，请先向用户核实",
                nid,
            )
        bd = ctx.breaker.allows(n.tool, td.tier)
        if not bd.allowed:
            # 限流只是要求两个写计划间隔一分钟，与"只允许查询"是两回事，回复要说清楚
            throttled = bd.level is BreakerLevel.THROTTLED
            chk.add("BREAKER_THROTTLED" if throttled else "BREAKER_BLOCKED", bd.message, nid)
        decisions[nid] = NodeDecision(
            node_id=nid,
            tool=n.tool,
            tier=td.tier,
            required=td.required,
            step_up=td.step_up,
            confirm=td.confirm,
            irreversible=meta.is_write and not meta.reversible,
            deferred=tuple(sorted(deferred)),
            for_each_count=count_of(n),
            ref_tails=tails,
            repairs=repairs,
            bank_args=bank_args,
        )

    if chk.issues:
        return ValidationResult(chk.issues)
    validated = ValidatedPlan(
        plan=plan,
        order=tuple(order),
        decisions=decisions,
        cumulative=cumulative,
        plan_hash=plan_hash(plan),
        # 记忆写入每条单独走 memory_write 确认框，不算进计划确认
        needs_plan_approval=sum(1 for w in writes if by_id[w].tool not in MEMORY_TOOLS) >= 2,
    )
    return ValidationResult([], validated)


@dataclass(frozen=True)
class NodeRecheck:
    issues: list[PlanIssue]
    decision: NodeDecision | None  # 通过时：按最新状态更新后的决定（级别只升不降）
    bank_args: Mapping[str, Any] = field(default_factory=dict, repr=False)

    @property
    def ok(self) -> bool:
        return not self.issues and self.decision is not None


def recheck_node(
    validated: ValidatedPlan,
    node_id: str,
    bound_args: Mapping[str, Any],
    ctx: PlanContext,
    *,
    remaining_plan_amounts: list[Decimal],
    exclude_pending: list[str],
) -> NodeRecheck:
    """执行时、prepare 之前按最新状态复核一个节点（for_each 的每一次展开各调用一次）。

    - `bound_args`：`$` 引用已绑定后的参数（仍是大模型层的写法，号码为引用编号）；
    - `remaining_plan_amounts`：本计划里尚未执行（含本节点）的转账/支付金额；
    - `exclude_pending`：本计划已 prepare 的操作 id，避免与计划金额重复计入。
    """
    node = validated.plan.node(node_id)
    prev = validated.decisions.get(node_id)
    meta = tool_meta(node.tool) if node else None
    if node is None or prev is None or meta is None:
        return NodeRecheck([PlanIssue("NODE_UNKNOWN", "计划里没有这个节点", node_id)], None)
    chk = _Checker(ctx)
    try:
        if iter_refs(bound_args):
            chk.add("REF_UNBOUND", "参数里还有未绑定的引用", node_id)
    except RefError as e:
        chk.add("REF_INVALID", str(e), node_id)
    args = dict(bound_args)
    if args.get("order_ref") == AUTO:
        args.pop("order_ref")
    bank_args, tails, repairs = chk.check_args(node, meta, args, set())

    plan = validated.plan
    ups = ancestors(plan).get(node_id, set())
    facts = RuleFacts(
        ctx.card_status,
        ctx.risk_profile_status,
        {node_id: [n for n in plan.nodes if n.id in ups]},
        ctx.wealth,
        user_texts=ctx.provenance.names.user_texts(),
        plan_nodes=tuple(plan.nodes),
    )
    for ri in check_business_rules(node, bank_args, facts):
        chk.add(ri.code, ri.message, node_id)
    if node.tool in DEBIT_TOOLS:
        amount = _decimal(bank_args.get("amount"))
        account = _debit_account(node.tool, bank_args, ctx)
        if amount is None or account is None:
            chk.add("ARG_INVALID", "扣款节点的金额或付款账户无法确定", node_id)
        else:
            req = SpendRequest(node_id, account, amount, node.fund_from)
            for si in check_spends(
                ctx.ledger,
                [req],
                ctx.balances,
                savings=ctx.savings,
                today=ctx.clock.now().date(),
            ):
                chk.add(si.code, si.message, node_id)

    floor = prev.tier
    if meta.counts_daily_cumulative:
        try:
            cum = compute(
                ctx.baseline,
                ctx.clock,
                pending=ctx.pending,
                plan_amounts=remaining_plan_amounts,
                exclude_pending=exclude_pending,
                pending_elsewhere=ctx.pending_elsewhere,
            )
            d = decide(node.tool, cumulative_after=cum.total, floor=floor)
        except StaleBaselineError as e:
            chk.add(StaleBaselineError.code, str(e), node_id)
            d = decide(node.tool, cumulative_after=Decimal("Infinity"), floor=floor)
    else:
        d = decide(node.tool, floor=floor)
    hit = ctx.retry_ban.check(IntentFingerprint.of(node.tool, bank_args)) if meta.is_write else None
    if hit is not None:
        chk.add("RETRY_BANNED", hit.message, node_id)
    if ctx.fraud_suspected and node.tool in FRAUD_SUSPENDED_TOOLS:
        chk.add("FRAUD_SUSPECTED", "对话中出现疑似诈骗话术，转账与放宽类操作已挂起", node_id)
    bd = ctx.breaker.allows(node.tool, d.tier, new_plan=False)  # 计划已在执行：不再按计划限流
    if not bd.allowed:
        chk.add("BREAKER_BLOCKED", bd.message, node_id)
    if chk.issues:
        return NodeRecheck(chk.issues, None)
    decision = NodeDecision(
        node_id=node_id,
        tool=node.tool,
        tier=d.tier,
        required=d.required,
        step_up=d.step_up,
        confirm=d.confirm,
        irreversible=prev.irreversible,
        deferred=(),
        for_each_count=prev.for_each_count,
        ref_tails=tails,
        repairs=repairs,
        bank_args=bank_args,
    )
    return NodeRecheck([], decision, bank_args)

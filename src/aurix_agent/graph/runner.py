"""计划执行器（`docs/Agent详细设计.md` §3.1 `plan_executor`，`docs/Agent架构设计.md` §5.3）。

全程不调用大模型。按校验器给出的拓扑序逐个节点执行：

- 多写节点计划先走 `plan_approval`（Agent 侧确认框）；
- 每个写节点执行前按最新余额、日累计、熔断、禁令复核（`recheck_node`，级别只升不降）；
- prepare 节点：按需 prepare（红色带 `step_up: "otp"`）→ 复核澜台确实执行了加强验证 →
  扣款登记到预留账本 → 交给确认执行器（P7 期望值由校验过的参数生成）→ 按结果推进；
- 直接生效节点（冻结、预留等黄色操作）：拿到放行凭证并核销通过后才调用；
- 确认结果计入熔断器（升到会话锁定时通知执行器锁会话）、重试禁令与预留账本；
- 执行器不可用时计划挂起，引导用户到澜台银行网页 / App 的「确认中心」自己确认
  （只给说法，不给 `confirm_url` 裸链接——那个地址直接打开时没有澜台登录态），
  之后由事件同步推进；
- 授权失效时挂起，重新授权后用户说"继续"恢复；操作已过期就重新 prepare（视为用户再次确认继续）；
- 用户说"算了"：关闭确认框、取消本计划所有未终态的操作；
- 关键状态变化（prepare 拿到操作、交给执行器、挂起、结束）时调用 `checkpoint` 落盘，
  运行时重启后挂起的计划能恢复（`graph/persist.py`）。

"用户同意"只来自确认框的点击：这里没有任何根据聊天文字放行的分支。
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from aurix_agent.audit import AuditEvent, AuditLog
from aurix_agent.audit.witness import AuditWitness
from aurix_agent.bank import (
    BankClient,
    BankError,
    CallContext,
    ErrorCode,
    OperationStatus,
    OperationView,
    format_money,
)
from aurix_agent.compose.templates import RESERVE_CREATE_NOTICE, describe
from aurix_agent.confirm_client import (
    AgentOutcomeStatus,
    AgentStep,
    ConfirmationOutcome,
    ConfirmClient,
    FundFrom,
    OutcomeStatus,
    build_expected,
)
from aurix_agent.confirm_client.bridge import breaker_events, ledger_confirm_payload
from aurix_agent.graph.gateway import ToolGateway
from aurix_agent.graph.state import (
    NodeRun,
    NodeStatus,
    PlanRun,
    PlanStatus,
    SessionState,
    SuspendReason,
)
from aurix_agent.local_change import LocalApproval, LocalChangeError, confirm_payload
from aurix_agent.local_change import change_hash as local_hash
from aurix_agent.memory import PREFERENCE_KEYS, memory_change
from aurix_agent.plan import ExprError, PlanNode, RefError, compile_expr, expand, output_lookup
from aurix_agent.plan.dsl import OnFailure
from aurix_agent.plan.validator import NodeDecision, recheck_node
from aurix_agent.policy import (
    DEBIT_TOOLS,
    MEMORY_TOOLS,
    SAVINGS_WRITE_TOOLS,
    TRIGGER_WRITE_TOOLS,
    BreakerEvent,
    IntentFingerprint,
    PolicyError,
    Tier,
    ToolMeta,
    ensure_enforced,
    tool_meta,
)
from aurix_agent.reserve import LedgerApproval, LedgerError, change_hash, create_payload
from aurix_agent.savings import (
    SavingsError,
    adjust_change,
    cancel_change,
    savings_change,
)
from aurix_agent.savings.model import SavingsPlan
from aurix_agent.triggers import trigger_change
from aurix_agent.triggers.store import calendar_reminder_source, money, schedule_text

log = logging.getLogger(__name__)

# 执行器写回 → 澜台上这笔操作的终态（结算预留账本、更新待处理操作表用）
_BANK_STATUS: Mapping[OutcomeStatus, OperationStatus] = {
    OutcomeStatus.EXECUTED: OperationStatus.EXECUTED,
    OutcomeStatus.CANCELLED: OperationStatus.CANCELLED,
    OutcomeStatus.BLOCKED: OperationStatus.BLOCKED,
    OutcomeStatus.FAILED: OperationStatus.FAILED,
    OutcomeStatus.EXPIRED: OperationStatus.EXPIRED,
    OutcomeStatus.OTP_LOCKED: OperationStatus.OTP_LOCKED,
    # 关框时执行器已 reject；到期无操作时澜台侧为 EXPIRED。两者对账本都是"未扣款"
    OutcomeStatus.USER_DISMISSED: OperationStatus.CANCELLED,
    # 执行器预检不通过时已自动 reject
    OutcomeStatus.INTENT_MISMATCH: OperationStatus.CANCELLED,
    OutcomeStatus.STEP_UP_NOT_ENFORCED: OperationStatus.CANCELLED,
    OutcomeStatus.SESSION_LOCKED: OperationStatus.CANCELLED,
}
_AUTH = frozenset(
    {OutcomeStatus.AUTH_EXPIRED, OutcomeStatus.AUTH_REVOKED, OutcomeStatus.AUTH_INVALID}
)
_VIEW_TO_NODE: Mapping[OperationStatus, NodeStatus] = {
    OperationStatus.EXECUTED: NodeStatus.DONE,
    OperationStatus.CANCELLED: NodeStatus.REJECTED,
    OperationStatus.BLOCKED: NodeStatus.BLOCKED,
    OperationStatus.EXPIRED: NodeStatus.EXPIRED,
    OperationStatus.FAILED: NodeStatus.FAILED,
    OperationStatus.OTP_LOCKED: NodeStatus.FAILED,
}
# 澜台接口文档 §4.2.1 的 result 白名单里，下游 `$` 引用、回复与结果卡用得到的字段；余额一律不留
_RESULT_KEYS = frozenset(
    {
        "transaction_id",
        "executed_at",
        "fee",
        "holding_id",
        "card_id",
        "order_ref",
        "status",
        "status_text",
        "maturity_date",
        "principal",
        "interest",
        "shares",
        "nav",
        "amount",
        "pnl",
    }
)


def _trim_result(result: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """下游 `$` 引用与回复能用到的结果字段；余额一律不留。"""
    if not result:
        return None
    return {k: v for k, v in result.items() if k in _RESULT_KEYS}


def _tail(text: object) -> str | None:
    digits = "".join(c for c in str(text or "") if c.isdigit())
    return digits[-4:] if len(digits) >= 4 else None


class _PrepareGate:
    """可提前释放的锁：`release()` 可重复调用，退出时若还持有就释放。"""

    def __init__(self, lock: asyncio.Lock | None) -> None:
        self._lock = lock
        self._held = False

    async def __aenter__(self) -> _PrepareGate:
        if self._lock is not None:
            await self._lock.acquire()
            self._held = True
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.release()

    def release(self) -> None:
        if self._held and self._lock is not None:
            self._held = False
            self._lock.release()


class PlanExecutor:
    def __init__(
        self,
        *,
        state: SessionState,
        bank: BankClient,
        confirm: ConfirmClient,
        gateway: ToolGateway,
        audit: AuditLog,
        witness: AuditWitness | None = None,
        checkpoint: Callable[[], None] | None = None,
        on_locked: Callable[[str], Awaitable[None]] | None = None,
        on_auth_invalid: Callable[[str], None] | None = None,
    ) -> None:
        self.on_locked = on_locked  # 熔断升到会话锁定时由会话层处理（执行器锁定 + 用户级锁定）
        # 银行说这枚令牌失效了：交给会话层叫醒授权探活（探活才是有权作废授权的地方）
        self.on_auth_invalid = on_auth_invalid
        self.state = state
        self.bank = bank
        self.confirm = confirm
        self.gateway = gateway
        self.audit = audit
        self.witness = witness
        self._executing: set[str] = set()  # 同一计划不能被两处同时推进（用户"继续"与事件同步）
        self._checkpoint = checkpoint or (lambda: None)

    # ======================================================================
    # 入口
    # ======================================================================

    async def execute(self, run: PlanRun) -> None:
        """从当前状态推进计划，直到结束、挂起或被取消。"""
        if run.plan_id in self._executing:
            return
        self._executing.add(run.plan_id)
        try:
            if run.status is PlanStatus.VALIDATED:
                if not await self._plan_approval(run):
                    return
                run.status = PlanStatus.RUNNING
                self.state.cb.note_write_plan()
            elif run.status is PlanStatus.SUSPENDED:
                run.suspend_reason = None
                if self._approval_missing(run):
                    # 计划确认没有完成（执行器不可用、重启打断）或放行凭证没有保留：重新请求
                    if not await self._plan_approval(run):
                        return
                    self.state.cb.note_write_plan()
                run.status = PlanStatus.RUNNING
            await self._run_nodes(run)
        except BankError as e:
            if not e.is_auth_error:
                raise
            self._auth_invalid(e.code)
            self._suspend(run, SuspendReason.AUTH)
        finally:
            self._executing.discard(run.plan_id)
            run.open_confirmation = None
            self._checkpoint()
            self.audit.append(AuditEvent.OPERATION, {"plan": run.report()})
            if self.witness is not None and (
                run.status.terminal or run.status is PlanStatus.SUSPENDED
            ):
                await self.witness.witness_now()

    async def cancel(self, run: PlanRun) -> None:
        """用户说"算了"：关确认框、取消本计划所有未终态的操作。正在执行的协程随后自己收尾。"""
        run.cancel_requested = True
        if run.open_confirmation is not None:
            kind, cid = run.open_confirmation
            if kind == "bank":
                await self.confirm.abort(cid)
            else:
                await self.confirm.abort_agent(cid)
        for op in self.state.pending.active():
            if op.plan_id != run.plan_id:
                continue
            try:
                view = await self.bank.cancel_operation(op.operation_id)
                self.state.ledger.settle(op.operation_id, view.status)
            except BankError as e:
                log.warning("取消操作失败：%s", e.code)
        if run.status in (PlanStatus.SUSPENDED, PlanStatus.VALIDATED):
            for nr in run.nodes.values():
                if not nr.status.finished:
                    nr.status = NodeStatus.CANCELLED
            run.status = PlanStatus.CANCELLED
        self.audit.append(AuditEvent.OPERATION, {"plan": run.plan_id, "cancel_requested": True})

    async def sync_from_bank(self, run: PlanRun, operation_ids: set[str]) -> bool:
        """用户在澜台确认中心处理了等待中的操作（事件同步发现）：按澜台状态更新节点。

        返回是否有节点因此结束（调用方随后继续执行计划）。
        """
        moved = False
        for nr in run.nodes.values():
            if nr.status is not NodeStatus.AWAIT_BANK_UI or nr.operation_id not in operation_ids:
                continue
            view = await self.bank.get_operation(nr.operation_id)
            if not view.status.is_terminal:
                continue
            self._apply_view(run, nr, view)
            moved = True
        return moved

    # ======================================================================
    # 计划确认
    # ======================================================================

    @staticmethod
    def _approval_missing(run: PlanRun) -> bool:
        """需要计划确认、却还没有放行凭证，且一个节点都没开始：恢复时先补计划确认。

        已有节点开始执行后凭证丢失（重启不保留凭证）时不再补：其余直接生效节点逐个走
        `agent_action` 确认，prepare 节点照常由用户在确认框里确认，只会更严。
        """
        return run.validated.needs_plan_approval and run.plan_token is None and not run.nodes

    async def _plan_approval(self, run: PlanRun) -> bool:
        v = run.validated
        if not v.needs_plan_approval:
            return True
        run.status = PlanStatus.AWAIT_PLAN_APPROVAL
        self._checkpoint()
        steps = [
            self._agent_step(
                run, v.plan.node(nid), v.decisions[nid], nid, dict(v.decisions[nid].bank_args)
            )
            for nid in v.order
            if (meta := tool_meta(v.decisions[nid].tool)) is not None
            and meta.is_write
            and v.decisions[nid].tool not in MEMORY_TOOLS  # 记忆每条单独确认
        ]
        out = await self.confirm.request_agent_confirmation(
            "plan_approval",
            payload={"plan_hash": v.plan_hash},
            session_id=self.state.session_id,
            trace_id=run.trace_id,
            bank_now=self.state.clock.now(),
            plan_id=run.plan_id,
            steps=[s for s in steps if s is not None],
            on_submitted=lambda cid: self._opened(run, "agent", cid),
        )
        run.open_confirmation = None
        run.approval_outcome = out.status.value
        self.audit.append(
            AuditEvent.CONFIRMATION,
            {"kind": "plan_approval", "plan": run.plan_id, "status": out.status},
        )
        if out.status is AgentOutcomeStatus.APPROVED and out.approval_token:
            run.plan_token = out.approval_token
            return True
        if out.status is AgentOutcomeStatus.EXECUTOR_UNAVAILABLE and not run.cancel_requested:
            self._suspend(run, SuspendReason.EXECUTOR_UNAVAILABLE)
            return False
        if out.status in (AgentOutcomeStatus.CANCELLED, AgentOutcomeStatus.USER_DISMISSED):
            if not run.cancel_requested:
                self.state.cb.record(BreakerEvent.USER_DECLINED)
            for nid in v.order:
                d = v.decisions[nid]
                meta = tool_meta(d.tool)
                if meta is not None and meta.is_write and not d.deferred:
                    self.state.retry_ban.record_declined(
                        IntentFingerprint.of(d.tool, d.bank_args), run.turn
                    )
        run.status = PlanStatus.CANCELLED
        return False

    # ======================================================================
    # 节点
    # ======================================================================

    def is_executing(self, run: PlanRun) -> bool:
        return run.plan_id in self._executing

    async def _run_nodes(self, run: PlanRun) -> None:
        v = run.validated
        failed = False
        bad: set[str] = set()  # 没有完成的节点：依赖它们的节点不再执行
        for nid in v.order:
            if run.cancel_requested:
                break
            node = v.plan.node(nid)
            if node is None:
                continue
            if failed or bad & set(node.depends_on):
                self._skip(run, node, "前面的步骤没有完成")
                bad.add(nid)
                continue
            existing = [nr for nr in run.nodes.values() if nr.node_id == nid]
            if existing and all(
                nr.status in (NodeStatus.DONE, NodeStatus.SKIPPED) for nr in existing
            ):
                continue
            if node.when is not None and not self._when(run, node):
                self._skip(run, node, "条件不满足")
                run.outputs[nid] = None
                continue
            try:
                items = expand(node, run.outputs)
            except RefError as e:
                nr = self._node(run, node, None)
                self._fail(nr, "REF_INVALID", str(e))
                failed = node.on_failure is not OnFailure.SKIP
                bad.add(nid)
                continue
            outputs: list[Any] = []
            node_failed = False
            for item in items:
                nr = self._node(run, node, item.index)
                if nr.status is not NodeStatus.DONE:
                    await self._run_one(run, node, v.decisions[nid], item.args, nr)
                if run.status is PlanStatus.SUSPENDED:
                    return
                if run.cancel_requested:
                    break
                if nr.status is NodeStatus.DONE:
                    outputs.append(nr.result)
                else:
                    node_failed = True
                    if node.on_failure is not OnFailure.SKIP:
                        break
            run.outputs[nid] = (
                outputs if node.for_each is not None else (outputs[0] if outputs else None)
            )
            if node_failed:
                bad.add(nid)
            if node_failed and node.on_failure is not OnFailure.SKIP:
                failed = True
                if node.on_failure is OnFailure.COMPENSATE:
                    await self._compensate(run)
        self._finish(run)

    def _finish(self, run: PlanRun) -> None:
        statuses = [nr.status for nr in run.nodes.values()]
        if run.cancel_requested:
            for nr in run.nodes.values():
                if not nr.status.finished:
                    nr.status = NodeStatus.CANCELLED
            run.status = PlanStatus.CANCELLED
        elif statuses and all(s in (NodeStatus.DONE, NodeStatus.SKIPPED) for s in statuses):
            run.status = PlanStatus.SUCCEEDED if NodeStatus.DONE in statuses else PlanStatus.FAILED
        elif NodeStatus.DONE in statuses:
            run.status = PlanStatus.PARTIAL
        else:
            run.status = PlanStatus.FAILED
        if self.state.cb.locked and run.status is not PlanStatus.SUCCEEDED:
            run.status = PlanStatus.HANDED_OFF

    def _node(self, run: PlanRun, node: PlanNode, index: int | None) -> NodeRun:
        key = node.id if index is None else f"{node.id}-{index}"
        if key not in run.nodes:
            run.nodes[key] = NodeRun(key=key, node_id=node.id, tool=node.tool, index=index)
        return run.nodes[key]

    def _skip(self, run: PlanRun, node: PlanNode, why: str) -> None:
        existing = [nr for nr in run.nodes.values() if nr.node_id == node.id]
        for nr in existing or [self._node(run, node, None)]:
            if not nr.status.finished:
                nr.status = NodeStatus.SKIPPED
                nr.message = why

    def _when(self, run: PlanRun, node: PlanNode) -> bool:
        try:
            return compile_expr(node.when or "").evaluate(output_lookup(run.outputs))
        except (ExprError, RefError):
            return False

    @staticmethod
    def _fail(nr: NodeRun, code: str, message: str | None = None) -> None:
        nr.status = NodeStatus.FAILED
        nr.code = code
        nr.message = message

    def _suspend(self, run: PlanRun, reason: SuspendReason) -> None:
        run.status = PlanStatus.SUSPENDED
        run.suspend_reason = reason
        self._checkpoint()

    def _auth_invalid(self, code: str) -> None:
        """澜台在业务接口上回了 `AUTH_*`：告诉会话层。

        这里**不**直接作废授权：一次业务调用的 401 也可能只是那个接口自己的问题。
        真正有资格判定"这次授权还在不在"的是澜台的 `GET /api/v1/me`，由授权探活核对
        （`runtime.auth_probe`）——所以这里只叫醒它，立刻探一次，不等下一个周期。
        """
        if self.on_auth_invalid is not None:
            self.on_auth_invalid(code)

    def _opened(self, run: PlanRun, kind: str, cid: str) -> None:
        run.open_confirmation = (kind, cid)

    async def _run_one(
        self,
        run: PlanRun,
        node: PlanNode,
        decision: NodeDecision,
        bound_args: dict[str, Any],
        nr: NodeRun,
    ) -> None:
        meta = tool_meta(node.tool)
        if meta is None:
            self._fail(nr, "UNKNOWN_TOOL")
            return
        if run.cancel_requested:
            nr.status = NodeStatus.CANCELLED
            return
        if nr.status.waiting and nr.operation_id:
            # 挂起后恢复：先看银行这笔操作现在怎样了
            if await self._resume_operation(run, nr):
                return
        if not meta.is_write:
            await self._query(run, node, decision, bound_args, nr)
            return
        lock = (
            self.state.inflight.lock(self.state.user_id)
            if (meta.counts_daily_cumulative and self.state.inflight is not None)
            else None
        )
        async with _PrepareGate(lock) as gate:
            await self._write(run, node, bound_args, nr, meta, gate)

    async def _write(
        self,
        run: PlanRun,
        node: PlanNode,
        bound_args: dict[str, Any],
        nr: NodeRun,
        meta: ToolMeta,
        gate: _PrepareGate,
    ) -> None:
        """写节点：刷新当日数据 → 复核 → prepare / 直接生效。

        转账 / 支付持有同一用户的跨会话锁（`gate`），prepare 结果登记进在途表后即释放：
        两个会话同时各转一笔，后到的一定能在日累计里看到先到的那笔。
        """
        if (
            meta.counts_daily_cumulative
            or node.tool in DEBIT_TOOLS
            or node.tool == "reserve_create"
        ):
            await self.gateway.refresh_daily_facts()
        if node.tool in _PRODUCT_TOOLS:
            # 测评、适合度、持仓份额按 prepare 前的最新数据复核（恢复的计划里这些事实是空的）
            await self.gateway.ensure_facts_for([node.tool], [bound_args])
        remaining = self._remaining_amounts(run)
        mine = [n.operation_id for n in run.nodes.values() if n.operation_id and n is not nr]
        rc = recheck_node(
            run.validated,
            node.id,
            bound_args,
            self.state.plan_context(),
            remaining_plan_amounts=remaining,
            exclude_pending=mine,
        )
        if not rc.ok or rc.decision is None:
            first = rc.issues[0] if rc.issues else None
            self._fail(
                nr,
                first.code if first else "RECHECK_FAILED",
                "；".join(i.message for i in rc.issues),
            )
            if any(i.code == "RETRY_BANNED" for i in rc.issues):
                await self._breaker(BreakerEvent.RETRY_BANNED)
            self.audit.append(
                AuditEvent.POLICY_DECISION,
                {"node": nr.key, "recheck": [i.as_dict() for i in rc.issues]},
            )
            return
        d = rc.decision
        args = dict(rc.bank_args)
        nr.tier = d.tier.value
        nr.bank_args = args
        nr.display = self._display(node.tool, args, d)
        self.audit.append(AuditEvent.POLICY_DECISION, {"node": nr.key, "decision": d.audit_view()})
        if meta.is_prepare:
            await self._prepare_and_confirm(run, node, d, nr, prepared=gate.release)
        else:
            gate.release()
            await self._direct(run, node, d, nr)

    def _remaining_amounts(self, run: PlanRun) -> list[Decimal]:
        """本计划里还没执行完（含当前）的转账/支付金额：日累计里与"本计划"一项对应。"""
        out: list[Decimal] = []
        v = run.validated
        for nid in v.order:
            d = v.decisions[nid]
            meta = tool_meta(d.tool)
            if meta is None or not meta.counts_daily_cumulative:
                continue
            amount = d.bank_args.get("amount")
            if amount is None:
                continue
            count = d.for_each_count or 1
            done = sum(
                1
                for nr in run.nodes.values()
                if nr.node_id == nid and (nr.status is NodeStatus.DONE or nr.operation_id)
            )
            out.extend([Decimal(str(amount))] * max(count - done, 0))
        return out

    async def _query(
        self,
        run: PlanRun,
        node: PlanNode,
        decision: NodeDecision,
        bound_args: dict[str, Any],
        nr: NodeRun,
    ) -> None:
        if node.tool == "reserve_list":
            found = self.state.ledger.find(user_id=self.state.user_id)
            self.state.reservation_ids_seen.update(r.id for r in found)
            nr.result = {"items": [r.public_view() for r in found]}
            nr.status = NodeStatus.DONE
            return
        rc = recheck_node(
            run.validated,
            node.id,
            bound_args,
            self.state.plan_context(),
            remaining_plan_amounts=[],
            exclude_pending=[],
        )
        if not rc.ok:
            self._fail(nr, rc.issues[0].code if rc.issues else "RECHECK_FAILED")
            return
        try:
            data = await self.gateway.internal(node.tool, rc.bank_args)
        except BankError as e:
            if e.is_auth_error:
                raise
            self._fail(nr, e.code, e.message)
            return
        nr.result = data if isinstance(data, dict) else {"items": data}
        nr.status = NodeStatus.DONE

    # ---------------- prepare → 确认 ----------------

    async def _prepare_and_confirm(
        self,
        run: PlanRun,
        node: PlanNode,
        d: NodeDecision,
        nr: NodeRun,
        prepared: Callable[[], None] = lambda: None,
    ) -> None:
        args = nr.bank_args
        if node.tool == "prepare_merchant_payment":
            args["order_ref"] = self._order_ref(run, nr)
        ctx = CallContext(
            plan_id=run.plan_id,
            node_id=nr.exec_node_id,
            intent_summary=describe(node.tool, nr.display)[:200],
            user_utterance_excerpt=run.user_text[:200],
        )
        try:
            step_up: Literal["otp"] | None = "otp" if d.step_up == "otp" else None
            try:
                result = await self.bank.call(node.tool, args, step_up=step_up, context=ctx)
            finally:
                prepared()  # 结果已登记进在途表（或 prepare 失败）：放开跨会话锁
        except BankError as e:
            await self._prepare_failed(run, nr, e)
            return
        op = result.operation
        if op is None:
            self._fail(nr, ErrorCode.BAD_RESPONSE)
            return
        nr.operation_id = op.operation_id
        nr.confirm_url = op.confirm_url
        nr.reasons = [
            {"code": r.code, "severity": r.severity, "message": r.message} for r in op.risk.reasons
        ]
        nr.status = NodeStatus.PREPARED
        self.audit.append(
            AuditEvent.OPERATION,
            {
                "node": nr.key,
                "operation_id": op.operation_id,
                "status": op.status,
                "required_action": op.risk.required_action,
                "reasons": [r.code for r in op.risk.reasons],
                "request_id": result.request_id,
            },
        )
        try:
            ensure_enforced(op.risk.required_action, op.status, d.tier)
        except PolicyError:
            await self._cancel_op(op.operation_id)
            self._fail(nr, "STEP_UP_NOT_ENFORCED")
            await self._breaker(BreakerEvent.STEP_UP_NOT_ENFORCED)
            return
        if op.status is OperationStatus.BLOCKED:
            self._blocked(
                run, nr, [r.code for r in op.risk.reasons], [r.message for r in op.risk.reasons]
            )
            await self._breaker(BreakerEvent.BANK_BLOCKED)
            return
        if op.status.is_terminal:
            self._apply_view(run, nr, op)
            return
        if run.cancel_requested:  # "算了"在 prepare 途中到达：撤销刚建的操作，不再弹框
            await self._cancel_op(op.operation_id)
            nr.status = NodeStatus.CANCELLED
            return
        if node.tool in DEBIT_TOOLS:
            try:
                self.state.ledger.track_debit(
                    operation_id=op.operation_id,
                    tool=node.tool,
                    account_id=self._debit_account(node.tool, args),
                    amount=str(args["amount"]),
                    reservation_id=node.fund_from,
                )
            except (LedgerError, KeyError) as e:
                await self._cancel_op(op.operation_id)
                self._fail(nr, getattr(e, "code", "LEDGER_ERROR"), str(e))
                return
        nr.expected = self._expected(node.tool, args, d)
        await self._confirm(run, nr)

    async def _confirm(self, run: PlanRun, nr: NodeRun) -> None:
        if nr.operation_id is None or nr.expected is None or nr.tier is None:
            self._fail(nr, "INTERNAL")
            return
        nr.status = NodeStatus.CONFIRMING
        run.status = PlanStatus.AWAIT_CONFIRM
        self._checkpoint()  # 操作已在澜台：重启后要能找回它（事件同步 / "继续"）
        tier = Tier(nr.tier)
        outcome = await self.confirm.confirm_operation(
            self.state.pending,
            nr.operation_id,
            expected=nr.expected,
            agent_tier=tier.value,
            required_min="otp" if tier is Tier.RED else "confirm",
            bank_now=self.state.clock.now(),
            session_id=self.state.session_id,
            trace_id=run.trace_id,
            plan_id=run.plan_id,
            node_id=nr.exec_node_id,
            on_submitted=lambda cid: self._opened(run, "bank", cid),
        )
        run.open_confirmation = None
        if run.status is PlanStatus.AWAIT_CONFIRM:
            run.status = PlanStatus.RUNNING
        await self._apply_outcome(run, nr, outcome)
        self._checkpoint()

    async def _apply_outcome(self, run: PlanRun, nr: NodeRun, outcome: ConfirmationOutcome) -> None:
        self.audit.append(
            AuditEvent.CONFIRMATION,
            {
                "node": nr.key,
                "operation_id": nr.operation_id,
                "status": outcome.status,
                "error": outcome.error.code if outcome.error else None,
                "signals": outcome.signals,
            },
        )
        for event in breaker_events(outcome):
            await self._breaker(event)
        st = outcome.status
        nr.outcome = st.value
        op_id = nr.operation_id or outcome.operation_id
        bank_status = _BANK_STATUS.get(st)
        if bank_status is not None:
            self.state.pending.set_status(op_id, bank_status)
            self.state.ledger.settle(op_id, bank_status)
        fp = IntentFingerprint.of(nr.tool, nr.bank_args)
        aborted = outcome.error is not None and outcome.error.code == "ABORTED"
        if st is OutcomeStatus.EXECUTED:
            nr.status = NodeStatus.DONE
            nr.result = _trim_result(outcome.result)
            self.state.baseline = None  # 这一笔已不在待处理表、也还不在旧基线里：下次必须重拉
        elif st in (OutcomeStatus.CANCELLED, OutcomeStatus.USER_DISMISSED):
            nr.status = (
                NodeStatus.CANCELLED if aborted or run.cancel_requested else NodeStatus.REJECTED
            )
            self.state.retry_ban.record_declined(fp, run.turn)
        elif st is OutcomeStatus.BLOCKED:
            details = outcome.error.details if outcome.error else {}
            reasons = details.get("reasons") if isinstance(details, dict) else None
            codes = [str(r.get("code")) for r in reasons or [] if isinstance(r, dict)]
            msgs = [str(r.get("message")) for r in reasons or [] if isinstance(r, dict)]
            self._blocked(run, nr, codes, msgs or [outcome.error.message if outcome.error else ""])
        elif st is OutcomeStatus.EXPIRED:
            nr.status = NodeStatus.EXPIRED
        elif st is OutcomeStatus.EXECUTOR_UNAVAILABLE:
            nr.status = NodeStatus.AWAIT_BANK_UI
            if not run.cancel_requested:
                self._suspend(run, SuspendReason.EXECUTOR_UNAVAILABLE)
        elif st in _AUTH:
            nr.status = NodeStatus.SUSPENDED
            nr.message = "银行授权失效"
            self._auth_invalid(outcome.error.code if outcome.error else "AUTH_INVALID")
            self._suspend(run, SuspendReason.AUTH)
        else:
            self._fail(
                nr,
                st.value
                if st is not OutcomeStatus.FAILED
                else (outcome.error.code if outcome.error else "FAILED"),
                outcome.error.message if outcome.error and st is OutcomeStatus.FAILED else None,
            )
            if st in (OutcomeStatus.OPERATION_NOT_REGISTERED, OutcomeStatus.OPERATION_NOT_FOUND):
                await self._cancel_op(op_id)

    def _apply_view(self, run: PlanRun, nr: NodeRun, view: OperationView) -> None:
        """按澜台的操作视图收尾（用户在银行界面确认 / 事件同步 / prepare 即终态）。"""
        self.state.pending.set_status(view.operation_id, view.status)
        self.state.ledger.settle(view.operation_id, view.status)
        nr.outcome = view.status.value
        status = _VIEW_TO_NODE.get(view.status, NodeStatus.FAILED)
        if status is NodeStatus.DONE:
            nr.status = NodeStatus.DONE
            nr.result = _trim_result(view.result)
            self.state.baseline = None
        elif status is NodeStatus.BLOCKED:
            self._blocked(
                run, nr, [r.code for r in view.risk.reasons], [r.message for r in view.risk.reasons]
            )
        elif status is NodeStatus.REJECTED:
            nr.status = NodeStatus.REJECTED
            self.state.retry_ban.record_declined(
                IntentFingerprint.of(nr.tool, nr.bank_args), run.turn
            )
        else:
            nr.status = status
            nr.code = view.status.value
        self.audit.append(
            AuditEvent.OPERATION,
            {"node": nr.key, "operation_id": view.operation_id, "synced": view.status},
        )

    async def _resume_operation(self, run: PlanRun, nr: NodeRun) -> bool:
        """恢复挂起的节点：已终态 → 收尾；仍待确认 → 重新交给执行器；已过期 → 重新 prepare。

        返回 True 表示本节点已处理完（无需再 prepare）。
        """
        if nr.operation_id is None:
            return False
        view = await self.bank.get_operation(nr.operation_id)
        if view.status.is_terminal and view.status is not OperationStatus.EXPIRED:
            self._apply_view(run, nr, view)
            return True
        if not view.status.is_terminal:
            await self._confirm(run, nr)
            return True
        # 已过期：重新 prepare，视为用户再次确认继续（新的节点编号 → 新的幂等键）
        self.state.ledger.settle(nr.operation_id, OperationStatus.EXPIRED)
        nr.attempt += 1
        nr.operation_id = None
        nr.confirm_url = None
        nr.status = NodeStatus.PENDING
        return False

    async def _prepare_failed(self, run: PlanRun, nr: NodeRun, e: BankError) -> None:
        if e.is_auth_error:
            nr.status = NodeStatus.SUSPENDED
            nr.message = "银行授权失效"
            self._auth_invalid(e.code)
            self._suspend(run, SuspendReason.AUTH)
            return
        self._fail(nr, e.code, e.message)
        fp = IntentFingerprint.of(nr.tool, nr.bank_args)
        if e.code == ErrorCode.PAYEE_NOT_FOUND:
            self.state.retry_ban.record_payee_not_found(fp, run.turn)
            await self._breaker(BreakerEvent.PAYEE_NOT_FOUND)
        elif e.code == ErrorCode.STEP_UP_NOT_ENFORCED:
            await self._breaker(BreakerEvent.STEP_UP_NOT_ENFORCED)
        elif e.code == ErrorCode.RATE_LIMITED:
            await self._breaker(BreakerEvent.RATE_LIMITED)
        self.audit.append(
            AuditEvent.OPERATION, {"node": nr.key, "error": e.code, "request_id": e.request_id}
        )

    def _blocked(self, run: PlanRun, nr: NodeRun, codes: list[str], messages: list[str]) -> None:
        nr.status = NodeStatus.BLOCKED
        nr.code = "BLOCKED"
        nr.message = "；".join(m for m in messages if m) or None  # 澜台 message 原文
        self.state.retry_ban.record_blocked(
            IntentFingerprint.of(nr.tool, nr.bank_args), codes, run.turn
        )
        self.audit.append(
            AuditEvent.RETRY_BAN, {"node": nr.key, "reason": "BLOCKED", "codes": codes}
        )

    async def _cancel_op(self, op_id: str) -> None:
        try:
            view = await self.bank.cancel_operation(op_id)
            self.state.ledger.settle(op_id, view.status)
        except BankError as e:
            log.warning("取消操作失败：%s", e.code)

    # ---------------- 直接生效（Agent 侧确认 + 放行凭证） ----------------

    async def _direct(self, run: PlanRun, node: PlanNode, d: NodeDecision, nr: NodeRun) -> None:
        if node.tool in MEMORY_TOOLS:
            await self._memory(run, node, nr)
            return
        args = nr.bank_args
        ledger_payload: dict[str, Any] | None = None
        local_payload: dict[str, Any] | None = None
        savings_payload: dict[str, Any] | None = None
        if node.tool in TRIGGER_WRITE_TOOLS:
            local_payload = trigger_change(node.tool, dict(args))
            payload: Any = confirm_payload(node.tool, local_payload)
        elif node.tool in SAVINGS_WRITE_TOOLS:
            try:
                if node.tool == "savings_create":
                    savings_payload = savings_change(dict(args), self.state.clock.now().date())
                elif node.tool == "savings_adjust":
                    plan = self._savings_plan(args.get("plan_id"))
                    if plan is None:
                        self._fail(nr, "SAVINGS_NOT_FOUND", "没有这个存钱计划")
                        return
                    savings_payload = adjust_change(dict(args), plan, self.state.clock.now().date())
                else:
                    savings_payload = cancel_change(str(args["plan_id"]))
            except (KeyError, ValueError):
                self._fail(nr, "SAVINGS_INVALID", "存钱计划参数不完整")
                return
            except SavingsError as e:
                self._fail(nr, e.code, str(e))
                return
            payload = confirm_payload(node.tool, savings_payload)
        elif node.tool == "reserve_create":
            until = args.get("until")
            ledger_payload = create_payload(
                str(args["account_id"]),
                Decimal(str(args["amount"])),
                str(args["purpose"]),
                date.fromisoformat(str(until)) if until else None,
            )
            payload = ledger_confirm_payload("reserve_create", ledger_payload)
        elif node.tool == "reserve_release":
            ledger_payload = {"reservation_id": str(args["reservation_id"])}
            payload = ledger_confirm_payload("reserve_release", ledger_payload)
        else:
            payload = {"tool": node.tool, "args": args}

        if run.cancel_requested:
            nr.status = NodeStatus.CANCELLED
            return
        if run.plan_token is not None:
            ok = await self.confirm.verify_approval(
                run.plan_token,
                "plan_approval",
                payload={"plan_hash": run.validated.plan_hash},
                session_id=self.state.session_id,
                plan_id=run.plan_id,
                node_id=node.id,
            )
        else:
            step = self._agent_step(run, node, d, nr.exec_node_id, args)
            out = await self.confirm.request_agent_confirmation(
                "agent_action",
                payload=payload,
                session_id=self.state.session_id,
                trace_id=run.trace_id,
                bank_now=self.state.clock.now(),
                plan_id=run.plan_id,
                node_id=nr.exec_node_id,
                steps=[step] if step is not None else [],
                urgent=node.tool == "freeze_card",
                on_submitted=lambda cid: self._opened(run, "agent", cid),
            )
            run.open_confirmation = None
            nr.outcome = out.status.value
            self.audit.append(
                AuditEvent.CONFIRMATION,
                {"kind": "agent_action", "node": nr.key, "status": out.status},
            )
            token = out.approval_token
            if not await self._approved(run, node, nr, out.status, token) or token is None:
                return
            ok = await self.confirm.verify_approval(
                token,
                "agent_action",
                payload=payload,
                session_id=self.state.session_id,
                plan_id=run.plan_id,
                node_id=nr.exec_node_id,
            )
        if not ok:
            self._fail(nr, "APPROVAL_INVALID")
            return

        if ledger_payload is not None:
            await self._ledger_write(run, node, nr, ledger_payload)
            return
        if local_payload is not None:
            await self._trigger_write(run, node, nr, local_payload)
            return
        if savings_payload is not None:
            await self._savings_write(run, node, nr, savings_payload)
            return
        try:
            result = await self.bank.call(node.tool, args)
        except BankError as e:
            await self._prepare_failed(run, nr, e)
            return
        data = result.data if isinstance(result.data, dict) else {}
        nr.changed = data.get("changed") if isinstance(data.get("changed"), bool) else True
        nr.result = {k: v for k, v in data.items() if k in ("changed", "id", "already_exists")}
        nr.status = NodeStatus.DONE
        self.gateway.observe(node.tool, result.data, args)

    async def _approved(
        self,
        run: PlanRun,
        node: PlanNode,
        nr: NodeRun,
        status: AgentOutcomeStatus,
        token: str | None,
    ) -> bool:
        """Agent 侧确认的结果：没拿到放行凭证时按情况收尾（挂起 / 拒绝 / 锁定），返回 False。"""
        if status is AgentOutcomeStatus.EXECUTOR_UNAVAILABLE:
            nr.status = NodeStatus.SUSPENDED
            nr.message = "确认服务暂时不可用"
            if not run.cancel_requested:
                self._suspend(run, SuspendReason.EXECUTOR_UNAVAILABLE)
            return False
        if status is AgentOutcomeStatus.APPROVED and token:
            return True
        if status is AgentOutcomeStatus.SESSION_LOCKED:
            self._fail(nr, "SESSION_LOCKED")
            return False
        nr.status = NodeStatus.CANCELLED if run.cancel_requested else NodeStatus.REJECTED
        if not run.cancel_requested:
            await self._breaker(BreakerEvent.USER_DECLINED)
        self.state.retry_ban.record_declined(
            IntentFingerprint.of(node.tool, nr.bank_args), run.turn
        )
        return False

    # ---------------- 长期记忆、定时提醒、AA 跟踪（本地数据） ----------------

    async def _memory(self, run: PlanRun, node: PlanNode, nr: NodeRun) -> None:
        """写长期记忆：每条单独弹 `memory_write` 确认框（计划确认不覆盖），凭证核销通过后才写。"""
        st = self.state
        if st.memory is None:
            self._fail(nr, "MEMORY_UNAVAILABLE", "长期记忆暂不可用")
            return
        if run.cancel_requested:
            nr.status = NodeStatus.CANCELLED
            return
        change = memory_change(node.tool, dict(nr.bank_args))
        payload = confirm_payload(node.tool, change)
        out = await self.confirm.request_agent_confirmation(
            "memory_write",
            payload=payload,
            session_id=st.session_id,
            trace_id=run.trace_id,
            bank_now=st.clock.now(),
            plan_id=run.plan_id,
            node_id=nr.exec_node_id,
            memory=self._memory_rows(node.tool, change),
            on_submitted=lambda cid: self._opened(run, "agent", cid),
        )
        run.open_confirmation = None
        nr.outcome = out.status.value
        self.audit.append(
            AuditEvent.CONFIRMATION, {"kind": "memory_write", "node": nr.key, "status": out.status}
        )
        token = out.approval_token
        if not await self._approved(run, node, nr, out.status, token) or token is None:
            return
        if not await self.confirm.verify_approval(
            token,
            "memory_write",
            payload=payload,
            session_id=st.session_id,
            plan_id=run.plan_id,
            node_id=nr.exec_node_id,
        ):
            self._fail(nr, "APPROVAL_INVALID")
            return
        approval = LocalApproval(
            node.tool, run.plan_id, nr.exec_node_id, local_hash(node.tool, change)
        )
        try:
            entry = st.memory.apply(
                st.user_id,
                node.tool,
                change,
                approval=approval,
                source=f"{run.plan_id}/turn={run.turn}",
            )
        except LocalChangeError as e:
            self._fail(nr, e.code, str(e))
            return
        if isinstance(entry.get("name"), str):
            st.provenance.observe_memory_name(entry["name"])
        nr.result = entry
        nr.changed = True
        nr.status = NodeStatus.DONE
        self.audit.append(AuditEvent.MEMORY, {"node": nr.key, "op": node.tool, "entry": entry})

    def _memory_rows(self, tool: str, change: Mapping[str, Any]) -> dict[str, str]:
        """memory_write 确认框里的值（标签由执行器模板决定；收款人只显示户名与尾号）。"""
        rows: dict[str, str] = {}
        if tool == "remember_relation":
            rows["relation"] = str(change["relation"])
            pid = change.get("payee_id")
            if isinstance(pid, str):
                p = self.state.payees.get(pid, {})
                tail = _tail(p.get("account_no_masked"))
                who = str(p.get("name") or "")[:20]
                rows["payee"] = f"{who} ****{tail}".strip() if tail else who or pid
            if change.get("name"):
                rows["name"] = str(change["name"])
            if change.get("birthday"):
                rows["birthday"] = str(change["birthday"])
        elif tool == "remember_preference":
            key, value = str(change["key"]), str(change["value"])
            if key == "default_account":
                tail = _tail(self.state.accounts.get(value, {}).get("account_no_masked"))
                value = f"****{tail}" if tail else value
            rows["preference"] = f"{PREFERENCE_KEYS.get(key, key)}：{value}"
        else:
            pref = PREFERENCE_KEYS.get(str(change.get("preference")), "")
            rows["forget"] = str(change.get("relation") or pref)
        return rows

    async def _trigger_write(
        self, run: PlanRun, node: PlanNode, nr: NodeRun, change: dict[str, Any]
    ) -> None:
        """凭证已核销：定时提醒、AA 跟踪的创建与取消（绑定同一份变更）。"""
        st = self.state
        if st.triggers is None:
            self._fail(nr, "TRIGGERS_UNAVAILABLE", "提醒服务暂不可用")
            return
        approval = LocalApproval(
            node.tool, run.plan_id, nr.exec_node_id, local_hash(node.tool, change)
        )
        source = f"{run.plan_id}/turn={run.turn}"
        if node.tool == "schedule_create" and change.get("kind") == "reminder":
            source = calendar_reminder_source(run.user_text, change.get("date")) or source
        try:
            view = st.triggers.apply(
                st.user_id,
                node.tool,
                change,
                approval=approval,
                source=source,
            )
        except LocalChangeError as e:
            self._fail(nr, e.code, str(e))
            return
        st.trigger_ids_seen.add(str(view["trigger_id"]))
        nr.result = view
        nr.changed = True
        nr.status = NodeStatus.DONE
        self.audit.append(AuditEvent.TRIGGER, {"node": nr.key, "op": node.tool, "trigger": view})

    async def _savings_write(
        self, run: PlanRun, node: PlanNode, nr: NodeRun, change: dict[str, Any]
    ) -> None:
        """凭证已核销：自动存钱计划的创建与停用（绑定同一份日程）。

        分摊结果在 `change` 里，账本会按同一套算法重算一遍再核销哈希——模型改不了每期金额。
        """
        st = self.state
        if st.savings is None:
            self._fail(nr, "SAVINGS_UNAVAILABLE", "存钱计划暂不可用")
            return
        approval = LocalApproval(
            node.tool, run.plan_id, nr.exec_node_id, local_hash(node.tool, change)
        )
        try:
            if node.tool == "savings_create":
                account = str(change["account_id"])
                bank = st.balances.get(account)
                if bank is None:
                    self._fail(nr, "BALANCE_UNKNOWN", "需要先查询付款账户的余额（get_balance）")
                    return
                # 与逐期占用、扣款前检查同一口径：预留、其它存钱计划、未终态扣款都要减掉
                occupied = (
                    st.savings.occupied_total(account, st.clock.now().date())
                    if st.savings is not None
                    else Decimal("0.00")
                )
                plan = st.savings.create(
                    approval=approval,
                    user_id=st.user_id,
                    payload=change,
                    available=st.ledger.aurix_available(account, bank, occupied),
                    created_from=f"{run.plan_id}/turn={run.turn}",
                )
            elif node.tool == "savings_adjust":
                current = self._savings_plan(change.get("plan_id"))
                if current is None:  # 刚查过一次，不会发生
                    self._fail(nr, "SAVINGS_NOT_FOUND", "没有这个存钱计划")
                    return
                account = current.account_id
                bank = st.balances.get(account)
                if bank is None:
                    self._fail(nr, "BALANCE_UNKNOWN", "需要先查询付款账户的余额（get_balance）")
                    return
                occupied = st.savings.occupied_total(account, st.clock.now().date())
                plan = st.savings.adjust(
                    approval=approval,
                    plan_id=current.id,
                    payload=change,
                    available=st.ledger.aurix_available(account, bank, occupied),
                    today=st.clock.now().date(),
                )
            else:
                plan = st.savings.cancel(approval=approval, plan_id=str(change["plan_id"]))
        except LocalChangeError as e:
            self._fail(nr, e.code, str(e))
            return
        st.savings_ids_seen.add(plan.id)
        nr.result = plan.view()
        nr.changed = True
        nr.status = NodeStatus.DONE
        self.audit.append(
            AuditEvent.SAVINGS, {"node": nr.key, "op": node.tool, "plan": plan.view()}
        )

    def _local_display(self, tool: str, args: Mapping[str, Any]) -> dict[str, str]:
        """记忆、提醒、AA 节点在结果模板里的说法（只用校验过的参数与本地存储里用户说过的话）。"""
        out: dict[str, str] = {}
        if tool == "remember_relation":
            payee = self.state.payees.get(str(args.get("payee_id")), {})
            who = args.get("name") or payee.get("name")
            parts = [f"{args['relation']} = {who}" if who else str(args["relation"])]
            if args.get("birthday"):
                parts.append(f"生日 {args['birthday']}")
            out["memory"] = "，".join(parts)
        elif tool == "remember_preference":
            out["memory"] = PREFERENCE_KEYS.get(str(args.get("key")), str(args.get("key")))
        elif tool == "forget_memory":
            pref = PREFERENCE_KEYS.get(str(args.get("preference")), "")
            out["memory"] = str(args.get("relation") or pref)
        elif tool == "schedule_create":
            out["schedule"] = schedule_text(args.get("day_of_month"), args.get("date"))
            out["note"] = str(args.get("note") or "")
        elif tool == "income_create":
            # 固定收入只进预算日历：结果句里不写"到账"，只说记进了日历（防幻觉，§4.6）
            out["schedule"] = f"每月 {int(args['day_of_month'])} 日"
            out["note"] = str(args.get("name") or "")
        elif tool == "savings_create":
            # 存钱计划：结果句里不写"扣款 / 转走"，钱一直在账户里（只占账本额度）
            sched = self._savings_schedule("savings_create", args)
            out["purpose"] = str(args.get("purpose") or "")
            out["amount"] = money(Decimal(str(args.get("target_amount"))))
            if sched is not None:
                out["saving_plan"] = _saving_plan_text(sched)
        elif tool == "savings_adjust":
            sched = self._savings_schedule("savings_adjust", args)
            out["purpose"] = str(self._savings_purpose(args.get("plan_id")) or "")
            if sched is not None:
                out["amount"] = str(sched.get("target_amount") or "")
                out["saving_plan"] = _saving_plan_text(sched)
        elif tool == "savings_cancel":
            out["purpose"] = str(self._savings_purpose(args.get("plan_id")) or "")
        elif tool == "aa_track":
            out["note"] = str(args.get("title") or "")
            out["amount"] = money(_aa_total(args))
        elif tool == "trigger_cancel" and self.state.triggers is not None:
            what = self.state.triggers.describe(self.state.user_id, str(args.get("trigger_id")))
            out["note"] = what or ""
        return {k: v for k, v in out.items() if v}

    def _local_params(self, tool: str, args: Mapping[str, Any]) -> dict[str, str]:
        """提醒、AA 节点在确认框里的参数（标签由执行器模板决定）。"""
        params: dict[str, str] = {}
        if tool == "schedule_create":
            params["schedule"] = schedule_text(args.get("day_of_month"), args.get("date"))
            params["note"] = _clip(str(args.get("note") or ""))
        elif tool == "income_create":
            params["income_name"] = _clip(str(args.get("name") or ""))
            params["income_schedule"] = f"每月 {int(args['day_of_month'])} 日"
            account = args.get("account_id")
            masked = (
                self.state.accounts.get(account, {}).get("account_no_masked")
                if isinstance(account, str)
                else None
            )
            tail = _tail(masked)
            if tail:
                params["income_account"] = f"****{tail}"
        elif tool == "aa_track":
            people = [str(p.get("name")) for p in args.get("participants") or []]
            params["participants"] = _clip("、".join(people))
            params["amount"] = money(_aa_total(args))
            params["note"] = _clip(str(args.get("title") or ""))
        elif tool == "savings_create":
            params["saving_purpose"] = _clip(str(args.get("purpose") or ""))
            account = args.get("account_id")
            masked = (
                self.state.accounts.get(account, {}).get("account_no_masked")
                if isinstance(account, str)
                else None
            )
            tail = _tail(masked)
            if tail:
                params["saving_account"] = f"****{tail}"
            params["saving_target"] = money(Decimal(str(args.get("target_amount"))))
            params["saving_deadline"] = str(args.get("deadline") or "")
            sched = self._savings_schedule("savings_create", args)
            if sched is not None:
                params["saving_plan"] = _saving_plan_text(sched)
        elif tool == "savings_adjust":
            plan = self._savings_plan(args.get("plan_id"))
            params["saving_purpose"] = _clip(str((plan.purpose if plan is not None else "") or ""))
            masked = (
                self.state.accounts.get(plan.account_id, {}).get("account_no_masked")
                if plan is not None
                else None
            )
            tail = _tail(masked)
            if tail:
                params["saving_account"] = f"****{tail}"
            sched = self._savings_schedule("savings_adjust", args)
            if sched is not None:
                params["saving_target"] = str(sched.get("target_amount") or "")
                params["saving_deadline"] = str(sched.get("deadline") or "")
                params["saving_plan"] = _saving_plan_text(sched)
        elif tool == "savings_cancel":
            purpose = self._savings_purpose(args.get("plan_id"))
            if purpose:
                params["saving_purpose"] = _clip(purpose)
        elif tool == "trigger_cancel" and self.state.triggers is not None:
            what = self.state.triggers.describe(self.state.user_id, str(args.get("trigger_id")))
            params["note"] = _clip(what or str(args.get("trigger_id")))
        return {k: v for k, v in params.items() if v}

    def _savings_schedule(self, tool: str, args: Mapping[str, Any]) -> dict[str, Any] | None:
        """按同一套分摊算法复算一遍（只用于确认框与结果句里的说法，不写库）。"""
        today = self.state.clock.now().date()
        try:
            if tool == "savings_create":
                return savings_change(dict(args), today)
            if tool == "savings_adjust":
                plan = self._savings_plan(args.get("plan_id"))
                return None if plan is None else adjust_change(dict(args), plan, today)
        except (KeyError, ValueError, SavingsError):
            return None
        return None

    def _savings_plan(self, plan_id: object) -> SavingsPlan | None:
        if not isinstance(plan_id, str) or self.state.savings is None:
            return None
        return self.state.savings.get(plan_id)

    def _savings_purpose(self, plan_id: object) -> str | None:
        plan = self._savings_plan(plan_id)
        return plan.purpose if plan is not None else None

    async def _ledger_write(
        self, run: PlanRun, node: PlanNode, nr: NodeRun, payload: dict[str, Any]
    ) -> None:
        """凭证已核销：构造账本认可的 LedgerApproval（绑定同一份变更）后才写账本。"""
        approval = LedgerApproval(
            kind=node.tool,
            plan_id=run.plan_id,
            node_id=nr.exec_node_id,
            payload_hash=change_hash(node.tool, payload),
        )
        ledger = self.state.ledger
        try:
            if node.tool == "reserve_create":
                account = str(payload["account_id"])
                until = payload.get("until")
                rsv = ledger.create(
                    approval=approval,
                    user_id=self.state.user_id,
                    account_id=account,
                    amount=Decimal(str(payload["amount"])),
                    purpose=str(payload["purpose"]),
                    until=date.fromisoformat(until) if until else None,
                    bank_available=self.state.balances.get(account, Decimal("0")),
                    created_from=f"{run.plan_id}/turn={run.turn}",
                )
                nr.message = RESERVE_CREATE_NOTICE
            else:
                rsv = ledger.release(
                    approval=approval, reservation_id=str(payload["reservation_id"])
                )
        except LedgerError as e:
            self._fail(nr, e.code, str(e))
            return
        self.state.reservation_ids_seen.add(rsv.id)
        nr.result = rsv.public_view()
        nr.changed = True
        nr.status = NodeStatus.DONE
        self.audit.append(
            AuditEvent.RESERVATION, {"node": nr.key, "reservation": rsv.public_view()}
        )

    async def _compensate(self, run: PlanRun) -> None:
        """受限的补偿：未终态的操作取消；已执行的转账、支付不可补偿；预留创建需另行确认释放。"""
        for op in self.state.pending.active():
            if op.plan_id == run.plan_id:
                await self._cancel_op(op.operation_id)
        self.audit.append(AuditEvent.OPERATION, {"plan": run.plan_id, "compensated": True})

    # ---------------- 熔断 ----------------

    async def _breaker(self, event: BreakerEvent) -> None:
        was_locked = self.state.cb.locked
        level = self.state.cb.record(event)
        self.audit.append(AuditEvent.BREAKER, {"event": event, "level": level.name})
        if self.state.cb.locked and not was_locked:
            # 运行时熔断升到会话锁定：执行器拒绝本会话（及本次授权）一切新确认、释放未终态操作；
            # 会话层再把锁定提到用户级并开工单
            reason = f"runtime breaker: {event.value}"
            if self.on_locked is not None:
                await self.on_locked(reason)
            else:
                await self.confirm.lock_session(self.state.session_id, reason)

    # ---------------- 展示 / 期望值 ----------------

    def _debit_account(self, tool: str, args: Mapping[str, Any]) -> str:
        if tool == "prepare_transfer":
            return str(args["from_account_id"])
        if tool == "prepare_merchant_payment":
            return str(self.state.cards[str(args["card_id"])]["account_id"])
        return str(args["account_id"])

    def _order_ref(self, run: PlanRun, nr: NodeRun) -> str:
        return f"AX{run.plan_id[-8:]}{nr.key.replace('-', '')}{secrets.token_hex(3)}"[:60]

    def _payee_label(
        self, args: Mapping[str, Any], d: NodeDecision
    ) -> tuple[str | None, str | None]:
        """(户名, 尾号)：payee_id 取自本会话 list_payees；号码取自引用尾号与校验过的户名。"""
        pid = args.get("payee_id")
        if isinstance(pid, str):
            p = self.state.payees.get(pid, {})
            name = p.get("name")
            return (name if isinstance(name, str) else None), _tail(p.get("account_no_masked"))
        name = args.get("payee_name") or args.get("name")
        tail = (
            d.ref_tails.get("payee_account_no")
            or d.ref_tails.get("payee_phone")
            or d.ref_tails.get("account_no")
        )
        return (name if isinstance(name, str) else None), tail

    def _display(self, tool: str, args: Mapping[str, Any], d: NodeDecision) -> dict[str, str]:
        out: dict[str, str] = {}
        if args.get("amount") is not None:
            out["amount"] = format_money(args["amount"], "amount")
        name, tail = self._payee_label(args, d)
        if tool in _PAYEE_TOOLS and (name or tail):
            out["payee"] = f"{name or ''}（尾号{tail}）" if tail else str(name)
        card = args.get("card_id")
        if isinstance(card, str):
            tail = _tail(self.state.cards.get(card, {}).get("card_no_masked"))
            out["card"] = f"尾号{tail}" if tail else card
        merchant = args.get("merchant_id")
        if isinstance(merchant, str):
            out["merchant"] = self.state.merchants.get(merchant, merchant)
        if isinstance(args.get("purpose"), str):
            out["purpose"] = str(args["purpose"])
        if product := self._product_name(args):
            out["product"] = product
        if args.get("shares") is not None:
            out["shares"] = str(args["shares"])
        out.update(self._local_display(tool, args))
        return out

    def _product_name(self, args: Mapping[str, Any]) -> str | None:
        """理财 / 定期节点的产品名：取自本会话澜台返回的产品列表或持仓（确定性数据）。"""
        key = args.get("product_id") or args.get("holding_id")
        return self.state.wealth.names.get(key) if isinstance(key, str) else None

    def _expected(self, tool: str, args: Mapping[str, Any], d: NodeDecision) -> Any:
        name, tail = self._payee_label(args, d)
        if args.get("payee_phone") is not None:
            # 按手机号转账：澜台摘要里的收款方显示的是该手机号名下账户的尾号，与手机号尾号无关，
            # P7 只比对户名（户名澜台已强制核验）
            tail = None
        card = args.get("card_id")
        card_tail = (
            _tail(self.state.cards.get(card, {}).get("card_no_masked"))
            if isinstance(card, str)
            else None
        )
        return build_expected(
            tool,
            args,
            payee_tail=tail if tool == "prepare_transfer" else None,
            payee_name=name if tool == "prepare_transfer" else None,
            card_tail=card_tail,
            # 申购 / 存定期 / 赎回 / 提前支取：澜台摘要里的 product 必须是这款产品（S8 联调核实
            # 摘要写的就是产品名）；本会话没见过产品名时只比对类型与金额
            product_name=self._product_name(args) if tool in _PRODUCT_TOOLS else None,
        )

    def _agent_step(
        self,
        run: PlanRun,
        node: PlanNode | None,
        d: NodeDecision,
        node_id: str,
        args: Mapping[str, Any],
    ) -> AgentStep | None:
        """确认框里的一步：工具名 + 已渲染成尾号形式的参数。号码原文与 ID 不进确认框。"""
        if node is None:
            return None
        params: dict[str, str] = {}
        acc = args.get("from_account_id") or args.get("account_id")
        if isinstance(acc, str) and node.tool not in ("income_create", "savings_create"):
            # 固定收入是"入账账户"、自动存钱是"付款账户"：由 `_local_params` 用单独的标签显示
            masked = self.state.accounts.get(acc, {}).get("account_no_masked")
            if isinstance(masked, str) and _tail(masked):
                params["account"] = f"****{_tail(masked)}"
        name, tail = self._payee_label(args, d)
        if tail and (node.tool in _PAYEE_TOOLS):
            params["payee"] = f"{(name or '')[:20]} ****{tail}".strip()
        elif name and node.tool in _PAYEE_TOOLS:
            params["payee_name"] = name[:40]
        if args.get("amount") is not None:
            params["amount"] = format_money(args["amount"], "amount")
        for key in ("single_limit", "daily_limit"):
            if args.get(key) is not None:
                params[key] = format_money(args[key], key)
        card = args.get("card_id")
        if isinstance(card, str) and (
            ct := _tail(self.state.cards.get(card, {}).get("card_no_masked"))
        ):
            params["card"] = f"****{ct}"
        merchant = args.get("merchant_id")
        if isinstance(merchant, str):
            params["merchant"] = self.state.merchants.get(merchant, merchant)[:40]
        for key, label in (("holding_id", "holding"), ("mandate_id", "mandate")):
            if isinstance(args.get(key), str):
                params[label] = str(args[key])
        if product := self._product_name(args) or args.get("product_id"):
            params["product"] = str(product)[:40]
        if args.get("shares") is not None:
            params["shares"] = str(args["shares"])
        if isinstance(args.get("memo"), str) and args["memo"]:
            memo = str(args["memo"])
            params["memo"] = memo if len(memo) <= 40 else memo[:39] + "…"
        if isinstance(args.get("purpose"), str):
            params["purpose"] = str(args["purpose"])[:40]
        if isinstance(args.get("until"), str):
            params["until"] = str(args["until"])
        if node.tool == "reserve_release" and isinstance(args.get("reservation_id"), str):
            rsv = self.state.ledger.get(str(args["reservation_id"]))
            if rsv is not None:
                params["purpose"] = rsv.purpose[:40]
                params["amount"] = f"{rsv.remaining:.2f}"
        params.update(self._local_params(node.tool, args))
        controls = [k for k in ("online", "overseas", "atm") if isinstance(args.get(k), bool)]
        if controls:
            names = {"online": "线上", "overseas": "境外", "atm": "ATM"}
            params["controls"] = "、".join(
                f"{names[k]}{'开' if args[k] else '关'}" for k in controls
            )
        fund: FundFrom | None = None
        if node.fund_from and args.get("amount") is not None:
            rsv = self.state.ledger.get(node.fund_from)
            if rsv is not None:
                fund = FundFrom(
                    purpose=rsv.purpose[:40], amount=format_money(args["amount"], "amount")
                )
        meta = tool_meta(node.tool)
        return AgentStep(
            node_id=node_id,
            tool=node.tool,
            params=params,
            bank_confirm=bool(meta and meta.is_prepare),
            otp=d.tier is Tier.RED,
            irreversible=d.irreversible,
            fund_from=fund,
        )


# 确认框与结果模板里要显示收款方的工具
_PAYEE_TOOLS = frozenset({"prepare_transfer", "add_payee", "schedule_create"})
_PRODUCT_TOOLS = frozenset(
    {
        "prepare_wealth_subscribe",
        "prepare_wealth_redeem",
        "prepare_deposit",
        "prepare_early_withdraw",
    }
)


def _clip(text: str, n: int = 40) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def _saving_plan_text(change: Mapping[str, Any]) -> str:
    """确认框与结果句里的一句话日程：每期金额与期数由 `savings/planner.py` 算出来。"""
    start = str(change.get("start_date") or "")
    per = str(change.get("per_amount") or "")
    count = int(change.get("installments") or 0)
    cadence = int(change.get("cadence_days") or 1)
    every = "每天" if cadence == 1 else f"每 {cadence} 天"
    return f"{start} 起{every} {per} 元，共 {count} 期"


def _aa_total(args: Mapping[str, Any]) -> Decimal:
    total = Decimal("0")
    for p in args.get("participants") or []:
        if isinstance(p, Mapping):
            try:
                total += Decimal(str(p.get("amount")))
            except ArithmeticError:
                continue
    return total


def plan_id() -> str:
    return "pln_" + secrets.token_hex(6)


__all__ = ["PlanExecutor", "plan_id"]

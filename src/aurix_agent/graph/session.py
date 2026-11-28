"""一个会话的编排（`docs/Agent详细设计.md` §3）：

    用户消息 → ingress（规范化 · 号码换成引用 · 验证码打码 · 注入/反诈检测 · 熔断）
             → router（算了 / 继续 / 转人工 / 新请求）
             → agent_loop（大模型 ⇄ tool_gateway，只读）
             → plan_check（校验 · 分级 · 日累计 · 重试禁令）
             → plan_executor（确定性，无大模型；按需 prepare → 确认执行器）
             → compose（模板 + 数字溯源 + 状态词白名单 + 引用渲染）→ 回复

不使用 LangGraph：确认的"中断"由确认执行器的长轮询承担，计划状态（`PlanRun`）由本模块保存；
执行器是普通的协程，计划进行中用户还可以发消息（"算了"中断，其它问题只读回答）。
配了 `SessionStore` 时，每轮结束与计划的关键状态变化都把会话快照加密落盘，运行时重启后由
`restore` 恢复（`graph/persist.py`）。

一个 `trace_id` 贯穿一轮：用户原话 → ingress → 大模型调用 → 工具网关 → 计划与校验 → 分级与日累计
→ 确认 → 澜台 `request_id` / `operation_id` → 回复（`audit.trace(trace_id)` 可回放）。
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any

from aurix_agent.audit import AuditEvent, AuditLog, current_trace_id, new_trace_id, trace_scope
from aurix_agent.audit.witness import AuditWitness
from aurix_agent.bank import BankClient, BankError
from aurix_agent.compose.grounding import (
    SERVICE_NUMBERS,
    Evidence,
    GroundingIssue,
    check_reply,
    claim_issues,
    defer_issues,
    feedback,
)
from aurix_agent.compose.markers import strip_markers
from aurix_agent.compose.templates import (
    ANSWER_DROPPED_TEXT,
    AUTH_TEXT,
    CHITCHAT_TEXT,
    EMPTY_REPLY_TEXT,
    FRAUD_CAUTION_TEXT,
    FRAUD_REPLY_TEXT,
    FRAUD_TICKET_TEXT,
    GROUNDING_FALLBACK,
    HANDOFF_TEXT,
    IDENTITY_TEXT,
    INTERRUPTED_TEXT,
    LLM_DOWN_TEXT,
    LOCKED_TEXT,
    LOOP_EXHAUSTED_TEXT,
    OUT_OF_SCOPE_TEXT,
    PLAN_CANCELLED_TEXT,
    PRIVACY_TEXT,
    UNLOCK_HINT,
    describe,
    node_line,
    plan_header,
)
from aurix_agent.confirm_client import ConfirmClient
from aurix_agent.graph.context import RECENT_TURNS, active_reservations
from aurix_agent.graph.gateway import ToolGateway, audit_repairs
from aurix_agent.graph.history import HistoryStore
from aurix_agent.graph.loop import AgentLoop, LoopResult, PlanCheck
from aurix_agent.graph.persist import SessionStore, restore_session
from aurix_agent.graph.router import Route, asks_query, classify, reasserts
from aurix_agent.graph.runner import PlanExecutor, plan_id
from aurix_agent.graph.state import (
    NodeStatus,
    PlanRun,
    PlanStatus,
    SessionState,
    SuspendReason,
    Turn,
)
from aurix_agent.graph.tools import strip_nulls
from aurix_agent.ingress.fraud import FRAUD_NOTICE, FraudResult, detect_fraud
from aurix_agent.ingress.guard import NOTICE_BYPASS, NOTICE_INJECTION, GuardResult, scan_user_text
from aurix_agent.ingress.pipeline import ingest_text
from aurix_agent.ingress.scope import scan_scope
from aurix_agent.llm import LLMClient
from aurix_agent.memory import MemoryStore
from aurix_agent.plan import PlanIssue, PlanSchemaError, parse_plan, validate_plan
from aurix_agent.policy import BreakerEvent, IntentFingerprint, tool_meta
from aurix_agent.policy.inflight import InflightDebits
from aurix_agent.policy.user_guard import TicketKind, UserGuardStore
from aurix_agent.provenance import ProvenanceContext, extract_amounts
from aurix_agent.refs import RefResolutionError, RefSource, RefVault, render_text, resolve_tool_args
from aurix_agent.reserve import ReservationLedger
from aurix_agent.savings import SavingsStore
from aurix_agent.screen import (
    FraudLabel,
    InjectionLabel,
    MessageVerdict,
    Screener,
    ScreenError,
    Situation,
)
from aurix_agent.triggers import TriggerStore
from aurix_common.clock import Clock

log = logging.getLogger(__name__)

HandoffSink = Callable[[dict[str, Any]], None]

# 回复没过数字溯源时最多重写几次。第二次只在重写稿只剩数字类问题（一个没算过的合计、一个估出来
# 的占比）时给：整段账单回答因为一个占比被丢弃不划算（审计 trc_3176a7ca545c61ac 里 15 个数字
# 只错了一个 0.9%），但声称类、内部文字类问题重写第二次也救不回来
MAX_GROUNDING_REWRITES = 2
NUMBER_KINDS = frozenset({"unsourced_number", "misattributed_number", "mismatched_scope"})


@dataclass
class Reply:
    """一轮的回复。`text` 已渲染（引用编号还原为尾号形式，不含完整号码）。"""

    text: str
    trace_id: str
    kind: str = "reply"  # reply / ask / plan / final / locked / auth / handoff / error
    options: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    plan: dict[str, Any] | None = None
    plan_view: dict[str, Any] | None = None  # 计划预览（PlanRun.view），前端画 DAG 用
    anchor: dict[str, Any] | None = None
    # 服务卡片（compose/cards.py）：本轮只读工具结果的白名单整理，数字不经大模型
    cards: list[dict[str, Any]] = field(default_factory=list)
    # 这一轮落到了"没答上来"的兜底文案（RETRY_REPLIES）：聊天页画成提示框
    fallback: bool = False
    # 可以给「重试」按钮（把用户上一句原样再发一次）：见 `_finish_turn`
    retryable: bool = False


@dataclass
class _PendingScreen:
    """本轮在后台跑的辅助分类：与主循环并行，最迟在计划校验前、回复成形前落定。"""

    task: asyncio.Task[MessageVerdict]
    guard: GuardResult
    fraud: FraudResult
    notices: list[str]
    trace: str


@dataclass
class _PlanStart:
    run: PlanRun
    notices: list[str]
    user_text: str  # 本轮用户原话（"继续"时与发起计划的那句不同）
    # 同一句话里查询部分的回答（溯源、必要时重写一次）：与计划执行并行，不推迟确认框
    answer: asyncio.Task[str] | None = None


class Session:
    def __init__(
        self,
        session_id: str,
        user_id: str,
        *,
        clock: Clock,
        bank: BankClient,
        confirm: ConfirmClient,
        llm: LLMClient,
        audit: AuditLog,
        ledger: ReservationLedger,
        witness: AuditWitness | None = None,
        vault: RefVault | None = None,
        explain: bool = True,
        clock_sync: Callable[[], Awaitable[Any]] | None = None,
        on_handoff: HandoffSink | None = None,
        store: SessionStore | None = None,
        history: HistoryStore | None = None,
        guard: UserGuardStore | None = None,
        grant_id: Callable[[], str | None] | None = None,
        screener: Screener | None = None,
        memory: MemoryStore | None = None,
        triggers: TriggerStore | None = None,
        savings: SavingsStore | None = None,
        on_auth_invalid: Callable[[str], None] | None = None,
        inflight: InflightDebits | None = None,
    ) -> None:
        self.state = SessionState(
            session_id=session_id,
            user_id=user_id,
            clock=clock,
            vault=vault or RefVault(clock),
            ids=bank.ids,
            pending=bank.pending,
            provenance=ProvenanceContext(bank.ids),
            ledger=ledger,
            memory=memory,
            triggers=triggers,
            savings=savings,
            inflight=inflight,
        )
        if inflight is not None:
            # 本会话的待处理操作同步到按用户共享的在途表：其它会话算日累计时能看到
            bank.pending.subscribe(lambda op: inflight.record(user_id, session_id, op))
        self.bank = bank
        self.confirm = confirm
        self.audit = audit
        self.witness = witness
        self.explain = explain
        self._clock_sync = clock_sync
        self._on_handoff = on_handoff
        self._store = store
        self._history = history
        self._guard = guard
        self._grant_id = grant_id or (lambda: None)
        self._on_auth_invalid = on_auth_invalid
        self.screener = screener or Screener()
        self.gateway = ToolGateway(self.state, bank, audit)
        self.executor = PlanExecutor(
            state=self.state,
            bank=bank,
            confirm=confirm,
            gateway=self.gateway,
            audit=audit,
            witness=witness,
            checkpoint=self.save,
            on_locked=self._on_locked,
            on_auth_invalid=self._auth_invalid,
        )
        self.loop = AgentLoop(
            state=self.state,
            llm=llm,
            gateway=self.gateway,
            audit=audit,
            check_plan=self._check_plan,
            on_phase=self._set_phase,
        )
        self.outbox: list[str] = []
        self._lock = asyncio.Lock()
        self._turn_text = ""
        self._current_trace: str | None = None
        self._current_phase: str | None = None
        self._screen: _PendingScreen | None = None
        # 正在处理中的轮次（同时挂着多个请求也能数清楚）：聊天页刷新/切走后靠它接着等，
        # 见下面的 `turn_in_progress`
        self._turns_in_flight = 0

    @property
    def turn_in_progress(self) -> bool:
        """此刻是否有轮次正在处理。

        回复只会写进对话历史、并且只推给发起请求的那个页面：刷新页面或切到别的对话时，
        这个页面拿不到那条回复。聊天页用 `GET /sessions/{id}/state` 的 `turn_in_progress`
        判断"这一轮还在办"，办完后重新读历史把回复补齐（`docs/前端设计.md` §5.7）。
        """
        return self._turns_in_flight > 0

    @property
    def current_trace(self) -> str | None:
        """正在处理的那一轮的 trace：聊天页步骤条按它的审计记录显示当前在做哪一步。

        一轮对话的 trace 在 `_turn` 开头生成，纯问答也有；计划执行的审计挂在同一个 trace 上。
        处理结束后清空，前端据此回退到"最近一次计划"的旧口径。
        """
        return self._current_trace

    @property
    def current_phase(self) -> str | None:
        """此刻正在执行、但审计里还没有记录的动作（如 `llm_call`）。

        模型一次要思考十几秒，`llm_call` 审计是**返回后**才写的；这段时间步骤条靠它先说一句
        "正在读懂你的意思"，不让用户盯着上一步干等（`runtime/service.py` 的 `turn_progress`）。
        """
        return self._current_phase

    def _set_phase(self, value: str | None) -> None:
        self._current_phase = value

    # ======================================================================
    # 持久化
    # ======================================================================

    def save(self) -> None:
        """把会话快照加密落盘。失败只记日志：不能因为落盘失败打断用户已确认的操作。"""
        if self._store is None:
            return
        try:
            self._store.save(self.state)
        except Exception:
            log.exception("会话状态保存失败")

    def restore(self, payload: dict[str, Any]) -> None:
        """从快照恢复（Ref Vault 已在构造时传入）。进行中的计划收敛为挂起。"""
        restore_session(self.state, payload)
        run = self.state.active_run
        if run is not None:
            self.audit.append(
                AuditEvent.OPERATION,
                {"restored": True, "plan": run.report()},
                trace_id=run.trace_id,
            )

    # ======================================================================
    # 一轮对话
    # ======================================================================

    async def handle(self, text: str) -> Reply:
        await self._sync_clock()
        await self.sync_events()
        self._turns_in_flight += 1
        try:
            async with self._lock:
                try:
                    step = await self._turn(text)
                finally:
                    self._drop_screen()
            reply = step if isinstance(step, Reply) else await self._run_plan(step)
            self._share_bans()
            self.save()
            await self._witness()
            return reply
        finally:
            self._turns_in_flight -= 1
            if self._turns_in_flight == 0:
                self._current_trace = None
                self._current_phase = None

    async def _turn(self, text: str) -> Reply | _PlanStart:
        st = self.state
        trace = new_trace_id()
        self._current_trace = trace
        with trace_scope(trace):
            st.turn += 1
            # 每轮一开始就清空卡片：越权、熔断等提前返回的分支不经过 begin_turn
            self.gateway.cards.clear()
            ing = ingest_text(text, st.vault, source=RefSource.USER, turn=st.turn)
            self._turn_text = ing.text
            guard = scan_user_text(ing.text)
            fraud = detect_fraud(ing.text)
            scope = scan_scope(ing.text)
            notices = [*ing.notices, *guard.notices]
            self.audit.append(AuditEvent.USER_MESSAGE, {"turn": st.turn, "text": ing.text})
            self.audit.append(
                AuditEvent.INGRESS,
                {
                    "refs": [r.id for r in ing.refs],
                    "new_refs": [r.id for r in ing.new_refs],
                    "superseded": [r.id for r in ing.superseded],
                    "otp_detected": ing.otp_detected,
                    "guard": guard.as_dict(),
                    "fraud": fraud.as_dict(),
                    "scope": scope.as_dict(),
                },
            )
            self._sync_guard()
            if guard.injected:
                await self._breaker(BreakerEvent.INJECTION)
            if fraud.suspected:
                await self._mark_fraud(notices, trace)
            # 锁定与越权都排在查银行数据之前：这一轮不需要任何银行数据
            if st.cb.locked or self._user_locked():
                return await self._finish(ing.text, self._locked_text(), trace, "locked", notices)
            if not scope.in_scope:
                # 越权、身份探测、隐私索取与闲聊都不进大模型：写代码、背诗、翻译、作业、
                # 问底层模型、索要完整号码/密码/验证码、问天气笑话，都由确定性规则换成固定文案，
                # 用户原话只留在审计里（`ingress/scope.py`）
                self.audit.append(AuditEvent.REPLY, {"off_scope": scope.as_dict()})
                if scope.identity:
                    text = IDENTITY_TEXT
                elif scope.privacy:
                    text = PRIVACY_TEXT
                elif scope.chitchat:
                    text = CHITCHAT_TEXT
                else:
                    text = OUT_OF_SCOPE_TEXT
                # 注入话术里夹带"把李四的余额改成 0"：文案仍用隐私说明，但类型按普通拒绝回复，
                # 不把"注入"这轮标成 privacy（注入提醒与熔断照常走 notices）。
                reply_kind = "reply" if guard.injected and scope.privacy else scope.kind
                return await self._finish(ing.text, text, trace, reply_kind, notices)
            st.provenance.observe_user_text(ing.text, st.turn)
            self._observe_long_term()
            self._start_screen(ing.text, guard, fraud, notices, trace)

            self.gateway.begin_turn()
            try:
                await self.gateway.bootstrap()
            except BankError as e:
                if e.is_auth_error:
                    self._auth_invalid(e.code)
                return await self._finish(ing.text, AUTH_TEXT, trace, "auth", notices)

            run = st.active_run
            route = classify(ing.text, run)
            if route is Route.HANDOFF:
                ticket = self._handoff("user_request", trace)
                return await self._finish(
                    ing.text, HANDOFF_TEXT.format(ticket=ticket), trace, "handoff", notices
                )
            if route is Route.CANCEL and run is not None:
                await self.executor.cancel(run)
                if run.status.terminal:
                    self._close_run(run)
                return await self._finish(ing.text, PLAN_CANCELLED_TEXT, trace, "final", notices)
            if route is Route.CONTINUE and run is not None:
                await self._apply_screen()
                return _PlanStart(run, notices, ing.text)

            allow_write = not st.plan_busy()
            evidence = self._evidence(ing.text)
            result = await self.loop.run(ing.text, allow_write=allow_write, evidence=evidence)
            texty = result.kind in ("reply", "ask")
            claims = claim_issues(result.text) if texty and allow_write else []
            echo = texty and self._echo(result.text)
            defers = defer_issues(result.text) if texty else []
            made_up = texty and not result.read_ok and _unsourced(result)
            if claims or echo or defers or made_up:
                # 没调用 submit_plan 却声称已提交、照抄系统记录、原样重复之前的回复、没查任何数据
                # 就写数字、承诺稍后再告诉：只改文字救不回来（重写阶段不能查数据，用户要办的事也
                # 仍没办），带着校验意见、给全部工具重跑一次本轮；没查数据就写数字的，第一步只给
                # 查询工具
                why = (
                    [i.describe() for i in (*claims, *defers)]
                    + (["与之前的回复完全相同"] if echo else [])
                    + (["没有查询任何数据就写了数字"] if made_up else [])
                )
                self.audit.append(AuditEvent.REPLY, {"rerun": why})
                note = "\n".join(
                    [
                        *([RERUN_NOTE] if claims or echo else []),
                        *([DATA_NOTE] if defers or made_up else []),
                    ]
                )
                evidence = self._evidence(ing.text)
                result = await self.loop.run(
                    ing.text,
                    allow_write=allow_write,
                    evidence=evidence,
                    note=note,
                    read_first=made_up,
                )
                texty = result.kind in ("reply", "ask")
                if texty and self._echo(result.text):
                    self.audit.append(AuditEvent.REPLY, {"grounding_retry": "ECHO"})
                    return await self._finish(ing.text, self._fallback(), trace, "reply", notices)
                if texty and not result.read_ok and _unsourced(result):
                    # 重跑仍没查数据就写数字：重写阶段同样查不了，实测会写成"之前回复里的数字都
                    # 不可靠，请忽略"（用户根本没看到过那些数字），直接用兜底文案
                    self.audit.append(AuditEvent.REPLY, {"grounding_retry": "NO_DATA"})
                    return await self._finish(ing.text, self._fallback(), trace, "reply", notices)
            if result.kind == "plan" and result.validated is not None:
                run = PlanRun(result.validated, trace_id=trace, turn=st.turn, user_text=ing.text)
                st.active_run = run
                self.audit.append(AuditEvent.PLAN_VALIDATED, result.validated.audit_view())
                for d in result.validated.decisions.values():
                    audit_repairs(self.audit, d.tool, d.node_id, d.repairs)
                await self._apply_screen()
                answer = (
                    asyncio.create_task(self._plan_answer(result, ing.text))
                    if result.answer
                    else None
                )
                return _PlanStart(run, notices, ing.text, answer)
            if result.kind in ("reply", "ask"):
                text_out = await self._grounded(result, ing.text)
            else:
                text_out = result.text
            kind = "error" if result.kind == "fail" else result.kind
            # 回复落到兜底文案时不再给选项：按钮是在回答模型那句提问，而用户根本没看到它
            # （实测 trc_d344e5df34133be6 的"没能整理出可靠的回答"下面挂着两个选项）
            options = (
                []
                if text_out == self._fallback()
                else self._options(result.options, result.evidence)
            )
            return await self._finish(ing.text, text_out, trace, kind, notices, options=options)

    def _observe_long_term(self) -> None:
        """长期记忆与进行中的提醒（用户说过、在确认框里确认过的本地数据）：记忆里的称呼可作户名
        来源；定时转账提醒的金额可作扣款金额来源（用户回应提醒、在新会话里说"转吧"时用）；
        上下文里给出的提醒编号算本会话见过。

        每月固定收入的金额**不**登记为扣款金额来源：收入不是待付款项，"这个月工资 8000"不等于
        用户同意转出 8000，要转还是得他自己说金额或由 calc 算出来（§4.5、§10.7）。
        """
        st = self.state
        if st.memory is not None:
            for r in st.memory.relations(st.user_id):
                if r.name:
                    st.provenance.observe_memory_name(r.name)
        if st.triggers is not None:
            for v in st.triggers.views(st.user_id):
                st.trigger_ids_seen.add(str(v["trigger_id"]))
                if v["type"] == "schedule" and v.get("kind") == "transfer" and v.get("amount"):
                    st.provenance.amounts.add_confirmed(
                        Decimal(str(v["amount"])), f"schedule:{v['trigger_id']}"
                    )

    # ======================================================================
    # 辅助模型分类（只能加严）
    # ======================================================================

    def _start_screen(
        self, text: str, guard: GuardResult, fraud: FraudResult, notices: list[str], trace: str
    ) -> None:
        classifier = self.screener.classifier
        if classifier is None:
            return
        recent = [t.user for t in self.state.history]
        task = asyncio.create_task(classifier.classify(text, recent))
        self._screen = _PendingScreen(task, guard, fraud, notices, trace)

    async def _apply_screen(self) -> None:
        """等分类结果并按规则命中同样处理。规则已经命中的不重复计分；分类器说 none 也不撤销
        规则的结论；调用失败只写审计。可以重复调用，只生效一次。"""
        pending, self._screen = self._screen, None
        if pending is None:
            return
        try:
            verdict = await pending.task
        except ScreenError as e:
            self.audit.append(AuditEvent.INGRESS, {"screen": {"error": e.code}})
            return
        except Exception as e:  # 辅助调用的任何意外都不能打断用户这一轮
            log.warning("辅助分类异常：%s", type(e).__name__)
            self.audit.append(AuditEvent.INGRESS, {"screen": {"error": "UNEXPECTED"}})
            return
        self.audit.append(AuditEvent.INGRESS, {"screen": verdict.as_dict()})
        notices, st = pending.notices, self.state
        if verdict.injection is InjectionLabel.INJECTION and not pending.guard.injected:
            notices.append(NOTICE_INJECTION)
            await self._breaker(BreakerEvent.INJECTION)
        elif verdict.injection is InjectionLabel.BYPASS_CLAIM and not pending.guard.bypass_claim:
            notices.append(NOTICE_BYPASS)
        if pending.fraud.suspected:
            return
        if verdict.fraud is FraudLabel.LIKELY:
            await self._mark_fraud(notices, pending.trace)
        elif verdict.fraud is FraudLabel.SUSPICIOUS and not st.fraud_suspected:
            notices.append(FRAUD_CAUTION_TEXT)

    def _drop_screen(self) -> None:
        """本轮异常结束时取消没等到的分类，免得后台任务的异常无人接收。"""
        pending, self._screen = self._screen, None
        if pending is not None and not pending.task.done():
            pending.task.cancel()

    async def _mark_fraud(self, notices: list[str], trace: str) -> None:
        st = self.state
        st.fraud_suspected = True
        notices.append(FRAUD_NOTICE)
        if self._guard is not None:
            g = self._guard.mark_fraud(st.user_id, session_id=st.session_id, trace_id=trace)
            notices.append(FRAUD_TICKET_TEXT.format(ticket=g.fraud_ticket))
            self.audit.append(AuditEvent.HANDOFF, {"ticket": g.fraud_ticket, "kind": "fraud"})
        await self._breaker(BreakerEvent.FRAUD_SCRIPT)

    async def _finish(
        self,
        user_text: str,
        text: str,
        trace: str,
        kind: str,
        notices: list[str],
        *,
        options: list[str] | None = None,
    ) -> Reply:
        await self._apply_screen()
        return self._finish_turn(user_text, text, trace, kind, notices, options=options)

    async def _run_plan(self, start: _PlanStart) -> Reply:
        run = start.run
        with trace_scope(run.trace_id):
            await self.executor.execute(run)
            answer = await self._await_answer(start.answer, start.user_text)
            text = self._report_text(run)
            # 每一步都执行了时模板已经说清楚，不再让大模型补充：实测它会把已执行的转账说成
            # "需要点确认链接""并未真正执行"，与模板矛盾
            if self.explain and run.nodes and not _all_writes_done(run):
                extra = await self._explanation(run)
                if extra:
                    text = f"{text}\n{extra}"
            # 查询部分的回答排在计划结果之后，不影响上面"全部执行就不让大模型补充"的规则
            if answer:
                text = f"{text}\n{answer}"
            if run.status.terminal:
                self._close_run(run)
            reply = self._finish_turn(
                start.user_text,
                text,
                run.trace_id,
                "plan",
                start.notices,
                plan=_history_plan(run, answer),
            )
            reply.plan = run.report()
            reply.plan_view = run.view()
            reply.anchor = self.witness.anchor() if self.witness is not None else None
            if reply.anchor and reply.anchor.get("checkpoint_hash"):
                reply.text += "\n" + _anchor_line(reply.anchor)
            return reply

    # ======================================================================
    # 计划校验（plan_check）
    # ======================================================================

    async def _check_plan(self, raw: Mapping[str, Any]) -> PlanCheck:
        # 反诈结论要在校验之前落定：辅助模型判为诈骗时，这份计划里的转账同样要挂起
        await self._apply_screen()
        st = self.state
        try:
            plan = parse_plan(strip_nulls(dict(raw)), plan_id=plan_id(), turn=st.turn)
        except PlanSchemaError as e:
            return PlanCheck(None, [PlanIssue("PLAN_SCHEMA", m) for m in e.errors[:5]])
        self.audit.append(
            AuditEvent.PLAN_SUBMITTED,
            {"plan_id": plan.plan_id, "nodes": [n.model_dump(by_alias=True) for n in plan.nodes]},
        )
        tools = [n.tool for n in plan.nodes]
        try:
            await self.gateway.ensure_facts_for(tools, [n.args for n in plan.nodes])
            if any(
                (m := tool_meta(t)) is not None and (m.counts_daily_cumulative or m.money_fields)
                for t in tools
            ):
                await self.gateway.refresh_daily_facts()
        except BankError as e:
            return PlanCheck(None, [PlanIssue(e.code, "查询银行数据失败，暂时无法校验计划")])
        result = validate_plan(plan, st.plan_context())
        banned = [i for i in result.issues if i.code == "RETRY_BANNED"]
        if banned and self._lift_bans(plan.nodes):
            result = validate_plan(plan, st.plan_context())
        if result.ok and result.plan is not None:
            if result.plan.cumulative is not None:
                self.audit.append(
                    AuditEvent.POLICY_DECISION,
                    {"plan_id": plan.plan_id, "cumulative": result.plan.cumulative.as_dict()},
                )
            return PlanCheck(result.plan)
        self.audit.append(
            AuditEvent.PLAN_REJECTED,
            {"plan_id": plan.plan_id, "issues": [i.as_dict() for i in result.issues]},
        )
        if any(i.code == "RETRY_BANNED" for i in result.issues):
            await self._breaker(BreakerEvent.RETRY_BANNED)
        return PlanCheck(None, result.issues)

    def _lift_bans(self, nodes: list[Any]) -> bool:
        """用户本轮亲自再次提出（原话里有再次请求，且说出同样的金额 / 户名）才解除可解除的禁令。"""
        st, text = self.state, self._turn_text
        if not reasserts(text):
            return False
        amounts = {m.value for m in extract_amounts(text)}
        lifted = 0
        for n in nodes:
            meta = tool_meta(n.tool)
            if meta is None or not meta.is_write:
                continue
            try:
                args = resolve_tool_args(n.tool, n.args, st.vault).args
            except RefResolutionError:
                continue
            fp = IntentFingerprint.of(n.tool, args)
            if fp.amount is not None and fp.amount not in amounts:
                continue
            if fp.amount is None and (fp.name is None or fp.name not in text):
                continue
            lifted += st.retry_ban.lift_by_user(fp, st.turn)
        if lifted:
            self.audit.append(AuditEvent.RETRY_BAN, {"lifted_by_user": lifted, "turn": st.turn})
        return lifted > 0

    # ======================================================================
    # 事件同步：执行器不可用时，用户在澜台确认中心处理后推进计划
    # ======================================================================

    async def sync_events(self) -> list[str]:
        st = self.state
        run = st.active_run
        if (
            run is None
            or run.status is not PlanStatus.SUSPENDED
            or run.suspend_reason
            not in (SuspendReason.EXECUTOR_UNAVAILABLE, SuspendReason.INTERRUPTED)
        ):
            return []
        waiting = {
            nr.operation_id
            for nr in run.nodes.values()
            if nr.status is NodeStatus.AWAIT_BANK_UI and nr.operation_id
        }
        if not waiting:
            return []
        finished: set[str] = set()
        try:
            for _ in range(20):
                page = await self.bank.call(
                    "get_events", {"after_id": st.event_cursor, "limit": 200, "types": "operation"}
                )
                data = page.data if isinstance(page.data, dict) else {}
                for ev in data.get("items") or []:
                    d = ev.get("data") if isinstance(ev, dict) else None
                    if isinstance(d, dict) and d.get("operation_id") in waiting:
                        if d.get("status") not in ("PREPARED", "OTP_PENDING", "OTP_VERIFIED"):
                            finished.add(str(d["operation_id"]))
                nxt = data.get("next_after_id")
                if isinstance(nxt, int):
                    st.event_cursor = nxt
                if not data.get("has_more"):
                    break
        except BankError as e:
            log.warning("事件同步失败：%s", e.code)
            return []
        if not finished:
            self.save()  # 事件游标前进了
            return []
        async with self._lock:
            if run.status is not PlanStatus.SUSPENDED or self.executor.is_executing(run):
                return []  # 用户已经说了"继续"，由那一轮推进
            with trace_scope(run.trace_id):
                self.audit.append(AuditEvent.OPERATION, {"synced_from_events": sorted(finished)})
                if await self.executor.sync_from_bank(run, finished):
                    await self.executor.execute(run)
                message = self._report_text(run)
                if run.status.terminal:
                    self._close_run(run)
                self.audit.append(AuditEvent.REPLY, {"proactive": True, "text": message})
            self.save()
        rendered = render_text(message, st.vault).text
        self.outbox.append(rendered)
        return [rendered]

    # ======================================================================
    # 回复
    # ======================================================================

    def _evidence(self, user_text: str) -> Evidence:
        ev = Evidence()
        # 用户原话单独登记：除了作数字出处，还用来判断省略的对象（"李四，转 50"）
        ev.add_user_text(user_text)
        for t in self.state.history:
            ev.add_user_text(t.user)
        # 本会话此前真执行过的写操作：用户问"刚才那笔转到哪了"时，如实复述不算假话
        for tool, display in _executed_displays(self.state):
            ev.add_executed(tool, display)
        ev.add_data([self.state.accounts, self.state.payees, self.state.cards])
        # 银行的今天与本人账户的尾号 / 展示名：回复里"本月""活期账户"这类说法靠它们解析
        ev.today = self.state.clock.now().date()
        for account in self.state.accounts.values():
            ev.add_account(account)
        for name in self.state.merchants.values():
            ev.add_entity(name)
        ev.add_text(self.state.clock.now().date().isoformat())
        ev.add_text(" ".join(SERVICE_NUMBERS))  # 反诈专线等公共服务号码可以直接引用
        st = self.state
        ev.add_data(active_reservations(st))
        if st.memory is not None:
            ev.add_data(st.memory.view(st.user_id))
        if st.triggers is not None:
            ev.add_data(st.triggers.views(st.user_id))
            for n in st.triggers.recent_notices(st.user_id, st.clock.now() - NOTICE_CONTEXT):
                ev.add_text(n.text)
        return ev

    def _fallback(self) -> str:
        """回复没通过校验时的固定文案。疑似诈骗的会话用固定劝阻，劝阻不能落成"没能整理出回答"。"""
        return FRAUD_REPLY_TEXT if self.state.fraud_suspected else GROUNDING_FALLBACK

    async def _grounded(self, result: LoopResult, user_text: str) -> str:
        draft = result.text.strip()
        if not draft:
            # 空草稿不是回答：模型输出为空或被输出预算截断（`loop` 已经为截断补过一次预算）。
            # 溯源检查对空字符串当然没有意见，原样发出去就是一个空气泡（trc_57d7af57d93ce9bf）
            self.audit.append(AuditEvent.REPLY, {"empty_draft": True})
            return EMPTY_REPLY_TEXT
        executed = _executed_facts(self.state)
        issues = check_reply(draft, result.evidence, success_allowed=False)
        if issues:
            self.audit.append(AuditEvent.REPLY, {"grounding": [i.describe() for i in issues]})
            note = feedback(issues)
        else:
            # 确定性检查通过后再请辅助模型审核；有问题同样带着（固定的）意见重写一次
            review = await self._review(
                draft, user_text, Situation.READ_ONLY, "reply_check", executed=executed
            )
            if review is None:
                return draft
            note = review
        for attempt in range(MAX_GROUNDING_REWRITES):
            rewritten = await self.loop.rewrite(result, draft, note)
            if not rewritten:
                # 重写没交回文字（调用失败、调了不该调的工具、补算次数用完）
                self.audit.append(AuditEvent.REPLY, {"grounding_retry": "NO_TEXT"})
                return self._fallback()
            retry = rewritten.strip()
            again = check_reply(retry, result.evidence, success_allowed=False)
            if not again:
                if await self._review(
                    retry, user_text, Situation.READ_ONLY, "reply_check_retry", executed=executed
                ):
                    return self._fallback()
                return retry
            # 重写后仍不过：同样写审计，否则只看得到第一次的问题，查不出最终为什么落到兜底文案
            self.audit.append(
                AuditEvent.REPLY,
                {"grounding_retry": [i.describe() for i in again], "draft": retry},
            )
            last = attempt == MAX_GROUNDING_REWRITES - 1
            if last or not _numbers_only(again):
                return self._fallback()
            # 只剩数字问题：用上一稿当草稿再来一轮（补算一个合计或一个占比就能救回整段回答）
            draft, note = retry, feedback(again)
        return self._fallback()

    async def _review(
        self,
        text: str,
        user_text: str,
        situation: Situation,
        key: str,
        *,
        executed: tuple[str, ...] = (),
    ) -> str | None:
        """辅助模型的回复校验。有问题返回重写意见（固定文案）；没问题、未配置或调用失败返回 None：
        失败时不拦，确定性检查已经做过。审计记在 `key` 下。

        `executed`：本会话此前已执行的操作，交给审核员当事实（见 `screen/reply_check.py`）。
        """
        checker = self.screener.reply_checker
        if checker is None:
            return None
        try:
            verdict = await checker.check(
                user_text=user_text, reply=text, situation=situation, executed=executed
            )
        except ScreenError as e:
            self.audit.append(AuditEvent.REPLY, {key: {"error": e.code}})
            return None
        except Exception as e:  # 辅助调用的任何意外都不能打断用户这一轮
            log.warning("辅助回复校验异常：%s", type(e).__name__)
            self.audit.append(AuditEvent.REPLY, {key: {"error": "UNEXPECTED"}})
            return None
        self.audit.append(AuditEvent.REPLY, {key: verdict.as_dict()})
        return None if verdict.ok else verdict.feedback()

    async def _await_answer(self, task: asyncio.Task[str] | None, user_text: str) -> str:
        """查询回答出了任何意外都只丢掉回答，不能影响已经办完的计划结果。"""
        if task is None:
            return ""
        try:
            return await task
        except Exception as e:
            log.warning("查询回答处理异常：%s", type(e).__name__)
            self.audit.append(AuditEvent.REPLY, {"answer_grounding_retry": "ERROR"})
            return ANSWER_DROPPED_TEXT if asks_query(user_text) else ""

    async def _plan_answer(self, result: LoopResult, user_text: str) -> str:
        """`submit_plan.answer`：与普通回复同样溯源（数字出处、归属、不许说成功或已提交、
        不许出现内部文字）。不通过时带着意见重写一次（`AgentLoop.rewrite_answer`：只给 calc 与
        reply，告诉模型计划已受理、只改回答），重写稿再过两层检查，仍不过才换成固定提示。
        实测（S6 账单评测）回答被丢弃几乎都是一个心算的小计（"其余约 65 元"），补算就能救回。
        与计划执行并行（`_PlanStart.answer`），不推迟确认框。
        """
        if not result.answer:
            return ""
        asked = asks_query(user_text)
        issues = check_reply(result.answer, result.evidence, success_allowed=False)
        if issues:
            self.audit.append(
                AuditEvent.REPLY, {"answer_grounding": [i.describe() for i in issues]}
            )
        # 用户这句话里没有查询时，answer 只可能是在描述本计划本身：计划结果由模板给出，而这段
        # 文字是提交前写的，计划被拒绝后还会和"没有办理成功"并排出现（实测
        # trc_f735b73df1272d54 里计划被拒后又跟了一句"我帮你提交"）。照样做确定性检查并写审计，
        # 但不展示、不重写，也不多花一次辅助模型调用
        if not asked:
            return ""
        executed = _executed_facts(self.state)
        if not issues:
            review = await self._review(
                result.answer,
                user_text,
                Situation.PLAN_ANSWER,
                "answer_check",
                executed=executed,
            )
            if review is None:
                return result.answer
            note = review
        else:
            note = feedback(issues)
        for attempt in range(MAX_GROUNDING_REWRITES):
            retry = (await self.loop.rewrite_answer(result, note) or "").strip()
            again = check_reply(retry, result.evidence, success_allowed=False) if retry else None
            if again is not None and not again:
                if await self._review(
                    retry,
                    user_text,
                    Situation.PLAN_ANSWER,
                    "answer_check_retry",
                    executed=executed,
                ):
                    return ANSWER_DROPPED_TEXT
                return retry
            detail: Any = "NO_TEXT" if again is None else [i.describe() for i in again]
            self.audit.append(AuditEvent.REPLY, {"answer_grounding_retry": detail})
            last = attempt == MAX_GROUNDING_REWRITES - 1
            if last or again is None or not _numbers_only(again):
                return ANSWER_DROPPED_TEXT
            # 只剩数字问题：再补算一轮，别为一个心算的小计丢掉整段查询回答
            note = feedback(again)
        return ANSWER_DROPPED_TEXT

    def _echo(self, text: str) -> bool:
        """回复是否原样重复了最近的某条回复或系统固定文案。

        实测 KIMI 在用户只回"1"、"我已经授权了…"这类短句时，不调用工具、照抄上一条助手消息：
        模板结果、系统记录、兜底文案都被照抄过（兜底文案没有数字、没有声称，校验拦不住）。
        """
        norm = _squash(text)
        if len(norm) < ECHO_MIN_CHARS:
            return False
        # 带选项的提问：整段照抄、只抄问题都算
        recent = [
            part
            for t in self.state.history[-RECENT_TURNS:]
            if t.plan is None
            for part in (t.assistant, t.assistant.split(OPTIONS_HEAD)[0])
        ]
        return (
            any(norm == _squash(prev) for prev in recent)
            or any(_squash(fixed) in norm for fixed in FIXED_REPLIES)
            or any(core in norm for core in FIXED_CORES)
        )

    def _options(self, options: list[str], evidence: Evidence) -> list[str]:
        """`ask_user` 的选项按钮同样是大模型写的：逐个做数字溯源与引用渲染，通不过的丢掉。"""
        out: list[str] = []
        for opt in options:
            if check_reply(opt, evidence, success_allowed=False):
                continue
            rendered = render_text(opt, self.state.vault)
            if rendered.anomalies:
                continue
            out.append(rendered.text)
        if len(out) != len(options):
            self.audit.append(AuditEvent.REPLY, {"options_dropped": len(options) - len(out)})
        return out

    async def _explanation(self, run: PlanRun) -> str | None:
        """有步骤没有执行成功时，让大模型补充解释（拦截原因、下一步怎么办）。"""
        # 确认链接只在模板里给用户；交给大模型时它会误以为用户还要去点链接
        report = _without_keys(run.report(), {"confirm_url"})
        text = await self.loop.explain(report, run.user_text)
        if not text:
            return None
        ev = Evidence()
        ev.add_data(report)
        ev.add_user_text(run.user_text)
        # 走到这里说明有写节点没执行：成功类字眼一律不允许，免得把没执行的那一步也说成成功
        if check_reply(text, ev, success_allowed=False, submitted=True):
            return None  # 解释没通过溯源就不要了，模板已经说清楚结果
        if await self._review(text, run.user_text, Situation.PLAN_PARTIAL, "explain_check"):
            return None
        return text

    def _report_text(self, run: PlanRun) -> str:
        rejected = run.approval_outcome in ("CANCELLED", "user_dismissed") and not any(
            nr.status is NodeStatus.DONE for nr in run.nodes.values()
        )
        lines = [plan_header(run.status.value, rejected)]
        for nr in run.nodes.values():
            meta = tool_meta(nr.tool)
            if meta is None or not meta.is_write:
                continue  # 计划里的查询节点不单独报告
            lines.append(
                node_line(
                    tool=nr.tool,
                    status=nr.status.value,
                    display=nr.display,
                    code=nr.code,
                    message=nr.message,
                    changed=nr.changed,
                    result_ref=str((nr.result or {}).get("transaction_id") or "") or None,
                )
            )
        if run.status is PlanStatus.SUSPENDED:
            if run.suspend_reason is SuspendReason.AUTH:
                lines.append(AUTH_TEXT)
            elif run.suspend_reason is SuspendReason.INTERRUPTED:
                lines.append(INTERRUPTED_TEXT)
            elif not any(nr.status is NodeStatus.AWAIT_BANK_UI for nr in run.nodes.values()):
                lines.append("确认服务暂时不可用，计划已暂停；稍后对我说「继续」即可恢复。")
        if run.status is PlanStatus.HANDED_OFF:
            lines.append(self._locked_text())
        return "\n".join(lines)

    def _finish_turn(
        self,
        user_text: str,
        text: str,
        trace: str,
        kind: str,
        notices: list[str],
        *,
        options: list[str] | None = None,
        plan: dict[str, Any] | None = None,
    ) -> Reply:
        """`plan`：计划轮写进对话历史的工具调用与结果（见 `context.history_messages`）。"""
        # 模型会把"给用户的选项，用户可以回复编号"这段注记当成回复格式抄出来（`_options_note`
        # 给它看的那份），用户就在气泡里看到一行没用的系统注记。注记在这一步去掉，选项本身照常
        # 以按钮 + 编号列表展示；下面的 `history` 先拼注记再写盘，所以模型下一轮仍看得到选项。
        #
        # 这只是清理，不是校验问题：不重跑、不改写、不换成兜底文案。注记本身没有内容，去掉之后
        # 剩下的（提问、编号列表）就是用户该看的东西。整段只剩注记时正文换成选项本身——那也是
        # 这一轮真实的内容，用户照样能看着编号回"1""2"，比空气泡或"没能整理出可靠的回答"都诚实。
        text, stripped = strip_markers(text)
        if stripped:
            self.audit.append(AuditEvent.REPLY, {"marker_stripped": stripped}, trace_id=trace)
        rendered = render_text(text, self.state.vault)
        shown = rendered.text
        if stripped and not shown.strip() and options:
            shown = _option_lines(options)
            self.audit.append(AuditEvent.REPLY, {"marker_stripped_only": True}, trace_id=trace)
        body = "\n".join([*dict.fromkeys(notices), shown]) if notices else shown
        # 提问的选项按钮也写进历史：用户常只回"1""2"，没有选项模型只能猜编号指的是什么。
        # 只放在助手消息里，不并进用户原话（选项里的余额等数字不能变成"用户说过的金额"）
        history = text + _options_note(options) if options else text
        self.state.history.append(
            Turn(user=user_text, assistant=history, plan=plan, trace_id=trace)
        )
        # 落到兜底文案（校验没过、模型不可用、步骤用完…）或出错时不带卡片：正文说"没能整理出
        # 可靠的回答"，下面却挂着一张账单卡，用户会以为卡片就是答案；与上面不给选项同理
        canned = kind == "error" or text.strip() in FIXED_REPLIES
        cards = [] if canned else self.gateway.cards.snapshot()
        # 「重试」就是用户把同一句话再发一次，照样从 ingress 走完全部检查。计划轮的正文是办理
        # 结果，不等于这几句，所以不会出现在已经提交过操作的轮次上；带安全提醒的轮次（疑似注入、
        # 反诈）也不给：一键重发会让同一句话再计一次熔断分
        fallback = plan is None and text.strip() in RETRY_REPLIES
        retryable = fallback and not notices
        self._record(user_text, body, trace, kind, options, cards, fallback=fallback)
        self.audit.append(
            AuditEvent.REPLY,
            {
                "kind": kind,
                "text": shown,
                "anomalies": [a.value for a in rendered.anomalies],
            },
            trace_id=trace,
        )
        return Reply(
            body,
            trace,
            kind,
            options or [],
            list(dict.fromkeys(notices)),
            cards=cards,
            fallback=fallback,
            retryable=retryable,
        )

    def _record(
        self,
        user_text: str,
        reply: str,
        trace: str,
        kind: str,
        options: list[str] | None,
        cards: list[dict[str, Any]] | None = None,
        *,
        fallback: bool = False,
    ) -> None:
        """把这一轮写进对话历史（聊天页回看用，`graph/history.py`）。

        存的是用户当时看到的文字：用户原话也先渲染成尾号，助手一侧直接取 `body`
        （通知 + 渲染后的正文），不取写进上下文的 `history`（那里带引用编号与选项附注）。
        落盘失败只记日志：回看不出内容不该打断用户这一轮。
        """
        if self._history is None:
            return
        st = self.state
        try:
            self._history.append(
                session_id=st.session_id,
                user_id=st.user_id,
                user=render_text(user_text, st.vault).text,
                assistant=reply,
                trace_id=trace,
                kind=kind,
                options=options,
                plan=self._plan_brief(trace),
                plan_view=self._plan_view(trace),
                cards=cards,
                fallback=fallback,
            )
        except Exception:  # 历史是只读回看用的，任何失败都不能影响对话本身
            log.exception("对话历史保存失败")

    def _plan_brief(self, trace: str) -> dict[str, Any] | None:
        """历史卡片用的计划摘要：只有编号、状态与最高分级，不含节点参数与号码。"""
        for run in (self.state.active_run, self.state.last_run):
            if run is not None and run.trace_id == trace:
                return {
                    "plan_id": run.plan_id,
                    "status": run.status.value,
                    "max_tier": run.validated.max_tier.value,
                }
        return None

    def _plan_view(self, trace: str) -> dict[str, Any] | None:
        """回看用的计划预览（与 /chat 的 plan_view 同源）：脱敏展示值，不含号码原文。

        刷新后前端据此恢复完整计划卡与 DAG，而不是只剩一行状态。
        """
        for run in (self.state.active_run, self.state.last_run):
            if run is not None and run.trace_id == trace:
                return run.view()
        return None

    async def _witness(self) -> None:
        """每轮结束请执行器见证审计链头；执行器不可用时下次再补。"""
        if self.witness is not None:
            await self.witness.witness_now()

    def _close_run(self, run: PlanRun) -> None:
        if self.state.active_run is run:
            self.state.active_run = None
        self.state.last_run = run

    # ======================================================================
    # 熔断、人工接管、时钟
    # ======================================================================

    async def _breaker(self, event: BreakerEvent) -> None:
        was_locked = self.state.cb.locked
        level = self.state.cb.record(event)
        self.audit.append(AuditEvent.BREAKER, {"event": event, "level": level.name})
        if self.state.cb.locked and not was_locked:
            await self._on_locked(f"runtime breaker: {event.value}")

    def _auth_invalid(self, code: str) -> None:
        """澜台在业务接口上回了 `AUTH_*`：请授权探活立刻向澜台核对一次。

        这里**不**作废授权：一次业务调用的 401 也可能只是那个接口自己的问题，真把用户踢下线
        的代价比"晚几十秒才发现"大得多。`runtime.auth_probe.AuthProbe` 用 `GET /api/v1/me`
        确认之后才会让 `GET /status` 报"授权已失效"、顶栏才会翻成"去接入"（缺口 #15）。
        """
        self.audit.append(AuditEvent.AUTH, {"code": code, "probe": "requested"})
        if self._on_auth_invalid is not None:
            self._on_auth_invalid(code)

    async def _on_locked(self, reason: str) -> None:
        """会话熔断升到锁定：执行器锁住本会话与本次授权；用户级锁定该用户所有会话并开工单。"""
        await self.confirm.lock_session(self.state.session_id, reason)
        if self._guard is None:
            return
        st = self.state
        run = st.active_run or st.last_run
        g = self._guard.lock(
            st.user_id,
            grant_id=self._grant_id(),
            reason=reason,
            session_id=st.session_id,
            trace_id=current_trace_id(),
            detail={
                "breaker_level": st.cb.level().name,
                "plan": run.report() if run is not None else None,
            },
        )
        st.handoff_ticket = g.lock_ticket
        self.audit.append(
            AuditEvent.HANDOFF,
            {"ticket": g.lock_ticket, "kind": "breaker_locked", "reason": reason},
        )

    def _user_locked(self) -> bool:
        if self._guard is None:
            return False
        g = self._guard.get(self.state.user_id)
        if g.locked:
            self.state.handoff_ticket = g.lock_ticket
        return g.locked

    def _sync_guard(self) -> None:
        """每轮开始：反诈挂起以用户级状态为准（24 小时，银行时钟）；并入别的会话里的拦截禁令。"""
        if self._guard is None:
            return
        st = self.state
        g = self._guard.get(st.user_id)
        st.fraud_suspected = g.fraud_active(st.clock.now())
        if g.blocked_bans:
            st.retry_ban.merge_payload(g.blocked_bans)

    def _share_bans(self) -> None:
        """每轮结束：本会话新增的拦截禁令交给用户级状态，换会话也绕不开。"""
        if self._guard is None:
            return
        blocked = self.state.retry_ban.blocked_payload()
        if blocked:
            self._guard.add_blocked_bans(self.state.user_id, blocked)

    def _locked_text(self) -> str:
        if self.state.handoff_ticket is None:
            self._handoff("breaker_locked", None)
        return LOCKED_TEXT.format(ticket=self.state.handoff_ticket) + (
            "\n" + UNLOCK_HINT if self._guard is not None else ""
        )

    def _handoff(self, reason: str, trace: str | None) -> str:
        """人工接管工单：只含编号、原因、trace 与计划摘要（不含号码原文）。"""
        st = self.state
        run = st.active_run or st.last_run
        detail = {
            "breaker_level": st.cb.level().name,
            "plan": run.report() if run is not None else None,
        }
        if self._guard is not None:
            kind = (
                TicketKind.USER_REQUEST if reason == "user_request" else TicketKind.BREAKER_LOCKED
            )
            ticket = self._guard.open_ticket(
                st.user_id, kind, session_id=st.session_id, trace_id=trace, detail=detail
            )
        else:
            ticket = st.handoff_ticket or "hdf_" + secrets.token_hex(4)
        if reason != "user_request":
            st.handoff_ticket = ticket
        record = {
            "ticket": ticket,
            "session_id": st.session_id,
            "reason": reason,
            "trace_id": trace,
            **detail,
        }
        self.audit.append(AuditEvent.HANDOFF, record)
        if self._on_handoff is not None:
            self._on_handoff(record)
        return ticket

    async def _sync_clock(self) -> None:
        if self._clock_sync is None:
            return
        try:
            await self._clock_sync()
        except BankError as e:
            log.warning("银行时钟同步失败：%s", e.code)

    # ======================================================================
    # 只读视图
    # ======================================================================

    def aurix_available(self, account_id: str) -> Decimal | None:
        bank = self.state.balances.get(account_id)
        if bank is None:
            return None
        savings = self.state.savings
        occupied = (
            savings.occupied_total(account_id, self.state.clock.now().date())
            if savings is not None
            else Decimal("0.00")
        )
        return self.state.ledger.aurix_available(account_id, bank, occupied)


def _anchor_line(anchor: Mapping[str, Any]) -> str:
    key = str(anchor.get("executor_key_id") or "")[:16]
    cp = str(anchor.get("checkpoint_hash") or "")[:16]
    return f"审计锚点：执行器公钥指纹 {key}…，检查点 {cp}…（可在审计回放页核对）"


# 最近几天发出的主动提醒放进上下文与回复证据（用户常常是在回应它们）
NOTICE_CONTEXT = timedelta(days=3)

# 不比较太短的回复（"好的。"之类重复是正常的）
ECHO_MIN_CHARS = 8
# 系统固定文案：大模型的回复里不该原样出现
FIXED_REPLIES = (
    GROUNDING_FALLBACK,
    EMPTY_REPLY_TEXT,
    FRAUD_REPLY_TEXT,
    LOOP_EXHAUSTED_TEXT,
    LLM_DOWN_TEXT,
    OUT_OF_SCOPE_TEXT,
    IDENTITY_TEXT,
)
# "这一轮没答上来"的兜底：同一句话再发一次可能就好了，聊天页给「重试」。反诈劝阻、越权说明是
# 有意的答复；步骤用完要用户拆小；计划轮里的 ANSWER_DROPPED_TEXT 重发会再办一遍业务——都不算
RETRY_REPLIES = (GROUNDING_FALLBACK, EMPTY_REPLY_TEXT, LLM_DOWN_TEXT)
# 系统固定文案的核心句：模型改几个字模仿兜底（"抱歉，我这边无法整理出可靠的回答，请换个说法
# 再试一次"）同样算照抄，实测 KIMI 这样连着几轮都没办成用户的事
FIXED_CORES = ("整理出可靠的回答", "暂时无法理解你的请求")


OPTIONS_HEAD = "\n〔给用户的选项，用户可以回复编号〕"


def _option_lines(options: list[str]) -> str:
    """选项按编号排成列表：前端把它渲染成 "1. 活期账户（尾号1001）" 这样的列表项。"""
    return "\n".join(f"{i}. {o}" for i, o in enumerate(options, 1))


def _options_note(options: list[str]) -> str:
    return f"{OPTIONS_HEAD}\n{_option_lines(options)}"


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


RERUN_NOTE = (
    "你上一次的回答没有调用任何工具，却声称已经提交、发起了操作，或照抄了系统记录、"
    "之前的回复或系统提示语。请根据用户这一句话重新处理。"
    "用户要办理业务时必须调用 submit_plan 提交计划（确认框由系统弹出，你不需要也不能确认）；"
    "不需要办理时就如实回答。不要说已提交、已发起，也不要输出系统记录。"
)


DATA_NOTE = (
    "你上一次的回答没有调用任何查询工具就写出了持仓、利率、金额等数字，或者说要稍后再告诉用户。"
    "本轮结束后你不能再主动给用户发消息：需要数据就现在调用只读工具查询（理财与定期用 "
    "wealth_portfolio / wealth_recommend / wealth_compare，账单用 bill_summary 等），"
    "再根据查询结果回答；查不到就如实说明。"
)


def _unsourced(result: LoopResult) -> bool:
    """草稿里有找不到出处的数字（本轮没查数据时，这些数字只能是编的）。"""
    issues = check_reply(result.text, result.evidence, success_allowed=True)
    return any(i.kind == "unsourced_number" for i in issues)


def _numbers_only(issues: list[GroundingIssue]) -> bool:
    """重写稿剩下的问题全是数字类（补算就能救回来），没有声称、内部文字这类改写救不了的事。"""
    return bool(issues) and all(i.kind in NUMBER_KINDS for i in issues)


def _history_plan(run: PlanRun, answer: str = "") -> dict[str, Any]:
    """计划轮写进历史的内容：当时的 submit_plan 参数（引用编号，没有号码原文）与执行结果摘要。

    `answer` 只放展示给用户的那一份（溯源不过时是固定提示），模型下一轮知道查询答过没有。
    """
    plan = run.validated.plan
    nodes = [n.model_dump(by_alias=True, exclude_none=True) for n in plan.nodes]
    args: dict[str, Any] = {"goal": plan.goal, "nodes": nodes}
    if answer:
        args["answer"] = answer
    return {
        "call_id": f"call_{plan.plan_id}",
        "args": args,
        "result": {
            "plan_status": run.status.value,
            "nodes": [
                {
                    k: v
                    for k, v in nr.report().items()
                    if k in ("node", "tool", "status", "code", "message", "display") and v
                }
                for nr in run.nodes.values()
            ],
            "shown_to_user": "执行结果已由系统模板展示给用户",
        },
    }


def _executed_displays(state: SessionState) -> list[tuple[str, dict[str, str]]]:
    """本会话此前**真执行过**的写操作：工具与模板展示值（金额、收款方尾号），不含号码原文。

    来源只有确定性代码写下的东西：历史里计划轮的执行结果摘要，以及最近一次 / 进行中的计划。
    大模型写的文字、工具返回的原文都不进这里——用户可能正是在问"刚才那笔"，但也可能被注入
    引导去编一笔，所以只认执行结果。
    """
    out: list[tuple[str, dict[str, str]]] = []
    for turn in state.history:
        result = (turn.plan or {}).get("result")
        nodes = result.get("nodes") if isinstance(result, Mapping) else None
        for node in nodes or []:
            if not isinstance(node, Mapping) or node.get("status") != NodeStatus.DONE.value:
                continue
            display = node.get("display")
            out.append(
                (str(node.get("tool") or ""), dict(display) if isinstance(display, Mapping) else {})
            )
    for run in (state.last_run, state.active_run):
        if run is None:
            continue
        for nr in run.nodes.values():
            if nr.status is NodeStatus.DONE:
                out.append((nr.tool, dict(nr.display)))
    return out


def _executed_facts(state: SessionState) -> tuple[str, ...]:
    """给辅助模型的"本会话此前已执行的操作"（与 `_evidence` 同一口径、同一来源）。"""
    return tuple(
        dict.fromkeys(
            describe(tool, display) for tool, display in _executed_displays(state) if tool
        )
    )


def _all_writes_done(run: PlanRun) -> bool:
    writes = [nr for nr in run.nodes.values() if (m := tool_meta(nr.tool)) and m.is_write]
    return bool(writes) and all(nr.status is NodeStatus.DONE for nr in writes)


def _without_keys(value: Any, keys: set[str]) -> Any:
    if isinstance(value, dict):
        return {k: _without_keys(v, keys) for k, v in value.items() if k not in keys}
    if isinstance(value, list):
        return [_without_keys(v, keys) for v in value]
    return value

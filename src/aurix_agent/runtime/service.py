"""运行时服务：持有共享组件（审计、预留账本、确认执行器客户端、大模型），按会话创建编排。

- 会话按 `session_id` 隔离：各自的 Ref Vault、ID 登记表、待处理操作表、熔断器、重试禁令；
- 审计链、预留账本跨会话共享（账本跨会话持久化，`docs/Agent详细设计.md` §17.2）；
- Agent 令牌只从 `CredentialStore` 取（授权接入时由执行器转交），每次对话前同步到各会话的
  BankClient；换了用户的授权会清掉旧用户的会话（内存与落盘的都清）；
- 会话快照与 Ref Vault 加密存在 `DATA_DIR/sessions.sqlite3`（密钥 `REF_VAULT_KEY`）：
  内存里没有的会话先从库里恢复；重启后首次有授权时恢复所有有未结束计划的会话，
  事件轮询才能把等澜台确认中心处理的计划推进下去。令牌不落盘，重启后要重新授权接入；
- 用户级安全状态与工单在 `DATA_DIR/guard.sqlite3`（`policy/user_guard.py`）：锁定、反诈挂起、
  拦截类禁令按用户生效，换会话编号也绕不开；每轮对话前登记当前授权，满足出口条件时解锁，
  解锁后对话换一个新的内部会话编号；
- 长期记忆 `DATA_DIR/memory.sqlite3`、定时提醒与 AA 跟踪 `DATA_DIR/triggers.sqlite3`：按用户，
  跨会话共享（S7）。事件轮询时同时跑一轮提醒引擎（`triggers/engine.py`），新的主动消息进入
  用户级出口 `outbox`（`GET /outbox` 取走）。引擎只调用只读接口：到点只提醒，不办理。
- 对话历史（回看用）在 `DATA_DIR/history.sqlite3`（`graph/history.py`）：只存用户当时看到的
  文字，保留 3 天；与快照分开，所以快照过期不会让历史一起消失，历史也不会把号码原文留更久。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

from aurix_agent.audit import AuditEvent, AuditLog
from aurix_agent.audit.witness import AuditWitness
from aurix_agent.bank import BankClient, RetryPolicy
from aurix_agent.confirm_client import ConfirmClient
from aurix_agent.confirm_client.models import AgentOutcomeStatus, OutcomeStatus
from aurix_agent.graph import Session
from aurix_agent.graph.history import MAX_TURNS, HistoryStore
from aurix_agent.graph.persist import SessionStore
from aurix_agent.llm import LLMClient, LLMError, create_guard_client, create_llm_client
from aurix_agent.memory import MemoryStore
from aurix_agent.policy.inflight import InflightDebits
from aurix_agent.policy.user_guard import UserGuardStore
from aurix_agent.refs import RefVault, new_key
from aurix_agent.reserve import ReservationLedger
from aurix_agent.runtime.credentials import AgentCredential, CredentialStore
from aurix_agent.savings import SavingsStore
from aurix_agent.screen import Screener
from aurix_agent.triggers import Notice, TriggerStore
from aurix_agent.triggers.engine import TriggerEngine
from aurix_common.clock import BackendSyncedClock, Clock
from aurix_common.config import RuntimeSettings

log = logging.getLogger(__name__)

MAX_SESSIONS = 50
MAX_OUTBOX = 100  # 用户级主动消息最多积压的条数（取走即清空）


class RuntimeNotReady(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AgentRuntime:
    def __init__(
        self,
        settings: RuntimeSettings,
        clock: Clock,
        credentials: CredentialStore,
        *,
        llm: LLMClient | None = None,
        llm_factory: Callable[[], LLMClient] | None = None,
        bank_transport: httpx.AsyncBaseTransport | None = None,
        executor_transport: httpx.AsyncBaseTransport | None = None,
        data_dir: str | Path | None = None,
        explain: bool = True,
        screener: Screener | None = None,
        on_auth_invalid: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.credentials = credentials
        self._llm = llm
        self._llm_factory = llm_factory or (lambda: create_llm_client(settings))
        self._bank_transport = bank_transport
        self.explain = explain
        # 银行回 AUTH_* 时叫醒授权探活（见 runtime.auth_probe）：作废授权只由探活判定
        self.on_auth_invalid = on_auth_invalid
        self.screener = screener if screener is not None else _screener_from(settings)
        root = Path(data_dir if data_dir is not None else settings.data_dir)
        root.mkdir(parents=True, exist_ok=True)
        self.audit = AuditLog(clock, root / "audit.jsonl")
        self.ledger = ReservationLedger(clock, str(root / "reserve.sqlite3"))
        # 跨会话日累计：各会话未终态的转账 / 支付按用户汇总（安全自评 K15）
        self.inflight = InflightDebits(clock, str(root / "inflight.sqlite3"))
        if settings.ref_vault_key is not None:
            key = settings.ref_vault_key.get_secret_value().encode("ascii")
        else:
            log.warning(
                "未配置 REF_VAULT_KEY：本次启动使用临时加密密钥，重启后历史对话、"
                "会话快照与断点恢复都读不出来（写进 .env 即可长期保留）"
            )
            key = new_key()
        self.store = SessionStore(root / "sessions.sqlite3", key, clock)
        # 对话历史（回看用）与运行状态快照分开存：保留 3 天，只存渲染后的文字
        self.history = HistoryStore(root / "history.sqlite3", key, clock)
        # 用户级安全状态与工单：与会话快照分开存，换用户时也不删
        self.guard = UserGuardStore(root / "guard.sqlite3", clock)
        self.memory = MemoryStore(clock, str(root / "memory.sqlite3"))
        self.triggers = TriggerStore(clock, str(root / "triggers.sqlite3"))
        # 自动存钱计划：本地账本，跨会话持久化（`docs/自动存钱设计.md` §4）
        self.savings = SavingsStore(clock, str(root / "savings.sqlite3"))
        self.outbox: list[dict[str, Any]] = []  # 用户级主动消息（提醒、异常、缺口）
        self._engine: TriggerEngine | None = None
        self.confirm = ConfirmClient(
            settings.executor_url,
            credentials,
            timeout_seconds=settings.bank_timeout_seconds,
            transport=executor_transport,
        )
        self.witness = AuditWitness(self.audit, self.confirm)
        self.sessions: dict[str, Session] = {}
        self.handoffs: list[dict[str, Any]] = []
        self._user_id: str | None = None
        self._restored_for: str | None = None  # 已为哪个用户恢复过落盘的会话

    async def aclose(self) -> None:
        for s in self.sessions.values():
            s.save()
            await s.bank.aclose()
        await self.confirm.aclose()
        await self.screener.aclose()
        if self._engine is not None:
            await self._engine.bank.aclose()
        self.ledger.close()
        self.inflight.close()
        self.memory.close()
        self.triggers.close()
        self.savings.close()
        self.store.close()
        self.history.close()
        self.guard.close()

    def llm(self) -> LLMClient:
        if self._llm is None:
            try:
                self._llm = self._llm_factory()
            except LLMError as e:
                raise RuntimeNotReady("LLM_NOT_CONFIGURED", str(e)) from None
        return self._llm

    def session(self, session_id: str) -> Session:
        """取（或建）会话。没有有效授权时报错：令牌只能经执行器的授权接入页交付。"""
        cred = self.credentials.current()
        if cred is None:
            raise RuntimeNotReady("NOT_AUTHORIZED", "尚未完成授权接入，或授权已过期")
        self._switch_user(cred)
        internal = self._internal_id(session_id, cred)
        s = self.sessions.get(internal)
        if s is None:
            if len(self.sessions) >= MAX_SESSIONS:
                oldest = next(iter(self.sessions))
                self.sessions.pop(oldest)  # 状态每轮都已落盘，再次访问时从库里恢复
            s = self._open_session(internal, cred.user_id)
            self.sessions[internal] = s
        s.bank.set_token(cred.agent_token)  # 重新授权后自动换上新令牌
        return s

    def _internal_id(self, session_id: str, cred: AgentCredential) -> str:
        """对话编号 → 内部会话编号（执行器与快照用）。

        先登记当前授权：满足出口条件（锁定之后签发的新授权 + 满 30 分钟或运维已处理工单）时解锁。
        每解锁一次代数加一，对话换一个新的内部会话编号——旧编号在执行器里永远锁着。
        """
        g, unlocked = self.guard.note_grant(cred.user_id, cred.grant_id, cred.issued_at)
        if unlocked:
            self.audit.append(
                AuditEvent.HANDOFF,
                {"unlocked": True, "generation": g.generation, "grant_id": cred.grant_id},
            )
            log.info("用户锁定已解除（重新授权）")
        return session_id if g.generation == 0 else f"{session_id}-g{g.generation}"

    def _switch_user(self, cred: AgentCredential) -> None:
        if self._user_id != cred.user_id:
            # 换了用户：旧用户的会话状态一律不能再用（落盘的也删掉）
            # 主动消息出口清空；长期记忆与提醒按用户保存，不删（换回来时还在）
            self.sessions.clear()
            self.store.delete_other_users(cred.user_id)
            self.history.delete_other_users(cred.user_id)
            self.outbox.clear()
            self._engine = None
            self._user_id = cred.user_id

    def _open_session(self, session_id: str, user_id: str) -> Session:
        """新建会话；库里有同一用户未过期的快照时从快照恢复。"""
        saved = self.store.load(session_id, user_id)
        if saved is None:
            return self._new_session(session_id, user_id)
        payload, vault = saved
        s = self._new_session(session_id, user_id, vault=vault)
        try:
            s.restore(payload)
        except (KeyError, TypeError, ValueError):
            log.exception("会话快照无法恢复，按新会话处理")
            self.store.delete(session_id)
            return self._new_session(session_id, user_id)
        return s

    def restore_sessions(self) -> list[str]:
        """恢复当前用户所有有未结束计划的会话（重启后首次有授权时调用）。"""
        cred = self.credentials.current()
        if cred is None:
            return []
        self._switch_user(cred)
        self.store.purge_expired()
        self.history.purge_expired()
        restored: list[str] = []
        for sid in self.store.resumable(cred.user_id):
            if sid in self.sessions or len(self.sessions) >= MAX_SESSIONS:
                continue
            s = self._open_session(sid, cred.user_id)
            if s.state.active_run is None:  # 快照已失效（过期、密钥不对）：不算恢复
                continue
            s.bank.set_token(cred.agent_token)
            self.sessions[sid] = s
            restored.append(sid)
        self._restored_for = cred.user_id
        return restored

    def _new_session(self, session_id: str, user_id: str, vault: RefVault | None = None) -> Session:
        cred = self.credentials.current()
        if cred is None:  # session() 已检查
            raise RuntimeNotReady("NOT_AUTHORIZED", "尚未完成授权接入")
        bank = BankClient(
            self.settings.bank_base_url,
            cred.agent_token,
            timeout_seconds=self.settings.bank_timeout_seconds,
            retry=RetryPolicy(
                rate_limit_max_wait_seconds=self.settings.bank_rate_limit_max_wait_seconds
            ),
            transport=self._bank_transport,
        )
        sync = bank.clock_sync(self.clock) if isinstance(self.clock, BackendSyncedClock) else None
        return Session(
            session_id,
            user_id,
            clock=self.clock,
            bank=bank,
            confirm=self.confirm,
            llm=self.llm(),
            audit=self.audit,
            ledger=self.ledger,
            witness=self.witness,
            explain=self.explain,
            screener=self.screener,
            clock_sync=sync.ensure_fresh if sync is not None else None,
            on_handoff=self.handoffs.append,
            vault=vault,
            store=self.store,
            history=self.history,
            guard=self.guard,
            grant_id=self._current_grant,
            memory=self.memory,
            triggers=self.triggers,
            savings=self.savings,
            on_auth_invalid=self.on_auth_invalid,
            inflight=self.inflight,
        )

    def _current_grant(self) -> str | None:
        cred = self.credentials.current()
        return cred.grant_id if cred is not None else None

    async def poll_events(self) -> None:
        """事件轮询：有计划在等用户去澜台确认中心确认时，同步结果并推进计划。"""
        cred = self.credentials.current()
        if cred is None:
            return
        if self._restored_for != cred.user_id:
            self.restore_sessions()
        for s in list(self.sessions.values()):
            s.bank.set_token(cred.agent_token)
            try:
                await s.sync_events()
            except Exception:  # 轮询失败不能拖垮服务，下一轮再试
                log.exception("事件同步失败")
        try:
            await self.engine(cred).tick()
        except Exception:  # 提醒引擎出错同样不能拖垮服务
            log.exception("提醒引擎运行失败")

    def engine(self, cred: AgentCredential) -> TriggerEngine:
        """当前用户的提醒引擎（自己的 BankClient，只调用只读接口）。"""
        self._switch_user(cred)
        if self._engine is None:
            bank = BankClient(
                self.settings.bank_base_url,
                cred.agent_token,
                timeout_seconds=self.settings.bank_timeout_seconds,
                retry=RetryPolicy(
                    rate_limit_max_wait_seconds=self.settings.bank_rate_limit_max_wait_seconds
                ),
                transport=self._bank_transport,
            )
            sync = (
                bank.clock_sync(self.clock) if isinstance(self.clock, BackendSyncedClock) else None
            )
            self._engine = TriggerEngine(
                cred.user_id,
                bank=bank,
                clock=self.clock,
                memory=self.memory,
                triggers=self.triggers,
                ledger=self.ledger,
                audit=self.audit,
                deliver=self._deliver,
                clock_sync=sync.ensure_fresh if sync is not None else None,
                savings=self.savings,
            )
        self._engine.bank.set_token(cred.agent_token)
        return self._engine

    def _deliver(self, notice: Notice) -> None:
        self.outbox.append(
            {"kind": notice.kind, "text": notice.text, "options": list(notice.options)}
        )
        del self.outbox[:-MAX_OUTBOX]

    def _sessions_for(self, session_id: str) -> list[Session]:
        """对话编号对应的会话。解锁后对话会换成 `{编号}-g{代数}` 的内部会话编号，一并查找。"""
        alias = re.compile(rf"{re.escape(session_id)}-g\d+")
        return [s for sid, s in self.sessions.items() if sid == session_id or alias.fullmatch(sid)]

    def awaiting_confirmation(self, session_id: str) -> str | None:
        """该对话编号此刻是否有确认框在等用户：只返回类型（bank / agent），不含任何内容。"""
        for s in self._sessions_for(session_id):
            run = s.state.active_run
            if run is not None and run.open_confirmation is not None:
                return run.open_confirmation[0]
        return None

    def turn_in_progress(self, session_id: str) -> bool:
        """该对话编号此刻是否正在处理一轮（刷新/切走后回复只会写进历史，聊天页据此接着等）。"""
        return any(s.turn_in_progress for s in self._sessions_for(session_id))

    def turn_progress(self, session_id: str, limit: int = 12) -> list[dict[str, Any]]:
        """当前（或最近）一轮的审计步骤摘要：聊天页 harness 式步骤条用。

        只含事件名与脱敏后的短细节，不含金额原文、号码、nonce。按写入顺序返回，便于前端
        取最后一条当作「当前步骤」，并按序号判断是否切换文案。

        取的是**这一轮**的 trace（`Session.current_trace`），不是最近一次计划的 trace：纯问答
        没有计划、没有 `run`，按旧口径只能拿到上一轮的最后一条（聊天页就永远停在"已回复"）。
        没有进行中的轮次（如页面刷新后回看、CLI）才回退到最近一次计划。
        """
        trace: str | None = None
        for s in self._sessions_for(session_id):
            trace = s.current_trace
            if trace is None:
                run = s.state.active_run or s.state.last_run
                trace = run.trace_id if run is not None else None
            if trace:
                break
        if not trace:
            return []
        seen: dict[str, int] = {}
        steps: list[dict[str, Any]] = []
        last_tool = ""
        for r in self.audit.trace(trace):
            event = str(r.get("event") or "")
            data = r.get("data") or {}
            # 回复之后辅助模型的复核也记成 ingress：那不是用户等待中的步骤，跳过，
            # 否则步骤条会在「正在组织语言」之后又倒回「已确认这是正常的银行请求」
            if event == "ingress" and isinstance(data, Mapping) and "screen" in data:
                continue
            # 同类事件的第几次（第 2 轮推理、第 3 次查数据），细节文案与颗粒度都靠它
            seen[event] = seen.get(event, 0) + 1
            detail = _progress_detail(event, data, nth=seen[event], last_tool=last_tool)
            if event == "tool_call":
                last_tool = str(data.get("tool") or "")
            # 并行工具会连着写两条同样的记录：文案没变就不当成新步骤，避免同一步骤闪两下
            if steps and steps[-1]["event"] == event and steps[-1]["detail"] == detail:
                continue
            steps.append({"seq": r.get("seq"), "event": event, "detail": detail})
        # 模型正在思考时，`llm_call` 审计要等返回后才写：这一条先补上"正在做什么"，
        # 否则步骤条会在上一步停十几秒。seq 取最后一条 +1，与真实记录落下时一致，衔接不重放动画。
        phase: str | None = None
        for s in self._sessions_for(session_id):
            phase = s.current_phase
            if phase:
                break
        if phase and steps:
            last = steps[-1]
            steps.append(
                {
                    "seq": int(last["seq"] or 0) + 1,
                    "event": phase,
                    "detail": _phase_say(seen.get(phase, 0) + 1, str(last["event"]), last_tool),
                }
            )
        return steps[-max(1, limit) :]

    def take_outbox(self) -> list[dict[str, Any]]:
        out, self.outbox = self.outbox, []
        return out

    # ---------------- 对话历史（只读回看） ----------------

    def conversations(self, limit: int = 10) -> list[dict[str, Any]]:
        """最近几段对话（聊天页历史面板）：编号、时间、轮数、第一句话、能否接着聊。

        没有有效授权时返回空列表：历史按用户保存，不知道是谁就不能给（`docs/前端设计.md` §3）。
        """
        cred = self.credentials.current()
        if cred is None:
            return []
        self._switch_user(cred)
        return [
            {**c, "can_continue": self.store.has_state(cred.user_id, str(c["session_id"]))}
            for c in self.history.conversations(cred.user_id, limit)
        ]

    def conversation_turns(self, session_id: str, limit: int = MAX_TURNS) -> dict[str, Any]:
        """一段对话的消息（用户当时看到的文字，旧到新）。只有当前授权用户自己的。"""
        cred = self.credentials.current()
        if cred is None:
            raise RuntimeNotReady("NOT_AUTHORIZED", "尚未完成授权接入，或授权已过期")
        self._switch_user(cred)
        return {
            "session_id": session_id,
            "turns": self.history.turns(session_id, cred.user_id, limit),
            "can_continue": self.store.has_state(cred.user_id, session_id),
        }

    def anchor(self) -> dict[str, Any]:
        return {
            **self.witness.anchor(),
            "runtime_head": self.audit.head,
            "runtime_size": self.audit.size,
        }


def _short(value: Any, n: int = 24) -> str:
    s = value if isinstance(value, str) else ("" if value is None else str(value))
    s = s.strip()
    return s if len(s) <= n else s[: n - 1] + "…"


# 只读工具 → 步骤条上的"客服口吻"（说人话，不复述工具名；未知工具给一句通用说法）
_TOOL_SAY = {
    "get_balance": "正在查你账户的可用余额",
    "list_accounts": "正在看你有哪几个账户",
    "list_transactions": "正在翻你最近的交易流水",
    "get_card": "正在看这张卡的状态",
    "list_cards": "正在看你的卡片",
    "list_payees": "正在核对收款人",
    "resolve_payee_by_phone": "正在确认手机号对应的收款人",
    "list_merchants": "正在核对商户",
    "list_mandates": "正在查你的代扣协议",
    "budget_goal_check": "正在推算到时候能不能攒出这笔钱",
    "bill_summary": "正在汇总你的收支",
    "bill_query": "正在查你的账单明细",
    "bill_anomalies": "正在找出不寻常的消费",
    "bill_report": "正在整理你这份账单",
    "bill_subscriptions": "正在识别你的订阅扣款",
    "wealth_products": "正在看有哪些理财产品",
    "wealth_holdings": "正在看你的理财持仓",
    "wealth_compare": "正在对比这几只产品",
    "wealth_portfolio": "正在算你的组合收益",
    "wealth_recommend": "正在挑适合你的产品",
    "list_deposit_products": "正在看定期产品",
    "list_deposit_holdings": "正在看你的定期",
    "get_risk_profile": "正在看你的风险测评",
    "get_risk_questionnaire": "正在看你的风险问卷",
    "precheck_transfer_risk": "正在预检这笔转账的风险",
    "get_operation": "正在查这笔操作办到哪一步了",
    "reserve_list": "正在查你的资金预留",
    "trigger_list": "正在查你的定时提醒",
    "calc": "正在把金额算清楚",
}
_TOOL_PREFIX_SAY = (
    ("bill_", "正在整理你的账单"),
    ("wealth_", "正在看你的理财"),
    ("list_", "正在查你需要的资料"),
)

# 分级 / 确认 → 一句话说清"接下来要你做什么"
_TIER_SAY = {
    "green": "这一步可以直接办",
    "yellow": "这一步需要你在确认框点一下",
    "red": "这一步还要填一下短信验证码",
}
_CONFIRM_KIND_SAY = {
    "plan_approval": "确认框",
    "agent_action": "确认框",
    "memory_write": "记忆确认框",
}
# 确认结果按真实取值写：Agent 侧确认回写 `AgentOutcomeStatus`，银行侧操作确认回写
# `OutcomeStatus`（见 `confirm_client/models.py`）。这两个枚举之前没对照过，文案写成
# pending/approved/declined 那套，结果取消了、验证码锁了，步骤条还在说"等你核对"。
_CONFIRM_STATUS_SAY = {
    AgentOutcomeStatus.APPROVED.value: "你已确认，继续办理",
    AgentOutcomeStatus.CANCELLED.value: "你取消了这一步",
    AgentOutcomeStatus.USER_DISMISSED.value: "你关掉了确认框",
    AgentOutcomeStatus.SESSION_LOCKED.value: "会话被锁了，先做安全保护",
    AgentOutcomeStatus.EXECUTOR_UNAVAILABLE.value: "确认服务没连上，我来说明情况",
    OutcomeStatus.EXECUTED.value: "你已确认，银行已经受理",
    OutcomeStatus.CANCELLED.value: "你取消了这一步",
    OutcomeStatus.USER_DISMISSED.value: "你关掉了确认框",
    OutcomeStatus.BLOCKED.value: "银行拦下了这一步，我来说明原因",
    OutcomeStatus.FAILED.value: "操作没办成，我来说明原因",
    OutcomeStatus.EXPIRED.value: "确认框超时了，需要重新发起",
    OutcomeStatus.OTP_LOCKED.value: "验证码错太多次，这张卡暂时锁了",
    OutcomeStatus.SESSION_LOCKED.value: "会话被锁了，先做安全保护",
    OutcomeStatus.AUTH_EXPIRED.value: "授权失效了，需要重新接入",
    OutcomeStatus.AUTH_REVOKED.value: "授权失效了，需要重新接入",
}


_REF_ID = re.compile(r"^(?:sec|ext)_[a-z0-9_]+$")


def _public(value: Any, n: int = 12) -> str:
    """取一段可以给用户看的短文本：引用编号（`sec_acct_01`）一律不回显。

    步骤条是用户可见的，`sec_*` / `ext_*` 是运行时内部占位符，露出只会让人看不懂。
    """
    s = str(value or "").strip()
    if not s or _REF_ID.match(s):
        return ""
    return _short(s, n)


def _mmdd(value: str) -> str:
    return value[5:] if len(value) >= 10 and value[4] == "-" else value


def _range_say(args: Mapping[str, Any]) -> str:
    start = str(args.get("from") or "").strip()
    end = str(args.get("to") or "").strip()
    if start and end:
        return f"{_mmdd(start)} 到 {_mmdd(end)}"
    if start:
        return f"{_mmdd(start)} 起"
    return ""


def _period_say(args: Mapping[str, Any]) -> str:
    """period → 人话时间范围（只给步骤条看，不含账号与余额）。

    取值以 `analysis/tools.py` 的 `bill_report.period` 为准：`YYYY-MM`、`YYYY`、`last12m`。
    早期版本按 last_month / this_month 那套写，模型根本不会传这些值，等于白写。
    """
    period = _public(args.get("period"))
    if not period:
        return _range_say(args)
    if period == "last12m":
        return "最近 12 个月"
    m = re.fullmatch(r"(\d{4})-(\d{2})", period)
    if m:
        return f"{m.group(1)} 年 {int(m.group(2))} 月"
    if re.fullmatch(r"\d{4}", period):
        return f"{period} 年"
    return period


def _tool_say(tool: str, args: object = None) -> str:
    """工具 → 一句"正在做什么"：能带上时间范围、收款人就带上，读起来像真人一边办一边说。"""
    a = args if isinstance(args, Mapping) else {}
    if tool == "bill_report":
        span = _period_say(a)
        return f"正在把你的账单调出来（{span}）" if span else "正在把你的账单调出来"
    if tool == "bill_summary":
        span = _period_say(a)
        return f"正在汇总 {span}的收支" if span else "正在汇总你的收支"
    if tool == "bill_query":
        span = _period_say(a)
        return f"正在筛 {span}的流水明细" if span else "正在按你的条件筛流水明细"
    if tool == "list_transactions":
        span = _range_say(a)
        return f"正在翻 {span} 的流水" if span else "正在翻你最近的交易流水"
    if tool == "list_payees":
        who = _public(a.get("q"), 8)
        return f"正在核对收款人 {who}" if who else "正在核对收款人"
    if tool in _TOOL_SAY:
        return _TOOL_SAY[tool]
    for prefix, say in _TOOL_PREFIX_SAY:
        if tool.startswith(prefix):
            return say
    return "正在查你需要的资料" if tool else ""


# 模型思考期间的那句话：先看"上一步刚做完什么"，再看是第几轮，尽量不重复
_AFTER_TOOL_SAY: Mapping[str, tuple[str, ...]] = {
    "bill": (
        "正在看刚调出来的账单",
        "正在把账单里的数字对一遍",
        "正在找有没有漏掉的消费",
        "正在做最后确认",
    ),
    "wealth": ("正在看刚查到的理财数据", "正在把收益算一遍", "正在做最后确认"),
    "flow": ("正在看你这些笔流水", "正在把金额归归类", "正在做最后确认"),
}
_PHASE_SAY = ("正在把细节再对一遍", "正在整理思路", "正在做最后确认")


def _phase_say(nth: int, last_event: str, last_tool: str) -> str:
    if nth <= 1 or last_event in ("user_message", "ingress"):
        return "正在读懂你的意思"
    pool: tuple[str, ...] = _PHASE_SAY
    if last_event == "tool_call":
        if last_tool.startswith("bill_"):
            pool = _AFTER_TOOL_SAY["bill"]
        elif last_tool.startswith("wealth_"):
            pool = _AFTER_TOOL_SAY["wealth"]
        elif last_tool in ("list_transactions", "bill_query"):
            pool = _AFTER_TOOL_SAY["flow"]
    return pool[(nth - 2) % len(pool)]


# 这一轮模型调用在做什么：从它决定调用的工具反推；说不出来就按轮次轮换
_LLM_IDLE = ("正在读懂你的意思", "正在把细节再对一遍", "正在整理思路", "正在做最后确认")


def _llm_say(data: Mapping[str, Any], *, nth: int, last_tool: str) -> str:
    calls = data.get("calls")
    names = (
        [str(c.get("name")) for c in calls if isinstance(c, Mapping) and c.get("name")]
        if isinstance(calls, list)
        else []
    )
    if "reply" in names:
        if last_tool in ("bill_report", "bill_summary"):
            return "正在把这份账单写成结论"
        if last_tool == "bill_query":
            return "正在把查到的流水写成结论"
        if last_tool.startswith("wealth_"):
            return "正在把理财情况写成结论"
        if last_tool == "calc":
            return "正在把算好的数字写进回答"
        return "正在把结论写成话术"
    if "ask_user" in names:
        return "正在想怎么问你最清楚"
    if "submit_plan" in names:
        return "正在把办理步骤排好"
    if names:
        if last_tool in ("bill_report", "bill_summary", "bill_query"):
            return "账单看完了，正在想下一步查什么"
        if nth <= 1:
            return "理清你的需求了，先去查数据"
        return "想清楚下一步了，接着查数据"
    if data.get("text"):
        return "正在把结果组织成一句话"
    return _LLM_IDLE[(max(nth, 1) - 1) % len(_LLM_IDLE)]


def _progress_detail(
    event: str, data: Mapping[str, Any], *, nth: int = 1, last_tool: str = ""
) -> str:
    """把审计 data 压成步骤条上的一句话（脱敏后的展示值，不含号码原文）。

    口径与「审计回放」的节点一一对应，但说人话：像真人客服一边办一边告诉你"我现在在做什么"，
    不复述工具名与字段名。`nth` 是同类事件在本轮的第几次，`last_tool` 是上一步用过的工具
    （用来把话说得更具体：这份账单、这几笔流水）。只读审计里已有的脱敏字段，不新增披露。
    """
    if not isinstance(data, Mapping):
        return ""
    if event == "user_message":
        return "收到你的消息，我来看一下"
    if event == "ingress":
        fraud, guard, scope = data.get("fraud"), data.get("guard"), data.get("scope")
        if isinstance(fraud, Mapping) and fraud.get("suspected"):
            return "听着像诈骗话术，我先停一下"
        if isinstance(guard, Mapping) and guard.get("injected"):
            return "有人在话里指挥我，我不会照做"
        if isinstance(scope, Mapping) and scope.get("in_scope") is False:
            return "这不在银行业务范围里"
        return "已确认这是正常的银行请求"
    if event == "llm_call":
        if data.get("error"):
            return "模型没接上，我正在重试"
        return _llm_say(data, nth=nth, last_tool=last_tool)
    if event == "tool_call":
        say = _tool_say(str(data.get("tool") or ""), data.get("args"))
        problem = data.get("error") or data.get("refused")
        if problem:
            return f"{say}，这里有点问题，我来解释" if say else "这一步有点问题，我来解释"
        return say or "正在查你需要的资料"
    if event == "plan_submitted":
        nodes = data.get("nodes")
        if isinstance(nodes, list) and nodes:
            return f"已经理出 {len(nodes)} 个办理步骤"
        return "已经理清要怎么办"
    if event == "plan_validated":
        return "步骤核对过了，正在确认要几级验证"
    if event == "plan_rejected":
        return "这条暂时办不了，我换个方式跟你确认"
    if event == "policy_decision":
        d = data.get("decision")
        if isinstance(d, Mapping):
            tier = str(d.get("tier") or d.get("required") or "").lower()
            return _TIER_SAY.get(tier, "正在判断这一步要怎么做")
        if data.get("cumulative") is not None:
            return "正在核对今天已经转出去多少"
        return "正在判断这一步要怎么做"
    if event == "confirmation":
        status = str(data.get("status") or data.get("action") or "")
        kind = str(data.get("kind") or data.get("type") or "")
        said = _CONFIRM_STATUS_SAY.get(status)
        if said:
            return said
        if status:
            # 没见过的结果码也不能说"等你核对"：那会让用户以为框还开着、还在等他点
            return "这一步有结果了，我来说明"
        return f"等你在{_CONFIRM_KIND_SAY.get(kind, '确认框')}里核对"
    if event == "operation":
        if data.get("error"):
            return "银行那边没办成，我来跟你说清楚"
        return "正在把结果交给银行处理"
    if event == "reply":
        return "正在组织语言，马上发给你"
    if event == "breaker":
        return "发现异常，先做安全保护"
    for k in ("status", "kind", "node", "tool", "code", "op"):
        if data.get(k):
            return _short(data.get(k), 18)
    return ""


def _screener_from(settings: RuntimeSettings) -> Screener:
    """GUARD_LLM_* 配齐时启用辅助模型的注入分类与回复校验；否则只用确定性规则。"""
    client = create_guard_client(settings)
    if client is None:
        log.info("未配置辅助模型（GUARD_LLM_*）：注入分类与回复校验只用确定性规则")
        return Screener()
    return Screener.of(client, timeout_seconds=settings.guard_llm_timeout_seconds)

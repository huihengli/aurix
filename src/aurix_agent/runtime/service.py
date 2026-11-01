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
from aurix_agent.graph import Session
from aurix_agent.graph.history import MAX_TURNS, HistoryStore
from aurix_agent.graph.persist import SessionStore
from aurix_agent.llm import LLMClient, LLMError, create_guard_client, create_llm_client
from aurix_agent.memory import MemoryStore
from aurix_agent.policy.user_guard import UserGuardStore
from aurix_agent.refs import RefVault, new_key
from aurix_agent.reserve import ReservationLedger
from aurix_agent.runtime.credentials import AgentCredential, CredentialStore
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
        self.memory.close()
        self.triggers.close()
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
            on_auth_invalid=self.on_auth_invalid,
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
        """
        trace: str | None = None
        for s in self._sessions_for(session_id):
            run = s.state.active_run or s.state.last_run
            if run is not None:
                trace = run.trace_id
                break
        if not trace:
            return []
        records = self.audit.trace(trace)[-max(1, limit) :]
        return [
            {
                "seq": r.get("seq"),
                "event": str(r.get("event") or ""),
                "detail": _progress_detail(str(r.get("event") or ""), r.get("data") or {}),
            }
            for r in records
        ]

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


def _progress_detail(event: str, data: Mapping[str, Any]) -> str:
    """把审计 data 压成步骤条上的一行短细节（脱敏后的展示值，不含号码原文）。"""
    if not isinstance(data, Mapping):
        return ""
    if event == "user_message":
        return _short(data.get("text"), 20) or "收到消息"
    if event == "ingress":
        screen = data.get("screen")
        if isinstance(screen, Mapping):
            for k in ("fraud", "injection", "risk", "verdict", "action", "error"):
                if screen.get(k):
                    return _short(screen.get(k))
        return "筛查完成"
    if event in ("plan_submitted", "plan_validated"):
        return _short(data.get("plan_id") or data.get("plan_hash"), 18) or "计划"
    if event == "plan_rejected":
        return _short(data.get("code") or data.get("issue") or data.get("message"), 18) or "未通过"
    if event == "policy_decision":
        d = data.get("decision")
        if isinstance(d, Mapping):
            tool = d.get("tool") or data.get("node")
            tier = d.get("tier") or d.get("required")
            return " · ".join(_short(x) for x in (tool, tier) if x) or "分级判定"
        return _short(data.get("node") or data.get("tool"), 18) or "分级判定"
    if event == "confirmation":
        kind = data.get("kind") or data.get("type")
        st = data.get("status") or data.get("action") or data.get("result")
        return " · ".join(_short(x) for x in (kind, st) if x) or "确认"
    if event == "operation":
        val = data.get("status") or data.get("error") or data.get("node") or data.get("plan")
        return _short(val, 18) or "执行结果"
    if event == "reply":
        return "已回复" if data.get("kind") else _short(data.get("kind") or "已回复", 12)
    if event == "llm_call":
        return _short(data.get("tool") or data.get("error") or "模型推理", 18)
    if event == "tool_call":
        tool = data.get("tool")
        err = data.get("error") or data.get("refused")
        return " · ".join(_short(x) for x in (tool, err) if x) or "只读工具"
    if event == "breaker":
        return " · ".join(_short(x) for x in (data.get("event"), data.get("level")) if x) or "熔断"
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

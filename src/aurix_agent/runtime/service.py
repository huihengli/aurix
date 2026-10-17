"""运行时服务：持有共享组件（审计、预留账本、确认执行器客户端、大模型），按会话创建编排。

- 会话按 `session_id` 隔离：各自的 Ref Vault、ID 登记表、待处理操作表、熔断器、重试禁令；
- 审计链、预留账本跨会话共享（账本跨会话持久化，`docs/Agent详细设计.md` §17.2）；
- Agent 令牌只从 `CredentialStore` 取（授权接入时由执行器转交），每次对话前同步到各会话的
  BankClient；换了用户的授权会清掉旧用户的会话。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from aurix_agent.audit import AuditLog
from aurix_agent.audit.witness import AuditWitness
from aurix_agent.bank import BankClient, RetryPolicy
from aurix_agent.confirm_client import ConfirmClient
from aurix_agent.graph import Session
from aurix_agent.llm import LLMClient, LLMError, create_llm_client
from aurix_agent.reserve import ReservationLedger
from aurix_agent.runtime.credentials import CredentialStore
from aurix_common.clock import BackendSyncedClock, Clock
from aurix_common.config import RuntimeSettings

log = logging.getLogger(__name__)

MAX_SESSIONS = 50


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
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.credentials = credentials
        self._llm = llm
        self._llm_factory = llm_factory or (lambda: create_llm_client(settings))
        self._bank_transport = bank_transport
        self.explain = explain
        root = Path(data_dir if data_dir is not None else settings.data_dir)
        root.mkdir(parents=True, exist_ok=True)
        self.audit = AuditLog(clock, root / "audit.jsonl")
        self.ledger = ReservationLedger(clock, str(root / "reserve.sqlite3"))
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

    async def aclose(self) -> None:
        for s in self.sessions.values():
            await s.bank.aclose()
        await self.confirm.aclose()
        self.ledger.close()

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
        if self._user_id != cred.user_id:
            self.sessions.clear()  # 换了用户：旧用户的会话状态一律不能再用
            self._user_id = cred.user_id
        s = self.sessions.get(session_id)
        if s is None:
            if len(self.sessions) >= MAX_SESSIONS:
                oldest = next(iter(self.sessions))
                self.sessions.pop(oldest)
            s = self._new_session(session_id, cred.user_id)
            self.sessions[session_id] = s
        s.bank.set_token(cred.agent_token)  # 重新授权后自动换上新令牌
        return s

    def _new_session(self, session_id: str, user_id: str) -> Session:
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
            clock_sync=sync.ensure_fresh if sync is not None else None,
            on_handoff=self.handoffs.append,
        )

    async def poll_events(self) -> None:
        """事件轮询：有计划在等用户去澜台确认中心确认时，同步结果并推进计划。"""
        if self.credentials.current() is None:
            return
        for s in list(self.sessions.values()):
            try:
                await s.sync_events()
            except Exception:  # 轮询失败不能拖垮服务，下一轮再试
                log.exception("事件同步失败")

    def anchor(self) -> dict[str, Any]:
        return {
            **self.witness.anchor(),
            "runtime_head": self.audit.head,
            "runtime_size": self.audit.size,
        }

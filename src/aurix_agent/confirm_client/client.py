"""运行时 → 确认执行器的客户端。不持有执行器令牌，也不能操作确认框。

计划执行器在每个 prepare 节点之后调用 `confirm_operation`（大模型没有确认类工具）：
1. P1（运行时侧）：只为本会话待处理操作表里、由 Aurix 自己 prepare 的操作发请求；
2. `POST /confirmations` → 长轮询 `GET /confirmations/{id}?wait=` 直到有结果；
3. 执行器连不上时写回 `EXECUTOR_UNAVAILABLE`，由上层告诉用户可去澜台确认中心处理。

Agent 侧确认（`agent_action` / `plan_approval` / `memory_write`）同理；拿到的放行凭证
在调用接口或写记忆之前用 `verify_approval` 核销（用**当前**参数重新算哈希）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Literal

import httpx
from pydantic import ValidationError

from aurix_agent.bank import PendingOperations
from aurix_agent.confirm_client.models import (
    AgentConfirmationOutcome,
    AgentKind,
    AgentOutcomeStatus,
    AgentStep,
    ConfirmationOutcome,
    Expected,
    OutcomeError,
    OutcomeStatus,
    WitnessReceipt,
    payload_hash,
)
from aurix_agent.runtime.credentials import CredentialStore

log = logging.getLogger(__name__)

Tier = Literal["green", "yellow", "red"]
RequiredMin = Literal["confirm", "otp"]

# 确认会话一建好就把编号交给调用方：用户在对话里说"算了"时，计划执行器凭它请执行器关框
OnSubmitted = Callable[[str], None]

POLL_SECONDS = 30.0
# 银行操作 5 分钟过期；再留一点余量给执行器写回
MAX_TOTAL_WAIT_SECONDS = 330.0


class ConfirmClient:
    def __init__(
        self,
        base_url: str,
        credentials: CredentialStore,
        *,
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._credentials = credentials
        self._http = httpx.AsyncClient(
            base_url=base_url, timeout=timeout_seconds + POLL_SECONDS, transport=transport
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---------------- 银行操作确认 ----------------

    async def confirm_operation(
        self,
        pending: PendingOperations,
        operation_id: str,
        *,
        expected: Expected,
        agent_tier: Tier,
        required_min: RequiredMin,
        bank_now: datetime,
        session_id: str,
        trace_id: str,
        plan_id: str | None = None,
        node_id: str | None = None,
        max_wait_seconds: float = MAX_TOTAL_WAIT_SECONDS,
        on_submitted: OnSubmitted | None = None,
    ) -> ConfirmationOutcome:
        """发起确认并等到结果。任何情况下都返回一个结果，不抛异常。"""
        entry = pending.get(operation_id)
        if entry is None or (plan_id, node_id) != (entry.plan_id, entry.node_id):
            return _local(operation_id, OutcomeStatus.OPERATION_NOT_REGISTERED)
        cred = self._credentials.current()
        if cred is None:
            return _local(operation_id, OutcomeStatus.AUTH_EXPIRED)
        body = {
            "operation_id": operation_id,
            "grant_id": cred.grant_id,
            "session_id": session_id,
            "trace_id": trace_id,
            "plan_id": plan_id,
            "node_id": node_id,
            "expected": expected.model_dump(exclude_none=True),
            "agent_tier": agent_tier,
            "required_min": required_min,
            "bank_now": bank_now.isoformat(),
        }
        data = await self._post("/confirmations", body)
        if data is None:
            return _local(operation_id, OutcomeStatus.EXECUTOR_UNAVAILABLE)
        cid = str(data.get("confirmation_id", ""))
        if on_submitted is not None:
            on_submitted(cid)
        waited = 0.0
        while data.get("status") != "done" and waited < max_wait_seconds:
            step = min(POLL_SECONDS, max_wait_seconds - waited)
            polled = await self._get(f"/confirmations/{cid}", {"wait": step})
            if polled is None:
                return _local(operation_id, OutcomeStatus.EXECUTOR_UNAVAILABLE)
            data = polled
            waited += step
        if data.get("status") != "done":
            await self.abort(cid)
            return _local(operation_id, OutcomeStatus.USER_DISMISSED, "WAIT_TIMEOUT")
        try:
            return ConfirmationOutcome.model_validate(data.get("outcome"))
        except ValidationError:
            return _local(operation_id, OutcomeStatus.EXECUTOR_UNAVAILABLE, "BAD_RESPONSE")

    async def abort(self, confirmation_id: str) -> None:
        """用户在对话里说"算了"、计划被中断：请执行器 reject 并关框。"""
        await self._post(f"/confirmations/{confirmation_id}/abort", {})

    # ---------------- Agent 侧确认 ----------------

    async def request_agent_confirmation(
        self,
        kind: AgentKind,
        *,
        payload: Any,
        session_id: str,
        trace_id: str,
        bank_now: datetime,
        plan_id: str | None = None,
        node_id: str | None = None,
        steps: list[AgentStep] | None = None,
        memory: Mapping[str, str] | None = None,
        urgent: bool = False,
        ttl_seconds: int = 120,
        on_submitted: OnSubmitted | None = None,
    ) -> AgentConfirmationOutcome:
        """`payload` 是要绑定的内容（节点参数 / 整个计划 / 记忆条目），凭证绑定它的哈希。"""
        cred = self._credentials.current()
        if cred is None:
            return AgentConfirmationOutcome(
                kind=kind, status=AgentOutcomeStatus.EXECUTOR_UNAVAILABLE
            )
        body = {
            "kind": kind,
            "grant_id": cred.grant_id,
            "session_id": session_id,
            "trace_id": trace_id,
            "plan_id": plan_id,
            "node_id": node_id,
            "steps": [s.model_dump(exclude_none=True) for s in steps or []],
            "memory": dict(memory) if memory is not None else None,
            "payload_hash": payload_hash(payload),
            "ttl_seconds": ttl_seconds,
            "urgent": urgent,
            "bank_now": bank_now.isoformat(),
        }
        data = await self._post("/agent-confirmations", body)
        if data is None:
            return AgentConfirmationOutcome(
                kind=kind, status=AgentOutcomeStatus.EXECUTOR_UNAVAILABLE
            )
        cid = str(data.get("confirmation_id", ""))
        if on_submitted is not None:
            on_submitted(cid)
        waited = 0.0
        while data.get("status") != "done" and waited <= ttl_seconds:
            polled = await self._get(f"/agent-confirmations/{cid}", {"wait": POLL_SECONDS})
            if polled is None:
                break
            data = polled
            waited += POLL_SECONDS
        try:
            return AgentConfirmationOutcome.model_validate(data.get("outcome"))
        except ValidationError:
            return AgentConfirmationOutcome(
                kind=kind, status=AgentOutcomeStatus.EXECUTOR_UNAVAILABLE
            )

    async def abort_agent(self, confirmation_id: str) -> None:
        """计划被中断时关闭 Agent 侧确认框（计划确认、单个操作确认）。"""
        await self._post(f"/agent-confirmations/{confirmation_id}/abort", {})

    async def verify_approval(
        self,
        token: str,
        kind: AgentKind,
        *,
        payload: Any,
        session_id: str,
        plan_id: str | None = None,
        node_id: str | None = None,
    ) -> bool:
        """核销放行凭证：只有执行器说 valid 才放行；执行器连不上一律视为失败。"""
        data = await self._post(
            "/approvals/verify",
            {
                "token": token,
                "kind": kind,
                "session_id": session_id,
                "plan_id": plan_id,
                "node_id": node_id,
                "payload_hash": payload_hash(payload),
            },
        )
        return data is not None and data.get("valid") is True

    async def witness_audit(self, seq: int, head: str) -> WitnessReceipt | None:
        """请执行器见证运行时审计链头（序号 + 哈希）：之后这段历史即使运行时被攻破也改不了。

        回执里的公钥指纹与检查点哈希用于外部锚定（展示给用户记下）。执行器不可用时返回 None。
        """
        data = await self._post("/audit/witness", {"source": "runtime", "seq": seq, "head": head})
        if data is None or data.get("witnessed") is not True:
            return None
        try:
            return WitnessReceipt.model_validate(data)
        except ValidationError:
            return None

    async def lock_session(self, session_id: str, reason: str) -> bool:
        """运行时熔断器升到会话锁定：执行器拒绝本会话一切新确认并释放未终态操作。"""
        data = await self._post(f"/sessions/{session_id}/lock", {"reason": reason[:100]})
        return data is not None and data.get("locked") is True

    # ---------------- 内部 ----------------

    def _headers(self) -> dict[str, str] | None:
        cred = self._credentials.current()
        if cred is None:
            return None
        return {"Authorization": f"Bearer {cred.executor_key.get_secret_value()}"}

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
        return await self._request("POST", path, json=body)

    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any] | None:
        return await self._request("GET", path, params=params)

    async def _request(self, method: str, path: str, **kw: Any) -> dict[str, Any] | None:
        headers = self._headers()
        if headers is None:
            return None
        try:
            resp = await self._http.request(method, path, headers=headers, **kw)
        except httpx.TransportError as e:
            log.warning("执行器不可用：%s", type(e).__name__)
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        if resp.status_code != 200 or not isinstance(data, dict):
            log.warning(
                "执行器拒绝请求 %s %s: %s",
                method,
                path,
                data.get("code") if isinstance(data, dict) else resp.status_code,
            )
            return None
        return data


def _local(
    operation_id: str, status: OutcomeStatus, code: str | None = None
) -> ConfirmationOutcome:
    """运行时本地判定的结果（没有经过执行器）。"""
    return ConfirmationOutcome(
        operation_id=operation_id,
        status=status,
        error=OutcomeError(code=code or status.value),
    )

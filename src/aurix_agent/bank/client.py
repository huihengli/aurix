"""澜台 `/api/v1` 客户端（只持有 agent_token）。

统一处理（不交给大模型）：
- 路径白名单：只能按工具表访问 `/api/v1/*`；路径参数逐个校验格式，请求发出前再检查一次最终 URL。
- 统一响应解析：`{"ok": true, "data": ...}` 返回 data；失败抛 `BankError`
  （原样保留 code / message）。
- 重试：`RATE_LIMITED` 按 `retry_after_seconds` 退避（等待过长则直接抛出）；5xx 与网络错误只对
  只读接口和带幂等键的 prepare 重试；直接生效的写操作不重试，网络失败标记为"结果未知"。
  `AUTH_*` 永不重试。
- prepare：自动带幂等键与 `agent_context`；成功（含 BLOCKED）后登记到待处理操作表。
- `step_up="otp"`：澜台返回的要求低于 otp 时，立即取消该操作并抛 `STEP_UP_NOT_ENFORCED`，绝不降级。
- 每次成功返回里的 ID 自动登记到 ID 登记表。
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from aurix_agent.bank.clock import BankClockSync, parse_bank_time
from aurix_agent.bank.errors import BankError, ErrorCode, code_for_status
from aurix_agent.bank.idempotency import args_hash, make_idempotency_key
from aurix_agent.bank.models import (
    BankResult,
    OperationStatus,
    OperationView,
    PrecheckView,
    RequiredAction,
)
from aurix_agent.bank.registry import IdRegistry, PendingOperations
from aurix_agent.bank.tools import API_PREFIX, BANK_TOOLS, EVENT_TYPES, BankTool, Category
from aurix_common.clock import BackendSyncedClock
from aurix_common.config import AGENT_TOKEN_PREFIX, RuntimeSettings
from aurix_common.redact import redact

log = logging.getLogger(__name__)

StepUp = Literal["otp"]

_PATH_VALUE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_MONEY = re.compile(r"^\d{1,12}(\.\d{2})$")
_CENT = Decimal("0.01")
_BOOL_ARGS = frozenset({"online", "overseas", "atm"})
_INT_ARGS = frozenset({"limit", "cursor", "after_id"})
_CONTEXT_MAX = 500
_OPERATION_TOOLS = frozenset({"get_operation", "cancel_operation"})


class CallContext(BaseModel):
    """调用上下文：计划节点（决定幂等键）与写入澜台审计的意图摘要。"""

    model_config = ConfigDict(frozen=True)

    plan_id: str | None = None
    node_id: str | None = None
    intent_summary: str | None = Field(None, max_length=_CONTEXT_MAX)
    user_utterance_excerpt: str | None = None  # 应是已替换引用的文本；发出前仍会脱敏、截断


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 2  # 5xx / 网络错误
    backoff_base_seconds: float = 0.5
    rate_limit_max_wait_seconds: float = 5.0  # 建议等待超过它就不等了，交给上层告知用户
    rate_limit_max_retries: int = 1


def format_money(value: object, field: str) -> str:
    """金额/份额 → 两位小数字符串。不接受 float，不做四舍五入（多于两位小数直接拒绝）。"""
    if isinstance(value, bool) or isinstance(value, float):
        raise BankError(ErrorCode.ARGS_INVALID, f"{field} 不能是浮点数或布尔值")
    try:
        if isinstance(value, int | Decimal):
            d = Decimal(value)
        elif isinstance(value, str) and value.strip():
            d = Decimal(value.strip())
        else:
            raise BankError(ErrorCode.ARGS_INVALID, f"{field} 金额格式不合法")
    except InvalidOperation:
        raise BankError(ErrorCode.ARGS_INVALID, f"{field} 金额格式不合法") from None
    if not d.is_finite() or d != d.quantize(_CENT):
        raise BankError(ErrorCode.ARGS_INVALID, f"{field} 最多两位小数")
    text = f"{d:.2f}"
    if not _MONEY.match(text):
        raise BankError(ErrorCode.ARGS_INVALID, f"{field} 金额格式不合法")
    return text


@dataclass(frozen=True)
class _Request:
    path: str
    query: dict[str, Any]
    body: dict[str, Any] | None
    content: dict[str, Any]  # 路径参数 + 请求体，用于幂等键与参数哈希


def _build_request(tool: BankTool, args: Mapping[str, Any]) -> _Request:
    unknown = set(args) - tool.all_args
    if unknown:
        raise BankError(ErrorCode.ARGS_INVALID, f"{tool.name} 不接受参数: {sorted(unknown)}")
    for name in (*tool.path_params, *tool.required):
        if args.get(name) is None:
            raise BankError(ErrorCode.ARGS_INVALID, f"{tool.name} 缺少参数 {name}")

    values: dict[str, Any] = {}
    for name, value in args.items():
        if value is None:
            if name in tool.nullable:
                values[name] = None
            continue
        values[name] = _check_value(tool, name, value)

    path = tool.path
    for name in tool.path_params:
        path = path.replace("{" + name + "}", values[name])
    query = {k: values[k] for k in tool.query if k in values}
    body: dict[str, Any] | None = None
    if tool.method != "GET" and tool.method != "DELETE":
        body = {k: values[k] for k in tool.body if k in values}
    content = {k: values[k] for k in (*tool.path_params, *tool.body) if k in values}
    return _Request(path, query, body, content)


def _check_value(tool: BankTool, name: str, value: Any) -> Any:
    if name in tool.money_fields or name in tool.share_fields:
        return format_money(value, name)
    if name in _BOOL_ARGS:
        if not isinstance(value, bool):
            raise BankError(ErrorCode.ARGS_INVALID, f"{name} 应为布尔值")
        return value
    if name in _INT_ARGS:
        if isinstance(value, bool) or not isinstance(value, int):
            raise BankError(ErrorCode.ARGS_INVALID, f"{name} 应为整数")
        return value
    if not isinstance(value, str):
        raise BankError(ErrorCode.ARGS_INVALID, f"{name} 应为字符串")
    if name in tool.path_params and not _PATH_VALUE.match(value):
        raise BankError(ErrorCode.ARGS_INVALID, f"{name} 格式不合法")
    if tool.name == "get_events" and name == "types":
        unknown = {t.strip() for t in value.split(",")} - EVENT_TYPES
        if unknown:
            raise BankError(ErrorCode.ARGS_INVALID, f"不支持的事件类型: {sorted(unknown)}")
    return value


def _agent_context(ctx: CallContext | None) -> dict[str, str] | None:
    if ctx is None:
        return None
    out: dict[str, str] = {}
    if ctx.intent_summary:
        out["intent_summary"] = redact(ctx.intent_summary)[:_CONTEXT_MAX]
    if ctx.user_utterance_excerpt:
        out["user_utterance_excerpt"] = redact(ctx.user_utterance_excerpt)[:_CONTEXT_MAX]
    return out or None


def _error_from_response(resp: httpx.Response, body: Any, tool: str) -> BankError:
    if isinstance(body, dict) and body.get("ok") is False and isinstance(body.get("error"), dict):
        err = body["error"]
        details = err.get("details")
        return BankError(
            str(err.get("code") or code_for_status(resp.status_code)),
            str(err.get("message") or ""),
            http_status=resp.status_code,
            details=details if isinstance(details, dict) else None,
            request_id=body.get("request_id") or None,
            tool=tool,
        )
    code = code_for_status(resp.status_code) if resp.status_code >= 400 else ErrorCode.BAD_RESPONSE
    return BankError(code, f"HTTP {resp.status_code}", http_status=resp.status_code, tool=tool)


class BankClient:
    def __init__(
        self,
        base_url: str,
        agent_token: SecretStr | str,
        *,
        timeout_seconds: float = 10.0,
        retry: RetryPolicy | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        ids: IdRegistry | None = None,
        pending: PendingOperations | None = None,
    ) -> None:
        self._base = urlsplit(base_url)
        if self._base.scheme not in ("http", "https") or not self._base.netloc:
            raise ValueError("BANK_BASE_URL 需为 http(s)://host[:port]")
        self._token = self._check_token(agent_token)
        self._retry = retry or RetryPolicy()
        self._sleep = sleep
        self.ids = ids if ids is not None else IdRegistry()
        self.pending = pending if pending is not None else PendingOperations()
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout_seconds,
            transport=transport,
            event_hooks={"request": [self._guard_request]},
            follow_redirects=False,
        )

    # ---- 令牌 ----

    @staticmethod
    def _check_token(token: SecretStr | str) -> SecretStr:
        secret = token if isinstance(token, SecretStr) else SecretStr(token)
        if not secret.get_secret_value().startswith(AGENT_TOKEN_PREFIX):
            # 尤其要拒绝执行器令牌（lt_x_）：运行时进程不得持有确认能力
            raise ValueError("BankClient 只接受 Agent 令牌（lt_a_ 前缀）")
        return secret

    def set_token(self, agent_token: SecretStr | str) -> None:
        """用户重新授权后换新令牌。"""
        self._token = self._check_token(agent_token)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> BankClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ---- 调用 ----

    async def call(
        self,
        tool: str,
        args: Mapping[str, Any] | None = None,
        *,
        step_up: StepUp | None = None,
        context: CallContext | None = None,
        idempotency_key: str | None = None,
    ) -> BankResult:
        spec = BANK_TOOLS.get(tool)
        if spec is None:
            raise BankError(ErrorCode.UNKNOWN_TOOL, f"未知工具 {tool}", tool=tool)
        if step_up is not None and (step_up != "otp" or not spec.accepts_step_up):
            raise BankError(ErrorCode.ARGS_INVALID, f"{tool} 不支持 step_up={step_up!r}", tool=tool)
        if idempotency_key is not None and spec.category is not Category.PREPARE:
            raise BankError(ErrorCode.ARGS_INVALID, f"{tool} 不是 prepare 接口", tool=tool)

        req = _build_request(spec, args or {})
        body = req.body
        headers: dict[str, str] = {}
        content = dict(req.content)
        if step_up is not None:
            content["step_up"] = step_up
            if body is not None:
                body["step_up"] = step_up
        key: str | None = None
        if spec.category is Category.PREPARE:
            key = idempotency_key or make_idempotency_key(
                tool,
                content,
                plan_id=context.plan_id if context else None,
                node_id=context.node_id if context else None,
            )
            headers["Idempotency-Key"] = key
            agent_ctx = _agent_context(context)
            if body is not None and agent_ctx:
                body["agent_context"] = agent_ctx

        retry_safe = spec.category is not Category.DIRECT  # 查询；prepare 总有幂等键
        data, request_id = await self._send(spec, req.path, req.query, body, headers, retry_safe)
        self.ids.register_response(tool, data, request_id)

        operation: OperationView | None = None
        if spec.category is Category.PREPARE or tool in _OPERATION_TOOLS:
            operation = self._parse(OperationView, data, tool)
            if spec.category is Category.PREPARE and key is not None:
                self.pending.record_prepared(
                    tool,
                    operation,
                    idempotency_key=key,
                    args_hash=args_hash(tool, content),
                    step_up=step_up,
                    plan_id=context.plan_id if context else None,
                    node_id=context.node_id if context else None,
                    request_id=request_id,
                    amount=Decimal(content["amount"]) if "amount" in content else None,
                )
            else:
                self.pending.update(operation)

        if step_up is not None:
            await self._enforce_step_up(tool, data, operation)

        return BankResult(tool=tool, data=data, request_id=request_id, operation=operation)

    async def _enforce_step_up(self, tool: str, data: Any, op: OperationView | None) -> None:
        """传了 step_up 却没被执行（对端不支持或被降级）：取消操作并报错，绝不降级继续。"""
        if op is None:  # precheck_transfer_risk
            action = self._parse(PrecheckView, data, tool).risk.required_action
            if action.strength < RequiredAction.OTP.strength:
                raise BankError(ErrorCode.STEP_UP_NOT_ENFORCED, "澜台未执行加强验证", tool=tool)
            return
        enforced = (
            op.risk.required_action.strength >= RequiredAction.OTP.strength
            and op.status is not OperationStatus.PREPARED
        )
        if enforced:
            return
        log.warning("step_up 未生效，取消操作 %s", op.operation_id)
        if not op.status.is_terminal:
            try:
                await self.call("cancel_operation", {"op_id": op.operation_id})
            except BankError as e:  # 取消失败也要报错；操作 5 分钟后自然过期
                log.error("取消未加强验证的操作失败: %s", e.code)
        raise BankError(
            ErrorCode.STEP_UP_NOT_ENFORCED,
            "澜台返回的验证要求低于 Aurix 判定，操作已取消",
            details=None,
            tool=tool,
        )

    @staticmethod
    def _parse(model: type[OperationView] | type[PrecheckView], data: Any, tool: str) -> Any:
        try:
            return model.model_validate(data)
        except ValidationError:
            raise BankError(ErrorCode.BAD_RESPONSE, "操作结构不符合约定", tool=tool) from None

    async def _send(
        self,
        tool: BankTool,
        path: str,
        query: dict[str, Any],
        body: dict[str, Any] | None,
        headers: dict[str, str],
        retry_safe: bool,
    ) -> tuple[Any, str | None]:
        self._check_path(tool, path)
        headers = {**headers, "Authorization": f"Bearer {self._token.get_secret_value()}"}
        failures = 0
        rate_limited = 0
        while True:
            try:
                resp = await self._http.request(
                    tool.method, path, params=query or None, json=body, headers=headers
                )
            except httpx.TransportError as e:
                if retry_safe and failures < self._retry.max_retries:
                    failures += 1
                    await self._sleep(self._backoff(failures))
                    continue
                raise BankError(
                    ErrorCode.NETWORK_ERROR, f"连接澜台失败（{type(e).__name__}）", tool=tool.name
                ) from None

            try:
                payload: Any = resp.json()
            except ValueError:
                payload = None
            if (
                resp.is_success
                and isinstance(payload, dict)
                and payload.get("ok") is True
                and "data" in payload
            ):
                request_id = payload.get("request_id") or None
                log.debug("bank %s -> %s %s", tool.name, resp.status_code, request_id)
                return payload["data"], request_id

            err = _error_from_response(resp, payload, tool.name)
            log.info("bank %s -> %s %s", tool.name, resp.status_code, err.code)
            if err.code == ErrorCode.RATE_LIMITED:
                wait = err.retry_after_seconds
                if (
                    wait is not None
                    and wait <= self._retry.rate_limit_max_wait_seconds
                    and rate_limited < self._retry.rate_limit_max_retries
                ):
                    rate_limited += 1
                    await self._sleep(wait)
                    continue
            elif resp.status_code >= 500 and retry_safe and failures < self._retry.max_retries:
                failures += 1
                await self._sleep(self._backoff(failures))
                continue
            raise err

    def _backoff(self, attempt: int) -> float:
        return float(self._retry.backoff_base_seconds * (2 ** (attempt - 1)))

    @staticmethod
    def _check_path(tool: BankTool, path: str) -> None:
        if not path.startswith(API_PREFIX) or ".." in path or "//" in path or "?" in path:
            raise BankError(ErrorCode.PATH_NOT_ALLOWED, "只允许访问 /api/v1/*", tool=tool.name)

    async def _guard_request(self, request: httpx.Request) -> None:
        """最后一道关：无论代码怎么拼，发出去的请求只能是本银行的 /api/v1/*。"""
        url = request.url
        same_host = url.scheme == self._base.scheme and url.netloc.decode() == self._base.netloc
        path = url.path
        if not same_host or not path.startswith(API_PREFIX) or ".." in path:
            raise BankError(ErrorCode.PATH_NOT_ALLOWED, "只允许访问 /api/v1/*")

    # ---- 便捷方法 ----

    async def get_operation(self, op_id: str) -> OperationView:
        result = await self.call("get_operation", {"op_id": op_id})
        if result.operation is None:  # call() 对该工具总会解析
            raise BankError(ErrorCode.BAD_RESPONSE, tool="get_operation")
        return result.operation

    async def cancel_operation(self, op_id: str) -> OperationView:
        result = await self.call("cancel_operation", {"op_id": op_id})
        if result.operation is None:
            raise BankError(ErrorCode.BAD_RESPONSE, tool="cancel_operation")
        return result.operation

    async def fetch_bank_time(self) -> datetime:
        result = await self.call("get_bank_time")
        return parse_bank_time(result.data)

    def clock_sync(self, clock: BackendSyncedClock, max_age_seconds: float = 30.0) -> BankClockSync:
        """把银行时钟同步接到本客户端（带令牌）上。"""
        return BankClockSync(clock, self.fetch_bank_time, max_age_seconds)


def create_bank_client(
    settings: RuntimeSettings,
    agent_token: SecretStr | str | None = None,
    *,
    ids: IdRegistry | None = None,
    pending: PendingOperations | None = None,
) -> BankClient:
    """不传 agent_token 时使用 .env 里的 LANTAI_AGENT_TOKEN。"""
    token = agent_token if agent_token is not None else settings.lantai_agent_token
    if token is None:
        raise ValueError("未配置 LANTAI_AGENT_TOKEN，请在澜台签发 Agent 令牌后填入 .env")
    return BankClient(
        settings.bank_base_url,
        token,
        timeout_seconds=settings.bank_timeout_seconds,
        retry=RetryPolicy(rate_limit_max_wait_seconds=settings.bank_rate_limit_max_wait_seconds),
        ids=ids,
        pending=pending,
    )

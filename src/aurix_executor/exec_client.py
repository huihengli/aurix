"""澜台 `/api/exec` 客户端：执行器唯一的银行通道（6 个接口）。

- 只接受执行器令牌（`lt_x_`），由调用方逐次传入：令牌只保存在 `vault.CredentialVault` 里。
- 路径白名单：只能是 `/api/exec/operations/{op_id}[/verify-otp|/confirm|/reject]` 与
  `/api/exec/me`（执行器用自己的令牌核验身份）与 `/api/exec/token`（一键授权兑换，不带令牌），
  请求发出前再检查一次最终 URL。
- 重试（确认执行器设计 §7）：
  - GET 详情：5xx / 网络错误退避重试 2 次；
  - confirm / reject：澜台保证同一操作只执行一次、重复确认返回首次结果，同样的请求退避重试 3 次；
  - verify-otp：**不重发**，网络错误直接抛出，由工作流先 GET 状态再决定；
  - token：**不重发**，澜台把同一授权码的第二次出现视为泄露并撤销授权；
  - `RATE_LIMITED`、`AUTH_*`：不重试。
- 只有 GET 返回完整视图（含 `balance_after`），它只用于渲染确认框，绝不写回运行时。
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from aurix_common.config import EXECUTOR_TOKEN_PREFIX
from aurix_executor.errors import ExecCode, ExecError, code_for_status

log = logging.getLogger(__name__)

EXEC_PREFIX = "/api/exec/operations/"
_OP_ID = re.compile(r"^op_[A-Za-z0-9]{1,37}$")
_OTP_CODE = re.compile(r"^\d{6}$")
WHOAMI_PATH = "/api/exec/me"
EXCHANGE_PATH = "/api/exec/token"
_ALLOWED_PATH = re.compile(
    r"^/api/exec/operations/op_[A-Za-z0-9]{1,37}(/(verify-otp|confirm|reject))?$"
    r"|^/api/exec/(me|token)$"
)

_PATH_HINT = "只允许访问 /api/exec/operations/*、/api/exec/me 与 /api/exec/token"

Action = Literal["verify-otp", "confirm", "reject"]


@dataclass(frozen=True)
class ExecResponse:
    data: dict[str, Any]
    request_id: str | None


_RETRIES: dict[str, int] = {
    "get": 2,
    "me": 2,
    "confirm": 3,
    "reject": 3,
    "verify-otp": 0,
    "token": 0,
}


def check_op_id(op_id: str) -> str:
    if not isinstance(op_id, str) or not _OP_ID.match(op_id):
        raise ExecError(ExecCode.ARGS_INVALID, "operation_id 格式不合法")
    return op_id


def check_executor_token(token: SecretStr | str) -> SecretStr:
    secret = token if isinstance(token, SecretStr) else SecretStr(token)
    if not secret.get_secret_value().startswith(EXECUTOR_TOKEN_PREFIX):
        raise ValueError("执行器只接受执行器令牌（lt_x_ 前缀）")
    return secret


class ExecClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 10.0,
        backoff_base_seconds: float = 0.5,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._base = urlsplit(base_url)
        if self._base.scheme not in ("http", "https") or not self._base.netloc:
            raise ValueError("BANK_BASE_URL 需为 http(s)://host[:port]")
        self._backoff = backoff_base_seconds
        self._sleep = sleep
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout_seconds,
            transport=transport,
            event_hooks={"request": [self._guard_request]},
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---- 六个接口 ----

    async def exchange_code(
        self,
        *,
        client_id: str,
        client_secret: SecretStr,
        redirect_uri: str,
        code: SecretStr,
        verifier: str,
    ) -> ExecResponse:
        """一键授权：用一次性授权码换两枚令牌。只发一次，失败就请用户重新连接。"""
        body = {
            "client_id": client_id,
            "client_secret": client_secret.get_secret_value(),
            "redirect_uri": redirect_uri,
            "code": code.get_secret_value(),
            "code_verifier": verifier,
        }
        return await self._request(None, "POST", EXCHANGE_PATH, body, "token")

    async def whoami(self, token: SecretStr) -> ExecResponse:
        """这枚执行器令牌属于谁：user_id、grant_id、签发与到期时间（澜台核验，不依赖运行时）。"""
        return await self._send(token, "GET", WHOAMI_PATH, None, "me")

    async def get_operation(self, token: SecretStr, op_id: str) -> ExecResponse:
        """完整视图（含 balance_after）：只用于渲染确认框。"""
        return await self._send(token, "GET", EXEC_PREFIX + check_op_id(op_id), None, "get")

    async def verify_otp(self, token: SecretStr, op_id: str, code: SecretStr) -> ExecResponse:
        value = code.get_secret_value()
        if not _OTP_CODE.match(value):
            raise ExecError(ExecCode.ARGS_INVALID, "验证码应为 6 位数字")
        path = EXEC_PREFIX + check_op_id(op_id) + "/verify-otp"
        return await self._send(token, "POST", path, {"code": value}, "verify-otp")

    async def confirm(self, token: SecretStr, op_id: str) -> ExecResponse:
        path = EXEC_PREFIX + check_op_id(op_id) + "/confirm"
        return await self._send(token, "POST", path, {}, "confirm")

    async def reject(self, token: SecretStr, op_id: str) -> ExecResponse:
        path = EXEC_PREFIX + check_op_id(op_id) + "/reject"
        return await self._send(token, "POST", path, {}, "reject")

    # ---- 内部 ----

    async def _send(
        self,
        token: SecretStr,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        kind: str,
    ) -> ExecResponse:
        return await self._request(check_executor_token(token), method, path, body, kind)

    async def _request(
        self,
        token: SecretStr | None,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        kind: str,
    ) -> ExecResponse:
        if not _ALLOWED_PATH.match(path):
            raise ExecError(ExecCode.PATH_NOT_ALLOWED, _PATH_HINT)
        headers = {"Authorization": f"Bearer {token.get_secret_value()}"} if token else {}
        retries = _RETRIES[kind]
        attempt = 0
        while True:
            try:
                resp = await self._http.request(method, path, json=body, headers=headers)
            except httpx.TransportError as e:
                if attempt < retries:
                    attempt += 1
                    await self._sleep(self._backoff * 2 ** (attempt - 1))
                    continue
                raise ExecError(
                    ExecCode.NETWORK_ERROR, f"连接澜台失败（{type(e).__name__}）"
                ) from None
            try:
                payload: Any = resp.json()
            except ValueError:
                payload = None
            if (
                resp.is_success
                and isinstance(payload, dict)
                and payload.get("ok") is True
                and isinstance(payload.get("data"), dict)
            ):
                request_id = payload.get("request_id") or None
                log.info("exec %s -> %s %s", kind, resp.status_code, request_id)
                return ExecResponse(payload["data"], request_id)
            err = _error_from(resp, payload)
            log.info("exec %s -> %s %s", kind, resp.status_code, err.code)
            if resp.status_code >= 500 and attempt < retries:
                attempt += 1
                await self._sleep(self._backoff * 2 ** (attempt - 1))
                continue
            raise err

    async def _guard_request(self, request: httpx.Request) -> None:
        """最后一道关：发出去的请求只能是本银行白名单里的 /api/exec 路径。"""
        url = request.url
        same_host = url.scheme == self._base.scheme and url.netloc.decode() == self._base.netloc
        if not same_host or not _ALLOWED_PATH.match(url.path):
            raise ExecError(ExecCode.PATH_NOT_ALLOWED, _PATH_HINT)


def _error_from(resp: httpx.Response, payload: Any) -> ExecError:
    if (
        isinstance(payload, dict)
        and payload.get("ok") is False
        and isinstance(payload.get("error"), dict)
    ):
        err = payload["error"]
        details = err.get("details")
        return ExecError(
            str(err.get("code") or code_for_status(resp.status_code)),
            str(err.get("message") or ""),
            http_status=resp.status_code,
            details=details if isinstance(details, dict) else None,
            request_id=payload.get("request_id") or None,
        )
    code = code_for_status(resp.status_code) if resp.status_code >= 400 else ExecCode.BAD_RESPONSE
    return ExecError(code, f"HTTP {resp.status_code}", http_status=resp.status_code)

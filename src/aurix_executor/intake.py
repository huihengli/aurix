"""授权接入（确认执行器设计 §3）。

用户在澜台"助手授权"页签发授权后，把两枚令牌粘贴到执行器的授权接入页（不经过聊天）：
1. 执行器检查格式：`agent_token` 必须是 `lt_a_`，`executor_token` 必须是 `lt_x_`；
2. 执行器生成运行时通道密钥，把 **只有** `agent_token`（连同 `grant_id` 与通道密钥）交给运行时的
   内部接口；运行时用它调澜台 Agent 通道的 `get_me` 核验，返回 user_id / scopes / 到期时间；
3. 核验通过后执行器在内存里保存 `executor_token`，并给确认 UI 签发一个会话（只有 UI 拿得到）。

运行时从头到尾不接触 `executor_token`。任何一步失败，两枚令牌都立刻丢弃。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator

from aurix_common.config import AGENT_TOKEN_PREFIX, EXECUTOR_TOKEN_PREFIX
from aurix_common.link import sign

_GRANT = re.compile(r"^grt_[A-Za-z0-9]{1,40}$")
INTERNAL_CREDENTIALS_PATH = "/internal/credentials"


class AuthorizeForm(BaseModel):
    """授权接入页提交的内容。令牌字段是 SecretStr，任何 repr / 校验错误都不回显。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    agent_token: SecretStr
    executor_token: SecretStr
    grant_id: str = Field(max_length=44)

    @field_validator("agent_token")
    @classmethod
    def _agent(cls, v: SecretStr) -> SecretStr:
        t = v.get_secret_value().strip()
        if not t.startswith(AGENT_TOKEN_PREFIX) or len(t) > 200:
            raise ValueError("agent_token 应为 lt_a_ 开头的 Agent 令牌")
        return SecretStr(t)

    @field_validator("executor_token")
    @classmethod
    def _executor(cls, v: SecretStr) -> SecretStr:
        t = v.get_secret_value().strip()
        if not t.startswith(EXECUTOR_TOKEN_PREFIX) or len(t) > 200:
            raise ValueError("executor_token 应为 lt_x_ 开头的执行器令牌")
        return SecretStr(t)

    @field_validator("grant_id")
    @classmethod
    def _grant(cls, v: str) -> str:
        v = v.strip()
        if not _GRANT.match(v):
            raise ValueError("grant_id 应为 grt_ 开头的授权编号")
        return v


class RuntimeCredentialInfo(BaseModel):
    """运行时核验 Agent 令牌后返回的信息（不含令牌）。"""

    model_config = ConfigDict(extra="ignore")

    user_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    scopes: list[str]
    expires_at: datetime


class IntakeError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class RuntimeLink(Protocol):
    async def deliver(
        self, agent_token: SecretStr, grant_id: str, runtime_key: str
    ) -> RuntimeCredentialInfo: ...


class HttpRuntimeLink:
    """经 HTTP 把 Agent 令牌交给运行时的内部接口（只接受本机连接，请求体带链路签名）。"""

    def __init__(
        self,
        runtime_url: str,
        link_key: SecretStr | None,
        *,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._link_key = link_key
        self._http = httpx.AsyncClient(
            base_url=runtime_url, timeout=timeout_seconds, transport=transport
        )

    async def deliver(
        self, agent_token: SecretStr, grant_id: str, runtime_key: str
    ) -> RuntimeCredentialInfo:
        if self._link_key is None:
            raise IntakeError(
                "LINK_KEY_MISSING", "未配置 INTERNAL_LINK_KEY，无法把 Agent 令牌交给运行时"
            )
        body = json.dumps(
            {
                "agent_token": agent_token.get_secret_value(),
                "grant_id": grant_id,
                "runtime_key": runtime_key,
            }
        ).encode()
        headers = {"Content-Type": "application/json", **sign(self._link_key, body)}
        try:
            resp = await self._http.post(INTERNAL_CREDENTIALS_PATH, content=body, headers=headers)
        except httpx.TransportError:
            raise IntakeError("RUNTIME_UNAVAILABLE", "无法连接 Aurix 运行时") from None
        try:
            reply: Any = resp.json()
        except ValueError:
            reply = None
        if resp.status_code != 200 or not isinstance(reply, dict):
            code = reply.get("code") if isinstance(reply, dict) else None
            msg = reply.get("message") if isinstance(reply, dict) else None
            raise IntakeError(
                str(code or "RUNTIME_REJECTED"), str(msg or "运行时拒绝了该 Agent 令牌")
            )
        try:
            return RuntimeCredentialInfo.model_validate(reply)
        except ValidationError:
            raise IntakeError("RUNTIME_BAD_RESPONSE", "运行时返回格式不正确") from None

    async def aclose(self) -> None:
        await self._http.aclose()

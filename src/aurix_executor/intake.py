"""授权接入（确认执行器设计 §3）。

两种来源：一键授权（`connect`，执行器后台用授权码换到），或用户在澜台"助手授权"页签发后把两枚
令牌粘贴到执行器的授权接入页（都不经过聊天）。之后的核验与转交完全相同：
1. 执行器检查格式：`agent_token` 必须是 `lt_a_`，`executor_token` 必须是 `lt_x_`；
2. 执行器用**自己的**执行器令牌调 `GET /api/exec/me`，由澜台告诉它这枚令牌属于哪个用户、
   哪次授权、何时签发与到期；如果另外给了授权编号，必须与之相等（`check_exec_identity`）；
3. 执行器生成运行时通道密钥，把 **只有** `agent_token`（连同授权编号、通道密钥和上一步核验出的
   身份）交给运行时的内部接口；运行时用它调 Agent 通道的 `get_me`，要求授权编号、用户、签发与到期
   时间与执行器核验出的完全一致，才接受；
4. 执行器再核对一遍运行时返回的身份，然后在内存里保存 `executor_token`（用户以执行器自己
   核验出的为准，不依赖运行时转交），并给确认 UI 签发一个会话（只有 UI 拿得到）。

这样两枚令牌必须来自同一次签发、属于同一个用户；运行时即使被攻破也没法谎报用户。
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
    # 可省：授权编号由澜台核验得出，两边再各自比对；给了就必须一致
    grant_id: str | None = Field(None, max_length=44)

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
    def _grant(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not _GRANT.match(v):
            raise ValueError("grant_id 应为 grt_ 开头的授权编号")
        return v


EXECUTOR_SCOPES = frozenset({"confirm", "otp"})


class ExecIdentity(BaseModel):
    """`GET /api/exec/me` 的结果：澜台核验的执行器令牌身份。"""

    model_config = ConfigDict(extra="ignore", frozen=True)

    token_kind: str
    user_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    grant_id: str = Field(pattern=r"^grt_[A-Za-z0-9]{1,40}$")
    scopes: list[str]
    issued_at: datetime
    expires_at: datetime


class RuntimeCredentialInfo(BaseModel):
    """运行时核验 Agent 令牌后返回的信息（不含令牌）。"""

    model_config = ConfigDict(extra="ignore")

    user_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    grant_id: str
    scopes: list[str]
    issued_at: datetime
    expires_at: datetime


class IntakeError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def check_exec_identity(raw: Any, grant_id: str | None) -> ExecIdentity:
    """执行器令牌的身份：必须是执行器令牌、权限不超出 confirm/otp；给了授权编号则必须一致。"""
    try:
        ident = ExecIdentity.model_validate(raw)
    except ValidationError:
        raise IntakeError("EXEC_IDENTITY_INVALID", "澜台返回的执行器令牌身份格式不正确") from None
    if ident.token_kind != "executor_token":  # noqa: S105 令牌类型名，不是密钥
        raise IntakeError("TOKEN_KIND_INVALID", "不是执行器令牌")
    if not set(ident.scopes) <= EXECUTOR_SCOPES:
        raise IntakeError("SCOPE_INVALID", "执行器令牌的权限超出范围")
    if grant_id is not None and ident.grant_id != grant_id:
        raise IntakeError("GRANT_MISMATCH", "执行器令牌与填写的授权编号不符")
    if ident.issued_at.tzinfo is None or ident.expires_at.tzinfo is None:
        raise IntakeError("EXEC_IDENTITY_INVALID", "澜台返回的时间缺少时区")
    return ident


def check_runtime_info(info: RuntimeCredentialInfo, ident: ExecIdentity) -> None:
    """运行时用 Agent 令牌核验出的身份必须与执行器令牌的完全一致（同一次签发、同一个用户）。"""
    if (
        info.grant_id != ident.grant_id
        or info.user_id != ident.user_id
        or info.issued_at != ident.issued_at
        or info.expires_at != ident.expires_at
    ):
        raise IntakeError("IDENTITY_MISMATCH", "两枚令牌不是同一次签发或不属于同一用户")


class RuntimeLink(Protocol):
    async def deliver(
        self, agent_token: SecretStr, grant_id: str, runtime_key: str, expected: ExecIdentity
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
        self, agent_token: SecretStr, grant_id: str, runtime_key: str, expected: ExecIdentity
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
                # 执行器用自己的令牌核验出的身份：运行时核验 Agent 令牌时必须与之完全一致
                "expected_user_id": expected.user_id,
                "issued_at": expected.issued_at.isoformat(),
                "expires_at": expected.expires_at.isoformat(),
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

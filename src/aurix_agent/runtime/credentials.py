"""运行时凭据保管：Agent 令牌与执行器通道密钥。

授权接入在执行器的授权接入页完成：执行器自留执行器令牌，只把 Agent 令牌（连同授权编号、
执行器通道密钥）经运行时内部接口 `POST /internal/credentials` 交过来。运行时用 `GET /api/v1/me`
核验它确实是 Agent 令牌（scope 不含 confirm / otp）后才保存。

这里永远不出现执行器令牌（`lt_x_`）：校验只接受 `lt_a_` 前缀。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

from pydantic import SecretStr

from aurix_common.clock import Clock
from aurix_common.config import AGENT_TOKEN_PREFIX

RUNTIME_KEY_PREFIX = "rk_"
AGENT_SCOPES = frozenset({"read", "prepare", "protect"})


class CredentialError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class AgentIdentity:
    """`GET /api/v1/me` 核验得到的信息。"""

    user_id: str
    scopes: tuple[str, ...]
    expires_at: datetime
    grant_id: str  # 令牌所属授权编号（澜台核验，不是用户填的）
    issued_at: datetime  # 授权签发时间（银行时钟）


@dataclass(frozen=True)
class ExpectedIdentity:
    """执行器用自己的执行器令牌向澜台核验出的身份（经链路签名转交）。

    Agent 令牌核验出的结果必须与之完全一致：两枚令牌来自同一次签发、属于同一个用户。
    """

    user_id: str
    issued_at: datetime
    expires_at: datetime


@dataclass
class AgentCredential:
    grant_id: str
    user_id: str
    scopes: tuple[str, ...]
    expires_at: datetime
    issued_at: datetime
    agent_token: SecretStr = field(repr=False)
    executor_key: SecretStr = field(repr=False)  # 调用执行器运行时通道时出示


Validator = Callable[[SecretStr], Awaitable[AgentIdentity]]


class CredentialStore:
    """当前授权（同一时间只保留一个；重新授权即替换）。"""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._current: AgentCredential | None = None

    def __repr__(self) -> str:
        return f"CredentialStore(authorized={self._current is not None})"

    async def accept(
        self,
        agent_token: str,
        grant_id: str,
        executor_key: str,
        validate: Validator,
        *,
        expected: ExpectedIdentity | None = None,
    ) -> AgentCredential:
        token = agent_token.strip()
        if not token.startswith(AGENT_TOKEN_PREFIX):
            # 尤其要拒绝执行器令牌：运行时进程不得持有确认能力
            raise CredentialError("TOKEN_KIND_INVALID", "只接受 Agent 令牌（lt_a_ 前缀）")
        if not executor_key.startswith(RUNTIME_KEY_PREFIX) or len(executor_key) > 200:
            raise CredentialError("RUNTIME_KEY_INVALID", "执行器通道密钥格式不正确")
        secret = SecretStr(token)
        identity = await validate(secret)
        extra = set(identity.scopes) - AGENT_SCOPES
        if extra:
            raise CredentialError("SCOPE_INVALID", "令牌权限超出 Agent 令牌范围")
        if identity.grant_id != grant_id:
            raise CredentialError("GRANT_MISMATCH", "Agent 令牌与填写的授权编号不符")
        if expected is not None and (
            identity.user_id != expected.user_id
            or identity.issued_at != expected.issued_at
            or identity.expires_at != expected.expires_at
        ):
            raise CredentialError(
                "IDENTITY_MISMATCH", "Agent 令牌与执行器令牌不是同一次签发或不属于同一用户"
            )
        cred = AgentCredential(
            grant_id=grant_id,
            user_id=identity.user_id,
            scopes=identity.scopes,
            expires_at=identity.expires_at,
            issued_at=identity.issued_at,
            agent_token=secret,
            executor_key=SecretStr(executor_key),
        )
        self._current = cred
        return cred

    def current(self) -> AgentCredential | None:
        """当前有效的授权；已过期返回 None。"""
        cred = self._current
        if cred is None or self._clock.now() >= cred.expires_at:
            return None
        return cred

    def clear(self) -> None:
        self._current = None

"""运行时凭据保管：Agent 令牌与执行器通道密钥。

授权接入在执行器的授权接入页完成：执行器自留执行器令牌，只把 Agent 令牌（连同授权编号、
执行器通道密钥）经运行时内部接口 `POST /internal/credentials` 交过来。运行时用 `GET /api/v1/me`
核验它确实是 Agent 令牌（scope 不含 confirm / otp）后才保存。

令牌"还在不在内存里"与"澜台还认不认"是两件事：用户在澜台撤销授权、或令牌到期，
内存里的令牌不会自己消失。所以这里另存一个**授权状态**（`AuthState`），由
`runtime.auth_probe.AuthProbe` 定期向澜台核对后写入；一旦判定失效，`current()` 立刻返回 None，
`GET /status` 也就不再说"已授权"（见 `docs/前端设计.md` §6 缺口 #16）。

这里永远不出现执行器令牌（`lt_x_`）：校验只接受 `lt_a_` 前缀。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from pydantic import SecretStr

from aurix_common.clock import Clock
from aurix_common.config import AGENT_TOKEN_PREFIX

RUNTIME_KEY_PREFIX = "rk_"
AGENT_SCOPES = frozenset({"read", "prepare", "protect"})


class AuthState(StrEnum):
    """这次授权在澜台那边还有没有效（探活结论；不含任何凭据）。

    - `ok`：刚刚核对过，澜台还认这枚 Agent 令牌；
    - `unknown`：还没核对过，或澜台暂时连不上——**仍然算已授权**，只是不知道；
    - `expired` / `revoked` / `invalid`：澜台明确判定失效，作废本次授权。
    """

    OK = "ok"
    UNKNOWN = "unknown"
    EXPIRED = "expired"
    REVOKED = "revoked"
    INVALID = "invalid"

    @property
    def lost(self) -> bool:
        """澜台已判定失效：令牌还在内存里也不能再用。"""
        return self in _LOST


_LOST = frozenset({AuthState.EXPIRED, AuthState.REVOKED, AuthState.INVALID})

# 澜台错误码 → 授权状态。AUTH_INVALID 与其它未收录的码一律当作"令牌无效"
_STATE_BY_CODE = {
    "AUTH_EXPIRED": AuthState.EXPIRED,
    "AUTH_REVOKED": AuthState.REVOKED,
    "AUTH_INVALID": AuthState.INVALID,
}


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
    """当前授权（同一时间只保留一个；重新授权即替换）与它的探活结论。"""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._current: AgentCredential | None = None
        self._state = AuthState.OK
        self._error: str | None = None  # 澜台判定失效时的错误码（AUTH_REVOKED 等）
        self._checked_at: datetime | None = None

    def __repr__(self) -> str:
        return f"CredentialStore(authorized={self._current is not None}, state={self._state})"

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
        # 刚由澜台核验过（validate 用的就是这枚令牌）：状态回到"有效"
        self._state = AuthState.OK
        self._error = None
        self._checked_at = self._clock.now()
        return cred

    def current(self) -> AgentCredential | None:
        """当前可用的授权。已过期，或澜台已判定失效（撤销 / 无效），一律返回 None。"""
        cred = self._current
        if cred is None or self._state.lost or self._clock.now() >= cred.expires_at:
            return None
        return cred

    def clear(self) -> None:
        self._current = None
        self._state = AuthState.OK
        self._error = None
        self._checked_at = None

    # ---- 探活结论 ----

    def state(self) -> AuthState:
        """这次授权在澜台那边还有没有效：`ok` / `unknown` / `expired` / `revoked` / `invalid`。"""
        cred = self._current
        if cred is None:
            return AuthState.UNKNOWN  # 没有授权，谈不上有效
        if self._state.lost:
            return self._state
        if self._clock.now() >= cred.expires_at:
            return AuthState.EXPIRED
        return self._state

    @property
    def error(self) -> str | None:
        """澜台判定失效时的错误码（原样透传，供界面说明原因）；有效时为 None。"""
        return self._error if self.state().lost else None

    @property
    def checked_at(self) -> datetime | None:
        """最近一次核对得到结论的时刻（银行时钟），运维排查用。"""
        return self._checked_at

    def note_ok(self) -> None:
        """探活成功：澜台还认这枚令牌。"""
        self._state = AuthState.OK
        self._error = None
        self._checked_at = self._clock.now()

    def note_unknown(self) -> None:
        """探活没得出结论（连不上澜台、被限频、返回结构不对）：**不作废**授权。

        澜台重启一次、网络抖动一下就把用户踢下线，比"晚几十秒才发现失效"糟糕得多。
        """
        if not self._state.lost:
            self._state = AuthState.UNKNOWN
        self._checked_at = self._clock.now()

    def invalidate(self, code: str) -> bool:
        """澜台判定这枚令牌失效：作废本次授权。返回本次是否**新**失效（只提示一次）。"""
        if self._current is None:
            return False
        was_lost = self._state.lost
        self._state = _STATE_BY_CODE.get(code, AuthState.INVALID)
        self._error = code
        self._checked_at = self._clock.now()
        return not was_lost

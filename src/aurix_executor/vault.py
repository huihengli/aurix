"""执行器凭据保管（只在进程内存里）。

- 执行器令牌（`lt_x_`）按授权编号 `grant_id` 保存：不写磁盘、不写日志、不交给任何人。
  过期或收到 `AUTH_*` 后作废，需用户重新授权。
- 运行时通道密钥（runtime_key）：授权接入时随 Agent 令牌一起交给运行时，运行时调用
  `/confirmations`、`/agent-confirmations`、`/approvals/verify` 时出示。
  它只能代表"这个授权下的运行时"，
  不能用来操作确认框。
- 确认 UI 会话（ui_session）：授权接入页交给用户浏览器 / 命令行适配器，确认框接口只认它。
  运行时拿不到它，所以没法替用户点确认。

两种密钥都只保存哈希，比较用常数时间。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from datetime import datetime

from pydantic import SecretStr

from aurix_common.clock import Clock
from aurix_executor.exec_client import check_executor_token


def _h(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass
class Binding:
    grant_id: str
    user_id: str
    expires_at: datetime
    scopes: tuple[str, ...]
    _token: SecretStr = field(repr=False)
    invalid_reason: str | None = None

    def usable(self, now: datetime) -> bool:
        return self.invalid_reason is None and now < self.expires_at

    def link_state(self, now: datetime) -> str:
        """这次绑定还能不能用：`ok` / `invalid`（收到过 `AUTH_*`）/ `expired`（到期）。

        运行时探活（`GET /health`）据此判断"确认链路还通不通"：绑定已经作废时再说 `ok`，
        聊天页就会一直以为能弹确认框。
        """
        if self.invalid_reason is not None:
            return "invalid"
        if now >= self.expires_at:
            return "expired"
        return "ok"


class CredentialVault:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._bindings: dict[str, Binding] = {}
        self._runtime_keys: dict[str, str] = {}  # 哈希 → grant_id
        self._ui_sessions: dict[str, str] = {}  # 哈希 → user_id

    def __repr__(self) -> str:  # 防止被整体打进日志
        return f"CredentialVault(bindings={len(self._bindings)})"

    def add(
        self,
        grant_id: str,
        executor_token: SecretStr,
        *,
        user_id: str,
        expires_at: datetime,
        scopes: tuple[str, ...] = (),
    ) -> Binding:
        token = check_executor_token(executor_token)
        binding = Binding(grant_id, user_id, expires_at, scopes, token)
        self._bindings[grant_id] = binding
        return binding

    def get(self, grant_id: str) -> Binding | None:
        return self._bindings.get(grant_id)

    def token(self, grant_id: str) -> SecretStr | None:
        """可用的执行器令牌；过期或已作废返回 None。"""
        b = self._bindings.get(grant_id)
        if b is None or not b.usable(self._clock.now()):
            return None
        return b._token

    def invalidate(self, grant_id: str, reason: str) -> bool:
        """作废这次绑定。返回本次是否**新**作废（第一次发现失效时才值得一提 / 记审计）。"""
        b = self._bindings.get(grant_id)
        if b is None or b.invalid_reason is not None:
            return False
        b.invalid_reason = reason
        return True

    def grant_ids(self) -> list[str]:
        """当前持有绑定的授权编号（授权探活逐个核对，不碰令牌本身）。"""
        return list(self._bindings)

    def remove(self, grant_id: str) -> None:
        self._bindings.pop(grant_id, None)
        for k in [k for k, g in self._runtime_keys.items() if g == grant_id]:
            del self._runtime_keys[k]

    def usable_binding_for_user(self, user_id: str) -> Binding | None:
        now = self._clock.now()
        candidates = [b for b in self._bindings.values() if b.user_id == user_id and b.usable(now)]
        return max(candidates, key=lambda b: b.expires_at, default=None)

    # ---- 运行时通道密钥 ----

    def new_runtime_key(self, grant_id: str) -> str:
        key = "rk_" + secrets.token_urlsafe(32)
        self._runtime_keys[_h(key)] = grant_id
        return key

    def grant_for_runtime_key(self, key: str | None) -> Binding | None:
        if not key:
            return None
        digest = _h(key)
        for stored, grant_id in self._runtime_keys.items():
            if hmac.compare_digest(stored, digest):
                return self._bindings.get(grant_id)
        return None

    # ---- 确认 UI 会话 ----

    def new_ui_session(self, user_id: str) -> str:
        token = "ui_" + secrets.token_urlsafe(32)
        self._ui_sessions[_h(token)] = user_id
        return token

    def user_for_ui_session(self, token: str | None) -> str | None:
        if not token:
            return None
        digest = _h(token)
        for stored, user_id in self._ui_sessions.items():
            if hmac.compare_digest(stored, digest):
                return user_id
        return None

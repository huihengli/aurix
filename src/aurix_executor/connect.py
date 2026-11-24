"""一键授权（授权码 + PKCE，确认执行器设计 §3.1）：执行器这边的一次性事务。

用户点"连接澜台" → 执行器生成 state 与 code_verifier（只在内存里）→ 浏览器去澜台授权页登录并同意
→ 带着一次性授权码回到执行器 → 执行器后台用授权码 + verifier + 客户端密钥换两枚令牌，
之后走与手工粘贴完全相同的核验与转交（`intake`）。令牌明文不经过浏览器、剪贴板与聊天。

事务与发起它的浏览器绑定（HttpOnly、SameSite=Strict 的 Cookie）：别人诱导来的授权码对不上
state 与 Cookie，换不成令牌，也就没法把用户绑到别人的账户上。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from aurix_common.config import ExecutorSettings
from aurix_executor.intake import AuthorizeForm, IntakeError

CLIENT_ID = "aurix"  # 在澜台登记的客户端编号
CONNECT_COOKIE = "aurix_connect"
COOKIE_PATH = "/ui/authorize"
ATTEMPT_TTL_SECONDS = 300  # 留够在澜台登录的时间
MAX_ATTEMPTS = 16  # 同时在途的事务上限，超出时丢最早的


@dataclass
class Attempt:
    state: str = field(repr=False)
    verifier: str = field(repr=False)
    started: float

    @property
    def challenge(self) -> str:
        digest = hashlib.sha256(self.verifier.encode()).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


class ConnectAttempts:
    """在途的授权事务：只在内存里，按 Cookie 的哈希存，取出即作废。"""

    def __init__(self, monotonic: Callable[[], float]) -> None:
        self._monotonic = monotonic
        self._items: dict[str, Attempt] = {}

    def begin(self) -> tuple[str, Attempt]:
        self._purge()
        while len(self._items) >= MAX_ATTEMPTS:
            del self._items[next(iter(self._items))]
        cookie = secrets.token_urlsafe(32)
        attempt = Attempt(
            secrets.token_urlsafe(32), secrets.token_urlsafe(48), started=self._monotonic()
        )
        self._items[_h(cookie)] = attempt
        return cookie, attempt

    def take(self, cookie: str | None, state: str) -> Attempt | None:
        """取出这个浏览器的事务；state 不符也作废，不给第二次机会。"""
        self._purge()
        attempt = self._items.pop(_h(cookie), None) if cookie else None
        if attempt is None or not hmac.compare_digest(attempt.state.encode(), state.encode()):
            return None
        return attempt

    def _purge(self) -> None:
        now = self._monotonic()
        for key in [k for k, a in self._items.items() if now - a.started >= ATTEMPT_TTL_SECONDS]:
            del self._items[key]


def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def authorize_url(settings: ExecutorSettings, attempt: Attempt) -> str:
    query = urlencode(
        {
            "client_id": CLIENT_ID,
            "redirect_uri": settings.connect_redirect_uri,
            "state": attempt.state,
            "code_challenge": attempt.challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{settings.bank_ui_url}/authorize?{query}"


class CompleteBody(BaseModel):
    """回调页提交的内容。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    code: SecretStr = Field(max_length=100)
    state: str = Field(max_length=128)
    # 聊天页弹窗里的确认应用用请求头出示会话，不需要 Cookie；只有独立标签页才设
    cookie: bool = False


class _IssuedTokens(BaseModel):
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    agent_token: SecretStr
    executor_token: SecretStr
    grant_id: str


def form_from_issued(raw: Any) -> AuthorizeForm:
    """澜台兑换结果 → 与手工粘贴相同的表单，令牌种类与授权编号在这里校验。"""
    try:
        issued = _IssuedTokens.model_validate(raw)
        return AuthorizeForm(
            agent_token=issued.agent_token,
            executor_token=issued.executor_token,
            grant_id=issued.grant_id,
        )
    except ValidationError:
        raise IntakeError("CONNECT_BAD_RESPONSE", "澜台返回的授权结果格式不正确") from None

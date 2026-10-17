"""Agent 运行时 HTTP 服务。

目前提供健康检查和授权接入的内部接口：执行器在用户完成授权接入后，把 Agent 令牌交到这里。
对话接口随 S5 加入。
"""

from __future__ import annotations

import ipaddress
import time
from datetime import datetime

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from aurix_agent.bank import BankClient, BankError
from aurix_agent.runtime.credentials import AgentIdentity, CredentialError, CredentialStore
from aurix_common.clock import BackendSyncedClock, Clock
from aurix_common.config import RuntimeSettings
from aurix_common.http_guard import install_local_guards
from aurix_common.link import LinkVerifier, WallClock


class CredentialHandoff(BaseModel):
    """执行器 → 运行时：Agent 令牌、授权编号、执行器通道密钥。不含执行器令牌。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    agent_token: str = Field(max_length=200)
    grant_id: str = Field(pattern=r"^grt_[A-Za-z0-9]{1,40}$")
    runtime_key: str = Field(max_length=200)


def _is_loopback(request: Request) -> bool:
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def create_app(
    settings: RuntimeSettings | None = None,
    *,
    clock: Clock | None = None,
    bank_transport: httpx.AsyncBaseTransport | None = None,
    wall: WallClock = time.time,
) -> FastAPI:
    settings = settings or RuntimeSettings()
    clk: Clock = clock or BackendSyncedClock(settings.bank_tz)
    credentials = CredentialStore(clk)
    app = FastAPI(title="Aurix Agent Runtime", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.credentials = credentials
    install_local_guards(app, settings.runtime_allowed_hosts)
    link_key = settings.internal_link_key
    verifier = LinkVerifier(link_key, wall=wall) if link_key is not None else None

    async def validate(token: SecretStr) -> AgentIdentity:
        """用这枚令牌调 GET /api/v1/me：确认它是 Agent 令牌并取得用户、权限与到期时间。"""
        async with BankClient(
            settings.bank_base_url,
            token,
            timeout_seconds=settings.bank_timeout_seconds,
            transport=bank_transport,
        ) as bank:
            try:
                me = (await bank.call("get_me")).data
            except BankError as e:
                if e.outcome_unknown:  # 连不上澜台，不是令牌的问题
                    raise CredentialError(e.code, "无法连接澜台，请确认澜台已启动") from None
                raise CredentialError(e.code, "澜台未通过该 Agent 令牌") from None
        if not isinstance(me, dict) or me.get("token_kind") != "agent_token":
            raise CredentialError("TOKEN_KIND_INVALID", "不是 Agent 令牌")
        try:
            return AgentIdentity(
                user_id=str(me["user_id"]),
                scopes=tuple(str(s) for s in me.get("scopes", [])),
                expires_at=datetime.fromisoformat(str(me["token_expires_at"])),
            )
        except (KeyError, ValueError):
            raise CredentialError("BAD_RESPONSE", "澜台返回格式不正确") from None

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "runtime", "env": settings.app_env.value}

    @app.post("/internal/credentials")
    async def accept_credentials(request: Request) -> JSONResponse:
        """只接受本机连接，且请求体必须带执行器的链路签名（INTERNAL_LINK_KEY）。"""
        if not _is_loopback(request):
            return JSONResponse({"code": "FORBIDDEN", "message": "只接受本机连接"}, 403)
        if verifier is None:
            return JSONResponse(
                {"code": "LINK_KEY_MISSING", "message": "未配置 INTERNAL_LINK_KEY"}, 503
            )
        raw = await request.body()
        if not verifier.verify(request.headers, raw):
            return JSONResponse({"code": "LINK_SIGNATURE_INVALID", "message": "签名无效"}, 401)
        try:
            body = CredentialHandoff.model_validate_json(raw)
        except (ValidationError, ValueError):
            return JSONResponse({"code": "REQUEST_INVALID", "message": "请求结构不合法"}, 422)
        try:
            cred = await credentials.accept(
                body.agent_token, body.grant_id, body.runtime_key, validate
            )
        except CredentialError as e:
            return JSONResponse({"code": e.code, "message": e.message}, 400)
        return JSONResponse(
            {
                "user_id": cred.user_id,
                "scopes": list(cred.scopes),
                "expires_at": cred.expires_at.isoformat(),
            }
        )

    return app

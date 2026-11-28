"""Agent 运行时 HTTP 服务。

- 健康检查；
- 授权接入的内部接口：执行器在用户完成授权接入后，把 Agent 令牌交到这里；
- 对话接口（渠道无关的统一消息接口）：`POST /chat`、主动消息 `GET /sessions/{id}/outbox`
  （计划经事件同步推进的结果）与用户级 `GET /outbox`（提醒、异常、预留缺口）；
- 审计回放的只读接口：`GET /audit/anchor`（外部锚定：执行器公钥指纹与最新检查点）、
  `GET /audit/trace/{trace_id}`（按 trace 回放一轮的决策链路）；
- 状态 `GET /status`（银行时间、授权有效期、授权探活结论、执行器探活），聊天页顶栏与安全控制台用；
  `GET /sessions/{id}/state`（是否有确认在等用户，只有类型），聊天页阶段条用；
- 对话历史（只读回看）：`GET /sessions`（最近几段对话）与 `GET /sessions/{id}/history`
  （一段对话里用户当时看到的文字）。只返回当前授权用户自己的记录，不含号码原文与凭据；
- 聊天页静态文件（`static/`，由 `web/chat` 构建），只在 `CHAT_HOST`（默认 `localhost`）下提供。
确认框不在这里：确认只能在执行器的确认 UI 里由用户本人完成。
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from aurix_agent.bank import BankClient, BankError
from aurix_agent.confirm_client.health import ExecutorHealth
from aurix_agent.graph.history import MAX_TURNS
from aurix_agent.llm import LLMClient
from aurix_agent.runtime.auth_probe import AuthProbe
from aurix_agent.runtime.cash_calendar import cash_calendar
from aurix_agent.runtime.credentials import (
    AgentIdentity,
    CredentialError,
    CredentialStore,
    ExpectedIdentity,
)
from aurix_agent.runtime.service import AgentRuntime, RuntimeNotReady
from aurix_common.clock import BackendSyncedClock, Clock
from aurix_common.config import RuntimeSettings
from aurix_common.http_guard import install_local_guards
from aurix_common.link import LinkVerifier, WallClock
from aurix_common.web import (
    PagePolicy,
    chat_csp,
    install_security_headers,
    mount_static,
    origin_of,
)

STATIC_DIR = Path(__file__).parent / "static"
_API_PREFIXES = (
    "/chat",
    "/outbox",
    "/sessions",
    "/audit/",
    "/status",
    "/cash-calendar",
    "/internal/",
    "/healthz",
)


class CredentialHandoff(BaseModel):
    """执行器 → 运行时：Agent 令牌、授权编号、执行器通道密钥。不含执行器令牌。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    agent_token: str = Field(max_length=200)
    grant_id: str = Field(pattern=r"^grt_[A-Za-z0-9]{1,40}$")
    runtime_key: str = Field(max_length=200)
    # 执行器用执行器令牌向澜台核验出的身份：Agent 令牌核验结果必须与之一致
    expected_user_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    issued_at: datetime
    expires_at: datetime


_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,40}")

# 历史面板默认列几段对话、一段对话最多返回多少轮（上限即存储层的保留上限）
_HISTORY_LIMIT = 10
_HISTORY_TURNS = MAX_TURNS


def _limit(request: Request, default: int, ceiling: int) -> int:
    """查询参数 `limit`：非法值退回默认，永远夹在 1..ceiling 之间。"""
    raw = request.query_params.get("limit")
    try:
        n = int(raw) if raw is not None else default
    except ValueError:
        return default
    return max(1, min(n, ceiling))


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field("default", pattern=r"^[A-Za-z0-9_-]{1,40}$")
    text: str = Field(min_length=1, max_length=2000)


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
    llm: LLMClient | None = None,
    executor_transport: httpx.AsyncBaseTransport | None = None,
    data_dir: str | Path | None = None,
    event_poll_seconds: float | None = 5.0,
    explain: bool = True,
) -> FastAPI:
    settings = settings or RuntimeSettings()
    clk: Clock = clock or BackendSyncedClock(settings.bank_tz)
    credentials = CredentialStore(clk)
    runtime: AgentRuntime | None = None

    async def validate(token: SecretStr) -> AgentIdentity:
        """用这枚令牌调 GET /api/v1/me：确认是 Agent 令牌，取得用户、权限、授权编号与时间。

        授权接入时用它核验用户粘贴的令牌，`AuthProbe` 也用它定期核对同一个问题。
        """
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
                grant_id=str(me["grant_id"]),
                issued_at=datetime.fromisoformat(str(me["token_issued_at"])),
            )
        except (KeyError, ValueError):
            raise CredentialError("BAD_RESPONSE", "澜台返回格式不正确") from None

    # 授权探活：内存里的令牌不会因为用户撤销而消失，`/status` 靠它把"授权已失效"报出去
    auth_probe = AuthProbe(credentials, validate, interval=settings.auth_probe_seconds)
    # 执行器探活：内存里的令牌不会因为执行器退出而失效，`/status` 靠它把"链路不通"报出去
    executor_health = ExecutorHealth(
        settings.executor_url,
        credentials,
        transport=executor_transport,
        interval=settings.executor_probe_seconds,
    )

    def get_runtime() -> AgentRuntime:
        """首次对话时才创建（审计文件、预留账本落在数据目录里）。"""
        nonlocal runtime
        if runtime is None:
            runtime = AgentRuntime(
                settings,
                clk,
                credentials,
                llm=llm,
                bank_transport=bank_transport,
                executor_transport=executor_transport,
                data_dir=data_dir,
                explain=explain,
                on_auth_invalid=auth_probe.poke,
            )
            app.state.runtime = runtime
        return runtime

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        poller: asyncio.Task[None] | None = None
        prober: asyncio.Task[None] | None = None
        auth: asyncio.Task[None] | None = None
        if event_poll_seconds is not None:
            poller = asyncio.create_task(_poll(event_poll_seconds))
        if settings.executor_probe_seconds > 0:
            prober = asyncio.create_task(executor_health.run())
        if settings.auth_probe_seconds > 0:
            auth = asyncio.create_task(auth_probe.run())
        try:
            yield
        finally:
            for task in (poller, prober, auth):
                if task is not None:
                    task.cancel()
            await auth_probe.aclose()
            await executor_health.aclose()
            if runtime is not None:
                await runtime.aclose()

    async def _poll(interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            if runtime is not None:
                await runtime.poll_events()

    app = FastAPI(
        title="Aurix Agent Runtime",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.credentials = credentials
    app.state.auth_probe = auth_probe
    app.state.executor_health = executor_health
    app.state.runtime = None
    # 聊天页可以把执行器的确认应用当弹窗嵌进 iframe，所以 frame-src 只放行执行器那一个源；
    # connect-src 仍是 'self'：聊天页的脚本依旧连不到执行器，只能"显示"它。
    # no-cache：改完前端刷新就能看到，不用手动清缓存
    install_security_headers(
        app,
        # 顶层页若是 same-origin，内嵌的确认应用打开的授权弹窗会被浏览器切断 opener
        PagePolicy(chat_csp(origin_of(settings.executor_url)), coop="same-origin-allow-popups"),
        no_store=False,
        cache_control="no-cache",
    )

    @app.middleware("http")
    async def chat_host_only(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """聊天页只在 CHAT_HOST 下打开：若用确认页的主机名（127.0.0.1）打开，两者就同站了，
        确认页的 SameSite Cookie 会随聊天页的请求发出。
        接口不受影响（执行器、命令行用 127.0.0.1）。"""
        path = request.url.path
        page = request.method == "GET" and not path.startswith(_API_PREFIXES)
        if page and request.url.hostname != settings.chat_host:
            return RedirectResponse(
                str(request.url.replace(hostname=settings.chat_host)), status_code=307
            )
        return await call_next(request)

    install_local_guards(app, settings.runtime_allowed_hosts)
    link_key = settings.internal_link_key
    verifier = LinkVerifier(link_key, wall=wall) if link_key is not None else None

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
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
                body.agent_token,
                body.grant_id,
                body.runtime_key,
                validate,
                expected=ExpectedIdentity(body.expected_user_id, body.issued_at, body.expires_at),
            )
        except CredentialError as e:
            return JSONResponse({"code": e.code, "message": e.message}, 400)
        return JSONResponse(
            {
                "user_id": cred.user_id,
                "grant_id": cred.grant_id,
                "scopes": list(cred.scopes),
                "issued_at": cred.issued_at.isoformat(),
                "expires_at": cred.expires_at.isoformat(),
            }
        )

    # ---------------- 对话（统一消息接口） ----------------

    @app.post("/chat")
    async def chat(request: Request) -> JSONResponse:
        if not _is_loopback(request):
            return JSONResponse({"code": "FORBIDDEN", "message": "只接受本机连接"}, 403)
        try:
            body = ChatRequest.model_validate_json(await request.body())
        except (ValidationError, ValueError):
            return JSONResponse({"code": "REQUEST_INVALID", "message": "请求结构不合法"}, 422)
        try:
            session = get_runtime().session(body.session_id)
        except RuntimeNotReady as e:
            return JSONResponse({"code": e.code, "message": e.message}, 409)
        reply = await session.handle(body.text)
        return JSONResponse(
            {
                "session_id": body.session_id,
                "trace_id": reply.trace_id,
                "kind": reply.kind,
                "reply": reply.text,
                "options": reply.options,
                "notices": reply.notices,
                "plan": reply.plan,
                "plan_view": reply.plan_view,
                "anchor": reply.anchor,
                "cards": reply.cards,
                "fallback": reply.fallback,
                "retryable": reply.retryable,
            }
        )

    @app.get("/cash-calendar")
    async def calendar(request: Request) -> JSONResponse:
        if not _is_loopback(request):
            return JSONResponse({"code": "FORBIDDEN"}, 403)
        cred = credentials.current()
        if cred is None:
            return JSONResponse({"code": "AUTH_REQUIRED"}, 401)
        try:
            runtime = get_runtime()
            if runtime.guard.get(cred.user_id).locked:
                return JSONResponse({"code": "LOCKED"}, 423)
            data = await cash_calendar(runtime.engine(cred))
        except RuntimeNotReady as e:
            return JSONResponse({"code": e.code, "message": e.message}, 409)
        except BankError:
            return JSONResponse({"code": "BANK_UNAVAILABLE"}, 502)
        if credentials.current() != cred:
            return JSONResponse({"code": "AUTH_CHANGED"}, 401)
        if runtime.guard.get(cred.user_id).locked:
            return JSONResponse({"code": "LOCKED"}, 423)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.get("/status")
    async def status(request: Request) -> JSONResponse:
        """银行时间、授权状态与两个探活结论（`docs/前端设计.md` §6 缺口 #7、#14、#16）。

        不含令牌与通道密钥。

        `auth_state` / `auth_error` 是**授权探活**结论（运行时每 `AUTH_PROBE_SECONDS` 用 Agent 令牌
        调一次澜台 `GET /api/v1/me`）：用户在澜台撤销授权后，内存里的令牌不会自己消失，只看
        `authorized` 会让顶栏一直显示"已授权 · 剩余…"，而实际上任何业务调用都会被拒绝。
        失效后 `authorized` 同时变假，`auth_state` 说明原因（`revoked` / `expired` / `invalid`）；
        `unknown` 只表示"还没核对过或澜台暂时连不上"，仍算已授权。

        `executor_online` / `executor_linked` 是**执行器探活**结论：执行器进程退出后运行时内存里的
        令牌不会失效，只报 `authorized` 会让顶栏一直显示"已授权"，而实际上确认框根本弹不出来；
        `executor_linked` 为假说明执行器重启过、或者它自己已经发现这次授权的令牌失效了
        （只能由用户重新粘贴令牌）。

        `vault_key_ephemeral`：本次启动用的是临时加密密钥（`.env` 没配 `REF_VAULT_KEY`），
        重启后历史对话与断点恢复都读不出来——聊天页据此提醒用户，免得以为"历史莫名其妙没了"。
        """
        if not _is_loopback(request):
            return JSONResponse({"code": "FORBIDDEN", "message": "只接受本机连接"}, 403)
        cred = credentials.current()
        health = executor_health.snapshot()
        return JSONResponse(
            {
                "bank_time": clk.now().isoformat(),
                "authorized": cred is not None,
                "grant_id": cred.grant_id if cred else None,
                "expires_at": cred.expires_at.isoformat() if cred else None,
                "auth_state": credentials.state().value,
                "auth_error": credentials.error,
                "auth_checked_at": (
                    credentials.checked_at.isoformat() if credentials.checked_at else None
                ),
                "executor_online": health.online,
                "executor_linked": health.linked,
                "vault_key_ephemeral": settings.ref_vault_key is None,
            }
        )

    @app.get("/sessions/{session_id}/state")
    async def session_state(session_id: str, request: Request) -> JSONResponse:
        """聊天页的阶段条用：本会话是否有确认在等用户 + 当前轮的审计步骤摘要。

        `progress` 只含事件名与脱敏短细节（harness 式步骤条），不含金额、对方与 nonce。
        聊天页据此显示"去确认窗口"的固定提示（`docs/前端设计.md` §3.3）。

        `turn_in_progress`：这一轮是否还在处理。回复只推给发起请求的那个页面（并写进对话
        历史），刷新或切走时那个页面拿不到它；聊天页发现还在办就接着等，办完再重新读历史
        把回复补齐，不会出现"审计里有、页面上没有"。
        """
        if not _is_loopback(request):
            return JSONResponse({"code": "FORBIDDEN", "message": "只接受本机连接"}, 403)
        if not _SESSION_ID.fullmatch(session_id):
            return JSONResponse({"code": "REQUEST_INVALID", "message": "会话编号不合法"}, 422)
        if runtime is None:
            return JSONResponse(
                {
                    "awaiting_confirmation": False,
                    "kind": None,
                    "turn_in_progress": False,
                    "progress": [],
                }
            )
        kind = runtime.awaiting_confirmation(session_id)
        return JSONResponse(
            {
                "awaiting_confirmation": kind is not None,
                "kind": kind,
                "turn_in_progress": runtime.turn_in_progress(session_id),
                "progress": runtime.turn_progress(session_id),
            }
        )

    # ---------------- 对话历史（只读回看） ----------------

    @app.get("/sessions")
    async def conversations(request: Request) -> JSONResponse:
        """最近的几段对话（聊天页历史面板）：编号、时间、轮数、第一句话与能否接着聊。

        历史按用户保存，没有有效授权时返回空列表——宁可显示"先授权"，也不猜是谁的历史。
        有授权时要 `get_runtime()`：运行时是"首次对话才创建"的，重启后如果还没说过话，
        这里直接读那个空变量就会把历史报成空的（界面上看起来像历史丢了）。
        """
        if not _is_loopback(request):
            return JSONResponse({"code": "FORBIDDEN", "message": "只接受本机连接"}, 403)
        authorized = credentials.current() is not None
        items = (
            get_runtime().conversations(_limit(request, _HISTORY_LIMIT, _HISTORY_LIMIT))
            if authorized
            else []
        )
        return JSONResponse({"authorized": authorized, "conversations": items})

    @app.get("/sessions/{session_id}/history")
    async def session_history(session_id: str, request: Request) -> JSONResponse:
        """一段对话的消息（旧到新）：用户当时看到的文字，已脱敏、已渲染成尾号。

        只读回看：不重放任何操作，也不接受从这里发起确认。状态快照（24 小时）过期后仍可回看，
        那时 `can_continue` 为 false——回看可以，接着聊不行。
        """
        if not _is_loopback(request):
            return JSONResponse({"code": "FORBIDDEN", "message": "只接受本机连接"}, 403)
        if not _SESSION_ID.fullmatch(session_id):
            return JSONResponse({"code": "REQUEST_INVALID", "message": "会话编号不合法"}, 422)
        if credentials.current() is None:
            # 未授权时不知道这是谁的历史：返回空，而不是报错（与 /sessions 一致）
            return JSONResponse({"session_id": session_id, "turns": [], "can_continue": False})
        try:
            # 同上：运行时是懒创建的，回看历史不该要求"这一轮先聊过天"
            body = get_runtime().conversation_turns(
                session_id, _limit(request, _HISTORY_TURNS, _HISTORY_TURNS)
            )
        except RuntimeNotReady as e:
            return JSONResponse({"code": e.code, "message": e.message}, 409)
        return JSONResponse(body)

    @app.get("/sessions/{session_id}/outbox")
    async def outbox(session_id: str, request: Request) -> JSONResponse:
        """主动消息（计划经事件同步推进后的结果等），取走即清空。"""
        if not _is_loopback(request):
            return JSONResponse({"code": "FORBIDDEN", "message": "只接受本机连接"}, 403)
        s = runtime.sessions.get(session_id) if runtime is not None else None
        messages = list(s.outbox) if s is not None else []
        if s is not None:
            s.outbox.clear()
        return JSONResponse({"messages": messages})

    @app.get("/outbox")
    async def user_outbox(request: Request) -> JSONResponse:
        """用户级主动消息（续费、定时转账、生日、AA、异常交易、预留缺口……），取走即清空。"""
        if not _is_loopback(request):
            return JSONResponse({"code": "FORBIDDEN", "message": "只接受本机连接"}, 403)
        return JSONResponse({"messages": runtime.take_outbox() if runtime is not None else []})

    # ---------------- 审计回放（只读） ----------------

    @app.get("/audit/anchor")
    async def audit_anchor(request: Request) -> JSONResponse:
        if not _is_loopback(request):
            return JSONResponse({"code": "FORBIDDEN", "message": "只接受本机连接"}, 403)
        # 审计链在磁盘上，重启后照样能给出锚点：不要求"这一轮先聊过天"
        return JSONResponse(get_runtime().anchor())

    @app.get("/audit/trace/{trace_id}")
    async def audit_trace(trace_id: str, request: Request) -> JSONResponse:
        """一轮对话的完整决策链路（已脱敏；引用编号不还原明文）。"""
        if not _is_loopback(request):
            return JSONResponse({"code": "FORBIDDEN", "message": "只接受本机连接"}, 403)
        return JSONResponse({"records": get_runtime().audit.trace(trace_id)})

    mount_static(app, "/", STATIC_DIR)
    return app

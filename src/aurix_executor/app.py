"""确认执行器 HTTP 服务（确认执行器设计 §6）。

两个互相隔离的通道：
- **运行时通道**（`/confirmations`、`/agent-confirmations`、`/approvals/verify`、
  `/sessions/*/lock`）：
  出示授权接入时交给运行时的通道密钥（`Authorization: Bearer rk_…`），只能发起、查询、取消确认，
  核销放行凭证，不能操作确认框。另有 `GET /health`：运行时定时探活，判断进程在不在、
  它还认不认这枚通道密钥（执行器重启后内存里的绑定就没了）。
- **确认 UI 通道**（`/ui/*`）：授权接入页签发的 UI 会话（Cookie `aurix_ui` 或请求头
  `X-Aurix-UI-Session`），只有它能看确认框、提交用户的点击和验证码。运行时拿不到 UI 会话。
  确认应用（授权接入页 + 确认窗口）的静态文件挂在 `/ui/app/`，根地址重定向过去；
  整个 UI 通道只认 `EXECUTOR_UI_HOST` 这个主机名，与聊天页（`localhost`）分属不同的站。
  聊天页可以把它当弹窗嵌入（`/?embed=dialog|authorize` → `/ui/app/?embed=…`）：被嵌入的
  文档只对 `EXECUTOR_FRAME_ANCESTORS` 里的父页源开放嵌入，其余响应照旧谁都嵌不进；
  嵌入模式改用请求头交付 UI 会话，因为跨站 iframe 里的 `SameSite=Strict` Cookie 不会被带上。

服务只应绑定在本机（默认 127.0.0.1）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from aurix_common.clock import BackendSyncedClock, Clock
from aurix_common.config import ExecutorSettings
from aurix_common.http_guard import install_local_guards
from aurix_common.web import (
    NOT_BUILT_PAGE,
    PagePolicy,
    built,
    confirm_csp,
    install_security_headers,
    mount_static,
)
from aurix_executor.approvals import (
    AgentConfirmation,
    AgentConfirmationManager,
    ApprovalSigner,
    Monotonic,
    VerifyRequest,
    parse_agent_request,
)
from aurix_executor.audit import AuditLog, CheckpointSigner
from aurix_executor.breaker import ExecutorBreaker
from aurix_executor.connect import (
    ATTEMPT_TTL_SECONDS,
    CLIENT_ID,
    CONNECT_COOKIE,
    COOKIE_PATH,
    Attempt,
    CompleteBody,
    ConnectAttempts,
    authorize_url,
    form_from_issued,
)
from aurix_executor.dialog import Dialog
from aurix_executor.errors import ExecError
from aurix_executor.exec_client import ExecClient
from aurix_executor.intake import (
    AuthorizeForm,
    HttpRuntimeLink,
    IntakeError,
    RuntimeLink,
    check_exec_identity,
    check_runtime_info,
)
from aurix_executor.models import ConfirmationRequest
from aurix_executor.store import SessionStore
from aurix_executor.vault import Binding, CredentialVault
from aurix_executor.workflow import (
    ConfirmationManager,
    ConfirmationSession,
    DialogActionError,
)

log = logging.getLogger(__name__)

UI_COOKIE = "aurix_ui"
UI_HEADER = "x-aurix-ui-session"
MAX_WAIT_SECONDS = 60.0
STATIC_DIR = Path(__file__).parent / "static"
UI_APP_PATH = "/ui/app"
CONNECT_START_PATH = "/ui/authorize/start"
CONNECT_CALLBACK_PATH = "/ui/authorize/callback"
# 聊天页把确认应用当弹窗嵌入时带上的布局参数（只允许这两个值，别的值直接丢掉）
EMBED_VIEWS = frozenset({"dialog", "authorize"})
SWEEP_INTERVAL_SECONDS = 1.0


class ActionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    nonce: str = Field(min_length=8, max_length=100)
    action: Literal["confirm", "reject", "close"]
    otp: SecretStr | None = None  # 只有用户在确认框里输入的验证码


class WitnessBody(BaseModel):
    """运行时报来的审计链头：序号 + 那一条的哈希。"""

    model_config = ConfigDict(extra="forbid")

    source: Literal["runtime"]
    seq: int = Field(ge=1)
    head: str = Field(pattern=r"^[0-9a-f]{64}$")


class LockBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field("", max_length=100)


class ExecutorState:
    """进程内状态：凭据、两类确认管理器、审计、熔断。"""

    def __init__(
        self,
        settings: ExecutorSettings,
        *,
        clock: Clock,
        exec_client: ExecClient,
        runtime_link: RuntimeLink,
        data_dir: Path | None,
        monotonic: Monotonic = time.monotonic,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.exec_client = exec_client
        self.runtime_link = runtime_link
        self.vault = CredentialVault(clock)
        self.audit = AuditLog(
            clock, data_dir / "audit.jsonl" if data_dir else None, signer=CheckpointSigner()
        )
        self.breaker = ExecutorBreaker(clock)
        self.connects = ConnectAttempts(monotonic)
        self.store = SessionStore(data_dir / "confirmations.sqlite3") if data_dir else None
        self.bank = ConfirmationManager(
            exec_client, self.vault, self.breaker, self.audit, clock, self.store
        )
        self.agent = AgentConfirmationManager(
            ApprovalSigner(clock, monotonic=monotonic), self.breaker, self.audit, clock, monotonic
        )
        if self.store is not None:
            for s in self.store.load():
                self.bank.restore(s)

    async def probe_bank(self) -> None:
        """用执行器令牌向澜台核对：这次授权还在不在（`GET /api/exec/me`）。

        为什么需要：令牌只在内存里，用户在澜台撤销授权后它不会自己消失。不核对的话，执行器
        要到用户点确认那一刻才发现，而 `/ui/session` 之前一直报"已授权"、确认框照弹。

        只看结论：`AUTH_*` → 作废绑定并关掉这次授权下的确认框（那个"确认"点了也只会失败）；
        网络错误、限频、5xx → 这一轮没有结论，**不作废**任何绑定，下一轮再试。
        """
        for grant_id in self.vault.grant_ids():
            token = self.vault.token(grant_id)
            if token is None:
                continue  # 已作废或到期：没有可核对的东西
            try:
                await self.exec_client.whoami(token)
            except ExecError as e:
                if e.is_auth_error and self.vault.invalidate(grant_id, e.code):
                    self.audit.append("probe", grant_id=grant_id, ok=False, code=e.code)
                    log.warning(
                        "澜台判定执行器令牌失效（%s）：本次授权作废，等用户重新接入", e.code
                    )
                    await self.bank.revoke_grant(grant_id, e.code)
            except Exception:  # 单次探活异常不能停掉循环，也不能作废绑定
                log.exception("授权探活异常")


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"ok": False, "code": code, "message": message}, status_code=status)


def _bank_status(s: ConfirmationSession) -> dict[str, Any]:
    out: dict[str, Any] = {"confirmation_id": s.id, "operation_id": s.operation_id}
    if s.outcome is None:
        out["status"] = "pending"
    else:
        out["status"] = "done"
        out["outcome"] = s.outcome.model_dump(mode="json")
    return out


def _agent_status(c: AgentConfirmation) -> dict[str, Any]:
    out: dict[str, Any] = {"confirmation_id": c.id, "kind": c.request.kind}
    if c.outcome is None:
        out["status"] = "pending"
    else:
        out["status"] = "done"
        out["outcome"] = c.outcome.model_dump(mode="json")
    return out


def create_app(
    settings: ExecutorSettings | None = None,
    *,
    clock: Clock | None = None,
    exec_transport: httpx.AsyncBaseTransport | None = None,
    runtime_link: RuntimeLink | None = None,
    data_dir: Path | None = None,
    sweep_interval: float | None = SWEEP_INTERVAL_SECONDS,
    bank_probe_seconds: float | None = None,
    monotonic: Monotonic = time.monotonic,
) -> FastAPI:
    """`data_dir` 为 None 时确认会话与审计只在内存里（测试用）；`__main__` 传入配置的数据目录。

    `bank_probe_seconds` 为 None 时用 `settings.bank_probe_seconds`，设 0 关闭授权探活。
    """
    settings = settings or ExecutorSettings()
    clk: Clock = clock or BackendSyncedClock(settings.bank_tz)
    state = ExecutorState(
        settings,
        clock=clk,
        exec_client=ExecClient(
            settings.bank_base_url,
            timeout_seconds=settings.exec_timeout_seconds,
            transport=exec_transport,
        ),
        runtime_link=runtime_link
        or HttpRuntimeLink(settings.runtime_url, settings.internal_link_key),
        data_dir=data_dir,
        monotonic=monotonic,
    )

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        sweeper: asyncio.Task[None] | None = None
        prober: asyncio.Task[None] | None = None
        if sweep_interval:
            sweeper = asyncio.create_task(_sweeper(state, sweep_interval))
        probe = settings.bank_probe_seconds if bank_probe_seconds is None else bank_probe_seconds
        if probe > 0:
            prober = asyncio.create_task(_bank_prober(state, probe))
        try:
            yield
        finally:
            for task in (sweeper, prober):
                if task is not None:
                    task.cancel()
            state.audit.checkpoint("shutdown")
            await state.exec_client.aclose()
            if state.store is not None:
                state.store.close()

    app = FastAPI(
        title="Aurix Confirmation Executor",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.executor = state
    # 默认政策（接口 + 独立标签页打开时）：谁都嵌不进来。只有确认应用那份文档允许被聊天页
    # 当弹窗嵌入，且父页是 `EXECUTOR_FRAME_ANCESTORS` 里的精确源——不是全局放开
    popup_policy = PagePolicy(confirm_csp(("'none'",)), coop="unsafe-none")
    install_security_headers(
        app,
        PagePolicy(confirm_csp(("'none'",))),
        no_store=True,
        overrides={
            UI_APP_PATH: PagePolicy(
                confirm_csp(settings.frame_ancestors),
                frame_options=None,  # 改由 CSP 的 frame-ancestors 白名单决定
                corp="cross-origin",  # 静态文件本身不含凭据，允许跨源嵌入以便当 iframe 文档
            ),
            # 一键授权弹窗经过的两页：要保住 opener，回调页才能把 UI 会话交回确认应用。
            # 换成轮询领取是不行的——运行时也能发起轮询，会领走 UI 会话替用户点确认
            CONNECT_START_PATH: popup_policy,
            CONNECT_CALLBACK_PATH: popup_policy,
        },
    )
    ui_host = settings.executor_ui_host

    @app.middleware("http")
    async def ui_host_only(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """UI 通道只在 EXECUTOR_UI_HOST 下提供：Cookie 按主机名区分，换成聊天页的主机名就等于
        让 UI 会话随聊天页的请求发出。页面重定向过去，接口直接拒绝。"""
        path = request.url.path
        if (path == "/" or path.startswith("/ui/")) and request.url.hostname != ui_host:
            if request.method == "GET" and not path.startswith("/ui/dialogs"):
                target = request.url.replace(hostname=ui_host)
                return RedirectResponse(str(target), status_code=307)
            return _error(421, "UI_HOST_INVALID", "请在确认执行器的地址下打开确认窗口")
        return await call_next(request)

    install_local_guards(app, settings.executor_allowed_hosts)

    def runtime_binding(request: Request) -> Binding | None:
        auth = request.headers.get("authorization", "")
        key = auth[7:] if auth.lower().startswith("bearer ") else None
        return state.vault.grant_for_runtime_key(key)

    def ui_user(request: Request) -> str | None:
        token = request.headers.get(UI_HEADER) or request.cookies.get(UI_COOKIE)
        return state.vault.user_for_ui_session(token)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "executor", "env": settings.app_env.value}

    @app.get("/health")
    async def health(request: Request) -> JSONResponse:
        """运行时探活：每几秒调一次，判断"确认链路还通不通"（`aurix_agent.confirm_client.health`）。

        不带通道密钥时只说明进程活着（与 `/healthz` 一样），不带任何授权信息。带上授权接入时
        发给运行时的通道密钥时多回一个 `link`：

        - `ok`：执行器还认这次授权接入；
        - `unknown`：它没见过这枚密钥——执行器重启后内存里的绑定就没了（令牌不落盘、进程也不
          保存），只能由用户重新粘贴令牌；
        - `invalid`：绑定还在，但它已经发现这次授权的令牌被澜台判为失效（授权探活，`AUTH_*`）；
        - `expired`：绑定到期了。

        这个接口本身**不访问澜台**（无副作用、不带凭据进出），失效是执行器自己的探活循环
        提前问出来的，这里只是把已知结论报出去。
        """
        body: dict[str, Any] = {"status": "ok", "service": "executor"}
        if request.headers.get("authorization"):
            binding = runtime_binding(request)
            body["link"] = (
                binding.link_state(state.clock.now()) if binding is not None else "unknown"
            )
        return JSONResponse(body)

    # ---------------- 运行时通道：银行操作确认 ----------------

    @app.post("/confirmations")
    async def create_confirmation(request: Request) -> JSONResponse:
        binding = runtime_binding(request)
        if binding is None:
            return _error(401, "RUNTIME_UNAUTHORIZED", "运行时通道密钥无效")
        try:
            req = ConfirmationRequest.model_validate(await request.json())
        except (ValidationError, ValueError):
            return _error(422, "REQUEST_INVALID", "确认请求结构不合法")
        if req.grant_id != binding.grant_id:
            return _error(403, "GRANT_MISMATCH", "授权编号与运行时通道不符")
        session = await state.bank.submit(req, binding.user_id)
        return JSONResponse(_bank_status(session))

    @app.get("/confirmations/{cid}")
    async def get_confirmation(cid: str, request: Request, wait: float = 0) -> JSONResponse:
        binding = runtime_binding(request)
        if binding is None:
            return _error(401, "RUNTIME_UNAUTHORIZED", "运行时通道密钥无效")
        s = state.bank.get(cid)
        if s is None or s.user_id != binding.user_id:
            return _error(404, "CONFIRMATION_NOT_FOUND", "确认不存在")
        s = await state.bank.wait(cid, max(0.0, min(wait, MAX_WAIT_SECONDS))) or s
        return JSONResponse(_bank_status(s))

    @app.post("/confirmations/{cid}/abort")
    async def abort_confirmation(cid: str, request: Request) -> JSONResponse:
        binding = runtime_binding(request)
        if binding is None:
            return _error(401, "RUNTIME_UNAUTHORIZED", "运行时通道密钥无效")
        s = state.bank.get(cid)
        if s is None or s.user_id != binding.user_id:
            return _error(404, "CONFIRMATION_NOT_FOUND", "确认不存在")
        s = await state.bank.abort(cid) or s
        return JSONResponse(_bank_status(s))

    # ---------------- 运行时通道：Agent 侧确认与放行凭证 ----------------

    @app.post("/agent-confirmations")
    async def create_agent_confirmation(request: Request) -> JSONResponse:
        binding = runtime_binding(request)
        if binding is None:
            return _error(401, "RUNTIME_UNAUTHORIZED", "运行时通道密钥无效")
        try:
            req = parse_agent_request(await request.json())
        except ValueError as e:
            return _error(422, "REQUEST_INVALID", str(e))
        if req.grant_id != binding.grant_id:
            return _error(403, "GRANT_MISMATCH", "授权编号与运行时通道不符")
        conf = state.agent.submit(req, binding.user_id)
        return JSONResponse(_agent_status(conf))

    @app.get("/agent-confirmations/{cid}")
    async def get_agent_confirmation(cid: str, request: Request, wait: float = 0) -> JSONResponse:
        binding = runtime_binding(request)
        if binding is None:
            return _error(401, "RUNTIME_UNAUTHORIZED", "运行时通道密钥无效")
        c = state.agent.get(cid)
        if c is None or c.user_id != binding.user_id:
            return _error(404, "CONFIRMATION_NOT_FOUND", "确认不存在")
        c = await state.agent.wait(cid, max(0.0, min(wait, MAX_WAIT_SECONDS))) or c
        return JSONResponse(_agent_status(c))

    @app.post("/agent-confirmations/{cid}/abort")
    async def abort_agent_confirmation(cid: str, request: Request) -> JSONResponse:
        binding = runtime_binding(request)
        if binding is None:
            return _error(401, "RUNTIME_UNAUTHORIZED", "运行时通道密钥无效")
        c = state.agent.get(cid)
        if c is None or c.user_id != binding.user_id:
            return _error(404, "CONFIRMATION_NOT_FOUND", "确认不存在")
        c = state.agent.abort(cid) or c
        return JSONResponse(_agent_status(c))

    @app.post("/approvals/verify")
    async def verify_approval(request: Request) -> JSONResponse:
        binding = runtime_binding(request)
        if binding is None:
            return _error(401, "RUNTIME_UNAUTHORIZED", "运行时通道密钥无效")
        try:
            req = VerifyRequest.model_validate(await request.json())
        except (ValidationError, ValueError):
            return _error(422, "REQUEST_INVALID", "核销请求结构不合法")
        result = state.agent.verify(req, binding.grant_id)
        return JSONResponse(result.model_dump())

    @app.post("/audit/witness")
    async def witness_audit(request: Request) -> JSONResponse:
        """见证运行时审计：记下（序号, 链头哈希）并立即签检查点。之后运行时改不了这段历史。"""
        binding = runtime_binding(request)
        if binding is None:
            return _error(401, "RUNTIME_UNAUTHORIZED", "运行时通道密钥无效")
        try:
            body = WitnessBody.model_validate(await request.json())
        except (ValidationError, ValueError):
            return _error(422, "REQUEST_INVALID", "见证请求结构不合法")
        record = state.audit.append(
            "witness", source=body.source, grant_id=binding.grant_id, seq=body.seq, head=body.head
        )
        cp = state.audit.checkpoint("witness")
        # 外部锚定：公钥指纹 + 检查点哈希交给运行时展示给用户，记在 Aurix 之外，事后可核对
        return JSONResponse(
            {
                "witnessed": True,
                "executor_seq": record["seq"],
                "key_id": state.audit.key_id,
                "checkpoint_seq": cp["seq"] if cp else None,
                "checkpoint_hash": cp["hash"] if cp else None,
            }
        )

    @app.post("/sessions/{session_id}/lock")
    async def lock_session(session_id: str, request: Request) -> JSONResponse:
        """运行时熔断器升到会话锁定。只能锁，不能解。"""
        binding = runtime_binding(request)
        if binding is None:
            return _error(401, "RUNTIME_UNAUTHORIZED", "运行时通道密钥无效")
        try:
            body = LockBody.model_validate(await request.json())
        except (ValidationError, ValueError):
            body = LockBody()
        reason = body.reason or "运行时要求锁定"
        state.breaker.lock(session_id, reason)
        # 同时锁住这次授权（取自通道密钥绑定，不信运行时自报）：换会话编号也弹不出确认框
        state.breaker.lock_grant(binding.grant_id, reason)
        await state.bank.drain()
        return JSONResponse(
            {"session_id": session_id, "grant_id": binding.grant_id, "locked": True}
        )

    # ---------------- 确认 UI 通道 ----------------

    @app.get("/")
    async def root(embed: str | None = None) -> RedirectResponse:
        """聊天页只链接到这里：它的源码里不出现 /ui/ 路径。

        `embed` 是聊天页把它当弹窗嵌入时的布局参数（`dialog` / `authorize`），
        只透传认得的两个值，别的值丢掉——不把任意字符串反射进 Location。
        """
        query = f"?embed={embed}" if embed in EMBED_VIEWS else ""
        return RedirectResponse(UI_APP_PATH + "/" + query, status_code=307)

    @app.get("/ui/authorize")
    async def authorize_page() -> RedirectResponse:
        return RedirectResponse(UI_APP_PATH + "/#/authorize", status_code=307)

    @app.get("/ui/session")
    async def ui_session(request: Request) -> JSONResponse:
        """确认应用的探测：这个浏览器是否已完成授权接入。不返回任何凭据。"""
        user = ui_user(request)
        binding = state.vault.usable_binding_for_user(user) if user is not None else None
        if binding is None:
            return JSONResponse({"authorized": False, "connect": settings.connect_enabled})
        return JSONResponse(
            {
                "authorized": True,
                "connect": settings.connect_enabled,
                "grant_id": binding.grant_id,
                "expires_at": binding.expires_at.isoformat(),
                "audit_key_id": state.audit.key_id,
            }
        )

    @app.post("/ui/authorize")
    async def authorize(request: Request) -> JSONResponse:
        try:
            form = AuthorizeForm.model_validate(await request.json())
        except (ValidationError, ValueError):
            return _error(422, "AUTHORIZE_INVALID", "请粘贴澜台签发的 Agent 令牌和执行器令牌")
        return await intake(form, via="paste", cookie=True)

    async def intake(form: AuthorizeForm, *, via: str, cookie: bool) -> JSONResponse:
        """核验两枚令牌、转交 Agent 令牌、签发 UI 会话。粘贴与一键授权共用。"""
        try:
            # 先用执行器令牌自己向澜台核验身份：令牌无效时 Agent 令牌根本不会交出去
            me = await state.exec_client.whoami(form.executor_token)
            ident = check_exec_identity(me.data, form.grant_id)
        except ExecError as e:
            state.audit.append("authorize", grant_id=form.grant_id, ok=False, code=e.code, via=via)
            return _error(400, e.code, "澜台未通过该执行器令牌")
        except IntakeError as e:
            state.audit.append("authorize", grant_id=form.grant_id, ok=False, code=e.code, via=via)
            return _error(400, e.code, e.message)
        grant_id = ident.grant_id  # 以澜台核验出的为准
        runtime_key = state.vault.new_runtime_key(grant_id)
        try:
            info = await state.runtime_link.deliver(form.agent_token, grant_id, runtime_key, ident)
            check_runtime_info(info, ident)
        except IntakeError as e:
            state.vault.remove(grant_id)
            state.audit.append("authorize", grant_id=grant_id, ok=False, code=e.code, via=via)
            return _error(400, e.code, e.message)
        # 用户、权限、到期时间以执行器自己核验出的为准
        state.vault.add(
            grant_id,
            form.executor_token,
            user_id=ident.user_id,
            expires_at=ident.expires_at,
            scopes=tuple(ident.scopes),
        )
        ui_session = state.vault.new_ui_session(ident.user_id)
        state.audit.append("authorize", grant_id=grant_id, user_id=ident.user_id, ok=True, via=via)
        resumed = await state.bank.resume_user(ident.user_id, grant_id)
        resp = JSONResponse(
            {
                "ok": True,
                "grant_id": grant_id,
                "user_id": info.user_id,
                "expires_at": info.expires_at.isoformat(),
                "ui_session": ui_session,
                "resumed": resumed,
                # 执行器本次运行的审计公钥指纹：请记下，事后可用来核对审计没有被整段替换
                "audit_key_id": state.audit.key_id,
            }
        )
        if cookie:
            resp.set_cookie(UI_COOKIE, ui_session, httponly=True, samesite="strict")
        return resp

    # ---- 一键授权（授权码 + PKCE，见 connect） ----

    @app.get(CONNECT_START_PATH)
    async def connect_start(request: Request) -> Response:
        """由确认应用自己打开：登记一次事务，再把浏览器带去澜台的授权页。"""
        if not settings.connect_enabled:
            return _error(404, "CONNECT_DISABLED", "未启用一键授权")
        # 只接受确认应用（同源）或用户自己打开；聊天页与其它网页不能替用户发起
        if request.headers.get("sec-fetch-site", "none") not in ("same-origin", "none"):
            return _error(403, "CONNECT_ORIGIN_INVALID", "请在确认窗口里点“连接澜台”")
        cookie, attempt = state.connects.begin()
        resp = RedirectResponse(authorize_url(settings, attempt), status_code=302)
        resp.set_cookie(
            CONNECT_COOKIE,
            cookie,
            max_age=ATTEMPT_TTL_SECONDS,
            path=COOKIE_PATH,
            httponly=True,
            samesite="strict",
        )
        return resp

    @app.get(CONNECT_CALLBACK_PATH)
    async def connect_callback() -> Response:
        """澜台跳回来的地址：只给出确认应用的页面，由它同源提交授权码。"""
        if not built(STATIC_DIR):
            return HTMLResponse(NOT_BUILT_PAGE, status_code=503)
        return FileResponse(STATIC_DIR / "index.html")

    @app.post("/ui/authorize/complete")
    async def connect_complete(request: Request) -> JSONResponse:
        secret = settings.lantai_client_secret
        if not settings.connect_enabled or secret is None:
            return _error(404, "CONNECT_DISABLED", "未启用一键授权")
        try:
            body = CompleteBody.model_validate(await request.json())
        except (ValidationError, ValueError):
            return _error(422, "CONNECT_INVALID", "授权回调的内容不完整")
        attempt = state.connects.take(request.cookies.get(CONNECT_COOKIE), body.state)
        if attempt is None:
            # 不是这个浏览器刚发起的：授权码直接丢弃，不向澜台兑换
            state.audit.append("authorize", ok=False, code="CONNECT_STATE_INVALID", via="connect")
            resp = _error(400, "CONNECT_STATE_INVALID", "授权请求已失效，请回到 Aurix 重新连接")
        else:
            resp = await exchange(attempt, body, secret)
        resp.delete_cookie(CONNECT_COOKIE, path=COOKIE_PATH, httponly=True, samesite="strict")
        return resp

    async def exchange(attempt: Attempt, body: CompleteBody, secret: SecretStr) -> JSONResponse:
        try:
            issued = await state.exec_client.exchange_code(
                client_id=CLIENT_ID,
                client_secret=secret,
                redirect_uri=settings.connect_redirect_uri,
                code=body.code,
                verifier=attempt.verifier,
            )
            form = form_from_issued(issued.data)
        except (ExecError, IntakeError) as e:
            state.audit.append("authorize", ok=False, code=e.code, via="connect")
            return _error(400, e.code, "澜台未通过这次授权，请重新连接")
        return await intake(form, via="connect", cookie=body.cookie)

    @app.get("/ui/dialogs")
    async def list_dialogs(request: Request) -> JSONResponse:
        user = ui_user(request)
        if user is None:
            return _error(401, "UI_UNAUTHORIZED", "请先在授权接入页完成授权")
        dialogs: list[Dialog] = [*state.bank.open_dialogs(user), *state.agent.open_dialogs(user)]
        return JSONResponse({"dialogs": [d.model_dump(mode="json") for d in dialogs]})

    @app.get("/ui/dialogs/{cid}")
    async def get_dialog(cid: str, request: Request) -> JSONResponse:
        user = ui_user(request)
        if user is None:
            return _error(401, "UI_UNAUTHORIZED", "请先在授权接入页完成授权")
        d = (
            state.agent.dialog(cid, user)
            if cid.startswith("acf_")
            else state.bank.dialog(cid, user)
        )
        if d is None:
            return _error(404, "DIALOG_NOT_FOUND", "确认框不存在")
        return JSONResponse(d.model_dump(mode="json"))

    @app.post("/ui/dialogs/{cid}/action")
    async def dialog_action(cid: str, request: Request) -> JSONResponse:
        user = ui_user(request)
        if user is None:
            return _error(401, "UI_UNAUTHORIZED", "请先在授权接入页完成授权")
        try:
            body = ActionBody.model_validate(await request.json())
        except (ValidationError, ValueError):
            return _error(422, "ACTION_INVALID", "操作格式不正确")
        try:
            if cid.startswith("acf_"):
                d = await state.agent.act(cid, user, body.nonce, body.action)
            else:
                d = await state.bank.act(cid, user, body.nonce, body.action, body.otp)
        except DialogActionError as e:
            return _error(e.http_status, e.code, e.message)
        await state.bank.drain()
        return JSONResponse(d.model_dump(mode="json"))

    mount_static(app, UI_APP_PATH, STATIC_DIR)
    return app


async def _sweeper(state: ExecutorState, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await state.bank.sweep()
            state.agent.sweep()
        except Exception:  # 定时器不能因单次异常停掉
            log.exception("确认到期检查失败")


async def _bank_prober(state: ExecutorState, interval: float) -> None:
    """授权探活循环：定期向澜台核对执行器令牌（`ExecutorState.probe_bank`）。

    与 `_sweeper` 分开：到期检查每秒一次，问澜台没必要这么勤——这是要一直打在银行上的请求。
    """
    while True:
        await asyncio.sleep(interval)
        try:
            await state.probe_bank()
        except Exception:  # 定时器不能因单次异常停掉
            log.exception("授权探活失败")

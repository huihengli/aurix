"""S9 前端的服务端约束（`docs/前端设计.md` §3、§9.2）：

- 两个服务的安全响应头（防嵌入、CSP、禁缓存）；确认应用只能被聊天页那一个源当弹窗嵌入；
- 主机名分离：确认 UI 只在 EXECUTOR_UI_HOST 下提供，聊天页只在 CHAT_HOST 下提供；
- 执行器根地址重定向到确认应用（并把弹窗布局参数透传过去），`GET /ui/session` 探测授权且
  不回显任何凭据；UI 会话也能只用请求头出示（弹窗嵌入时没有 Cookie 可带）；
- 运行时 `GET /status`；
- 前端源码规则：聊天页不出现确认页路径与令牌前缀，不用 innerHTML / eval，两个应用互不导入。
"""

from __future__ import annotations

import pathlib
import re

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from aurix_agent.runtime.app import create_app as create_runtime
from aurix_agent.runtime.credentials import AgentIdentity
from aurix_common.config import ExecutorSettings, RuntimeSettings
from aurix_executor.app import UI_HEADER
from aurix_executor.app import create_app as create_executor
from executor_harness import harness
from fake_lantai import AGENT_TOKEN, EXECUTOR_TOKEN, GRANT_ID, USER_ID

ROOT = pathlib.Path(__file__).resolve().parents[1]
WEB = ROOT / "web"


def _executor() -> TestClient:
    return TestClient(
        create_executor(
            ExecutorSettings(  # type: ignore[call-arg]
                _env_file=None, executor_allowed_hosts=["127.0.0.1", "localhost"]
            ),
            sweep_interval=None,
        ),
        base_url="http://127.0.0.1:8200",
    )


def _runtime() -> TestClient:
    return TestClient(
        create_runtime(
            RuntimeSettings(  # type: ignore[call-arg]
                _env_file=None, runtime_allowed_hosts=["127.0.0.1", "localhost"]
            ),
            event_poll_seconds=None,
        ),
        base_url="http://localhost:8100",
        client=("127.0.0.1", 50000),  # 对话与状态接口只接受本机连接
    )


# ---------------- 执行器 ----------------


def test_executor_root_redirects_to_confirm_app() -> None:
    with _executor() as c:
        r = c.get("/", follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == "/ui/app/"
        r = c.get("/ui/authorize", follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"].startswith("/ui/app/")


def test_executor_root_passes_embed_layout_to_confirm_app() -> None:
    """聊天页把确认应用当弹窗嵌入：布局参数从根地址透传，认不出的值一律丢掉。"""
    with _executor() as c:
        for view in ("dialog", "authorize"):
            r = c.get(f"/?embed={view}", follow_redirects=False)
            assert r.status_code == 307, view
            assert r.headers["location"] == f"/ui/app/?embed={view}", view
        r = c.get("/?embed=evil", follow_redirects=False)
        assert r.headers["location"] == "/ui/app/"


def test_executor_responses_cannot_be_framed_or_cached() -> None:
    """接口与独立页照旧谁都嵌不进：只有确认应用的文档对聊天页开放嵌入。"""
    with _executor() as c:
        for path in ("/", "/ui/session", "/ui/dialogs", "/healthz"):
            r = c.get(path, follow_redirects=False)
            assert r.headers["x-frame-options"] == "DENY", path
            assert "frame-ancestors 'none'" in r.headers["content-security-policy"], path
            assert "connect-src 'self'" in r.headers["content-security-policy"], path
            assert r.headers["cache-control"] == "no-store", path


def test_confirm_app_is_framable_only_by_the_chat_page() -> None:
    """确认应用那份文档：去掉 X-Frame-Options，改由 frame-ancestors 精确白名单限制父页。"""
    with _executor() as c:
        r = c.get("/ui/app/", follow_redirects=False)
        assert r.status_code in (200, 503)  # 前端尚未构建时是 503 提示页
        assert "x-frame-options" not in r.headers
        csp = r.headers["content-security-policy"]
        assert "frame-ancestors http://localhost:8100 http://127.0.0.1:8100" in csp
        # 白名单只有聊天页那几个精确源，不是通配
        assert "*" not in csp.split("frame-ancestors", 1)[1]
        assert "connect-src 'self'" in csp
        assert r.headers["cache-control"] == "no-store"


def test_frame_ancestors_follow_the_chat_address() -> None:
    """父页白名单跟着 CHAT_HOST / RUNTIME_PORT 推，改端口不会出现"能开页面、嵌不进来"的错配。"""
    derived = ExecutorSettings(_env_file=None)  # type: ignore[call-arg]
    assert derived.frame_ancestors == ["http://localhost:8100", "http://127.0.0.1:8100"]
    moved = ExecutorSettings(_env_file=None, runtime_port=8123, chat_host="chat.local")  # type: ignore[call-arg]
    assert moved.frame_ancestors == ["http://chat.local:8123", "http://127.0.0.1:8123"]


def test_frame_ancestors_must_be_exact_origins() -> None:
    """父页白名单只收精确源：通配、带路径、带协议前缀的写法一概拒绝。"""
    for bad in ("*", "http://localhost:8100/", "localhost:8100", "https://*.example.com"):
        with pytest.raises(ValidationError):
            ExecutorSettings(_env_file=None, executor_frame_ancestors=[bad])  # type: ignore[call-arg]
    ok = ExecutorSettings(  # type: ignore[call-arg]
        _env_file=None, executor_frame_ancestors=["http://localhost:8100", "http://127.0.0.1:8100"]
    )
    assert ok.frame_ancestors == ["http://localhost:8100", "http://127.0.0.1:8100"]


def test_ui_channel_only_on_ui_host() -> None:
    """用聊天页的主机名访问 UI 通道：页面重定向到 127.0.0.1，接口直接拒绝。"""
    with _executor() as c:
        r = c.get("http://localhost:8200/ui/app/", follow_redirects=False)
        assert r.status_code == 307
        assert r.headers["location"].startswith("http://127.0.0.1:8200/ui/app/")
        r = c.get("http://localhost:8200/ui/dialogs")
        assert r.status_code == 421 and r.json()["code"] == "UI_HOST_INVALID"
        r = c.post("http://localhost:8200/ui/authorize", json={})
        assert r.status_code == 421
        # 运行时通道不受影响（运行时用 127.0.0.1 调用；这里只验证不是 421）
        assert c.get("http://localhost:8200/healthz").status_code == 200


def test_ui_host_default_differs_from_chat_host() -> None:
    """两个页面的主机名不同，才既跨源又跨站（同站不等于同源，Cookie 不区分端口）。"""
    ex = ExecutorSettings(_env_file=None)  # type: ignore[call-arg]
    rt = RuntimeSettings(_env_file=None)  # type: ignore[call-arg]
    assert ex.executor_ui_host != rt.chat_host


async def test_ui_session_probe_reveals_no_credentials() -> None:
    async with harness(authorize=False) as h:
        r = await h.executor_http.get("/ui/session")
        assert r.json() == {"authorized": False}
        await h.authorize()
        r = await h.user.get("/ui/session")
        body = r.json()
        assert body["authorized"] is True and body["grant_id"] == GRANT_ID
        assert body["audit_key_id"] == h.executor.audit.key_id
        text = r.text
        for secret in (AGENT_TOKEN, EXECUTOR_TOKEN, h.ui_session, "rk_"):
            assert secret not in text
        # 没有 UI 会话的客户端仍是未授权
        assert (await h.executor_http.get("/ui/session")).json() == {"authorized": False}


async def test_authorize_sets_strict_httponly_cookie() -> None:
    async with harness(authorize=False) as h:
        r = await h.user.post(
            "/ui/authorize",
            json={
                "grant_id": GRANT_ID,
                "agent_token": AGENT_TOKEN,
                "executor_token": EXECUTOR_TOKEN,
            },
        )
        cookie = r.headers["set-cookie"].lower()
        assert "aurix_ui=" in cookie and "httponly" in cookie and "samesite=strict" in cookie


async def test_ui_session_can_be_shown_as_header_without_cookie() -> None:
    """弹窗嵌入时浏览器带不上 SameSite=Strict 的 Cookie：同一枚 UI 会话放进请求头，执行器照认。"""
    async with harness(authorize=False) as h:
        body = await h.authorize()
        h.executor_http.headers[UI_HEADER] = body["ui_session"]
        r = await h.executor_http.get("/ui/session")
        assert r.json()["authorized"] is True
        assert (await h.executor_http.get("/ui/dialogs")).status_code == 200
        # 换一枚不存在的会话仍然被拒
        h.executor_http.headers[UI_HEADER] = "ui_not-a-real-session"
        assert (await h.executor_http.get("/ui/dialogs")).status_code == 401


# ---------------- 运行时 ----------------


def test_chat_page_only_on_chat_host() -> None:
    with _runtime() as c:
        r = c.get("http://127.0.0.1:8100/", follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == "http://localhost:8100/"
        # 接口不重定向：执行器与命令行用 127.0.0.1 调用
        assert c.get("http://127.0.0.1:8100/healthz").status_code == 200
        assert c.get("http://127.0.0.1:8100/status").status_code == 200


def test_runtime_page_headers() -> None:
    with _runtime() as c:
        r = c.get("/", follow_redirects=False)
        assert r.headers["x-frame-options"] == "DENY"
        csp = r.headers["content-security-policy"]
        # 只能把执行器那一个源放进 iframe（确认弹窗）；脚本仍然只连运行时
        assert "frame-src http://127.0.0.1:8200" in csp and "connect-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "script-src 'self'" in csp and "unsafe-eval" not in csp
        # 改完前端刷新就能看到（no-cache：每次都向服务端确认）
        assert r.headers["cache-control"] == "no-cache"


def test_status_without_authorization() -> None:
    with _runtime() as c:
        body = c.get("/status").json()
        assert body["authorized"] is False and body["expires_at"] is None
        assert re.match(r"^\d{4}-\d{2}-\d{2}T", body["bank_time"])
        # 没配 REF_VAULT_KEY：告诉聊天页本次用的是临时加密密钥，重启后历史读不出来
        assert body["vault_key_ephemeral"] is True


async def test_status_after_authorization() -> None:
    async with harness() as h:
        cred = h.credentials.current()
        assert cred is not None
        app = create_runtime(
            RuntimeSettings(_env_file=None, runtime_allowed_hosts=["runtime"]),  # type: ignore[call-arg]
            clock=h.clock,
            event_poll_seconds=None,
        )

        async def ok(_: SecretStr) -> AgentIdentity:
            return AgentIdentity(
                USER_ID, ("read", "prepare", "protect"), cred.expires_at, GRANT_ID, cred.issued_at
            )

        await app.state.credentials.accept(
            AGENT_TOKEN, GRANT_ID, cred.executor_key.get_secret_value(), ok
        )
        async with httpx.AsyncClient(
            base_url="http://runtime",
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50003)),
        ) as rt:
            r = await rt.get("/status")
        body = r.json()
        assert body["authorized"] is True and body["grant_id"] == GRANT_ID
        assert body["expires_at"] == cred.expires_at.isoformat()
        assert AGENT_TOKEN not in r.text and "rk_" not in r.text


# ---------------- 前端源码规则（§9.2） ----------------


def _code(path: pathlib.Path) -> str:
    """去掉注释的源码：注释里会写明地址或"不用 innerHTML"之类的说明。"""
    comments = r"(?<![:\w])//.*|/\*[\s\S]*?\*/|<!--[\s\S]*?-->"
    return re.sub(comments, "", path.read_text(encoding="utf-8"))


def _sources(app: str) -> list[pathlib.Path]:
    base = WEB / app
    return [
        p
        for p in base.rglob("*")
        if p.suffix in {".ts", ".tsx", ".html", ".css"} and "node_modules" not in p.parts
    ]


def test_web_sources_exist() -> None:
    assert _sources("chat") and _sources("confirm") and _sources("shared")


def test_chat_never_references_confirm_channel_or_tokens() -> None:
    for path in _sources("chat"):
        text = path.read_text(encoding="utf-8")
        # 令牌前缀与确认页路径连注释里也不许出现
        for banned in ("/ui/", "/admin/", "/api/", "lt_a_", "lt_x_", "aurix_ui", "x-aurix-ui"):
            assert banned not in text.lower(), f"{path.name} 引用了 {banned}"
        # 网络目标只有运行时（同源相对路径）：代码里不写任何绝对地址
        code = _code(path)
        assert "http://" not in code and "https://" not in code, path.name


def test_confirm_only_talks_to_executor() -> None:
    for path in _sources("confirm"):
        code = _code(path)
        assert "http://" not in code and "https://" not in code, path.name
        for banned in ("/chat", "/outbox", "/audit/", "/api/"):
            assert f'"{banned}' not in code, f"{path.name} 引用了 {banned}"


def test_web_sources_never_inject_html_or_eval() -> None:
    for app in ("chat", "confirm", "shared"):
        for path in _sources(app):
            code = _code(path)
            for banned in ("dangerouslySetInnerHTML", "innerHTML", "eval(", "new Function"):
                assert banned not in code, f"{path.name} 使用了 {banned}"


def test_web_apps_do_not_import_each_other() -> None:
    imp = re.compile(r"""from\s+["']([^"']+)["']|import\(\s*["']([^"']+)["']""")
    for app, other in (("chat", "confirm"), ("confirm", "chat")):
        for path in _sources(app):
            for m in imp.finditer(path.read_text(encoding="utf-8")):
                target = m.group(1) or m.group(2)
                assert other not in target, f"{path.name} 导入了 {target}"
    for path in _sources("shared"):
        text = path.read_text(encoding="utf-8")
        assert "fetch(" not in text and "EventSource" not in text, path.name
        for m in imp.finditer(text):
            target = m.group(1) or m.group(2)
            assert "chat" not in target and "confirm" not in target, path.name


def test_built_chat_bundle_has_no_confirm_paths_or_tokens() -> None:
    """构建产物（若已构建）同样不含确认页路径与令牌前缀。"""
    assets = ROOT / "src" / "aurix_agent" / "runtime" / "static" / "assets"
    for path in assets.glob("*.js") if assets.is_dir() else []:
        text = path.read_text(encoding="utf-8")
        for banned in ("/ui/", "/admin/", "lt_a_", "lt_x_", "aurix_ui"):
            assert banned not in text, f"{path.name} 含 {banned}"

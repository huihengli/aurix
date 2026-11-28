"""前端静态页的托管与安全响应头（运行时与执行器共用，`docs/前端设计.md` §3.2）。

聊天页与确认页分属两个服务、两个主机名（`localhost` / `127.0.0.1`），既跨源也跨站：
聊天页里的脚本读不到确认页，`SameSite=Strict` 的 UI 会话 Cookie 也不会随它的请求发出。

确认框以弹窗形式嵌进聊天页（iframe），但只允许被聊天页那一个源嵌入：`frame-ancestors`
是精确白名单，其他源（包括任何第三方页面）依然嵌不进来。除被嵌入的那份文档以外，其余响应
仍是 `X-Frame-Options: DENY` + `frame-ancestors 'none'`——按路径分政策，不是全局放开。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

# 两个应用都把依赖本地打包：不引 CDN、外部字体与统计脚本；只连自己的服务（connect-src
# 'self'）。style-src 放行 'unsafe-inline'：DAG 组件与动效库会写元素的 style；脚本仍只允许
# 同源文件，不放行 unsafe-eval
_BASE_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'none'"
)


def origin_of(url: str) -> str:
    """把配置里的地址收成 `scheme://host[:port]`：CSP 的源只认协议、主机、端口，不认路径。"""
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        raise ValueError("地址缺少 scheme 或主机")
    return f"{parts.scheme}://{parts.netloc}"


def chat_csp(executor_origin: str) -> str:
    """聊天页的 CSP：只允许把执行器那一个源放进 iframe；脚本仍只连运行时（同源）。"""
    return f"{_BASE_CSP}; connect-src 'self'; frame-src {executor_origin}; frame-ancestors 'none'"


def confirm_csp(frame_ancestors: Iterable[str]) -> str:
    """确认应用的 CSP：`connect-src 'self'`（只连执行器）；`frame-ancestors` 是精确白名单。"""
    ancestors = " ".join(frame_ancestors) or "'none'"
    return f"{_BASE_CSP}; connect-src 'self'; frame-src 'none'; frame-ancestors {ancestors}"


@dataclass(frozen=True)
class PagePolicy:
    """一组响应的安全响应头。

    `frame_options=None` 表示不发 `X-Frame-Options`：只有被聊天页嵌入的那份确认文档这样，
    它靠 CSP 的 `frame-ancestors` 白名单限制父页，比 `DENY` 更精确。
    """

    csp: str
    frame_options: str | None = "DENY"
    corp: str = "same-origin"
    # 一键授权的弹窗要能把结果交回打开它的确认应用（同源 postMessage），这几页需放宽；
    # 其余页面保持 same-origin
    coop: str = "same-origin"


NOT_BUILT_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>前端未构建</title><body style="font-family:system-ui;margin:40px">
<p>前端尚未构建。请在仓库根目录运行 <code>scripts/build_web.ps1</code>。</p></body></html>"""


def install_security_headers(
    app: FastAPI,
    policy: PagePolicy,
    *,
    no_store: bool,
    cache_control: str | None = None,
    overrides: Mapping[str, PagePolicy] | None = None,
) -> None:
    """加上安全响应头。`overrides` 是"路径前缀 → 政策"，按最长前缀匹配，其余用 `policy`。

    `cache_control` 用于"不该被缓存但也不必 no-store"的场景：聊天页给 `no-cache`，
    这样每次刷新都会向服务端确认一次，改完前端不会还看到上一版。
    """
    by_prefix = sorted((overrides or {}).items(), key=lambda kv: -len(kv[0]))

    @app.middleware("http")
    async def headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        resp = await call_next(request)
        path = request.url.path
        chosen = policy
        for prefix, candidate in by_prefix:
            if path.startswith(prefix):
                chosen = candidate
                break
        resp.headers["Content-Security-Policy"] = chosen.csp
        if chosen.frame_options is not None:
            resp.headers["X-Frame-Options"] = chosen.frame_options
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cross-Origin-Opener-Policy"] = chosen.coop
        resp.headers["Cross-Origin-Resource-Policy"] = chosen.corp
        if no_store:
            resp.headers["Cache-Control"] = "no-store"
        elif cache_control:
            resp.headers.setdefault("Cache-Control", cache_control)
        return resp


def built(directory: Path) -> bool:
    return (directory / "index.html").is_file()


def mount_static(app: FastAPI, path: str, directory: Path) -> None:
    """挂上构建产物；没有构建时给一页固定提示，不报错。"""
    if built(directory):
        app.mount(path, StaticFiles(directory=directory, html=True), name="web")
        return

    async def not_built() -> HTMLResponse:
        return HTMLResponse(NOT_BUILT_PAGE, status_code=503)

    app.add_api_route(path.rstrip("/") + "/", not_built, methods=["GET"])

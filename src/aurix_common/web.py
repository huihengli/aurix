"""前端静态页的托管与安全响应头（运行时与执行器共用，`docs/前端设计.md` §3.2）。

聊天页与确认页分属两个服务、两个主机名（`localhost` / `127.0.0.1`），既跨源也跨站：
聊天页里的脚本读不到确认页，`SameSite=Strict` 的 UI 会话 Cookie 也不会随它的请求发出。
这里只负责把构建好的静态文件挂上去，并给所有响应加上防嵌入、禁嗅探、CSP 等响应头。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

# 两个应用都把依赖本地打包：不引 CDN、外部字体与统计脚本；各自只连自己的服务（connect-src
# 'self'），聊天页因此连不到执行器。style-src 放行 'unsafe-inline'：DAG 组件与动效库会写元素的
# style；脚本仍只允许同源文件
PAGE_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'none'; frame-src 'none'; frame-ancestors 'none'"
)

NOT_BUILT_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>前端未构建</title><body style="font-family:system-ui;margin:40px">
<p>前端尚未构建。请在仓库根目录运行 <code>scripts/build_web.ps1</code>。</p></body></html>"""


def install_security_headers(app: FastAPI, csp: str, *, no_store: bool) -> None:
    @app.middleware("http")
    async def headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        resp = await call_next(request)
        resp.headers["Content-Security-Policy"] = csp
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        if no_store:
            resp.headers["Cache-Control"] = "no-store"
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

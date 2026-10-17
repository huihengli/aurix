"""本机服务的 HTTP 入口防护（运行时与执行器共用）。

只绑定 127.0.0.1 并不等于"只有自己人能访问"：
- **Host 白名单**：拒绝 Host 不是本机名的请求，挡住 DNS rebinding（恶意网页把自己的域名
  解析到 127.0.0.1，浏览器就会把它当同源）；
- **写请求只收 `application/json`**：`text/plain` 等"简单请求"跨站发送时浏览器不做 CORS
  预检，要求 JSON 就迫使跨站请求先预检，而这两个服务都不开 CORS，预检必然失败。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def install_local_guards(app: FastAPI, allowed_hosts: Sequence[str]) -> None:
    @app.middleware("http")
    async def require_json(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method in _WRITE_METHODS:
            media = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if media != "application/json":
                return JSONResponse(
                    {
                        "ok": False,
                        "code": "CONTENT_TYPE_INVALID",
                        "message": "只接受 application/json",
                    },
                    status_code=415,
                )
        return await call_next(request)

    # 最后添加的中间件最先执行：Host 检查在最外层
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))

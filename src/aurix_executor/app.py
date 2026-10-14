"""确认执行器 HTTP 服务。S0 只提供健康检查。"""

from __future__ import annotations

from fastapi import FastAPI

from aurix_common.config import ExecutorSettings


def create_app(settings: ExecutorSettings | None = None) -> FastAPI:
    settings = settings or ExecutorSettings()
    app = FastAPI(
        title="Aurix Confirmation Executor", docs_url=None, redoc_url=None, openapi_url=None
    )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "executor", "env": settings.app_env.value}

    return app

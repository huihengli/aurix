"""Agent 运行时 HTTP 服务。S0 只提供健康检查。"""

from __future__ import annotations

from fastapi import FastAPI

from aurix_common.config import RuntimeSettings


def create_app(settings: RuntimeSettings | None = None) -> FastAPI:
    settings = settings or RuntimeSettings()
    app = FastAPI(title="Aurix Agent Runtime", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "runtime", "env": settings.app_env.value}

    return app

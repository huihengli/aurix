"""配置加载。

运行时与执行器各有一个 Settings 子类，均从环境变量 / `.env` 读取。
"""

from __future__ import annotations

import re
from datetime import timedelta, timezone
from enum import StrEnum

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_TZ_OFFSET = re.compile(r"^([+-])(\d{2}):(\d{2})$")


class AppEnv(StrEnum):
    DEV = "dev"
    TEST = "test"
    PROD = "prod"


class CommonSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: AppEnv = AppEnv.DEV
    log_level: str = "INFO"
    bank_base_url: str = "http://localhost:8001"
    # 仅在首次同步银行时钟（GET /api/v1/clock）之前使用；之后以银行返回的偏移为准
    bank_tz_offset: str = "+01:00"

    @field_validator("bank_tz_offset")
    @classmethod
    def _check_tz(cls, v: str) -> str:
        if not _TZ_OFFSET.match(v):
            raise ValueError("BANK_TZ_OFFSET 格式应为 ±HH:MM")
        return v

    @property
    def bank_tz(self) -> timezone:
        m = _TZ_OFFSET.match(self.bank_tz_offset)
        if m is None:  # 已由校验器保证，不会发生
            raise ValueError(self.bank_tz_offset)
        sign = 1 if m.group(1) == "+" else -1
        return timezone(sign * timedelta(hours=int(m.group(2)), minutes=int(m.group(3))))


class RuntimeSettings(CommonSettings):
    runtime_host: str = "127.0.0.1"
    runtime_port: int = 8100
    executor_url: str = "http://127.0.0.1:8200"

    # 大模型（OpenAI 兼容的 Chat Completions 接口）。只属于运行时，执行器没有这些配置
    llm_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None
    llm_timeout_seconds: float = 60.0
    # 模型 / 服务商不支持工具的 strict 字段时设为 false
    llm_strict_tools: bool = True


class ExecutorSettings(CommonSettings):
    executor_host: str = "127.0.0.1"
    executor_port: int = 8200

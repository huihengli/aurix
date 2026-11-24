"""配置加载。

运行时与执行器各有一个 Settings 子类，均从环境变量 / `.env` 读取。
"""

from __future__ import annotations

import base64
import binascii
import re
from datetime import timedelta, timezone
from enum import StrEnum

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_TZ_OFFSET = re.compile(r"^([+-])(\d{2}):(\d{2})$")
AGENT_TOKEN_PREFIX = "lt_a_"  # noqa: S105 澜台 Agent 令牌前缀，不是密钥
EXECUTOR_TOKEN_PREFIX = "lt_x_"  # noqa: S105 澜台执行器令牌前缀，不是密钥


class AppEnv(StrEnum):
    DEV = "dev"
    TEST = "test"
    PROD = "prod"


class CommonSettings(BaseSettings):
    # 校验失败时不在错误信息里回显输入值（令牌、密钥填错时不能被打进日志）
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    app_env: AppEnv = AppEnv.DEV
    log_level: str = "INFO"
    bank_base_url: str = "http://localhost:8001"
    # 仅在首次同步银行时钟（GET /api/v1/clock）之前使用；之后以银行返回的偏移为准
    bank_tz_offset: str = "+01:00"

    # 执行器 → 运行时内部链路（转交 Agent 令牌）的签名密钥，两个进程配置同一个值。
    # 只用于这条链路，签不出任何确认或放行凭证。未配置时授权接入不可用
    internal_link_key: SecretStr | None = None

    @field_validator("internal_link_key")
    @classmethod
    def _check_link_key(cls, v: SecretStr | None) -> SecretStr | None:
        if v is None or not v.get_secret_value().strip():
            return None
        key = v.get_secret_value().strip()
        if len(key) < 32:
            raise ValueError("INTERNAL_LINK_KEY 至少 32 个字符")
        return SecretStr(key)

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
    # 只接受这些 Host（挡 DNS rebinding）
    runtime_allowed_hosts: list[str] = ["127.0.0.1", "localhost"]
    # 聊天页只在这个主机名下提供（与确认页的主机名不同，两者才既跨源又跨站，
    # 见 docs/前端设计.md §3.2）；用别的主机名打开页面时重定向过来
    chat_host: str = "localhost"
    executor_url: str = "http://127.0.0.1:8200"
    # 执行器探活间隔（秒）：内存里的令牌不会因为执行器退出而失效，`/status` 靠探活报出
    # "确认链路还通不通"。设为 0 关闭探活（测试用）
    executor_probe_seconds: float = 3.0
    # 授权探活间隔（秒）：用 Agent 令牌定期调澜台 GET /api/v1/me，核对这次授权还在不在。
    # 用户在澜台撤销授权后内存里的令牌不会消失，不探活界面就会一直显示"已授权"。
    # 设为 0 关闭探活（测试用）。别调得太小：这是要一直打在澜台上的只读请求
    auth_probe_seconds: float = 30.0

    # 澜台 /api/v1 客户端
    # Agent 令牌（lt_a_ 前缀）：开发期由用户在澜台"助手授权"页签发后手动填入 .env。
    # 只接受 Agent 令牌，执行器令牌（lt_x_）不得出现在运行时配置里
    lantai_agent_token: SecretStr | None = None
    bank_timeout_seconds: float = 10.0
    # RATE_LIMITED 建议等待不超过这个秒数时自动退避重试一次，否则直接告知用户
    bank_rate_limit_max_wait_seconds: float = 5.0

    # 大模型（OpenAI 兼容的 Chat Completions 接口）。只属于运行时，执行器没有这些配置
    llm_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None
    llm_timeout_seconds: float = 60.0
    # 模型 / 服务商不支持工具的 strict 字段时设为 false
    llm_strict_tools: bool = True

    # 辅助模型（便宜模型）：用户消息的注入 / 诈骗分类、回复后校验，只能加严。
    # 三项都配了才启用；不配就只用确定性规则与检查
    guard_llm_base_url: str | None = None
    guard_llm_api_key: SecretStr | None = None
    guard_llm_model: str | None = None
    # 辅助调用要快：超时就当没有结论，不拦也不放
    guard_llm_timeout_seconds: float = 15.0
    guard_llm_strict_tools: bool = True

    # 运行时本地数据目录（Ref Vault 加密存储等 SQLite 文件）
    data_dir: str = "var"
    # Ref Vault 加密密钥（Fernet：32 字节的 urlsafe base64）。不填则每次启动生成临时密钥，
    # 重启后断线恢复不可用（旧记录无法解密，按不存在处理）
    ref_vault_key: SecretStr | None = None

    @field_validator("lantai_agent_token")
    @classmethod
    def _check_agent_token(cls, v: SecretStr | None) -> SecretStr | None:
        if v is None or not v.get_secret_value().strip():
            return None
        token = v.get_secret_value().strip()
        if not token.startswith(AGENT_TOKEN_PREFIX):
            # 错误信息里不回显令牌
            raise ValueError("LANTAI_AGENT_TOKEN 只能填 Agent 令牌（lt_a_ 前缀）")
        return SecretStr(token)

    @field_validator("ref_vault_key")
    @classmethod
    def _check_vault_key(cls, v: SecretStr | None) -> SecretStr | None:
        if v is None or not v.get_secret_value().strip():
            return None
        key = v.get_secret_value().strip()
        try:
            ok = len(base64.urlsafe_b64decode(key.encode("ascii"))) == 32
        except (binascii.Error, UnicodeEncodeError, ValueError):
            ok = False
        if not ok:
            raise ValueError("REF_VAULT_KEY 应为 32 字节的 urlsafe base64（Fernet 密钥）")
        return SecretStr(key)


class ExecutorSettings(CommonSettings):
    """执行器配置。不含任何令牌：执行器令牌只经授权接入交付，只存在于进程内存。"""

    executor_host: str = "127.0.0.1"
    executor_port: int = 8200
    # 只接受这些 Host（挡 DNS rebinding）
    executor_allowed_hosts: list[str] = ["127.0.0.1", "localhost"]
    # 确认 UI（授权接入页、确认窗口与 /ui/* 接口）只在这个主机名下提供：必须与聊天页不同，
    # 否则 UI 会话 Cookie 会随聊天页的请求一起发出
    executor_ui_host: str = "127.0.0.1"
    # 与运行时同名，好让同一份 .env 决定"聊天页在哪"——父页白名单由它们推出来
    chat_host: str = "localhost"
    runtime_port: int = 8100
    # 允许把确认应用嵌进 iframe 的父页源（精确源，必须写 scheme://host[:port]）。
    # 不填就按 CHAT_HOST + RUNTIME_PORT 推出聊天页那两个写法（localhost / 127.0.0.1 同端口）
    executor_frame_ancestors: list[str] | None = None
    # 授权接入后把 Agent 令牌转交给运行时的地址（运行时的内部接口，只接受本机连接）
    runtime_url: str = "http://127.0.0.1:8100"
    # 一键授权：澜台前端的源（浏览器去那里登录并同意）
    bank_ui_url: str = "http://localhost:5172"
    # 一键授权的客户端密钥（澜台只存它的哈希）。只属于执行器；未配置则只能手工粘贴令牌
    lantai_client_secret: SecretStr | None = None
    # /api/exec 请求超时
    exec_timeout_seconds: float = 10.0
    # 执行器向澜台核对执行器令牌的间隔（秒）：用 GET /api/exec/me 确认这次授权还在不在，
    # 澜台判定失效就作废绑定、关掉这次授权下的确认框。设为 0 关闭（测试用）
    bank_probe_seconds: float = 30.0
    # 执行器本地数据目录：确认会话（不含令牌与验证码）、审计链
    executor_data_dir: str = "var/executor"

    @property
    def frame_ancestors(self) -> list[str]:
        """允许框定确认应用的父页源。

        没显式配置时按聊天页的地址推：`CHAT_HOST` + `RUNTIME_PORT` 的两种主机写法。这样改端口
        或改主机名不会出现"聊天页能开、弹窗却嵌不进来"的错配（前端产物里的 iframe 地址是构建时
        写死的，白名单再写死一处就对不上了）。
        """
        if self.executor_frame_ancestors:
            return list(self.executor_frame_ancestors)
        return [
            f"http://{self.chat_host}:{self.runtime_port}",
            f"http://127.0.0.1:{self.runtime_port}",
        ]

    @property
    def connect_enabled(self) -> bool:
        """一键授权可用：有客户端密钥，且换到令牌后能转交给运行时。"""
        return self.lantai_client_secret is not None and self.internal_link_key is not None

    @property
    def connect_redirect_uri(self) -> str:
        """授权回调地址：须与澜台登记的 CONNECT_REDIRECT_URI 完全一致。"""
        return f"http://{self.executor_ui_host}:{self.executor_port}/ui/authorize/callback"

    @field_validator("bank_ui_url")
    @classmethod
    def _check_bank_ui_url(cls, v: str) -> str:
        if not re.match(r"^https?://[A-Za-z0-9.\-]+(:\d{1,5})?$", v):
            raise ValueError("BANK_UI_URL 必须是精确源，例如 http://localhost:5172")
        return v

    @field_validator("lantai_client_secret")
    @classmethod
    def _check_client_secret(cls, v: SecretStr | None) -> SecretStr | None:
        if v is None or not v.get_secret_value().strip():
            return None
        key = v.get_secret_value().strip()
        if len(key) < 32:
            raise ValueError("LANTAI_CLIENT_SECRET 至少 32 个字符")
        return SecretStr(key)

    @field_validator("executor_frame_ancestors")
    @classmethod
    def _check_frame_ancestors(cls, v: list[str] | None) -> list[str] | None:
        """只接受精确源：`*`、路径、`scheme:` 之类会让白名单失去意义的写法一律拒绝。"""
        if v is None:
            return None
        origin = re.compile(r"^https?://[A-Za-z0-9.\-]+(:\d{1,5})?$")
        for item in v:
            if not origin.match(item):
                raise ValueError(
                    "EXECUTOR_FRAME_ANCESTORS 每一项都必须是精确源，例如 http://localhost:8100"
                )
        return v

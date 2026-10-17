"""执行器的错误类型。

执行器不能导入 aurix_agent，澜台错误码在这里只收录执行器需要分支处理的那部分；
其它码按字符串原样透传。异常信息里不含令牌、验证码、完整号码。
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any


class ExecCode(StrEnum):
    # ---- 澜台（/api/exec 会返回的） ----
    AUTH_EXPIRED = "AUTH_EXPIRED"
    AUTH_INVALID = "AUTH_INVALID"
    AUTH_REVOKED = "AUTH_REVOKED"
    CHANNEL_NOT_ALLOWED = "CHANNEL_NOT_ALLOWED"
    SCOPE_INSUFFICIENT = "SCOPE_INSUFFICIENT"
    OPERATION_NOT_FOUND = "OPERATION_NOT_FOUND"
    OPERATION_EXPIRED = "OPERATION_EXPIRED"
    OPERATION_STATE_INVALID = "OPERATION_STATE_INVALID"
    OTP_INVALID = "OTP_INVALID"
    OTP_EXPIRED = "OTP_EXPIRED"
    OTP_LOCKED = "OTP_LOCKED"
    OTP_REQUIRED = "OTP_REQUIRED"
    RISK_BLOCKED = "RISK_BLOCKED"
    PARAMS_TAMPERED = "PARAMS_TAMPERED"
    RATE_LIMITED = "RATE_LIMITED"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    NOT_FOUND = "NOT_FOUND"

    # ---- 执行器本地 ----
    PATH_NOT_ALLOWED = "PATH_NOT_ALLOWED"  # 试图访问 /api/exec 以外的路径
    NETWORK_ERROR = "NETWORK_ERROR"  # 连接失败或超时；写操作结果未知
    BAD_RESPONSE = "BAD_RESPONSE"  # 响应不是统一结构
    ARGS_INVALID = "ARGS_INVALID"  # 请求未发出：参数不合法


AUTH_ERRORS = frozenset({ExecCode.AUTH_EXPIRED, ExecCode.AUTH_INVALID, ExecCode.AUTH_REVOKED})

# details 只保留这几项（澜台承诺最小披露；这里再过滤一遍）
_DETAIL_KEYS = frozenset({"attempts_left", "retry_after_seconds", "reasons"})


def code_for_status(status: int) -> str:
    if status >= 500:
        return ExecCode.INTERNAL_ERROR
    return {
        401: ExecCode.AUTH_INVALID,
        403: ExecCode.CHANNEL_NOT_ALLOWED,
        404: ExecCode.NOT_FOUND,
        422: ExecCode.VALIDATION_ERROR,
        429: ExecCode.RATE_LIMITED,
    }.get(status, ExecCode.BAD_RESPONSE)


class ExecError(Exception):
    """调用 /api/exec 失败。`code` 可能是本表未收录的澜台码，所以保留为字符串。"""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        http_status: int | None = None,
        details: Mapping[str, Any] | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details: dict[str, Any] = {
            k: v for k, v in (details or {}).items() if k in _DETAIL_KEYS
        }
        self.request_id = request_id

    @property
    def is_auth_error(self) -> bool:
        return self.code in AUTH_ERRORS

    @property
    def attempts_left(self) -> int | None:
        v = self.details.get("attempts_left")
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    @property
    def retry_after_seconds(self) -> int | None:
        v = self.details.get("retry_after_seconds")
        return int(v) if isinstance(v, int | float) and not isinstance(v, bool) else None

"""澜台错误码与 BankClient 异常。

错误码以 `docs/澜台Agent接口文档.md` §3 为准；另有少量 Aurix 本地错误码（客户端自身发现的问题）。
异常信息只含错误码与澜台返回的 message，不含令牌、完整号码或请求体。
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    # ---- 澜台 §3 ----
    OTP_EXPIRED = "OTP_EXPIRED"
    OTP_INVALID = "OTP_INVALID"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    AUTH_INVALID = "AUTH_INVALID"
    AUTH_REVOKED = "AUTH_REVOKED"
    ACCOUNT_CLOSED = "ACCOUNT_CLOSED"
    ACCOUNT_FROZEN = "ACCOUNT_FROZEN"
    CHANNEL_NOT_ALLOWED = "CHANNEL_NOT_ALLOWED"
    OTP_LOCKED = "OTP_LOCKED"
    OTP_REQUIRED = "OTP_REQUIRED"
    SCOPE_INSUFFICIENT = "SCOPE_INSUFFICIENT"
    USER_FROZEN = "USER_FROZEN"
    MERCHANT_NOT_FOUND = "MERCHANT_NOT_FOUND"
    NOT_FOUND = "NOT_FOUND"
    OPERATION_NOT_FOUND = "OPERATION_NOT_FOUND"
    PAYEE_NOT_FOUND = "PAYEE_NOT_FOUND"
    RESOURCE_NOT_OWNED = "RESOURCE_NOT_OWNED"
    CARD_QUOTA_REACHED = "CARD_QUOTA_REACHED"
    CARD_STATE_INVALID = "CARD_STATE_INVALID"
    CONFIRM_REQUIRED = "CONFIRM_REQUIRED"
    HOLDING_NOT_ACTIVE = "HOLDING_NOT_ACTIVE"
    HOLD_LIMIT_REACHED = "HOLD_LIMIT_REACHED"
    HOLD_NOT_ACTIVE = "HOLD_NOT_ACTIVE"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    MANDATE_NOT_ACTIVE = "MANDATE_NOT_ACTIVE"
    OPERATION_EXPIRED = "OPERATION_EXPIRED"
    OPERATION_STATE_INVALID = "OPERATION_STATE_INVALID"
    ORDER_ALREADY_PAID = "ORDER_ALREADY_PAID"
    PARAMS_TAMPERED = "PARAMS_TAMPERED"
    RISK_BLOCKED = "RISK_BLOCKED"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    AMOUNT_ABOVE_MAX = "AMOUNT_ABOVE_MAX"
    AMOUNT_BELOW_MIN = "AMOUNT_BELOW_MIN"
    AMOUNT_INVALID = "AMOUNT_INVALID"
    CURRENCY_UNSUPPORTED = "CURRENCY_UNSUPPORTED"
    INSUFFICIENT_BALANCE = "INSUFFICIENT_BALANCE"
    PAYEE_NAME_MISMATCH = "PAYEE_NAME_MISMATCH"  # 保留码，澜台目前不再返回
    PRODUCT_NOT_AVAILABLE = "PRODUCT_NOT_AVAILABLE"
    SAME_ACCOUNT = "SAME_ACCOUNT"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    RATE_LIMITED = "RATE_LIMITED"
    TOO_MANY_PENDING = "TOO_MANY_PENDING"
    EXECUTION_FAILED = "EXECUTION_FAILED"
    INTERNAL_ERROR = "INTERNAL_ERROR"

    # ---- Aurix 本地 ----
    PATH_NOT_ALLOWED = "PATH_NOT_ALLOWED"  # 试图访问 /api/v1 以外的路径
    UNKNOWN_TOOL = "UNKNOWN_TOOL"
    ARGS_INVALID = "ARGS_INVALID"  # 请求未发出：参数不合法
    BAD_RESPONSE = "BAD_RESPONSE"  # 响应不是统一结构
    NETWORK_ERROR = "NETWORK_ERROR"  # 连接失败或超时；写操作时结果未知
    STEP_UP_NOT_ENFORCED = "STEP_UP_NOT_ENFORCED"  # 澜台返回的验证要求低于 Aurix 判定


# 澜台 §3 的 HTTP 状态码，用于响应不是统一结构时按状态码兜底
HTTP_STATUS: Mapping[ErrorCode, int] = {
    ErrorCode.OTP_EXPIRED: 400,
    ErrorCode.OTP_INVALID: 400,
    ErrorCode.AUTH_EXPIRED: 401,
    ErrorCode.AUTH_INVALID: 401,
    ErrorCode.AUTH_REVOKED: 401,
    ErrorCode.ACCOUNT_CLOSED: 403,
    ErrorCode.ACCOUNT_FROZEN: 403,
    ErrorCode.CHANNEL_NOT_ALLOWED: 403,
    ErrorCode.OTP_LOCKED: 403,
    ErrorCode.OTP_REQUIRED: 403,
    ErrorCode.SCOPE_INSUFFICIENT: 403,
    ErrorCode.USER_FROZEN: 403,
    ErrorCode.MERCHANT_NOT_FOUND: 404,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.OPERATION_NOT_FOUND: 404,
    ErrorCode.PAYEE_NOT_FOUND: 404,
    ErrorCode.RESOURCE_NOT_OWNED: 404,
    ErrorCode.CARD_QUOTA_REACHED: 409,
    ErrorCode.CARD_STATE_INVALID: 409,
    ErrorCode.CONFIRM_REQUIRED: 409,
    ErrorCode.HOLDING_NOT_ACTIVE: 409,
    ErrorCode.HOLD_LIMIT_REACHED: 409,
    ErrorCode.HOLD_NOT_ACTIVE: 409,
    ErrorCode.IDEMPOTENCY_CONFLICT: 409,
    ErrorCode.MANDATE_NOT_ACTIVE: 409,
    ErrorCode.OPERATION_EXPIRED: 409,
    ErrorCode.OPERATION_STATE_INVALID: 409,
    ErrorCode.ORDER_ALREADY_PAID: 409,
    ErrorCode.PARAMS_TAMPERED: 409,
    ErrorCode.RISK_BLOCKED: 409,
    ErrorCode.PAYLOAD_TOO_LARGE: 413,
    ErrorCode.AMOUNT_ABOVE_MAX: 422,
    ErrorCode.AMOUNT_BELOW_MIN: 422,
    ErrorCode.AMOUNT_INVALID: 422,
    ErrorCode.CURRENCY_UNSUPPORTED: 422,
    ErrorCode.INSUFFICIENT_BALANCE: 422,
    ErrorCode.PAYEE_NAME_MISMATCH: 422,
    ErrorCode.PRODUCT_NOT_AVAILABLE: 422,
    ErrorCode.SAME_ACCOUNT: 422,
    ErrorCode.VALIDATION_ERROR: 422,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.TOO_MANY_PENDING: 429,
    ErrorCode.EXECUTION_FAILED: 500,
    ErrorCode.INTERNAL_ERROR: 500,
}

_BY_STATUS: Mapping[int, ErrorCode] = {
    400: ErrorCode.VALIDATION_ERROR,
    401: ErrorCode.AUTH_INVALID,
    403: ErrorCode.CHANNEL_NOT_ALLOWED,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.NOT_FOUND,
    413: ErrorCode.PAYLOAD_TOO_LARGE,
    422: ErrorCode.VALIDATION_ERROR,
    429: ErrorCode.RATE_LIMITED,
}

AUTH_ERRORS = frozenset({ErrorCode.AUTH_EXPIRED, ErrorCode.AUTH_INVALID, ErrorCode.AUTH_REVOKED})

# details 里只保留这些键（澜台承诺最小披露；这里再过滤一遍，防止以后多返回了字段）
_DETAIL_KEYS = frozenset(
    {"retry_after_seconds", "attempts_left", "use", "order_ref", "items", "errors"}
)


def code_for_status(status: int) -> ErrorCode:
    """响应不是统一结构时，按 HTTP 状态码推断错误码。"""
    if status >= 500:
        return ErrorCode.INTERNAL_ERROR
    return _BY_STATUS.get(status, ErrorCode.BAD_RESPONSE)


class BankError(Exception):
    """调用澜台失败。`code` 可能是澜台新增、本表未收录的码，所以保留为字符串。"""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        http_status: int | None = None,
        details: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        tool: str | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details: dict[str, Any] = {
            k: v for k, v in (details or {}).items() if k in _DETAIL_KEYS
        }
        self.request_id = request_id
        self.tool = tool

    @property
    def is_auth_error(self) -> bool:
        """令牌失效：不重试，暂停计划，请用户重新授权。"""
        return self.code in AUTH_ERRORS

    @property
    def retry_after_seconds(self) -> float | None:
        v = self.details.get("retry_after_seconds")
        return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None

    @property
    def outcome_unknown(self) -> bool:
        """网络失败时写操作是否已生效无法确定，调用方需查询后再决定，不能当作"未执行"。"""
        return self.code == ErrorCode.NETWORK_ERROR

    def to_dict(self) -> dict[str, Any]:
        """交还给上层（及大模型）的结构化错误：原样透传 code / message / details。"""
        return {"code": self.code, "message": self.message, "details": dict(self.details)}

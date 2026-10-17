"""写回结果的字段白名单过滤。

只写回 verify-otp / confirm / reject 的返回（澜台已按 Agent 视图裁剪），绝不写回 GET 的完整视图。
这里再按白名单过滤一遍：即使澜台以后多返回了字段（比如余额），也不会漏进大模型上下文。
"""

from __future__ import annotations

from typing import Any

from aurix_executor.models import OutcomeError

# 允许出现在写回结果里的键（任意层级）；不在表里的键一律丢弃
_ALLOWED_KEYS = frozenset(
    {
        # 操作视图
        "operation_id",
        "type",
        "status",
        "initiator",
        "summary",
        "risk",
        "expires_at",
        "created_at",
        "result",
        # 风控
        "level",
        "required_action",
        "reasons",
        "code",
        "severity",
        "message",
        # summary（各操作类型）
        "action",
        "from",
        "to",
        "bank",
        "amount",
        "fee",
        "total_debit",
        "memo",
        "card",
        "merchant",
        "order_ref",
        "account",
        "change",
        "product",
        "term_months",
        "annual_rate",
        "expected_interest",
        "maturity_date",
        "principal",
        "interest",
        "interest_loss",
        "total_credit",
        "risk_level",
        "nav",
        "shares",
        "pnl",
        # result（各操作类型）
        "transaction_id",
        "executed_at",
        "holding_id",
        "card_id",
        "card_no_masked",
        "mandate_id",
        "next_debit_date",
        "account_id",
        "id",
        "status_text",
        "controls",
        "online",
        "overseas",
        "atm",
        "limits",
        "single",
        "daily",
        "replaced_by",
        "error",
    }
)

# 无论出现在哪里都必须去掉的余额类字段
_DENY_KEYS = frozenset({"balance_after", "balance", "available", "held", "daily_remaining"})

# 风控原因只保留这三项：agent_hint 是给大模型的"建议"，执行器不负责转述；params 可能含敏感数字
_REASON_KEYS = frozenset({"code", "severity", "message"})


def _filter(value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return None
    if isinstance(value, dict):
        return {
            k: _filter(v, depth + 1)
            for k, v in value.items()
            if isinstance(k, str) and k in _ALLOWED_KEYS and k not in _DENY_KEYS
        }
    if isinstance(value, list):
        return [_filter(v, depth + 1) for v in value[:50]]
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    return None


def filter_reasons(reasons: Any) -> list[dict[str, Any]]:
    if not isinstance(reasons, list):
        return []
    out: list[dict[str, Any]] = []
    for r in reasons[:50]:
        if isinstance(r, dict):
            out.append({k: r[k] for k in _REASON_KEYS if isinstance(r.get(k), str)})
    return out


def filter_result(data: dict[str, Any]) -> dict[str, Any]:
    """verify-otp / confirm / reject 的返回 → 可写回运行时的结果。"""
    out = _filter(data)
    if not isinstance(out, dict):
        return {}
    risk = out.get("risk")
    if isinstance(risk, dict):
        risk["reasons"] = filter_reasons(data.get("risk", {}).get("reasons"))
    return out


def error_of(code: str, message: str = "", details: dict[str, Any] | None = None) -> OutcomeError:
    """写回的错误：details 只留 attempts_left / retry_after_seconds / reasons（已中性化）。"""
    clean: dict[str, Any] = {}
    for key, value in (details or {}).items():
        if key == "reasons":
            clean["reasons"] = filter_reasons(value)
        elif key in ("attempts_left", "retry_after_seconds") and isinstance(value, int | float):
            clean[key] = value
    return OutcomeError(code=code, message=message, details=clean)

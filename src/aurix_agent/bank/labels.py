"""澜台字段到中文展示名的映射（只做展示，不参与任何判断）。"""

from __future__ import annotations

from typing import Any

# 澜台 `list_accounts` 的 `type` 是英文代码（联调所见 demand / savings），面向用户按澜台
# 自己在摘要里的写法叫「活期账户」「储蓄账户」。
_ACCOUNT_KINDS = {
    "demand": "活期账户",
    "current": "活期账户",
    "checking": "活期账户",
    "saving": "储蓄账户",
    "savings": "储蓄账户",
    "fixed": "定期账户",
    "time": "定期账户",
    "term": "定期账户",
}


def account_kind_name(kind: Any) -> str | None:
    """账户类型 → 「活期账户」这类展示名；认不出的英文代码返回 None（不把代码原样给用户看）。

    已经是中文的（「活期」「储蓄账户」）补齐「账户」后原样用。
    """
    if not isinstance(kind, str) or not (k := kind.strip()):
        return None
    if (name := _ACCOUNT_KINDS.get(k.lower())) is not None:
        return name
    if k.isascii():
        return None
    return k if k.endswith("账户") else f"{k}账户"

"""ID 来源校验（`docs/Agent详细设计.md` §1.6）：`acc_001`、`pye_001`、`op_…` 等必须在本会话的
澜台返回里出现过（`bank.registry.IdRegistry`），并且类型与参数相符；大模型自己拼的 ID 一律拒绝。
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from aurix_agent.bank.registry import IdKind, IdRegistry, id_kind

K = IdKind

# 工具参数名 → 允许的 ID 类型。同名参数在不同工具里类型不同（product_id、holding_id）
_COMMON: Mapping[str, tuple[IdKind, ...]] = {
    "account_id": (K.ACCOUNT,),
    "from_account_id": (K.ACCOUNT,),
    "payee_id": (K.PAYEE,),
    "card_id": (K.CARD,),
    "op_id": (K.OPERATION,),
    "mandate_id": (K.MANDATE,),
    "merchant_id": (K.MERCHANT,),
}
ID_ARGS: Mapping[str, Mapping[str, tuple[IdKind, ...]]] = {
    "prepare_deposit": {**_COMMON, "product_id": (K.DEPOSIT_PRODUCT,)},
    "prepare_early_withdraw": {**_COMMON, "holding_id": (K.DEPOSIT_HOLDING,)},
    "prepare_wealth_subscribe": {**_COMMON, "product_id": (K.WEALTH_PRODUCT,)},
    "prepare_wealth_redeem": {**_COMMON, "holding_id": (K.WEALTH_HOLDING,)},
}


def id_args_for(tool: str) -> Mapping[str, tuple[IdKind, ...]]:
    return ID_ARGS.get(tool, _COMMON)


class IdErrorCode(StrEnum):
    ID_MALFORMED = "ID_MALFORMED"
    ID_KIND_MISMATCH = "ID_KIND_MISMATCH"
    ID_UNSEEN = "ID_UNSEEN"


class IdProvenanceError(Exception):
    def __init__(self, code: IdErrorCode, message: str) -> None:
        self.code = code
        super().__init__(message)


def check_id(value: object, allowed: tuple[IdKind, ...], registry: IdRegistry) -> IdKind:
    if not isinstance(value, str):
        raise IdProvenanceError(IdErrorCode.ID_MALFORMED, "ID 必须是字符串")
    kind = id_kind(value)
    if kind is None:
        raise IdProvenanceError(IdErrorCode.ID_MALFORMED, "不是澜台 ID 的格式")
    if kind not in allowed:
        raise IdProvenanceError(IdErrorCode.ID_KIND_MISMATCH, "ID 类型与参数不符")
    if not registry.seen(value, kind):
        raise IdProvenanceError(
            IdErrorCode.ID_UNSEEN, "ID 必须来自本会话的工具返回，请先调用查询工具获取"
        )
    return kind

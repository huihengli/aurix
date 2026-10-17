"""根据已校验、已解析引用的节点参数生成 P7 期望值。

只用确定性来源：工具元数据里的操作类型、规范化后的金额、调用前由代码换回的原始号码的尾号、
来源校验通过的户名。大模型的自由文本不进这里。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aurix_agent.bank import BANK_TOOLS, BankError, Category, ErrorCode, format_money
from aurix_agent.confirm_client.models import Expected

# 这些操作的 summary 里有 amount，必须与请求一致
_AMOUNT_TYPES = frozenset({"transfer", "merchant_payment", "deposit_create", "wealth_subscribe"})


def _tail(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    digits = "".join(c for c in value if c.isdigit())
    return digits[-4:] if len(digits) >= 4 else None


def build_expected(
    tool: str,
    args: Mapping[str, Any],
    *,
    payee_tail: str | None = None,
    payee_name: str | None = None,
    card_tail: str | None = None,
    account_tail: str | None = None,
    merchant_name: str | None = None,
    product_name: str | None = None,
) -> Expected:
    """`args` 是即将发给澜台的参数（号码已从引用换回原值）。

    收款人用 `payee_id` 时，尾号与户名取自 `list_payees` 的返回，由调用方传入。
    """
    spec = BANK_TOOLS.get(tool)
    if spec is None or spec.category is not Category.PREPARE or spec.op_type is None:
        raise BankError(ErrorCode.UNKNOWN_TOOL, f"{tool} 不是 prepare 接口", tool=tool)
    op_type = spec.op_type
    amount = format_money(args["amount"], "amount") if op_type in _AMOUNT_TYPES else None
    if op_type == "transfer":
        payee_tail = payee_tail or _tail(args.get("payee_account_no"))
        payee_name = payee_name or args.get("payee_name")
    order_ref = args.get("order_ref") if op_type == "merchant_payment" else None
    return Expected(
        op_type=op_type,
        amount=amount,
        payee_tail=payee_tail,
        payee_name=payee_name,
        card_tail=card_tail,
        account_tail=account_tail,
        merchant_name=merchant_name,
        product_name=product_name,
        order_ref=order_ref if isinstance(order_ref, str) else None,
    )

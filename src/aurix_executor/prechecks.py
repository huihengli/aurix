"""预检 P1–P9 中依赖完整视图的纯函数部分（确认执行器设计 §5.1）。

P2/P3（同一操作已有框 / 已有结论）与 P4（熔断）依赖执行器状态，在 `workflow` 里做；
P5（GET 成功）是网络调用。这里只放能单测的确定性判断，任何一项不通过都不弹框。

P1 由两处共同保证：运行时只为自己 prepare 并登记在待处理操作表里的操作发确认请求；
执行器拿到完整视图后再要求 `initiator == "agent"`——用户在银行界面自己建的单、
别的渠道建的单，即使运行时被注入、送来了它的 operation_id，也不会弹框。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from aurix_executor.models import (
    ConfirmationRequest,
    ExecOperation,
    OperationStatus,
    OutcomeStatus,
    RequiredMin,
    normalize_money,
)

MIN_REMAINING = timedelta(seconds=15)  # P9：剩余有效期不足就不弹框
_TAIL = re.compile(r"\*{2,}\s*(\d{4})")


@dataclass(frozen=True)
class PrecheckFailure:
    check: str  # "P1" … "P9"
    status: OutcomeStatus
    reason: str  # 写审计用的简短说明（不含号码明文）
    reject: bool  # 是否需要调用 reject 释放该操作


def tail_of(text: object) -> str | None:
    """从 "张三 ****3456" / "活期账户 ****1001" 里取尾号。"""
    if not isinstance(text, str):
        return None
    m = _TAIL.search(text)
    return m.group(1) if m else None


def name_of(text: object) -> str | None:
    """从 "张三 ****3456" 里取户名部分。"""
    if not isinstance(text, str):
        return None
    head = _TAIL.split(text, maxsplit=1)[0].strip()
    return head or None


# 每种期望字段在完整视图 summary 里从哪里取值
def _summary_value(field: str, op: ExecOperation) -> str | None:
    s = op.summary
    if field == "amount":
        return normalize_money(s.get("amount"))
    if field == "payee_tail":
        return tail_of(s.get("to"))
    if field == "payee_name":
        return name_of(s.get("to"))
    if field == "card_tail":
        return tail_of(s.get("card"))
    if field == "account_tail":
        for key in ("from", "to", "account"):
            if key in s:
                return tail_of(s.get(key))
        return None
    if field == "merchant_name":
        v = s.get("merchant")
        return v if isinstance(v, str) else None
    if field == "product_name":
        v = s.get("product")
        return v if isinstance(v, str) else None
    if field == "order_ref":
        v = s.get("order_ref")
        return v if isinstance(v, str) else None
    return None


def check_registered(op: ExecOperation) -> PrecheckFailure | None:
    """P1（执行器侧）：只确认 Aurix 自己发起的操作。"""
    if op.initiator != "agent":
        return PrecheckFailure(
            "P1", OutcomeStatus.OPERATION_NOT_REGISTERED, "操作不是助手发起的", False
        )
    return None


def check_active(op: ExecOperation) -> OperationStatus | None:
    """P6：已是终态则返回该终态（例如用户已在银行界面确认过），不弹框。"""
    return op.status if op.status.is_terminal else None


def check_intent(req: ConfirmationRequest, op: ExecOperation) -> PrecheckFailure | None:
    """P7：完整视图与计划层的期望一致。期望里给出的每个字段都必须能在视图里找到且相等。"""
    exp = req.expected
    if op.type != exp.op_type:
        return PrecheckFailure("P7", OutcomeStatus.INTENT_MISMATCH, "操作类型不一致", True)
    for field in (
        "amount",
        "payee_tail",
        "payee_name",
        "card_tail",
        "account_tail",
        "merchant_name",
        "product_name",
        "order_ref",
    ):
        want = getattr(exp, field)
        if want is None:
            continue
        if _summary_value(field, op) != want:
            return PrecheckFailure("P7", OutcomeStatus.INTENT_MISMATCH, f"{field} 不一致", True)
    return None


def check_step_up(req: ConfirmationRequest, op: ExecOperation) -> PrecheckFailure | None:
    """P8：红色要求短信验证，澜台却没有进入验证码流程 → 绝不降级执行。"""
    if req.required_min is RequiredMin.OTP and op.status not in (
        OperationStatus.OTP_PENDING,
        OperationStatus.OTP_VERIFIED,
    ):
        return PrecheckFailure("P8", OutcomeStatus.STEP_UP_NOT_ENFORCED, "澜台未执行加强验证", True)
    return None


def check_time_left(op: ExecOperation, now: datetime) -> PrecheckFailure | None:
    """P9：剩余有效期不足 15 秒，不弹框（操作会自然过期，由计划层决定是否重新 prepare）。"""
    if op.expires_at - now <= MIN_REMAINING:
        return PrecheckFailure("P9", OutcomeStatus.EXPIRED, "剩余有效期不足", False)
    return None


def run_view_prechecks(
    req: ConfirmationRequest, op: ExecOperation, now: datetime
) -> PrecheckFailure | OperationStatus | None:
    """按 P1 → P6 → P7 → P8 → P9 顺序检查。返回失败项、已终态的状态，或 None（可以弹框）。"""
    if (f := check_registered(op)) is not None:
        return f
    if (terminal := check_active(op)) is not None:
        return terminal
    for check in (check_intent(req, op), check_step_up(req, op), check_time_left(op, now)):
        if check is not None:
            return check
    return None

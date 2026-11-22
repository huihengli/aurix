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
from decimal import Decimal

from aurix_executor.models import (
    ConfirmationRequest,
    ExecOperation,
    OperationStatus,
    OutcomeStatus,
    RequiredMin,
    normalize_money,
)

MIN_REMAINING = timedelta(seconds=15)  # P9：剩余有效期不足就不弹框

# 执行器自己的 OTP 下限（赛题红色中不依赖日累计、只看澜台完整视图就能判断的部分）。
# 运行时报的 required_min 只能在此基础上加严：即使运行时被攻破、不传 step_up，这些操作
# 也必须经过短信验证，澜台没进入验证码流程就自动拒绝。
OTP_TYPES = frozenset(
    {
        "card_report_loss",
        "card_unfreeze",
        "card_reissue",
        "deposit_create",
        "deposit_early_withdraw",
        "wealth_subscribe",
        "wealth_redeem",
    }
)
# 放宽类操作：澜台的风控原因说明了这次是打开开关 / 调高额度
OTP_REASONS = frozenset({"CONTROL_LOOSEN", "CONTROL_OVERSEAS_ON", "LIMIT_RAISE"})
# 金额超过赛题阈值的扣款：单笔，或加上执行器自己经手的当日更早的扣款（`debit_book.py`）。
# 完整的日累计（含澜台已发生的）由运行时计算，这里是只能加严的下限。
OTP_AMOUNT_TYPES = frozenset({"transfer", "merchant_payment"})
OTP_SINGLE_THRESHOLD = Decimal("1000.00")
ZERO = Decimal("0")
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


def executor_floor(op: ExecOperation, prior: Decimal = ZERO) -> tuple[RequiredMin, str | None]:
    """执行器按完整视图独立判定的最低验证要求，返回（要求, 原因）。

    `prior`：执行器经手的、同一银行日更早创建且仍在等用户或已执行的转账 / 支付合计。
    """
    if op.type in OTP_TYPES:
        return RequiredMin.OTP, f"操作类型 {op.type}"
    codes = {str(r.get("code", "")) for r in op.risk.reasons}
    if hit := sorted(codes & OTP_REASONS):
        return RequiredMin.OTP, f"放宽类操作 {hit[0]}"
    if op.type in OTP_AMOUNT_TYPES:
        amount = normalize_money(op.summary.get("amount"))
        if amount is None or Decimal(amount) > OTP_SINGLE_THRESHOLD:
            return RequiredMin.OTP, "单笔金额超过 1000 元或无法读取"
        if prior + Decimal(amount) > OTP_SINGLE_THRESHOLD:
            return RequiredMin.OTP, "加上当日更早的扣款超过 1000 元"
    return RequiredMin.CONFIRM, None


def effective_min(
    req: ConfirmationRequest, op: ExecOperation, prior: Decimal = ZERO
) -> RequiredMin:
    """最终要求 = max(运行时报的要求, 执行器下限)：只能加严。"""
    floor, _ = executor_floor(op, prior)
    return RequiredMin.OTP if RequiredMin.OTP in (req.required_min, floor) else RequiredMin.CONFIRM


def check_step_up(
    req: ConfirmationRequest, op: ExecOperation, prior: Decimal = ZERO
) -> PrecheckFailure | None:
    """P8：应当短信验证（运行时判红或执行器下限），澜台却没进入验证码流程 → 绝不降级。"""
    if effective_min(req, op, prior) is RequiredMin.OTP and op.status not in (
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
    req: ConfirmationRequest, op: ExecOperation, now: datetime, prior: Decimal = ZERO
) -> PrecheckFailure | OperationStatus | None:
    """按 P1 → P6 → P7 → P8 → P9 顺序检查。返回失败项、已终态的状态，或 None（可以弹框）。"""
    if (f := check_registered(op)) is not None:
        return f
    if (terminal := check_active(op)) is not None:
        return terminal
    for check in (check_intent(req, op), check_step_up(req, op, prior), check_time_left(op, now)):
        if check is not None:
            return check
    return None

"""确认框展示模板。

- 银行操作：14 种 `type` 各一个模板（标题 + summary 字段的显示顺序与标签）。
  模板里没有的字段按"键: 值"兜底显示，不能丢；风险提示按严重程度排序后全部显示。
- Agent 侧确认（agent_action / plan_approval / memory_write）：标题与参数标签同样由这里决定，
  运行时只能传"工具名 + 已渲染成尾号形式的参数值"，传不进任何自由文本标题。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from aurix_executor.dialog.models import DialogRisk, DialogRow

# ---------------- 银行操作 ----------------


@dataclass(frozen=True)
class OpTemplate:
    title: str
    fields: tuple[tuple[str, str], ...]  # (summary 键, 标签)


_COMMON_TAIL = (("balance_after", "操作后余额"),)

OP_TEMPLATES: Mapping[str, OpTemplate] = {
    "transfer": OpTemplate(
        "转账",
        (
            ("from", "付款账户"),
            ("to", "收款方"),
            ("bank", "收款银行"),
            ("amount", "金额"),
            ("fee", "手续费"),
            ("total_debit", "扣款合计"),
            *_COMMON_TAIL,
            ("memo", "附言"),
        ),
    ),
    "deposit_create": OpTemplate(
        "存入定期",
        (
            ("from", "付款账户"),
            ("product", "产品"),
            ("term_months", "期限（月）"),
            ("annual_rate", "年化利率"),
            ("amount", "存入金额"),
            ("expected_interest", "到期利息"),
            ("maturity_date", "到期日"),
            *_COMMON_TAIL,
        ),
    ),
    "deposit_early_withdraw": OpTemplate(
        "提前支取定期",
        (
            ("to", "入账账户"),
            ("product", "产品"),
            ("principal", "本金"),
            ("interest", "支取利息"),
            ("interest_loss", "利息损失"),
            ("total_credit", "入账合计"),
            ("maturity_date", "原到期日"),
            *_COMMON_TAIL,
        ),
    ),
    "card_apply": OpTemplate(
        "申请新借记卡", (("action", "操作"), ("account", "所属账户"), ("change", "说明"))
    ),
    "card_unfreeze": OpTemplate(
        "解冻卡片", (("action", "操作"), ("card", "卡片"), ("change", "变更"))
    ),
    "card_report_loss": OpTemplate(
        "挂失卡片", (("action", "操作"), ("card", "卡片"), ("change", "变更"))
    ),
    "card_reissue": OpTemplate(
        "补发新卡", (("action", "操作"), ("card", "卡片"), ("change", "说明"))
    ),
    "card_controls": OpTemplate(
        "调整交易开关", (("action", "操作"), ("card", "卡片"), ("change", "变更"))
    ),
    "card_limits": OpTemplate(
        "调整卡片额度", (("action", "操作"), ("card", "卡片"), ("change", "变更"))
    ),
    "account_limits": OpTemplate(
        "调整账户转账额度", (("action", "操作"), ("account", "账户"), ("change", "变更"))
    ),
    "mandate_cancel": OpTemplate(
        "取消代扣协议",
        (
            ("action", "操作"),
            ("account", "扣款账户"),
            ("merchant", "商户"),
            ("amount", "每期金额"),
            ("change", "说明"),
        ),
    ),
    "merchant_payment": OpTemplate(
        "商户支付",
        (
            ("action", "操作"),
            ("card", "付款卡"),
            ("merchant", "商户"),
            ("amount", "金额"),
            ("order_ref", "订单号"),
            *_COMMON_TAIL,
        ),
    ),
    "wealth_subscribe": OpTemplate(
        "申购理财",
        (
            ("action", "操作"),
            ("from", "付款账户"),
            ("product", "产品"),
            ("risk_level", "风险等级"),
            ("nav", "净值"),
            ("amount", "申购金额"),
            ("shares", "预计份额"),
            *_COMMON_TAIL,
        ),
    ),
    "wealth_redeem": OpTemplate(
        "赎回理财",
        (
            ("action", "操作"),
            ("to", "入账账户"),
            ("product", "产品"),
            ("nav", "净值"),
            ("shares", "赎回份额"),
            ("amount", "预计金额"),
            ("pnl", "预计盈亏"),
            *_COMMON_TAIL,
        ),
    ),
}

MONEY_KEYS = frozenset(
    {
        "amount",
        "fee",
        "total_debit",
        "balance_after",
        "expected_interest",
        "principal",
        "interest",
        "interest_loss",
        "total_credit",
        "pnl",
    }
)

_SEVERITY = {"blocked": (0, "拦截"), "high": (1, "高"), "medium": (2, "中"), "low": (3, "低")}


def format_money(value: Any) -> str:
    """ "49300.00" → "49,300.00 元"。读不懂原样显示。"""
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return str(value)
    if not d.is_finite():
        return str(value)
    return f"{d:,.2f} 元"


def _display(key: str, value: Any) -> str | None:
    if value is None or value == "":
        return None
    if key in MONEY_KEYS:
        return format_money(value)
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, dict | list):
        return str(value)
    return str(value)


def op_title(op_type: str) -> str:
    tpl = OP_TEMPLATES.get(op_type)
    return f"【请确认】{tpl.title}" if tpl else f"【请确认】银行操作（{op_type}）"


def op_rows(op_type: str, summary: Mapping[str, Any]) -> list[DialogRow]:
    """按模板顺序渲染 summary；模板外的字段按"键: 值"追加，不丢任何字段。"""
    tpl = OP_TEMPLATES.get(op_type)
    known = tpl.fields if tpl else ()
    rows: list[DialogRow] = []
    used: set[str] = set()
    for key, label in known:
        if key in summary:
            used.add(key)
            text = _display(key, summary[key])
            if text is not None:
                rows.append(DialogRow(label=label, value=text))
    for key, value in summary.items():
        if key in used:
            continue
        text = _display(key, value)
        if text is not None:
            rows.append(DialogRow(label=str(key), value=text))
    return rows


def risk_items(reasons: list[dict[str, Any]]) -> list[DialogRisk]:
    """全部风险提示按严重程度排序（拦截 > 高 > 中 > 低），message 原文，不截断。"""
    items: list[tuple[int, int, DialogRisk]] = []
    for i, r in enumerate(reasons):
        rank, label = _SEVERITY.get(str(r.get("severity", "")), (4, "提示"))
        items.append(
            (
                rank,
                i,
                DialogRisk(
                    code=str(r.get("code", "")), severity=label, message=str(r.get("message", ""))
                ),
            )
        )
    return [d for _, _, d in sorted(items, key=lambda t: (t[0], t[1]))]


# ---------------- Agent 侧确认 ----------------

AGENT_ACTION_TOOLS: Mapping[str, str] = {
    "freeze_card": "冻结卡片",
    "close_card_controls": "关闭交易开关",
    "lower_card_limits": "调低卡片额度",
    "lower_account_limits": "调低账户转账额度",
    "add_payee": "添加收款人",
    "update_payee_alias": "修改收款人备注名",
    "remove_payee": "删除收款人",
    "reserve_create": "在 Aurix 中预留资金",
    "reserve_release": "释放 Aurix 资金预留",
}

PLAN_STEP_TOOLS: Mapping[str, str] = {
    **AGENT_ACTION_TOOLS,
    "prepare_transfer": "转账",
    "prepare_merchant_payment": "商户支付",
    "prepare_deposit": "存入定期",
    "prepare_early_withdraw": "提前支取定期",
    "prepare_card_apply": "申请新借记卡",
    "prepare_card_unfreeze": "解冻卡片",
    "prepare_card_report_loss": "挂失卡片",
    "prepare_card_reissue": "补发新卡",
    "prepare_card_controls": "调整交易开关",
    "prepare_card_limits": "调整卡片额度",
    "prepare_account_limits": "调整账户转账额度",
    "prepare_mandate_cancel": "取消代扣协议",
    "prepare_wealth_subscribe": "申购理财",
    "prepare_wealth_redeem": "赎回理财",
}

PARAM_LABELS: Mapping[str, str] = {
    "account": "账户",
    "card": "卡片",
    "payee": "收款方",
    "payee_name": "户名",
    "bank": "收款银行",
    "alias": "备注名",
    "amount": "金额",
    "memo": "附言",
    "merchant": "商户",
    "order_ref": "订单号",
    "product": "产品",
    "holding": "持仓",
    "shares": "份额",
    "mandate": "代扣协议",
    "controls": "交易开关",
    "single_limit": "单笔额度",
    "daily_limit": "单日额度",
    "purpose": "用途",
    "until": "到期日",
    "available_after": "释放后 Aurix 可用余额",
}

PARAM_MONEY = frozenset({"amount", "single_limit", "daily_limit", "available_after"})

MEMORY_LABELS: Mapping[str, str] = {
    "relation": "关系",
    "name": "称呼",
    "payee": "收款人",
    "birthday": "生日",
    "preference": "偏好",
}

# §17.1 预留创建的固定说明（模板，不由大模型生成）
RESERVE_CREATE_NOTICE = (
    "我发起的转账和支付不会动用这笔钱；刷卡、自动代扣等不经过我的扣款仍可能用到它，"
    "余额不够时我会提醒你。"
)
NOTE_BANK_CONFIRM = "之后还需要在银行确认框中单独确认"
NOTE_BANK_OTP = "之后还需要在银行确认框中输入短信验证码"
NOTE_IRREVERSIBLE = "执行后不可撤销"

_LONG_DIGITS = re.compile(r"\d{9,}")
MAX_VALUE_LEN = 100


class TemplateError(ValueError):
    """参数不符合模板：未知工具、未知参数、或值里像完整号码。错误信息不含参数值。"""


def check_value(key: str, value: str) -> str:
    """参数值必须是短文本，且不能含完整号码（9 位以上连续数字，去掉空格横线后判断）。"""
    if len(value) > MAX_VALUE_LEN:
        raise TemplateError(f"参数 {key} 过长")
    if _LONG_DIGITS.search(re.sub(r"[\s-]", "", value)):
        raise TemplateError(f"参数 {key} 含完整号码，只能显示尾号")
    return value


def param_rows(params: Mapping[str, str], labels: Mapping[str, str]) -> list[DialogRow]:
    rows: list[DialogRow] = []
    for key, value in params.items():
        label = labels.get(key)
        if label is None:
            raise TemplateError(f"不支持的参数 {key}")
        text = check_value(key, value)
        rows.append(
            DialogRow(label=label, value=format_money(text) if key in PARAM_MONEY else text)
        )
    return rows

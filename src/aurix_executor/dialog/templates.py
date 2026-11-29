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


# 澜台 summary 里由助手填写的字段：原样来自 prepare 请求，不是银行或任何人的核实结论
BANK_FREE_TEXT_KEYS = frozenset({"memo"})
FREE_TEXT_SUFFIX = "（助手填写）"
FREE_TEXT_NOTE = "标有「助手填写」的内容由助手代填，不代表银行或任何人的核实结论，请自行核对"


def _row(label: str, value: str, free_text: bool) -> DialogRow:
    if free_text:
        return DialogRow(label=label + FREE_TEXT_SUFFIX, value=value, free_text=True)
    return DialogRow(label=label, value=value)


def has_free_text(rows: list[DialogRow]) -> bool:
    return any(r.free_text for r in rows)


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
                rows.append(_row(label, text, key in BANK_FREE_TEXT_KEYS))
    for key, value in summary.items():
        if key in used:
            continue
        text = _display(key, value)
        if text is not None:
            rows.append(_row(str(key), text, key in BANK_FREE_TEXT_KEYS))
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
    # Aurix 本地的提醒与跟踪：到点只提醒，不会自动办理
    "schedule_create": "设置定时提醒",
    "income_create": "设置每月固定收入",
    "aa_track": "跟踪 AA 收款",
    "trigger_cancel": "取消提醒、AA 跟踪或固定收入",
    # 自动存钱：只在 Aurix 账本里占用额度，不动银行（`docs/自动存钱设计.md` §9）
    "savings_create": "设置自动存钱",
    "savings_adjust": "调整自动存钱",
    "savings_cancel": "停用自动存钱",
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
    "until": "到期释放日",
    "available_after": "释放后 Aurix 可用余额",
    "schedule": "提醒时间",
    "note": "事项",
    "participants": "收款对象",
    # 每月固定收入（只进预算日历）
    "income_name": "收入名称",
    "income_schedule": "每月入账日",
    "income_account": "入账账户",
    # 自动存钱
    "saving_purpose": "存钱用途",
    "saving_account": "付款账户",
    "saving_target": "目标金额",
    "saving_deadline": "要攒到的日子",
    "saving_plan": "分期安排",
}

PARAM_MONEY = frozenset(
    {"amount", "single_limit", "daily_limit", "available_after", "saving_target"}
)

MEMORY_LABELS: Mapping[str, str] = {
    "relation": "关系",
    "name": "称呼",
    "payee": "收款人",
    "birthday": "生日",
    "preference": "偏好",
    "forget": "要忘掉的记忆",
}

# §17.1 预留创建的固定说明（模板，不由大模型生成）
RESERVE_CREATE_NOTICE = (
    "我发起的转账和支付不会动用这笔钱；刷卡、自动代扣等不经过我的扣款仍可能用到它，"
    "余额不够时我会提醒你。"
)
NOTE_BANK_CONFIRM = "之后还需要在银行确认框中单独确认"
NOTE_BANK_OTP = "之后还需要在银行确认框中输入短信验证码"
NOTE_IRREVERSIBLE = "执行后不可撤销"
# 定时提醒的固定说明：银行不允许 Agent 到点自动执行写操作（`Agent详细设计.md` §10.3）
SCHEDULE_NOTICE = "到点我只会提醒你，不会自动转账；需要办理时仍由你在确认框里确认。"
# 每月固定收入的固定说明（§10.4）：它只是日历上的预计入账，不改变任何"能花多少"的判断
INCOME_NOTICE = (
    "固定收入只作为预算日历里的预计入账，不会进入可用余额、资金预留或扣款判断；"
    "到点我也不会自动办理任何操作，是否到账请以流水为准。"
)
# 自动存钱的固定说明（`docs/自动存钱设计.md` §2、§9）：钱不离开账户，只是被账本占住
SAVINGS_CREATE_NOTICE = (
    "这笔钱不会从你的账户转走，我只在 Aurix 里把它占用起来、不再算作可用余额；"
    "刷卡、自动代扣不经过我，仍可能用到它，余额不够时我会提醒你。"
    "某天额度不够时这一期会顺延到余额够的日子（金额不变），到截止日还攒不满我会提前告诉你。"
    "中途可以随时停用。"
)
SAVINGS_CANCEL_NOTICE = "停用后剩余占用的额度会立即释放，回到可用余额；已经攒下的钱仍在你的账户里。"
SAVINGS_ADJUST_NOTICE = (
    "已经攒下的钱不动，新的日程只把剩下的部分重新分摊；改完照常在预算日历上逐期占用，"
    "不会再从账户里转走任何钱。"
)

_LONG_DIGITS = re.compile(r"\d{9,}")
MAX_VALUE_LEN = 100
MAX_FREE_TEXT_LEN = 40

# 能按格式校验的参数：不符合格式直接拒绝。不在表里的参数一律当作助手填写的自由文本显示。
_MASKED = r"^[^\d*]{0,20}\s?\*{4}\d{4}$"  # "****1001" / "活期账户 ****1001" / "张三 ****3456"
_MONEY_TEXT = r"^\d{1,12}\.\d{2}$"
STRUCTURED_FORMATS: Mapping[str, re.Pattern[str]] = {
    "account": re.compile(_MASKED),
    "card": re.compile(_MASKED),
    "payee": re.compile(r"^[^\d*（]{0,20}(\s?\*{4}\d{4}|（尾号 \d{4}）)$"),
    "amount": re.compile(_MONEY_TEXT),
    "single_limit": re.compile(_MONEY_TEXT),
    "daily_limit": re.compile(_MONEY_TEXT),
    "available_after": re.compile(_MONEY_TEXT),
    "shares": re.compile(r"^\d{1,12}(\.\d{1,2})?$"),
    "until": re.compile(r"^\d{4}-\d{2}-\d{2}$"),
    "schedule": re.compile(r"^(每月 \d{1,2} 日|\d{4}-\d{2}-\d{2})$"),
    "income_schedule": re.compile(r"^每月 \d{1,2} 日$"),
    "income_account": re.compile(_MASKED),
    # 自动存钱：每期金额、期数、起存日由代码算好，格式必须对得上（这是确认框里的"日程"）
    "saving_account": re.compile(_MASKED),
    "saving_target": re.compile(_MONEY_TEXT),
    "saving_deadline": re.compile(r"^\d{4}-\d{2}-\d{2}$"),
    "saving_plan": re.compile(
        r"^\d{4}-\d{2}-\d{2} 起每(?:天| \d{1,2} 天) \d{1,12}\.\d{2} 元，共 \d{1,3} 期$"
    ),
    "birthday": re.compile(r"^(\d{4}-)?\d{2}-\d{2}$"),
    "holding": re.compile(r"^[a-z]{1,5}_[A-Za-z0-9]{1,40}$"),
    "mandate": re.compile(r"^[a-z]{1,5}_[A-Za-z0-9]{1,40}$"),
    "order_ref": re.compile(r"^[A-Za-z0-9_-]{1,60}$"),
}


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
    """格式化参数必须符合格式；其余参数是自由文本：限长 40 字，标签标"（助手填写）"。"""
    rows: list[DialogRow] = []
    for key, value in params.items():
        label = labels.get(key)
        if label is None:
            raise TemplateError(f"不支持的参数 {key}")
        text = check_value(key, value)
        fmt = STRUCTURED_FORMATS.get(key)
        if fmt is not None:
            if not fmt.match(text):
                raise TemplateError(f"参数 {key} 格式不正确")
            rows.append(_row(label, format_money(text) if key in PARAM_MONEY else text, False))
        else:
            if len(text) > MAX_FREE_TEXT_LEN:
                raise TemplateError(f"参数 {key} 过长")
            rows.append(_row(label, text, True))
    return rows

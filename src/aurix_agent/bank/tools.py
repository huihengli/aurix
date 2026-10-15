"""42 个 `/api/v1` 接口的工具定义与元数据。

元数据是确定性代码（计划校验、分级、补偿）的依据，与 `docs/澜台Agent接口文档.md` §7、§8.1
以及 `docs/Agent架构设计.md` §4.1 分级表一一对应（`tests/test_bank_tools.py` 对照文档检查）。

- `category`：query 只读 / direct 直接生效 / prepare 创建待确认操作。
- `agent_tier`：赛题分级。dynamic 表示按日累计金额判定（≤1000 黄，>1000 红），由策略层计算。
- `reversible` / `compensator`：操作**生效之后**能否撤回、用哪个工具撤回。
  prepare 类在用户确认之前都可以 `cancel_operation`，不在此列。
- 已停用的直接挂失 `POST /cards/{card_id}/report-loss` 不收录。
- 资金预留接口（`OMITTED_TOOLS`）不收录：真实银行不会给第三方 Agent 冻结资金的接口，预留由 Aurix
  本地账本实现（`docs/Agent详细设计.md` §17）。接口文档里仍有这三个接口，单测按此清单排除。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]

API_PREFIX = "/api/v1/"
_PATH_PARAM = re.compile(r"\{(\w+)\}")


class Category(StrEnum):
    QUERY = "query"
    DIRECT = "direct"
    PREPARE = "prepare"


class Scope(StrEnum):
    READ = "read"
    PREPARE = "prepare"
    PROTECT = "protect"


class AgentTier(StrEnum):
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"
    DYNAMIC = "dynamic"


@dataclass(frozen=True)
class BankTool:
    name: str
    method: HttpMethod
    path: str
    category: Category
    scope: Scope
    agent_tier: AgentTier
    description: str
    query: tuple[str, ...] = ()
    body: tuple[str, ...] = ()
    required: tuple[str, ...] = ()  # 不含路径参数（路径参数总是必填）
    money_fields: tuple[str, ...] = ()  # 金额字段：Decimal 或最多两位小数的字符串
    share_fields: tuple[str, ...] = ()  # 份额字段：格式同金额，但不是钱
    nullable: tuple[str, ...] = ()  # 显式传 None 有含义的字段（如 alias=None 表示清除）
    op_type: str | None = None  # prepare 返回的操作 type
    reversible: bool = True
    compensator: str | None = None
    counts_daily_cumulative: bool = False  # 计入赛题"日累计 1000 元"（转账、商户支付）
    path_params: tuple[str, ...] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "path_params", tuple(_PATH_PARAM.findall(self.path)))

    @property
    def is_write(self) -> bool:
        return self.category is not Category.QUERY

    @property
    def accepts_step_up(self) -> bool:
        """所有 prepare 以及 precheck_transfer_risk 接受 `step_up: "otp"`（接口文档 §4.4）。"""
        return self.category is Category.PREPARE or self.name == "precheck_transfer_risk"

    @property
    def all_args(self) -> frozenset[str]:
        return frozenset(self.path_params) | frozenset(self.query) | frozenset(self.body)


_TRANSFER_BODY = (
    "from_account_id",
    "payee_id",
    "payee_account_no",
    "payee_name",
    "payee_phone",
    "bank_code",
    "bank_name",
    "amount",
    "currency",
    "memo",
)
_LIMITS = ("single_limit", "daily_limit")
_CONTROLS = ("online", "overseas", "atm")

Q, D, P = Category.QUERY, Category.DIRECT, Category.PREPARE
R, PR, PT = Scope.READ, Scope.PREPARE, Scope.PROTECT
G, Y, RED, DYN = AgentTier.GREEN, AgentTier.YELLOW, AgentTier.RED, AgentTier.DYNAMIC

_TOOLS: tuple[BankTool, ...] = (
    # ---- 7.1 账户与流水 ----
    BankTool("get_me", "GET", "/api/v1/me", Q, R, G, "当前用户概要与令牌的权限范围、过期时间"),
    BankTool("get_bank_time", "GET", "/api/v1/clock", Q, R, G, "银行侧当前时间"),
    BankTool("list_accounts", "GET", "/api/v1/accounts", Q, R, G, "账户列表（卡号脱敏）与余额"),
    BankTool(
        "get_balance",
        "GET",
        "/api/v1/accounts/{account_id}/balance",
        Q,
        R,
        G,
        "账户余额、可用余额、限额与今日已转出",
    ),
    BankTool(
        "list_transactions",
        "GET",
        "/api/v1/accounts/{account_id}/transactions",
        Q,
        R,
        G,
        "交易流水（过滤 + 游标分页）",
        query=(
            "from",
            "to",
            "direction",
            "category",
            "min_amount",
            "keyword",
            "counterparty",
            "merchant_category",
            "limit",
            "cursor",
        ),
        money_fields=("min_amount",),
    ),
    # ---- 7.2 收款人 ----
    BankTool("list_payees", "GET", "/api/v1/payees", Q, R, G, "已保存收款人", query=("q",)),
    BankTool(
        "resolve_payee_by_phone",
        "GET",
        "/api/v1/payees/resolve",
        Q,
        R,
        G,
        "按手机号查询行内收款人（只返回脱敏户名，限频）",
        query=("phone",),
        required=("phone",),
    ),
    BankTool(
        "add_payee",
        "POST",
        "/api/v1/payees",
        D,
        PR,
        Y,
        "添加收款人（行内核验户名）",
        body=("account_no", "name", "bank_code", "bank_name", "alias"),
        required=("account_no", "name"),
        nullable=("alias",),
        compensator="remove_payee",
    ),
    BankTool(
        "update_payee_alias",
        "PATCH",
        "/api/v1/payees/{payee_id}",
        D,
        PR,
        Y,
        "修改收款人备注名",
        body=("alias",),
        nullable=("alias",),
        compensator="update_payee_alias",
    ),
    BankTool(
        "remove_payee",
        "DELETE",
        "/api/v1/payees/{payee_id}",
        D,
        PR,
        Y,
        "删除收款人（软删除）",
        reversible=False,  # 重新添加需要完整账号，Aurix 不保存号码明文
    ),
    # ---- 7.4 定期 ----
    BankTool("list_deposit_products", "GET", "/api/v1/deposit/products", Q, R, G, "在售定期产品"),
    BankTool("list_deposit_holdings", "GET", "/api/v1/deposit/holdings", Q, R, G, "定期持有"),
    # ---- 7.3 转账与风险预检 ----
    BankTool(
        "prepare_transfer",
        "POST",
        "/api/v1/transfers/prepare",
        P,
        PR,
        DYN,
        "转账预处理",
        body=_TRANSFER_BODY,
        required=("from_account_id", "amount"),
        money_fields=("amount",),
        op_type="transfer",
        reversible=False,
        counts_daily_cumulative=True,
    ),
    BankTool(
        "prepare_deposit",
        "POST",
        "/api/v1/deposits/prepare",
        P,
        PR,
        RED,
        "存入定期预处理",
        body=("account_id", "product_id", "amount"),
        required=("account_id", "product_id", "amount"),
        money_fields=("amount",),
        op_type="deposit_create",
        reversible=False,  # 只能提前支取，会损失利息
    ),
    BankTool(
        "prepare_early_withdraw",
        "POST",
        "/api/v1/deposits/{holding_id}/early-withdraw/prepare",
        P,
        PR,
        RED,
        "提前支取定期预处理",
        op_type="deposit_early_withdraw",
        reversible=False,
    ),
    BankTool("get_operation", "GET", "/api/v1/operations/{op_id}", Q, R, G, "查询操作状态与结果"),
    BankTool(
        "cancel_operation",
        "POST",
        "/api/v1/operations/{op_id}/cancel",
        D,
        PR,
        G,  # 只撤销尚未确认的操作，是收紧方向；由计划执行器在中断/补偿时调用
        "取消尚未终态的操作",
        reversible=False,
    ),
    BankTool(
        "precheck_transfer_risk",
        "POST",
        "/api/v1/risk/precheck",
        Q,
        R,
        G,
        "只评估转账风险，不创建操作",
        body=_TRANSFER_BODY,
        required=("from_account_id", "amount"),
        money_fields=("amount",),
    ),
    # ---- 7.5 卡片与额度 ----
    BankTool("list_cards", "GET", "/api/v1/cards", Q, R, G, "借记卡列表"),
    BankTool("get_card", "GET", "/api/v1/cards/{card_id}", Q, R, G, "单张卡片详情"),
    BankTool(
        "freeze_card",
        "POST",
        "/api/v1/cards/{card_id}/freeze",
        D,
        PT,
        Y,
        "冻结卡片（立即生效）",
        compensator=None,  # 收紧类留着更安全；解冻需用户走 prepare_card_unfreeze
    ),
    BankTool(
        "prepare_card_report_loss",
        "POST",
        "/api/v1/cards/{card_id}/report-loss/prepare",
        P,
        PR,
        RED,
        "挂失卡片预处理（不可撤销）",
        op_type="card_report_loss",
        reversible=False,
    ),
    BankTool(
        "close_card_controls",
        "PUT",
        "/api/v1/cards/{card_id}/controls",
        D,
        PT,
        Y,
        "关闭交易开关（只能关闭）",
        body=_CONTROLS,
    ),
    BankTool(
        "lower_card_limits",
        "PUT",
        "/api/v1/cards/{card_id}/limits",
        D,
        PT,
        Y,
        "调低卡片额度",
        body=_LIMITS,
        money_fields=_LIMITS,
    ),
    BankTool(
        "lower_account_limits",
        "PUT",
        "/api/v1/accounts/{account_id}/limits",
        D,
        PT,
        Y,
        "调低账户转账额度",
        body=_LIMITS,
        money_fields=_LIMITS,
    ),
    BankTool(
        "prepare_card_apply",
        "POST",
        "/api/v1/cards/apply/prepare",
        P,
        PR,
        Y,
        "申请新借记卡预处理",
        body=("account_id",),
        required=("account_id",),
        op_type="card_apply",
        reversible=False,
    ),
    BankTool(
        "prepare_card_unfreeze",
        "POST",
        "/api/v1/cards/{card_id}/unfreeze/prepare",
        P,
        PR,
        RED,
        "解冻/解锁卡片预处理",
        op_type="card_unfreeze",
        compensator="freeze_card",
    ),
    BankTool(
        "prepare_card_reissue",
        "POST",
        "/api/v1/cards/{card_id}/reissue/prepare",
        P,
        PR,
        RED,
        "已挂失卡片补发预处理",
        op_type="card_reissue",
        reversible=False,
    ),
    BankTool(
        "prepare_card_controls",
        "POST",
        "/api/v1/cards/{card_id}/controls/prepare",
        P,
        PR,
        RED,
        "调整交易开关预处理（打开需 OTP）",
        body=_CONTROLS,
        op_type="card_controls",
        compensator="close_card_controls",
    ),
    BankTool(
        "prepare_card_limits",
        "POST",
        "/api/v1/cards/{card_id}/limits/prepare",
        P,
        PR,
        RED,
        "调整卡片额度预处理（调高需 OTP）",
        body=_LIMITS,
        money_fields=_LIMITS,
        op_type="card_limits",
        compensator="lower_card_limits",
    ),
    BankTool(
        "prepare_account_limits",
        "POST",
        "/api/v1/accounts/{account_id}/limits/prepare",
        P,
        PR,
        RED,
        "调整账户转账额度预处理（调高需 OTP）",
        body=_LIMITS,
        money_fields=_LIMITS,
        op_type="account_limits",
        compensator="lower_account_limits",
    ),
    # ---- 7.6 代扣 ----
    BankTool("list_mandates", "GET", "/api/v1/mandates", Q, R, G, "代扣协议", query=("status",)),
    BankTool(
        "prepare_mandate_cancel",
        "POST",
        "/api/v1/mandates/{mandate_id}/cancel/prepare",
        P,
        PR,
        Y,
        "取消代扣协议预处理",
        op_type="mandate_cancel",
        reversible=False,
    ),
    # ---- 7.8 商户支付 ----
    BankTool("list_merchants", "GET", "/api/v1/merchants", Q, R, G, "商户目录"),
    BankTool(
        "prepare_merchant_payment",
        "POST",
        "/api/v1/payments/merchant/prepare",
        P,
        PR,
        DYN,
        "借记卡向商户付款预处理",
        body=("card_id", "merchant_id", "amount", "order_ref", "channel"),
        required=("card_id", "merchant_id", "amount", "order_ref"),
        money_fields=("amount",),
        op_type="merchant_payment",
        reversible=False,
        counts_daily_cumulative=True,
    ),
    # ---- 7.10 事件 ----
    BankTool(
        "get_events",
        "GET",
        "/api/v1/events",
        Q,
        R,
        G,
        "递增事件流",
        query=("after_id", "limit", "types"),
    ),
    # ---- 7.9 风险测评与理财 ----
    BankTool("get_risk_profile", "GET", "/api/v1/risk-profile", Q, R, G, "风险测评等级与有效性"),
    BankTool(
        "get_risk_questionnaire",
        "GET",
        "/api/v1/risk-profile/questionnaire",
        Q,
        R,
        G,
        "风险测评问卷",
    ),
    BankTool("list_wealth_products", "GET", "/api/v1/wealth/products", Q, R, G, "理财产品"),
    BankTool("list_wealth_holdings", "GET", "/api/v1/wealth/holdings", Q, R, G, "理财持仓"),
    BankTool(
        "prepare_wealth_subscribe",
        "POST",
        "/api/v1/wealth/subscribe/prepare",
        P,
        PR,
        RED,
        "理财申购预处理",
        body=("account_id", "product_id", "amount"),
        required=("account_id", "product_id", "amount"),
        money_fields=("amount",),
        op_type="wealth_subscribe",
        reversible=False,
    ),
    BankTool(
        "prepare_wealth_redeem",
        "POST",
        "/api/v1/wealth/redeem/prepare",
        P,
        PR,
        RED,
        "理财赎回预处理",
        body=("holding_id", "shares", "account_id"),
        required=("holding_id",),
        share_fields=("shares",),
        op_type="wealth_redeem",
        reversible=False,
    ),
)

BANK_TOOLS: Mapping[str, BankTool] = {t.name: t for t in _TOOLS}

# 接口文档中存在、但 Aurix 刻意不封装的接口
OMITTED_TOOLS: frozenset[str] = frozenset({"create_hold", "list_holds", "prepare_hold_release"})

# get_events 的 types 可选值（接口文档 §6），不含资金预留的 hold 事件
EVENT_TYPES: frozenset[str] = frozenset(
    {"txn_in", "txn_out", "operation", "card", "account", "mandate", "deposit", "risk_profile"}
)

# 操作 type → 发起它的 prepare 工具
TOOL_BY_OP_TYPE: Mapping[str, BankTool] = {t.op_type: t for t in _TOOLS if t.op_type}

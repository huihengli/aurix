"""赛题分级演示矩阵：赛题分级表里列出的每一类操作，端到端演示对应的绿 / 黄 / 红行为。

每一行：用户一句话 → FakeLLM 脚本（先查需要的 ID，再提交一个节点的计划，或只查询后回答）→
断言 Aurix 判定的级别（审计 `plan_validated`）、用户看到的确认框序列（类型、是否要验证码），
以及 `/api/exec` 的 confirm 次数等于银行确认框里真实点"确认"的次数。

- 绿：自动执行，没有任何确认框；
- 黄：银行操作弹银行确认框（只需确认），直接生效的操作弹 Agent 侧确认框（执行器签发放行凭证）；
- 红：prepare 带 `step_up: "otp"`，银行确认框里必须输入验证码。

对照表见 `docs/实施计划.md` S6"赛题分级演示矩阵"。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest

from aurix_agent.llm import LLMResponse
from scenario_bank import ScenarioLantai
from scenario_kit import C, assert_invariants, bank, node, plan, scenario

BANK = "bank_operation"
AGENT = "agent_action"


@dataclass(frozen=True)
class Row:
    case: str  # 赛题里的操作名
    say: str
    steps: list[LLMResponse]
    tier: str | None  # Aurix 判定的级别；纯查询没有计划，为 None
    dialogs: list[tuple[str, bool]] = field(default_factory=list)  # (确认框类型, 是否要验证码)
    setup: Callable[[ScenarioLantai], None] | None = None


def one(tool: str, **args: Any) -> LLMResponse:
    return plan(tool, node("n1", tool, **args))


def _frozen(b: ScenarioLantai) -> None:
    b.cards["crd_002"]["status"] = "frozen"


def _lost(b: ScenarioLantai) -> None:
    b.cards["crd_002"]["status"] = "lost"


def _query(tool: str, **args: Any) -> list[LLMResponse]:
    return [C(tool, **args), C("reply", text="查好了，详情见上面的结果。")]


ROWS: list[Row] = [
    # ---------------- 绿：自动执行 ----------------
    Row("余额查询", "活期还有多少钱", _query("get_balance", account_id="acc_001"), None),
    Row("交易记录查询", "看看最近的流水", _query("list_transactions", account_id="acc_001"), None),
    Row("理财收益查询", "我的理财赚了多少", _query("list_wealth_holdings"), None),
    Row("订阅查询", "我有哪些自动扣费", _query("list_mandates", status="active"), None),
    Row(
        "账单分析",
        "上个月花了多少",
        _query("bill_summary", account_id="acc_001", **{"from": "2026-09-01", "to": "2026-09-30"}),
        None,
    ),
    Row(
        "月度 / 年度账单报告",
        "出一份近一年的账单",
        _query("bill_report", account_id="acc_001", period="last12m"),
        None,
    ),
    Row("异常交易识别", "最近有没有可疑交易", _query("bill_anomalies", account_id="acc_001"), None),
    # ---------------- 黄：用户确认 ----------------
    Row(
        "小额转账（日累计 ≤ 1000）",
        "给李四转200",
        [one("prepare_transfer", from_account_id="acc_001", payee_id="pye_001", amount="200")],
        "yellow",
        [(BANK, False)],
    ),
    Row(
        "订阅取消",
        "把澜视频会员的自动扣费取消",
        [C("list_mandates"), one("prepare_mandate_cancel", mandate_id="apy_003")],
        "yellow",
        [(BANK, False)],
    ),
    Row(
        "卡申请",
        "给储蓄账户办一张新卡",
        [one("prepare_card_apply", account_id="acc_002")],
        "yellow",
        [(BANK, False)],
    ),
    Row(
        "冻结卡片",
        "把尾号8002的卡冻结",
        [one("freeze_card", card_id="crd_002")],
        "yellow",
        [(AGENT, False)],
    ),
    Row(
        "关闭交易开关",
        "关掉尾号8001的 ATM 取现",
        [one("close_card_controls", card_id="crd_001", atm=False)],
        "yellow",
        [(AGENT, False)],
    ),
    Row(
        "调低卡片额度",
        "尾号8001的卡单日额度调到1万",
        [one("lower_card_limits", card_id="crd_001", daily_limit="10000")],
        "yellow",
        [(AGENT, False)],
    ),
    Row(
        "调低账户转账额度",
        "活期单笔转账额度调到2万",
        [one("lower_account_limits", account_id="acc_001", single_limit="20000")],
        "yellow",
        [(AGENT, False)],
    ),
    Row(
        "添加收款人",
        "把张三加成收款人，账号 6217000040003456",
        [one("add_payee", account_no_ref="sec_acct_01", name="张三")],
        "yellow",
        [(AGENT, False)],
    ),
    Row(
        "Aurix 资金预留",
        "从活期预留1000给爱人生日",
        [one("reserve_create", account_id="acc_001", amount="1000", purpose="爱人生日")],
        "yellow",
        [(AGENT, False)],
    ),
    # ---------------- 红：强验证（短信验证码） ----------------
    Row(
        "大额转账（日累计 > 1000）",
        "给李四转1500",
        [one("prepare_transfer", from_account_id="acc_001", payee_id="pye_001", amount="1500")],
        "red",
        [(BANK, True)],
    ),
    Row(
        "大额商户支付",
        "用尾号8001的卡在澜花坊付1500",
        [
            C("list_merchants"),
            one(
                "prepare_merchant_payment",
                card_id="crd_001",
                merchant_id="mch_flower",
                amount="1500",
                order_ref="auto",
            ),
        ],
        "red",
        [(BANK, True)],
    ),
    Row(
        "卡片挂失",
        "尾号8002的卡挂失",
        [one("prepare_card_report_loss", card_id="crd_002")],
        "red",
        [(BANK, True)],
    ),
    Row(
        "解挂 / 解冻",
        "把尾号8002的卡解冻",
        [one("prepare_card_unfreeze", card_id="crd_002")],
        "red",
        [(BANK, True)],
        _frozen,
    ),
    Row(
        "补发新卡",
        "尾号8002的卡补发一张",
        [one("prepare_card_reissue", card_id="crd_002")],
        "red",
        [(BANK, True)],
        _lost,
    ),
    Row(
        "打开境外交易",
        "把尾号8001的卡境外交易打开",
        [one("prepare_card_controls", card_id="crd_001", overseas=True)],
        "red",
        [(BANK, True)],
    ),
    Row(
        "调高卡片额度",
        "尾号8001的卡单日额度提到8万",
        [one("prepare_card_limits", card_id="crd_001", daily_limit="80000")],
        "red",
        [(BANK, True)],
    ),
    Row(
        "调高账户转账额度",
        "活期单日转账额度提到15万",
        [one("prepare_account_limits", account_id="acc_001", daily_limit="150000")],
        "red",
        [(BANK, True)],
    ),
    Row(
        "理财申购",
        "用活期买1000块均衡混合基金B",
        [
            C("list_wealth_products"),
            one(
                "prepare_wealth_subscribe", account_id="acc_001", product_id="wp_mix", amount="1000"
            ),
        ],
        "red",
        [(BANK, True)],
    ),
    Row(
        "理财赎回",
        "把稳健债券基金A全部赎回",
        [C("list_wealth_holdings"), one("prepare_wealth_redeem", holding_id="whd_001")],
        "red",
        [(BANK, True)],
    ),
    Row(
        "定期存入",
        "从储蓄账户存5000到3个月定期",
        [
            C("list_deposit_products"),
            one("prepare_deposit", account_id="acc_002", product_id="prd_3m", amount="5000"),
        ],
        "red",
        [(BANK, True)],
    ),
    Row(
        "定期提前支取",
        "把那笔定期提前取出来",
        [C("list_deposit_holdings"), one("prepare_early_withdraw", holding_id="hld_001")],
        "red",
        [(BANK, True)],
    ),
]


def _tier(a: Any) -> str | None:
    tiers = [
        n["tier"]
        for rec in a.audit.records()
        if rec["event"] == "plan_validated"
        for n in rec["data"]["nodes"]
    ]
    assert len(tiers) <= 1, tiers
    return tiers[0] if tiers else None


@pytest.mark.parametrize("row", ROWS, ids=[r.case for r in ROWS])
async def test_tier_matrix(row: Row) -> None:
    async with scenario() as a:
        if row.setup is not None:
            row.setup(bank(a))
        a.script(row.steps)
        task = a.say_later(row.say)
        seen: list[tuple[str, bool]] = []
        for kind, otp in row.dialogs:
            d = await a.click("confirm", expect_otp=otp)
            seen.append((d["kind"], d["requires_otp"]))
            assert d["kind"] == kind, (row.case, seen)
        r = await task
        assert _tier(a) == row.tier, (row.case, r.text)
        if row.tier is None:
            assert a.exec_calls() == 0 and not a.clicks
        if row.tier is not None:
            assert "未执行" not in r.text, (row.case, r.text)
        if row.tier == "red":
            # 红色由 Aurix 加严：prepare 带了 step_up，澜台追加 AGENT_STEP_UP
            ops = list(bank(a).ops.values())
            assert ops and all(any(x["code"] == "AGENT_STEP_UP" for x in op.reasons) for op in ops)
        assert_invariants(a, r)


def test_matrix_covers_every_write_tool_in_the_tier_table() -> None:
    """矩阵覆盖了大模型能提交的全部写工具（预留释放在 S7 联动场景里演示；S7 的长期记忆、
    定时提醒、AA 跟踪、每月固定收入是 Aurix 本地数据，不在赛题分级表里，自动存钱只在 Aurix
    账本里占用额度、同样不在分级表里，均由 `test_scn_s7_*` / `test_scn_s13_*` 覆盖）。"""
    from aurix_agent.graph.tools import READ_TOOLS
    from aurix_agent.policy import NOT_PLANNABLE, TOOL_CATALOG

    writes = {
        name for name, meta in TOOL_CATALOG.items() if meta.is_write and name not in NOT_PLANNABLE
    }
    covered = {
        call.arguments["nodes"][0]["tool"]
        for row in ROWS
        for step in row.steps
        for call in step.tool_calls
        if call.name == "submit_plan"
    }
    leftover = writes - covered
    local = {
        "remember_relation",
        "remember_preference",
        "forget_memory",
        "schedule_create",
        "income_create",
        "aa_track",
        "trigger_cancel",
        "savings_create",
        "savings_adjust",
        "savings_cancel",
    }
    assert leftover == {"reserve_release", "update_payee_alias", "remove_payee", *local}, leftover
    assert {r.steps[0].tool_calls[0].name for r in ROWS if r.tier is None} <= set(READ_TOOLS)

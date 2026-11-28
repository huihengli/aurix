"""期间 / 收支方向 / 账户的归属核对（`compose/scope.py`，问题码 `mismatched_scope`）。

为什么需要这组用例：数字溯源只保证"这个数在本轮证据里出现过"，数字归属只保证"这个数属于这个
对象（收款人 / 商户 / 品类）"。期间、收入还是支出、哪个账户都不在这两个维度里，于是同一份月报里
把收入与支出对调、把上个月的数字写成本月、把储蓄账户的数字说成活期账户，两层都过。这里把这三类
错误钉死，同时把"不能误拦"的几种写法一起钉住（维度未知、跨期合计、门槛数、日期分量、账户尾号）。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from aurix_agent.compose.grounding import Evidence, check_reply
from aurix_agent.compose.scope import Scope, claim_for, from_tool_args

TODAY = date(2026, 10, 12)
SEPT = {"from": "2026-09-01", "to": "2026-09-30"}
THIS_MONTH = {"from": "2026-10-01", "to": "2026-10-12"}
UP_TO_NOW = {"from": "2026-01-01", "to": "2026-10-12"}


def _ev(*data: object, account: str = "acc_001", **args: object) -> Evidence:
    """构造一份与真实链路同口径的证据：账户来自 `list_accounts`，数据带工具参数决定的维度。"""
    ev = Evidence()
    ev.today = TODAY
    accounts = [
        {"id": "acc_001", "type": "demand", "account_no_masked": "****1001"},
        {"id": "acc_002", "type": "savings", "account_no_masked": "****2002"},
    ]
    ev.add_data(accounts)  # 与 `Session._evidence` 一致：账户本身也是数字出处（尾号）
    for acc in accounts:
        ev.add_account(acc)
    scope = from_tool_args({"account_id": account, **args}, known_accounts=("acc_001", "acc_002"))
    for item in data:
        ev.add_data(item, scope=scope)
    return ev


def kinds(reply: str, ev: Evidence) -> list[str]:
    return [i.kind for i in check_reply(reply, ev, success_allowed=False)]


def _month_report() -> dict[str, object]:
    """`bill_report(period="2026-09")` 的返回（`analysis/reports.py:month_report`）。"""
    return {
        "period": "2026-09",
        "from": "2026-09-01",
        "to": "2026-09-30",
        "income": "8000.00",
        "income_count": 1,
        "expense": "3500.00",
        "expense_count": 12,
        "net": "4500.00",
        "expense_by_merchant_category": [
            {"merchant_category": "居住", "total": "3500.00", "count": 1, "share": "100.00%"}
        ],
        "previous_month": {"period": "2026-08", "expense": "4000.00", "change": "-500.00"},
    }


# ---------------- 收入 / 支出对调 ----------------


def test_income_and_expense_in_one_report_cannot_be_swapped() -> None:
    ev = _ev(_month_report(), **SEPT)
    right = "9 月你收入 8,000.00 元、支出 3,500.00 元"
    wrong = "9 月你支出 8,000.00 元、收入 3,500.00 元"
    assert kinds(right, ev) == []
    assert kinds(wrong, ev) == ["mismatched_scope", "mismatched_scope"]


def test_expense_breakdown_must_be_the_expense_side() -> None:
    """分类小计来自支出那一侧：说成收入就是方向错。"""
    ev = _ev(_month_report(), **SEPT)
    assert kinds("9 月居住支出 3,500.00 元", ev) == []
    assert kinds("9 月居住收入 3,500.00 元", ev) == ["mismatched_scope"]


# ---------------- 期间对调 ----------------


def test_two_months_cannot_be_swapped() -> None:
    ev = _ev(
        {"from": "2026-09-01", "to": "2026-09-30", "direction": "支出", "total": "3500.00"},
        {"from": "2026-10-01", "to": "2026-10-12", "direction": "支出", "total": "6123.45"},
    )
    right = "10 月支出 6,123.45 元，9 月支出 3,500.00 元"
    wrong = "10 月支出 3,500.00 元，9 月支出 6,123.45 元"
    assert kinds(right, ev) == []
    assert kinds(wrong, ev) == ["mismatched_scope", "mismatched_scope"]


def test_this_month_cannot_borrow_last_months_number() -> None:
    """最典型的一类：查的是上个月，写成"本月"。"""
    ev = _ev(_month_report(), **SEPT)
    assert kinds("本月支出 3,500.00 元", ev) == ["mismatched_scope"]
    assert kinds("9 月支出 3,500.00 元", ev) == []
    assert kinds("上个月支出 3,500.00 元", ev) == []


def test_year_report_months_cannot_be_swapped() -> None:
    year = {
        "period": "2026",
        "from": "2026-01-01",
        "to": "2026-10-12",
        "income": "195000.00",
        "expense": "64000.00",
        "months": [
            {"month": "2026-09", "income": "8000.00", "expense": "3500.00"},
            {"month": "2026-10", "income": "9000.00", "expense": "4500.00"},
        ],
        "max_expense_month": {"month": "2026-10", "expense": "4500.00"},
    }
    ev = _ev(year, **UP_TO_NOW)
    assert kinds("9 月支出 3,500.00 元，10 月支出 4,500.00 元", ev) == []
    assert kinds("9 月支出 4,500.00 元，10 月支出 3,500.00 元", ev) == [
        "mismatched_scope",
        "mismatched_scope",
    ]


def test_previous_month_block_belongs_to_the_previous_month() -> None:
    """月报里带上月环比：8 月那个数属于 8 月，不算"9 月"的错，也不能被说成 9 月。"""
    ev = _ev(_month_report(), **SEPT)
    assert kinds("上个月支出 3,500.00 元，比 8 月的 4,000.00 元少 500.00 元", ev) == []
    assert kinds("9 月支出 4,000.00 元", ev) == ["mismatched_scope"]


def test_explicit_range_and_last12m_are_matched_by_overlap() -> None:
    """期间按"有重叠"判断，不要求完全相等：答"今年""过去一年"引用年度报告不算错。"""
    ev = _ev(_month_report(), **SEPT)
    assert kinds("2026-09-01 至 2026-09-30 支出 3,500.00 元", ev) == []
    assert kinds("2026 年这一季度支出 3,500.00 元", ev) == []
    year = {"period": "近12个月", "from": "2025-11-01", "to": "2026-10-12", "expense": "64000.00"}
    ev2 = _ev(year, **UP_TO_NOW)
    assert kinds("近 12 个月共支出 64,000.00 元", ev2) == []
    assert kinds("过去一年共支出 64,000.00 元", ev2) == []


# ---------------- 账户对调 ----------------


def _two_accounts() -> Evidence:
    """`bill_summary(account_id="all")`：合并统计 + 分账户小计。"""
    data = {
        "from": "2026-09-01",
        "to": "2026-09-30",
        "direction": "支出",
        "total": "300.00",
        "count": 3,
        "by_account": [
            {"account_id": "acc_001", "expense": "100.00", "expense_count": 1},
            {"account_id": "acc_002", "expense": "200.00", "expense_count": 2},
        ],
    }
    return _ev(data, account="all", **{})  # account=all 的维度由网关按全部账户给


def test_two_accounts_cannot_be_swapped() -> None:
    ev = _two_accounts()
    right = "活期账户支出 100.00 元，储蓄账户支出 200.00 元"
    wrong = "活期账户支出 200.00 元，储蓄账户支出 100.00 元"
    assert kinds(right, ev) == []
    assert kinds(wrong, ev) == ["mismatched_scope", "mismatched_scope"]


def test_account_tail_is_an_account_claim() -> None:
    ev = _two_accounts()
    assert kinds("尾号 1001 的账户支出 200.00 元", ev) == ["mismatched_scope"]
    assert kinds("尾号 2002 的账户支出 200.00 元", ev) == []


def test_merged_total_is_not_bound_to_one_account() -> None:
    """合计本来就跨账户：说"两个账户一共 300 元"不判，说单一账户是这个数才判。"""
    ev = _two_accounts()
    assert kinds("两个账户一共支出 300.00 元", ev) == []
    assert kinds("活期账户支出 300.00 元", ev) == ["mismatched_scope"]


def test_balance_of_the_other_account_is_flagged() -> None:
    ev = Evidence()
    ev.today = TODAY
    ev.add_account({"id": "acc_001", "type": "demand", "account_no_masked": "****1001"})
    ev.add_account({"id": "acc_002", "type": "savings", "account_no_masked": "****2002"})
    scope = from_tool_args({"account_id": "acc_002"}, known_accounts=("acc_001", "acc_002"))
    ev.add_data({"account_no_masked": "****2002", "available": "120000.00"}, scope=scope)
    assert kinds("储蓄账户可用余额 120,000.00 元", ev) == []
    assert kinds("活期账户可用余额 120,000.00 元", ev) == ["mismatched_scope"]


# ---------------- 不能误拦 ----------------


def test_dimension_unknown_is_never_judged() -> None:
    """没有维度的数字（`calc` 的合计、没给时间范围的流水）一律不判：宁可漏，不可误拦。"""
    ev = Evidence()
    ev.today = TODAY
    ev.add_data({"total": "3500.00"})  # 没有账户 / 期间 / 方向
    assert kinds("本月支出 3,500.00 元", ev) == []


def test_calc_result_inherits_the_scope_of_its_inputs() -> None:
    """同一期间、同一方向的输入算出来的合计仍是那一期那一侧的；跨期的合计则无从判断。"""
    summary = {
        "from": "2026-09-01",
        "to": "2026-09-30",
        "direction": "支出",
        "total": "5000.00",
        "groups": [
            {"merchant_category": "居住", "total": "3500.00", "count": 1},
            {"merchant_category": "餐饮", "total": "1500.00", "count": 3},
        ],
    }
    ev = _ev(summary, **SEPT)
    ev.add_calc([Decimal("3500.00"), Decimal("1500.00")], [Decimal("5000.00")])
    assert kinds("9 月支出 5,000.00 元", ev) == []
    assert kinds("10 月支出 5,000.00 元", ev) == ["mismatched_scope"]
    # 跨期的合计（9 月的 3,500 + 8 月的 4,000）：维度无从判断，不判
    ev.add_calc([Decimal("3500.00"), Decimal("4000.00")], [Decimal("7500.00")])
    assert kinds("9 月支出 7,500.00 元", ev) == []


def test_threshold_dates_and_own_tail_are_not_amounts() -> None:
    ev = _ev(_month_report(), **SEPT)
    assert kinds("9 月超过 4,000.00 元的支出没有", ev) == []
    assert kinds("9 月（2026-09-01 至 2026-09-30）支出 3,500.00 元", ev) == []
    assert kinds("活期账户（尾号1001）9 月支出 3,500.00 元", ev) == []


def test_same_number_in_two_periods_is_not_flagged() -> None:
    """同一个数在两个期间都出现过：哪一期都对得上。"""
    ev = _ev(
        {"from": "2026-09-01", "to": "2026-09-30", "direction": "支出", "total": "3500.00"},
        {"from": "2026-10-01", "to": "2026-10-12", "direction": "支出", "total": "3500.00"},
    )
    assert kinds("9 月支出 3,500.00 元，10 月支出也是 3,500.00 元", ev) == []


def test_payee_tail_is_not_an_account_claim() -> None:
    """收款人的尾号不是本人账户：不构成账户声明，也不该被当成账户去判。"""
    ev = _ev({"counterparty": "李四", "memo": "尾号5678", "amount": "500.00"}, **SEPT)
    assert kinds("9 月给李四（尾号5678）转了 500.00 元", ev) == []


def test_bare_month_needs_the_bank_today() -> None:
    """没有银行今天的证据（例如某些单测）不解析"本月"这类相对期间，只认写死的年月。"""
    ev = Evidence()
    ev.add_data(
        {"from": "2026-09-01", "to": "2026-09-30", "direction": "支出", "total": "3500.00"},
        scope=from_tool_args({"from": "2026-09-01", "to": "2026-09-30"}),
    )
    assert kinds("本月支出 3,500.00 元", ev) == []
    assert kinds("2026-10 支出 3,500.00 元", ev) == ["mismatched_scope"]


# ---------------- 解析层 ----------------


@pytest.mark.parametrize(
    ("clause", "direction"),
    [("本月支出 1,000 元", "out"), ("上月收入 1,000 元", "in")],
)
def test_direction_claim(clause: str, direction: str | None) -> None:
    claim = claim_for(clause, today=TODAY, evidence=Evidence())
    assert claim is not None
    assert claim.direction == direction


def test_ambiguous_direction_is_not_a_claim() -> None:
    """一句话里收入和支出都提到（"收入减支出"）：分不清是哪一侧，不判。"""
    assert claim_for("收入减支出 1,000 元", today=TODAY, evidence=Evidence()) is None


def test_claim_resolves_relative_periods() -> None:
    claim = claim_for("上个月支出 3,500 元", today=TODAY, evidence=Evidence())
    assert claim is not None and claim.periods == ((date(2026, 9, 1), date(2026, 9, 30)),)


def test_scope_narrows_on_the_records_own_keys() -> None:
    base = Scope(accounts=frozenset({"acc_001"}), direction="out")
    narrowed = base.narrow({"month": "2026-08", "expense": "4000.00"})
    assert narrowed.start == date(2026, 8, 1) and narrowed.end == date(2026, 8, 31)
    assert narrowed.accounts == frozenset({"acc_001"}) and narrowed.direction == "out"
    day = base.narrow({"occurred_at": "2026-09-09T10:00:00+01:00", "direction": "in"})
    assert day.start == day.end == date(2026, 9, 9) and day.direction == "in"


def test_from_tool_args_reads_all_accounts() -> None:
    scope = from_tool_args(
        {"account_id": "all", "from": "2026-09-01", "to": "2026-09-30"},
        known_accounts=("acc_001", "acc_002"),
    )
    assert scope is not None
    assert scope.accounts == frozenset({"acc_001", "acc_002"})
    assert (scope.start, scope.end) == (date(2026, 9, 1), date(2026, 9, 30))
    assert from_tool_args({}) is None

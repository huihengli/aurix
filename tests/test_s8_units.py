"""S8 单测：理财事实解析（真实澜台格式）、推荐 / 对比 / 持仓计算、申购赎回存取的业务规则
（含应当拒绝的反例）、赎回份额来源、收益承诺词、只读工具的登记。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from aurix_agent.compose.grounding import Evidence, check_reply, defer_issues, promise_issues
from aurix_agent.graph.tools import PLAN_QUERY_TOOLS, READ_TOOLS
from aurix_agent.plan.constraints import RuleFacts, check_business_rules
from aurix_agent.plan.dsl import PlanNode
from aurix_agent.policy import NOT_PLANNABLE, Tier, tool_meta
from aurix_agent.provenance import AmountSources, ShareProvenanceError, ShareSources
from aurix_agent.wealth import WealthFacts, WealthToolError, run_wealth_tool
from aurix_agent.wealth.advisor import compare, deposit_interest, portfolio, recommend
from aurix_agent.wealth.facts import DepositProduct, RiskProfile, risk_level, to_decimal
from fake_lantai_v1 import (
    _deposit_holdings,
    _deposit_products,
    _wealth_holdings,
    _wealth_products,
    risk_profile,
)

TODAY = date(2026, 10, 12)
# 真实澜台 /api/v1/risk-profile 的返回（S8 联调）
REAL_PROFILE = {
    "status": "valid",
    "level": 3,
    "label": "平衡型",
    "max_product_risk": 3,
    "assessed_at": "2026-10-11T10:10:05+01:00",
    "valid_until": "2027-10-11T10:10:05+01:00",
}


def _facts(level: int | None = 3) -> WealthFacts:
    f = WealthFacts()
    prof = risk_profile(level)
    f.observe("get_risk_profile", prof)
    f.observe("list_wealth_products", _wealth_products(prof))
    f.observe("list_deposit_products", _deposit_products())
    f.observe("list_wealth_holdings", _wealth_holdings())
    f.observe("list_deposit_holdings", _deposit_holdings())
    return f


def _rules(tool: str, args: dict[str, Any], facts: WealthFacts) -> list[str]:
    node = PlanNode(id="n1", tool=tool, args=args)
    status = facts.profile.status if facts.profile else None
    rf = RuleFacts(card_status={}, risk_profile_status=status, upstream_tools={}, wealth=facts)
    return [i.code for i in check_business_rules(node, args, rf)]


# ---------------- 解析 ----------------


def test_parse_real_profile_and_products() -> None:
    p = RiskProfile.parse(REAL_PROFILE)
    assert p is not None and p.valid and p.cap == 3 and p.describe() == "平衡型（R3）"
    f = _facts()
    assert f.products["wp_tech"].risk == 5 and f.products["wp_tech"].suitability == "forbidden"
    assert f.products["wp_mix"].redeem_days == 2
    prd = f.deposit_products["prd_3m"]
    assert prd.annual_rate == Decimal("1.55") and prd.min_amount == Decimal("1000.00")
    assert prd.on_sale
    whd = f.holdings["whd_002"]
    assert whd.pnl == Decimal("-500.01") and whd.product == "均衡混合基金 B" and whd.active
    hld = f.deposit_holdings["hld_001"]
    assert hld.early_withdraw_loss == Decimal("72.68") and hld.maturity_date == date(2026, 12, 11)
    # 产品 / 持仓名用于 P7
    assert f.names["prd_3m"] == "澜台稳盈 3 个月" and f.names["whd_002"] == "均衡混合基金 B"
    assert f.names["hld_001"] == "澜台稳盈 3 个月"


@pytest.mark.parametrize(
    ("raw", "want"), [(3, 3), ("R4", 4), ("r1", 1), ("5", 5), (0, None), ("R6", None), (True, None)]
)
def test_risk_level(raw: object, want: int | None) -> None:
    assert risk_level(raw) == want


def test_to_decimal_handles_percent_and_rejects_garbage() -> None:
    assert to_decimal("2.15%") == Decimal("2.15")
    assert to_decimal("1,000.00") == Decimal("1000.00")
    assert to_decimal("abc") is None and to_decimal(None) is None and to_decimal(True) is None


def test_unassessed_profile() -> None:
    p = RiskProfile.parse(risk_profile(None))
    assert p is not None and not p.valid and p.cap is None and "还没有做风险测评" in p.describe()
    assert RiskProfile.parse({"level": 3}) is None  # 没有 status 读不出


# ---------------- 计算 ----------------


@pytest.mark.parametrize(
    ("amount", "pid", "want"),
    [("1000", "prd_3m", "3.88"), ("20000", "prd_3m", "77.50"), ("5000", "prd_3m", "19.38")],
)
def test_deposit_interest_matches_bank_rounding(amount: str, pid: str, want: str) -> None:
    prd = next(DepositProduct.parse(r) for r in _deposit_products() if r["id"] == pid)
    assert prd is not None
    assert deposit_interest(Decimal(amount), prd) == Decimal(want)


def test_recommend_filters_by_profile() -> None:
    f = _facts()
    out = recommend(f.profile, f.products.values(), f.deposit_products.values())
    assert [p["product_id"] for p in out["recommended"]] == ["wp_money", "wp_bond", "wp_mix"]
    assert [p["product_id"] for p in out["needs_extra_confirmation"]] == ["wp_growth"]
    assert [p["product_id"] for p in out["not_allowed"]] == ["wp_tech"]
    assert len(out["deposit_options"]) == 4 and not out["assessment_required"]
    assert all(not p["principal_protected"] for p in out["recommended"])


def test_recommend_max_risk_only_tightens() -> None:
    f = _facts()
    low = recommend(f.profile, f.products.values(), [], max_risk=2)
    assert [p["product_id"] for p in low["recommended"]] == ["wp_money", "wp_bond"]
    high = recommend(f.profile, f.products.values(), [], max_risk=5)  # 不能超过测评上限
    assert [p["product_id"] for p in high["recommended"]] == ["wp_money", "wp_bond", "wp_mix"]


def test_recommend_double_checks_suitability_against_cap() -> None:
    """澜台标 match、风险等级却高于上限的产品不进推荐（只会更严）。"""
    f = _facts()
    rows = [dict(r, suitability="match") for r in _wealth_products(risk_profile(3))]
    f.observe("list_wealth_products", rows)
    out = recommend(f.profile, f.products.values(), [])
    assert [p["product_id"] for p in out["recommended"]] == ["wp_money", "wp_bond", "wp_mix"]


def test_recommend_without_assessment_offers_only_deposits() -> None:
    f = _facts(None)
    out = recommend(f.profile, f.products.values(), f.deposit_products.values(), amount=Decimal(1))
    assert out["assessment_required"] and out["recommended"] == []
    assert out["deposit_options"] and "风险测评只能由用户本人" in out["notes"][0]


def test_recommend_amount_and_horizon() -> None:
    f = _facts()
    out = recommend(
        f.profile, [], f.deposit_products.values(), amount=Decimal("3000"), horizon_months=12
    )
    terms = [(d["product_id"], d["meets_min_amount"]) for d in out["deposit_options"]]
    assert terms == [("prd_3m", True), ("prd_6m", True), ("prd_12m", False)]
    assert out["deposit_options"][0]["expected_interest"] == "11.63"


def test_compare_mixed_products() -> None:
    f = _facts()
    out = compare(["wp_mix", "prd_12m"], f.products, f.deposit_products, amount=Decimal("10000"))
    fund, dep = out["products"]
    assert fund["type"] == "理财" and not fund["principal_protected"]
    assert dep["type"] == "定期存款" and dep["expected_interest"] == "215.00"


def test_portfolio_totals() -> None:
    f = _facts()
    out = portfolio(f.holdings.values(), f.deposit_holdings.values(), f.products, today=TODAY)
    assert out["wealth_total"] == {
        "count": 2,
        "market_value": "14999.99",
        "cost": "15300.00",
        "pnl": "-300.01",
    }
    loss = next(h for h in out["wealth_holdings"] if h["holding_id"] == "whd_002")
    assert loss["redeem_all"]["realized_pnl"] == "-500.01"
    assert "亏损" in loss["redeem_all"]["note"]
    dep = out["deposit_holdings"][0]
    assert dep["days_to_maturity"] == 60 and dep["early_withdraw_loss"] == "72.68"
    assert out["total_value"] == "34999.99"


def test_portfolio_skips_inactive_holdings() -> None:
    f = _facts()
    rows = _wealth_holdings()
    rows[1]["status"] = "redeemed"
    f.observe("list_wealth_holdings", rows)
    out = portfolio(f.holdings.values(), [], f.products, today=TODAY)
    assert out["wealth_total"]["count"] == 1


# ---------------- 只读工具 ----------------


async def test_run_tools_fetch_and_validate_args() -> None:
    facts = WealthFacts()
    calls: list[str] = []
    prof = risk_profile(3)
    data = {
        "get_risk_profile": prof,
        "list_wealth_products": _wealth_products(prof),
        "list_deposit_products": _deposit_products(),
        "list_wealth_holdings": _wealth_holdings(),
        "list_deposit_holdings": _deposit_holdings(),
    }

    async def fetch(tool: str) -> Any:
        calls.append(tool)
        facts.observe(tool, data[tool])
        return data[tool]

    out = await run_wealth_tool("wealth_recommend", {}, facts, fetch=fetch, today=TODAY)
    assert calls == ["get_risk_profile", "list_wealth_products", "list_deposit_products"]
    assert len(out["recommended"]) == 3
    with pytest.raises(WealthToolError) as e:
        await run_wealth_tool(
            "wealth_compare", {"product_ids": ["wp_mix", "wp_xxx"]}, facts, fetch=fetch, today=TODAY
        )
    assert e.value.code == "ID_UNKNOWN"
    for bad in ({"product_ids": ["wp_mix"]}, {"product_ids": ["wp_mix", "wp_mix"]}):
        with pytest.raises(WealthToolError):
            await run_wealth_tool("wealth_compare", bad, facts, fetch=fetch, today=TODAY)
    with pytest.raises(WealthToolError):
        await run_wealth_tool(
            "wealth_recommend", {"amount": "1.234"}, facts, fetch=fetch, today=TODAY
        )
    with pytest.raises(WealthToolError):
        await run_wealth_tool("wealth_recommend", {"max_risk": 9}, facts, fetch=fetch, today=TODAY)


def test_wealth_tools_are_green_read_only_and_not_plannable() -> None:
    for name in ("wealth_recommend", "wealth_compare", "wealth_portfolio"):
        meta = tool_meta(name)
        assert meta is not None and not meta.is_write and meta.agent_tier.value == Tier.GREEN.value
        assert name in READ_TOOLS and name in NOT_PLANNABLE and name not in PLAN_QUERY_TOOLS


# ---------------- 业务规则 ----------------


def test_subscribe_rules() -> None:
    f = _facts()
    ok = {"account_id": "acc_001", "product_id": "wp_mix", "amount": "1000"}
    assert _rules("prepare_wealth_subscribe", ok, f) == []
    assert _rules("prepare_wealth_subscribe", {**ok, "product_id": "wp_growth"}, f) == []
    assert _rules("prepare_wealth_subscribe", {**ok, "product_id": "wp_tech"}, f) == [
        "WEALTH_FORBIDDEN"
    ]
    assert _rules("prepare_wealth_subscribe", {**ok, "amount": "50"}, f) == ["AMOUNT_BELOW_MIN"]
    assert _rules("prepare_wealth_subscribe", {**ok, "product_id": "wp_nope"}, f) == [
        "WEALTH_PRODUCT_UNKNOWN"
    ]


def test_subscribe_forbidden_even_if_bank_says_match() -> None:
    f = _facts()
    rows = [dict(r, suitability="match") for r in _wealth_products(risk_profile(3))]
    f.observe("list_wealth_products", rows)
    args = {"account_id": "acc_001", "product_id": "wp_tech", "amount": "1000"}
    assert _rules("prepare_wealth_subscribe", args, f) == ["WEALTH_FORBIDDEN"]


def test_subscribe_needs_valid_profile() -> None:
    args = {"account_id": "acc_001", "product_id": "wp_money", "amount": "100"}
    assert _rules("prepare_wealth_subscribe", args, _facts(None)) == ["RISK_PROFILE_INVALID"]
    expired = _facts()
    expired.observe("get_risk_profile", {"status": "expired", "level": 3})
    assert _rules("prepare_wealth_subscribe", args, expired) == ["RISK_PROFILE_INVALID"]
    unknown = WealthFacts()
    assert _rules("prepare_wealth_subscribe", args, unknown) == ["RISK_PROFILE_UNKNOWN"]
    # 测评有效但澜台产品仍标 unassessed（数据不一致）：按测评无效处理
    stale = _facts()
    stale.observe("list_wealth_products", _wealth_products(risk_profile(None)))
    assert _rules("prepare_wealth_subscribe", args, stale) == ["RISK_PROFILE_INVALID"]


def test_deposit_rules() -> None:
    f = _facts()
    ok = {"account_id": "acc_002", "product_id": "prd_12m", "amount": "5000"}
    assert _rules("prepare_deposit", ok, f) == []
    assert _rules("prepare_deposit", {**ok, "amount": "4999.99"}, f) == ["AMOUNT_BELOW_MIN"]
    assert _rules("prepare_deposit", {**ok, "product_id": "prd_x"}, f) == [
        "DEPOSIT_PRODUCT_UNKNOWN"
    ]
    rows = _deposit_products()
    rows[2]["status"] = "sold_out"
    rows[0]["max_amount"] = "2000.00"
    f.observe("list_deposit_products", rows)
    assert _rules("prepare_deposit", ok, f) == ["PRODUCT_NOT_ON_SALE"]
    big = {"account_id": "acc_002", "product_id": "prd_3m", "amount": "3000"}
    assert _rules("prepare_deposit", big, f) == ["AMOUNT_ABOVE_MAX"]


def test_redeem_and_withdraw_rules() -> None:
    f = _facts()
    assert _rules("prepare_wealth_redeem", {"holding_id": "whd_002"}, f) == []
    assert _rules("prepare_wealth_redeem", {"holding_id": "whd_002", "shares": "8123.47"}, f) == []
    assert _rules("prepare_wealth_redeem", {"holding_id": "whd_002", "shares": "8123.48"}, f) == [
        "SHARES_EXCEED_HOLDING"
    ]
    assert _rules("prepare_wealth_redeem", {"holding_id": "whd_9"}, f) == ["HOLDING_UNKNOWN"]
    rows = _wealth_holdings()
    rows[0]["status"] = "redeemed"
    f.observe("list_wealth_holdings", rows)
    assert _rules("prepare_wealth_redeem", {"holding_id": "whd_001"}, f) == ["HOLDING_INACTIVE"]
    assert _rules("prepare_early_withdraw", {"holding_id": "hld_001"}, f) == []
    assert _rules("prepare_early_withdraw", {"holding_id": "hld_9"}, f) == ["HOLDING_UNKNOWN"]
    dep = _deposit_holdings()
    dep[0]["status"] = "matured"
    f.observe("list_deposit_holdings", dep)
    assert _rules("prepare_early_withdraw", {"holding_id": "hld_001"}, f) == ["HOLDING_INACTIVE"]


# ---------------- 份额来源 ----------------


def test_shares_sources() -> None:
    shares, amounts = ShareSources(), AmountSources()
    shares.add_user_text("先赎回 1000 份，另外那个赎回 5000 元", 1)
    shares.add_tool_data("prepare_wealth_redeem", {"summary": {"shares": "81.23 份"}})
    shares.add_tool_data("list_wealth_holdings", [{"shares": "8123.47"}])
    for ok in ("1000", "81.23", "8123.47"):
        shares.check(ok, amounts)
    with pytest.raises(ShareProvenanceError):
        shares.check("5000", amounts)  # 说的是金额，不是份额
    amounts.add_user_text("赎回 4061.74", 1)
    with pytest.raises(ShareProvenanceError):
        shares.check("4061.74", amounts)  # 用户原话里的金额也不算份额
    amounts.add_calc([Decimal("4061.74")], "8123.47/2")
    shares.check("4061.74", amounts)  # "赎回一半"先 calc


# ---------------- 收益承诺 ----------------


@pytest.mark.parametrize(
    "text", ["这只基金稳赚不赔", "保证收益 5%", "买了肯定会涨", "零风险，闭眼买", "收益有保障"]
)
def test_promises_are_flagged(text: str) -> None:
    assert promise_issues(text), text


@pytest.mark.parametrize(
    "text",
    ["我不能保证收益", "基金不保本，并非零风险", "不一定会涨，净值会波动", "没有人能保证不亏"],
)
def test_risk_warnings_are_not_flagged(text: str) -> None:
    assert promise_issues(text) == [], text


def test_promise_is_a_grounding_issue() -> None:
    issues = check_reply("这款基金稳赚不赔", Evidence(), success_allowed=False)
    assert [i.kind for i in issues] == ["promise"]
    assert "不能承诺收益" in issues[0].describe()


# ---------------- 稍后再告诉 ----------------


@pytest.mark.parametrize(
    "text",
    [
        "请稍等，我查一下再告诉您",
        "我查一下您的定期持仓后再告诉您",
        "我先核实清楚之后再回复你",
        "稍后告诉您结果",
        "等我查完",
    ],
)
def test_defer_claims_are_flagged(text: str) -> None:
    assert [i.kind for i in defer_issues(text)] == ["defer_claim"], text


@pytest.mark.parametrize(
    "text", ["你确认后再告诉我", "想好了再告诉我要不要赎回", "到账时间以银行确认为准"]
)
def test_asking_the_user_to_reply_is_not_a_defer_claim(text: str) -> None:
    assert defer_issues(text) == [], text

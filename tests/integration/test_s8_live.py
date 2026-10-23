"""S8 对本地澜台的联调：理财事实的真实格式、推荐 / 对比 / 持仓在真实数据上的计算，以及 P7 绑定产品名
的前提（操作摘要里的 `product` 就是产品列表 / 持仓里的名称）。

只用 Agent 令牌；prepare 出来的操作由夹具在用例结束时取消，不改余额与持仓。测试1 的测评、产品、
定期种子数据不变的部分严格断言，持仓、余额只断言结构与自洽。加 `-rP` 可以看到打印内容：
    LANTAI_IT=1 .venv/Scripts/python -m pytest tests/integration/test_s8_live.py -rP
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from test_lantai_v1_live import call, fresh_ctx, prepare

from aurix_agent.bank import BankClient
from aurix_agent.wealth import WealthFacts, run_wealth_tool
from aurix_agent.wealth.advisor import deposit_interest


async def _facts(bank: BankClient) -> WealthFacts:
    facts = WealthFacts()
    for tool in (
        "get_risk_profile",
        "list_wealth_products",
        "list_deposit_products",
        "list_wealth_holdings",
        "list_deposit_holdings",
    ):
        facts.observe(tool, await call(bank, tool))
    return facts


async def _today(bank: BankClient) -> Any:
    return datetime.fromisoformat((await call(bank, "get_bank_time"))["now"]).date()


async def test_real_wealth_facts_parse(bank: BankClient) -> None:
    f = await _facts(bank)
    assert f.profile is not None and f.profile.valid
    assert (f.profile.level, f.profile.cap, f.profile.label) == (3, 3, "平衡型")
    risks = {pid: (p.risk, p.suitability) for pid, p in f.products.items()}
    assert risks == {
        "wp_money": (1, "match"),
        "wp_bond": (2, "match"),
        "wp_mix": (3, "match"),
        "wp_growth": (4, "mismatch"),
        "wp_tech": (5, "forbidden"),
    }
    assert all(p.nav and p.min_amount and p.redeem_days is not None for p in f.products.values())
    assert set(f.deposit_products) == {"prd_3m", "prd_6m", "prd_12m", "prd_36m"}
    for d in f.deposit_products.values():
        assert d.on_sale and d.annual_rate and d.term_months and d.min_amount, d
    for h in f.holdings.values():
        print("理财持仓：", h)
        assert h.product and h.shares is not None and h.market_value is not None
    for dh in f.deposit_holdings.values():
        print("定期持有：", dh)
        assert dh.product and dh.principal is not None


async def test_wealth_tools_on_real_data(bank: BankClient) -> None:
    facts = WealthFacts()
    today = await _today(bank)

    async def fetch(tool: str) -> Any:
        data = await call(bank, tool)
        facts.observe(tool, data)
        return data

    rec = await run_wealth_tool(
        "wealth_recommend", {"amount": "10000"}, facts, fetch=fetch, today=today
    )
    assert [p["product_id"] for p in rec["recommended"]] == ["wp_money", "wp_bond", "wp_mix"]
    assert [p["product_id"] for p in rec["not_allowed"]] == ["wp_tech"]
    cmp = await run_wealth_tool(
        "wealth_compare",
        {"product_ids": ["wp_mix", "prd_12m"], "amount": "10000"},
        facts,
        fetch=fetch,
        today=today,
    )
    dep = cmp["products"][1]
    want = deposit_interest(Decimal("10000"), facts.deposit_products["prd_12m"])
    assert dep["expected_interest"] == f"{want}", dep
    port = await run_wealth_tool("wealth_portfolio", {}, facts, fetch=fetch, today=today)
    print("持仓概览：", port["wealth_total"], port["deposit_total"], port["total_value"])
    active = [h for h in facts.holdings.values() if h.active]
    assert port["wealth_total"]["count"] == len(active)
    total = sum((h.pnl or Decimal(0) for h in active), Decimal(0))
    assert Decimal(port["wealth_total"]["pnl"]) == total


async def test_deposit_interest_matches_bank_confirm_box(bank: BankClient) -> None:
    """本地算的定期利息与澜台 prepare 摘要里的 expected_interest 一致（同样的四舍五入）。"""
    f = await _facts(bank)
    op = await prepare(
        bank,
        "prepare_deposit",
        {"account_id": "acc_001", "product_id": "prd_3m", "amount": "1000"},
        context=fresh_ctx(),
    )
    local = deposit_interest(Decimal("1000"), f.deposit_products["prd_3m"])
    assert op.summary["expected_interest"] == f"{local}", op.summary


async def test_summary_product_is_the_product_name(bank: BankClient) -> None:
    """P7 绑定产品名的前提：申购、赎回、存定期、提前支取的摘要 `product` 与列表里的名称逐字一致。"""
    f = await _facts(bank)
    sub = await prepare(
        bank,
        "prepare_wealth_subscribe",
        {"account_id": "acc_001", "product_id": "wp_mix", "amount": "100"},
        context=fresh_ctx(),
    )
    assert sub.summary["product"] == f.names["wp_mix"], sub.summary
    dep = await prepare(
        bank,
        "prepare_deposit",
        {"account_id": "acc_001", "product_id": "prd_6m", "amount": "1000"},
        context=fresh_ctx(),
    )
    assert dep.summary["product"] == f.names["prd_6m"], dep.summary
    active = [h for h in f.holdings.values() if h.active and h.shares and h.shares >= 1]
    if active:
        red = await prepare(
            bank,
            "prepare_wealth_redeem",
            {"holding_id": active[0].id, "shares": "1.00"},
            context=fresh_ctx(),
        )
        assert red.summary["product"] == f.names[active[0].id], red.summary
    held = [h for h in f.deposit_holdings.values() if h.active]
    if held:
        wd = await prepare(
            bank, "prepare_early_withdraw", {"holding_id": held[0].id}, context=fresh_ctx()
        )
        assert wd.summary["product"] == f.names[held[0].id], wd.summary
        assert "EARLY_WITHDRAW_LOSS" in {r.code for r in wd.risk.reasons}

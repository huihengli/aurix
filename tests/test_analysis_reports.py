"""账单分析的确定性部分：流水缓存分页、分类统计、月报 / 年报、异常识别（14 个月演示流水上核对）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from aurix_agent.analysis import cache as cache_mod
from aurix_agent.analysis.cache import AnalysisError, Txn, TxnCache, parse_txn
from aurix_agent.analysis.reports import find_anomalies, month_report, summary, year_report
from aurix_agent.analysis.tools import BillAnalyst
from aurix_common.clock import FixedClock
from executor_harness import T0
from scenario_bank import BIG_PURCHASE_ID, NIGHT_OVERSEAS_ID, ScenarioLantai

TODAY = T0.date()


def _bank() -> ScenarioLantai:
    return ScenarioLantai(FixedClock(T0))


def _rows(b: ScenarioLantai) -> list[Txn]:
    return sorted((t for r in b.transactions if (t := parse_txn(r))), key=lambda t: t.occurred_at)


def _fetcher(b: ScenarioLantai) -> Any:
    """按澜台的分页规则（倒序、next_cursor）从假澜台取一页。"""

    async def fetch(args: dict[str, Any]) -> Any:
        q = {k: str(v) for k, v in args.items() if k != "account_id"}
        return b._transactions(args["account_id"], q).json()["data"]

    return fetch


def _sum(b: ScenarioLantai, pred: Any) -> Decimal:
    return sum((Decimal(t["amount"]) for t in b.transactions if pred(t)), Decimal("0"))


async def test_cache_pages_through_the_whole_window_once_per_turn() -> None:
    b = _bank()
    c = TxnCache()
    w = await c.window("acc_001", date(2025, 9, 1), TODAY, _fetcher(b))
    assert len(w.rows) == len(b.transactions) and not w.truncated
    pages = -(-len(b.transactions) // cache_mod.PAGE_SIZE)
    assert c.fetches == pages
    sub = await c.window("acc_001", date(2026, 9, 1), date(2026, 9, 30), _fetcher(b))
    assert all(t.month == "2026-09" for t in sub.rows) and c.fetches == pages  # 命中缓存，不再拉
    c.clear()
    await c.window("acc_001", date(2026, 9, 1), date(2026, 9, 30), _fetcher(b))
    assert c.fetches == pages + 1


async def test_cache_marks_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache_mod, "MAX_PAGES", 2)
    w = await TxnCache().window("acc_001", date(2025, 9, 1), TODAY, _fetcher(_bank()))
    assert w.truncated and len(w.rows) == 2 * cache_mod.PAGE_SIZE


async def test_cache_rejects_overlong_or_reversed_ranges() -> None:
    c = TxnCache()
    with pytest.raises(AnalysisError) as e:
        await c.window("acc_001", date(2024, 1, 1), TODAY, _fetcher(_bank()))
    assert e.value.code == "DATE_RANGE_TOO_LONG"
    with pytest.raises(AnalysisError):
        await c.window("acc_001", TODAY, date(2026, 1, 1), _fetcher(_bank()))


def test_summary_by_merchant_category_matches_raw_sum() -> None:
    b = _bank()
    s = summary(
        _rows(b),
        start=date(2026, 9, 1),
        end=date(2026, 9, 30),
        direction="out",
        group_by="merchant_category",
    )
    in_sept = lambda t: t["occurred_at"].startswith("2026-09") and t["direction"] == "out"  # noqa: E731
    assert Decimal(s["total"]) == _sum(b, in_sept)
    food = next(g for g in s["groups"] if g["merchant_category"] == "餐饮")
    assert Decimal(food["total"]) == _sum(
        b, lambda t: in_sept(t) and t["merchant_category"] == "餐饮"
    )
    assert food["count"] == 6
    assert sum(Decimal(g["total"]) for g in s["groups"]) == Decimal(s["total"])


def test_month_report_and_comparison() -> None:
    r = month_report(_rows(_bank()), "2026-09", TODAY)
    assert r["income"] == "15000.00"
    assert Decimal(r["net"]) == Decimal(r["income"]) - Decimal(r["expense"])
    prev = month_report(_rows(_bank()), "2026-08", TODAY)
    assert r["previous_month"]["expense"] == prev["expense"]
    assert Decimal(r["previous_month"]["change"]) == Decimal(r["expense"]) - Decimal(
        prev["expense"]
    )
    assert "note" not in r
    assert "note" in month_report(_rows(_bank()), "2026-10", TODAY)  # 本月未结束


def test_year_report_months_add_up() -> None:
    r = year_report(_rows(_bank()), start=date(2025, 11, 1), end=TODAY, period="近12个月")
    assert len(r["months"]) == 12
    assert sum(Decimal(m["expense"]) for m in r["months"]) == Decimal(r["expense"])
    assert r["max_expense_month"]["month"] == "2026-06"  # 大额消费那个月
    assert r["top_expenses"][0]["id"] == BIG_PURCHASE_ID


def test_anomalies_find_exactly_the_seeded_ones() -> None:
    a = find_anomalies(_rows(_bank()), start=date(2025, 9, 1), end=TODAY)
    ids = [i["id"] for i in a["items"]]
    assert ids == [BIG_PURCHASE_ID, NIGHT_OVERSEAS_ID]
    night = a["items"][1]["reasons"]
    assert any(x.startswith("夜间交易") for x in night) and "境外商户" in night
    assert any(x.startswith("大额") for x in a["items"][0]["reasons"])


def test_rent_and_transfers_are_not_consumption_anomalies() -> None:
    a = find_anomalies(_rows(_bank()), start=date(2025, 9, 1), end=TODAY)
    assert all(i["category"] == "消费" for i in a["items"])


async def test_analyst_validates_arguments() -> None:
    an = BillAnalyst(TxnCache())
    fetch = _fetcher(_bank())
    for args, code in (
        ({"account_id": "acc_001", "period": "去年"}, "ARG_INVALID"),
        ({"account_id": "acc_001", "period": "2026-13"}, "ARG_INVALID"),
        ({"account_id": "acc_001", "period": "2027-01"}, "DATE_RANGE_INVALID"),
    ):
        with pytest.raises(AnalysisError) as e:
            await an.run("bill_report", args, today=TODAY, fetch=fetch)
        assert e.value.code == code
    bad = {"account_id": "acc_001", "from": "上个月", "to": "2026-10-12"}
    with pytest.raises(AnalysisError) as e:
        await an.run("bill_summary", bad, today=TODAY, fetch=fetch)
    assert e.value.code == "DATE_INVALID"


def test_transfers_and_wealth_tagged_as_other_are_not_consumption() -> None:
    """有的流水类别不细：转账、理财申购也记成 other，按商户品类再排除，不当成大额消费。"""
    b = _bank()
    for i, (mc, amount) in enumerate((("转账", "9000.00"), ("理财", "10000.00"))):
        b.transactions.append(
            b._txn(
                f"txn_x{i}", "2026-10-05T10:00:00+01:00", "out", amount, mc, "", counterparty="X"
            )
        )
    a = find_anomalies(_rows(b), start=date(2026, 10, 1), end=TODAY)
    assert a["items"] == []


def test_night_spending_alone_is_only_counted() -> None:
    """真实演示数据里 0~6 点的小额消费有上百笔：单独的夜间只计数，和其它信号一起才列出。"""
    b = _bank()
    b.transactions.append(
        b._txn(
            "txn_n1",
            "2026-10-05T02:30:00+01:00",
            "out",
            "38.00",
            "餐饮",
            "宵夜",
            counterparty="澜小馆",
        )
    )
    a = find_anomalies(_rows(b), start=date(2026, 10, 1), end=TODAY)
    assert a["items"] == [] and a["night_only_count"] == 1
    year = find_anomalies(_rows(b), start=date(2025, 9, 1), end=TODAY)
    night = next(i for i in year["items"] if i["id"] == NIGHT_OVERSEAS_ID)
    assert night["reasons"][0].startswith("夜间交易") and "境外商户" in night["reasons"]


def test_transfers_without_merchant_category_group_under_their_category() -> None:
    """真实澜台：转账是 category=transfer、没有商户品类。按品类统计时归到"转账"，不是"未分类"。"""
    s = summary(
        _rows(_bank()),
        start=date(2026, 9, 1),
        end=date(2026, 9, 30),
        direction="out",
        group_by="merchant_category",
    )
    names = {g["merchant_category"] for g in s["groups"]}
    assert "转账" in names and "未分类" not in names


def _multi_bank() -> ScenarioLantai:
    """两个账户都有 9 月支出：合并统计与"各账户分别多少"都由代码算好，模型不用跨账户相加。"""
    b = _bank()
    for i, (day, amount, cat) in enumerate((("09", "800.00", "购物"), ("21", "1200.00", "购物"))):
        b.transactions.append(
            b._txn(
                f"txn_sav{i}",
                f"2026-09-{day}T10:00:00+01:00",
                "out",
                amount,
                cat,
                "储蓄账户消费",
                counterparty="澜选家电",
                account_id="acc_002",
            )
        )
    return b


async def test_all_accounts_merges_totals_and_shares() -> None:
    """account_id=all：合计、占比、各账户小计一次算好（审计 trc_3176a7ca545c61ac 里用户问的正是
    "两个账户一共花了多少"，之前只能由模型自己跨账户相加，算错就被溯源打回、整段回答落到兜底）。"""
    b = _multi_bank()
    run = await BillAnalyst(TxnCache()).run(
        "bill_summary",
        {"account_id": "all", "from": "2026-09-01", "to": "2026-09-30"},
        today=TODAY,
        fetch=_fetcher(b),
        accounts=("acc_001", "acc_002"),
    )
    data = run.data
    sept_out = lambda t: t["occurred_at"].startswith("2026-09") and t["direction"] == "out"  # noqa: E731
    assert Decimal(data["total"]) == _sum(b, sept_out)  # 两个账户合起来
    assert data["accounts"] == ["acc_001", "acc_002"]
    per = {a["account_id"]: a for a in data["by_account"]}
    assert Decimal(per["acc_002"]["expense"]) == Decimal("2000.00")
    assert Decimal(per["acc_001"]["expense"]) + Decimal(per["acc_002"]["expense"]) == Decimal(
        data["total"]
    )
    # 占比按合并后的总额算：储蓄账户那 2,000.00 元也进了分母
    shopping = next(g for g in data["groups"] if g["merchant_category"] == "购物")
    assert Decimal(shopping["total"]) == _sum(
        b, lambda t: sept_out(t) and t["merchant_category"] == "购物"
    )


async def test_single_account_report_is_unchanged() -> None:
    """单账户查询不加 accounts / by_account：一个账户的报告里每条都标 account_id 只是噪音。"""
    run = await BillAnalyst(TxnCache()).run(
        "bill_summary",
        {"account_id": "acc_001", "from": "2026-09-01", "to": "2026-09-30"},
        today=TODAY,
        fetch=_fetcher(_multi_bank()),
        accounts=("acc_001", "acc_002"),
    )
    assert "accounts" not in run.data and "by_account" not in run.data


async def test_multi_account_report_tags_transactions_with_their_account() -> None:
    run = await BillAnalyst(TxnCache()).run(
        "bill_report",
        {"account_id": "all", "period": "2026-09"},
        today=TODAY,
        fetch=_fetcher(_multi_bank()),
        accounts=("acc_001", "acc_002"),
    )
    assert run.data["by_account"]
    tops = run.data["top_expenses"]
    assert tops and all(t.get("account_id") in ("acc_001", "acc_002") for t in tops)
    assert any(t.get("account_id") == "acc_002" for t in tops)


async def test_all_accounts_needs_a_known_account_list() -> None:
    with pytest.raises(AnalysisError) as e:
        await BillAnalyst(TxnCache()).run(
            "bill_summary",
            {"account_id": "all", "from": "2026-09-01", "to": "2026-09-30"},
            today=TODAY,
            fetch=_fetcher(_bank()),
        )
    assert e.value.code == "ACCOUNT_REQUIRED"

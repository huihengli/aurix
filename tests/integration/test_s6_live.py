"""S6 对本地澜台的联调：按手机号转账的摘要格式、账单分析在真实流水上的翻页与报告。

只用 Agent 令牌（conftest 的 LANTAI_IT=1 与 .env 的 LANTAI_AGENT_TOKEN）。不改变数据：
按手机号转账只 prepare、不确认（结束时由 conftest 取消）；账单分析全是只读。
需要执行器令牌的部分（按手机号转账过一遍真实的 P7、卡片 prepare 后在确认框里拒绝）在
`test_executor_live.py`。

有两个"探针"用例只打印真实数据的情况、几乎不断言，用来回答之前一直靠猜的问题：
按手机号转账时摘要里显示的是哪个尾号、澜台流水的类别（category）是怎么记的。
加 `-rP` 运行可以看到打印内容：
    LANTAI_IT=1 .venv/Scripts/python -m pytest tests/integration/test_s6_live.py -rP
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from test_lantai_v1_live import call, fresh_ctx, prepare

from aurix_agent.analysis.cache import PAGE_SIZE, Fetch, TxnCache, parse_txn
from aurix_agent.analysis.reports import CATEGORY_LABELS
from aurix_agent.analysis.tools import BillAnalyst
from aurix_agent.bank import BankClient
from aurix_executor.prechecks import name_of, tail_of

PHONE = "13600000003"  # 种子数据：澜台用户张三的手机号
HISTORY_DAYS = 400  # 种子数据有 14 个月流水，分析工具一次最多 14 个月


async def _today(bank: BankClient) -> date:
    return datetime.fromisoformat((await call(bank, "get_bank_time"))["now"]).date()


def _fetch(bank: BankClient) -> Fetch:
    async def fetch(args: dict[str, Any]) -> Any:
        return await call(bank, "list_transactions", args)

    return fetch


async def _all_rows(bank: BankClient, start: date, end: date, page: int) -> list[dict[str, Any]]:
    """不经过缓存、换一个页大小独立翻页拉全，用来核对缓存的翻页。"""
    rows: list[dict[str, Any]] = []
    cursor: int | None = 0
    while cursor is not None:
        args: dict[str, Any] = {
            "account_id": "acc_001",
            "from": start.isoformat(),
            "to": end.isoformat(),
            "limit": page,
        }
        if cursor:
            args["cursor"] = cursor
        data = await call(bank, "list_transactions", args)
        rows += data["items"]
        cursor = data["next_cursor"]
    return rows


# ---------------- 按手机号转账的摘要格式 ----------------


async def test_phone_transfer_summary_shows_name_and_account_tail(bank: BankClient) -> None:
    """S6 修了 P7：按手机号转账不再拿手机号尾号比对，只比对户名。前提是澜台摘要里的收款方是
    "户名 ****账户尾号"，而不是手机号尾号。这里在真实澜台上核实这个前提。"""
    masked = await call(bank, "resolve_payee_by_phone", {"phone": PHONE})
    op = await prepare(
        bank,
        "prepare_transfer",
        {
            "from_account_id": "acc_001",
            "payee_phone": PHONE,
            "payee_name": "张三",
            "amount": "0.01",
        },
        context=fresh_ctx(),
    )
    to = op.summary.get("to")
    print(f"resolve_payee_by_phone = {masked}；prepare 摘要 to = {to!r}")
    assert name_of(to) == "张三", f"摘要里的户名不是张三：{to!r}"
    tail = tail_of(to)
    assert tail is not None, f"摘要里没有 ****尾号：{to!r}"
    assert tail != PHONE[-4:], (
        f"摘要显示的是手机号尾号 {tail}：P7 可以恢复比对手机号尾号（见 graph/runner.py _expected）"
    )


async def test_phone_precheck_works_like_prepare(bank: BankClient) -> None:
    body = {"from_account_id": "acc_001", "payee_phone": PHONE, "payee_name": "张三"}
    ok = await call(bank, "precheck_transfer_risk", {**body, "amount": "0.01"})
    assert ok["risk"]["required_action"] in ("confirm", "otp")


# ---------------- 账单分析：真实流水上的翻页与报告 ----------------


async def test_cache_pages_through_real_history_like_independent_paging(bank: BankClient) -> None:
    today = await _today(bank)
    start = today - timedelta(days=HISTORY_DAYS)
    cache = TxnCache()
    w = await cache.window("acc_001", start, today, _fetch(bank))
    assert not w.truncated
    raw = await _all_rows(bank, start, today, page=37)  # 换一个页大小
    assert {t.id for t in w.rows} == {t["id"] for t in raw}
    assert cache.fetches == max(1, -(-len(raw) // PAGE_SIZE))
    months = {t.month for t in w.rows}
    print(
        f"近 {HISTORY_DAYS} 天：{len(w.rows)} 条流水，{len(months)} 个月，拉了 {cache.fetches} 页"
    )
    assert len(w.rows) > PAGE_SIZE, "种子数据有 14 个月流水，应当超过一页"


async def test_bill_summary_total_matches_raw_sum(bank: BankClient) -> None:
    today = await _today(bank)
    start = today - timedelta(days=90)
    args = {"account_id": "acc_001", "from": start.isoformat(), "to": today.isoformat()}
    run = await BillAnalyst(TxnCache()).run("bill_summary", args, today=today, fetch=_fetch(bank))
    raw = [t for t in await _all_rows(bank, start, today, page=100) if t["direction"] == "out"]
    assert Decimal(run.data["total"]) == sum((Decimal(t["amount"]) for t in raw), Decimal("0"))
    assert run.data["count"] == len(raw)
    groups = run.data["groups"]
    assert sum(g["count"] for g in groups) <= len(raw)  # 最多给 20 组


async def test_year_report_months_add_up_and_match_month_report(bank: BankClient) -> None:
    today = await _today(bank)
    analyst = BillAnalyst(TxnCache())
    year = await analyst.run(
        "bill_report",
        {"account_id": "acc_001", "period": "last12m"},
        today=today,
        fetch=_fetch(bank),
    )
    data = year.data
    assert len(data["months"]) == 12
    assert sum(Decimal(m["expense"]) for m in data["months"]) == Decimal(data["expense"])
    last = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    month = await analyst.run(
        "bill_report", {"account_id": "acc_001", "period": last}, today=today, fetch=_fetch(bank)
    )
    in_year = next(m for m in data["months"] if m["month"] == last)
    assert month.data["expense"] == in_year["expense"]
    print(f"近 12 个月支出 {data['expense']}，峰值月 {data.get('max_expense_month')}")


async def test_anomalies_find_the_seeded_large_and_night_spending(bank: BankClient) -> None:
    """接口文档 §10：种子数据里有一笔大额消费、一笔凌晨境外消费。首次联调（S6）时夜间规则单独
    命中了上百笔普通的夜间小额消费，改为只作辅助信号后再核对一次。"""
    today = await _today(bank)
    args = {"account_id": "acc_001", "from": (today - timedelta(days=330)).isoformat()}
    run = await BillAnalyst(TxnCache()).run("bill_anomalies", args, today=today, fetch=_fetch(bank))
    items = run.data["items"]
    for i in items:
        print(
            i["occurred_at"], i["counterparty"], i["merchant_category"], i["amount"], i["reasons"]
        )
    print(f"单独的夜间消费（只计数）：{run.data['night_only_count']} 笔")
    # 夜间只作辅助信号后，真实演示数据里列出的应当只有种子数据的两笔：
    # 数码商城 8,800.00（凌晨、大额、首次）与 GLOBAL GIFTS LTD 3,200.00（凌晨、境外、大额、首次）
    reasons = [r for i in items for r in i["reasons"]]
    assert any(r.startswith("大额") for r in reasons), items
    assert "境外商户" in reasons, items
    assert len(items) <= 3, f"异常列表仍然太长：{len(items)} 笔"
    assert run.data["night_only_count"] > 0


async def test_sql_sandbox_matches_bill_summary_on_real_data(bank: BankClient) -> None:
    today = await _today(bank)
    span = {"from": (today - timedelta(days=180)).isoformat(), "to": today.isoformat()}
    analyst = BillAnalyst(TxnCache())
    summary = await analyst.run(
        "bill_summary", {"account_id": "acc_001", **span}, today=today, fetch=_fetch(bank)
    )
    sql = (
        "SELECT COALESCE(merchant_category, '未分类') AS merchant_category, "
        "SUM(amount_cents) AS total_cents FROM txns WHERE direction = 'out' "
        "GROUP BY 1 ORDER BY total_cents DESC"
    )
    rows = (
        await analyst.run(
            "bill_query",
            {"account_id": "acc_001", "sql": sql, **span},
            today=today,
            fetch=_fetch(bank),
        )
    ).data["rows"]
    by_sql = {r["merchant_category"]: r["total"] for r in rows}
    by_report = {g["merchant_category"]: g["total"] for g in summary.data["groups"]}
    assert by_report.items() <= by_sql.items()


# ---------------- 探针：澜台流水的类别是怎么记的 ----------------


async def test_probe_transaction_categories(bank: BankClient) -> None:
    """一直靠猜的问题：转账、理财申购、代扣在澜台流水里的 category 是什么。只打印，类别只要求
    在接口文档 §7.1 列出的取值里。结果决定 Aurix 要不要继续按商户品类绕开
    （reports.NON_CONSUMPTION）。"""
    today = await _today(bank)
    raw = await _all_rows(bank, today - timedelta(days=HISTORY_DAYS), today, page=100)
    pairs = Counter(
        (t["direction"], t["category"], t.get("merchant_category")) for t in raw if parse_txn(t)
    )
    for (direction, category, mc), n in sorted(pairs.items(), key=lambda kv: -kv[1]):
        print(f"{direction:3} category={category!s:12} merchant_category={mc!s:6} × {n}")
    transfers = Counter(t["category"] for t in raw if t.get("merchant_category") == "转账")
    print(f"商户品类为「转账」的流水，category 分布：{dict(transfers)}")
    assert {c for _, c, _ in pairs} <= set(CATEGORY_LABELS), set(c for _, c, _ in pairs)

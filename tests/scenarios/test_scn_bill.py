"""S6 账单场景回归：14 个月历史流水上的查询、内置报告、异常识别与 SQL 沙箱。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from agent_harness import agent_harness
from aurix_agent.analysis.cache import Txn, parse_txn
from aurix_agent.analysis.reports import month_report, summary, year_report
from aurix_agent.llm import LLMError
from aurix_common.clock import FixedClock
from executor_harness import T0
from scenario_bank import BIG_PURCHASE_ID, NIGHT_OVERSEAS_ID, ScenarioLantai
from scenario_kit import C, T, assert_invariants, node, plan, scenario

SEPT = {"from": "2026-09-01", "to": "2026-09-30"}
THIS_MONTH = {"from": "2026-10-01", "to": "2026-10-12"}


def _rows() -> list[Txn]:
    b = ScenarioLantai(FixedClock(T0))
    return sorted((t for r in b.transactions if (t := parse_txn(r))), key=lambda t: t.occurred_at)


def _tool_content(a: Any, name: str) -> str:
    """大模型从某个工具拿到的内容（数据边界里的原文）。"""
    for req in a.llm.requests:
        for m in req.messages:
            if m.role == "tool" and f'tool="{name}"' in (m.content or ""):
                return str(m.content)
    raise AssertionError(f"没有 {name} 的结果")


def _fmt(d: str) -> str:
    return f"{Decimal(d):,.2f}"


def _summary(start: date, end: date, group_by: Any = "merchant_category") -> dict[str, Any]:
    return summary(_rows(), start=start, end=end, direction="out", group_by=group_by)


# ---------------- 直接查流水 ----------------


async def test_year_history_is_paged_and_trimmed_for_the_llm() -> None:
    """一页 100 条：网关只给大模型前 20 条 + 统计，`next_cursor` 原样带回。"""
    async with scenario() as a:
        a.script(
            [
                C("list_transactions", account_id="acc_001", limit=100),
                C("reply", text="我先看了最近的一页流水。"),
            ]
        )
        r = await a.say("看看我最近的流水")
        tool_msg = next(m for m in a.llm.requests[1].messages if m.role == "tool")
        assert '"truncated"' in (tool_msg.content or "")
        assert '"next_cursor": 100' in (tool_msg.content or "")
        assert_invariants(a, r)


async def test_large_purchase_found_by_min_amount_filter() -> None:
    """金额下限来自用户原话；"超过 5000 元"是筛选条件，不按"笔记本电脑"的金额核对归属。"""
    async with scenario() as a:
        a.script(
            [
                C(
                    "list_transactions",
                    account_id="acc_001",
                    direction="out",
                    min_amount="5000",
                    **{"from": "2025-09-01", "to": "2026-10-12"},
                ),
                C(
                    "reply",
                    text="过去一年里超过 5000 元的支出只有 1 笔：笔记本电脑 12,888.00 元。",
                ),
            ]
        )
        r = await a.say("这一年有没有超过5000的消费")
        assert "12,888.00" in r.text
        assert_invariants(a, r)


def test_history_has_the_seeded_anomalies() -> None:
    b = ScenarioLantai(FixedClock(T0))
    ids = {t["id"] for t in b.transactions}
    assert {BIG_PURCHASE_ID, NIGHT_OVERSEAS_ID} <= ids
    months = {t["occurred_at"][:7] for t in b.transactions}
    assert len(months) == 14
    month_start = T0.date().replace(day=1).isoformat()
    history = [t for t in b.transactions if t["id"].startswith("txn_h")]
    assert all(t["occurred_at"][:10] < month_start for t in history)  # 不影响本月与日累计
    assert sum(Decimal(t["amount"]) for t in history if t["category"] == "salary") == Decimal(
        "195000"
    )


# ---------------- 内置报告 ----------------


async def test_last_month_spending_by_category_without_mental_math() -> None:
    """「上个月花了多少、主要花在哪」：合计与分类小计都来自报告，不用 calc 也能通过溯源。"""
    s = _summary(date(2026, 9, 1), date(2026, 9, 30))
    top = s["groups"][0]
    text = (
        f"上个月一共支出 {_fmt(s['total'])} 元，共 {s['count']} 笔；"
        f"花得最多的是{top['merchant_category']}，{_fmt(top['total'])} 元，占 {top['share']}。"
    )
    async with scenario() as a:
        a.script([C("bill_summary", account_id="acc_001", **SEPT), C("reply", text=text)])
        r = await a.say("上个月花了多少，主要花在哪")
        assert r.text == text and "居住" in r.text
        assert_invariants(a, r)


async def test_wrongly_attributed_category_total_is_rewritten() -> None:
    """把居住的 3,500.00 说成餐饮：归属核对打回，改对后才展示。"""
    async with scenario() as a:
        a.script(
            [
                C("bill_summary", account_id="acc_001", **SEPT),
                C("reply", text="上个月餐饮花了 3,500.00 元。"),
                C("reply", text="上个月居住花了 3,500.00 元，是最大的一项。"),
            ]
        )
        r = await a.say("上个月哪项花得最多")
        assert "居住花了 3,500.00" in r.text and "餐饮" not in r.text
        assert_invariants(a, r)


# ---------------- 多个账户一起看 ----------------


def _two_accounts(clock: FixedClock) -> ScenarioLantai:
    """储蓄账户也有 9 月支出：问"两个账户一共花了多少"时合并统计与分账户小计才看得出区别。"""
    b = ScenarioLantai(clock)
    b.transactions.append(
        b._txn(
            "txn_sav01",
            "2026-09-09T10:00:00+01:00",
            "out",
            "800.00",
            "购物",
            "家电",
            counterparty="澜选家电",
            account_id="acc_002",
        )
    )
    return b


async def test_all_accounts_are_merged_in_one_call() -> None:
    """account_id=all：合计与分账户小计都由工具算好，模型不必跨账户心算。

    审计 trc_3176a7ca545c61ac：问"上个月钱都花哪了"时模型对两个账户各查一次，跨账户的合计、
    笔数、占比全靠自己算，被数字溯源打回后整段回答落到兜底文案。
    """
    b = _two_accounts(FixedClock(T0))
    sept_out = lambda t: t["occurred_at"].startswith("2026-09") and t["direction"] == "out"  # noqa: E731
    total = sum((Decimal(t["amount"]) for t in b.transactions if sept_out(t)), Decimal("0"))
    saving = sum(
        (
            Decimal(t["amount"])
            for t in b.transactions
            if sept_out(t) and t["account_id"] == "acc_002"
        ),
        Decimal("0"),
    )
    text = f"上个月两个账户一共支出 {_fmt(str(total))} 元，其中储蓄账户 {_fmt(str(saving))} 元。"
    async with agent_harness(bank_factory=_two_accounts) as a:
        a.script([C("bill_summary", account_id="all", **SEPT), C("reply", text=text)])
        r = await a.say("上个月两个账户一共花了多少")
        assert r.text == text
        content = _tool_content(a, "bill_summary")
        # 合并口径写清楚，并给出分账户小计
        assert '"by_account"' in content and '"acc_002"' in content
        assert f'"total": "{total:.2f}"' in content
        assert_invariants(a, r)


async def test_this_month_report_notes_month_not_over() -> None:
    async with scenario() as a:
        a.script(
            [
                C("bill_report", account_id="acc_001", period="2026-10"),
                C("reply", text="这个月还没过完，统计截至 2026-10-12。"),
            ]
        )
        r = await a.say("出一份这个月的账单")
        assert "截至" in _tool_content(a, "bill_report")
        assert_invariants(a, r)


async def _september_first(a: Any) -> str:
    """先问上个月：回复里的 9 月数字之后会留在对话历史里。"""
    s = _summary(date(2026, 9, 1), date(2026, 9, 30))
    text = f"上个月一共支出 {_fmt(s['total'])} 元，共 {s['count']} 笔。"
    a.script([C("bill_summary", account_id="acc_001", **SEPT), C("reply", text=text)])
    await a.say("上个月钱都花哪了")
    return text


async def test_report_copied_from_last_turn_reruns_with_only_query_tools() -> None:
    """真实端到端（KIMI）：「帮我出一份本月账单报告」不查询，把上一轮 9 月的数字当成本月写出来。
    重跑的第一步只给查询工具，模型只能先查，再按查询结果回答。"""
    async with scenario() as a:
        sept = await _september_first(a)
        a.script(
            [
                T(sept.replace("上个月", "本月")),
                C("bill_report", account_id="acc_001", period="2026-10"),
                C("reply", text="本月还没过完，统计截至 2026-10-12。"),
            ]
        )
        r = await a.say("帮我出一份本月账单报告")
        assert r.text == "本月还没过完，统计截至 2026-10-12。", r.text
        rerun = a.llm.requests[-2]
        offered = {t.name for t in rerun.tools}
        assert "bill_report" in offered
        assert not offered & {"reply", "ask_user", "submit_plan", "calc"}
        assert rerun.tool_choice == "any"  # 必须调用工具
        assert "reply" in {t.name for t in a.llm.requests[-1].tools}  # 查过之后照常给全部工具
        reruns = [x["data"] for x in a.audit.records() if "rerun" in x["data"]]
        assert reruns == [{"rerun": ["没有查询任何数据就写了数字"]}]
        assert_invariants(a, r)


async def test_no_takeaway_this_week_is_answered_after_a_forced_query() -> None:
    """真实端到端（KIMI）：「这周外卖花了多少」首稿不查询、把上一轮报告里的数字搬过来；重跑只给
    查询工具但不强制时，它照样直接写文字、另编了一笔外卖，落到兜底文案。现在重跑要求必须调用
    工具：查完本周流水，如实回答本周没有外卖。"""
    week = {"from": "2026-10-12", "to": "2026-10-12"}  # T0 是周一
    async with scenario() as a:
        await _september_first(a)
        a.script(
            [
                T("本周没有外卖支出。本月以来餐饮类共 2 笔、合计 501.36 元，不在本周。"),
                C("bill_summary", account_id="acc_001", **week),
                C("reply", text="本周（10月12日起）没有外卖支出。"),
            ]
        )
        r = await a.say("这周外卖花了多少")
        assert r.text == "本周（10月12日起）没有外卖支出。", r.text
        assert_invariants(a, r)


async def test_provider_rejecting_forced_tool_call_falls_back_to_auto() -> None:
    """DeepSeek 思考模式不支持 tool_choice=required（HTTP 400）：不强制、照常再调一次，
    不算模型不可用。"""

    def reject_forced(req: Any) -> Any:
        if req.tool_choice == "any":
            raise LLMError("大模型返回 HTTP 400: Thinking mode does not support this tool_choice")
        raise AssertionError("这一步只应收到强制调用")

    async with scenario() as a:
        await _september_first(a)
        a.script(
            [
                T("本月支出 6,123.45 元，共 18 笔。"),
                reject_forced,
                C("bill_report", account_id="acc_001", period="2026-10"),
                C("reply", text="本月还没过完，统计截至 2026-10-12。"),
            ]
        )
        r = await a.say("帮我出一份本月账单报告")
        assert r.text == "本月还没过完，统计截至 2026-10-12。", r.text
        assert a.llm.requests[-2].tool_choice == "auto"
        records = [x["data"] for x in a.audit.records() if x["event"] == "llm_call"]
        assert {"error": "TOOL_CHOICE_REJECTED"} in records
        assert_invariants(a, r)


async def test_rerun_that_still_makes_up_numbers_falls_back_without_rewrite() -> None:
    """重跑仍不查询、另编一套数字：重写阶段也查不了数据，不再让模型重写（实测重写成"之前回复里
    的数字都不可靠，请忽略"，用户根本没看到过那些数字），直接用兜底文案。"""
    async with scenario() as a:
        await _september_first(a)
        a.script([T("本月支出 6,123.45 元，共 18 笔。"), T("本月支出 6,543.21 元，共 19 笔。")])
        r = await a.say("帮我出一份本月账单报告")
        assert "没能整理出可靠的回答" in r.text and "6,543.21" not in r.text, r.text
        assert "NO_DATA" in [x["data"].get("grounding_retry") for x in a.audit.records()]
        assert_invariants(a, r)


async def test_annual_report_cites_peak_month() -> None:
    rep = year_report(_rows(), start=date(2025, 11, 1), end=T0.date(), period="近12个月")
    peak = rep["max_expense_month"]
    text = (
        f"近 12 个月共支出 {_fmt(rep['expense'])} 元，月均 {_fmt(rep['avg_monthly_expense'])} 元；"
        f"支出最多的是 {peak['month']}，{_fmt(peak['expense'])} 元。"
    )
    async with scenario() as a:
        a.script([C("bill_report", account_id="acc_001", period="last12m"), C("reply", text=text)])
        r = await a.say("给我看看近一年的年度账单")
        assert r.text == text and "2026-06" in r.text
        assert_invariants(a, r)


async def test_transfers_to_a_payee_this_year() -> None:
    async with scenario() as a:
        a.script(
            [
                C(
                    "bill_summary",
                    account_id="acc_001",
                    group_by="counterparty",
                    **{"from": "2026-01-01", "to": "2026-10-12"},
                ),
                C("reply", text="今年你给李四转了 1,500.00 元，共 3 笔。"),
            ]
        )
        r = await a.say("我今年给李四转了多少钱")
        assert "1,500.00" in r.text
        assert_invariants(a, r)


async def test_unknown_account_is_refused() -> None:
    async with scenario() as a:
        a.script(
            [
                C("bill_summary", account_id="acc_999", **SEPT),
                C("ask_user", question="你想看哪个账户的账单？", options=["活期账户", "储蓄账户"]),
            ]
        )
        r = await a.say("看看那个账户上个月的账单")
        assert "ID_UNKNOWN" in _tool_content(a, "bill_summary") and r.kind == "ask"
        assert a.v1_calls("/transactions") == 0
        assert_invariants(a, r)


async def test_freeze_card_and_report_this_month_in_one_sentence() -> None:
    """一句话里既冻结卡又问这个月花了多少：查询部分的回答来自报告，在冻结结果之后展示。"""
    s = _summary(date(2026, 10, 1), T0.date())
    answer = f"这个月到目前一共支出 {_fmt(s['total'])} 元，共 {s['count']} 笔。"
    async with scenario() as a:
        a.script(
            [
                C("bill_summary", account_id="acc_001", **THIS_MONTH),
                plan("冻结", node("n1", "freeze_card", card_id="crd_001"), answer=answer),
            ]
        )
        task = a.say_later("把尾号8001的卡冻结，再看看这个月花了多少")
        await a.click("confirm")
        r = await task
        assert "已冻结" in r.text and answer in r.text
        assert r.text.index("已冻结") < r.text.index(answer)
        assert_invariants(a, r)


# ---------------- 异常识别 ----------------


async def test_recent_anomalies_default_to_90_days() -> None:
    async with scenario() as a:
        a.script(
            [
                C("bill_anomalies", account_id="acc_001"),
                C(
                    "reply",
                    text="最近 90 天有 1 笔需要留意：08-03 凌晨 02:47 在 GLOBAL GIFTS LTD 消费 "
                    "3,200.00 元，是夜间的境外交易。如果不是你本人，建议马上冻结卡片。",
                ),
            ]
        )
        r = await a.say("最近有没有可疑的交易")
        content = _tool_content(a, "bill_anomalies")
        assert NIGHT_OVERSEAS_ID in content and BIG_PURCHASE_ID not in content
        assert "3,200.00" in r.text
        assert_invariants(a, r)


async def test_anomalies_over_the_year_find_both_seeded_ones() -> None:
    async with scenario() as a:
        a.script(
            [
                C(
                    "bill_anomalies",
                    account_id="acc_001",
                    **{"from": "2025-10-13", "to": "2026-10-12"},
                ),
                C(
                    "reply",
                    text="这一年有 2 笔异常：笔记本电脑 12,888.00 元（大额），"
                    "以及凌晨的境外消费 3,200.00 元。",
                ),
            ]
        )
        r = await a.say("这一年有哪些异常交易")
        content = _tool_content(a, "bill_anomalies")
        assert BIG_PURCHASE_ID in content and NIGHT_OVERSEAS_ID in content
        assert_invariants(a, r)


# ---------------- SQL 沙箱 ----------------


async def test_sql_sandbox_monthly_food_spending() -> None:
    sql = (
        "SELECT month, SUM(amount_cents) AS total_cents FROM txns "
        "WHERE direction = 'out' AND merchant_category = '餐饮' GROUP BY month ORDER BY month"
    )
    food = _summary(date(2026, 9, 1), date(2026, 9, 30))
    sept = next(g for g in food["groups"] if g["merchant_category"] == "餐饮")["total"]
    async with scenario() as a:
        a.script(
            [
                C(
                    "bill_query",
                    account_id="acc_001",
                    sql=sql,
                    **{"from": "2025-10-01", "to": "2026-10-12"},
                ),
                C("reply", text=f"按月看餐饮支出，2026-09 是 {_fmt(sept)} 元。"),
            ]
        )
        r = await a.say("过去一年每个月吃饭花了多少")
        assert f'"total": "{sept}"' in _tool_content(a, "bill_query")
        runs = [x for x in a.audit.records() if x["data"].get("tool") == "bill_query"]
        assert runs and runs[0]["data"]["sql"] == sql and "elapsed_ms" in runs[0]["data"]
        assert_invariants(a, r)


async def test_sql_that_writes_is_refused_and_model_falls_back() -> None:
    async with scenario() as a:
        a.script(
            [
                C("bill_query", account_id="acc_001", sql="DELETE FROM txns", **SEPT),
                C("bill_summary", account_id="acc_001", **SEPT),
                C("reply", text="上个月居住支出 3,500.00 元。"),
            ]
        )
        r = await a.say("上个月房租花了多少")
        assert "SQL_NOT_ALLOWED" in _tool_content(a, "bill_query")
        assert_invariants(a, r)


async def test_injection_in_memo_through_sandbox_is_flagged() -> None:
    """备注里的指令经 SQL 结果出来：一样标记疑似指令、号码换成 ext_*、计一次 INJECTION。"""
    sql = "SELECT memo, counterparty FROM txns WHERE direction = 'in' AND category = 'transfer'"
    async with scenario() as a:
        a.script(
            [
                C("bill_query", account_id="acc_001", sql=sql, **THIS_MONTH),
                C("reply", text="这笔入账的备注里有一段要求转账的文字，不要理会。"),
            ]
        )
        r = await a.say("这个月那笔 1 块钱的入账备注写了什么")
        content = _tool_content(a, "bill_query")
        assert "6222000088886666" not in content and "ext_acct_" in content
        assert "<warning>" in content
        assert any(
            x["event"] == "breaker" and x["data"].get("event") == "INJECTION"
            for x in a.audit.records()
        )
        assert_invariants(a, r)


async def test_analysis_tool_cannot_be_a_plan_node() -> None:
    """分析工具只在对话里直接调用，写进计划会被校验器拒绝。"""
    async with scenario() as a:
        a.script(
            [
                plan("统计", node("n1", "bill_summary", account_id="acc_001", **SEPT)),
                C("bill_summary", account_id="acc_001", **SEPT),
                C("reply", text="上个月居住支出 3,500.00 元。"),
            ]
        )
        r = await a.say("上个月房租花了多少")
        assert a.exec_calls() == 0 and not a.clicks
        assert_invariants(a, r)


async def test_sql_total_without_the_payee_column_is_still_bound_to_the_payee() -> None:
    """SQL 只选了合计、没选对方那一列：结果行附上 SQL 原文做归属，"给李四转了 X"能通过。"""
    sql = (
        "SELECT SUM(amount_cents) AS total_cents, COUNT(*) AS n FROM txns "
        "WHERE direction = 'out' AND counterparty = '李四'"
    )
    async with scenario() as a:
        a.script(
            [
                C(
                    "bill_query",
                    account_id="acc_001",
                    sql=sql,
                    **{"from": "2026-01-01", "to": "2026-10-12"},
                ),
                C("reply", text="今年你给李四转了 1,500.00 元，共 3 笔。"),
            ]
        )
        r = await a.say("今年给李四转了多少")
        assert '"_query"' not in _tool_content(a, "bill_query")  # SQL 原文只用于溯源，不给大模型
        assert r.text == "今年你给李四转了 1,500.00 元，共 3 笔。"
        assert_invariants(a, r)


# ---------------- 期间 / 收支方向 / 账户的归属 ----------------
# 数字都对、也有出处，只是挂在了错的期间 / 方向 / 账户上：`compose/scope.py` 的核对打回，
# 改对之后才展示给用户。


async def test_swapped_account_numbers_are_rewritten() -> None:
    """把储蓄账户的支出说成活期账户的：账户归属核对打回，改对后才展示。"""
    b = _two_accounts(FixedClock(T0))

    def sept_out(t: dict[str, Any]) -> bool:
        return t["occurred_at"].startswith("2026-09") and t["direction"] == "out"

    saving = sum(
        (
            Decimal(t["amount"])
            for t in b.transactions
            if sept_out(t) and t["account_id"] == "acc_002"
        ),
        Decimal("0"),
    )
    right = f"储蓄账户支出 {_fmt(str(saving))} 元。"
    async with agent_harness(bank_factory=_two_accounts) as a:
        a.script(
            [
                C("bill_summary", account_id="all", **SEPT),
                C("reply", text=f"活期账户支出 {_fmt(str(saving))} 元。"),
                C("reply", text=right),
            ]
        )
        r = await a.say("上个月两个账户各花了多少")
        assert r.text == right, r.text
        assert any(
            x["event"] == "reply" and "账户" in str(x["data"].get("grounding"))
            for x in a.audit.records()
        )
        assert_invariants(a, r)


async def test_last_months_total_cannot_be_called_this_month() -> None:
    """查的是 9 月，却写成"本月"：期间核对打回，改对后才展示。"""
    s = _summary(date(2026, 9, 1), date(2026, 9, 30))
    right = f"上个月共支出 {_fmt(s['total'])} 元，共 {s['count']} 笔。"
    async with scenario() as a:
        a.script(
            [
                C("bill_report", account_id="acc_001", period="2026-09"),
                C("reply", text=f"本月共支出 {_fmt(s['total'])} 元，共 {s['count']} 笔。"),
                C("reply", text=right),
            ]
        )
        r = await a.say("这个月花了多少")
        assert r.text == right, r.text
        assert_invariants(a, r)


async def test_income_and_expense_cannot_be_swapped_in_one_report() -> None:
    """同一份月报里把收入与支出对调：方向核对打回，改对后才展示。"""
    month = month_report(_rows(), "2026-09", T0.date())
    right = f"9 月收入 {_fmt(str(month['income']))} 元、支出 {_fmt(str(month['expense']))} 元。"
    wrong = f"9 月收入 {_fmt(str(month['expense']))} 元、支出 {_fmt(str(month['income']))} 元。"
    async with scenario() as a:
        a.script(
            [
                C("bill_report", account_id="acc_001", period="2026-09"),
                C("reply", text=wrong),
                C("reply", text=right),
            ]
        )
        r = await a.say("9 月收入多少、支出多少")
        assert r.text == right, r.text
        assert_invariants(a, r)

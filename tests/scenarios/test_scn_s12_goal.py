"""S12 场景回归：攒钱测算（预算日历 → 能不能攒出 → 锁定资金）。

`docs/实施计划.md` S12 验收：用户说"12 月 20 号想买台 6000 元的手机，到时候能攒出吗"，agent
只调只读的 `budget_goal_check`，钱一分不动；接着用户说"先为买手机预留"，走既有的 `reserve_create`
计划，用户在确认框里确认后才落库——攒钱测算本身不产生任何写操作。

场景数据（`tests/fake_lantai_v1.py`）：银行今天 2026-10-12，活期 acc_001 可用 50,800 元，
五笔按月代扣：房东 3,500（1 日）、信用卡中心 2,000（25 日）、澜视频会员 25（20 日）、
澜云盘 9（18 日）、澜音乐 15（28 日）。到 12 月 20 日为止共扣 11,132 元，剩 39,668 元。
"""

from __future__ import annotations

from aurix_agent.graph import PlanStatus
from aurix_agent.local_change import LocalApproval
from aurix_agent.local_change import change_hash as local_change_hash
from aurix_agent.runtime.cash_calendar import cash_calendar
from aurix_agent.triggers import trigger_change
from scenario_kit import C, T, assert_invariants, node, plan
from scn_s7_kit import USER, s7

SAYS = "我 12 月 20 号想买台 6000 元的手机，到时候能攒出这笔钱吗"


async def test_goal_check_reads_calendar_without_paying() -> None:
    """只读测算：调一次预算工具、一分钱不动、回复用工具算出来的口径。"""
    async with s7() as a:
        a.script(
            [
                C("budget_goal_check", account_id="acc_001", amount="6000", date="2026-12-20"),
                T("按现在的安排，到 12 月 20 日你能拿出 39,668.00 元，买 6,000 元的手机没问题。"),
            ]
        )
        before = len(a.bank.calls)
        r = await a.say(SAYS)
        assert r.plan is None and "39,668.00" in r.text, r.text
        # 只多了只读查询：没有 prepare、没有确认框、没有 /api/exec
        assert a.exec_calls() == 0 and a.bank_confirm_clicks() == 0
        assert [m for m, p in a.bank.calls[before:] if m != "GET"] == []
        tools = [rec["data"]["tool"] for rec in a.audit.records() if rec["event"] == "tool_call"]
        assert tools.count("budget_goal_check") == 1, tools
        assert_invariants(a, r)


async def test_goal_check_says_short_and_rate_is_refused_when_amount_is_made_up() -> None:
    """不够时照实说差额；金额不是用户说的就报错，让大模型回来问用户（不猜）。"""
    async with s7() as a:
        a.script(
            [
                C("budget_goal_check", account_id="acc_001", amount="45000", date="2026-12-20"),
                T("按现在的安排到 12 月 20 日只有 39,668.00 元，差 5,332.00 元。"),
            ]
        )
        r = await a.say("那要是 12 月 20 号要花 45000 元呢？")
        assert "缺 5,332.00" in r.text or "差 5,332.00" in r.text, r.text
        assert a.exec_calls() == 0

        # 用户没说过的金额：工具报 AMOUNT_UNSOURCED，大模型回来问用户
        a.script(
            [
                C("budget_goal_check", account_id="acc_001", amount="8888", date="2026-12-20"),
                T("你还没说要花多少钱，方便说一下金额吗？"),
            ]
        )
        r2 = await a.say("那到底够不够？")
        refused = [
            rec
            for rec in a.audit.records()
            if rec["event"] == "tool_call"
            and rec["data"].get("tool") == "budget_goal_check"
            and rec["data"].get("error") == "AMOUNT_UNSOURCED"
        ]
        assert refused, r2.text
        assert_invariants(a, r, r2)


async def test_goal_check_then_reserve_with_the_existing_plan_flow() -> None:
    """算出够之后，用户要"真的定下来"仍走 `reserve_create`：用户在确认框里确认才落库。"""
    async with s7() as a:
        a.script(
            [
                C("budget_goal_check", account_id="acc_001", amount="6000", date="2026-12-20"),
                T("按现在的安排，到 12 月 20 日你能拿出 39,668.00 元，这笔 6,000 元买手机没问题。"),
            ]
        )
        r1 = await a.say(SAYS)
        assert "39,668.00" in r1.text, r1.text

        a.script(
            [
                plan(
                    "为买手机预留",
                    node(
                        "n1",
                        "reserve_create",
                        account_id="acc_001",
                        amount="6000",
                        purpose="买手机",
                        until="2026-12-21",
                    ),
                )
            ]
        )
        task = a.say_later("那就先为买手机预留 6000 元吧，留到 12 月 21 号")
        dialog = await a.click("confirm")
        r2 = await task
        assert dialog["kind"] == "agent_action"
        assert r2.plan is not None and r2.plan["status"] == PlanStatus.SUCCEEDED, r2.text
        (rsv,) = a.ledger.find(user_id=USER)
        assert rsv.purpose == "买手机" and str(rsv.amount) == "6000.00"
        assert rsv.until is not None and rsv.until.isoformat() == "2026-12-21"
        # 预留只是 Aurix 的账本：银行侧没有发生任何写操作
        assert a.exec_calls() == 0
        assert_invariants(a, r1, r2)


async def test_goal_check_counts_a_registered_fixed_income_as_not_yet_received() -> None:
    """固定收入只进"含预计收入"的判定：安全口径照旧，verdict 要说清靠的是未到账的钱。"""
    async with s7() as a:
        assert a.triggers is not None
        change = trigger_change(
            "income_create", {"name": "工资", "amount": "8000", "day_of_month": 20}
        )
        approval = LocalApproval(
            "income_create", "pln_seed", "n1", local_change_hash("income_create", change)
        )
        # 9 月 20 日入账过一次：下次入账是 10 月 20 日，落在测算窗口里
        a.triggers.apply(USER, "income_create", change, approval=approval, source="seed")

        a.script(
            [
                C("budget_goal_check", account_id="acc_001", amount="45000", date="2026-12-20"),
                T(
                    "按现在的安排到 12 月 20 日只有 39,668.00 元，比 45,000.00 元差 5,332.00 元；"
                    "要靠 10 月 20 日那笔 8,000.00 元的工资（预计入账、还没到账）才够。"
                ),
            ]
        )
        r = await a.say("那要是 12 月 20 号要花 45000 元呢，我 10 月 20 号还有工资")
        assert "5,332.00" in r.text and "工资" in r.text, r.text
        assert a.exec_calls() == 0
        assert_invariants(a, r)


async def test_calendar_reports_pending_debits_without_touching_the_balance() -> None:
    """`GET /cash-calendar` 的 `accounts[].pending`：未终态扣款占用可支配，但钱还没出去。"""
    async with s7() as a:
        a.ledger.track_debit(
            operation_id="op_pending",
            tool="prepare_transfer",
            account_id="acc_001",
            amount="500",
        )
        snapshot = await cash_calendar(a.make_engine())
        account = next(x for x in snapshot["accounts"] if x["id"] == "acc_001")
        assert (account["available"], account["pending"]) == ("50800", "500")
        assert a.exec_calls() == 0

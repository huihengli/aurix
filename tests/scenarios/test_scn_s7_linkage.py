"""S7 验收：跨场景联动（爱人生日）、Aurix 预留的缺口监控与到期释放。

`docs/实施计划.md` S7 验收：拨动后端时钟，生日联动按时出现；联动计划中两笔支付都从预留支出、
剩余被释放；期间一笔不带 `fund_from` 的大额转账因超过 Aurix 可用被拒。
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

from agent_harness import AgentHarness
from aurix_agent.graph import PlanStatus
from aurix_agent.local_change import LocalApproval
from aurix_agent.local_change import change_hash as local_change_hash
from aurix_agent.reserve import LedgerApproval, change_hash, create_payload
from aurix_agent.reserve.ledger import ReservationStatus
from aurix_agent.runtime.cash_calendar import cash_calendar
from aurix_agent.triggers import trigger_change
from scenario_kit import C, T, assert_invariants, bank, node, plan, rejection_codes, transfer
from scn_s7_kit import USER, at, remember, s7, v1_writes


def _pay(nid: str, merchant: str, amount: str, rsv: str, **fields: Any) -> dict[str, Any]:
    """带 fund_from 的商户支付节点；`fields` 是节点级字段（如 on_failure）。"""
    n = node(
        nid,
        "prepare_merchant_payment",
        card_id="crd_001",
        merchant_id=merchant,
        amount=amount,
        order_ref="auto",
    )
    return {**n, "fund_from": rsv, **fields}


async def test_birthday_linkage_reserve_pay_from_reserve_and_release() -> None:
    async with s7() as a:
        r1, _ = await remember(
            a,
            "记住王五是我爱人，生日11月22日",
            relation="爱人",
            payee_id="pye_002",
            name="王五",
            birthday="11-22",
        )
        assert await a.tick() == []  # 10-12：离生日还远

        # 11 月初：提醒为生日预留
        at(a, 11, 1)
        month = [n for n in await a.tick() if n.kind == "birthday_month"]
        assert len(month) == 1 and "爱人（王五）的生日在 11月22日（还有 21 天）" in month[0].text
        a.script(
            [
                plan(
                    "为生日预留",
                    node(
                        "n1",
                        "reserve_create",
                        account_id="acc_001",
                        amount="1000",
                        purpose="爱人生日",
                        until="2026-11-22",
                    ),
                )
            ]
        )
        task = a.say_later("为爱人生日预留1000元，到11月22日")
        d = await a.click("confirm")
        r2 = await task
        assert d["kind"] == "agent_action" and "已预留" in r2.text
        (rsv,) = a.ledger.find(user_id=USER)

        # 期间：一笔不带 fund_from 的大额转账超过 Aurix 可用（50,800 − 1,000 预留），被拒，不到澜台
        prepares = a.v1_calls("/transfers/prepare")
        a.script([transfer("49900"), T("这笔转账会动用你为生日预留的钱，暂时办不了。")])
        r3 = await a.say("给李四转49900")
        assert "AURIX_AVAILABLE_EXCEEDED" in rejection_codes(a), r3.text
        assert a.v1_calls("/transfers/prepare") == prepares

        # 生日前两天：提醒订花订蛋糕，带上预留余额
        at(a, 11, 20)
        soon = [n for n in await a.tick() if n.kind == "birthday_soon"]
        assert len(soon) == 1 and "后天（11月22日）是爱人（王五）的生日" in soon[0].text
        assert "为「爱人生日」预留的钱还剩 1000.00 元" in soon[0].text

        a.script(
            [
                C("reserve_list", account_id="acc_001"),
                C("list_merchants"),
                plan(
                    "用预留订花和蛋糕，释放剩余",
                    _pay("n1", "mch_flower", "399", rsv.id),
                    _pay("n2", "mch_cake", "268", rsv.id, on_failure="skip"),
                    node("n3", "reserve_release", ["n1", "n2"], reservation_id=rsv.id),
                ),
            ]
        )
        task = a.say_later("好，用预留的钱订399的花和268的蛋糕，剩下的释放掉")
        approval = await a.click("confirm")
        await a.click("confirm")  # 花
        await a.click("confirm")  # 蛋糕
        r4 = await task
        assert approval["kind"] == "plan_approval"
        assert (
            sum("从预留「爱人生日」中支出" in n for s in approval["steps"] for n in s["notes"]) == 2
        )
        assert r4.plan is not None and r4.plan["status"] == PlanStatus.SUCCEEDED, r4.text
        done = a.ledger.get(rsv.id)
        assert done is not None and done.status is ReservationStatus.RELEASED
        assert done.drawn == Decimal("667.00") and done.remaining == Decimal("333.00")
        assert "已释放" in r4.text
        assert_invariants(a, r1, r2, r3, r4)


def _reserve(a: AgentHarness, amount: str, *, until: date | None = None) -> str:
    """测试造数据：相当于用户之前已在确认框里同意了这笔预留。"""
    payload = create_payload("acc_001", Decimal(amount), "旅行", until)
    approval = LedgerApproval(
        "reserve_create", "pln_seed", "n1", change_hash("reserve_create", payload)
    )
    rsv = a.ledger.create(
        approval=approval,
        user_id=USER,
        account_id="acc_001",
        amount=Decimal(amount),
        purpose="旅行",
        until=until,
        bank_available=bank(a).balances["acc_001"],
        created_from="seed",
    )
    return rsv.id


async def test_shortfall_alert_once_deepens_and_recovers() -> None:
    async with s7() as a:
        bank(a).balances["acc_001"] = Decimal("1500.00")
        _reserve(a, "1000")
        assert await a.tick() == []  # 1,500 ≥ 1,000：没有缺口
        bank(a).external_debit(
            "acc_001", "800.00", "澜健身", category="autopay", merchant_category="订阅"
        )
        (gap,) = await a.tick()
        assert gap.kind == "reserve_shortfall" and "缺 300.00 元" in gap.text
        assert "澜健身 800.00 元" in gap.text and "拦不住" in gap.text
        assert "700.00" not in gap.text  # 提醒会落盘、进上下文：不写可用余额本身
        assert await a.tick() == []  # 同一缺口只提醒一次
        bank(a).external_debit("acc_001", "100.00", "澜选超市")
        (deeper,) = await a.tick()
        assert "缺 400.00 元" in deeper.text
        bank(a).incoming("acc_001", "1000.00", "澜台科技有限公司", "报销")
        assert await a.tick() == []
        at(a, 10, 13)  # 每天一次的检查发现已经补上
        recovered = [n for n in await a.tick() if n.kind == "reserve_shortfall"]
        assert len(recovered) == 1 and "已恢复" in recovered[0].text
        assert v1_writes(a) == 0


async def test_renewal_forecast_warns_the_reservation_may_be_used() -> None:
    async with s7() as a:
        bank(a).balances["acc_001"] = Decimal("2500.00")
        _reserve(a, "1000")
        at(a, 10, 23)
        renewals = [n for n in await a.tick() if n.kind == "renewal"]
        assert len(renewals) == 1 and "信用卡中心" in renewals[0].text
        assert "可能会用到预留的钱（约 500.00 元）" in renewals[0].text


async def test_reservation_expiry_releases_and_notifies() -> None:
    async with s7() as a:
        rid = _reserve(a, "1000", until=date(2026, 10, 20))
        await a.tick()
        at(a, 10, 19)  # 到期释放日前一天：仍在占用，不释放
        assert [n for n in await a.tick() if n.kind == "reserve_expired"] == []
        at(a, 10, 20)  # 到期释放日当天
        expired = [n for n in await a.tick() if n.kind == "reserve_expired"]
        assert (
            len(expired) == 1 and "已于 2026-10-20 到期，剩余 1000.00 元已释放" in expired[0].text
        )
        rsv = a.ledger.get(rid)
        assert rsv is not None and rsv.status is ReservationStatus.EXPIRED
        assert [n for n in await a.tick() if n.kind == "reserve_expired"] == []


async def test_cash_calendar_keeps_the_release_on_its_own_day() -> None:
    """到期释放日当天：即使调度器已经把预留关闭，日历也要照常显示这一次释放。

    否则用户拨钟到释放日、引擎扫过一轮之后，日历上这笔预留就整个消失了。
    """
    async with s7() as a:
        rid = _reserve(a, "1000", until=date(2026, 10, 20))
        assert a.make_engine is not None
        engine = a.make_engine()
        at(a, 10, 20)
        before = await cash_calendar(engine)
        assert [(r["id"], r["until"]) for r in before["reservations"]] == [(rid, "2026-10-20")]
        assert [n for n in await a.tick() if n.kind == "reserve_expired"]
        assert a.ledger.get(rid).status is ReservationStatus.EXPIRED
        after = await cash_calendar(engine)
        assert [(r["id"], r["until"]) for r in after["reservations"]] == [(rid, "2026-10-20")]


async def test_cash_calendar_marks_scheduled_transfer_as_reminder_only() -> None:
    """定时转账在日历上是"提醒"而不是预留：来源写明只提醒，钱不会自己转出去。

    用户释放预留之后这条提醒照样在（两件不同的事），所以界面上要让人分得清。
    """
    async with s7() as a:
        assert a.triggers is not None and a.make_engine is not None
        change = {
            "kind": "transfer",
            "payee_id": "pye_001",
            "amount": "50.00",
            "from_account_id": "acc_001",
            "date": "2026-10-20",
            "note": "转给李四",
        }
        approval = LocalApproval(
            "schedule_create", "pln_seed", "n1", local_change_hash("schedule_create", change)
        )
        created = a.triggers.apply(
            USER, "schedule_create", change, approval=approval, source="seed"
        )
        snapshot = await cash_calendar(a.make_engine())
        bill = next(b for b in snapshot["bills"] if b["id"] == created["trigger_id"])
        assert bill["date"] == "2026-10-20" and bill["amount"] == "50.00"
        assert bill["source"] == "Aurix 定时转账提醒" and bill["remindOnly"] is True
        assert snapshot["reservations"] == []  # 提醒不是预留，不占可用余额


async def test_cash_calendar_lists_monthly_income_without_touching_availability() -> None:
    """每月固定收入只出现在预算日历的"预计入账"里。

    它不进 bills（那是预计支出）、不占预留、不动账户可用；到点也不推消息、不办理任何操作，
    只把下次入账日推进——否则没到账的工资就会被当成能花的钱。
    """
    async with s7() as a:
        assert a.triggers is not None and a.make_engine is not None
        before = await cash_calendar(a.make_engine())
        change = trigger_change(
            "income_create", {"name": "工资", "amount": "8000", "day_of_month": 20}
        )
        approval = LocalApproval(
            "income_create", "pln_seed", "n1", local_change_hash("income_create", change)
        )
        created = a.triggers.apply(USER, "income_create", change, approval=approval, source="seed")
        snapshot = await cash_calendar(a.make_engine())
        (income,) = snapshot["incomes"]
        assert income["id"] == created["trigger_id"]
        assert income["date"] == "2026-10-20" and income["amount"] == "8000.00"
        assert income["source"] == "Aurix 固定收入" and income["projected"] is False
        # 与没有固定收入时完全一样的口径：不是账单、不是预留、账户可用不变
        assert snapshot["bills"] == before["bills"]
        assert snapshot["reservations"] == before["reservations"]
        assert snapshot["accounts"] == before["accounts"]

        # 到点：不推消息、不调澜台写接口，只推进下次入账日
        at(a, 10, 20)
        assert [n for n in await a.tick() if "income" in n.kind] == []
        assert a.triggers.incomes(USER)[0].next_date == date(2026, 11, 20)
        assert v1_writes(a) == 0


def _release(a: AgentHarness, rsv_id: str) -> None:
    """测试造数据：相当于用户之前已在确认框里同意释放这笔预留。"""
    payload = {"reservation_id": rsv_id}
    approval = LedgerApproval(
        "reserve_release", "pln_seed", "n1", change_hash("reserve_release", payload)
    )
    a.ledger.release(approval=approval, reservation_id=rsv_id)


async def test_active_reservation_is_in_context_and_usable_without_reserve_list() -> None:
    """真实端到端：新建的预留大模型看不到编号，订蛋糕没写 fund_from、释放时选了早先查到的
    旧预留。现在进行中的预留在上下文里，编号可以直接用；已关闭的旧编号不在 fund_from 里。"""
    async with s7() as a:
        old = _reserve(a, "20")
        _release(a, old)
        new = _reserve(a, "100")
        a.script([plan("用预留订蛋糕", _pay("n1", "mch_cake", "50", new))])
        task = a.say_later("用预留的钱订一个50元的蛋糕")
        await a.click("confirm")
        r = await task
        req = a.llm.requests[0]
        assert new in req.system and "旅行" in req.system and old not in req.system
        node_schemas = json.dumps([t.input_schema for t in req.tools if t.name == "submit_plan"])
        assert new in node_schemas and old not in node_schemas
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED, r.text
        done = a.ledger.get(new)
        assert done is not None and done.drawn == Decimal("50.00")
        assert_invariants(a, r)


async def test_releasing_a_closed_reservation_is_rejected_before_any_dialog() -> None:
    async with s7() as a:
        old = _reserve(a, "20")
        _release(a, old)
        a.script(
            [
                C("reserve_list", account_id="acc_001", include_closed=True),
                plan("释放", node("n1", "reserve_release", reservation_id=old)),
                T("这笔预留已经关闭了，不需要再释放。"),
            ]
        )
        r = await a.say("把那笔预留释放掉")
        assert "RESERVATION_CLOSED" in rejection_codes(a), r.text
        assert not a.clicks
        assert_invariants(a, r)

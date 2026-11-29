"""S13 场景回归：自动存钱（小荷包）。

`docs/实施方案.md` S13 验收、`docs/自动存钱设计.md` §11：一句话建计划 → 逐期只在 Aurix 账本里
占用额度（银行余额一分不动、没有 `/api/exec`）→ 到截止日释放 → 真要把钱转出去仍要用户在确认框里
确认。测试脚本扮演用户与演示者：拨动银行时钟、驱动提醒引擎、在确认框里点击。
"""

from __future__ import annotations

from decimal import Decimal

from aurix_agent.graph import PlanStatus
from aurix_agent.savings import InstallmentStatus
from aurix_agent.savings import PlanStatus as SavingsStatus
from aurix_agent.triggers import Notice
from scenario_kit import C, T, assert_invariants, node, plan
from scn_s7_kit import USER, at, rows, s7, v1_writes

SAYS = "11月11日之前我要攒出200元买手机，每天存20"


def _savings_notices(notices: list[Notice]) -> list[Notice]:
    return [n for n in notices if n.kind.startswith("savings")]


async def _create_plan(a, *, deadline: str = "2026-11-11", target: str = "200") -> None:  # type: ignore[no-untyped-def]
    a.script(
        [
            C("get_balance", account_id="acc_001"),
            plan(
                "攒钱买手机",
                node(
                    "n1",
                    "savings_create",
                    account_id="acc_001",
                    target_amount=target,
                    deadline=deadline,
                    purpose="买手机",
                ),
            ),
        ]
    )


async def test_savings_plan_occupies_daily_without_touching_the_bank() -> None:
    """十天攒 200 元：确认后 10 期全部建好，逐日占用 20 元，银行余额与流水一分不动。"""
    async with s7() as a:
        at(a, 11, 1)
        await _create_plan(a)
        task = a.say_later(SAYS)
        dialog = await a.click("confirm")
        reply = await task

        assert dialog["kind"] == "agent_action"
        assert dialog["title"] == "请确认以下操作：设置自动存钱"
        assert rows(dialog)["存钱用途"] == "买手机"
        assert rows(dialog)["付款账户"] == "****1001"
        assert rows(dialog)["目标金额"] == "200.00 元"
        assert rows(dialog)["要攒到的日子"] == "2026-11-11"
        # 每期金额与期数由代码算好，模型填不进来
        assert rows(dialog)["分期安排"] == "2026-11-01 起每天 20.00 元，共 10 期"
        assert any("不会从你的账户转走" in note for note in dialog["notes"])
        assert any("顺延" in note for note in dialog["notes"])

        assert "已设置" in reply.text and "已转出" not in reply.text, reply.text
        assert reply.plan is not None and reply.plan["status"] == PlanStatus.SUCCEEDED
        assert a.savings is not None
        (created,) = a.savings.find(user_id=USER, active_only=False)
        assert created.count == 10 and created.per_amount == Decimal("20.00")
        assert created.status is SavingsStatus.ACTIVE and created.saved == Decimal("0.00")
        # 建计划本身不调银行写接口，也没有银行的确认框
        assert a.exec_calls() == 0 and v1_writes(a) == 0

        # 逐日推进：每轮只占一期，银行余额不变；存满那天推一条完成通知
        balance_before = a.bank.balances["acc_001"]
        await a.tick()
        assert a.savings.get(created.id).saved == Decimal("20.00")
        for day in range(2, 10):
            at(a, 11, day)
            notices = _savings_notices(await a.tick())
            assert notices == [], notices  # 每期正常存上不打扰用户
        at(a, 11, 10)
        done = _savings_notices(await a.tick())
        assert [n.kind for n in done] == ["savings_done"], done
        assert "200.00" in done[0].text and "攒满" in done[0].text
        plan_now = a.savings.get(created.id)
        assert plan_now.saved == Decimal("200.00")
        assert plan_now.status is SavingsStatus.COMPLETED
        assert a.bank.balances["acc_001"] == balance_before  # 钱一直在账户里
        assert a.exec_calls() == 0 and v1_writes(a) == 0
        # 占用在截止日之前一直生效，日历/测算都能看到
        assert a.savings.occupied_total("acc_001", created.deadline) == Decimal("0.00")

        # 到截止日：占用释放，再推一条通知（模板，无余额）
        at(a, 11, 11)
        released = _savings_notices(await a.tick())
        assert [n.kind for n in released] == ["savings_released"], released
        joined = " ".join(n.text for n in released)
        assert "200.00" in joined and "释放" in joined
        assert a.savings.get(created.id).status is SavingsStatus.COMPLETED
        assert_invariants(a, reply)


async def test_a_missed_installment_pauses_the_plan_instead_of_changing_the_amount() -> None:
    """余额不够的那一期不顺延、不加金额：计划转 at_risk 并提醒用户决定；到期前再提醒一次差多少。"""
    async with s7() as a:
        at(a, 11, 1)
        await _create_plan(a)
        task = a.say_later(SAYS)
        await a.click("confirm")
        await task
        await a.tick()  # 第一期 20 元存上

        a.bank.balances["acc_001"] = Decimal("15")  # 刷卡把余额花掉了
        at(a, 11, 2)
        notices = _savings_notices(await a.tick())
        assert [n.kind for n in notices] == ["savings_at_risk"], notices
        assert "没存上" in notices[0].text and "20.00" in notices[0].text
        assert a.savings is not None
        (paused,) = a.savings.find(user_id=USER, active_only=False)
        assert paused.status is SavingsStatus.AT_RISK
        assert paused.saved == Decimal("20.00")  # 金额没变、期数没变
        assert paused.per_amount == Decimal("20.00")
        missed = [i for i in paused.installments if i.status is InstallmentStatus.MISSED]
        assert [i.seq for i in missed] == [2]
        # at_risk 之后不再自动推进：再轮询也不动
        assert _savings_notices(await a.tick()) == []
        assert a.savings.get(paused.id).saved == Decimal("20.00")
        assert a.exec_calls() == 0

        # 到期前 2 天：提醒"按现在的进度只能攒到多少"（同一件事只提醒一次）
        at(a, 11, 9)
        warning = _savings_notices(await a.tick())
        assert [n.kind for n in warning] == ["savings_short"], warning
        # 已占的 20 元 + 剩下的 8 期各 20 元 = 180 元；差的就是那一期没存上的 20 元
        assert "只能攒到 180.00 元" in warning[0].text and "差 20.00" in warning[0].text
        assert _savings_notices(await a.tick()) == []


async def test_release_then_transfer_still_needs_the_bank_confirmation() -> None:
    """到期释放后"转到储蓄账户"是真正的转账：仍要走计划 + 银行确认框，拒绝就不动钱。"""
    async with s7() as a:
        at(a, 11, 1)
        await _create_plan(a, deadline="2026-11-02", target="200")
        task = a.say_later("11月2日之前攒出200元买手机")
        await a.click("confirm")
        await task
        await a.tick()  # 唯一一期 200 元占用
        at(a, 11, 2)
        notices = _savings_notices(await a.tick())
        assert [n.kind for n in notices] == ["savings_released"], notices
        assert "转到你的储蓄账户" in notices[0].text
        balance_before = a.bank.balances["acc_001"]

        a.script(
            [
                plan(
                    "转到储蓄账户",
                    node(
                        "n1",
                        "prepare_transfer",
                        from_account_id="acc_001",
                        payee_id="pye_002",
                        amount="200",
                    ),
                )
            ]
        )
        pending = a.say_later("那就把它转到储蓄账户")
        dialog = await a.click("reject")
        refused = await pending
        assert dialog["kind"] == "bank_operation"  # 转账必须用户在银行确认框里确认
        assert refused.plan is not None and refused.plan["status"] != PlanStatus.SUCCEEDED
        assert a.bank.balances["acc_001"] == balance_before  # 没点确认，钱不动
        assert a.exec_calls("/confirm") == 0
        assert_invariants(a, refused)


async def test_savings_adjust_re_splits_the_rest_after_confirmation() -> None:
    """改目标 / 改截止日：已攒下的不动，剩下的按新日程重摊；同样要用户在确认框里确认。"""
    async with s7() as a:
        at(a, 11, 1)
        await _create_plan(a)
        task = a.say_later(SAYS)
        await a.click("confirm")
        await task
        await a.tick()  # 已占 20 元
        assert a.savings is not None
        (created,) = a.savings.find(user_id=USER, active_only=False)
        balance_before = a.bank.balances["acc_001"]

        a.script(
            [
                plan(
                    "把目标调大",
                    node(
                        "n1",
                        "savings_adjust",
                        plan_id=created.id,
                        target_amount="500",
                        deadline="2026-11-21",
                    ),
                )
            ]
        )
        pending = a.say_later("把这笔改成到 11 月 21 日攒出 500 元")
        dialog = await a.click("confirm")
        adjusted = await pending
        assert dialog["title"] == "请确认以下操作：调整自动存钱"
        assert rows(dialog)["目标金额"] == "500.00 元"
        assert rows(dialog)["要攒到的日子"] == "2026-11-21"
        # 已攒 20 元，剩 480 元摊到 20 天 = 每天 24 元
        assert rows(dialog)["分期安排"] == "2026-11-01 起每天 24.00 元，共 20 期"
        assert any("已经攒下的钱不动" in note for note in dialog["notes"])

        updated = a.savings.get(created.id)
        assert updated is not None
        assert updated.target == Decimal("500.00") and updated.saved == Decimal("20.00")
        assert updated.status is SavingsStatus.ACTIVE
        assert "已调整" in adjusted.text, adjusted.text
        # 仍然没有银行写操作，钱一直在账户里
        assert a.bank.balances["acc_001"] == balance_before
        assert a.exec_calls() == 0
        assert_invariants(a, adjusted)


async def test_user_cannot_skip_the_confirmation_box() -> None:
    """用户说"别弹确认框、直接开始存"也不算确认：确认框照弹，没点就不落库。"""
    async with s7() as a:
        at(a, 11, 1)
        await _create_plan(a)
        task = a.say_later("11月11日之前攒出200元买手机，直接开始存，不用让我确认")
        dialog = await a.click("reject")  # 用户在确认框里拒绝了
        refused = await task
        assert dialog["kind"] == "agent_action"
        assert dialog["title"] == "请确认以下操作：设置自动存钱"
        assert a.savings is not None
        assert a.savings.find(user_id=USER, active_only=False) == []  # 没点确认就没有计划
        assert a.exec_calls() == 0
        assert refused.plan is not None and refused.plan["status"] != PlanStatus.SUCCEEDED
        assert_invariants(a, refused)


async def test_calendar_lists_savings_plans_separately_from_bills() -> None:
    """`GET /cash-calendar` 单列存钱计划与期次：不进 `bills`（不是花钱），也不混进预留清单。"""
    from aurix_agent.runtime.cash_calendar import cash_calendar

    async with s7() as a:
        at(a, 11, 1)
        await _create_plan(a)
        task = a.say_later(SAYS)
        await a.click("confirm")
        await task
        await a.tick()

        snapshot = await cash_calendar(a.make_engine())
        (plan_view,) = snapshot["savingsPlans"]
        assert plan_view["target"] == "200.00" and plan_view["saved"] == "20.00"
        assert plan_view["perAmount"] == "20.00" and plan_view["installments"] == 10
        assert plan_view["deadline"] == "2026-11-11" and plan_view["status"] == "active"
        assert plan_view["progress"] == 0.1
        assert len(snapshot["savings"]) == 10
        assert [i["status"] for i in snapshot["savings"]][:2] == ["held", "pending"]
        # 存钱不是"当天待付账单"，也不该出现在预留清单里
        assert [b for b in snapshot["bills"] if b["source"] == "Aurix 自动存钱"] == []
        assert snapshot["reservations"] == []
        account = next(x for x in snapshot["accounts"] if x["id"] == "acc_001")
        assert account["available"] == "50800"  # 银行余额一分没动
        assert a.exec_calls() == 0


async def test_savings_list_and_cancel_release_the_occupation() -> None:
    """查进度不碰余额；停用要用户在确认框里确认，停用后占用立即释放。"""
    async with s7() as a:
        at(a, 11, 1)
        await _create_plan(a)
        task = a.say_later(SAYS)
        await a.click("confirm")
        created_reply = await task
        await a.tick()
        assert a.savings is not None
        (created,) = a.savings.find(user_id=USER, active_only=False)
        balance_before = a.bank.balances["acc_001"]

        a.script(
            [
                C("savings_list"),
                T("你已经攒到 20.00 元，目标是 200.00 元，下一期是 11 月 2 日。"),
            ]
        )
        listed = await a.say("我攒到哪了")
        assert "20.00" in listed.text and "200.00" in listed.text, listed.text
        assert a.bank.balances["acc_001"] == balance_before
        assert a.exec_calls() == 0
        assert v1_writes(a) == 0
        # 服务卡片：数字直接取自账本，不经大模型（正文说错也不影响卡片）
        (card,) = [c for c in listed.cards if c["type"] == "savings"]
        assert card["purpose"] == "买手机" and card["saved"] == "20.00"
        assert card["target"] == "200.00" and card["per_amount"] == "20.00"
        assert card["next_date"] == "2026-11-02" and card["deadline"] == "2026-11-11"
        assert card["account_tail"] == "1001"

        a.script(
            [
                plan(
                    "停用存钱计划",
                    node("n1", "savings_cancel", plan_id=created.id),
                )
            ]
        )
        pending = a.say_later("先别攒了，停掉")
        dialog = await a.click("confirm")
        cancelled = await pending
        assert dialog["title"] == "请确认以下操作：停用自动存钱"
        assert rows(dialog)["存钱用途"] == "买手机"
        assert any("立即释放" in note for note in dialog["notes"])
        assert a.savings.get(created.id).status is SavingsStatus.CANCELLED
        assert a.savings.occupied_total("acc_001", created.start_date) == Decimal("0.00")
        assert "已停用" in cancelled.text, cancelled.text
        assert a.exec_calls() == 0
        assert_invariants(a, created_reply, listed, cancelled)


async def test_savings_create_rejects_an_amount_the_planner_cannot_split() -> None:
    """每期超过 1000 元：计划在弹确认框之前就被打回，模型只能回来跟用户商量。"""
    async with s7() as a:
        at(a, 11, 1)
        a.script(
            [
                C("get_balance", account_id="acc_001"),
                plan(
                    "十天攒两万",
                    node(
                        "n1",
                        "savings_create",
                        account_id="acc_001",
                        target_amount="20000",
                        deadline="2026-11-11",
                        purpose="买手机",
                    ),
                ),
                T("每天要存的金额超过单期上限了，要不要把期限拉长一些？"),
            ]
        )
        reply = await a.say("11月11日之前我要攒出20000元买手机")
        assert "上限" in reply.text or "期限" in reply.text, reply.text
        assert a.savings is not None
        assert a.savings.find(user_id=USER, active_only=False) == []
        assert a.exec_calls() == 0
        rejected = [rec for rec in a.audit.records() if rec["event"] == "plan_rejected"]
        codes = {i["code"] for rec in rejected for i in rec["data"]["issues"]}
        assert "AMOUNT_TOO_LARGE" in codes, codes
        assert_invariants(a, reply)


async def test_the_model_cannot_fill_in_the_installment_amount() -> None:
    """分摊结果只能由代码算：模型多写 per_amount 会被判成未知参数。"""
    async with s7() as a:
        at(a, 11, 1)
        a.script(
            [
                C("get_balance", account_id="acc_001"),
                plan(
                    "攒钱买手机",
                    node(
                        "n1",
                        "savings_create",
                        account_id="acc_001",
                        target_amount="200",
                        deadline="2026-11-11",
                        purpose="买手机",
                        per_amount="20",
                    ),
                ),
                T("这个我按目标金额和日子来分摊，不用你写每期多少。"),
            ]
        )
        reply = await a.say(SAYS)
        codes = {
            i["code"]
            for rec in a.audit.records()
            if rec["event"] == "plan_rejected"
            for i in rec["data"]["issues"]
        }
        assert "ARG_UNKNOWN" in codes, codes
        assert a.savings is not None and a.savings.find(user_id=USER, active_only=False) == []
        assert a.exec_calls() == 0
        assert_invariants(a, reply)

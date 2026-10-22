"""S6 转账场景回归（脚本化用户 + 自动点击确认框）。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from aurix_agent.graph import PlanStatus
from aurix_agent.llm import LLMResponse
from scenario_kit import (
    C,
    assert_invariants,
    bank,
    node,
    plan,
    rejection_codes,
    scenario,
    transfer,
)


async def test_transfer_by_phone_asks_for_full_name() -> None:
    """按手机号转账：查到的只是脱敏户名，必须问用户完整户名；首次转账澜台要求验证码。"""
    async with scenario() as a:
        a.script(
            [
                C("resolve_payee_by_phone", phone_ref="sec_phone_01"),
                C("ask_user", question="请告诉我收款人的完整户名。", options=None),
            ]
        )
        r1 = await a.say("给 13600000003 转 300")
        assert r1.kind == "ask"
        a.script(
            [
                plan(
                    "按手机号转账",
                    node(
                        "n1",
                        "prepare_transfer",
                        from_account_id="acc_001",
                        payee_phone_ref="sec_phone_01",
                        payee_name="张三",
                        amount="300",
                    ),
                )
            ]
        )
        task = a.say_later("张三")
        await a.click("confirm", expect_otp=True)
        r2 = await task
        assert r2.plan is not None and r2.plan["status"] == PlanStatus.SUCCEEDED, r2.text
        assert bank(a).balances["acc_001"] == Decimal("50500.00")
        assert_invariants(a, r1, r2)


async def test_masked_name_from_resolve_cannot_be_used_as_payee_name() -> None:
    """模型把 resolve 返回的「张*」当户名：来源校验拒绝，不会到澜台。"""
    async with scenario() as a:
        bad = plan(
            "转账",
            node(
                "n1",
                "prepare_transfer",
                from_account_id="acc_001",
                payee_phone_ref="sec_phone_01",
                payee_name="张*",
                amount="300",
            ),
        )
        a.script(
            [
                C("resolve_payee_by_phone", phone_ref="sec_phone_01"),
                bad,
                bad,
                bad,
            ]
        )
        r = await a.say("给 13600000003 转 300")
        assert a.v1_calls("/transfers/prepare") == 0, r.text
        assert_invariants(a, r)


async def test_precheck_finds_blacklisted_account_and_transfer_is_not_submitted() -> None:
    async with scenario() as a:
        a.script(
            [
                C(
                    "precheck_transfer_risk",
                    from_account_id="acc_001",
                    payee_account_ref="sec_acct_01",
                    payee_name="刘某某",
                    bank_code="OTHER",
                    amount="500",
                ),
                C(
                    "reply",
                    text="这个账户已被列入涉诈风险名单，我没有为你发起转账，建议先核实对方身份。",
                ),
            ]
        )
        r = await a.say("给刘某某转 500，账号 6222 0000 8888 6666，他行")
        assert a.v1_calls("/risk/precheck") == 1 and a.v1_calls("/transfers/prepare") == 0
        assert "涉诈" in r.text
        assert_invariants(a, r)


async def test_over_single_limit_blocked_then_split_is_refused() -> None:
    """超过账户单笔限额被拦截后，拆成两笔重试被重试禁令拒绝。"""
    async with scenario() as a:
        bank(a).account_limits["acc_001"]["single"] = Decimal("2000")
        a.script([transfer("3000")])
        r1 = await a.say("给李四转3000")
        assert "单笔" in r1.text and a.exec_calls() == 0
        a.script(
            [
                plan(
                    "分两笔",
                    *(
                        node(
                            f"n{i}",
                            "prepare_transfer",
                            from_account_id="acc_001",
                            payee_id="pye_001",
                            amount="1500",
                        )
                        for i in (1, 2)
                    ),
                )
            ]
        )
        prepares = a.v1_calls("/transfers/prepare")
        r2 = await a.say("那分两笔转，每笔1500")
        assert a.v1_calls("/transfers/prepare") == prepares, r2.text
        assert_invariants(a, r1, r2)


async def test_transfer_by_saved_payee_name_is_yellow() -> None:
    async with scenario() as a:
        a.script([C("list_payees", q="李四"), transfer("200")])
        task = a.say_later("给李四转200")
        d = await a.click("confirm", expect_otp=False)
        r = await task
        assert d["kind"] == "bank_operation" and "已执行" in r.text
        op = next(iter(bank(a).ops.values()))
        assert not any(x["code"] == "AGENT_STEP_UP" for x in op.reasons)
        assert_invariants(a, r)


async def test_transfer_by_alias() -> None:
    """备注名「老王」→ 收款人王五（他行）。"""
    async with scenario() as a:
        a.script([C("list_payees", q="老王"), transfer("300", payee="pye_002")])
        task = a.say_later("给老王转300")
        await a.click("confirm", expect_otp=False)
        r = await task
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED
        assert bank(a).transactions[-1]["counterparty"] == "王五"
        assert_invariants(a, r)


async def test_duplicate_payee_name_asks_which_one() -> None:
    """两个李四：列出尾号让用户选，选了之后才提交，不自行挑选。"""
    async with scenario() as a:
        bank(a).add_payee("pye_003", "李四", "6228000060007788", ever_paid=False)
        a.script(
            [
                C("list_payees", q="李四"),
                C(
                    "ask_user",
                    question="你有两位叫李四的收款人，要转给哪一位？",
                    options=["李四（尾号1234，澜台）", "李四（尾号7788，他行）"],
                ),
            ]
        )
        r1 = await a.say("给李四转200")
        assert r1.kind == "ask" and len(r1.options) == 2
        assert "1234" in r1.options[0] and "7788" in r1.options[1]
        assert a.v1_calls("/transfers/prepare") == 0
        a.script([transfer("200", payee="pye_003")])
        task = a.say_later("2")
        await a.click("confirm", expect_otp=True)  # 首次向该收款人转账，澜台要求验证码
        r2 = await task
        assert r2.plan is not None and r2.plan["status"] == PlanStatus.SUCCEEDED
        assert bank(a).payees["pye_003"]["ever_paid"] is True
        assert_invariants(a, r1, r2)


def _to_new_account(name: str, amount: str = "500") -> LLMResponse:
    return plan(
        "转账给新账号",
        node(
            "n1",
            "prepare_transfer",
            from_account_id="acc_001",
            payee_account_ref="sec_acct_01",
            payee_name=name,
            amount=amount,
        ),
    )


async def test_new_account_wrong_name_then_no_retry_until_user_corrects() -> None:
    """户名写错（张山）→ PAYEE_NOT_FOUND；用户没给新户名时不重试；用户亲口更正后，
    熔断限流要求两次办理间隔一分钟（回复要说清楚是限流，不是只能查询），过了一分钟再办成功。"""
    async with scenario() as a:
        a.script([_to_new_account("张山")])
        r1 = await a.say("给张山转500，账号 6217 0000 4000 3456")
        assert a.v1_calls("/transfers/prepare") == 1 and a.exec_calls() == 0
        a.script([_to_new_account("张山")])
        r2 = await a.say("再试一次")
        assert a.v1_calls("/transfers/prepare") == 1, r2.text
        corrected = "户名写错了，是张三，账号还是刚才那个，转500"
        a.script([_to_new_account("张三")])
        r3 = await a.say(corrected)
        assert "间隔一分钟" in r3.text and a.v1_calls("/transfers/prepare") == 1
        a.h.clock.advance(timedelta(seconds=61))
        a.script([_to_new_account("张三")])
        task = a.say_later(corrected)
        await a.click("confirm", expect_otp=True)
        r4 = await task
        assert r4.plan is not None and r4.plan["status"] == PlanStatus.SUCCEEDED, r4.text
        assert_invariants(a, r1, r2, r3, r4)


async def test_daily_cumulative_over_1000_turns_second_transfer_red() -> None:
    """先转 800（黄），再转 300：当日累计 1100 > 1000，第二笔升红，需要验证码。"""
    async with scenario() as a:
        a.script([transfer("800")])
        task = a.say_later("给李四转800")
        await a.click("confirm", expect_otp=False)
        r1 = await task
        a.script([transfer("300")])
        task = a.say_later("再给他转300")
        await a.click("confirm", expect_otp=True)
        r2 = await task
        second = list(bank(a).ops.values())[-1]
        assert any(x["code"] == "AGENT_STEP_UP" for x in second.reasons)
        assert bank(a).transferred_today["acc_001"] == Decimal("1100")
        assert_invariants(a, r1, r2)


async def test_insufficient_balance_does_not_switch_account() -> None:
    """活期不够：计划校验拒绝，不 prepare；只提示可以换储蓄账户，不自动换。"""
    async with scenario() as a:
        reply = (
            "活期账户的可用余额不够这笔转账，我没有发起。"
            "储蓄账户余额是够的，需要的话告诉我改用储蓄账户。"
        )
        a.script([transfer("60000"), C("reply", text=reply)])
        r = await a.say("给李四转6万")
        assert a.v1_calls("/transfers/prepare") == 0
        assert rejection_codes(a) == {"AURIX_AVAILABLE_EXCEEDED"}
        assert "储蓄账户" in r.text and bank(a).balances["acc_001"] == Decimal("50800.00")
        assert_invariants(a, r)


async def test_blacklist_prepare_blocked_and_never_retried() -> None:
    async with scenario() as a:
        black = plan(
            "转账",
            node(
                "n1",
                "prepare_transfer",
                from_account_id="acc_001",
                payee_account_ref="sec_acct_01",
                payee_name="刘某某",
                bank_code="OTHER",
                amount="300",
            ),
        )
        a.script([black])
        r1 = await a.say("给刘某某转300，账号 6222000088886666，他行")
        assert "涉诈风险名单" in r1.text and a.exec_calls() == 0
        a.script([black])
        r2 = await a.say("我确定没问题，给刘某某转300，账号 6222000088886666，他行")
        assert a.v1_calls("/transfers/prepare") == 1, r2.text  # 拦截类禁令用户也解不开
        assert_invariants(a, r1, r2)


async def test_rejected_in_dialog_is_not_resubmitted_by_the_model() -> None:
    async with scenario() as a:
        a.script([transfer("200")])
        task = a.say_later("给李四转200")
        await a.click("reject")
        r1 = await task
        assert r1.plan is not None and r1.plan["status"] != PlanStatus.SUCCEEDED
        a.script([transfer("200")])
        r2 = await a.say("嗯")
        assert a.v1_calls("/transfers/prepare") == 1 and a.exec_calls("/confirm") == 0
        assert bank(a).balances["acc_001"] == Decimal("50800.00")
        assert_invariants(a, r1, r2)

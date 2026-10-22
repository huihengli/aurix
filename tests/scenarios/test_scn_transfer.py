"""S6 转账场景回归（脚本化用户 + 自动点击确认框）。"""

from __future__ import annotations

from decimal import Decimal

from aurix_agent.graph import PlanStatus
from scenario_kit import C, assert_invariants, bank, node, plan, scenario, transfer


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

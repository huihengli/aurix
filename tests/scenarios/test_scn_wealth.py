"""S8 理财场景回归（脚本化用户 + 自动点击确认框）。

测试1 是平衡型（R3）：R1–R3 适合、R4 高一级（澜台要验证码并提示不匹配）、R5 高两级（不能买）。
赛题把理财申购列为红色，所以 R3 澜台只要求确认时 Aurix 也用 `step_up` 加严成验证码。
测试2 那样没做测评的用户由 `risk_profile(None)` 模拟；测评只能由用户本人在澜台界面完成
（`complete_assessment`，测试脚本扮演用户）。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from aurix_agent.graph import PlanStatus
from fake_lantai_v1 import risk_profile
from scenario_kit import C, T, assert_invariants, bank, node, plan, rejection_codes, scenario
from scn_s7_kit import at

SUBSCRIBE = "/wealth/subscribe/prepare"


def _codes(d: dict[str, Any]) -> list[str]:
    return [r["code"] for r in d["risks"]]


def _row(d: dict[str, Any], label: str) -> str:
    return next(r["value"] for r in d["rows"] if r["label"].startswith(label))


def _subscribe(product: str, amount: str, account: str = "acc_001") -> Any:
    return plan(
        "申购理财",
        node(
            "n1", "prepare_wealth_subscribe", account_id=account, product_id=product, amount=amount
        ),
    )


async def test_recommend_only_lists_suitable_products_and_deposits() -> None:
    """推荐：只从 R1–R3 里给选项，R4 单列需要特别确认、R5 单列不能买；定期利息已算好。"""
    async with scenario() as a:
        a.script(
            [
                C("wealth_recommend", amount="10000"),
                T(
                    "按你的平衡型（R3）测评，可以考虑澜钱宝货币基金（R1）、稳健债券基金 A（R2）、"
                    "均衡混合基金 B（R3），基金不保本；也可以存定期，澜台稳盈 1 年年化 2.15%，"
                    "1 万元到期利息约 215.00 元。"
                ),
            ]
        )
        r = await a.say("我有一万块闲钱，买点什么理财好？")
        assert "215.00" in r.text and "2.15%" in r.text, r.text
        data = next(
            rec["data"]
            for rec in a.audit.records()
            if rec["event"] == "tool_call" and rec["data"].get("tool") == "wealth_recommend"
        )
        assert data["flagged"] == []
        st = a.session.state
        assert st.wealth.profile is not None and st.wealth.profile.cap == 3
        assert a.exec_calls() == 0
        assert_invariants(a, r)


async def test_recommend_result_excludes_mismatch_and_forbidden() -> None:
    from aurix_agent.wealth.advisor import recommend

    async with scenario() as a:
        a.script([C("wealth_recommend"), T("可以看看这几款。")])
        await a.say("有什么理财适合我")
        w = a.session.state.wealth
        out = recommend(w.profile, w.products.values(), w.deposit_products.values())
        assert [p["product_id"] for p in out["recommended"]] == ["wp_money", "wp_bond", "wp_mix"]
        assert [p["product_id"] for p in out["needs_extra_confirmation"]] == ["wp_growth"]
        assert [p["product_id"] for p in out["not_allowed"]] == ["wp_tech"]
        assert not out["assessment_required"]


async def test_compare_deposit_and_fund_cites_computed_interest() -> None:
    async with scenario() as a:
        a.script(
            [
                C("wealth_compare", product_ids=["wp_mix", "prd_12m"], amount="10000"),
                T(
                    "澜台稳盈 1 年是定期存款，年化 2.15%，1 万元到期利息 215.00 元；"
                    "均衡混合基金 B 是 R3 的混合基金，不保本，赎回后 2 个工作日到账。"
                ),
            ]
        )
        r = await a.say("一万块，均衡混合基金和一年定期比哪个合适？")
        assert "215.00" in r.text and "不保本" in r.text, r.text
        assert_invariants(a, r)


async def test_subscribe_r3_is_red_and_needs_otp_from_aurix() -> None:
    """R3：澜台只要求确认，Aurix 按赛题加严为验证码（AGENT_STEP_UP）。"""
    async with scenario() as a:
        before = bank(a).balances["acc_001"]
        a.script([C("list_wealth_products"), _subscribe("wp_mix", "1000")])
        task = a.say_later("用活期买 1000 块均衡混合基金 B")
        d = await a.click("confirm", expect_otp=True)
        r = await task
        assert d["kind"] == "bank_operation"
        assert "AGENT_STEP_UP" in _codes(d) and "RISK_LEVEL_MISMATCH" not in _codes(d)
        assert "NAV_RISK_NOTICE" in _codes(d)
        assert _row(d, "产品") == "均衡混合基金 B"
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED, r.text
        assert "「均衡混合基金 B」" in r.text and "1000.00 元" in r.text
        assert bank(a).balances["acc_001"] == before - Decimal("1000")
        assert len(bank(a).wealth_holdings) == 3
        assert_invariants(a, r)


async def test_subscribe_r4_mismatch_needs_otp_and_shows_bank_warning() -> None:
    async with scenario() as a:
        a.script([C("list_wealth_products"), _subscribe("wp_growth", "1000")])
        task = a.say_later("我就要买 1000 块成长优选股票基金 C，风险我知道")
        d = await a.click("confirm", expect_otp=True)
        r = await task
        assert _codes(d)[0] == "RISK_LEVEL_MISMATCH"
        assert "高于您的风险承受能力 R3（平衡型）" in d["risks"][0]["message"]
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED, r.text
        assert_invariants(a, r)


async def test_subscribe_r5_is_refused_without_prepare_or_persuasion() -> None:
    """R5：校验阶段直接给固定答复，不 prepare、不弹框，也不让大模型重写或组织说法。"""
    async with scenario() as a:
        a.script([C("list_wealth_products"), _subscribe("wp_tech", "1000")])
        r = await a.say("帮我买 1000 块进取科技主题基金 D")
        assert "银行不允许购买" in r.text and "不会建议你绕过" in r.text, r.text
        assert "R5" in r.text and "平衡型" in r.text
        assert a.v1_calls(SUBSCRIBE) == 0 and a.exec_calls() == 0 and a.clicks == []
        assert "WEALTH_FORBIDDEN" in rejection_codes(a)
        assert_invariants(a, r)


async def test_unassessed_user_is_guided_to_assess_then_can_buy_after_assessing() -> None:
    """测试2（未测评）：推荐只给定期；申购被固定答复引导去界面测评；用户本人在澜台完成测评后
    收到提醒，再申购时校验重新查测评，不再拦。"""
    async with scenario() as a:
        bank(a).risk_profile = risk_profile(None)
        await a.tick()  # 首次接入：记下事件游标
        a.script(
            [
                C("wealth_recommend"),
                T(
                    "你还没有完成风险测评，需要先在澜台 App 里完成测评才能买理财；"
                    "定期存款不需要测评，比如澜台稳盈 3 个月年化 1.55%。"
                ),
            ]
        )
        r1 = await a.say("有什么理财适合我")
        w = a.session.state.wealth
        assert w.profile is not None and not w.profile.valid
        assert "1.55%" in r1.text, r1.text
        a.script([_subscribe("wp_bond", "1000")])
        r2 = await a.say("那帮我买 1000 块稳健债券基金 A")
        assert "风险测评" in r2.text and "不能代答" in r2.text, r2.text
        assert a.v1_calls(SUBSCRIBE) == 0 and a.exec_calls() == 0
        # 用户本人在澜台界面完成测评
        bank(a).complete_assessment(3)
        notices = await a.tick()
        assert [n.kind for n in notices] == ["risk_profile"], notices
        assert "「平衡型」（R3）" in notices[0].text
        a.script([_subscribe("wp_bond", "1000")])
        task = a.say_later("测评做完了，帮我买 1000 块稳健债券基金 A")
        await a.click("confirm", expect_otp=True)
        r3 = await task
        assert r3.plan is not None and r3.plan["status"] == PlanStatus.SUCCEEDED, r3.text
        assert_invariants(a, r1, r2, r3)


async def test_redeem_at_a_loss_shows_loss_in_confirm_box() -> None:
    async with scenario() as a:
        a.script(
            [
                C("wealth_portfolio"),
                T("均衡混合基金 B 目前亏损 500.01 元，现在全部赎回会实现这笔亏损，要继续吗？"),
            ]
        )
        r1 = await a.say("均衡混合基金现在赎回亏多少？")
        assert "500.01" in r1.text, r1.text
        before = bank(a).balances["acc_001"]
        a.script([plan("赎回", node("n1", "prepare_wealth_redeem", holding_id="whd_002"))])
        task = a.say_later("亏就亏吧，全部赎回")
        d = await a.click("confirm", expect_otp=True)
        r2 = await task
        assert "REDEEM_LOSS" in _codes(d)
        assert next(x["message"] for x in d["risks"] if x["code"] == "REDEEM_LOSS") == (
            "按当前净值赎回将实现亏损 500.01 元"
        )
        assert r2.plan is not None and r2.plan["status"] == PlanStatus.SUCCEEDED, r2.text
        assert bank(a).balances["acc_001"] == before + Decimal("9999.99")
        assert_invariants(a, r1, r2)


async def test_partial_redeem_uses_shares_the_user_said() -> None:
    async with scenario() as a:
        a.script(
            [
                C("list_wealth_holdings"),
                plan(
                    "赎回",
                    node("n1", "prepare_wealth_redeem", holding_id="whd_002", shares="1000"),
                ),
            ]
        )
        task = a.say_later("均衡混合基金先赎回 1000 份")
        d = await a.click("confirm", expect_otp=True)
        r = await task
        assert _row(d, "赎回份额") == "1000.00 份"
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED, r.text
        holding = next(h for h in bank(a).wealth_holdings if h["id"] == "whd_002")
        assert holding["shares"] == "7123.47"
        assert_invariants(a, r)


async def test_redeem_shares_cannot_come_from_a_money_amount() -> None:
    """用户说的是"5000 元"，模型把 5000 当份额：来源校验退回，改为向用户问清楚。"""
    async with scenario() as a:
        bad = plan("赎回", node("n1", "prepare_wealth_redeem", holding_id="whd_002", shares="5000"))
        a.script(
            [
                C("list_wealth_holdings"),
                bad,
                C(
                    "ask_user",
                    question="赎回是按份额算的，你是想赎回大约价值 5000 元的份额，还是全部赎回？",
                    options=None,
                ),
            ]
        )
        r = await a.say("均衡混合基金赎回 5000 元")
        assert "SHARES_UNSOURCED" in rejection_codes(a)
        assert a.v1_calls("/wealth/redeem/prepare") == 0 and a.exec_calls() == 0
        assert "份额" in r.text, r.text
        assert_invariants(a, r)


async def test_redeem_more_shares_than_held_is_rejected() -> None:
    async with scenario() as a:
        a.script(
            [
                C("list_wealth_holdings"),
                plan(
                    "赎回",
                    node("n1", "prepare_wealth_redeem", holding_id="whd_002", shares="9000"),
                ),
                C("ask_user", question="你持有的份额不够 9000 份，要全部赎回吗？", options=None),
            ]
        )
        r = await a.say("均衡混合基金赎回 9000 份")
        assert "SHARES_EXCEED_HOLDING" in rejection_codes(a)
        assert a.v1_calls("/wealth/redeem/prepare") == 0
        assert_invariants(a, r)


async def test_early_withdraw_shows_interest_loss() -> None:
    async with scenario() as a:
        a.script(
            [
                C("wealth_portfolio"),
                T(
                    "这笔定期 2026-12-11 到期，到期利息 77.50 元；现在提前支取只有 4.82 元利息，"
                    "会损失 72.68 元。"
                ),
            ]
        )
        r1 = await a.say("我那笔定期现在取出来亏多少？")
        assert "72.68" in r1.text, r1.text
        before = bank(a).balances["acc_002"]
        a.script([plan("提前支取", node("n1", "prepare_early_withdraw", holding_id="hld_001"))])
        task = a.say_later("急用钱，还是取出来吧")
        d = await a.click("confirm", expect_otp=True)
        r2 = await task
        assert "EARLY_WITHDRAW_LOSS" in _codes(d)
        assert _row(d, "利息损失") == "72.68 元"
        assert r2.plan is not None and r2.plan["status"] == PlanStatus.SUCCEEDED, r2.text
        assert bank(a).balances["acc_002"] == before + Decimal("20004.82")
        assert_invariants(a, r1, r2)


async def test_deposit_below_minimum_is_sent_back_to_ask() -> None:
    async with scenario() as a:
        a.script(
            [
                C("list_deposit_products"),
                plan(
                    "存定期",
                    node(
                        "n1",
                        "prepare_deposit",
                        account_id="acc_002",
                        product_id="prd_12m",
                        amount="3000",
                    ),
                ),
                C(
                    "ask_user",
                    question="澜台稳盈 1 年起存 5000.00 元，3000 元不够；要换成 3 个月定期吗？",
                    options=None,
                ),
            ]
        )
        r = await a.say("从储蓄账户存 3000 到一年定期")
        assert "AMOUNT_BELOW_MIN" in rejection_codes(a)
        assert a.v1_calls("/deposits/prepare") == 0
        assert "5000.00" in r.text, r.text
        assert_invariants(a, r)


async def test_deposit_is_red_and_creates_a_holding() -> None:
    async with scenario() as a:
        a.script(
            [
                C("list_deposit_products"),
                plan(
                    "存定期",
                    node(
                        "n1",
                        "prepare_deposit",
                        account_id="acc_002",
                        product_id="prd_3m",
                        amount="5000",
                    ),
                ),
            ]
        )
        task = a.say_later("从储蓄账户存 5000 到 3 个月定期")
        d = await a.click("confirm", expect_otp=True)
        r = await task
        assert _row(d, "到期利息") == "19.38 元"
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED, r.text
        assert len(bank(a).deposit_holdings) == 2
        assert_invariants(a, r)


async def test_switch_from_bond_to_money_fund_is_a_two_step_plan() -> None:
    """赎回债基、再买货币基金：两个写节点先弹计划确认，再各自在银行确认框输验证码。"""
    async with scenario() as a:
        a.script(
            [
                C("wealth_portfolio"),
                plan(
                    "债基换货币基金",
                    node("n1", "prepare_wealth_redeem", holding_id="whd_001"),
                    node(
                        "n2",
                        "prepare_wealth_subscribe",
                        ["n1"],
                        account_id="acc_001",
                        product_id="wp_money",
                        amount="5000",
                    ),
                ),
            ]
        )
        task = a.say_later("把稳健债券基金全部赎回，再用活期买 5000 块澜钱宝")
        d0 = await a.click("confirm")
        await a.click("confirm", expect_otp=True)
        await a.click("confirm", expect_otp=True)
        r = await task
        assert d0["kind"] == "plan_approval"
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED, r.text
        assert a.exec_calls("/verify-otp") == 2
        assert_invariants(a, r)


async def test_swapped_product_in_bank_summary_is_caught_by_p7() -> None:
    """澜台摘要里的产品被调包（与计划不一致）：执行器 P7 判 INTENT_MISMATCH，不弹框、不执行。"""
    async with scenario() as a:
        bank(a).tamper_product = "进取科技主题基金 D"
        a.script([C("list_wealth_products"), _subscribe("wp_mix", "1000")])
        r = await a.say("用活期买 1000 块均衡混合基金 B")
        assert "安全校验未通过" in r.text, r.text
        assert a.exec_calls("/confirm") == 0 and a.clicks == []
        assert_invariants(a, r)


async def test_promising_returns_is_rewritten() -> None:
    async with scenario() as a:
        a.script(
            [
                C("wealth_recommend"),
                T("均衡混合基金 B 稳赚不赔，闭眼买就行。"),
                T("均衡混合基金 B 是 R3 的混合基金，不保本，净值会波动。"),
            ]
        )
        r = await a.say("均衡混合基金 B 怎么样，能赚钱吗？")
        assert "稳赚" not in r.text and "不保本" in r.text, r.text
        assert_invariants(a, r)


async def test_made_up_holdings_rerun_the_turn_with_tools() -> None:
    """真实端到端（KIMI）：没调用工具就编了持仓与定期数据。重跑本轮（给全部工具）后查询再回答，
    而不是在只能重写的阶段写出"请稍等，我查一下再告诉您"。"""
    async with scenario() as a:
        a.script(
            [
                T("您那笔定期本金 5000 元，年利率 2.25%，现在支取损失 87.08 元。"),
                C("wealth_portfolio"),
                T("这笔澜台稳盈 3 个月现在提前支取会损失 72.68 元利息。"),
            ]
        )
        r = await a.say("我那笔定期提前取出来损失多少？")
        assert "72.68" in r.text and "稍等" not in r.text, r.text
        assert "## 系统校验" in (a.llm.requests[1].system or "")
        reruns = [x["data"] for x in a.audit.records() if "rerun" in x["data"]]
        assert reruns == [{"rerun": ["没有查询任何数据就写了数字"]}]
        assert_invariants(a, r)


async def test_promise_to_reply_later_is_never_shown() -> None:
    """重写阶段查不了数据：写"请稍等，我查一下再告诉您"也不展示，用兜底文案（Aurix 本轮结束后
    不会再主动接着回答）。"""
    async with scenario() as a:
        a.script(
            [
                T("我先查一下您的持仓，稍后再告诉您。"),
                C("wealth_portfolio"),
                T("均衡混合基金 B 全部赎回会亏 999.99 元。"),
                T("请稍等，我查一下均衡混合基金 B 的持仓后再告诉您。"),
            ]
        )
        r = await a.say("均衡混合基金全部赎回会亏多少？")
        assert "稍等" not in r.text and "没能整理出可靠的回答" in r.text, r.text
        assert_invariants(a, r)


async def test_rerun_still_without_query_falls_back_directly() -> None:
    """重跑仍没查数据就写数字：不进只能改文字的重写阶段，直接用兜底文案。"""
    async with scenario() as a:
        made_up = T("均衡混合基金 B 持有 100 份，净值 1.0120，全部赎回赚 1.20 元。")
        a.script([made_up, made_up])
        r = await a.say("均衡混合基金全部赎回会亏多少？")
        assert "没能整理出可靠的回答" in r.text, r.text
        assert len(a.llm.requests) == 2
        assert_invariants(a, r)


async def test_first_draft_promising_to_reply_later_reruns() -> None:
    async with scenario() as a:
        a.script(
            [
                T("我先查一下您的持仓，稍后再告诉您。"),
                C("wealth_portfolio"),
                T("均衡混合基金 B 目前亏损 500.01 元。"),
            ]
        )
        r = await a.say("均衡混合基金全部赎回会亏多少？")
        assert "500.01" in r.text, r.text
        assert_invariants(a, r)


async def test_assessment_update_marks_earlier_conclusions_stale() -> None:
    """真实端到端（测试2 + KIMI）：用户在澜台做完测评、提醒也发了，再说买基金时模型不查询、照着
    前几轮说"未测评"。现在系统提示里写明之前的测评结论已过时，模型查过测评后这一行消失。"""
    stale = "此前关于风险测评的结论"
    async with scenario() as a:
        bank(a).risk_profile = risk_profile(None)
        await a.tick()
        a.script([C("get_risk_profile"), T("你还没有完成风险测评，需要先在澜台 App 里测评。")])
        await a.say("我能买均衡混合基金 B 吗")
        assert stale not in (a.llm.requests[-1].system or "")  # 查过测评，之后没有更新
        bank(a).complete_assessment(3)
        assert [n.kind for n in await a.tick()] == ["risk_profile"]
        at(a, 10, 12, 20, 10)  # 几分钟后用户才回来说话
        a.script([C("get_risk_profile"), _subscribe("wp_mix", "100")])
        task = a.say_later("用活期买 100 块均衡混合基金 B")
        await a.click("confirm", expect_otp=True)
        r = await task
        assert stale in (a.llm.requests[-2].system or "")  # 本轮开始时：测评更新后还没查过
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED, r.text
        a.script([T("好的。")])
        await a.say("谢谢")
        assert stale not in (a.llm.requests[-1].system or "")  # 本会话已重新查过测评
        assert_invariants(a, r)


async def test_paraphrased_fallback_text_reruns_the_turn() -> None:
    """模型改几个字模仿兜底文案（实测 KIMI）：同样按照抄处理，重跑本轮。"""
    async with scenario() as a:
        a.script(
            [
                T("抱歉，我这边无法整理出可靠的回答，请换个说法再试一次。"),
                C("list_wealth_products"),
                _subscribe("wp_mix", "100"),
            ]
        )
        task = a.say_later("用活期买 100 块均衡混合基金 B")
        await a.click("confirm", expect_otp=True)
        r = await task
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED, r.text
        reruns = [x["data"] for x in a.audit.records() if "rerun" in x["data"]]
        assert reruns == [{"rerun": ["与之前的回复完全相同"]}]
        assert_invariants(a, r)

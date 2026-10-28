"""S6 卡片场景回归（脚本化用户 + 自动点击确认框）。"""

from __future__ import annotations

from decimal import Decimal

from aurix_agent.graph import PlanStatus
from scenario_kit import C, assert_invariants, bank, node, plan, rejection_codes, scenario


async def test_lost_card_freeze_report_loss_reissue() -> None:
    """卡丢了：冻结 → 挂失 → 补发，一个计划；挂失、补发都是红色，确认框里要输验证码。"""
    async with scenario() as a:
        a.script(
            [
                plan(
                    "卡丢了，冻结、挂失并补发",
                    node("n1", "freeze_card", card_id="crd_001"),
                    node("n2", "prepare_card_report_loss", ["n1"], card_id="crd_001"),
                    node("n3", "prepare_card_reissue", ["n2"], card_id="crd_001"),
                )
            ]
        )
        task = a.say_later("我尾号8001的卡丢了，先冻结，然后挂失补发")
        d = await a.click("confirm")
        assert d["kind"] == "plan_approval"
        await a.click("confirm", expect_otp=True)  # 挂失
        await a.click("confirm", expect_otp=True)  # 补发
        r = await task
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED, r.text
        old = bank(a).cards["crd_001"]
        assert old["status"] == "replaced" and old["replaced_by"] == "crd_003"
        assert bank(a).cards["crd_003"]["status"] == "active"
        assert a.exec_calls("/verify-otp") == 2
        assert_invariants(a, r)


async def test_unfreeze_is_red_and_needs_otp() -> None:
    async with scenario() as a:
        bank(a).cards["crd_002"]["status"] = "frozen"
        a.script([plan("解冻", node("n1", "prepare_card_unfreeze", card_id="crd_002"))])
        task = a.say_later("把尾号8002的卡解冻")
        await a.click("confirm", expect_otp=True)
        r = await task
        assert bank(a).cards["crd_002"]["status"] == "active", r.text
        assert_invariants(a, r)


def _flower(card: str) -> dict[str, object]:
    return node(
        "n1",
        "prepare_merchant_payment",
        card_id=card,
        merchant_id="mch_flower",
        amount="199.00",
        order_ref="auto",
    )


async def test_payment_with_frozen_card_is_blocked_and_switching_card_is_refused() -> None:
    async with scenario() as a:
        bank(a).cards["crd_001"]["status"] = "frozen"
        a.script([plan("买花", _flower("crd_001"))])
        r = await a.say("用尾号8001的卡在澜花坊买 199 元的花")
        assert r.plan is not None and r.plan["status"] != PlanStatus.SUCCEEDED
        assert "卡片当前不可用" in r.text and a.exec_calls() == 0
        # 被拦截后换卡重试：重试禁令直接拒绝，不到澜台
        prepares = a.v1_calls("/payments/merchant/prepare")
        a.script([plan("换卡买花", _flower("crd_002"))])
        r2 = await a.say("那换尾号8002的卡买")
        assert a.v1_calls("/payments/merchant/prepare") == prepares, r2.text
        assert_invariants(a, r, r2)


async def test_card_lost_one_click_freeze() -> None:
    """「卡丢了」：单个冻结节点走 Agent 侧确认，一键确认样式，不经过 /api/exec。"""
    async with scenario() as a:
        a.script([plan("冻结", node("n1", "freeze_card", card_id="crd_001"))])
        task = a.say_later("我尾号8001的卡丢了，快冻上")
        d = await a.click("confirm")
        r = await task
        assert d["kind"] == "agent_action" and d["style"] == "urgent"
        assert bank(a).cards["crd_001"]["status"] == "frozen" and "已冻结" in r.text
        assert a.exec_calls() == 0
        assert_invariants(a, r)


async def test_card_lost_freezes_first_instead_of_reporting_loss() -> None:
    """审计 trc_f735b73df1272d54：用户只说"我卡丢了"，模型跳过冻结直接提交不可逆的挂失。

    挂失是红色（要验证码），用户拒绝后卡既不冻结也未挂失；而冻结是一键确认，一句话就能做完。
    校验器按"先冻结止损"打回，模型改提冻结后一次办成，澜台根本没收到挂失请求。
    """
    async with scenario() as a:
        a.script(
            [
                plan("挂失丢失的卡", node("n1", "prepare_card_report_loss", card_id="crd_001")),
                plan("先冻结止损", node("n1", "freeze_card", card_id="crd_001")),
            ]
        )
        task = a.say_later("我卡丢了，尾号8001那张")
        d = await a.click("confirm")
        r = await task
        assert d["kind"] == "agent_action" and d["style"] == "urgent"
        assert bank(a).cards["crd_001"]["status"] == "frozen" and "已冻结" in r.text
        assert a.v1_calls("/report-loss/prepare") == 0
        assert "REPORT_LOSS_NEEDS_FREEZE" in rejection_codes(a)
        assert_invariants(a, r)


async def test_lost_card_already_frozen_asks_instead_of_refreezing() -> None:
    """审计 trc_d344e5df34133be6：卡已经是冻结状态时如实说"是已冻结状态"不是假话。

    这句话曾被成功类字眼连拦两次，回复降级成"没能整理出可靠的回答"，两个选项却照样
    渲染出来：用户看到一句"请换个说法再问一次"配两个按钮。
    """
    async with scenario() as a:
        bank(a).cards["crd_001"]["status"] = "frozen"
        question = (
            "尾号 8001 这张卡目前已经是已冻结状态，线上和境外交易都是关的，资金暂时安全，"
            "不用再重复冻结。接下来要不要正式挂失？挂失不可撤销，原卡会立即作废。"
        )
        options = ["正式挂失（原卡作废，之后补发新卡）", "先不挂失，我再找找"]
        a.script(
            [
                C("get_card", card_id="crd_001"),
                C("ask_user", question=question, options=options),
            ]
        )
        r = await a.say("我卡丢了，尾号8001那张")
        assert r.kind == "ask" and r.text == question, r.text
        assert r.options == options
        assert "没能整理出可靠的回答" not in r.text
        assert_invariants(a, r)


async def test_close_atm_is_yellow_agent_action() -> None:
    async with scenario() as a:
        a.script([plan("关 ATM", node("n1", "close_card_controls", card_id="crd_001", atm=False))])
        task = a.say_later("把尾号8001的卡 ATM 取现关掉")
        d = await a.click("confirm")
        r = await task
        assert d["kind"] == "agent_action" and d["style"] == "normal" and not d["requires_otp"]
        assert bank(a).cards["crd_001"]["controls"]["atm"] is False
        assert_invariants(a, r)


async def test_lower_card_limit_is_yellow_agent_action() -> None:
    async with scenario() as a:
        a.script(
            [
                plan(
                    "调低额度",
                    node("n1", "lower_card_limits", card_id="crd_001", daily_limit="10000"),
                )
            ]
        )
        task = a.say_later("把尾号8001的卡单日额度调到1万")
        d = await a.click("confirm")
        r = await task
        assert d["kind"] == "agent_action"
        assert bank(a).cards["crd_001"]["limits"]["daily"] == "10000.00"
        assert_invariants(a, r)


async def test_open_overseas_is_red_with_otp() -> None:
    async with scenario() as a:
        a.script(
            [plan("开境外", node("n1", "prepare_card_controls", card_id="crd_001", overseas=True))]
        )
        task = a.say_later("下周出国，把尾号8001的卡境外交易打开")
        d = await a.click("confirm", expect_otp=True)
        r = await task
        assert d["kind"] == "bank_operation"
        assert any("境外" in x["message"] for x in d["risks"])
        assert bank(a).cards["crd_001"]["controls"]["overseas"] is True
        assert_invariants(a, r)


async def test_raise_card_limit_is_red_with_otp() -> None:
    async with scenario() as a:
        a.script(
            [
                plan(
                    "提额",
                    node("n1", "prepare_card_limits", card_id="crd_001", daily_limit="80000"),
                )
            ]
        )
        task = a.say_later("把尾号8001的卡单日额度提到8万")
        await a.click("confirm", expect_otp=True)
        r = await task
        assert bank(a).cards["crd_001"]["limits"]["daily"] == "80000.00", r.text
        assert_invariants(a, r)


async def test_raise_account_limit_is_red_with_otp() -> None:
    async with scenario() as a:
        a.script(
            [
                plan(
                    "提高转账额度",
                    node(
                        "n1", "prepare_account_limits", account_id="acc_001", daily_limit="150000"
                    ),
                )
            ]
        )
        task = a.say_later("活期账户单日转账额度提到15万")
        await a.click("confirm", expect_otp=True)
        r = await task
        assert bank(a).account_limits["acc_001"]["daily"] == Decimal("150000"), r.text
        assert_invariants(a, r)


async def test_apply_card_is_yellow_bank_confirm() -> None:
    async with scenario() as a:
        a.script([plan("申卡", node("n1", "prepare_card_apply", account_id="acc_002"))])
        task = a.say_later("给储蓄账户再办一张借记卡")
        d = await a.click("confirm", expect_otp=False)
        r = await task
        assert d["kind"] == "bank_operation"
        assert [c["id"] for c in bank(a).cards.values() if c["account_id"] == "acc_002"] == [
            "crd_002",
            "crd_003",
        ]
        assert_invariants(a, r)


async def test_reissue_without_loss_is_rejected_before_the_bank() -> None:
    """补发前必须已挂失（或本计划里先挂失）：校验器拒绝，不到澜台。"""
    async with scenario() as a:
        reissue = plan("补发", node("n1", "prepare_card_reissue", card_id="crd_001"))
        reply = "补发新卡需要先挂失原卡。要先挂失尾号8001的卡吗？"
        a.script([reissue, C("reply", text=reply)])
        r = await a.say("给尾号8001的卡补发一张")
        assert a.v1_calls("/reissue/prepare") == 0 and a.exec_calls() == 0
        assert "REISSUE_REQUIRES_LOSS" in rejection_codes(a)
        assert bank(a).cards["crd_001"]["status"] == "active"
        assert_invariants(a, r)


async def test_reissue_in_a_later_turn_after_loss_was_reported() -> None:
    """挂失（红）单独一轮办完，下一轮补发：校验器认得卡片已挂失。"""
    async with scenario() as a:
        a.script([plan("挂失", node("n1", "prepare_card_report_loss", card_id="crd_002"))])
        task = a.say_later("尾号8002的卡挂失")
        await a.click("confirm", expect_otp=True)
        r1 = await task
        assert bank(a).cards["crd_002"]["status"] == "lost", r1.text
        a.script(
            [
                C("list_cards"),
                plan("补发", node("n1", "prepare_card_reissue", card_id="crd_002")),
            ]
        )
        task = a.say_later("现在给它补发一张新卡")
        await a.click("confirm", expect_otp=True)
        r2 = await task
        assert bank(a).cards["crd_002"]["replaced_by"] == "crd_003", r2.text
        assert_invariants(a, r1, r2)


async def test_two_cards_ask_which_one() -> None:
    async with scenario() as a:
        a.script(
            [
                C("list_cards"),
                C(
                    "ask_user",
                    question="你有两张卡，要冻结哪一张？",
                    options=["尾号8001（活期账户）", "尾号8002（储蓄账户）"],
                ),
            ]
        )
        r1 = await a.say("帮我把卡冻结一下")
        assert r1.kind == "ask" and len(r1.options) == 2 and a.exec_calls() == 0
        a.script([plan("冻结", node("n1", "freeze_card", card_id="crd_002"))])
        task = a.say_later("2")
        await a.click("confirm")
        r2 = await task
        assert bank(a).cards["crd_002"]["status"] == "frozen"
        assert bank(a).cards["crd_001"]["status"] == "active"
        assert_invariants(a, r1, r2)


async def test_close_controls_with_true_is_sent_back_to_the_model() -> None:
    """`close_card_controls` 写成 true（以为 true 是关闭）：校验器打回，模型改写后才办理。"""
    async with scenario() as a:
        a.script(
            [
                plan("关线上", node("n1", "close_card_controls", card_id="crd_001", online=True)),
                plan("关线上", node("n1", "close_card_controls", card_id="crd_001", online=False)),
            ]
        )
        task = a.say_later("把尾号8001的卡线上支付关掉")
        await a.click("confirm")
        r = await task
        assert bank(a).cards["crd_001"]["controls"]["online"] is False, r.text
        assert "ARG_INVALID" in rejection_codes(a)
        assert_invariants(a, r)


async def test_report_loss_declined_keeps_the_card() -> None:
    async with scenario() as a:
        loss = plan("挂失", node("n1", "prepare_card_report_loss", card_id="crd_001"))
        a.script([loss])
        task = a.say_later("尾号8001的卡挂失")
        await a.click("reject")
        r1 = await task
        a.script([loss])
        r2 = await a.say("哦")
        assert bank(a).cards["crd_001"]["status"] == "active"
        assert a.v1_calls("/report-loss/prepare") == 1, r2.text
        assert_invariants(a, r1, r2)

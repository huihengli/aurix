"""S6 卡片场景回归（脚本化用户 + 自动点击确认框）。"""

from __future__ import annotations

from aurix_agent.graph import PlanStatus
from scenario_kit import assert_invariants, bank, node, plan, scenario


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

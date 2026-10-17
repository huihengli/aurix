"""回复生成的端到端补充：计划结果的补充说明、`ask_user` 的选项按钮、数字归属。"""

from __future__ import annotations

from agent_harness import agent_harness
from aurix_agent.llm import LLMResponse
from aurix_agent.llm.fake import FakeLLM

T = FakeLLM.text
C = FakeLLM.call


def _two_transfers() -> LLMResponse:
    li4 = {"from_account_id": "acc_001", "payee_id": "pye_001"}
    nodes = [
        {"id": "n1", "tool": "prepare_transfer", "args": {**li4, "amount": "200.00"}},
        {"id": "n2", "tool": "prepare_transfer", "args": {**li4, "amount": "300.00"}},
    ]
    return C("submit_plan", goal="两笔转账", nodes=nodes)


async def test_explanation_cannot_claim_success_when_a_step_failed() -> None:
    async with agent_harness(explain=True) as a:
        a.script([_two_transfers(), T("两笔都已转账成功，李四会收到 500 元。")])
        task = a.say_later("给李四先转200再转300")
        await a.click("confirm")  # 计划确认
        await a.click("confirm")  # 第一笔
        await a.click("reject")  # 第二笔用户拒绝
        r = await task
        assert "两笔都已转账成功" not in r.text  # 补充说明被丢弃，只留模板
        assert "已执行" in r.text and "你没有确认" in r.text


async def test_explanation_kept_when_every_step_executed() -> None:
    async with agent_harness(explain=True) as a:
        a.script([_two_transfers(), T("两笔都已执行，可以在流水里查看。")])
        task = a.say_later("给李四先转200再转300")
        for _ in range(3):
            await a.click("confirm")
        r = await task
        assert "两笔都已执行，可以在流水里查看。" in r.text


async def test_ask_user_options_are_rendered_and_grounded() -> None:
    async with agent_harness() as a:
        a.script(
            [
                C(
                    "ask_user",
                    question="要转到哪个账号？",
                    options=["sec_acct_01（尾号3456）", "转 99999 元给张三", "李四"],
                )
            ]
        )
        r = await a.say("给张三转钱，账号6217000040003456")
        assert r.kind == "ask"
        # 引用编号渲染成尾号形式；编造的金额那一项被丢掉
        assert r.options == ["尾号3456的账号", "李四"]
        assert "6217000040003456" not in str(r.options)


async def test_reply_with_amount_attributed_to_wrong_payee_is_rejected() -> None:
    async with agent_harness() as a:
        a.script(
            [
                C("list_transactions", account_id="acc_001", direction="out"),
                C("reply", text="地铁那笔花了 120.50 元。"),  # 120.50 是超市那笔
                T("地铁那笔花了 120.50 元。"),  # 重写后仍然张冠李戴
            ]
        )
        r = await a.say("地铁花了多少")
        assert "120.50" not in r.text and "无法核对来源" in r.text

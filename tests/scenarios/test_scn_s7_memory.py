"""S7 场景回归：长期记忆（关系、生日、偏好）与 `memory_write` 确认。

记忆只能经计划节点提交、在确认框里由用户本人确认后写入；内容必须来自用户原话（工具返回的
备注、对方名称进不了记忆）；之后的会话里记忆进入上下文，"给我爱人转"能直接找到收款人。
"""

from __future__ import annotations

import asyncio

from aurix_agent.graph import PlanStatus
from scenario_kit import C, T, assert_invariants, node, plan, rejection_codes, transfer
from scn_s7_kit import USER, remember, rows, s7


async def test_remember_relation_with_birthday_then_use_it_in_a_new_session() -> None:
    async with s7() as a:
        r, d = await remember(
            a,
            "记住王五是我爱人，她生日是11月22日",
            relation="爱人",
            payee_id="pye_002",
            name="王五",
            birthday="11-22",
        )
        assert "已记住" in r.text and a.exec_calls() == 0
        assert d["kind"] == "memory_write" and d["title"] == "要我记住以下信息吗？"
        assert rows(d) == {
            "关系": "爱人",
            "收款人": "王五 ****5678",
            "称呼": "王五",
            "生日": "11-22",
        }
        assert a.memory is not None
        (rel,) = a.memory.relations(USER)
        assert (rel.label, rel.payee_id, rel.birthday) == ("爱人", "pye_002", "11-22")
        assert [e["op"] for e in a.memory.log(USER)] == ["remember_relation"]

        # 换一个会话：记忆在上下文里，"爱人"直接对应收款人
        s2 = a.other_session("ses_s7_new")
        a.script([transfer("200", payee="pye_002")])
        task = asyncio.create_task(s2.handle("给我爱人转200"))
        await a.click("confirm")
        r2 = await task
        system = a.llm.requests[-1].system
        assert "长期记忆" in system and "pye_002" in system and "11-22" in system
        assert r2.plan is not None and r2.plan["status"] == PlanStatus.SUCCEEDED, r2.text
        assert_invariants(a, r, r2)


async def test_memory_content_must_come_from_the_user() -> None:
    """对方名称来自流水（工具返回）、生日用户没说过：都被打回，什么也没记住。"""
    async with s7() as a:
        a.script(
            [
                C("list_transactions", account_id="acc_001", direction="in"),
                plan("记住朋友", node("n1", "remember_relation", relation="朋友", name="刘某某")),
                plan(
                    "记住妈妈",
                    node(
                        "n1",
                        "remember_relation",
                        relation="妈妈",
                        payee_id="pye_001",
                        birthday="05-01",
                    ),
                ),
                T("好的，能告诉我他的名字和你妈妈的生日吗？"),
            ]
        )
        r = await a.say("把最近给我转钱的那个人记成我朋友，再记住李四是我妈妈")
        assert {"TEXT_UNSOURCED", "DATE_UNSOURCED"} <= rejection_codes(a)
        assert a.memory is not None and a.memory.relations(USER) == []
        assert not a.clicks
        assert_invariants(a, r)


async def test_declined_memory_write_is_not_stored() -> None:
    async with s7() as a:
        a.script(
            [plan("记住妈妈", node("n1", "remember_relation", relation="妈妈", payee_id="pye_001"))]
        )
        task = a.say_later("记住李四是我妈妈")
        await a.click("reject")
        r = await task
        assert a.memory is not None and a.memory.relations(USER) == []
        assert "没有确认" in r.text
        assert_invariants(a, r)


async def test_preference_and_forget() -> None:
    async with s7() as a:
        a.script(
            [
                plan(
                    "默认账户",
                    node("n1", "remember_preference", key="default_account", value="acc_002"),
                )
            ]
        )
        task = a.say_later("以后默认用储蓄账户付款，记住这个")
        d = await a.click("confirm")
        r = await task
        assert rows(d) == {"偏好": "默认付款账户：****2002"}
        assert a.memory is not None
        assert a.memory.preferences(USER) == {"default_account": "acc_002"}

        a.script([plan("忘掉", node("n1", "forget_memory", preference="default_account"))])
        task = a.say_later("把默认付款账户这条忘掉吧")
        d2 = await a.click("confirm")
        r2 = await task
        assert d2["title"] == "要我忘掉以下信息吗？" and "已忘掉" in r2.text
        assert a.memory.preferences(USER) == {}
        assert_invariants(a, r, r2)


async def test_memory_nodes_are_confirmed_one_by_one_not_by_plan_approval() -> None:
    """记忆 + 一个写操作：不弹计划确认框，记忆单独走 memory_write，转账照常走银行确认框。"""
    async with s7() as a:
        a.script(
            [
                plan(
                    "记住并转账",
                    node("n1", "remember_relation", relation="妈妈", payee_id="pye_001"),
                    node(
                        "n2",
                        "prepare_transfer",
                        from_account_id="acc_001",
                        payee_id="pye_001",
                        amount="200",
                    ),
                )
            ]
        )
        task = a.say_later("记住李四是我妈妈，再给她转200")
        kinds = [(await a.click("confirm"))["kind"] for _ in range(2)]
        r = await task
        assert sorted(kinds) == ["bank_operation", "memory_write"], kinds
        assert r.plan is not None and r.plan["status"] == PlanStatus.SUCCEEDED, r.text
        assert_invariants(a, r)


async def test_local_write_tools_cannot_be_called_directly() -> None:
    async with s7() as a:
        out = await a.session.gateway.call(
            "remember_relation", {"relation": "爱人", "payee_id": "pye_002"}
        )
        assert not out.ok and "TOOL_NOT_ALLOWED" in out.content
        out = await a.session.gateway.call("schedule_create", {"kind": "reminder", "note": "x"})
        assert not out.ok and "TOOL_NOT_ALLOWED" in out.content

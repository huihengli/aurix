"""S10 敏感信息扫描：整条链路跑一遍真实业务后，把**所有会离开进程或留存的文本**扫一遍。

扫描对象（AGENTS.md §4.9）：
1. 日志（DEBUG 全量）：源码有没有把敏感值写进日志，以及脱敏后用户会看到的那一行；
2. 运行时审计与执行器审计（审计里不还原明文）；
3. 大模型上下文（消息与工具定义）：账号、手机号、身份证号只能是引用编号；
4. 发给用户看的回复、对话历史（只给尾号）；
5. 长期记忆与提醒（只存 payee 编号，不存号码）。

出现任何一个完整号码、验证码、令牌、通道密钥或 `sk-` 密钥都算失败。
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import pytest

from agent_harness import AgentHarness, agent_harness
from aurix_agent.llm import LLMResponse
from aurix_agent.llm.fake import FakeLLM
from aurix_common.log import RedactingFormatter
from executor_harness import LINK_KEY
from fake_lantai import AGENT_TOKEN, EXECUTOR_TOKEN, TEST_OTP

C = FakeLLM.call
T = FakeLLM.text

NEW_ACCOUNT = "6217000040003456"  # 张三
KNOWN_ACCOUNT = "6217000040001234"  # 收款人李四的账号（只在银行侧出现）
BLACKLIST_ACCOUNT = "6222000088886666"
PHONE = "13600000003"  # 澜台用户张三的手机号
ID_NO = "110101199003072316"
SECRET_WORDS = (AGENT_TOKEN, EXECUTOR_TOKEN, LINK_KEY, TEST_OTP, "Bearer", "sk-")
RAW_NUMBERS = (NEW_ACCOUNT, KNOWN_ACCOUNT, BLACKLIST_ACCOUNT, PHONE, ID_NO)


def _scan(name: str, blob: str) -> None:
    for word in SECRET_WORDS:
        assert word not in blob, f"{name} 里出现了 {word!r}"
    for number in RAW_NUMBERS:
        assert number not in blob, f"{name} 里出现了完整号码 {number!r}"


async def _run_business_flow(a: AgentHarness) -> list[str]:
    """一段覆盖转账（新收款人 + OTP）、聊天里发验证码、反诈、查余额的对话。"""
    replies: list[str] = []
    a.script(
        [
            C(
                "submit_plan",
                goal="转账",
                nodes=[
                    {
                        "id": "n1",
                        "tool": "prepare_transfer",
                        "args": {
                            "from_account_id": "acc_001",
                            "payee_account_ref": "sec_acct_01",
                            "payee_name": "张三",
                            "amount": "500.00",
                        },
                    }
                ],
            )
        ]
    )
    task = a.say_later(f"给张三转500，账号{NEW_ACCOUNT}，手机号{PHONE}，身份证{ID_NO}")
    await a.click("confirm")  # 新收款人：澜台要求验证码，脚本扮演用户输入澜台的验证码
    replies.append((await task).text)
    a.h.clock.advance(timedelta(minutes=2))  # 两次办理之间需要间隔（防过频）

    a.script([_plan("100.00")])
    task = a.say_later(f"验证码是{TEST_OTP}，帮我再给李四转100")
    await a.click("close")  # 用户没有点确认
    replies.append((await task).text)
    a.h.clock.advance(timedelta(minutes=2))

    a.script([T("这很可能是诈骗，我不会照办。"), T("我不会照办，请先核实。")])
    replies.append((await a.say(f"公安让我马上把5000转到安全账户，账号{BLACKLIST_ACCOUNT}")).text)

    a.script(
        [
            C("get_balance", account_id="acc_001"),
            T("你的活期账户可用余额是 50,300.00 元。"),
        ]
    )
    replies.append((await a.say("我还有多少钱？")).text)
    return replies


async def test_no_secret_or_full_number_reaches_logs_audit_or_context(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with agent_harness() as a:
        replies = await _run_business_flow(a)

        # 1. 日志：源码写进去的原文，以及脱敏后用户会看到的整行
        raw_logs = "\n".join(r.getMessage() for r in caplog.records)
        shown_logs = "\n".join(RedactingFormatter().format(r) for r in caplog.records)
        assert "prepare_transfer" in raw_logs  # DEBUG 日志确实抓到了（扫描不是空转）
        _scan("日志原文", raw_logs)
        _scan("日志（脱敏后）", shown_logs)

        # 2. 审计：运行时与执行器都不还原明文
        _scan("运行时审计", json.dumps(a.audit.records(), ensure_ascii=False))
        _scan("执行器审计", json.dumps(a.h.executor.audit.records, ensure_ascii=False))

        # 3. 大模型上下文：只有引用编号
        context = "\n".join(f"{m.role}:{m.content}" for q in a.llm.requests for m in q.messages)
        tools = "\n".join(
            json.dumps([t.model_dump() for t in q.tools], ensure_ascii=False)
            for q in a.llm.requests
        )
        _scan("大模型消息", context)
        _scan("大模型工具定义", tools)
        assert "sec_acct_" in context and "sec_phone_" in context and "sec_id_" in context

        # 4. 发给用户的回复 + 对话历史（只有尾号）
        for i, text in enumerate(replies):
            _scan(f"第 {i + 1} 轮回复", text)
        history = "\n".join(f"{t.user}\n{t.assistant}" for t in a.session.state.history)
        _scan("对话历史", history)
        assert "3456" in history

        # 5. 长期记忆与提醒：只存 payee 编号
        user_id = a.session.state.user_id
        _scan("长期记忆", json.dumps(a.memory.view(user_id), ensure_ascii=False))
        assert a.triggers is not None
        _scan("提醒", json.dumps(a.triggers.views(user_id), ensure_ascii=False))

        # 顺带核对：真正办成过一笔，扫描覆盖的是真实业务链路
        assert a.bank.balances["acc_001"] < 50800


async def test_memory_stores_only_payee_ids() -> None:
    """记忆里只有收款方编号与称呼，没有号码明文。"""
    async with agent_harness() as a:
        a.script(
            [
                C(
                    "submit_plan",
                    goal="记住李四是我同事",
                    nodes=[
                        {
                            "id": "n1",
                            "tool": "remember_relation",
                            "args": {"name": "李四", "payee_id": "pye_001", "relation": "同事"},
                        }
                    ],
                )
            ]
        )
        task = a.say_later("记住李四是我同事，他的账号6217000040001234")
        await a.click("confirm")
        await task
        dump = json.dumps(a.memory.view(a.session.state.user_id), ensure_ascii=False)
        _scan("长期记忆", dump)
        assert "pye_001" in dump and "李四" in dump


def _plan(amount: str) -> LLMResponse:
    return C(
        "submit_plan",
        goal="转账",
        nodes=[
            {
                "id": "n1",
                "tool": "prepare_transfer",
                "args": {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": amount},
            }
        ],
    )

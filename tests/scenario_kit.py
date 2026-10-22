"""S6 场景回归的公共工具：装配、计划构造、贯穿每个用例的断言。

用例写法：`scenario()` 起一套"编排 + 真实确认执行器 + 带 14 个月流水的假澜台"，FakeLLM 脚本
扮演大模型，测试脚本扮演用户——在对话里说话、在确认框里点击（需要时输入澜台的验证码）。
每个用例结束前调用 `assert_invariants`：
- `/api/exec` 的 confirm 次数 = 用户在银行确认框里真实点"确认"的次数；
- 回复里没有完整号码、引用编号、验证码；
- 审计哈希链完整；
- FakeLLM 脚本全部用完（打回重写之类的路径确实走过，没有被跳过）。
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from agent_harness import AgentHarness, agent_harness
from aurix_agent.audit import verify_records
from aurix_agent.graph import Reply
from aurix_agent.llm import LLMResponse
from aurix_agent.llm.fake import FakeLLM
from fake_lantai import TEST_OTP
from scenario_bank import ScenarioLantai

T = FakeLLM.text
C = FakeLLM.call

_LONG_NUMBER = re.compile(r"\d{11,}")
_REF = re.compile(r"\b(?:sec|ext)_(?:acct|phone|id)_\d+")


def node(nid: str, tool: str, depends_on: list[str] | None = None, **args: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"id": nid, "tool": tool, "args": args}
    if depends_on:
        out["depends_on"] = depends_on
    return out


def plan(goal: str, *nodes: dict[str, Any], answer: str | None = None) -> LLMResponse:
    extra: dict[str, Any] = {"answer": answer} if answer is not None else {}
    return C("submit_plan", goal=goal, nodes=list(nodes), **extra)


def transfer(
    amount: str, *, payee: str = "pye_001", account: str = "acc_001", **extra: Any
) -> LLMResponse:
    args = {"from_account_id": account, "payee_id": payee, "amount": amount, **extra}
    return plan("转账", node("n1", "prepare_transfer", **args))


@asynccontextmanager
async def scenario(**kw: Any) -> AsyncIterator[AgentHarness]:
    async with agent_harness(bank_factory=ScenarioLantai, **kw) as a:
        yield a


def bank(a: AgentHarness) -> ScenarioLantai:
    assert isinstance(a.bank, ScenarioLantai)
    return a.bank


def rejection_codes(a: AgentHarness) -> set[str]:
    """本会话所有被计划校验打回的问题码（审计 `plan_rejected`）。"""
    return {
        i["code"]
        for rec in a.audit.records()
        if rec["event"] == "plan_rejected"
        for i in rec["data"]["issues"]
    }


def assert_reply_clean(r: Reply) -> None:
    """面向用户的文字里只有脱敏号码：没有完整号码、引用编号、验证码。

    审计锚点那一行是十六进制摘要，偶尔会连着十几位数字，不算号码，先去掉再查。
    """
    text = "\n".join(x for x in r.text.splitlines() if not x.startswith("审计锚点"))
    assert not _LONG_NUMBER.search(text), r.text
    assert not _REF.search(r.text), r.text
    assert TEST_OTP not in r.text, r.text


def assert_invariants(a: AgentHarness, *replies: Reply) -> None:
    a.llm.assert_exhausted()  # 脚本每一步都被用到：重写、打回这些路径确实走过
    assert a.exec_calls("/confirm") == a.bank_confirm_clicks(), (a.clicks, a.bank.calls)
    for r in replies:
        assert_reply_clean(r)
    problems = verify_records(a.audit.records())
    assert problems.ok, problems

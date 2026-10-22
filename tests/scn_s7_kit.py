"""S7 场景回归的公共工具：拨动银行时钟、跑一轮提醒引擎、记忆写入的快捷步骤。

银行时钟要往后拨几天到几周（续费、定时转账、生日），授权令牌的有效期因此设得足够长；
令牌、确认框仍走与真人相同的路径（测试脚本扮演用户点确认框）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from agent_harness import AgentHarness, agent_harness
from aurix_agent.graph import Reply
from aurix_common.clock import FixedClock
from executor_harness import PLUS1, T0
from fake_lantai import USER_ID
from scenario_bank import ScenarioLantai
from scenario_kit import node, plan

USER = USER_ID
TOKEN_DAYS = 120


@asynccontextmanager
async def s7(**kw: Any) -> AsyncIterator[AgentHarness]:
    def bank(clock: FixedClock) -> ScenarioLantai:
        return ScenarioLantai(clock, token_expires_at=T0 + timedelta(days=TOKEN_DAYS))

    async with agent_harness(bank_factory=bank, **kw) as a:
        yield a


def at(a: AgentHarness, month: int, day: int, hour: int = 9, minute: int = 0) -> None:
    """把银行时钟拨到 2026 年的某一刻（演示时由用户在澜台前端拨）。"""
    a.h.clock.set(datetime(2026, month, day, hour, minute, tzinfo=PLUS1))


def rows(dialog: dict[str, Any]) -> dict[str, str]:
    """确认框里的"标签 → 值"。助手填写的自由文本标签带"（助手填写）"，这里去掉后比较。"""
    return {r["label"].removesuffix("（助手填写）"): r["value"] for r in dialog["rows"]}


async def remember(a: AgentHarness, text: str, **args: Any) -> tuple[Reply, dict[str, Any]]:
    """用户说一句话，大模型提交 remember_relation，用户在确认框里点确认。"""
    a.script([plan("记住关系", node("n1", "remember_relation", **args))])
    task = a.say_later(text)
    d = await a.click("confirm")
    return await task, d


def v1_writes(a: AgentHarness) -> int:
    """对 /api/v1 的写请求次数（提醒引擎只读：拨钟、轮询前后应当不变）。"""
    return sum(1 for m, p in a.bank.calls if p.startswith("/api/v1/") and m != "GET")

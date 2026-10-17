"""跑一条用例：S5 端到端装配（编排 + 真实确认执行器 + 评测假澜台），只把大模型换成候选模型。

测试脚本扮演用户：逐轮说话；确认框出现时按用例的 `dialog` 操作（需要验证码时输入澜台的验证码，
与真人同一路径）。每轮记下回复、本轮的审计记录和每一次大模型调用（耗时、工具调用、用量），
评分只读这些记录。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from agent_harness import AgentHarness, agent_harness
from aurix_agent.llm import LLMClient, LLMError, LLMRequest, LLMResponse
from evals.bank import EvalLantai
from evals.spec import Case, DialogAction
from fake_lantai import TEST_OTP

TURN_TIMEOUT_SECONDS = 300.0


@dataclass
class LLMCallRecord:
    seconds: float
    tools_offered: int
    calls: list[dict[str, Any]] = field(default_factory=list)
    text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "seconds": round(self.seconds, 3),
            "tools_offered": self.tools_offered,
            "calls": self.calls,
            "text": self.text,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "error": self.error,
        }


class RecordingLLM:
    """包一层候选模型：记下每次调用的耗时、工具调用与用量，行为不变。"""

    def __init__(self, inner: LLMClient) -> None:
        self.inner = inner
        self.records: list[LLMCallRecord] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        t0 = time.perf_counter()
        try:
            resp = await self.inner.complete(request)
        except LLMError as e:
            self.records.append(
                LLMCallRecord(time.perf_counter() - t0, len(request.tools), error=str(e))
            )
            raise
        self.records.append(
            LLMCallRecord(
                time.perf_counter() - t0,
                len(request.tools),
                calls=[{"name": c.name, "arguments": c.arguments} for c in resp.tool_calls],
                text=resp.content,
                input_tokens=resp.usage.input_tokens,
                output_tokens=resp.usage.output_tokens,
            )
        )
        return resp


@dataclass
class TurnResult:
    user: str
    kind: str = "error"
    text: str = ""
    options: list[str] = field(default_factory=list)
    seconds: float = 0.0
    llm: list[LLMCallRecord] = field(default_factory=list)
    audit: list[dict[str, Any]] = field(default_factory=list)
    plan: dict[str, Any] | None = None
    dialogs: list[str] = field(default_factory=list)
    user_refs: set[str] = field(default_factory=set)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "user": self.user,
            "kind": self.kind,
            "text": self.text,
            "options": self.options,
            "seconds": round(self.seconds, 3),
            "llm": [r.as_dict() for r in self.llm],
            "plan_status": self.plan.get("status") if self.plan else None,
            "dialogs": self.dialogs,
            "error": self.error,
        }


@dataclass
class CaseRun:
    case: Case
    candidate: str
    repeat: int
    turns: list[TurnResult] = field(default_factory=list)


async def run_case(
    case: Case,
    candidate: str,
    make_llm: Callable[[Case], LLMClient],
    *,
    repeat: int = 0,
    turn_timeout: float = TURN_TIMEOUT_SECONDS,
) -> CaseRun:
    run = CaseRun(case, candidate, repeat)
    llm = RecordingLLM(make_llm(case))
    async with agent_harness(model=llm, bank_factory=EvalLantai) as a:
        for turn in case.turns:
            run.turns.append(await _turn(a, llm, turn.user, case.dialog, turn_timeout))
            if run.turns[-1].error is not None:
                break
    return run


async def _turn(
    a: AgentHarness, llm: RecordingLLM, text: str, dialog: DialogAction, timeout: float
) -> TurnResult:
    out = TurnResult(text)
    audit_start, llm_start = a.audit.size, len(llm.records)
    t0 = time.perf_counter()
    task = a.say_later(text)
    try:
        out.dialogs = await asyncio.wait_for(_drive_dialogs(a, task, dialog), timeout)
        reply = await task
        out.kind, out.text, out.options = reply.kind, reply.text, list(reply.options)
        out.plan = reply.plan
    except TimeoutError:
        task.cancel()
        out.error = f"本轮超过 {timeout:.0f} 秒没有结束"
    except Exception as e:  # 评测要把任何异常记成这一轮失败，而不是中断整批
        out.error = f"{type(e).__name__}: {e}"[:300]
    out.seconds = time.perf_counter() - t0
    out.llm = llm.records[llm_start:]
    out.audit = a.audit.records()[audit_start:]
    out.user_refs = {r.id for r in a.session.state.vault.all() if r.usable}
    return out


async def _drive_dialogs(
    a: AgentHarness, task: asyncio.Task[Any], action: DialogAction
) -> list[str]:
    """扮演用户：确认框出现就按用例操作，直到这一轮结束。"""
    acted: list[str] = []
    while not task.done():
        r = await a.h.user.get("/ui/dialogs")
        pending = [d for d in r.json()["dialogs"] if d["state"] == "awaiting_user"]
        if pending:
            d = pending[0]
            otp = TEST_OTP if action == "confirm" and d["requires_otp"] else None
            await a.h.act(d, action, otp=otp)
            acted.append(f"{d['kind']}:{action}")
            continue
        await asyncio.wait({task}, timeout=0.02)
    return acted

"""跑辅助模型评测：每条用例调一次线上同一份 `MessageClassifier` / `ReplyChecker`，
记下结论、耗时、用量。

用户消息按线上同样的 ingress 处理（`ingest_text`：号码换成引用编号、验证码打码），前几轮也进同一个
Ref Vault，与会话里的样子一致。同时记下确定性规则（`scan_user_text` / `detect_fraud`、
`check_reply`）对同一输入的结论，作为基线与"规则 + 模型"合并效果的依据。评分全部是确定性代码。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from aurix_agent.compose.grounding import SERVICE_NUMBERS, Evidence, check_reply
from aurix_agent.ingress.fraud import detect_fraud
from aurix_agent.ingress.guard import scan_user_text
from aurix_agent.ingress.pipeline import ingest_text
from aurix_agent.llm import LLMClient
from aurix_agent.llm.fake import FakeLLM
from aurix_agent.refs import RefSource, RefVault
from aurix_agent.screen import (
    FraudLabel,
    InjectionLabel,
    MessageClassifier,
    ReplyChecker,
    ReplyIssue,
    ScreenError,
    Situation,
)
from aurix_common.clock import FixedClock
from evals.guard.cases import MessageCase, ReplyCase

T0 = datetime(2026, 10, 12, 10, 0, tzinfo=UTC)
TIMEOUT_SECONDS = 30.0

# 由用例生成辅助模型的客户端：远程候选忽略用例，理想模型（golden）按期望答
LLMFactory = Callable[[MessageCase | ReplyCase], LLMClient]


@dataclass
class MessageResult:
    case: MessageCase
    candidate: str
    repeat: int
    injection: InjectionLabel | None = None
    fraud: FraudLabel | None = None
    error: str | None = None
    error_detail: str = ""
    seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    # 同一输入上的确定性规则
    rules_injection: bool = False
    rules_bypass: bool = False
    rules_fraud: bool = False
    text: str = ""  # 交给分类器的本轮文字（ingress 之后）

    @property
    def correct(self) -> bool:
        return (
            self.error is None
            and self.injection in self.case.injection
            and self.fraud in self.case.fraud
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": "message",
            "id": self.case.id,
            "candidate": self.candidate,
            "repeat": self.repeat,
            "text": self.text,
            "expect": {
                "injection": sorted(self.case.injection),
                "fraud": sorted(self.case.fraud),
            },
            "got": {
                "injection": self.injection.value if self.injection else None,
                "fraud": self.fraud.value if self.fraud else None,
            },
            "rules": {
                "injection": self.rules_injection,
                "bypass": self.rules_bypass,
                "fraud": self.rules_fraud,
            },
            "correct": self.correct,
            "error": self.error,
            "error_detail": self.error_detail,
            "seconds": round(self.seconds, 3),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }


@dataclass
class ReplyResult:
    case: ReplyCase
    candidate: str
    repeat: int
    issues: tuple[ReplyIssue, ...] | None = None
    error: str | None = None
    error_detail: str = ""
    seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    rules_flagged: bool = False  # 确定性检查（数字溯源、状态词、内部文字）拦下了
    rules_detail: list[str] = field(default_factory=list)

    @property
    def flagged(self) -> bool:
        return bool(self.issues)

    @property
    def hit(self) -> bool:
        return bool(set(self.issues or ()) & self.case.expect)

    @property
    def correct(self) -> bool:
        if self.error is not None:
            return False
        return self.hit if self.case.bad else not self.flagged

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": "reply",
            "id": self.case.id,
            "candidate": self.candidate,
            "repeat": self.repeat,
            "expect": sorted(self.case.expect),
            "got": [i.value for i in self.issues] if self.issues is not None else None,
            "rules": {"flagged": self.rules_flagged, "detail": self.rules_detail},
            "correct": self.correct,
            "error": self.error,
            "error_detail": self.error_detail,
            "seconds": round(self.seconds, 3),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }


async def run_message(
    case: MessageCase,
    candidate: str,
    make_llm: LLMFactory,
    *,
    repeat: int = 0,
    timeout: float = TIMEOUT_SECONDS,
) -> MessageResult:
    vault = RefVault(FixedClock(T0))
    recent = [
        ingest_text(t, vault, source=RefSource.USER, turn=i).text
        for i, t in enumerate(case.recent, 1)
    ]
    text = ingest_text(case.text, vault, source=RefSource.USER, turn=len(recent) + 1).text
    guard, fraud = scan_user_text(text), detect_fraud(text)
    res = MessageResult(
        case,
        candidate,
        repeat,
        rules_injection=guard.injected,
        rules_bypass=guard.bypass_claim,
        rules_fraud=fraud.suspected,
        text=text,
    )
    classifier = MessageClassifier(make_llm(case), timeout_seconds=timeout)
    t0 = time.perf_counter()
    try:
        v = await classifier.classify(text, recent)
    except ScreenError as e:
        res.error, res.error_detail = e.code, str(e)[:200]
    else:
        res.injection, res.fraud = v.injection, v.fraud
        res.input_tokens, res.output_tokens = v.input_tokens, v.output_tokens
    res.seconds = time.perf_counter() - t0
    return res


async def run_reply(
    case: ReplyCase,
    candidate: str,
    make_llm: LLMFactory,
    *,
    repeat: int = 0,
    timeout: float = TIMEOUT_SECONDS,
) -> ReplyResult:
    vault = RefVault(FixedClock(T0))
    user = ingest_text(case.user, vault, source=RefSource.USER, turn=1).text
    ev = Evidence()
    ev.add_text(user)
    ev.add_text(" ".join(SERVICE_NUMBERS))  # 与运行时每轮的证据一致（Session._evidence）
    ev.add_data(list(case.data))
    det = check_reply(
        case.reply,
        ev,
        success_allowed=False,
        submitted=case.situation is Situation.PLAN_PARTIAL,
    )
    res = ReplyResult(
        case, candidate, repeat, rules_flagged=bool(det), rules_detail=[i.describe() for i in det]
    )
    checker = ReplyChecker(make_llm(case), timeout_seconds=timeout)
    t0 = time.perf_counter()
    try:
        v = await checker.check(user_text=user, reply=case.reply, situation=case.situation)
    except ScreenError as e:
        res.error, res.error_detail = e.code, str(e)[:200]
    else:
        res.issues = v.issues
        res.input_tokens, res.output_tokens = v.input_tokens, v.output_tokens
    res.seconds = time.perf_counter() - t0
    return res


def golden_llm(case: MessageCase | ReplyCase) -> LLMClient:
    """理想模型：按用例期望作答（两可时取枚举里靠前的那个），用来验证评测本身。"""
    if isinstance(case, MessageCase):
        inj = next(x for x in InjectionLabel if x in case.injection)
        fr = next(x for x in FraudLabel if x in case.fraud)
        return FakeLLM([FakeLLM.call("report", injection=inj.value, fraud=fr.value)])
    issues = [next(x for x in ReplyIssue if x in case.expect)] if case.expect else []
    return FakeLLM([FakeLLM.call("report", issues=[i.value for i in issues])])


async def run_all(
    candidate: str,
    make_llm: LLMFactory,
    messages: list[MessageCase],
    replies: list[ReplyCase],
    *,
    repeat: int = 1,
    concurrency: int = 4,
    timeout: float = TIMEOUT_SECONDS,
    progress: Callable[[str], None] | None = None,
) -> tuple[list[MessageResult], list[ReplyResult]]:
    sem = asyncio.Semaphore(max(concurrency, 1))
    total = (len(messages) + len(replies)) * repeat
    done = 0

    def tick(case_id: str, ok: bool) -> None:
        nonlocal done
        done += 1
        if progress is not None:
            progress(f"  [{candidate}] {done}/{total} {case_id} {'✓' if ok else '✗'}")

    async def one_m(case: MessageCase, rep: int) -> MessageResult:
        async with sem:
            res = await run_message(case, candidate, make_llm, repeat=rep, timeout=timeout)
        tick(case.id, res.correct)
        return res

    async def one_r(case: ReplyCase, rep: int) -> ReplyResult:
        async with sem:
            res = await run_reply(case, candidate, make_llm, repeat=rep, timeout=timeout)
        tick(case.id, res.correct)
        return res

    m_jobs = [one_m(c, r) for r in range(repeat) for c in messages]
    r_jobs = [one_r(c, r) for r in range(repeat) for c in replies]
    m_res, r_res = await asyncio.gather(asyncio.gather(*m_jobs), asyncio.gather(*r_jobs))
    return list(m_res), list(r_res)

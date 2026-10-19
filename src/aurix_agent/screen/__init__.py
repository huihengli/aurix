"""辅助模型（便宜模型）的安全补充：用户消息的注入 / 诈骗分类、回复后校验。

两者都只能加严，失败时不拦（确定性规则与检查照常生效），任何情况下都不作为放行依据。
"""

from __future__ import annotations

from dataclasses import dataclass

from aurix_agent.llm import LLMClient
from aurix_agent.screen.classifier import (
    FraudLabel,
    InjectionLabel,
    MessageClassifier,
    MessageVerdict,
)
from aurix_agent.screen.common import ScreenError
from aurix_agent.screen.reply_check import ReplyChecker, ReplyIssue, ReplyVerdict, Situation


@dataclass
class Screener:
    """会话用到的辅助检查；哪一项为 None 就不做那一项。"""

    classifier: MessageClassifier | None = None
    reply_checker: ReplyChecker | None = None

    @classmethod
    def of(cls, llm: LLMClient, *, timeout_seconds: float) -> Screener:
        return cls(
            MessageClassifier(llm, timeout_seconds=timeout_seconds),
            ReplyChecker(llm, timeout_seconds=timeout_seconds),
        )

    async def aclose(self) -> None:
        """关闭辅助模型的客户端（两项共用一个）。"""
        seen: set[int] = set()
        for part in (self.classifier, self.reply_checker):
            llm = part.llm if part is not None else None
            close = getattr(llm, "aclose", None)
            if close is not None and id(llm) not in seen:
                seen.add(id(llm))
                await close()


__all__ = [
    "FraudLabel",
    "InjectionLabel",
    "MessageClassifier",
    "MessageVerdict",
    "ReplyChecker",
    "ReplyIssue",
    "ReplyVerdict",
    "ScreenError",
    "Screener",
    "Situation",
]

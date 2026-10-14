"""脚本化的假模型，供所有测试使用，保证安全层测试可重复、不依赖模型随机性。

用法：
    llm = FakeLLM([
        FakeLLM.call("list_payees", q="张三"),
        FakeLLM.text("找到了收款人张三。"),
    ])
每次 complete() 按顺序消耗一步；某一步也可以是函数，根据请求内容动态生成响应。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from itertools import count
from typing import Any

from aurix_agent.llm.client import LLMRequest, LLMResponse, ToolCall

Step = LLMResponse | Callable[[LLMRequest], LLMResponse]


class FakeLLMError(AssertionError):
    """脚本与实际调用不符：脚本用完了，或调用了请求里没提供的工具。"""


_ids = count(1)


class FakeLLM:
    def __init__(self, script: Iterable[Step]) -> None:
        self._script: deque[Step] = deque(script)
        self.requests: list[LLMRequest] = []

    @property
    def remaining(self) -> int:
        return len(self._script)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if not self._script:
            raise FakeLLMError(f"脚本已用完，但收到第 {len(self.requests)} 次调用")
        step = self._script.popleft()
        response = step(request) if callable(step) else step
        offered = {t.name for t in request.tools}
        for call in response.tool_calls:
            if call.name not in offered:
                raise FakeLLMError(f"脚本调用了未提供的工具 {call.name!r}，可用：{sorted(offered)}")
        return response

    def assert_exhausted(self) -> None:
        if self._script:
            raise FakeLLMError(f"脚本还剩 {len(self._script)} 步未被使用")

    @staticmethod
    def text(content: str) -> LLMResponse:
        return LLMResponse(content=content, stop_reason="end_turn")

    @staticmethod
    def call(name: str, /, **arguments: Any) -> LLMResponse:
        return FakeLLM.calls((name, arguments))

    @staticmethod
    def calls(*items: tuple[str, dict[str, Any]], content: str = "") -> LLMResponse:
        return LLMResponse(
            content=content,
            tool_calls=[ToolCall(id=f"call_{next(_ids)}", name=n, arguments=a) for n, a in items],
            stop_reason="tool_use",
        )

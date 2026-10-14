"""与具体模型无关的请求 / 响应结构和 LLMClient 接口。"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class ToolSpec(BaseModel):
    name: str
    description: str
    input_schema: dict[str, Any]
    # 要求模型严格遵守 input_schema（敏感引用的动态枚举依赖它）
    strict: bool = True


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class Message(BaseModel):
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    # role == "tool" 时，对应的 ToolCall.id
    tool_call_id: str | None = None


class LLMRequest(BaseModel):
    system: str | None = None
    messages: list[Message]
    tools: list[ToolSpec] = Field(default_factory=list)
    # "auto" / "any" / "none" / 指定工具名
    tool_choice: str = "auto"
    max_tokens: int = 2048
    temperature: float = 0.0


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0


StopReason = Literal["end_turn", "tool_use", "max_tokens"]


class LLMResponse(BaseModel):
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    stop_reason: StopReason = "end_turn"
    usage: Usage = Field(default_factory=Usage)


class LLMError(RuntimeError):
    """模型调用失败（网络、限流、输出无法解析等）。"""


class LLMClient(Protocol):
    async def complete(self, request: LLMRequest) -> LLMResponse: ...

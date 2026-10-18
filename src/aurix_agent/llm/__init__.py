"""大模型接入。业务代码只依赖 LLMClient 接口，具体模型在 S5a 实测后接入。"""

from aurix_agent.llm.client import (
    LLMClient,
    LLMError,
    LLMRequest,
    LLMResponse,
    Message,
    ToolCall,
    ToolSpec,
    Usage,
)
from aurix_agent.llm.fake import FakeLLM, FakeLLMError
from aurix_agent.llm.openai_compat import (
    OpenAICompatClient,
    create_guard_client,
    create_llm_client,
)

__all__ = [
    "FakeLLM",
    "FakeLLMError",
    "LLMClient",
    "LLMError",
    "LLMRequest",
    "LLMResponse",
    "Message",
    "OpenAICompatClient",
    "ToolCall",
    "ToolSpec",
    "Usage",
    "create_guard_client",
    "create_llm_client",
]

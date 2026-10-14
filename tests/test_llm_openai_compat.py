import json
from typing import Any

import httpx
import pytest

from aurix_agent.llm import (
    LLMError,
    LLMRequest,
    Message,
    OpenAICompatClient,
    ToolCall,
    ToolSpec,
    create_llm_client,
)
from aurix_common.config import ExecutorSettings, RuntimeSettings

KEY = "sk-test-0123456789abcdef"
TOOL = ToolSpec(
    name="list_payees",
    description="查询收款人",
    input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
)


def client(handler: Any, **kw: Any) -> OpenAICompatClient:
    return OpenAICompatClient(
        base_url="https://llm.example.com/v1/",
        api_key=KEY,
        model="test-model",
        transport=httpx.MockTransport(handler),
        **kw,
    )


def ok(message: dict[str, Any], finish: str = "stop") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        },
    )


async def test_request_mapping() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return ok({"role": "assistant", "content": "好的"})

    request = LLMRequest(
        system="你是 Aurix",
        messages=[
            Message(role="user", content="给张三转200"),
            Message(
                role="assistant",
                tool_calls=[ToolCall(id="c1", name="list_payees", arguments={"q": "张三"})],
            ),
            Message(role="tool", tool_call_id="c1", content='{"items": []}'),
        ],
        tools=[TOOL],
        tool_choice="any",
    )
    resp = await client(handler).complete(request)

    assert seen["url"] == "https://llm.example.com/v1/chat/completions"
    assert seen["auth"] == f"Bearer {KEY}"
    body = seen["body"]
    assert body["model"] == "test-model"
    assert [m["role"] for m in body["messages"]] == ["system", "user", "assistant", "tool"]
    assert json.loads(body["messages"][2]["tool_calls"][0]["function"]["arguments"]) == {
        "q": "张三"
    }
    assert body["messages"][3]["tool_call_id"] == "c1"
    assert body["tools"][0]["function"]["strict"] is True
    assert body["tool_choice"] == "required"
    assert resp.content == "好的"
    assert resp.stop_reason == "end_turn"
    assert resp.usage.input_tokens == 12


async def test_strict_can_be_disabled_and_tool_choice_by_name() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(json.loads(req.content))
        return ok({"content": "x"})

    await client(handler, strict_tools=False).complete(
        LLMRequest(
            messages=[Message(role="user", content="hi")], tools=[TOOL], tool_choice="list_payees"
        )
    )
    assert "strict" not in seen["tools"][0]["function"]
    assert seen["tool_choice"] == {"type": "function", "function": {"name": "list_payees"}}


async def test_parses_tool_calls() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return ok(
            {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_9",
                        "type": "function",
                        "function": {"name": "list_payees", "arguments": '{"q": "张三"}'},
                    }
                ],
            },
            finish="tool_calls",
        )

    resp = await client(handler).complete(
        LLMRequest(messages=[Message(role="user", content="hi")], tools=[TOOL])
    )
    assert resp.stop_reason == "tool_use"
    assert resp.tool_calls[0].arguments == {"q": "张三"}
    assert resp.content == ""


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, json={"error": {"message": f"Incorrect API key provided: {KEY}"}}),
        httpx.Response(500, text="boom"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {"id": "c", "function": {"name": "x", "arguments": "{bad"}}
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        ),
    ],
)
async def test_errors_become_llm_error(response: httpx.Response) -> None:
    with pytest.raises(LLMError) as e:
        await client(lambda req: response).complete(
            LLMRequest(messages=[Message(role="user", content="hi")])
        )
    assert e.value.__cause__ is None


async def test_network_error() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(LLMError):
        await client(handler).complete(LLMRequest(messages=[Message(role="user", content="hi")]))


def test_key_not_in_repr() -> None:
    assert KEY not in repr(client(lambda r: ok({})))


# ---- 从 .env 读取 ----


def test_reads_llm_settings_from_env_file(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        monkeypatch.delenv(var, raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "LLM_BASE_URL=https://llm.example.com/v1\nLLM_API_KEY=" + KEY + "\nLLM_MODEL=test-model\n",
        encoding="utf-8",
    )
    settings = RuntimeSettings(_env_file=env)  # type: ignore[call-arg]
    assert settings.llm_base_url == "https://llm.example.com/v1"
    assert settings.llm_model == "test-model"
    assert KEY not in repr(settings)
    assert isinstance(create_llm_client(settings), OpenAICompatClient)


def test_missing_settings_named(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        monkeypatch.delenv(var, raising=False)
    settings = RuntimeSettings(_env_file=None, llm_base_url="https://x")  # type: ignore[call-arg]
    with pytest.raises(LLMError, match="LLM_API_KEY, LLM_MODEL"):
        create_llm_client(settings)


def test_executor_has_no_llm_settings() -> None:
    fields = ExecutorSettings.model_fields
    assert not any(name.startswith("llm_") for name in fields)

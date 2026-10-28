import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from aurix_agent.graph.tools import build_tools
from aurix_agent.ingress.extract import NumberKind
from aurix_agent.llm import (
    LLMError,
    LLMRequest,
    Message,
    OpenAICompatClient,
    ToolCall,
    ToolSpec,
    create_llm_client,
)
from aurix_agent.refs import RefSource, RefVault
from aurix_common.clock import FixedClock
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


def _real_tools() -> list[ToolSpec]:
    """线上每轮实际给大模型的工具（含 submit_plan 的 anyOf 节点与动态引用枚举）。"""
    vault = RefVault(FixedClock(datetime(2026, 10, 12, tzinfo=UTC)))
    vault.add(NumberKind.ACCOUNT, "6217000040003456", RefSource.USER, turn=1)
    return build_tools(vault, allow_write=True, reservations=["rsv_001"])


async def _sent_tools(strict_tools: bool) -> list[dict[str, Any]]:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(json.loads(req.content))
        return ok({"content": "x"})

    await client(handler, strict_tools=strict_tools).complete(
        LLMRequest(messages=[Message(role="user", content="hi")], tools=_real_tools())
    )
    tools: list[dict[str, Any]] = seen["tools"]
    return tools


def _walk(schema: Any) -> list[dict[str, Any]]:
    if isinstance(schema, list):
        return [x for s in schema for x in _walk(s)]
    if not isinstance(schema, dict):
        return []
    return [schema, *(x for v in schema.values() for x in _walk(v))]


async def test_non_strict_tools_drop_nulls_and_make_optional_fields_omittable() -> None:
    """不用严格模式时参数里不该出现 null：有的网关遇到 null 会把工具参数 JSON 截断。"""
    tools = {t["function"]["name"]: t["function"]["parameters"] for t in await _sent_tools(False)}
    for name, params in tools.items():
        for node in _walk(params):
            t = node.get("type")
            assert t != "null" and not (isinstance(t, list) and "null" in t), name
            assert None not in node.get("enum", []), name
    # 只读工具：必填的仍必填，可选的不再列为必填
    txn = tools["list_transactions"]
    assert txn["required"] == ["account_id"]
    assert txn["properties"]["limit"]["type"] == "integer"
    # 计划节点：tool / args / id / depends_on 仍必填，when、for_each、fund_from 等可省略
    branch = next(
        b
        for b in tools["submit_plan"]["properties"]["nodes"]["items"]["anyOf"]
        if b["properties"]["tool"]["enum"] == ["prepare_transfer"]
    )
    assert set(branch["required"]) == {"id", "tool", "args", "depends_on"}
    assert branch["properties"]["fund_from"] == {
        "type": "string",
        "enum": ["rsv_001"],
        "description": branch["properties"]["fund_from"]["description"],
    }
    args = branch["properties"]["args"]
    assert set(args["required"]) == {"amount", "from_account_id"}
    assert args["properties"]["payee_account_ref"]["enum"] == ["sec_acct_01"]


async def test_strict_tools_keep_strict_form() -> None:
    sent = await _sent_tools(True)
    original = {t.name: t.input_schema for t in _real_tools()}
    for t in sent:
        assert t["function"]["strict"] is True
        assert t["function"]["parameters"] == original[t["function"]["name"]]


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


async def test_truncated_output_is_reported_as_max_tokens() -> None:
    """思考型模型把输出预算全花在推理上：finish_reason=length、正文为空（实测 kimi-k3）。"""

    def handler(req: httpx.Request) -> httpx.Response:
        return ok({"role": "assistant", "content": ""}, finish="length")

    resp = await client(handler).complete(LLMRequest(messages=[Message(role="user", content="x")]))
    assert resp.stop_reason == "max_tokens"
    assert resp.content == "" and resp.tool_calls == []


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


@pytest.mark.parametrize(
    ("body", "want"),
    [
        # 阿里云 MaaS 的平铺结构（未开通的产品就是这样回 400）：别退化成 "HTTP 400: None"
        (
            {"code": "InvalidParameter", "message": "The product is not activated"},
            "InvalidParameter: The product is not activated",
        ),
        # 少了 message 的平铺结构、结构完全看不懂，都退回原文，不留空
        ({"code": "BadRequest"}, "BadRequest"),
        ({"unexpected": 1}, "unexpected"),
    ],
)
async def test_error_message_falls_back_to_flat_body(body: dict[str, Any], want: str) -> None:
    resp = httpx.Response(400, json=body)
    with pytest.raises(LLMError) as e:
        await client(lambda req: resp).complete(
            LLMRequest(messages=[Message(role="user", content="hi")])
        )
    message = str(e.value)
    assert message.startswith("大模型返回 HTTP 400: ") and want in message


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


# DeepSeek 实测输出：工具调用写进了正文，finish_reason 是 stop
DSML = (
    "我先算一下。<｜｜DSML｜｜ calls>\n"
    '<｜｜DSML｜｜ invoke name="calc">\n'
    '<｜｜DSML｜｜ parameter name="expression" string="true">1500+200+0.01'
    "</｜｜DSML｜｜ parameter>\n"
    '<｜｜DSML｜｜ parameter name="op" string="true">eval</｜｜DSML｜｜ parameter>\n'
    "</｜｜DSML｜｜ invoke>\n"
    '<｜DSML｜invoke name="list_transactions">'
    '<｜DSML｜parameter name="account_id" string="true">acc_001</｜DSML｜parameter>'
    '<｜DSML｜parameter name="limit" string="false">20</｜DSML｜parameter>'
    "</｜DSML｜invoke>\n"
    "</｜｜DSML｜｜ calls>"
)


async def test_dsml_markup_in_content_becomes_tool_calls() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return ok({"role": "assistant", "content": DSML}, finish="stop")

    resp = await client(handler).complete(LLMRequest(messages=[Message(role="user", content="x")]))
    assert resp.content == "我先算一下。"
    assert "DSML" not in resp.content
    assert resp.stop_reason == "tool_use"
    assert [(c.name, c.arguments) for c in resp.tool_calls] == [
        ("calc", {"expression": "1500+200+0.01", "op": "eval"}),
        ("list_transactions", {"account_id": "acc_001", "limit": 20}),
    ]
    assert len({c.id for c in resp.tool_calls}) == 2


@pytest.mark.parametrize(
    "content",
    [
        '<｜DSML｜invoke name="calc"><｜DSML｜parameter name="op" string="true">ev',  # 被截断
        "<｜DSML｜calls></｜DSML｜calls>",
    ],
)
async def test_broken_dsml_markup_is_an_error_not_a_reply(content: str) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return ok({"role": "assistant", "content": content})

    with pytest.raises(LLMError, match="无法解析"):
        await client(handler).complete(LLMRequest(messages=[Message(role="user", content="x")]))


async def test_plain_text_without_markup_is_unchanged() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return ok({"role": "assistant", "content": "竖线｜不是标记，DSML 这个词也不是"})

    resp = await client(handler).complete(LLMRequest(messages=[Message(role="user", content="x")]))
    assert resp.content == "竖线｜不是标记，DSML 这个词也不是" and resp.tool_calls == []

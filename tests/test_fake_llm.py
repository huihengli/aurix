import pytest

from aurix_agent.llm import FakeLLM, FakeLLMError, LLMRequest, LLMResponse, Message, ToolSpec

TOOLS = [ToolSpec(name="list_payees", description="查询收款人", input_schema={"type": "object"})]


def req(text: str = "给张三转200") -> LLMRequest:
    return LLMRequest(messages=[Message(role="user", content=text)], tools=TOOLS)


async def test_follows_script_and_records_requests() -> None:
    llm = FakeLLM([FakeLLM.call("list_payees", q="张三"), FakeLLM.text("找到了")])
    r1 = await llm.complete(req())
    assert r1.stop_reason == "tool_use"
    assert r1.tool_calls[0].name == "list_payees"
    assert r1.tool_calls[0].arguments == {"q": "张三"}
    r2 = await llm.complete(req())
    assert r2.content == "找到了"
    assert len(llm.requests) == 2
    llm.assert_exhausted()


async def test_dynamic_step() -> None:
    def echo(r: LLMRequest) -> LLMResponse:
        return FakeLLM.text(r.messages[-1].content)

    llm = FakeLLM([echo])
    assert (await llm.complete(req("你好"))).content == "你好"


async def test_exhausted_script_raises() -> None:
    llm = FakeLLM([])
    with pytest.raises(FakeLLMError):
        await llm.complete(req())


async def test_unoffered_tool_raises() -> None:
    llm = FakeLLM([FakeLLM.call("prepare_transfer", amount="200.00")])
    with pytest.raises(FakeLLMError):
        await llm.complete(req())


def test_assert_exhausted_detects_leftover() -> None:
    with pytest.raises(FakeLLMError):
        FakeLLM([FakeLLM.text("x")]).assert_exhausted()


def test_unique_call_ids() -> None:
    resp = FakeLLM.calls(("a", {}), ("b", {}))
    assert len({c.id for c in resp.tool_calls}) == 2

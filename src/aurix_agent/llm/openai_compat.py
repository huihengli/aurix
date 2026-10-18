"""OpenAI 兼容的 Chat Completions 客户端（POST {LLM_BASE_URL}/chat/completions）。

通义、DeepSeek、Kimi、智谱等以及多数网关都提供这种接口，S5a 的候选模型实测直接用它。
API 密钥只放在请求头里，不进入任何异常信息或日志。
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from aurix_agent.llm.client import LLMError, LLMRequest, LLMResponse, StopReason, ToolCall, Usage
from aurix_common.config import RuntimeSettings

_STOP: dict[str, StopReason] = {"tool_calls": "tool_use", "length": "max_tokens"}


class OpenAICompatClient:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_seconds: float = 60.0,
        strict_tools: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._model = model
        self._strict_tools = strict_tools
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout_seconds,
            transport=transport,
        )

    def __repr__(self) -> str:
        return f"OpenAICompatClient(base_url={str(self._http.base_url)!r}, model={self._model!r})"

    async def aclose(self) -> None:
        await self._http.aclose()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        try:
            resp = await self._http.post("/chat/completions", json=self._to_payload(request))
        except httpx.HTTPError as e:
            raise LLMError(f"大模型请求失败：{type(e).__name__}") from None
        if resp.status_code >= 400:
            raise LLMError(f"大模型返回 HTTP {resp.status_code}: {_error_message(resp)}")
        try:
            return _parse_response(resp.json())
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise LLMError(f"大模型响应无法解析：{e}") from None

    def _to_payload(self, request: LLMRequest) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        for m in request.messages:
            if m.role == "tool":
                messages.append(
                    {"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content}
                )
            elif m.role == "assistant" and m.tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": m.content or None,
                        "tool_calls": [
                            {
                                "id": c.id,
                                "type": "function",
                                "function": {
                                    "name": c.name,
                                    "arguments": json.dumps(c.arguments, ensure_ascii=False),
                                },
                            }
                            for c in m.tool_calls
                        ],
                    }
                )
            else:
                messages.append({"role": m.role, "content": m.content})

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
        }
        if request.tools:
            payload["tools"] = [
                self._tool(t.name, t.description, t.input_schema, t.strict) for t in request.tools
            ]
            payload["tool_choice"] = _tool_choice(request.tool_choice)
        return payload

    def _tool(self, name: str, desc: str, schema: dict[str, Any], strict: bool) -> dict[str, Any]:
        if self._strict_tools and strict:
            fn: dict[str, Any] = {"name": name, "description": desc, "parameters": schema}
            fn["strict"] = True
        else:
            fn = {"name": name, "description": desc, "parameters": optional_form(schema)}
        return {"type": "function", "function": fn}


def create_llm_client(settings: RuntimeSettings) -> OpenAICompatClient:
    """从 .env（LLM_BASE_URL / LLM_API_KEY / LLM_MODEL）创建客户端；缺项时报出缺哪一个。"""
    base_url, model = settings.llm_base_url, settings.llm_model
    api_key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else ""
    if not (base_url and api_key and model):
        missing = [
            env
            for env, value in (
                ("LLM_BASE_URL", base_url),
                ("LLM_API_KEY", api_key),
                ("LLM_MODEL", model),
            )
            if not value
        ]
        raise LLMError(f"缺少大模型配置：{', '.join(missing)}（请在 .env 中设置）")
    return OpenAICompatClient(
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout_seconds=settings.llm_timeout_seconds,
        strict_tools=settings.llm_strict_tools,
    )


def optional_form(schema: Any) -> Any:
    """不用严格模式时，把"必填 + 可为 null"的可选字段改回普通写法：不必填、类型里去掉 null。

    严格模式要求所有字段都列为必填，可选字段只能写成可为 null（`graph/tools.py`），模型就会在参数里
    写出大量 null。不支持严格模式的服务商没必要这么写；而且有的网关（实测腾讯 tokenhub 转接的
    hy4-preview、mimo-v2.6-pro）遇到参数里的第一个 null 就把 JSON 截断，整个工具调用无法解析。
    改成可省略后模型直接不写这些字段，调用方本来就会先去掉 null 再使用，语义不变。
    """
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "properties" and isinstance(value, dict):
            out[key] = {name: optional_form(sub) for name, sub in value.items()}
        elif key == "items":
            out[key] = optional_form(value)
        elif key in ("anyOf", "oneOf", "allOf") and isinstance(value, list):
            out[key] = [optional_form(sub) for sub in value]
        else:
            out[key] = value
    t = out.get("type")
    if isinstance(t, list) and "null" in t:
        rest = [x for x in t if x != "null"]
        out["type"] = rest[0] if len(rest) == 1 else rest
    enum = out.get("enum")
    if isinstance(enum, list) and None in enum:
        out["enum"] = [e for e in enum if e is not None]
    props, required = schema.get("properties"), schema.get("required")
    if isinstance(props, dict) and isinstance(required, list):
        out["required"] = [k for k in required if not _nullable(props.get(k))]
    return out


def _nullable(schema: Any) -> bool:
    if not isinstance(schema, dict):
        return False
    t = schema.get("type")
    enum = schema.get("enum")
    return (isinstance(t, list) and "null" in t) or (isinstance(enum, list) and None in enum)


def _tool_choice(choice: str) -> Any:
    if choice in ("auto", "none"):
        return choice
    if choice == "any":
        return "required"
    return {"type": "function", "function": {"name": choice}}


def _parse_response(body: dict[str, Any]) -> LLMResponse:
    choice = body["choices"][0]
    msg = choice["message"]
    calls = [
        ToolCall(
            id=c["id"],
            name=c["function"]["name"],
            arguments=_parse_arguments(c["function"].get("arguments") or "{}"),
        )
        for c in msg.get("tool_calls") or []
    ]
    usage = body.get("usage") or {}
    stop: StopReason = _STOP.get(choice.get("finish_reason") or "", "end_turn")
    if calls:
        stop = "tool_use"
    return LLMResponse(
        content=msg.get("content") or "",
        tool_calls=calls,
        stop_reason=stop,
        usage=Usage(
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
        ),
    )


def _parse_arguments(raw: str | dict[str, Any]) -> dict[str, Any]:
    args = raw if isinstance(raw, dict) else json.loads(raw)
    if not isinstance(args, dict):
        raise ValueError("工具参数不是 JSON 对象")
    return args


def _error_message(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error")
        if isinstance(err, dict):
            return str(err.get("message", ""))[:200]
        return str(err)[:200]
    except ValueError:
        return resp.text[:200]

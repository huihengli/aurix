"""OpenAI 兼容的 Chat Completions 客户端（POST {LLM_BASE_URL}/chat/completions）。

通义、DeepSeek、Kimi、智谱等以及多数网关都提供这种接口，S5a 的候选模型实测直接用它。
API 密钥只放在请求头里，不进入任何异常信息或日志。
"""

from __future__ import annotations

import json
import re
import uuid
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


def create_guard_client(settings: RuntimeSettings) -> OpenAICompatClient | None:
    """辅助模型（GUARD_LLM_*）；没配齐就返回 None，只用确定性规则。"""
    base_url, model = settings.guard_llm_base_url, settings.guard_llm_model
    api_key = settings.guard_llm_api_key.get_secret_value() if settings.guard_llm_api_key else ""
    if not (base_url and api_key and model):
        return None
    return OpenAICompatClient(
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout_seconds=settings.guard_llm_timeout_seconds,
        strict_tools=settings.guard_llm_strict_tools,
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
    content = msg.get("content") or ""
    if DSML_MARK.search(content):
        content, leaked = _parse_dsml(content)
        calls += leaked
    usage = body.get("usage") or {}
    stop: StopReason = _STOP.get(choice.get("finish_reason") or "", "end_turn")
    if calls:
        stop = "tool_use"
    return LLMResponse(
        content=content,
        tool_calls=calls,
        stop_reason=stop,
        usage=Usage(
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
        ),
    )


# DeepSeek 偶尔把工具调用以自家标记写进正文（finish_reason 仍是 stop），例如
#   <｜DSML｜invoke name="calc">
#   <｜DSML｜parameter name="op" string="true">eval</｜DSML｜parameter>
#   </｜DSML｜invoke>
# 外面可能再包一层 <｜DSML｜calls> / function_calls。实测原样当成回复显示给了用户。
_TAG = r"[｜|]+\s*DSML\s*[｜|]+\s*"
_OPEN, _CLOSE = rf"<\s*{_TAG}", rf"<\s*/\s*{_TAG}"
DSML_MARK = re.compile(rf"<\s*/?\s*{_TAG}")
_DSML_INVOKE = re.compile(rf'{_OPEN}invoke\s+name="([^"]+)"\s*>(.*?){_CLOSE}invoke\s*>', re.DOTALL)
_DSML_PARAM = re.compile(
    rf'{_OPEN}parameter\s+name="([^"]+)"(?:\s+string="(true|false)")?\s*>(.*?){_CLOSE}parameter\s*>',
    re.DOTALL,
)


def _parse_dsml(content: str) -> tuple[str, list[ToolCall]]:
    """把正文里的 DSML 工具调用标记还原成工具调用；正文只保留标记之前的文字。

    标记残缺、解析不出任何调用时抛 ValueError：按"响应无法解析"处理（重试、降级），
    无论如何不能把这种标记当成回复显示给用户。
    """
    calls: list[ToolCall] = []
    for inv in _DSML_INVOKE.finditer(content):
        args: dict[str, Any] = {}
        for name, is_string, raw in _DSML_PARAM.findall(inv.group(2)):
            args[name] = raw if is_string != "false" else json.loads(raw)
        call_id = f"call_dsml_{uuid.uuid4().hex[:12]}"
        calls.append(ToolCall(id=call_id, name=inv.group(1), arguments=args))
    if not calls:
        raise ValueError("正文里有残缺的 DSML 工具调用标记")
    first = DSML_MARK.search(content)
    head = content[: first.start()].strip() if first is not None else ""
    return head, calls


def _parse_arguments(raw: str | dict[str, Any]) -> dict[str, Any]:
    args = raw if isinstance(raw, dict) else json.loads(raw)
    if not isinstance(args, dict):
        raise ValueError("工具参数不是 JSON 对象")
    return args


def _error_message(resp: httpx.Response) -> str:
    """尽量取出服务商给的说明。

    错误结构各家不同：OpenAI 系是 `{"error": {"message": ...}}`，阿里云 MaaS 是平铺的
    `{"code": ..., "message": ...}`（未开通的产品就只这样回）。只认 `error` 的话，评测里
    这类 400 会退化成一个 "None"，看不出到底是没开通、模型名写错还是参数不支持。
    """
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:200] or f"HTTP {resp.status_code}"
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:200]
        if isinstance(err, str) and err:
            return err[:200]
        for key in ("message", "msg", "detail"):
            text = body.get(key)
            if isinstance(text, str) and text:
                code = body.get("code")
                if isinstance(code, str) and code:
                    return f"{code}: {text}"[:200]
                return text[:200]
    return resp.text[:200] or f"HTTP {resp.status_code}"

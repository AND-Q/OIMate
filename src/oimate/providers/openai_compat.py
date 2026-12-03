"""OpenAI 兼容接口适配器，支持 OpenAI、DeepSeek、Qwen 等常见模型服务"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from openai import AsyncOpenAI

from oimate.providers.base import (
    Message,
    ModelResponse,
    ReasoningDeltaChunk,
    ResponseDoneChunk,
    StreamChunk,
    TextDeltaChunk,
    TokenUsage,
    ToolCall,
    ToolSpec,
)


def _get_attr_or_key(obj: Any, key: str, default: Any = None) -> Any:
    """不管数据在字典里、对象属性里，还是 SDK 的 model_extra 里，
    都用此函数把里面的字段拿出来，防止直接报错
    """
    # 如果是空对象，直接返回默认值
    if obj is None:
        return default
    # 如果是字典，尝试按 key 取值
    if isinstance(obj, dict):
        return obj.get(key, default)
    # 如果是对象，尝试按属性取值
    val = getattr(obj, key, default)
    if val is not None:
        return val
    # OpenAI SDK 基于 Pydantic，非标准厂商字段如 reasoning_content 会落入 model_extra
    extra = getattr(obj, "model_extra", None)
    # 如果 model_extra 是字典，尝试按 key 取值
    if isinstance(extra, dict) and key in extra:
        return extra[key]
    
    # 如果以上都没有取到值，返回默认值
    return default


def normalize_openai_usage(raw_usage: Any) -> TokenUsage:
    """把 OpenAI / DeepSeek / Qwen 返回的用量字段统一转换成 TokenUsage。

    缓存命中字段兼容两种格式：
    - OpenAI / Qwen：`prompt_tokens_details.cached_tokens`
    - DeepSeek：`prompt_cache_hit_tokens`
    """
    if raw_usage is None:
        return TokenUsage()
    
    prompt_tokens = int(_get_attr_or_key(raw_usage, "prompt_tokens", 0) or 0)
    output_tokens = int(_get_attr_or_key(raw_usage, "completion_tokens", 0) or 0)

    cache_read = 0
    details = _get_attr_or_key(raw_usage, "prompt_tokens_details")
    cached_from_details = _get_attr_or_key(details, "cached_tokens")
    if cached_from_details is not None:
        cache_read = int(cached_from_details or 0)
    else:
        ds_cache_hit = _get_attr_or_key(raw_usage, "prompt_cache_hit_tokens")
        if ds_cache_hit is not None:
            cache_read = int(ds_cache_hit or 0)

    cache_read = max(0, min(cache_read, prompt_tokens))
    uncached_input = max(0, prompt_tokens - cache_read)
    return TokenUsage(
        uncached_input_tokens=uncached_input,
        cache_read_tokens=cache_read,
        cache_write_tokens=0, # DeepSeek / Qwen / OpenAI 接口没有返回缓存写入量，暂时无法统计
        output_tokens=output_tokens,
    )


def serialize_messages(messages: list[Message]) -> list[dict[str, Any]]:
    """把标准 Message 列表转成 OpenAI Chat Completions 接口所需的 JSON 列表。

    仅保留当前用户这一轮（最后一条 `user` 消息之后）assistant 消息里的
    `reasoning_content`，更早轮次的思考过程会裁剪掉，以符合 DeepSeek 等
    推理模型 API 的要求
    """
    # 找到最后一条用户消息的索引，之后的 assistant 消息才会保留 reasoning_content
    last_user_idx = -1
    for i, msg in enumerate(messages):
        if msg.role == "user":
            last_user_idx = i

    # 把消息列表转成 OpenAI 接口的格式
    out: list[dict[str, Any]] = []
    for i, msg in enumerate(messages):
        if msg.role == "system":
            out.append({"role": "system", "content": msg.content})
        elif msg.role == "user":
            out.append({"role": "user", "content": msg.content})
        elif msg.role == "assistant":
            item: dict[str, Any] = {
                "role": "assistant",
                "content": msg.content or None,
            }
            # 如果有工具调用，转换成 OpenAI 接口的 tools 字段格式
            if msg.tool_calls:
                item["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(
                                tc.arguments, ensure_ascii=False, sort_keys=True
                            ),
                        },
                    }
                    for tc in msg.tool_calls
                ]
            elif item["content"] is None:
                item["content"] = ""
            if msg.reasoning and i > last_user_idx:
                item["reasoning_content"] = msg.reasoning
            out.append(item)
        elif msg.role == "tool":
            item = {
                "role": "tool",
                "tool_call_id": msg.tool_call_id or "",
                "content": msg.content,
            }
            if msg.name:
                item["name"] = msg.name
            out.append(item)
    return out


def serialize_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
    """把工具定义列表转成 OpenAI Chat Completions 接口的 tools 参数格式"""
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            },
        }
        for spec in tools
    ]


def _parse_tool_arguments(raw: str) -> dict[str, Any]:
    """把工具调用的参数字符串解析成字典"""
    raw_stripped = raw.strip()
    if not raw_stripped:
        return {}
    try:
        parsed = json.loads(raw_stripped)
        if isinstance(parsed, dict):
            return parsed
        return {"__parse_error__": "Tool arguments must be a JSON object", "__raw__": raw}
    except json.JSONDecodeError as exc:
        return {"__parse_error__": f"Invalid JSON arguments: {exc}", "__raw__": raw}


class OpenAICompatAdapter:
    """基于 OpenAI 兼容 Chat Completions 接口的流式调用适配器"""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        temperature: float | None = None,
        client: AsyncOpenAI | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url
        self.temperature = temperature
        self._client = client or AsyncOpenAI(api_key=api_key, base_url=base_url)

    def with_temperature(self, temperature: float | None) -> OpenAICompatAdapter:
        """复用底层 HTTP 客户端，返回一个仅覆盖温度参数的新适配器实例"""
        return OpenAICompatAdapter(
            api_key="",
            model=self.model,
            base_url=self.base_url,
            temperature=temperature,
            client=self._client,
        )

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
    ) -> AsyncIterator[StreamChunk]:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": serialize_messages(messages),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            kwargs["tools"] = serialize_tools(tools)
        if self.temperature is not None:
            kwargs["temperature"] = self.temperature

        # 攒正文碎片
        content_parts: list[str] = []
        # 攒思考过程碎片
        reasoning_parts: list[str] = []
        # 攒工具调用碎片，结构按工具序号 idx 分组
        tc_builders: dict[int, dict[str, str]] = {}
        # 记录 token 用量
        usage = TokenUsage()
        # 记录结束原因
        stop_reason: str | None = None

        response_stream = await self._client.chat.completions.create(**kwargs)
        async for chunk in response_stream:
            raw_usage = getattr(chunk, "usage", None)
            if raw_usage is not None:
                usage = normalize_openai_usage(raw_usage)

            choices = getattr(chunk, "choices", None)
            if not choices:
                continue

            choice = choices[0]
            if choice.finish_reason is not None:
                stop_reason = choice.finish_reason

            delta = choice.delta
            if delta is None:
                continue
            
            reasoning_text = _get_attr_or_key(delta, "reasoning_content")
            if reasoning_text:
                reasoning_parts.append(str(reasoning_text))
                yield ReasoningDeltaChunk(text=str(reasoning_text))

            text_piece = getattr(delta, "content", None)
            if text_piece:
                content_parts.append(text_piece)
                yield TextDeltaChunk(text=text_piece)

            delta_tool_calls = getattr(delta, "tool_calls", None)
            if delta_tool_calls:
                # 流式模式下工具参数分片下发，按 index 分组暂存，等流结束后再统一解析：
                # 第 1 包：index=0, id="call_abc", name="read_file", arguments=""
                # 第 2 包：index=0, id=None, name=None, arguments='{"pa'
                # 第 3 包：index=0, id=None, name=None, arguments='th": "a.py"}'
                # 第 4 包：index=1, id="call_def", name="shell", arguments='{"command": "ls"}'
                for tc_delta in delta_tool_calls:
                    idx = tc_delta.index
                    # 首次见到该 index 时新建槽位，后续分片直接复用同一字典继续拼接
                    entry = tc_builders.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc_delta.id:
                        entry["id"] = tc_delta.id
                    fn = getattr(tc_delta, "function", None)
                    if fn is not None:
                        if fn.name:
                            entry["name"] += fn.name
                        if fn.arguments:
                            entry["arguments"] += fn.arguments

        # 循环结束后 tc_builders 会拼成如下结构，再按 index 解析为 ToolCall 列表：
        # {
        #     0: {"id": "call_abc", "name": "read_file", "arguments": '{"path": "a.py"}'},
        #     1: {"id": "call_def", "name": "shell",     "arguments": '{"command": "ls"}'},
        # }
        assembled_calls = [
            ToolCall(
                id=entry["id"] or f"call_{idx}",
                name=entry["name"],
                arguments=_parse_tool_arguments(entry["arguments"]),
            )
            for idx, entry in sorted(tc_builders.items())
        ]

        # 最后把流式输出的正文、思考过程、工具调用和用量组装成完整的 ModelResponse，yield 给上层
        yield ResponseDoneChunk(
            response=ModelResponse(
                content="".join(content_parts),
                reasoning="".join(reasoning_parts) or None,
                tool_calls=assembled_calls,
                usage=usage,
                stop_reason=stop_reason,
            )
        )

"""OpenAI-compatible ModelAdapter (OpenAI, DeepSeek, Qwen, etc.)."""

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
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    val = getattr(obj, key, default)
    if val is not None:
        return val
    extra = getattr(obj, "model_extra", None)
    if isinstance(extra, dict) and key in extra:
        return extra[key]
    return default


def normalize_openai_usage(raw_usage: Any) -> TokenUsage:
    """Normalize OpenAI / DeepSeek / Qwen usage payloads into TokenUsage.

    Supports:
    - OpenAI / Qwen style: `prompt_tokens_details.cached_tokens`
    - DeepSeek style: `prompt_cache_hit_tokens`
    """
    if raw_usage is None:
        return TokenUsage()

    input_tokens = int(_get_attr_or_key(raw_usage, "prompt_tokens", 0) or 0)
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

    cache_read = max(0, min(cache_read, input_tokens))
    return TokenUsage(
        input_tokens=input_tokens,
        cache_read_tokens=cache_read,
        output_tokens=output_tokens,
    )


def serialize_messages(messages: list[Message]) -> list[dict[str, Any]]:
    """Serialize normalized messages to OpenAI Chat Completions payload.

    `reasoning_content` is kept only for assistant messages within the current
    user turn (after the last `user` message), and omitted from completed turns
    to match DeepSeek / reasoning-model API requirements.
    """
    last_user_idx = -1
    for i, msg in enumerate(messages):
        if msg.role == "user":
            last_user_idx = i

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
    """Serialize ToolSpecs in deterministic order for OpenAI Chat Completions."""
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
    """Streaming adapter for OpenAI-compatible Chat Completions endpoints."""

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

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tc_builders: dict[int, dict[str, str]] = {}
        usage = TokenUsage()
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
                for tc_delta in delta_tool_calls:
                    idx = tc_delta.index
                    entry = tc_builders.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc_delta.id:
                        entry["id"] = tc_delta.id
                    fn = getattr(tc_delta, "function", None)
                    if fn is not None:
                        if fn.name:
                            entry["name"] += fn.name
                        if fn.arguments:
                            entry["arguments"] += fn.arguments

        assembled_calls = [
            ToolCall(
                id=entry["id"] or f"call_{idx}",
                name=entry["name"],
                arguments=_parse_tool_arguments(entry["arguments"]),
            )
            for idx, entry in sorted(tc_builders.items())
        ]

        yield ResponseDoneChunk(
            response=ModelResponse(
                content="".join(content_parts),
                reasoning="".join(reasoning_parts) or None,
                tool_calls=assembled_calls,
                usage=usage,
                stop_reason=stop_reason,
            )
        )

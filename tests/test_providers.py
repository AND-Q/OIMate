"""测试 L0 模型适配器的用量统计统一、消息序列化和流式分片组装"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from oimate.providers.base import (
    Message,
    ReasoningDeltaChunk,
    ResponseDoneChunk,
    TextDeltaChunk,
    TokenUsage,
    ToolCall,
    ToolSpec,
)
from oimate.providers.openai_compat import (
    OpenAICompatAdapter,
    normalize_openai_usage,
    serialize_messages,
)


def test_normalize_openai_usage_openai_style() -> None:
    raw = SimpleNamespace(
        prompt_tokens=1000,
        completion_tokens=200,
        prompt_tokens_details=SimpleNamespace(cached_tokens=800),
    )
    usage = normalize_openai_usage(raw)
    assert usage == TokenUsage(
        uncached_input_tokens=200,
        cache_read_tokens=800,
        cache_write_tokens=0,
        output_tokens=200,
    )
    assert usage.prompt_tokens == 1000
    assert usage.total_tokens == 1200
    assert usage.cache_hit_rate == pytest.approx(0.8)


def test_normalize_openai_usage_deepseek_style() -> None:
    raw = {
        "prompt_tokens": 500,
        "completion_tokens": 50,
        "prompt_cache_hit_tokens": 450,
        "prompt_cache_miss_tokens": 50,
    }
    usage = normalize_openai_usage(raw)
    assert usage == TokenUsage(
        uncached_input_tokens=50,
        cache_read_tokens=450,
        cache_write_tokens=0,
        output_tokens=50,
    )
    assert usage.prompt_tokens == 500
    assert usage.cache_hit_rate == pytest.approx(0.9)


def test_normalize_openai_usage_clamps_and_handles_missing_cache() -> None:
    assert normalize_openai_usage(None) == TokenUsage()
    raw = {"prompt_tokens": 100, "completion_tokens": 10, "prompt_cache_hit_tokens": 999}
    usage = normalize_openai_usage(raw)
    assert usage.uncached_input_tokens == 0
    assert usage.cache_read_tokens == 100
    assert usage.prompt_tokens == 100


def test_token_usage_disjoint_buckets() -> None:
    # 模拟 Anthropic 三桶场景（uncached + cache_read + cache_write 互斥，分母为 prompt_tokens）
    u = TokenUsage(
        uncached_input_tokens=100,
        cache_read_tokens=600,
        cache_write_tokens=300,
        output_tokens=50,
    )
    assert u.prompt_tokens == 1000
    assert u.total_tokens == 1050
    assert u.cache_hit_rate == pytest.approx(0.6)


def test_serialize_messages_preserves_reasoning_across_turns() -> None:
    msgs = [
        Message(role="system", content="sys"),
        Message(role="user", content="turn 1"),
        Message(role="assistant", content="ans 1", reasoning="old thinking"),
        Message(role="user", content="turn 2"),
        Message(role="assistant", content="ans 2"),
        Message(role="user", content="turn 3"),
        Message(
            role="assistant",
            content="",
            reasoning="current tool thinking",
            tool_calls=[ToolCall(id="c1", name="read_file", arguments={"b": 2, "a": 1})],
        ),
        Message(role="tool", tool_call_id="c1", name="read_file", content="file data"),
    ]
    serialized = serialize_messages(msgs)
    assert serialized[2]["reasoning_content"] == "old thinking"
    assert "reasoning_content" not in serialized[4]
    assert serialized[6]["reasoning_content"] == "current tool thinking"
    # 工具调用的参数键应按字母序排列，确保每次序列化结果一致
    assert serialized[6]["tool_calls"][0]["function"]["arguments"] == '{"a": 1, "b": 2}'


class _FakeAsyncStream:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks

    def __aiter__(self) -> _FakeAsyncStream:
        self._iter = iter(self._chunks)
        return self

    async def __anext__(self) -> Any:
        try:
            return next(self._iter)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


class _FakeOpenAIClient:
    def __init__(self, chunks: list[Any]) -> None:
        self.last_kwargs: dict[str, Any] = {}
        self._chunks = chunks
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> _FakeAsyncStream:
        self.last_kwargs = kwargs
        return _FakeAsyncStream(self._chunks)


async def test_openai_compat_adapter_streams_reasoning_text_tool_calls_and_usage() -> None:
    chunks = [
        SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(
                    finish_reason=None,
                    delta=SimpleNamespace(
                        content=None,
                        reasoning_content="step 1 ",
                        tool_calls=None,
                    ),
                )
            ],
        ),
        SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(
                    finish_reason=None,
                    delta=SimpleNamespace(
                        content="hello ",
                        reasoning_content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_abc",
                                function=SimpleNamespace(name="read_file", arguments='{"path":'),
                            )
                        ],
                    ),
                )
            ],
        ),
        SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(
                    finish_reason="tool_calls",
                    delta=SimpleNamespace(
                        content="world",
                        reasoning_content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id=None,
                                function=SimpleNamespace(name=None, arguments='"a.txt"}'),
                            )
                        ],
                    ),
                )
            ],
        ),
        SimpleNamespace(
            usage=SimpleNamespace(
                prompt_tokens=200,
                completion_tokens=40,
                prompt_cache_hit_tokens=150,
            ),
            choices=[],
        ),
    ]
    fake_client = _FakeOpenAIClient(chunks)
    adapter = OpenAICompatAdapter(
        api_key="test-key",
        model="deepseek-chat",
        client=fake_client,  # type: ignore[arg-type]
    )

    got = [
        c
        async for c in adapter.stream(
            [Message(role="user", content="hi")],
            [ToolSpec(name="read_file", description="read", parameters={"type": "object"})],
        )
    ]

    assert [c.text for c in got if isinstance(c, ReasoningDeltaChunk)] == ["step 1 "]
    assert [c.text for c in got if isinstance(c, TextDeltaChunk)] == ["hello ", "world"]
    done = [c for c in got if isinstance(c, ResponseDoneChunk)]
    assert len(done) == 1
    resp = done[0].response
    assert resp.content == "hello world"
    assert resp.reasoning == "step 1 "
    assert resp.stop_reason == "tool_calls"
    assert resp.tool_calls == [
        ToolCall(id="call_abc", name="read_file", arguments={"path": "a.txt"})
    ]
    assert resp.usage == TokenUsage(
        uncached_input_tokens=50,
        cache_read_tokens=150,
        cache_write_tokens=0,
        output_tokens=40,
    )
    assert resp.usage.prompt_tokens == 200
    assert fake_client.last_kwargs["stream_options"] == {"include_usage": True}

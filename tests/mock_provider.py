"""测试用的脚本化 Mock 模型适配器，按预设轮次固定返回以便稳定回放"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field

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


@dataclass
class MockTurn:
    """MockModelAdapter 单次调用返回的预设回复内容"""

    content: str = ""
    reasoning: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: TokenUsage = field(
        default_factory=lambda: TokenUsage(
            uncached_input_tokens=20,
            cache_read_tokens=80,
            output_tokens=20,
        )
    )
    stop_reason: str | None = None
    chunk_size: int = 16
    error: Exception | None = None


@dataclass
class RecordedRequest:
    """记录 MockModelAdapter 每次调用实际收到的消息与工具列表"""

    messages: list[Message]
    tools: list[ToolSpec]


class MockModelAdapter:
    """按预设脚本逐轮返回响应，并记录每次收到的请求，用于单元测试与集成测试"""

    def __init__(self, turns: list[MockTurn], *, model: str = "mock-model") -> None:
        self.model = model
        self._turns = list(turns)
        self._cursor = 0
        self.recorded_requests: list[RecordedRequest] = []

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
    ) -> AsyncIterator[StreamChunk]:
        self.recorded_requests.append(
            RecordedRequest(
                messages=[m.model_copy(deep=True) for m in messages],
                tools=[t.model_copy(deep=True) for t in tools],
            )
        )
        if self._cursor >= len(self._turns):
            raise RuntimeError(
                f"MockModelAdapter ran out of scripted turns after {self._cursor} calls."
            )
        turn = self._turns[self._cursor]
        self._cursor += 1
        if turn.error is not None:
            raise turn.error

        step = max(1, turn.chunk_size)
        if turn.reasoning:
            for i in range(0, len(turn.reasoning), step):
                yield ReasoningDeltaChunk(text=turn.reasoning[i : i + step])
        if turn.content:
            for i in range(0, len(turn.content), step):
                yield TextDeltaChunk(text=turn.content[i : i + step])

        stop_reason = turn.stop_reason or ("tool_calls" if turn.tool_calls else "stop")
        yield ResponseDoneChunk(
            response=ModelResponse(
                content=turn.content,
                reasoning=turn.reasoning,
                tool_calls=list(turn.tool_calls),
                usage=turn.usage,
                stop_reason=stop_reason,
            )
        )

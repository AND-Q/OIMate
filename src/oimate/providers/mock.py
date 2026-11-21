"""Scripted MockModelAdapter for deterministic unit and integration tests."""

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
    """One scripted LLM response returned by MockModelAdapter."""

    content: str = ""
    reasoning: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: TokenUsage = field(
        default_factory=lambda: TokenUsage(input_tokens=100, cache_read_tokens=80, output_tokens=20)
    )
    stop_reason: str | None = None
    chunk_size: int = 16


@dataclass
class RecordedRequest:
    messages: list[Message]
    tools: list[ToolSpec]


class MockModelAdapter:
    """Deterministic ModelAdapter that replays scripted turns and records inputs."""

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

"""Base protocol and normalized data types for Layer 0 model providers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class TokenUsage(BaseModel):
    """Normalized token usage across providers.

    `input_tokens` always includes cached input tokens so `cache_hit_rate`
    is consistent across OpenAI, DeepSeek, Qwen, and future adapters.
    """

    input_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def cache_hit_rate(self) -> float:
        if self.input_tokens <= 0:
            return 0.0
        return self.cache_read_tokens / self.input_tokens

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
        )


class ToolCall(BaseModel):
    """A single tool invocation requested by the model."""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolSpec(BaseModel):
    """JSON Schema definition of a tool exposed to the model."""

    name: str
    description: str
    parameters: dict[str, Any] = Field(default_factory=dict)


class Message(BaseModel):
    """Normalized chat message passed to a ModelAdapter."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    reasoning: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None


class ModelResponse(BaseModel):
    """Final assembled assistant response for one LLM step."""

    content: str = ""
    reasoning: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)
    stop_reason: str | None = None


class TextDeltaChunk(BaseModel):
    kind: Literal["text_delta"] = "text_delta"
    text: str


class ReasoningDeltaChunk(BaseModel):
    kind: Literal["reasoning_delta"] = "reasoning_delta"
    text: str


class ResponseDoneChunk(BaseModel):
    kind: Literal["done"] = "done"
    response: ModelResponse


StreamChunk = TextDeltaChunk | ReasoningDeltaChunk | ResponseDoneChunk


class ModelAdapter(Protocol):
    """Protocol implemented by every Layer 0 model provider."""

    model: str

    def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
    ) -> AsyncIterator[StreamChunk]: ...

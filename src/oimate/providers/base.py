"""L0 模型协议适配层的基础协议与归一化数据类型。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class TokenUsage(BaseModel):
    """跨模型提供商的归一化 Token 用量统计。

    `input_tokens` 始终包含已命中缓存的输入 Token，以确保 `cache_hit_rate`
    在 OpenAI、DeepSeek、Qwen 及后续适配器中的计算口径一致。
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
    """模型请求的单次工具调用。"""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolSpec(BaseModel):
    """暴露给模型的工具 JSON Schema 定义。"""

    name: str
    description: str
    parameters: dict[str, Any] = Field(default_factory=dict)


class Message(BaseModel):
    """传递给 ModelAdapter 的归一化对话消息。"""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    reasoning: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None


class ModelResponse(BaseModel):
    """单次 LLM 调用最终汇总的助手响应。"""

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
    """所有 L0 模型适配器需实现的协议。"""

    model: str

    def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
    ) -> AsyncIterator[StreamChunk]: ...

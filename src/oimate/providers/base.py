"""L0 模型协议适配层的基础协议与归一化数据类型。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class TokenUsage(BaseModel):
    """跨模型提供商的归一化 Token 用量统计。

    输入侧拆分为互斥三桶：`uncached_input_tokens`、`cache_read_tokens`、
    `cache_write_tokens`，避免费用估算重复计费；总输入通过 `prompt_tokens`
    属性汇总，并作为 `cache_hit_rate` 的统一分母。
    """

    uncached_input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        return self.uncached_input_tokens + self.cache_read_tokens + self.cache_write_tokens

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.output_tokens

    @property
    def cache_hit_rate(self) -> float:
        prompt = self.prompt_tokens
        if prompt <= 0:
            return 0.0
        return self.cache_read_tokens / prompt

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            uncached_input_tokens=self.uncached_input_tokens + other.uncached_input_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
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

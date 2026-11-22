"""L0 模型接入层的基础协议与通用数据结构，用于屏蔽不同厂商的接口差异。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class TokenUsage(BaseModel):
    """跨模型厂商的 Token 用量统计。

    输入侧拆分为互斥的三个字段：`uncached_input_tokens`、`cache_read_tokens`、
    `cache_write_tokens`，避免算费用时重复计数；总输入通过 `prompt_tokens`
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
    """模型请求执行的一次工具调用，包含调用 ID、工具名和参数。"""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolSpec(BaseModel):
    """发给模型的工具 JSON Schema 定义，告诉模型有哪些工具及参数格式。"""

    name: str
    description: str
    parameters: dict[str, Any] = Field(default_factory=dict)


class Message(BaseModel):
    """发给模型 API 的单条标准对话消息，屏蔽不同厂商的格式差异。"""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    reasoning: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None


class ModelResponse(BaseModel):
    """模型返回的单次完整回复，在流式输出结束后拼装正文、思考过程、工具调用和用量。"""

    content: str = ""
    reasoning: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)
    stop_reason: str | None = None


class TextDeltaChunk(BaseModel):
    """模型流式输出的正文增量片段。"""

    kind: Literal["text_delta"] = "text_delta"
    text: str


class ReasoningDeltaChunk(BaseModel):
    """模型流式输出的思考过程增量片段。"""

    kind: Literal["reasoning_delta"] = "reasoning_delta"
    text: str


class ResponseDoneChunk(BaseModel):
    """流式输出结束信号，附带拼装好的完整 ModelResponse。"""

    kind: Literal["done"] = "done"
    response: ModelResponse


StreamChunk = TextDeltaChunk | ReasoningDeltaChunk | ResponseDoneChunk


class ModelAdapter(Protocol):
    """所有 L0 模型适配器都要实现的统一接口协议。"""

    model: str

    def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
    ) -> AsyncIterator[StreamChunk]: ...

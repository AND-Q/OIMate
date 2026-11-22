"""L0 模型协议适配层（OpenAI 兼容接口与 Mock 适配器）。"""

from oimate.providers.base import (
    Message,
    ModelAdapter,
    ModelResponse,
    ReasoningDeltaChunk,
    ResponseDoneChunk,
    StreamChunk,
    TextDeltaChunk,
    TokenUsage,
    ToolCall,
    ToolSpec,
)
from oimate.providers.mock import MockModelAdapter, MockTurn
from oimate.providers.openai_compat import (
    OpenAICompatAdapter,
    normalize_openai_usage,
    serialize_messages,
)

__all__ = [
    "Message",
    "MockModelAdapter",
    "MockTurn",
    "ModelAdapter",
    "ModelResponse",
    "OpenAICompatAdapter",
    "ReasoningDeltaChunk",
    "ResponseDoneChunk",
    "StreamChunk",
    "TextDeltaChunk",
    "TokenUsage",
    "ToolCall",
    "ToolSpec",
    "normalize_openai_usage",
    "serialize_messages",
]

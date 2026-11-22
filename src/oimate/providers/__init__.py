"""L0 模型接入层，包含 OpenAI 兼容适配器与测试用 Mock 适配器。"""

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

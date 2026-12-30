"""L0 模型接入层，定义模型协议与 OpenAI 兼容适配器"""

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
from oimate.providers.embedding import (
    EmbeddingAdapter,
    OpenAICompatEmbeddingAdapter,
)
from oimate.providers.openai_compat import (
    OpenAICompatAdapter,
    normalize_openai_usage,
    serialize_messages,
)
from oimate.providers.rerank import (
    OpenAICompatRerankAdapter,
    RerankAdapter,
    RerankItem,
)

__all__ = [
    "EmbeddingAdapter",
    "Message",
    "ModelAdapter",
    "ModelResponse",
    "OpenAICompatAdapter",
    "OpenAICompatEmbeddingAdapter",
    "OpenAICompatRerankAdapter",
    "ReasoningDeltaChunk",
    "RerankAdapter",
    "RerankItem",
    "ResponseDoneChunk",
    "StreamChunk",
    "TextDeltaChunk",
    "TokenUsage",
    "ToolCall",
    "ToolSpec",
    "normalize_openai_usage",
    "serialize_messages",
]

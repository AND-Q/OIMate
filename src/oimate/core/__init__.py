"""L2 核心运行层，负责上下文消息组装与 Agent 主循环"""

from oimate.core.context import (
    CHAT_SYSTEM_PROMPT,
    DEFAULT_SYSTEM_PROMPT,
    build_runtime_context,
    compute_prefix_hash,
    project_messages,
    tool_specs_from_registry,
)
from oimate.core.loop import (
    AgentLoop,
    AssistantDoneEvent,
    HarnessEvent,
    ReasoningDeltaEvent,
    TextDeltaEvent,
    ToolApprovalEvent,
    ToolFinishEvent,
    ToolStartEvent,
    TurnDoneEvent,
    TurnErrorEvent,
)

__all__ = [
    "AgentLoop",
    "AssistantDoneEvent",
    "CHAT_SYSTEM_PROMPT",
    "DEFAULT_SYSTEM_PROMPT",
    "HarnessEvent",
    "ReasoningDeltaEvent",
    "TextDeltaEvent",
    "ToolApprovalEvent",
    "ToolFinishEvent",
    "ToolStartEvent",
    "TurnDoneEvent",
    "TurnErrorEvent",
    "build_runtime_context",
    "compute_prefix_hash",
    "project_messages",
    "tool_specs_from_registry",
]

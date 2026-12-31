"""L2 核心运行层，负责上下文消息组装与 Agent 主循环"""

from oimate.core.context import (
    CHAT_SYSTEM_PROMPT,
    DEFAULT_SYSTEM_PROMPT,
    build_runtime_context,
    compute_prefix_hash,
    project_messages,
    tool_specs_from_registry,
)
from oimate.core.factory import (
    build_default_registry,
    build_gatekeeper,
    build_session_registry,
    build_session_setup,
    create_agent_loop,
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
    "build_default_registry",
    "build_gatekeeper",
    "build_session_registry",
    "build_session_setup",
    "build_runtime_context",
    "compute_prefix_hash",
    "create_agent_loop",
    "project_messages",
    "tool_specs_from_registry",
]

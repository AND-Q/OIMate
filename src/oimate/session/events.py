"""会话日志的事件结构定义，所有对话与工具执行记录只追加写入。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter

from oimate.providers.base import TokenUsage, ToolCall
from oimate.tools.base import ToolStatus


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class _BaseEvent(BaseModel):
    seq: int = Field(ge=1)
    ts: str = Field(default_factory=utc_now_iso)


class SessionStartEvent(_BaseEvent):
    """会话首条事件，记录工作区、模型与冻结的静态前缀信息。"""

    type: Literal["session_start"] = "session_start"
    session_id: str
    workspace: str
    model: str
    system_prompt: str
    prefix_hash: str
    tool_names: list[str] = Field(default_factory=list)


class UserMessageEvent(_BaseEvent):
    """用户输入事件，附带本轮固化的运行环境上下文。"""

    type: Literal["user_message"] = "user_message"
    content: str
    runtime_context: str = ""


class AssistantMessageEvent(_BaseEvent):
    """助手单次响应事件，记录回复文本、思考过程、工具调用与 Token 用量。"""

    type: Literal["assistant_message"] = "assistant_message"
    content: str = ""
    reasoning: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)
    stop_reason: str | None = None


class ApprovalEvent(_BaseEvent):
    """Gatekeeper 对工具调用的权限判定记录。"""

    type: Literal["approval"] = "approval"
    call_id: str
    tool_name: str
    decision: Literal["allow", "ask_approved", "ask_denied", "deny"]
    reason: str = ""
    scope: Literal["once", "session", "rule"] = "rule"


class ToolResultEvent(_BaseEvent):
    """工具执行结果事件，按 call_id 与工具调用成对记录。"""

    type: Literal["tool_result"] = "tool_result"
    call_id: str
    tool_name: str
    content: str
    is_error: bool = False
    status: ToolStatus = "ok"
    duration_ms: int = 0
    artifact_path: str | None = None


class CompactionEvent(_BaseEvent):
    """上下文压缩点事件，记录压缩后的历史摘要与新起点。"""

    type: Literal["compaction"] = "compaction"
    summary: str
    compacted_through_seq: int
    system_prompt: str
    prefix_hash: str
    tokens_before: int = 0
    tokens_after: int = 0


class ErrorEvent(_BaseEvent):
    """运行过程中发生的可恢复或不可恢复错误事件。"""

    type: Literal["error"] = "error"
    code: str
    message: str
    recoverable: bool = True


SessionEvent = Annotated[
    SessionStartEvent
    | UserMessageEvent
    | AssistantMessageEvent
    | ApprovalEvent
    | ToolResultEvent
    | CompactionEvent
    | ErrorEvent,
    Field(discriminator="type"),
]

_EVENT_ADAPTER: TypeAdapter[SessionEvent] = TypeAdapter(SessionEvent)


def parse_session_event(raw_line: str) -> SessionEvent:
    """将单行 JSONL 文本反序列化为对应的 SessionEvent 实例。"""
    return _EVENT_ADAPTER.validate_json(raw_line)

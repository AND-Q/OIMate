"""Event-sourced session event schemas (append-only single source of truth)."""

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
    type: Literal["session_start"] = "session_start"
    session_id: str
    workspace: str
    model: str
    system_prompt: str
    prefix_hash: str
    tool_names: list[str] = Field(default_factory=list)


class UserMessageEvent(_BaseEvent):
    type: Literal["user_message"] = "user_message"
    content: str
    runtime_context: str = ""


class AssistantMessageEvent(_BaseEvent):
    type: Literal["assistant_message"] = "assistant_message"
    content: str = ""
    reasoning: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)
    stop_reason: str | None = None


class ApprovalEvent(_BaseEvent):
    type: Literal["approval"] = "approval"
    call_id: str
    tool_name: str
    decision: Literal["allow", "ask_approved", "ask_denied", "deny"]
    reason: str = ""
    scope: Literal["once", "session", "rule"] = "rule"


class ToolResultEvent(_BaseEvent):
    type: Literal["tool_result"] = "tool_result"
    call_id: str
    tool_name: str
    content: str
    is_error: bool = False
    status: ToolStatus = "ok"
    duration_ms: int = 0
    artifact_path: str | None = None


class CompactionEvent(_BaseEvent):
    type: Literal["compaction"] = "compaction"
    summary: str
    compacted_through_seq: int
    system_prompt: str
    prefix_hash: str
    tokens_before: int = 0
    tokens_after: int = 0


class ErrorEvent(_BaseEvent):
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
    return _EVENT_ADAPTER.validate_json(raw_line)

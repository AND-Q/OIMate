"""Deterministic event-to-messages projection and static prefix hashing (Layer 2)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from oimate.providers.base import Message, ToolSpec
from oimate.session.events import (
    AssistantMessageEvent,
    CompactionEvent,
    SessionEvent,
    SessionStartEvent,
    ToolResultEvent,
    UserMessageEvent,
)
from oimate.tools.base import ToolRegistry

DEFAULT_SYSTEM_PROMPT = """You are OIMate, a local-first Personal Agent on the user's machine.

Core guidelines:
- Prefer using available tools to verify facts from local files or commands rather than guessing.
- Be concise, accurate, and transparent about what you did and observed.
- If a tool call is denied or fails, respect the decision, explain clearly, or adapt your approach.
- Never fabricate file contents, command outputs, or tool results."""


def tool_specs_from_registry(registry: ToolRegistry) -> list[ToolSpec]:
    """Convert Layer 1 tools to Layer 0 ToolSpecs in deterministic sorted order."""
    return [
        ToolSpec(
            name=tool.name,
            description=tool.description,
            parameters=tool.parameters,
        )
        for tool in registry.all_sorted()
    ]


def compute_prefix_hash(system_prompt: str, tools: list[ToolSpec]) -> str:
    """Compute a deterministic SHA-256 hash over the frozen static prefix."""
    payload = {
        "system_prompt": system_prompt,
        "tools": [spec.model_dump() for spec in tools],
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def build_runtime_context(workspace: Path) -> str:
    """Snapshot dynamic per-turn context to freeze inside UserMessageEvent."""
    now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    return f"<runtime_context>\ntime_utc: {now}\nworkspace: {workspace}\n</runtime_context>"


def _format_user_content(event: UserMessageEvent) -> str:
    if event.runtime_context:
        return f"{event.content}\n\n{event.runtime_context}"
    return event.content


def project_messages(events: list[SessionEvent]) -> list[Message]:
    """Pure deterministic projection from session events to provider Messages.

    Never reads disk. Starts from the latest CompactionEvent (if any) or the
    initial SessionStartEvent so replay/resume always yields identical bytes.
    """
    if not events:
        return []

    last_compaction_idx: int | None = None
    for idx, ev in enumerate(events):
        if isinstance(ev, CompactionEvent):
            last_compaction_idx = idx

    messages: list[Message] = []
    if last_compaction_idx is not None:
        comp = events[last_compaction_idx]
        assert isinstance(comp, CompactionEvent)
        messages.append(Message(role="system", content=comp.system_prompt))
        messages.append(
            Message(
                role="user",
                content=f"[Previous conversation summary]\n{comp.summary}",
            )
        )
        tail_events = [
            ev
            for ev in events[last_compaction_idx + 1 :]
            if ev.seq > comp.compacted_through_seq
        ]
    else:
        first = events[0]
        if not isinstance(first, SessionStartEvent):
            raise ValueError("Event stream must begin with a session_start event.")
        messages.append(Message(role="system", content=first.system_prompt))
        tail_events = events[1:]

    for ev in tail_events:
        if isinstance(ev, UserMessageEvent):
            messages.append(Message(role="user", content=_format_user_content(ev)))
        elif isinstance(ev, AssistantMessageEvent):
            messages.append(
                Message(
                    role="assistant",
                    content=ev.content,
                    reasoning=ev.reasoning,
                    tool_calls=list(ev.tool_calls),
                )
            )
        elif isinstance(ev, ToolResultEvent):
            messages.append(
                Message(
                    role="tool",
                    tool_call_id=ev.call_id,
                    name=ev.tool_name,
                    content=ev.content,
                )
            )

    return messages

"""Tests for append-only JSONL SessionStore and deterministic Context projection."""

from __future__ import annotations

from pathlib import Path

import pytest

from oimate.core.context import compute_prefix_hash, project_messages, tool_specs_from_registry
from oimate.providers.base import TokenUsage, ToolCall
from oimate.session.events import (
    AssistantMessageEvent,
    CompactionEvent,
    SessionStartEvent,
    ToolResultEvent,
    UserMessageEvent,
)
from oimate.session.store import SessionStore, list_sessions
from oimate.tools.base import ToolRegistry
from oimate.tools.filesystem import ReadFileTool
from oimate.tools.shell import ShellTool


def test_session_store_append_and_reopen(tmp_path: Path) -> None:
    store = SessionStore.create(tmp_path, session_id="20261121-000001-abcdef")
    store.append(
        SessionStartEvent(
            seq=1,
            session_id=store.session_id,
            workspace="/tmp/ws",
            model="test-model",
            system_prompt="SYS",
            prefix_hash="deadbeef",
            tool_names=["read_file", "shell"],
        )
    )
    store.append(UserMessageEvent(seq=2, content="hi", runtime_context="<runtime_context/>"))
    store.append(
        AssistantMessageEvent(
            seq=3,
            content="hello",
            usage=TokenUsage(input_tokens=50, cache_read_tokens=25, output_tokens=10),
        )
    )

    reopened = SessionStore.open(tmp_path, store.session_id)
    assert len(reopened.events) == 3
    assert reopened.next_seq() == 4
    assert project_messages(reopened.events) == project_messages(store.events)

    sessions = list_sessions(tmp_path)
    assert len(sessions) == 1
    assert sessions[0].session_id == store.session_id
    assert sessions[0].event_count == 3


def test_session_store_rejects_out_of_order_seq(tmp_path: Path) -> None:
    store = SessionStore.create(tmp_path, session_id="s1")
    with pytest.raises(ValueError, match="Expected next seq 1"):
        store.append(UserMessageEvent(seq=2, content="oops"))


def test_project_messages_is_deterministic_and_respects_compaction() -> None:
    events = [
        SessionStartEvent(
            seq=1,
            session_id="s1",
            workspace="/ws",
            model="m",
            system_prompt="SYS_V1",
            prefix_hash="h1",
        ),
        UserMessageEvent(seq=2, content="old q", runtime_context="T1"),
        AssistantMessageEvent(
            seq=3,
            content="",
            tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "a.txt"})],
        ),
        ToolResultEvent(seq=4, call_id="c1", tool_name="read_file", content="hello"),
        CompactionEvent(
            seq=5,
            summary="Summary of old turns",
            compacted_through_seq=4,
            system_prompt="SYS_V2_WITH_MEMORY",
            prefix_hash="h2",
        ),
        UserMessageEvent(seq=6, content="new q", runtime_context="T2"),
    ]
    projected_a = project_messages(events)
    projected_b = project_messages(events)
    assert projected_a == projected_b
    assert [m.role for m in projected_a] == ["system", "user", "user"]
    assert projected_a[0].content == "SYS_V2_WITH_MEMORY"
    assert "Summary of old turns" in projected_a[1].content
    assert "new q" in projected_a[2].content and "T2" in projected_a[2].content


def test_tool_registry_and_prefix_hash_are_order_independent() -> None:
    reg_a = ToolRegistry([ShellTool(), ReadFileTool()])
    reg_b = ToolRegistry([ReadFileTool(), ShellTool()])
    specs_a = tool_specs_from_registry(reg_a)
    specs_b = tool_specs_from_registry(reg_b)
    assert [s.name for s in specs_a] == ["read_file", "shell"]
    assert compute_prefix_hash("SYS", specs_a) == compute_prefix_hash("SYS", specs_b)

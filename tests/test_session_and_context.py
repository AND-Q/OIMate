"""测试只追加写入的 SQLite 会话存储与消息列表拼装"""

from __future__ import annotations

import sqlite3
from contextlib import closing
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
from oimate.session.store import SPILL_WRAP_WIDTH, SessionStore, list_sessions
from oimate.tools.base import ToolRegistry
from oimate.tools.filesystem import ReadFileTool
from oimate.tools.shell import ShellTool


def test_session_store_append_and_reopen(tmp_path: Path) -> None:
    store = SessionStore.create(tmp_path, session_id="20261121-000001-abcdef")
    store.append(
        SessionStartEvent(
            sequence=1,
            session_id=store.session_id,
            workspace="/tmp/ws",
            model="test-model",
            system_prompt="SYS",
            prefix_hash="deadbeef",
            tool_names=["read_file", "shell"],
        )
    )
    store.append(UserMessageEvent(sequence=2, content="hi", runtime_context="<runtime_context/>"))
    store.append(
        AssistantMessageEvent(
            sequence=3,
            content="hello",
            usage=TokenUsage(uncached_input_tokens=25, cache_read_tokens=25, output_tokens=10),
        )
    )

    reopened = SessionStore.open(tmp_path, store.session_id)
    assert len(reopened.events) == 3
    assert reopened.next_sequence() == 4
    assert project_messages(reopened.events) == project_messages(store.events)

    sessions = list_sessions(tmp_path)
    assert len(sessions) == 1
    assert sessions[0].session_id == store.session_id
    assert sessions[0].event_count == 3


def test_session_store_rejects_out_of_order_sequence(tmp_path: Path) -> None:
    store = SessionStore.create(tmp_path, session_id="s1")
    with pytest.raises(ValueError, match="Expected next sequence 1"):
        store.append(UserMessageEvent(sequence=2, content="oops"))


def test_sessions_share_one_db_and_list_newest_first(tmp_path: Path) -> None:
    for sid, n_users in (("20261121-000001-aaaaaa", 1), ("20261121-000002-bbbbbb", 2)):
        store = SessionStore.create(tmp_path, session_id=sid)
        store.append(
            SessionStartEvent(
                sequence=1,
                session_id=sid,
                workspace="/ws",
                model="m",
                system_prompt="SYS",
                prefix_hash="h",
            )
        )
        for i in range(n_users):
            store.append(UserMessageEvent(sequence=store.next_sequence(), content=f"{sid}-{i}"))

    sessions = list_sessions(tmp_path)
    assert [s.session_id for s in sessions] == ["20261121-000002-bbbbbb", "20261121-000001-aaaaaa"]
    assert [s.event_count for s in sessions] == [3, 2]

    reopened = SessionStore.open(tmp_path, "20261121-000001-aaaaaa")
    assert [e.sequence for e in reopened.events] == [1, 2]
    assert isinstance(reopened.events[1], UserMessageEvent)
    assert reopened.events[1].content == "20261121-000001-aaaaaa-0"


def test_session_store_open_missing_session(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        SessionStore.open(tmp_path, "no-such-session")
    assert list_sessions(tmp_path) == []


def test_session_store_rejects_corrupted_db_file(tmp_path: Path) -> None:
    SessionStore.create(tmp_path, session_id="s1").db_path.write_text("not a database")
    with pytest.raises(ValueError, match="unreadable"):
        SessionStore.open(tmp_path, "s1")
    with pytest.raises(ValueError, match="unreadable"):
        list_sessions(tmp_path)


def _start_event(session_id: str) -> SessionStartEvent:
    return SessionStartEvent(
        sequence=1,
        session_id=session_id,
        workspace="/ws",
        model="m",
        system_prompt="SYS",
        prefix_hash="h",
    )


def test_session_db_records_version_uses_wal_and_assigns_ids(tmp_path: Path) -> None:
    store_a = SessionStore.create(tmp_path, session_id="a")
    store_b = SessionStore.create(tmp_path, session_id="b")
    store_a.append(_start_event("a"))
    store_b.append(_start_event("b"))
    store_a.append(UserMessageEvent(sequence=2, content="hi"))

    with closing(sqlite3.connect(store_a.db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        rows = conn.execute("SELECT id, session_id, sequence FROM events ORDER BY id").fetchall()
        assert rows == [(1, "a", 1), (2, "b", 1), (3, "a", 2)]
        conn.execute("PRAGMA user_version = 99")

    with pytest.raises(ValueError, match="schema version 99"):
        SessionStore.open(tmp_path, "a")


def test_session_db_rejects_duplicate_sequence_from_second_writer(tmp_path: Path) -> None:
    writer_1 = SessionStore.create(tmp_path, session_id="s1")
    writer_2 = SessionStore.create(tmp_path, session_id="s1")
    writer_1.append(_start_event("s1"))
    with pytest.raises(sqlite3.IntegrityError):
        writer_2.append(_start_event("s1"))
    assert len(SessionStore.open(tmp_path, "s1").events) == 1


def test_list_sessions_orders_by_recent_activity_not_session_id(tmp_path: Path) -> None:
    # 同一秒内先后创建的两个会话，后创建的随机后缀反而更小
    for sid in ("20261121-000001-ffffff", "20261121-000001-000000"):
        SessionStore.create(tmp_path, session_id=sid).append(_start_event(sid))
    assert [s.session_id for s in list_sessions(tmp_path)] == [
        "20261121-000001-000000",
        "20261121-000001-ffffff",
    ]

    # 恢复较早创建的会话并追加新事件后，应排到最前（按最近活跃排序）
    older = SessionStore.open(tmp_path, "20261121-000001-ffffff")
    older.append(UserMessageEvent(sequence=older.next_sequence(), content="resumed"))
    sessions = list_sessions(tmp_path)
    assert [s.session_id for s in sessions] == [
        "20261121-000001-ffffff",
        "20261121-000001-000000",
    ]
    assert [s.event_count for s in sessions] == [2, 1]


def test_project_messages_is_deterministic_and_respects_compaction() -> None:
    events = [
        SessionStartEvent(
            sequence=1,
            session_id="s1",
            workspace="/ws",
            model="m",
            system_prompt="SYS_V1",
            prefix_hash="h1",
        ),
        UserMessageEvent(sequence=2, content="old q", runtime_context="T1"),
        AssistantMessageEvent(
            sequence=3,
            content="",
            tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "a.txt"})],
        ),
        ToolResultEvent(sequence=4, call_id="c1", tool_name="read_file", content="hello"),
        CompactionEvent(
            sequence=5,
            summary="Summary of old turns",
            compacted_through_sequence=4,
            system_prompt="SYS_V2_WITH_MEMORY",
            prefix_hash="h2",
        ),
        UserMessageEvent(sequence=6, content="new q", runtime_context="T2"),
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


def test_session_store_write_tool_output_wraps_long_lines_and_sanitizes_id(
    tmp_path: Path,
) -> None:
    store = SessionStore.create(tmp_path, session_id="spill-test")
    long_line = "X" * (SPILL_WRAP_WIDTH * 2 + 123)
    original = f"short header\n{long_line}\nshort footer\n"

    out_path = store.write_tool_output("../weird/call:id", original)
    assert out_path.parent == store.outputs_dir.resolve()
    assert out_path.exists()

    written_lines = out_path.read_text(encoding="utf-8").splitlines()
    assert written_lines[0] == "short header"
    assert written_lines[-1] == "short footer"
    assert all(len(line) <= SPILL_WRAP_WIDTH for line in written_lines)
    # 折行后的中间片段拼回后与原始超长行完全一致
    assert "".join(written_lines[1:-1]) == long_line

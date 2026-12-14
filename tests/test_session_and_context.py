"""测试只追加写入的 SQLite 会话存储与消息列表拼装"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from oimate.core.compaction import (
    SUMMARY_TRANSCRIPT_TOOL_MAX_CHARS,
    build_summary_messages,
    estimate_request_tokens,
    estimate_text_tokens,
    split_events_for_compaction,
)
from oimate.core.context import (
    COMPACTION_SUMMARY_ACK,
    COMPACTION_SUMMARY_HEADER,
    compute_prefix_hash,
    project_messages,
    tool_specs_from_registry,
)
from oimate.providers.base import Message, TokenUsage, ToolCall
from oimate.session.events import (
    AssistantMessageEvent,
    CompactionEvent,
    SessionStartEvent,
    ToolResultEvent,
    UserMessageEvent,
)
from oimate.session.lock import SessionConflictError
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
    with pytest.raises(SessionConflictError, match="Sequence conflict"):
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
    assert [m.role for m in projected_a] == ["system", "user", "assistant", "user"]
    assert projected_a[0].content == "SYS_V2_WITH_MEMORY"
    assert COMPACTION_SUMMARY_HEADER in projected_a[1].content
    assert "<conversation_summary>\nSummary of old turns\n</conversation_summary>" in (
        projected_a[1].content
    )
    assert projected_a[2].content == COMPACTION_SUMMARY_ACK
    assert "new q" in projected_a[3].content and "T2" in projected_a[3].content


def test_project_messages_keeps_retained_turn_before_compaction_event() -> None:
    """自动压缩时当前提问序号在 CompactionEvent 之前，投影时必须完整保留"""
    events = [
        _start_event("s1"),
        UserMessageEvent(sequence=2, content="old q", runtime_context="T1"),
        AssistantMessageEvent(sequence=3, content="old a"),
        # 当前提问先入库（seq=4），随后自动压缩写入 CompactionEvent（seq=5，覆盖到 seq=3）
        UserMessageEvent(sequence=4, content="current q", runtime_context="T2"),
        CompactionEvent(
            sequence=5,
            summary="Old summary",
            compacted_through_sequence=3,
            system_prompt="SYS",
            prefix_hash="h",
        ),
        AssistantMessageEvent(sequence=6, content="current a"),
    ]
    projected = project_messages(events)
    assert [m.role for m in projected] == ["system", "user", "assistant", "user", "assistant"]
    assert "Old summary" in projected[1].content
    assert "current q" in projected[3].content
    assert projected[4].content == "current a"


def test_compaction_token_estimator_and_turn_splitting() -> None:
    assert estimate_text_tokens("") == 0
    # 中文每字约 1 token，ASCII 每 4 字符约 1 token
    assert estimate_text_tokens("你好世界") == 4
    assert estimate_text_tokens("abcdefgh") == 2
    assert estimate_text_tokens("你好abcd") == 3

    # 跨轮回传的历史 reasoning 与当前轮 reasoning 均应计入请求 Token 估算
    without_reasoning = estimate_request_tokens(
        [
            Message(role="user", content="turn 1"),
            Message(role="assistant", content="ans 1"),
            Message(role="user", content="turn 2"),
            Message(role="assistant", content="ans 2"),
        ]
    )
    with_reasoning = estimate_request_tokens(
        [
            Message(role="user", content="turn 1"),
            Message(role="assistant", content="ans 1", reasoning="历史思考"),
            Message(role="user", content="turn 2"),
            Message(role="assistant", content="ans 2", reasoning="当前思考"),
        ]
    )
    expected_delta = estimate_text_tokens("历史思考") + estimate_text_tokens("当前思考")
    assert with_reasoning - without_reasoning == expected_delta

    events = [
        _start_event("s1"),
        UserMessageEvent(sequence=2, content="turn 1"),
        AssistantMessageEvent(
            sequence=3,
            content="",
            tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "a.py"})],
        ),
        ToolResultEvent(
            sequence=4,
            call_id="c1",
            tool_name="read_file",
            content="X" * (SUMMARY_TRANSCRIPT_TOOL_MAX_CHARS + 500),
        ),
        AssistantMessageEvent(sequence=5, content="done 1"),
        UserMessageEvent(sequence=6, content="turn 2"),
    ]

    # 仅 1 轮时自动压缩跳过，手动压缩允许全部压掉
    one_turn_only = events[:5]
    assert split_events_for_compaction(one_turn_only, keep_last_turn=True) is None
    manual_one = split_events_for_compaction(one_turn_only, keep_last_turn=False)
    assert manual_one is not None
    assert manual_one.compacted_through_sequence == 5
    assert manual_one.compacted_turns == 1

    # 2 轮时自动压缩只保留最后 1 轮，且完整包含第 1 轮的 tool_call 与 tool_result
    auto_plan = split_events_for_compaction(events, keep_last_turn=True)
    assert auto_plan is not None
    assert auto_plan.compacted_through_sequence == 5
    assert [e.sequence for e in auto_plan.events_to_compact] == [2, 3, 4, 5]

    # 抄本按头尾截断超长工具输出并带出旧摘要
    summary_msgs = build_summary_messages("Earlier summary", auto_plan.events_to_compact)
    assert [m.role for m in summary_msgs] == ["system", "user"]
    assert "Earlier summary" in summary_msgs[1].content
    assert "省略 500 字符" in summary_msgs[1].content

    # 验证头尾保留（40% 开头 + 60% 结尾）：结尾关键报错信息不会被丢弃
    tail_events = [
        ToolResultEvent(
            sequence=1,
            call_id="tail-1",
            tool_name="shell",
            content="HEAD_MARKER " + ("x" * 3000) + " TAIL_ERROR_TOKEN",
        )
    ]
    tail_msgs = build_summary_messages(None, tail_events)
    assert "HEAD_MARKER" in tail_msgs[1].content
    assert "TAIL_ERROR_TOKEN" in tail_msgs[1].content
    assert "省略" in tail_msgs[1].content

    # 手动全压后再压一次（无新对话）应返回 None
    after_manual = [
        *events,
        CompactionEvent(
            sequence=7,
            summary="All done",
            compacted_through_sequence=6,
            system_prompt="SYS",
            prefix_hash="h",
        ),
    ]
    assert split_events_for_compaction(after_manual, keep_last_turn=False) is None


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

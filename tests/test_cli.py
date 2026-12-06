"""测试 CLI 按会话模式组装工具集：oimate chat 只对话不带工具，resume 沿用会话原来的模式"""

from __future__ import annotations

import argparse
import io
from pathlib import Path

import pytest
from rich.console import Console

from oimate import cli
from oimate.core.context import CHAT_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT
from oimate.core.loop import AgentLoop
from oimate.providers.base import TokenUsage, ToolCall
from oimate.session.events import (
    ApprovalEvent,
    AssistantMessageEvent,
    CompactionEvent,
    ErrorEvent,
    SessionStartEvent,
    ToolResultEvent,
    UserMessageEvent,
)
from oimate.session.store import SessionStore


class _RecordingUI:
    """替代 TerminalUI：只写入 session_start 并记下组装好的 AgentLoop，不进入交互"""

    loops: list[AgentLoop] = []

    def __init__(self, console: object | None = None) -> None:
        pass

    async def approve(self, _req: object) -> str:
        return "deny"

    async def run(self, loop: AgentLoop, *, resumed: bool = False) -> None:
        loop.ensure_started()
        _RecordingUI.loops.append(loop)


@pytest.fixture
def run_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / ".oimate"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.chdir(ws)
    monkeypatch.setenv("OIMATE_HOME", str(home))
    monkeypatch.setenv("OIMATE_TEST_API_KEY", "test-key")
    monkeypatch.setattr(cli, "TerminalUI", _RecordingUI)
    _RecordingUI.loops = []

    async def _run(*argv: str) -> tuple[AgentLoop, SessionStartEvent]:
        args: argparse.Namespace = cli.parse_args(
            [
                *argv,
                "--model",
                "test-model",
                "--base-url",
                "http://localhost:1/v1",
                "--api-key-env",
                "OIMATE_TEST_API_KEY",
            ]
        )
        assert await cli._run_async(args) == 0
        loop = _RecordingUI.loops[-1]
        start = SessionStore.open(home / "sessions", loop.store.session_id).events[0]
        assert isinstance(start, SessionStartEvent)
        return loop, start

    return _run


async def test_chat_command_starts_session_without_tools(run_cli) -> None:
    loop, start = await run_cli("chat")
    assert loop.registry.names() == []
    assert start.tool_names == []
    assert start.system_prompt == CHAT_SYSTEM_PROMPT


async def test_default_command_starts_agent_session_with_tools(run_cli) -> None:
    loop, start = await run_cli()
    expected = [
        "cron_manage",
        "edit_file",
        "glob",
        "grep",
        "load_skill",
        "memory",
        "notes_search",
        "read_file",
        "save_skill",
        "session_search",
        "shell",
        "subagent",
        "todo_write",
        "web_fetch",
        "web_search",
        "write_file",
    ]
    assert loop.registry.names() == expected
    assert start.tool_names == expected
    assert start.system_prompt == DEFAULT_SYSTEM_PROMPT


async def test_resume_keeps_the_original_session_mode(run_cli) -> None:
    chat_loop, _ = await run_cli("chat")
    resumed_chat, _ = await run_cli("resume", chat_loop.store.session_id)
    assert resumed_chat.registry.names() == []

    agent_loop, _ = await run_cli()
    resumed_agent, _ = await run_cli("resume", agent_loop.store.session_id)
    assert resumed_agent.registry.names() == [
        "cron_manage",
        "edit_file",
        "glob",
        "grep",
        "load_skill",
        "memory",
        "notes_search",
        "read_file",
        "save_skill",
        "session_search",
        "shell",
        "subagent",
        "todo_write",
        "web_fetch",
        "web_search",
        "write_file",
    ]


def test_build_session_setup_rejects_unknown_tool() -> None:
    with pytest.raises(ValueError, match="no_such_tool"):
        cli.build_session_setup(["read_file", "no_such_tool"])


@pytest.mark.parametrize(
    ("argv", "expected_command"),
    [
        (["--model", "x"], None),
        (["chat", "--model", "x"], "chat"),
        (["resume", "sid", "--model", "x"], "resume"),
    ],
)
def test_common_flags_after_subcommand_or_without_one(
    argv: list[str], expected_command: str | None
) -> None:
    args = cli.parse_args(argv)
    assert args.command == expected_command
    assert args.model == "x"


@pytest.mark.parametrize(
    "argv",
    [
        ["--model", "x", "chat"],
        ["--workspace", "/tmp", "resume"],
        ["--model", "x", "sessions"],
        ["--model", "x", "trace"],
        ["--model", "x", "eval"],
    ],
)
def test_common_flags_before_subcommand_are_rejected(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.parse_args(argv)
    assert exc_info.value.code == 2
    assert "options must come after the subcommand" in capsys.readouterr().err


async def test_sessions_command_lists_by_recency_without_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """oimate sessions 离线只读，无历史时友好提示，有历史时按最近活跃倒序展示 3 列并支持 --limit"""
    home = tmp_path / ".oimate"
    monkeypatch.setenv("OIMATE_HOME", str(home))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    buffers: list[io.StringIO] = []

    def _make_console() -> Console:
        buf = io.StringIO()
        buffers.append(buf)
        return Console(file=buf, color_system=None, width=200)

    monkeypatch.setattr(cli, "Console", _make_console)

    # 1) 无历史会话时打印友好提示，退出码 0
    assert await cli._run_async(cli.parse_args(["sessions"])) == 0
    assert "No sessions found" in buffers[-1].getvalue()

    # 2) 创建 3 个会话，并让最早的 s1 最新活跃（追加 user_message），验证倒序与 3 列展示
    sessions_dir = home / "sessions"
    s1 = SessionStore.create(sessions_dir, session_id="20261130-010000-aaa111")
    s1.append(
        SessionStartEvent(
            sequence=1,
            session_id=s1.session_id,
            workspace="/tmp/proj-one",
            model="m1",
            system_prompt="sys",
            prefix_hash="h1",
            tool_names=["read_file"],
        )
    )
    s2 = SessionStore.create(sessions_dir, session_id="20261130-020000-bbb222")
    s2.append(
        SessionStartEvent(
            sequence=1,
            session_id=s2.session_id,
            workspace="/tmp/proj-two",
            model="m2",
            system_prompt="sys",
            prefix_hash="h2",
            tool_names=[],
        )
    )
    s3 = SessionStore.create(sessions_dir, session_id="20261130-030000-ccc333")
    s3.append(
        SessionStartEvent(
            sequence=1,
            session_id=s3.session_id,
            workspace="/tmp/proj-three",
            model="m3",
            system_prompt="sys",
            prefix_hash="h3",
            tool_names=["read_file"],
        )
    )
    # s1 追加事件成为最近活跃会话
    s1.append(UserMessageEvent(sequence=2, content="latest activity"))

    assert await cli._run_async(cli.parse_args(["sessions", "--limit", "2"])) == 0
    out_limited = buffers[-1].getvalue()
    assert "Session ID" in out_limited
    assert "Created" in out_limited
    assert "Workspace" in out_limited
    assert "Mode" not in out_limited
    assert "Events" not in out_limited
    assert "Model" not in out_limited
    assert out_limited.index(s1.session_id) < out_limited.index(s3.session_id)
    assert s2.session_id not in out_limited
    assert "Showing 2 of 3 sessions" in out_limited

    # --limit 0 显示全部 3 条
    assert await cli._run_async(cli.parse_args(["sessions", "--limit", "0"])) == 0
    out_all = buffers[-1].getvalue()
    assert s1.session_id in out_all
    assert s2.session_id in out_all
    assert s3.session_id in out_all
    assert "Showing" not in out_all

    # 负数 --limit 被参数校验拒绝
    with pytest.raises(SystemExit) as exc_info:
        cli.parse_args(["sessions", "--limit", "-1"])
    assert exc_info.value.code == 2


async def test_trace_command_defaults_to_latest_and_renders_timeline_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """oimate trace 离线只读，支持默认最近会话与指定 ID，展示全量时间线、压缩与 Token 汇总"""
    home = tmp_path / ".oimate"
    monkeypatch.setenv("OIMATE_HOME", str(home))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    buffers: list[io.StringIO] = []

    def _make_console() -> Console:
        buf = io.StringIO()
        buffers.append(buf)
        return Console(file=buf, color_system=None, width=220)

    monkeypatch.setattr(cli, "Console", _make_console)

    # 1) 无历史会话时提示并返回退出码 1
    assert await cli._run_async(cli.parse_args(["trace"])) == 1
    assert "No existing sessions found to trace." in buffers[-1].getvalue()

    # 2) 构造包含全部事件类型的详细会话 s1 与较新会话 s2
    sessions_dir = home / "sessions"
    s1 = SessionStore.create(sessions_dir, session_id="20261130-050000-trace1")
    s1.append(
        SessionStartEvent(
            sequence=1,
            session_id=s1.session_id,
            workspace="/tmp/demo-ws",
            model="deepseek-chat",
            system_prompt="sys",
            prefix_hash="1111aaaa",
            tool_names=["read_file", "shell"],
        )
    )
    s1.append(UserMessageEvent(sequence=2, content="检查脚本并运行测试"))
    s1.append(
        AssistantMessageEvent(
            sequence=3,
            reasoning="先读文件再跑测试",
            tool_calls=[
                ToolCall(id="c1", name="read_file", arguments={"path": "app.py"}),
                ToolCall(id="c2", name="shell", arguments={"command": "pytest"}),
            ],
            usage=TokenUsage(
                uncached_input_tokens=400,
                cache_read_tokens=600,
                cache_write_tokens=100,
                output_tokens=50,
            ),
            stop_reason="tool_calls",
        )
    )
    s1.append(
        ApprovalEvent(
            sequence=4,
            call_id="c1",
            tool_name="read_file",
            decision="allow",
            reason="Read-only tool allowed by default.",
            scope="rule",
        )
    )
    s1.append(
        ToolResultEvent(
            sequence=5,
            call_id="c1",
            tool_name="read_file",
            content="print('ok')",
            is_error=False,
            status="ok",
            duration_ms=12,
            artifact_path="/tmp/outputs/c1.txt",
        )
    )
    s1.append(
        ApprovalEvent(
            sequence=6,
            call_id="c2",
            tool_name="shell",
            decision="ask_denied",
            reason="Denied by user.",
            scope="once",
        )
    )
    s1.append(
        ToolResultEvent(
            sequence=7,
            call_id="c2",
            tool_name="shell",
            content="Tool call denied (ask_denied): Denied by user.",
            is_error=True,
            status="denied",
            duration_ms=0,
        )
    )
    s1.append(
        AssistantMessageEvent(
            sequence=8,
            content="已读取文件，测试执行已按你的要求取消。",
            usage=TokenUsage(
                uncached_input_tokens=100,
                cache_read_tokens=900,
                cache_write_tokens=0,
                output_tokens=30,
            ),
            stop_reason="stop",
        )
    )
    s1.append(
        CompactionEvent(
            sequence=9,
            summary="已完成首轮检查。",
            compacted_through_sequence=8,
            system_prompt="sys-v2",
            prefix_hash="2222bbbb",
            tokens_before=2_000,
            tokens_after=600,
        )
    )
    s1.append(
        ErrorEvent(
            sequence=10,
            code="rate_limit",
            message="Temporary upstream error",
            recoverable=True,
        )
    )

    s2 = SessionStore.create(sessions_dir, session_id="20261130-060000-trace2")
    s2.append(
        SessionStartEvent(
            sequence=1,
            session_id=s2.session_id,
            workspace="/tmp/latest-ws",
            model="gpt-4o-mini",
            system_prompt="sys",
            prefix_hash="9999ffff",
            tool_names=[],
        )
    )

    # 3) 不传 session_id 默认回放最近活跃会话 s2
    assert await cli._run_async(cli.parse_args(["trace"])) == 0
    latest_out = buffers[-1].getvalue()
    assert s2.session_id in latest_out
    assert "chat" in latest_out

    # 4) 指定 session_id 回放 s1，校验时间线、审批、落盘、压缩前缀变化与 4 类 Token 汇总
    assert await cli._run_async(cli.parse_args(["trace", s1.session_id])) == 0
    detail_out = buffers[-1].getvalue()
    assert s1.session_id in detail_out
    assert "1111aaaa → 2222bbbb" in detail_out
    assert "Turn 1" in detail_out
    assert "thinking=8 chars" in detail_out
    assert "allow (rule)" in detail_out
    assert "ask_denied (once)" in detail_out
    assert "spilled → /tmp/outputs/c1.txt" in detail_out
    assert "Compaction" in detail_out
    assert "between turns" in detail_out
    assert "1111aaaa → 2222bbbb (changed)" in detail_out
    assert "Error [rate_limit]: Temporary upstream error" in detail_out
    # 汇总 Token：uncached=500, cache_read=1,500, cache_write=100, out=80, prompt=2,100
    assert "Turns:       1" in detail_out
    assert "Steps: 2" in detail_out
    assert "Tools: 2 (1 ok / 1 err)" in detail_out
    assert "Tool time: 12ms" in detail_out
    assert "Compactions: 1" in detail_out
    assert "Errors: 1" in detail_out
    assert "uncached_in=500" in detail_out
    assert "cache_read=1,500" in detail_out
    assert "cache_write=100" in detail_out
    assert "out=80" in detail_out
    assert "2,100 total" in detail_out
    assert "71.4%" in detail_out

    # 5) 不存在的 session_id 抛出 FileNotFoundError（由 main 捕获报错）
    with pytest.raises(FileNotFoundError):
        await cli._run_async(cli.parse_args(["trace", "no-such-session"]))


def test_eval_cli_argument_validation() -> None:
    args = cli.parse_args(
        [
            "eval",
            "--tasks",
            "file_organize,memory_write",
            "--runs",
            "3",
            "--input-price",
            "0.5",
            "--output-price",
            "1.5",
        ]
    )
    assert args.command == "eval"
    assert args.tasks == "file_organize,memory_write"
    assert args.runs == 3
    assert args.input_price == 0.5
    assert args.output_price == 1.5
    assert args.keep_failed is False

    args_keep = cli.parse_args(["eval", "--keep-failed"])
    assert args_keep.keep_failed is True

    for bad_argv in (
        ["eval", "--runs", "0"],
        ["eval", "--tasks", "unknown_task"],
        ["eval", "--input-price", "-1"],
        ["eval", "--workspace", "/tmp"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            cli.parse_args(bad_argv)
        assert exc_info.value.code == 2

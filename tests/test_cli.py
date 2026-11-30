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
from oimate.session.events import SessionStartEvent, UserMessageEvent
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
        "edit_file",
        "glob",
        "grep",
        "load_skill",
        "memory",
        "read_file",
        "save_skill",
        "shell",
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
        "edit_file",
        "glob",
        "grep",
        "load_skill",
        "memory",
        "read_file",
        "save_skill",
        "shell",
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

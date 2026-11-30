"""测试 CLI 按会话模式组装工具集：oimate chat 只对话不带工具，resume 沿用会话原来的模式"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from oimate import cli
from oimate.core.context import CHAT_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT
from oimate.core.loop import AgentLoop
from oimate.session.events import SessionStartEvent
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


@pytest.mark.parametrize("argv", [["--model", "x", "chat"], ["--workspace", "/tmp", "resume"]])
def test_common_flags_before_subcommand_are_rejected(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.parse_args(argv)
    assert exc_info.value.code == 2
    assert "options must come after the subcommand" in capsys.readouterr().err

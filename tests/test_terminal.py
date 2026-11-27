"""测试终端界面：审批提示时按 Ctrl+C 或 Ctrl+D 只中断本轮，并为工具调用补写 cancelled 结果"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from oimate.config import Config
from oimate.core.context import project_messages
from oimate.core.loop import AgentLoop
from oimate.policy.gatekeeper import Gatekeeper
from oimate.providers.base import ToolCall
from oimate.session.events import ToolResultEvent
from oimate.session.store import SessionStore
from oimate.tools.base import ToolRegistry
from oimate.tools.shell import ShellTool
from oimate.ui.terminal import TerminalUI
from tests.mock_provider import MockModelAdapter, MockTurn


@pytest.mark.parametrize("key", ["\x03", "\x04"], ids=["ctrl_c", "ctrl_d"])
async def test_interrupt_at_approval_prompt_cancels_only_the_turn(
    tmp_path: Path, key: str
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    store = SessionStore.create(cfg.sessions_dir, session_id="approval-interrupt")
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(id="c1", name="shell", arguments={"command": "echo one"}),
                    ToolCall(id="c2", name="shell", arguments={"command": "echo two"}),
                ]
            )
        ]
    )
    output = io.StringIO()

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(console=Console(file=output, color_system=None))
        loop = AgentLoop(
            provider=provider,
            store=store,
            registry=ToolRegistry([ShellTool()]),
            gatekeeper=Gatekeeper(cfg.policy, approval_callback=ui.approve),
            workspace=workspace,
            config=cfg,
        )
        # 发出消息 → 审批提示时按键中断 → 程序仍在运行，再输入 /exit 正常退出
        pipe.send_text(f"run both\r{key}/exit\r")
        await ui.run(loop)

    assert "Turn interrupted" in output.getvalue()
    results = [ev for ev in store.events if isinstance(ev, ToolResultEvent)]
    assert [(ev.call_id, ev.status) for ev in results] == [
        ("c1", "cancelled"),
        ("c2", "cancelled"),
    ]
    # 每个 tool_call 都有对应结果，会话可以继续恢复
    messages = project_messages(SessionStore.open(cfg.sessions_dir, store.session_id).events)
    call_ids = {call.id for m in messages if m.role == "assistant" for call in m.tool_calls}
    result_ids = {m.tool_call_id for m in messages if m.role == "tool"}
    assert call_ids == result_ids


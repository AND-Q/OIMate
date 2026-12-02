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
from oimate.policy.gatekeeper import ApprovalRequest, Gatekeeper
from oimate.providers.base import ToolCall
from oimate.session.events import CompactionEvent, ToolResultEvent
from oimate.session.store import SessionStore
from oimate.tools.base import ToolRegistry
from oimate.tools.shell import ShellTool
from oimate.tools.skills import LoadSkillTool, render_skill_markdown
from oimate.tools.web import wrap_untrusted_content
from oimate.ui.terminal import (
    TerminalUI,
    _format_approval_body,
    _format_tool_start_args,
    _preview_text,
)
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


async def test_terminal_manual_compact_command(tmp_path: Path) -> None:
    """终端输入 /compact：无历史时跳过，有历史时全量压缩，再次输入时提示已无新轮次"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    store = SessionStore.create(cfg.sessions_dir, session_id="manual-compact")
    provider = MockModelAdapter(
        [
            MockTurn(content="这是一段较长的第一轮助手分析回复内容" * 20),
            MockTurn(content="## 目标\n- 简短摘要"),
        ]
    )
    output = io.StringIO()

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(console=Console(file=output, color_system=None))
        loop = AgentLoop(
            provider=provider,
            store=store,
            registry=ToolRegistry([]),
            gatekeeper=Gatekeeper(cfg.policy, approval_callback=ui.approve),
            workspace=workspace,
            config=cfg,
        )
        # 刚启动先 /compact（跳过）→ 聊 1 轮 → /compact（压缩）→ 再 /compact（跳过）→ /exit
        pipe.send_text("/compact\r第一轮长对话\r/compact\r/compact\r/exit\r")
        await ui.run(loop)

    rendered = output.getvalue()
    assert "No conversation history available to compact." in rendered
    assert "Context compacted:" in rendered
    # 只发了 2 次模型请求：第 1 轮对话 + 第 2 次 /compact 的摘要调用（第 1、3 次 /compact 未调模型）
    assert len(provider.recorded_requests) == 2
    assert provider.recorded_requests[1].tools == []
    comp_events = [ev for ev in store.events if isinstance(ev, CompactionEvent)]
    assert len(comp_events) == 1
    assert "简短摘要" in comp_events[0].summary


async def test_terminal_displays_loaded_rules_and_truncation_warnings(tmp_path: Path) -> None:
    """启动面板展示已加载的规则文件并在截断时打印提示；resume 展示日志里冻结的规则"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    cfg.oimate_home.mkdir(parents=True, exist_ok=True)
    global_rule = cfg.oimate_home / "AGENTS.md"
    ws_rule = workspace / "AGENTS.md"
    global_rule.write_text("Global rule.", encoding="utf-8")
    ws_rule.write_text("# Top\n" + ("R" * 16_000) + "\n## Bottom\nEnd.", encoding="utf-8")

    store = SessionStore.create(cfg.sessions_dir, session_id="rules-banner")
    provider = MockModelAdapter([])
    output = io.StringIO()

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(console=Console(file=output, color_system=None, width=240))
        loop = AgentLoop(
            provider=provider,
            store=store,
            registry=ToolRegistry([]),
            gatekeeper=Gatekeeper(cfg.policy),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text("/exit\r")
        await ui.run(loop)

    rendered = output.getvalue()
    assert "Rules:" in rendered
    assert str(global_rule.resolve()) in rendered
    assert str(ws_rule.resolve()) in rendered
    assert "Rule file truncated:" in rendered

    # 删除磁盘规则文件后 resume，启动面板仍如实展示本会话冻结的规则列表且不重复报新告警
    ws_rule.unlink()
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    output_resume = io.StringIO()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui_resume = TerminalUI(console=Console(file=output_resume, color_system=None, width=240))
        loop_resume = AgentLoop(
            provider=MockModelAdapter([]),
            store=reopened,
            registry=ToolRegistry([]),
            gatekeeper=Gatekeeper(cfg.policy),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text("/exit\r")
        await ui_resume.run(loop_resume, resumed=True)

    resumed_text = output_resume.getvalue()
    assert str(ws_rule.resolve()) in resumed_text
    assert "Rule file truncated:" not in resumed_text


async def test_terminal_displays_loaded_memory_summary_and_resume(tmp_path: Path) -> None:
    """启动面板展示 Memory 用量摘要，resume 如实展示日志中冻结的记忆摘要"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    cfg.memory_dir.mkdir(parents=True, exist_ok=True)
    user_mem = cfg.memory_dir / "USER.md"
    user_mem.write_text("- Prefers concise replies.\n", encoding="utf-8")

    store = SessionStore.create(cfg.sessions_dir, session_id="memory-banner")
    output = io.StringIO()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(console=Console(file=output, color_system=None, width=240))
        loop = AgentLoop(
            provider=MockModelAdapter([]),
            store=store,
            registry=ToolRegistry([]),
            gatekeeper=Gatekeeper(cfg.policy),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text("/exit\r")
        await ui.run(loop)

    rendered = output.getvalue()
    assert "Memory:" in rendered
    assert "USER.md (26/1,500)" in rendered

    # 删除磁盘记忆后 resume，启动面板仍展示会话冻结时的摘要
    user_mem.unlink()
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    output_resume = io.StringIO()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui_resume = TerminalUI(console=Console(file=output_resume, color_system=None, width=240))
        loop_resume = AgentLoop(
            provider=MockModelAdapter([]),
            store=reopened,
            registry=ToolRegistry([]),
            gatekeeper=Gatekeeper(cfg.policy),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text("/exit\r")
        await ui_resume.run(loop_resume, resumed=True)

    assert "USER.md (26/1,500)" in output_resume.getvalue()


async def test_terminal_displays_skills_summary_and_truncates_long_list(tmp_path: Path) -> None:
    """启动面板展示 Skills 列表，超过 5 个时折叠提示数量，resume 如实展示冻结列表"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    for idx in range(1, 7):
        name = f"skill-{idx}"
        path = cfg.skills_dir / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            render_skill_markdown(name, f"Skill {idx} desc", f"Body {idx}"),
            encoding="utf-8",
        )

    store = SessionStore.create(cfg.sessions_dir, session_id="skills-banner")
    output = io.StringIO()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(console=Console(file=output, color_system=None, width=240))
        loop = AgentLoop(
            provider=MockModelAdapter([]),
            store=store,
            registry=ToolRegistry([LoadSkillTool(skills_dir=cfg.skills_dir)]),
            gatekeeper=Gatekeeper(cfg.policy),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text("/exit\r")
        await ui.run(loop)

    rendered = output.getvalue()
    assert "Skills:" in rendered
    assert "skill-1" in rendered
    assert "(+1 more)" in rendered


async def test_terminal_resume_banner_shows_compacted_active_prefix_hash(tmp_path: Path) -> None:
    """压缩后 resume 会话时，启动面板应展示最新 CompactionEvent 的 prefix_hash 而非旧值"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    store = SessionStore.create(cfg.sessions_dir, session_id="resume-prefix-hash")
    provider = MockModelAdapter(
        [
            MockTurn(content="第一轮较长回复内容，供后续手动压缩确实缩短上下文" * 20),
            MockTurn(content="## 摘要\n- 已完成"),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=ToolRegistry([]),
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=workspace,
        config=cfg,
    )
    _ = [ev async for ev in loop.run_turn("第一轮")]
    old_hash = loop.active_prefix_hash()
    # 压缩前写入工作区 AGENTS.md，使压缩后产生新的 prefix_hash
    (workspace / "AGENTS.md").write_text("Workspace rule added before compact.", encoding="utf-8")
    out = await loop.compact(manual=True)
    assert out.status == "compacted"
    new_hash = loop.active_prefix_hash()
    assert new_hash != old_hash

    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    buf = io.StringIO()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(console=Console(file=buf, color_system=None, width=200))
        resumed_loop = AgentLoop(
            provider=MockModelAdapter([]),
            store=reopened,
            registry=ToolRegistry([]),
            gatekeeper=Gatekeeper(cfg.policy),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text("/exit\r")
        await ui.run(resumed_loop, resumed=True)

    banner = buf.getvalue()
    assert new_hash in banner
    assert old_hash not in banner


def test_format_tool_start_args_compact_summaries() -> None:
    """ToolStartEvent 参数摘要应对大文本参数只展示路径与体量，避免刷屏"""
    long_code = "\n".join(f"line_{i} = {i}" for i in range(50))
    write_summary = _format_tool_start_args(
        "write_file", {"path": "diag.py", "content": long_code}
    )
    assert "path=diag.py" in write_summary
    assert "50 lines" in write_summary
    assert "line_0" not in write_summary

    edit_summary = _format_tool_start_args(
        "edit_file",
        {"path": "app.py", "old_text": "a\nb", "new_text": "a\nb\nc", "replace_all": True},
    )
    assert edit_summary == "path=app.py (2 → 3 lines, replace_all=true)"

    shell_summary = _format_tool_start_args(
        "shell", {"command": "echo 'hi'\n" + ("x" * 200), "timeout_s": 30}
    )
    assert "\n" not in shell_summary
    assert "(timeout=30s)" in shell_summary
    assert "..." in shell_summary

    skill_summary = _format_tool_start_args(
        "save_skill",
        {"name": "demo", "description": "desc", "content": "step 1\nstep 2", "overwrite": True},
    )
    assert "name=demo" in skill_summary
    assert "2 lines" in skill_summary
    assert "overwrite=true" in skill_summary


def test_format_approval_body_human_readable_and_clipped() -> None:
    """审批弹窗对 write_file / edit_file / shell / memory / save_skill 按人类可读方式排版"""
    # write_file：保留真实换行、不出现 JSON 转义 \n，超过 20 行折叠
    code_lines = "\n".join(f'print("row {i}")' for i in range(1, 26))
    write_body = _format_approval_body(
        ApprovalRequest(
            call_id="c1",
            tool_name="write_file",
            arguments={"path": "demo.py", "content": code_lines},
            reason="Tool 'write_file' (risk=write) requires confirmation.",
        )
    ).plain
    assert "Path: demo.py (25 lines," in write_body
    assert 'print("row 1")\nprint("row 2")' in write_body
    assert r"\n" not in write_body
    assert "... (5 more lines)" in write_body

    # edit_file：展示 -/+ 变更行
    edit_body = _format_approval_body(
        ApprovalRequest(
            call_id="c2",
            tool_name="edit_file",
            arguments={
                "path": "eval.py",
                "old_text": 'required = ("18ms",)',
                "new_text": 'normalized = "".join(brief.split())\nrequired = ("18ms",)',
                "replace_all": False,
            },
            reason="Tool 'edit_file' (risk=write) requires confirmation.",
        )
    ).plain
    assert "Path: eval.py" in edit_body
    assert '- required = ("18ms",)' in edit_body
    assert '+ normalized = "".join(brief.split())' in edit_body

    # shell：展示未转义的原始命令与超时
    shell_body = _format_approval_body(
        ApprovalRequest(
            call_id="c3",
            tool_name="shell",
            arguments={"command": 'echo "hello world"', "timeout_s": 45},
            reason="Tool 'shell' (risk=exec) requires confirmation.",
        )
    ).plain
    assert 'echo "hello world"' in shell_body
    assert r'\"' not in shell_body
    assert "Timeout: 45s" in shell_body

    # memory 与 save_skill：字段清晰分行展示
    mem_body = _format_approval_body(
        ApprovalRequest(
            call_id="c4",
            tool_name="memory",
            arguments={"target": "user", "action": "add", "content": "Prefer concise Chinese"},
            reason="Always confirm.",
        )
    ).plain
    assert "Target: user  Action: add" in mem_body
    assert "+ Prefer concise Chinese" in mem_body

    skill_body = _format_approval_body(
        ApprovalRequest(
            call_id="c5",
            tool_name="save_skill",
            arguments={
                "name": "brief",
                "description": "Write brief",
                "content": "# Steps\n1. Read\n2. Summarize",
                "overwrite": True,
            },
            reason="Always confirm.",
        )
    ).plain
    assert "Name: brief  [overwrite=true]" in skill_body
    assert "Description: Write brief" in skill_body
    assert "# Steps\n1. Read" in skill_body


def test_preview_text_strips_untrusted_wrapper_only_for_display() -> None:
    """终端预览应跳过 <untrusted_content> 提示壳，直接露出网页标题、URL 与正文"""
    wrapped = wrap_untrusted_content(
        "https://example.com/doc",
        "Title: Example Doc\nURL: https://example.com/doc\n\nFirst paragraph line.",
    )
    preview = _preview_text(wrapped)
    assert "External web content follows." not in preview
    assert "<untrusted_content" not in preview
    assert "</untrusted_content>" not in preview
    assert "Title: Example Doc" in preview
    assert "First paragraph line." in preview


async def test_terminal_shows_spilled_artifact_path_on_tool_finish(tmp_path: Path) -> None:
    """长工具输出触发 Spill-on-write 时，终端状态行应直接显示 spilled → 落盘路径"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate", max_tool_output_chars=200)
    store = SessionStore.create(cfg.sessions_dir, session_id="spill-ui")
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="call_spill_1",
                        name="shell",
                        arguments={"command": "python3 -c 'print(\"A\" * 600)'"},
                    )
                ]
            ),
            MockTurn(content="Done."),
        ]
    )
    output = io.StringIO()

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(console=Console(file=output, color_system=None, width=240))
        loop = AgentLoop(
            provider=provider,
            store=store,
            registry=ToolRegistry([ShellTool()]),
            gatekeeper=Gatekeeper(cfg.policy, approval_callback=ui.approve),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text("print long\ry\r/exit\r")
        await ui.run(loop)

    rendered = output.getvalue()
    assert "spilled → " in rendered
    assert "call_spill_1.txt" in rendered





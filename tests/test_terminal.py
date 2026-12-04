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
from oimate.policy.reviewer import AutoReviewer
from oimate.providers.base import TokenUsage, ToolCall
from oimate.session.events import AssistantMessageEvent, CompactionEvent, ToolResultEvent
from oimate.session.store import SessionStore
from oimate.tools.base import ToolRegistry
from oimate.tools.shell import ShellTool
from oimate.tools.skills import LoadSkillTool, render_skill_markdown
from oimate.tools.web import wrap_untrusted_content
from oimate.ui.markdown_stream import (
    MarkdownStreamRenderer,
    OIMateMarkdown,
    split_committed_markdown_blocks,
)
from oimate.ui.terminal import (
    TerminalUI,
    _format_approval_body,
    _format_tool_start_args,
    _preview_text,
    _ThinkingStreamRenderer,
    render_session_trace,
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


def test_split_committed_markdown_blocks_respects_fences_and_tables() -> None:
    """块切分应在围栏外空行和闭合围栏处提交，绝不劈开代码块内空行或未完结表格"""
    buf = (
        "# 标题\n\n"
        "```python\n"
        "def add(a, b):\n"
        "\n"
        "    return a + b\n"
        "```\n"
        "| Col1 | Col2 |\n"
        "|---|---|\n"
        "| v1 | v2 |\n\n"
        "正在输入的段落"
    )
    committed, tail = split_committed_markdown_blocks(buf)
    assert len(committed) == 3
    assert committed[0] == "# 标题"
    assert "def add(a, b):\n\n    return a + b" in committed[1]
    assert committed[2].startswith("| Col1 | Col2 |")
    assert tail == "正在输入的段落"

    # 未闭合的代码块即使内部有空行也不应提前切分
    unclosed = "```python\nx = 1\n\ny = 2\n"
    committed2, tail2 = split_committed_markdown_blocks(unclosed)
    assert committed2 == []
    assert tail2 == unclosed


def test_oimate_markdown_wraps_narrow_tables_and_shows_link_urls() -> None:
    """窄终端下表格长文本应完整折行不被省略号截断，链接应保留可见 URL，标题左对齐"""
    md = (
        "# 左对齐标题\n\n"
        "查看 [文档](https://example.com/docs) 与 **粗体**。\n\n"
        "| 列一 | 列二 |\n"
        "|---|---|\n"
        "| 12345678901234567890 | 很长的一段中文表格内容用于测试自动换行 |\n"
    )
    buf = io.StringIO()
    console = Console(file=buf, width=44, color_system=None)
    console.print(OIMateMarkdown(md))
    rendered = buf.getvalue()

    assert "…" not in rendered
    assert "https://example.com/docs" in rendered
    assert "**" not in rendered
    # 合并折行后应保留完整中文与数字内容，无截断丢失
    compact = "".join(rendered.split())
    assert "12345678901234567890" in compact
    assert "很长的一段中文表格内容用于测试自动换行" in compact
    # 一级标题靠左而非居中
    first_nonempty = next(line for line in rendered.splitlines() if line.strip())
    assert first_nonempty.startswith("左对齐标题")


def test_markdown_stream_renderer_tty_vs_non_tty_and_tall_block_preview() -> None:
    """交互式 TTY 渲染 Markdown 且不裸露符号；非 TTY 直通原样文本；超视口单块预览不报错"""
    chunks = [
        "## 结论\n\n",
        "这是 **加粗** 和 [链接](https://example.com)。\n\n",
        "```python\n",
        "print('hello')\n",
        "```\n",
        "尾段文本",
    ]

    # 1) 交互式终端（force_terminal=True）：Markdown 样式生效，不再裸露 ** 与 ##
    tty_buf = io.StringIO()
    tty_console = Console(
        file=tty_buf, width=60, height=20, color_system=None, force_terminal=True
    )
    tty_renderer = MarkdownStreamRenderer(tty_console, refresh_interval_s=0.0)
    for chunk in chunks:
        tty_renderer.feed(chunk)
    tty_renderer.finish()
    tty_out = tty_buf.getvalue()
    assert "##" not in tty_out
    assert "**" not in tty_out
    assert "加粗" in tty_out
    assert "https://example.com" in tty_out
    assert "print('hello')" in tty_out
    assert "尾段文本" in tty_out

    # 2) 非交互式输出（is_terminal=False）：直通原始文本，零 ANSI 逃逸序列
    pipe_buf = io.StringIO()
    pipe_console = Console(file=pipe_buf, width=60, color_system=None, force_terminal=False)
    pipe_renderer = MarkdownStreamRenderer(pipe_console)
    for chunk in chunks:
        pipe_renderer.feed(chunk)
    pipe_renderer.finish()
    pipe_out = pipe_buf.getvalue()
    assert "\x1b[" not in pipe_out
    assert "**加粗**" in pipe_out
    assert "尾段文本" in pipe_out

    # 3) 超出视口高度的未闭合大代码块：预览窗口裁剪，finish 后完整提交
    tall_buf = io.StringIO()
    tall_console = Console(
        file=tall_buf, width=60, height=12, color_system=None, force_terminal=True
    )
    tall_renderer = MarkdownStreamRenderer(tall_console, refresh_interval_s=0.0)
    tall_code = "```python\n" + "".join(f"x_{i} = {i}\n" for i in range(30)) + "```\n"
    tall_renderer.feed(tall_code[:120])
    tall_renderer.feed(tall_code[120:])
    tall_renderer.finish()
    tall_out = tall_buf.getvalue()
    assert "x_0 = 0" in tall_out
    assert "x_29 = 29" in tall_out


async def test_terminal_ui_renders_markdown_in_tty_and_collapses_thinking(tmp_path: Path) -> None:
    """端到端验证：交互式终端默认折叠 thinking 为单行摘要、正文渲染 Markdown、SQLite 保留原文"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    store = SessionStore.create(cfg.sessions_dir, session_id="md-stream-ui")
    provider = MockModelAdapter(
        [
            MockTurn(
                reasoning="先思考一下要点",
                content="## 摘要\n\n这是 **重点** 结论，详见 [主页](https://example.com)。",
            )
        ]
    )
    output = io.StringIO()

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(
            console=Console(file=output, width=80, color_system=None, force_terminal=True)
        )
        loop = AgentLoop(
            provider=provider,
            store=store,
            registry=ToolRegistry([]),
            gatekeeper=Gatekeeper(cfg.policy),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text("总结一下\r/exit\r")
        await ui.run(loop)

    rendered = output.getvalue()
    assert "▸ Thought for " in rendered
    assert "(7 chars)" in rendered
    assert "先思考一下要点" not in rendered
    assert "重点" in rendered
    assert "https://example.com" in rendered
    assert "**重点**" not in rendered
    assert "## 摘要" not in rendered

    # SQLite 事件日志仍完整保存原始 reasoning
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    asst_events = [ev for ev in reopened.events if isinstance(ev, AssistantMessageEvent)]
    assert len(asst_events) == 1
    assert asst_events[0].reasoning == "先思考一下要点"


async def test_terminal_collapses_thinking_before_tool_call_and_in_non_tty(tmp_path: Path) -> None:
    """触发工具调用前自动折叠思考摘要；非 TTY 输出不产生 ANSI 控制符且不刷出原始思考正文"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    store = SessionStore.create(cfg.sessions_dir, session_id="thinking-tool-collapse")
    provider = MockModelAdapter(
        [
            MockTurn(
                reasoning="First step hidden reasoning before shell",
                tool_calls=[
                    ToolCall(id="t1", name="shell", arguments={"command": "echo ok"}),
                ],
            ),
            MockTurn(
                reasoning="Second step hidden reasoning after shell",
                content="All done.",
            ),
        ]
    )
    output = io.StringIO()

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(
            console=Console(file=output, width=100, color_system=None, force_terminal=False)
        )
        loop = AgentLoop(
            provider=provider,
            store=store,
            registry=ToolRegistry([ShellTool()]),
            gatekeeper=Gatekeeper(cfg.policy, approval_callback=ui.approve),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text("check\ry\r/exit\r")
        await ui.run(loop)

    rendered = output.getvalue()
    assert "\x1b[" not in rendered
    assert "First step hidden reasoning" not in rendered
    assert "Second step hidden reasoning" not in rendered
    assert rendered.count("▸ Thought for ") == 2
    assert "(40 chars)" in rendered
    assert rendered.index("▸ Thought for ") < rendered.index("⚙ shell")
    assert "All done." in rendered


def test_stream_renderers_handle_dumb_terminal_whitespace_and_no_highlight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归验证：哑终端不重复刷屏、纯空白增量不打幽灵空行、思考摘要数字不高亮跳色"""
    # 1) TERM=dumb 下逐词流式提交：Markdown 不重复打印，thinking 不刷出中间帧
    monkeypatch.setenv("TERM", "dumb")
    dumb_buf = io.StringIO()
    dumb_console = Console(
        file=dumb_buf,
        width=60,
        height=20,
        color_system=None,
        force_terminal=True,
        force_interactive=True,
    )
    assert dumb_console.is_dumb_terminal

    md = MarkdownStreamRenderer(dumb_console, refresh_interval_s=0.0)
    for tok in ["Para ", "**one**", "\n", "\n", "Para ", "*two*"]:
        md.feed(tok)
    md.finish()
    dumb_out = dumb_buf.getvalue()
    assert dumb_out.count("Para one") == 1
    assert dumb_out.count("Para two") == 1

    # 2) 纯空白增量（如模型调工具前吐出 "\n"）不打印幽灵空行
    blank_buf = io.StringIO()
    blank_console = Console(file=blank_buf, width=60, color_system=None, force_terminal=True)
    md_blank = MarkdownStreamRenderer(blank_console, refresh_interval_s=0.0)
    md_blank.feed("   \n  ")
    md_blank.finish()
    assert blank_buf.getvalue() == ""

    # 3) TERM=dumb 下 thinking 不打印动态进度行；标准彩色模式下摘要数字不高亮成青色（36m）
    think_dumb_buf = io.StringIO()
    think_dumb_console = Console(
        file=think_dumb_buf,
        width=60,
        color_system=None,
        force_terminal=True,
        force_interactive=True,
    )
    t_dumb = _ThinkingStreamRenderer(think_dumb_console, refresh_interval_s=0.0)
    t_dumb.feed("abc")
    t_dumb.feed("def")
    t_dumb.finish()
    assert "Thinking…" not in think_dumb_buf.getvalue()
    assert think_dumb_buf.getvalue().count("▸ Thought for ") == 1

    monkeypatch.setenv("TERM", "xterm-256color")
    color_buf = io.StringIO()
    color_console = Console(
        file=color_buf, width=60, color_system="standard", force_terminal=False
    )
    t_color = _ThinkingStreamRenderer(color_console, refresh_interval_s=0.0)
    t_color.feed("12345")
    t_color.finish()
    assert "36m" not in color_buf.getvalue()

    # 4) memory 审批多行内容每行均带 +/- 前缀
    mem_body = _format_approval_body(
        ApprovalRequest(
            call_id="m1",
            tool_name="memory",
            arguments={
                "target": "agent",
                "action": "replace",
                "old_text": "line a\nline b",
                "content": "line c\nline d",
            },
            reason="Always confirm.",
        )
    ).plain
    assert "- line a\n- line b\n+ line c\n+ line d" in mem_body


async def test_terminal_thinking_command_view_last_and_toggle(tmp_path: Path) -> None:
    """验证 /thinking 查看上一轮思考（含多步与特殊方括号）、/thinking on|off 切换及非法参数提示"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    store = SessionStore.create(cfg.sessions_dir, session_id="thinking-cmd")
    provider = MockModelAdapter(
        [
            # 第 1 轮：普通单步思考（默认折叠）
            MockTurn(reasoning="turn1 secret [bold]note[/bold]", content="reply 1"),
            # 第 2 轮：多步工具调用思考（默认折叠，随后用 /thinking 查看）
            MockTurn(
                reasoning="step1 reasoning [tag]",
                tool_calls=[
                    ToolCall(id="call_t1", name="shell", arguments={"command": "echo hi"}),
                ],
            ),
            MockTurn(reasoning="step2 reasoning after tool", content="reply 2"),
            # 第 3 轮：/thinking on 开启后实时展开
            MockTurn(reasoning="expanded live [red]thought[/red]", content="reply 3"),
            # 第 4 轮：/thinking off 关闭后恢复折叠
            MockTurn(reasoning="collapsed again secret", content="reply 4"),
        ]
    )
    output = io.StringIO()

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(
            console=Console(file=output, width=100, color_system=None, force_terminal=False)
        )
        loop = AgentLoop(
            provider=provider,
            store=store,
            registry=ToolRegistry([ShellTool()]),
            gatekeeper=Gatekeeper(cfg.policy, approval_callback=ui.approve),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text(
            "/help\r"
            "/thinking\r"
            "/thinking badarg\r"
            "turn 1\r"
            "turn 2\ry\r"
            "/thinking\r"
            "/thinking on\r"
            "turn 3\r"
            "/thinking off\r"
            "turn 4\r"
            "/exit\r"
        )
        await ui.run(loop)

    rendered = output.getvalue()
    # 帮助文案、初始无思考与非法参数
    assert "/thinking [on|off]" in rendered
    assert "No thinking recorded for the last turn." in rendered
    assert "Usage: /thinking [on|off]" in rendered

    # 第 1 轮思考默认折叠，且第 2 轮后执行 /thinking 只打印第 2 轮（不含第 1 轮）
    assert "turn1 secret" not in rendered
    assert "── Step 1 (" in rendered
    assert "step1 reasoning [tag]" in rendered
    assert "── Step 2 (" in rendered
    assert "step2 reasoning after tool" in rendered

    # /thinking on 开启后第 3 轮实时展开并保留原始方括号
    assert "Thinking display: expanded" in rendered
    assert "▾ Thinking:" in rendered
    assert "expanded live [red]thought[/red]" in rendered
    assert "── Thought for " in rendered

    # /thinking off 后第 4 轮重新折叠
    assert "Thinking display: collapsed" in rendered
    assert "collapsed again secret" not in rendered


async def test_terminal_thinking_command_works_after_resume(tmp_path: Path) -> None:
    """resume 恢复会话后可直接通过 /thinking 查看上次最后一轮的完整思考内容"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    store = SessionStore.create(cfg.sessions_dir, session_id="thinking-resume")
    loop = AgentLoop(
        provider=MockModelAdapter([MockTurn(reasoning="persisted thought text", content="done")]),
        store=store,
        registry=ToolRegistry([]),
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=workspace,
        config=cfg,
    )
    _ = [ev async for ev in loop.run_turn("hello")]

    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    output = io.StringIO()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(
            console=Console(file=output, width=100, color_system=None, force_terminal=False)
        )
        resumed_loop = AgentLoop(
            provider=MockModelAdapter([]),
            store=reopened,
            registry=ToolRegistry([]),
            gatekeeper=Gatekeeper(cfg.policy),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text("/thinking\r/exit\r")
        await ui.run(resumed_loop, resumed=True)

    rendered = output.getvalue()
    assert "▾ Last thinking (" in rendered
    assert "persisted thought text" in rendered


def test_markdown_stream_uses_single_blank_line_between_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """段落与列表、引用、表格、分割线之间应保持稳定单空行间距，不出现双空行"""
    # 固定哑终端避免 StringIO 捕获到 Live 预览擦除的 ANSI 光标控制序列
    monkeypatch.setenv("TERM", "dumb")
    buf = io.StringIO()
    console = Console(file=buf, width=70, color_system=None, force_terminal=True)
    renderer = MarkdownStreamRenderer(console, refresh_interval_s=0.0)
    renderer.feed(
        "里面的内容：\n\n"
        "- 条目一\n"
        "- 条目二\n\n"
        "> 引用提示\n\n"
        "| 模型 | 发布 |\n"
        "|---|---|\n"
        "| Neon | 11/18 |\n\n"
        "---\n\n"
        "结束。"
    )
    renderer.finish()

    lines = [line.rstrip() for line in buf.getvalue().splitlines()]
    assert lines[0] == ""
    body_lines = lines[1:]
    # 不允许连续两行空行
    for prev, curr in zip(body_lines, body_lines[1:], strict=False):
        assert not (prev == "" and curr == ""), f"发现连续空行: {body_lines!r}"
    # 各块之间恰好 1 行空行
    assert body_lines.index(" • 条目一") - body_lines.index("里面的内容：") == 2
    assert body_lines.index("▌ 引用提示") - body_lines.index(" • 条目二") == 2
    assert body_lines.index(" 模型  发布") - body_lines.index("▌ 引用提示") == 2
    assert body_lines[-1] == "结束。"
    assert body_lines[-2] == ""


async def test_terminal_mode_command_auto_approval_escalation_and_trace(tmp_path: Path) -> None:
    """验证 /mode 切换、auto 静默放行展示、拒绝升级人工弹窗理由展示与 trace 用量汇总"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    store = SessionStore.create(cfg.sessions_dir, session_id="mode-auto-ui")

    review_usage = TokenUsage(uncached_input_tokens=30, cache_read_tokens=70, output_tokens=8)
    main_provider = MockModelAdapter(
        [
            # 第 1 轮（auto 模式）：第 1 次 shell 自动放行，第 2 次 shell 审查拒绝 → 弹人工确认选 y
            MockTurn(
                tool_calls=[
                    ToolCall(id="c1", name="shell", arguments={"command": "echo safe"}),
                    ToolCall(
                        id="c2",
                        name="shell",
                        arguments={"command": "echo risky"},
                    ),
                ],
                stop_reason="tool_calls",
            ),
            MockTurn(content="turn 1 done"),
            # 第 2 轮（/mode manual 切换后）：不走审查器，直接弹窗人工确认选 n 拒绝
            MockTurn(
                tool_calls=[
                    ToolCall(id="c3", name="shell", arguments={"command": "echo manual_cmd"}),
                ],
                stop_reason="tool_calls",
            ),
            MockTurn(content="turn 2 done"),
        ]
    )
    reviewer_provider = MockModelAdapter(
        [
            MockTurn(content='{"risk":"low","decision":"allow"}', usage=review_usage),
            MockTurn(
                content='{"risk":"medium","decision":"deny","reason":"疑似超出范围"}',
                usage=review_usage,
            ),
        ]
    )
    output = io.StringIO()

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        ui = TerminalUI(
            console=Console(file=output, width=100, color_system=None, force_terminal=False)
        )
        loop = AgentLoop(
            provider=main_provider,
            store=store,
            registry=ToolRegistry([ShellTool()]),
            gatekeeper=Gatekeeper(
                cfg.policy,
                approval_callback=ui.approve,
                reviewer=AutoReviewer(reviewer_provider),
            ),
            workspace=workspace,
            config=cfg,
        )
        pipe.send_text(
            "/help\r"
            "/mode\r"
            "/mode bogus\r"
            "run auto\ry\r"
            "/mode manual\r"
            "run manual\rn\r"
            "/mode auto\r"
            "/exit\r"
        )
        await ui.run(loop)

    rendered = output.getvalue()
    assert "Approval:  auto" in rendered
    assert "/mode [auto|manual]" in rendered
    assert "Usage: /mode [auto|manual]" in rendered
    assert "✓ Auto-approved (low risk)." in rendered
    assert "Reviewer: 疑似超出范围" in rendered
    assert "[a] session" not in rendered
    assert "Approval mode: manual" in rendered
    assert "✗ ask_denied: Denied by user." in rendered
    assert len(reviewer_provider.recorded_requests) == 2

    # render_session_trace 应展示 auto_approved 并把两次 reviewer_usage 计入总用量
    trace_buf = io.StringIO()
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    render_session_trace(
        Console(file=trace_buf, width=120, color_system=None, force_terminal=False),
        reopened.events,
    )
    trace_text = trace_buf.getvalue()
    assert "auto_approved" in trace_text
    assert "in=100 cached=70 (70.0%) out=8" in trace_text









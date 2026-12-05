"""上下文隔离子代理（subagent）单元测试与集成测试"""

from __future__ import annotations

import asyncio
import io
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from oimate import cli
from oimate.config import Config, PolicyConfig, load_config
from oimate.core.context import compute_prefix_hash
from oimate.core.loop import AgentLoop, ToolFinishEvent, TurnDoneEvent
from oimate.core.subagent import SUBAGENT_ALLOWED_TOOLS, SubagentTool
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse, Gatekeeper
from oimate.providers.base import (
    Message,
    ModelAdapter,
    ModelResponse,
    ResponseDoneChunk,
    StreamChunk,
    TokenUsage,
    ToolCall,
    ToolSpec,
)
from oimate.session.events import SessionStartEvent, ToolResultEvent
from oimate.session.search import SessionSearchTool
from oimate.session.store import SessionStore, list_sessions
from oimate.tools.base import RiskLevel, ToolContext, ToolRegistry, ToolResult
from oimate.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from oimate.tools.memory import MemoryTool
from oimate.tools.search import GlobTool, GrepTool
from oimate.tools.shell import ShellTool
from oimate.tools.skills import LoadSkillTool, SaveSkillTool, render_skill_markdown
from oimate.tools.todo import TodoWriteTool
from oimate.ui.terminal import TerminalUI, render_session_trace, render_sessions_list
from tests.mock_provider import MockModelAdapter, MockTurn


class _FakeMcpTool:
    """模拟外部 MCP 工具，验证子代理一律硬排除 MCP 工具"""

    name = "mcp__demo__read_ticket"
    description = "Demo MCP tool"
    parameters: dict[str, Any] = {"type": "object", "properties": {}}
    risk_level: RiskLevel = "exec"

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del arguments, ctx
        return ToolResult(content="mcp ok")


class _BlockingReadTool:
    """可阻塞等待的只读工具，用于确定性复现子代理运行期间的 Ctrl+C 取消"""

    name = "read_file"
    description = "Blocking read tool for cancellation tests"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    }
    risk_level: RiskLevel = "read"

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del arguments, ctx
        self.started.set()
        await asyncio.sleep(60)
        return ToolResult(content="never reached")


class _ScriptedErrorAdapter(ModelAdapter):
    """按调用次序返回响应或抛出异常的离线模型适配器"""

    def __init__(self, actions: list[ModelResponse | Exception]) -> None:
        self.model = "scripted-error-model"
        self._actions = list(actions)
        self.recorded_requests: list[tuple[list[Message], list[ToolSpec]]] = []

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
    ) -> AsyncIterator[StreamChunk]:
        self.recorded_requests.append((list(messages), list(tools)))
        if not self._actions:
            raise AssertionError("ScriptedErrorAdapter ran out of actions")
        action = self._actions.pop(0)
        if isinstance(action, Exception):
            raise action
        yield ResponseDoneChunk(response=action)


def _make_config(tmp_path: Path, **overrides: Any) -> Config:
    return Config(oimate_home=tmp_path / ".oimate", max_steps=20, **overrides)


async def test_subagent_end_to_end_isolation_traceability_and_token_rollup(tmp_path: Path) -> None:
    """子代理隔离只读工具与上下文，跳过个人记忆与 scratch_dir，仅回传精炼结论并汇入总 Token"""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "AGENTS.md").write_text("Project rule: always cite line numbers.\n", encoding="utf-8")
    raw_secret = "NOISY_RAW_INTERMEDIATE_BLOB_" + ("X" * 300)
    (ws / "target.py").write_text(f"# secret line\nTOKEN = '{raw_secret}'\n", encoding="utf-8")

    cfg = _make_config(tmp_path)
    cfg.memory_dir.mkdir(parents=True, exist_ok=True)
    (cfg.memory_dir / "USER.md").write_text("Personal memory: call me Captain.\n", encoding="utf-8")
    cfg.skills_dir.mkdir(parents=True, exist_ok=True)
    skill_dir = cfg.skills_dir / "audit"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        render_skill_markdown(
            name="audit",
            description="Audit checklist",
            body="Check line numbers.",
        ),
        encoding="utf-8",
    )

    approval_called = False

    async def fail_if_prompted(_req: ApprovalRequest) -> ApprovalResponse:
        nonlocal approval_called
        approval_called = True
        return "deny"

    # 共享同一个适配器：第 1 步父代理调 subagent，第 2-3 步子代理读文件并总结，第 4 步父代理答复
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="parent_call_1",
                        name="subagent",
                        arguments={
                            "task": "Find the TOKEN definition in target.py.",
                            "context": "Focus only on target.py under workspace.",
                            "label": "Inspect target.py",
                        },
                    )
                ],
                usage=TokenUsage(uncached_input_tokens=100, cache_read_tokens=0, output_tokens=20),
            ),
            MockTurn(
                tool_calls=[
                    ToolCall(id="sub_call_1", name="read_file", arguments={"path": "target.py"})
                ],
                usage=TokenUsage(uncached_input_tokens=80, cache_read_tokens=0, output_tokens=15),
            ),
            MockTurn(
                content="Summary: `TOKEN` is defined at `target.py:2`.",
                usage=TokenUsage(uncached_input_tokens=40, cache_read_tokens=80, output_tokens=25),
            ),
            MockTurn(
                content="Checked via subagent: `TOKEN` is at `target.py:2`.",
                usage=TokenUsage(uncached_input_tokens=30, cache_read_tokens=120, output_tokens=18),
            ),
        ]
    )

    registry = ToolRegistry(
        [
            ReadFileTool(),
            WriteFileTool(),
            EditFileTool(),
            GlobTool(),
            GrepTool(),
            MemoryTool(memory_dir=cfg.memory_dir),
            LoadSkillTool(skills_dir=cfg.skills_dir),
            SaveSkillTool(skills_dir=cfg.skills_dir),
            SessionSearchTool(sessions_dir=cfg.sessions_dir),
            TodoWriteTool(),
            ShellTool(),
            _FakeMcpTool(),
            SubagentTool(config=cfg),
        ]
    )
    store = SessionStore.create(cfg.sessions_dir, session_id="20261205-100000-parent")
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=fail_if_prompted),
        workspace=ws,
        config=cfg,
    )

    events = [ev async for ev in loop.run_turn("Where is TOKEN defined?")]
    assert not approval_called

    # 校验子代理看到的工具集严格限定在白名单交集内，不含写/执行/MCP/subagent
    sub_req = provider.recorded_requests[1]
    sub_tool_names = [spec.name for spec in sub_req.tools]
    assert set(sub_tool_names) <= SUBAGENT_ALLOWED_TOOLS
    assert sub_tool_names == ["glob", "grep", "load_skill", "read_file", "session_search"]
    for forbidden in (
        "write_file",
        "edit_file",
        "shell",
        "memory",
        "save_skill",
        "todo_write",
        "subagent",
        "mcp__demo__read_ticket",
    ):
        assert forbidden not in sub_tool_names

    # 子代理提示词含规则与 Skill 索引、跳过个人记忆；首条用户消息无 scratch_dir 且含 CONTEXT/TASK
    sub_sys = sub_req.messages[0].content
    assert "always cite line numbers" in sub_sys
    assert "audit" in sub_sys
    assert "call me Captain" not in sub_sys
    sub_user = sub_req.messages[1].content
    assert "CONTEXT:\nFocus only on target.py under workspace." in sub_user
    assert "TASK:\nFind the TOKEN definition in target.py." in sub_user
    assert "scratch_dir:" not in sub_user

    # 主会话只收到精炼结论，不含子代理读到的原始噪音大文本
    finish_evs = [ev for ev in events if isinstance(ev, ToolFinishEvent)]
    assert len(finish_evs) == 1
    fin = finish_evs[0]
    assert not fin.is_error
    assert fin.subagent_session_id is not None
    assert fin.subagent_label == "Inspect target.py"
    assert fin.subagent_steps == 2
    assert "Summary: `TOKEN` is defined at `target.py:2`." in fin.content
    assert raw_secret not in fin.content
    assert "status=completed" in fin.content

    # 验证双向血缘追溯：从父结果拿子会话 ID，打开子会话核对 parent_session_id 与 parent_call_id
    sub_sid = fin.subagent_session_id
    sub_store = SessionStore.open(cfg.sessions_dir, sub_sid)
    sub_start = sub_store.events[0]
    assert isinstance(sub_start, SessionStartEvent)
    assert sub_start.session_kind == "subagent"
    assert sub_start.parent_session_id == "20261205-100000-parent"
    assert sub_start.parent_call_id == "parent_call_1"
    assert sub_start.subagent_label == "Inspect target.py"

    # 验证 Token 统计完整计入 TurnDoneEvent、session_usage() 以及 resume 后的 session_usage()
    expected_sub_usage = TokenUsage(
        uncached_input_tokens=120,
        cache_read_tokens=80,
        cache_write_tokens=0,
        output_tokens=40,
    )
    expected_total_usage = TokenUsage(
        uncached_input_tokens=250,
        cache_read_tokens=200,
        cache_write_tokens=0,
        output_tokens=78,
    )
    assert fin.subagent_usage == expected_sub_usage
    done_ev = next(ev for ev in events if isinstance(ev, TurnDoneEvent))
    assert done_ev.usage == expected_total_usage
    assert loop.session_usage() == expected_total_usage

    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    loop_reopened = AgentLoop(
        provider=MockModelAdapter([]),
        store=reopened,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=ws,
        config=cfg,
    )
    assert loop_reopened.session_usage() == expected_total_usage

    # 主会话自身 Prefix Hash 在调用 subagent 前后保持不变
    parent_start = store.events[0]
    assert isinstance(parent_start, SessionStartEvent)
    parent_req_hashes = {
        compute_prefix_hash(req.messages[0].content, req.tools)
        for req in (provider.recorded_requests[0], provider.recorded_requests[3])
    }
    assert parent_req_hashes == {parent_start.prefix_hash}

    # 验证 list_sessions 默认隐藏子代理（include_subagents=True 显示）且 session_search 默认排除
    assert [s.session_id for s in list_sessions(cfg.sessions_dir)] == ["20261205-100000-parent"]
    all_sessions = list_sessions(cfg.sessions_dir, include_subagents=True)
    assert {s.session_id for s in all_sessions} == {"20261205-100000-parent", sub_sid}
    sub_summary = next(s for s in all_sessions if s.session_id == sub_sid)
    assert sub_summary.session_kind == "subagent"
    assert sub_summary.parent_session_id == "20261205-100000-parent"
    assert sub_summary.subagent_label == "Inspect target.py"

    search_tool = SessionSearchTool(sessions_dir=cfg.sessions_dir)
    search_ctx = ToolContext(workspace=ws, session_id="other-session")
    res_default = await search_tool.execute(
        {"action": "search", "query": "target.py"}, search_ctx
    )
    assert sub_sid not in res_default.content
    res_with_sub = await search_tool.execute(
        {"action": "search", "query": "target.py", "include_subagents": True},
        search_ctx,
    )
    assert sub_sid in res_with_sub.content

    # 验证 trace 渲染：父会话显示子代理摘要并汇总总 Token；子会话顶部显示 Kind/Label/Parent
    buf_parent = io.StringIO()
    render_session_trace(Console(file=buf_parent, color_system=None, width=200), store.events)
    parent_trace = buf_parent.getvalue()
    assert f"session={sub_sid}" in parent_trace
    assert "label=Inspect target.py" in parent_trace
    assert "Subagents:   1 run(s)" in parent_trace
    assert "uncached_in=250" in parent_trace

    buf_sub = io.StringIO()
    render_session_trace(Console(file=buf_sub, color_system=None, width=200), sub_store.events)
    sub_trace = buf_sub.getvalue()
    assert "Kind:      subagent" in sub_trace
    assert "Label:     Inspect target.py" in sub_trace
    assert "Parent:    20261205-100000-parent (call parent_call_1)" in sub_trace

    # 验证 sessions --all 表格渲染包含 Kind 与 Parent / Label 列
    buf_list = io.StringIO()
    render_sessions_list(
        Console(file=buf_list, color_system=None, width=200),
        all_sessions,
        show_kind=True,
    )
    list_text = buf_list.getvalue()
    assert "subagent" in list_text
    assert "parent=20261205-100000-parent" in list_text
    assert "Inspect target.py" in list_text


async def test_subagent_max_steps_triggers_toolless_wrapup_summary(tmp_path: Path) -> None:
    """子代理达到 subagent_max_steps 上限后自动追加 1 次无工具收尾总结，且记入子/父 Token"""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("alpha=1\n", encoding="utf-8")
    (ws / "b.txt").write_text("beta=2\n", encoding="utf-8")

    cfg = _make_config(tmp_path, subagent_max_steps=2)
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="subagent",
                        arguments={"task": "Read a.txt and b.txt and summarize."},
                    )
                ],
                usage=TokenUsage(uncached_input_tokens=50, output_tokens=10),
            ),
            # 子代理第 1 步
            MockTurn(
                tool_calls=[ToolCall(id="s1", name="read_file", arguments={"path": "a.txt"})],
                usage=TokenUsage(uncached_input_tokens=40, output_tokens=10),
            ),
            # 子代理第 2 步仍调工具 → 触发 max_steps
            MockTurn(
                tool_calls=[ToolCall(id="s2", name="read_file", arguments={"path": "b.txt"})],
                usage=TokenUsage(uncached_input_tokens=20, cache_read_tokens=40, output_tokens=10),
            ),
            # 无工具收尾总结调用（tools=[]）
            MockTurn(
                content="Wrap-up: verified alpha=1 (a.txt:1) and beta=2 (b.txt:1).",
                usage=TokenUsage(uncached_input_tokens=15, cache_read_tokens=60, output_tokens=25),
            ),
            # 父代理最终答复
            MockTurn(
                content="Done.",
                usage=TokenUsage(uncached_input_tokens=25, cache_read_tokens=50, output_tokens=5),
            ),
        ]
    )

    registry = ToolRegistry([ReadFileTool(), SubagentTool(config=cfg)])
    store = SessionStore.create(cfg.sessions_dir, session_id="20261205-100100-wrapup")
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=ws,
        config=cfg,
    )

    events = [ev async for ev in loop.run_turn("Summarize a and b")]
    # 第 4 次请求（索引 3）是无工具收尾调用
    assert provider.recorded_requests[3].tools == []

    fin = next(ev for ev in events if isinstance(ev, ToolFinishEvent))
    assert not fin.is_error
    assert fin.status == "ok"
    assert "status=max_steps_summarized" in fin.content
    assert "Wrap-up: verified alpha=1" in fin.content
    assert fin.subagent_usage == TokenUsage(
        uncached_input_tokens=75,
        cache_read_tokens=100,
        cache_write_tokens=0,
        output_tokens=45,
    )
    assert loop.session_usage() == TokenUsage(
        uncached_input_tokens=150,
        cache_read_tokens=150,
        cache_write_tokens=0,
        output_tokens=60,
    )


async def test_subagent_error_recovers_partial_findings_and_preserves_usage(tmp_path: Path) -> None:
    """子代理中途抛错时回捞最后非空助手文本，且不丢失子会话 ID 与已消耗 Token"""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "note.txt").write_text("important fact\n", encoding="utf-8")

    cfg = _make_config(tmp_path, subagent_max_steps=5)
    provider = _ScriptedErrorAdapter(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(id="c1", name="subagent", arguments={"task": "Inspect note.txt"})
                ],
                usage=TokenUsage(uncached_input_tokens=60, output_tokens=10),
                stop_reason="tool_calls",
            ),
            # 子代理第 1 步留下阶段性正文并继续调工具
            ModelResponse(
                content="Initial clue: checking note.txt now.",
                tool_calls=[ToolCall(id="s1", name="read_file", arguments={"path": "note.txt"})],
                usage=TokenUsage(uncached_input_tokens=45, output_tokens=12),
                stop_reason="tool_calls",
            ),
            # 子代理第 2 步上游接口报错
            RuntimeError("upstream 503"),
            # 父代理兜底回复
            ModelResponse(
                content="Subagent hit an upstream error.",
                usage=TokenUsage(uncached_input_tokens=20, output_tokens=8),
                stop_reason="stop",
            ),
        ]
    )

    registry = ToolRegistry([ReadFileTool(), SubagentTool(config=cfg)])
    store = SessionStore.create(cfg.sessions_dir, session_id="20261205-100200-err")
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=ws,
        config=cfg,
    )

    events = [ev async for ev in loop.run_turn("Check note")]
    fin = next(ev for ev in events if isinstance(ev, ToolFinishEvent))
    assert fin.is_error
    assert fin.status == "error"
    assert "upstream 503" in fin.content
    assert "Last partial findings:" in fin.content
    assert "Initial clue: checking note.txt now." in fin.content
    assert fin.subagent_session_id is not None
    assert fin.subagent_usage == TokenUsage(uncached_input_tokens=45, output_tokens=12)

    # 即使工具失败，父会话落库与总统计仍保留子会话引用和已消耗 Token
    tool_ev = next(ev for ev in store.events if isinstance(ev, ToolResultEvent))
    assert tool_ev.subagent_usage == TokenUsage(uncached_input_tokens=45, output_tokens=12)
    assert tool_ev.metadata is not None
    assert tool_ev.metadata["subagent_session_id"] == fin.subagent_session_id
    assert loop.session_usage() == TokenUsage(uncached_input_tokens=125, output_tokens=30)


async def test_subagent_cancellation_preserves_child_session_and_usage(tmp_path: Path) -> None:
    """子代理执行期间被 Ctrl+C 取消时，子会话补写 cancelled 且父会话保留子会话 ID 与已用 Token"""
    ws = tmp_path / "ws"
    ws.mkdir()

    cfg = _make_config(tmp_path, subagent_max_steps=5)
    blocking_read = _BlockingReadTool()
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="parent_cancel_call",
                        name="subagent",
                        arguments={"task": "Read slow file", "label": "Slow probe"},
                    )
                ],
                usage=TokenUsage(uncached_input_tokens=50, output_tokens=10),
            ),
            MockTurn(
                tool_calls=[ToolCall(id="sub_slow", name="read_file", arguments={"path": "x.txt"})],
                usage=TokenUsage(uncached_input_tokens=70, output_tokens=15),
            ),
        ]
    )

    registry = ToolRegistry([blocking_read, SubagentTool(config=cfg)])
    store = SessionStore.create(cfg.sessions_dir, session_id="20261205-100300-cancel")
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=ws,
        config=cfg,
    )

    async def _consume() -> None:
        async for _ in loop.run_turn("Run slow subagent"):
            pass

    task = asyncio.create_task(_consume())
    await asyncio.wait_for(blocking_read.started.wait(), timeout=5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 父会话应补写 cancelled ToolResultEvent，且已附带子会话 ID 与已消耗 Token
    parent_tool_evs = [ev for ev in store.events if isinstance(ev, ToolResultEvent)]
    assert len(parent_tool_evs) == 1
    parent_tr = parent_tool_evs[0]
    assert parent_tr.status == "cancelled"
    assert parent_tr.subagent_usage == TokenUsage(uncached_input_tokens=70, output_tokens=15)
    assert parent_tr.metadata is not None
    sub_sid = parent_tr.metadata["subagent_session_id"]
    assert parent_tr.metadata["subagent_label"] == "Slow probe"
    assert loop.session_usage() == TokenUsage(uncached_input_tokens=120, output_tokens=25)

    # 子会话自身也补写了 cancelled，确保可回放
    sub_store = SessionStore.open(cfg.sessions_dir, sub_sid)
    sub_trs = [ev for ev in sub_store.events if isinstance(ev, ToolResultEvent)]
    assert len(sub_trs) == 1
    assert sub_trs[0].status == "cancelled"


async def test_subagent_respects_policy_deny_tools(tmp_path: Path) -> None:
    """主配置 deny_tools 对子代理工具本身以及子代理内部的工具调用均生效"""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.txt").write_text("hello world\n", encoding="utf-8")

    # 1) deny_tools 禁用 grep 时，子代理内部调用 grep 被拒绝且不弹窗
    cfg = _make_config(tmp_path, policy=PolicyConfig(deny_tools=["grep"]))
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(id="p1", name="subagent", arguments={"task": "Search hello"})
                ],
                usage=TokenUsage(uncached_input_tokens=20, output_tokens=5),
            ),
            MockTurn(
                tool_calls=[
                    ToolCall(id="s1", name="grep", arguments={"pattern": "hello"})
                ],
                usage=TokenUsage(uncached_input_tokens=20, output_tokens=5),
            ),
            MockTurn(
                content="grep was denied by policy.",
                usage=TokenUsage(uncached_input_tokens=20, output_tokens=5),
            ),
            MockTurn(
                content="Noted.",
                usage=TokenUsage(uncached_input_tokens=20, output_tokens=5),
            ),
        ]
    )
    registry = ToolRegistry([GrepTool(), ReadFileTool(), SubagentTool(config=cfg)])
    store = SessionStore.create(cfg.sessions_dir, session_id="20261205-100400-deny")
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=ws,
        config=cfg,
    )

    events = [ev async for ev in loop.run_turn("Find hello")]
    fin = next(ev for ev in events if isinstance(ev, ToolFinishEvent))
    assert fin.subagent_session_id is not None
    sub_store = SessionStore.open(cfg.sessions_dir, fin.subagent_session_id)
    sub_tr = next(ev for ev in sub_store.events if isinstance(ev, ToolResultEvent))
    assert sub_tr.status == "denied"
    assert "denied by policy" in sub_tr.content


def test_config_loads_subagent_max_steps_and_cli_sessions_all(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """config.toml 支持 [runtime].subagent_max_steps；oimate sessions 默认隐藏子代理，--all 显示"""
    home = tmp_path / ".oimate"
    home.mkdir()
    (home / "config.toml").write_text("[runtime]\nsubagent_max_steps = 12\n", encoding="utf-8")
    cfg = load_config(oimate_home=home)
    assert cfg.subagent_max_steps == 12

    # 校验 CLI parse_args 与 sessions --all 过滤行为
    assert cli.parse_args(["sessions"]).all is False
    assert cli.parse_args(["sessions", "--all"]).all is True

    parent_store = SessionStore.create(cfg.sessions_dir, session_id="20261205-101000-main")
    parent_store.append(
        SessionStartEvent(
            sequence=1,
            session_id=parent_store.session_id,
            workspace=str(tmp_path),
            model="test-model",
            system_prompt="sys",
            prefix_hash="0123456789abcdef",
            session_kind="interactive",
        )
    )
    sub_store = SessionStore.create(cfg.sessions_dir, session_id="20261205-101001-child")
    sub_store.append(
        SessionStartEvent(
            sequence=1,
            session_id=sub_store.session_id,
            workspace=str(tmp_path),
            model="test-model",
            system_prompt="sys",
            prefix_hash="fedcba9876543210",
            session_kind="subagent",
            parent_session_id=parent_store.session_id,
            parent_call_id="c1",
            subagent_label="Check config",
        )
    )

    monkeypatch.setenv("OIMATE_HOME", str(home))
    assert [s.session_id for s in list_sessions(cfg.sessions_dir)] == ["20261205-101000-main"]
    assert len(list_sessions(cfg.sessions_dir, include_subagents=True)) == 2


async def test_terminal_ui_renders_subagent_summary_line(tmp_path: Path) -> None:
    """TerminalUI 在非交互与终端输出下清晰渲染 subagent 调用标签、步数与 Token 摘要"""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "doc.txt").write_text("ok\n", encoding="utf-8")

    cfg = _make_config(tmp_path)
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="subagent",
                        arguments={"task": "Read doc.txt", "label": "Doc check"},
                    )
                ],
                usage=TokenUsage(uncached_input_tokens=30, output_tokens=5),
            ),
            MockTurn(
                content="doc.txt says ok.",
                usage=TokenUsage(uncached_input_tokens=20, output_tokens=8),
            ),
            MockTurn(
                content="All good.",
                usage=TokenUsage(uncached_input_tokens=25, output_tokens=4),
            ),
        ]
    )
    registry = ToolRegistry([ReadFileTool(), SubagentTool(config=cfg)])
    store = SessionStore.create(cfg.sessions_dir, session_id="20261205-102000-ui")
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=ws,
        config=cfg,
    )

    buf = io.StringIO()
    ui = TerminalUI(console=Console(file=buf, color_system=None, width=200))
    await ui._run_single_turn(loop, "Check doc")
    rendered = buf.getvalue()
    assert "⚙ subagent" in rendered
    assert "[Doc check]" in rendered
    assert "1 steps" in rendered
    assert "doc.txt says ok." in rendered

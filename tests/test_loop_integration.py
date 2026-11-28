"""AgentLoop 集成测试：多步工具调用、恢复会话、拒绝授权与中断补写"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

from oimate.config import Config
from oimate.core.context import compute_prefix_hash, project_messages
from oimate.core.loop import AgentLoop, TurnDoneEvent
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse, Gatekeeper
from oimate.providers.base import TokenUsage, ToolCall
from oimate.session.events import AssistantMessageEvent, SessionStartEvent, ToolResultEvent
from oimate.session.store import SPILL_WRAP_WIDTH, SessionStore
from oimate.tools.base import ToolContext, ToolRegistry
from oimate.tools.filesystem import ReadFileTool
from oimate.tools.shell import ShellTool
from tests.mock_provider import MockModelAdapter, MockTurn


def _make_config(tmp_path: Path) -> Config:
    return Config(oimate_home=tmp_path / ".oimate", max_steps=10, shell_timeout_s=10)


async def test_agent_loop_multi_step_read_shell_and_resume(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "hello.txt").write_text("OIMate M1 works!", encoding="utf-8")

    cfg = _make_config(tmp_path)
    store = SessionStore.create(cfg.sessions_dir, session_id="20261121-120000-test01")
    registry = ToolRegistry([ReadFileTool(), ShellTool()])

    async def allow_once(_req: ApprovalRequest) -> ApprovalResponse:
        return "once"

    provider = MockModelAdapter(
        [
            MockTurn(
                reasoning="Let me read hello.txt first.",
                tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "hello.txt"})],
                usage=TokenUsage(uncached_input_tokens=100, cache_read_tokens=0, output_tokens=20),
            ),
            MockTurn(
                tool_calls=[
                    ToolCall(id="c2", name="shell", arguments={"command": "echo verified"})
                ],
                usage=TokenUsage(uncached_input_tokens=50, cache_read_tokens=100, output_tokens=15),
            ),
            MockTurn(
                content="Read hello.txt and verified shell output.",
                usage=TokenUsage(uncached_input_tokens=50, cache_read_tokens=150, output_tokens=12),
            ),
        ]
    )

    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=allow_once),
        workspace=workspace,
        config=cfg,
    )

    emitted = [ev async for ev in loop.run_turn("Inspect hello.txt and run echo")]
    done = [ev for ev in emitted if isinstance(ev, TurnDoneEvent)]
    assert len(done) == 1
    assert done[0].steps == 3
    assert done[0].usage == TokenUsage(
        uncached_input_tokens=200,
        cache_read_tokens=250,
        cache_write_tokens=0,
        output_tokens=47,
    )
    assert done[0].usage.prompt_tokens == 450

    # 检查连续 3 次模型调用中，系统提示词与工具定义的静态前缀哈希完全没变
    start_ev = store.events[0]
    assert isinstance(start_ev, SessionStartEvent)
    hashes = {
        compute_prefix_hash(req.messages[0].content, req.tools)
        for req in provider.recorded_requests
    }
    assert hashes == {start_ev.prefix_hash}

    # 从磁盘重新打开会话并继续下一轮对话
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    provider2 = MockModelAdapter(
        [
            MockTurn(
                content="Continuing from resumed session.",
                usage=TokenUsage(uncached_input_tokens=40, cache_read_tokens=200, output_tokens=10),
            )
        ]
    )
    loop2 = AgentLoop(
        provider=provider2,
        store=reopened,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=allow_once),
        workspace=workspace,
        config=cfg,
    )
    emitted2 = [ev async for ev in loop2.run_turn("What did we check?")]
    assert any(isinstance(ev, TurnDoneEvent) for ev in emitted2)
    # 恢复后发给模型的请求里，必须包含上一轮工具的执行结果
    sent_msgs = provider2.recorded_requests[0].messages
    assert any("OIMate M1 works!" in m.content for m in sent_msgs if m.role == "tool")
    assert any("verified" in m.content for m in sent_msgs if m.role == "tool")


async def test_agent_loop_pairs_denied_tool_result(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = _make_config(tmp_path)
    store = SessionStore.create(cfg.sessions_dir, session_id="deny-test")
    registry = ToolRegistry([ReadFileTool(), ShellTool()])

    async def deny_all(_req: ApprovalRequest) -> ApprovalResponse:
        return "deny"

    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[ToolCall(id="c_deny", name="shell", arguments={"command": "ls"})],
            ),
            MockTurn(content="Understood, shell was denied."),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=deny_all),
        workspace=workspace,
        config=cfg,
    )
    _ = [ev async for ev in loop.run_turn("List files")]

    results = [e for e in store.events if isinstance(e, ToolResultEvent)]
    assert len(results) == 1
    assert results[0].call_id == "c_deny"
    assert results[0].status == "denied"
    assert results[0].is_error is True


async def test_agent_loop_cancellation_backfills_all_pending_tool_results(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = _make_config(tmp_path)
    store = SessionStore.create(cfg.sessions_dir, session_id="cancel-test")
    registry = ToolRegistry([ReadFileTool(), ShellTool()])

    started = asyncio.Event()

    async def slow_approve(_req: ApprovalRequest) -> ApprovalResponse:
        started.set()
        await asyncio.sleep(10)
        return "once"

    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(id="c1", name="shell", arguments={"command": "echo 1"}),
                    ToolCall(id="c2", name="shell", arguments={"command": "echo 2"}),
                ],
            )
        ]
    )
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=slow_approve),
        workspace=workspace,
        config=cfg,
    )

    async def drive() -> None:
        async for _ in loop.run_turn("Run two commands"):
            pass

    task = asyncio.create_task(drive())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 重读磁盘日志：c1 和 c2 都必须已成对补写 cancelled 状态的 ToolResultEvent
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    asst_calls = [
        tc.id
        for e in reopened.events
        if isinstance(e, AssistantMessageEvent)
        for tc in e.tool_calls
    ]
    res_ids = [e.call_id for e in reopened.events if isinstance(e, ToolResultEvent)]
    assert asst_calls == ["c1", "c2"]
    assert res_ids == ["c1", "c2"]
    assert all(
        e.status == "cancelled" for e in reopened.events if isinstance(e, ToolResultEvent)
    )
    # 重新拼装出的消息里，tool_call 和 tool 结果必须一一配对
    projected = project_messages(reopened.events)
    tool_msgs = [m for m in projected if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs] == ["c1", "c2"]


async def test_agent_loop_spills_long_shell_output_and_skips_read_file(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    big_doc = workspace / "doc.txt"
    big_doc.write_text(
        "\n".join(f"row-{i:03d}-" + ("b" * 30) for i in range(1, 41)),
        encoding="utf-8",
    )

    cfg = Config(
        oimate_home=tmp_path / ".oimate",
        max_steps=10,
        shell_timeout_s=10,
        max_tool_output_chars=500,
    )
    store = SessionStore.create(cfg.sessions_dir, session_id="spill-loop-test")
    registry = ToolRegistry([ReadFileTool(), ShellTool()])

    async def allow_once(_req: ApprovalRequest) -> ApprovalResponse:
        return "once"

    long_cmd = (
        "python3 -c \"print('HEAD_MARK'); print('M' * 2500); print('TAIL_MARK')\""
    )
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(id="c_short", name="shell", arguments={"command": "echo short_ok"}),
                    ToolCall(id="c_long", name="shell", arguments={"command": long_cmd}),
                    ToolCall(id="c_read", name="read_file", arguments={"path": "doc.txt"}),
                ]
            ),
            MockTurn(content="Done inspecting outputs."),
        ]
    )

    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=allow_once),
        workspace=workspace,
        config=cfg,
    )
    _ = [ev async for ev in loop.run_turn("Run commands and read doc")]

    results = {e.call_id: e for e in store.events if isinstance(e, ToolResultEvent)}

    # 1) 未超阈值的 shell 输出不落盘
    assert results["c_short"].artifact_path is None
    assert "short_ok" in results["c_short"].content

    # 2) 超阈值的 shell 输出落盘，上下文保留首尾片段与文件路径
    long_ev = results["c_long"]
    assert long_ev.artifact_path is not None
    artifact = Path(long_ev.artifact_path)
    assert artifact.is_file()
    assert len(long_ev.content) <= cfg.max_tool_output_chars
    assert "HEAD_MARK" in long_ev.content
    assert "TAIL_MARK" in long_ev.content
    assert str(artifact) in long_ev.content

    # 落盘文件中超长单行已折行，可用 read_file 完整分页读出且不触发单行截断
    spilled_lines = artifact.read_text(encoding="utf-8").splitlines()
    assert all(len(line) <= SPILL_WRAP_WIDTH for line in spilled_lines)
    read_back = await ReadFileTool().execute(
        {"path": str(artifact)},
        ctx=ToolContext(workspace=workspace, max_output_chars=12_000),
    )
    assert not read_back.is_error
    assert "[line truncated:" not in read_back.content
    assert "HEAD_MARK" in read_back.content and "TAIL_MARK" in read_back.content

    # 3) read_file 超长时自行分页，不触发落盘
    read_ev = results["c_read"]
    assert read_ev.artifact_path is None
    assert "Continue with read_file" in read_ev.content

    # 4) resume 后投影出的消息与原会话逐字节一致
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    assert project_messages(reopened.events) == project_messages(store.events)


def test_layer_dependency_boundaries() -> None:
    """检查各层依赖边界：L1 不能依赖 L0/L2/L3；L2 不能导入 ui、rich 或 prompt_toolkit"""
    src_root = Path(__file__).resolve().parent.parent / "src" / "oimate"

    def imported_modules(py_file: Path) -> set[str]:
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mods.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module)
        return mods

    for path in (src_root / "tools").glob("*.py"):
        mods = imported_modules(path)
        for forbidden in ("oimate.providers", "oimate.core", "oimate.session", "oimate.ui"):
            assert not any(m.startswith(forbidden) for m in mods), f"{path} imports {forbidden}"

    for layer_dir in ("core", "session", "policy"):
        for path in (src_root / layer_dir).glob("*.py"):
            mods = imported_modules(path)
            for forbidden in ("oimate.ui", "rich", "prompt_toolkit"):
                assert not any(
                    m == forbidden or m.startswith(forbidden + ".") for m in mods
                ), f"{path} violates L2 zero-UI rule by importing {forbidden}"

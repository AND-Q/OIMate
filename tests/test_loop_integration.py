"""Integration tests for M1 AgentLoop: multi-turn tools, resume, denial, cancellation."""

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
from oimate.providers.mock import MockModelAdapter, MockTurn
from oimate.session.events import AssistantMessageEvent, SessionStartEvent, ToolResultEvent
from oimate.session.store import SessionStore
from oimate.tools.base import ToolRegistry
from oimate.tools.filesystem import ReadFileTool
from oimate.tools.shell import ShellTool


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
                usage=TokenUsage(input_tokens=100, cache_read_tokens=0, output_tokens=20),
            ),
            MockTurn(
                tool_calls=[
                    ToolCall(id="c2", name="shell", arguments={"command": "echo verified"})
                ],
                usage=TokenUsage(input_tokens=150, cache_read_tokens=100, output_tokens=15),
            ),
            MockTurn(
                content="Read hello.txt and verified shell output.",
                usage=TokenUsage(input_tokens=200, cache_read_tokens=150, output_tokens=12),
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
    assert done[0].usage == TokenUsage(input_tokens=450, cache_read_tokens=250, output_tokens=47)

    # Verify static prefix hash stayed byte-identical across all 3 LLM calls.
    start_ev = store.events[0]
    assert isinstance(start_ev, SessionStartEvent)
    hashes = {
        compute_prefix_hash(req.messages[0].content, req.tools)
        for req in provider.recorded_requests
    }
    assert hashes == {start_ev.prefix_hash}

    # Resume from disk and run a second turn.
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    provider2 = MockModelAdapter(
        [
            MockTurn(
                content="Continuing from resumed session.",
                usage=TokenUsage(input_tokens=240, cache_read_tokens=200, output_tokens=10),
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
    # Resumed request must include prior tool result from first session.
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

    # Reload from disk: both c1 and c2 MUST have paired cancelled ToolResultEvents.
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
    # Projected messages must contain valid tool_call -> tool pairs.
    projected = project_messages(reopened.events)
    tool_msgs = [m for m in projected if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs] == ["c1", "c2"]


def test_layer_dependency_boundaries() -> None:
    """Enforce architecture boundaries: L1 != L0/L2/L3; L2 has zero UI/rich imports."""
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

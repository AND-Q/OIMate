"""测试 L2 Pre/PostToolUse Hook 管道与 AgentLoop 串联行为"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from oimate.config import Config
from oimate.core.loop import AgentLoop, ToolFinishEvent
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse, Gatekeeper
from oimate.policy.hooks import HookContext, HookPipeline, PreToolDecision
from oimate.providers.base import ToolCall
from oimate.session.events import ApprovalEvent, ToolResultEvent
from oimate.session.store import SessionStore
from oimate.tools.base import RiskLevel, ToolContext, ToolRegistry, ToolResult
from oimate.tools.filesystem import ReadFileTool
from oimate.tools.shell import ShellTool
from tests.mock_provider import MockModelAdapter, MockTurn


class _RecordingPreHook:
    def __init__(
        self,
        name: str,
        trace: list[str],
        *,
        block_reason: str | None = None,
    ) -> None:
        self.name = name
        self._trace = trace
        self._block_reason = block_reason

    def pre_tool_use(self, call: ToolCall, ctx: HookContext) -> PreToolDecision:
        self._trace.append(f"pre:{self.name}:{call.name}")
        if self._block_reason is not None:
            return PreToolDecision.block(self._block_reason)
        return PreToolDecision.allow()


class _RecordingPostHook:
    def __init__(self, name: str, trace: list[str], suffix: str) -> None:
        self.name = name
        self._trace = trace
        self._suffix = suffix

    def post_tool_use(
        self,
        call: ToolCall,
        result: ToolResult,
        ctx: HookContext,
    ) -> ToolResult:
        self._trace.append(f"post:{self.name}:{call.name}")
        return replace(result, content=result.content + self._suffix)


class _RecordingTool:
    name: str = "demo_tool"
    description: str = "demo"
    parameters: dict[str, Any] = {"type": "object", "properties": {}}
    risk_level: RiskLevel = "write"

    def __init__(self, trace: list[str]) -> None:
        self._trace = trace

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        self._trace.append("execute:demo_tool")
        return ToolResult(content="raw_output")


def test_hook_pipeline_pre_short_circuits_and_post_chains(tmp_path: Path) -> None:
    trace: list[str] = []
    pipeline = HookPipeline(
        pre_hooks=[
            _RecordingPreHook("first", trace),
            _RecordingPreHook("blocker", trace, block_reason="not allowed"),
            _RecordingPreHook("never_runs", trace),
        ],
        post_hooks=[
            _RecordingPostHook("p1", trace, "|A"),
            _RecordingPostHook("p2", trace, "|B"),
        ],
    )
    ctx = HookContext(
        workspace=tmp_path,
        session_outputs_dir=tmp_path / "outputs",
        oimate_home=tmp_path / ".oimate",
        events=(),
    )
    call = ToolCall(id="c1", name="read_file", arguments={"path": "a.txt"})

    pre = pipeline.run_pre(call, ctx)
    assert not pre.allowed
    assert pre.hook_name == "blocker"
    assert pre.reason == "not allowed"
    assert trace == ["pre:first:read_file", "pre:blocker:read_file"]

    post = pipeline.run_post(call, ToolResult(content="base"), ctx)
    assert post.content == "base|A|B"
    assert trace[-2:] == ["post:p1:read_file", "post:p2:read_file"]


async def test_loop_executes_pre_gatekeeper_execute_post_in_order(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate", max_steps=5)
    store = SessionStore.create(cfg.sessions_dir, session_id="hook-order")
    trace: list[str] = []

    async def approve(req: ApprovalRequest) -> ApprovalResponse:
        trace.append(f"gatekeeper:{req.tool_name}")
        return "once"

    hooks = HookPipeline(
        pre_hooks=[_RecordingPreHook("guard", trace)],
        post_hooks=[_RecordingPostHook("redact", trace, " [post]")],
    )
    provider = MockModelAdapter(
        [
            MockTurn(tool_calls=[ToolCall(id="c1", name="demo_tool", arguments={})]),
            MockTurn(content="done"),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=ToolRegistry([_RecordingTool(trace)]),
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=approve),
        workspace=workspace,
        config=cfg,
        hooks=hooks,
    )

    emitted = [ev async for ev in loop.run_turn("run demo")]
    assert trace == [
        "pre:guard:demo_tool",
        "gatekeeper:demo_tool",
        "execute:demo_tool",
        "post:redact:demo_tool",
    ]

    # 验证 PostToolUse 改写后的内容同时进入了 UI 事件、数据库与下一轮发给模型的消息
    finishes = [ev for ev in emitted if isinstance(ev, ToolFinishEvent)]
    assert len(finishes) == 1
    assert finishes[0].content == "raw_output [post]"

    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    results = [e for e in reopened.events if isinstance(e, ToolResultEvent)]
    assert len(results) == 1
    assert results[0].content == "raw_output [post]"

    second_req_tools = [m for m in provider.recorded_requests[1].messages if m.role == "tool"]
    assert second_req_tools[0].content == "raw_output [post]"


async def test_pre_hook_block_skips_gatekeeper_and_pairs_tool_result(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate", max_steps=5)
    store = SessionStore.create(cfg.sessions_dir, session_id="hook-block")
    trace: list[str] = []

    async def should_not_prompt(req: ApprovalRequest) -> ApprovalResponse:
        trace.append(f"gatekeeper:{req.tool_name}")
        return "once"

    hooks = HookPipeline(
        pre_hooks=[_RecordingPreHook("boundary", trace, block_reason="outside workspace")],
        post_hooks=[_RecordingPostHook("post", trace, " [post]")],
    )
    provider = MockModelAdapter(
        [
            MockTurn(tool_calls=[ToolCall(id="c_blk", name="shell", arguments={"command": "ls"})]),
            MockTurn(content="blocked gracefully"),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=ToolRegistry([ReadFileTool(), ShellTool()]),
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=should_not_prompt),
        workspace=workspace,
        config=cfg,
        hooks=hooks,
    )

    _ = [ev async for ev in loop.run_turn("run shell")]

    # PreToolUse 拦截后既不能触发 Gatekeeper 弹窗，也不能触发 PostToolUse
    assert trace == ["pre:boundary:shell"]
    assert not any(isinstance(e, ApprovalEvent) for e in store.events)

    # 必须补写配对的 ToolResultEvent 并回传给下一轮模型
    results = [e for e in store.events if isinstance(e, ToolResultEvent)]
    assert len(results) == 1
    assert results[0].call_id == "c_blk"
    assert results[0].status == "denied"
    assert results[0].is_error is True
    assert "boundary" in results[0].content
    assert "outside workspace" in results[0].content

    second_req_tools = [m for m in provider.recorded_requests[1].messages if m.role == "tool"]
    assert second_req_tools[0].tool_call_id == "c_blk"
    assert "outside workspace" in second_req_tools[0].content

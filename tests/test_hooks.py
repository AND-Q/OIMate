"""测试 L2 Pre/PostToolUse Hook 管道与 AgentLoop 串联行为"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from oimate.config import Config
from oimate.core.loop import AgentLoop, ToolFinishEvent
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse, Gatekeeper
from oimate.policy.hooks import HookContext, HookPipeline, PathSafetyHook, PreToolDecision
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


def test_path_safety_hook_allows_ordinary_reads_and_blocks_sensitive_paths(
    tmp_path: Path,
) -> None:
    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ssh_key = ssh_dir / "id_rsa"
    ssh_key.write_text("PRIVATE", encoding="utf-8")

    downloads = fake_home / "Downloads"
    downloads.mkdir()
    outside_note = downloads / "report.md"
    outside_note.write_text("# report", encoding="utf-8")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".env").write_text("SECRET=1", encoding="utf-8")
    (workspace / ".env.example").write_text("SECRET=", encoding="utf-8")
    escape_link = workspace / "link_to_key"
    escape_link.symlink_to(ssh_key)

    oimate_home = tmp_path / ".oimate"
    outputs_dir = oimate_home / "sessions" / "s1" / "outputs"
    outputs_dir.mkdir(parents=True)
    spilled = outputs_dir / "c1.txt"
    spilled.write_text("full output", encoding="utf-8")

    ctx = HookContext(
        workspace=workspace,
        session_outputs_dir=outputs_dir,
        oimate_home=oimate_home,
        events=(),
    )
    hook = PathSafetyHook(home_dir=fake_home, case_insensitive=True)

    # 工作区外普通文件、.env.example 与当前会话 outputs 只读均应放行
    assert hook.pre_tool_use(
        ToolCall(id="1", name="read_file", arguments={"path": str(outside_note)}), ctx
    ).allowed
    assert hook.pre_tool_use(
        ToolCall(id="2", name="read_file", arguments={"path": ".env.example"}), ctx
    ).allowed
    assert hook.pre_tool_use(
        ToolCall(id="3", name="read_file", arguments={"path": str(spilled)}), ctx
    ).allowed

    # ~/.ssh、大小写绕过 ~/.SSH、指向 ~/.ssh 的软链接、.env 与 /dev/zero 全部拦截
    for bad_path in (
        str(ssh_key),
        str(fake_home / ".SSH" / "id_rsa"),
        "link_to_key",
        ".env",
        ".ENV.local",
        "/dev/zero",
        "/proc/self/environ",
    ):
        verdict = hook.pre_tool_use(
            ToolCall(id="x", name="read_file", arguments={"path": bad_path}), ctx
        )
        assert not verdict.allowed, f"expected blocked for {bad_path}"
        assert verdict.hook_name == "path_safety"

    # 禁止向系统敏感目录及 OIMate 自身配置/会话库写入
    for bad_write in (
        "/etc/hosts",
        "/private/etc/hosts",
        str(oimate_home / "config.toml"),
        str(oimate_home / "sessions" / "sessions.db"),
        str(spilled),
    ):
        verdict = hook.pre_tool_use(
            ToolCall(id="w", name="write_file", arguments={"path": bad_write}), ctx
        )
        assert not verdict.allowed, f"expected write blocked for {bad_write}"

    # 专用 memory / save_skill 工具严格限定在对应子目录
    assert hook.pre_tool_use(
        ToolCall(id="m1", name="memory_write", arguments={"path": "notes.md"}), ctx
    ).allowed
    assert not hook.pre_tool_use(
        ToolCall(id="m2", name="memory_write", arguments={"path": "../config.toml"}), ctx
    ).allowed
    assert hook.pre_tool_use(
        ToolCall(id="s1", name="save_skill", arguments={"path": "demo/SKILL.md"}), ctx
    ).allowed
    assert not hook.pre_tool_use(
        ToolCall(id="s2", name="save_skill", arguments={"path": "../../evil.md"}), ctx
    ).allowed


async def test_agent_loop_blocks_ssh_read_and_allows_outside_ordinary_file(
    tmp_path: Path,
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".ssh").mkdir(parents=True)
    ssh_key = fake_home / ".ssh" / "id_rsa"
    ssh_key.write_text("TOP_SECRET_KEY", encoding="utf-8")

    outside_doc = fake_home / "Downloads" / "memo.txt"
    outside_doc.parent.mkdir(parents=True)
    outside_doc.write_text("hello from downloads", encoding="utf-8")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate", max_steps=5)
    store = SessionStore.create(cfg.sessions_dir, session_id="path-safety-loop")

    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(id="c_ssh", name="read_file", arguments={"path": str(ssh_key)}),
                    ToolCall(id="c_ok", name="read_file", arguments={"path": str(outside_doc)}),
                ]
            ),
            MockTurn(content="Read memo.txt; ssh key was blocked."),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=ToolRegistry([ReadFileTool(), ShellTool()]),
        gatekeeper=Gatekeeper(cfg.policy),
        hooks=HookPipeline(pre_hooks=[PathSafetyHook(home_dir=fake_home)]),
        workspace=workspace,
        config=cfg,
    )

    _ = [ev async for ev in loop.run_turn("read both files")]

    results = [e for e in store.events if isinstance(e, ToolResultEvent)]
    assert len(results) == 2
    assert results[0].call_id == "c_ssh"
    assert results[0].status == "denied"
    assert "TOP_SECRET_KEY" not in results[0].content
    assert results[1].call_id == "c_ok"
    assert results[1].status == "ok"
    assert "hello from downloads" in results[1].content

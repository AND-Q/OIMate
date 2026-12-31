"""AgentLoop 集成测试：多步工具调用、恢复会话、拒绝授权与中断补写"""

from __future__ import annotations

import ast
import asyncio
import os
from pathlib import Path

import pytest

from oimate.config import Config
from oimate.core.context import (
    COMPACTION_SUMMARY_ACK,
    COMPACTION_SUMMARY_HEADER,
    compute_prefix_hash,
    project_messages,
)
from oimate.core.loop import (
    AgentLoop,
    CompactionNoticeEvent,
    ToolApprovalEvent,
    ToolFinishEvent,
    TurnDoneEvent,
    TurnErrorEvent,
)
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse, Gatekeeper
from oimate.policy.reviewer import AutoReviewer
from oimate.providers.base import TokenUsage, ToolCall
from oimate.session.events import (
    ApprovalEvent,
    AssistantMessageEvent,
    CompactionEvent,
    ErrorEvent,
    SessionStartEvent,
    ToolResultEvent,
)
from oimate.session.store import SPILL_WRAP_WIDTH, SessionStore
from oimate.tools.base import RiskLevel, ToolContext, ToolRegistry, ToolResult
from oimate.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from oimate.tools.memory import MemoryTool
from oimate.tools.shell import ShellTool
from oimate.tools.skills import LoadSkillTool, SaveSkillTool, render_skill_markdown
from oimate.tools.todo import TodoWriteTool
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


async def test_agent_loop_read_before_write_staleness_and_resume(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "target.txt"
    target.write_text("alpha = 1\nbeta = 2\ngamma = 3\n", encoding="utf-8")

    cfg = _make_config(tmp_path)
    store = SessionStore.create(cfg.sessions_dir, session_id="20261129-130000-rbw01")
    registry = ToolRegistry([ReadFileTool(), WriteFileTool(), EditFileTool(), ShellTool()])

    approval_calls: list[str] = []

    async def allow_once(req: ApprovalRequest) -> ApprovalResponse:
        approval_calls.append(req.call_id)
        return "once"

    provider = MockModelAdapter(
        [
            # 1) 仅用 shell cat 看过文件，未调 read_file：edit_file 与 write_file 都应被拦截
            MockTurn(
                tool_calls=[
                    ToolCall(id="c_cat", name="shell", arguments={"command": "cat target.txt"}),
                    ToolCall(
                        id="c_blind_edit",
                        name="edit_file",
                        arguments={
                            "path": "target.txt",
                            "old_string": "alpha = 1",
                            "new_string": "alpha = 10",
                        },
                    ),
                    ToolCall(
                        id="c_blind_write",
                        name="write_file",
                        arguments={"path": "target.txt", "content": "replaced"},
                    ),
                    # 新建文件不受写前必读限制
                    ToolCall(
                        id="c_new_file",
                        name="write_file",
                        arguments={"path": "brand_new.txt", "content": "fresh"},
                    ),
                ]
            ),
            # 2) read_file 只读第 1-2 行：允许本会话连续两次 edit_file，但拒绝 write_file 整文件覆写
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="c_read_part",
                        name="read_file",
                        arguments={"path": "target.txt", "start_line": 1, "end_line": 2},
                    ),
                    ToolCall(
                        id="c_edit_1",
                        name="edit_file",
                        arguments={
                            "path": "target.txt",
                            "old_string": "alpha = 1",
                            "new_string": "alpha = 10",
                        },
                    ),
                    ToolCall(
                        id="c_edit_2",
                        name="edit_file",
                        arguments={
                            "path": "target.txt",
                            "old_string": "beta = 2",
                            "new_string": "beta = 20",
                        },
                    ),
                    ToolCall(
                        id="c_write_partial",
                        name="write_file",
                        arguments={"path": "target.txt", "content": "overwrite"},
                    ),
                ]
            ),
            # 3) 完整读完后，允许 write_file 整文件覆写
            MockTurn(
                tool_calls=[
                    ToolCall(id="c_read_full", name="read_file", arguments={"path": "target.txt"}),
                    ToolCall(
                        id="c_write_full",
                        name="write_file",
                        arguments={"path": "target.txt", "content": "v2_line1\nv2_line2\n"},
                    ),
                ]
            ),
            MockTurn(content="Session 1 done."),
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
    _ = [ev async for ev in loop.run_turn("Update target")]

    results = {e.call_id: e for e in store.events if isinstance(e, ToolResultEvent)}
    # shell 看过不算读过，盲改被拦且不触发审批弹窗
    assert results["c_cat"].status == "ok"
    assert results["c_blind_edit"].is_error and "not been read" in results["c_blind_edit"].content
    assert results["c_blind_write"].is_error and "not been read" in results["c_blind_write"].content
    assert "c_blind_edit" not in approval_calls
    assert "c_blind_write" not in approval_calls

    # 新建文件放行
    assert not results["c_new_file"].is_error
    assert (workspace / "brand_new.txt").read_text(encoding="utf-8") == "fresh"

    # 局部读后连续 edit_file 不误拦，但 write_file 整文件覆写仍被拦且不弹窗
    assert not results["c_edit_1"].is_error
    assert not results["c_edit_2"].is_error
    assert results["c_write_partial"].is_error
    assert "c_write_partial" not in approval_calls

    # 完整读完后 write_file 成功
    assert not results["c_write_full"].is_error
    assert target.read_text(encoding="utf-8") == "v2_line1\nv2_line2\n"

    # 4) 模拟 oimate resume：关闭期间文件未变时可直接编辑；若被外部修改则防陈旧拦截
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    assert project_messages(reopened.events) == project_messages(store.events)

    resume_approvals: list[str] = []

    async def allow_resume(req: ApprovalRequest) -> ApprovalResponse:
        resume_approvals.append(req.call_id)
        return "once"

    resumed_provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="c_resume_ok",
                        name="edit_file",
                        arguments={
                            "path": "target.txt",
                            "old_string": "v2_line1",
                            "new_string": "v3_line1",
                        },
                    )
                ]
            ),
            MockTurn(content="Resumed edit ok."),
        ]
    )
    resumed_loop = AgentLoop(
        provider=resumed_provider,
        store=reopened,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=allow_resume),
        workspace=workspace,
        config=cfg,
    )
    _ = [ev async for ev in resumed_loop.run_turn("Edit after resume")]
    assert target.read_text(encoding="utf-8") == "v3_line1\nv2_line2\n"

    # 外部进程在关闭期间改写文件，再次 resume 必须识别并拒绝，重读后恢复可编辑
    target.write_text("external_edit\nv2_line2\n", encoding="utf-8")
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    reopened2 = SessionStore.open(cfg.sessions_dir, store.session_id)
    stale_approvals: list[str] = []

    async def allow_stale(req: ApprovalRequest) -> ApprovalResponse:
        stale_approvals.append(req.call_id)
        return "once"

    stale_provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="c_stale_edit",
                        name="edit_file",
                        arguments={
                            "path": "target.txt",
                            "old_string": "v2_line2",
                            "new_string": "v3_line2",
                        },
                    )
                ]
            ),
            MockTurn(
                tool_calls=[
                    ToolCall(id="c_reread", name="read_file", arguments={"path": "target.txt"}),
                    ToolCall(
                        id="c_after_reread",
                        name="edit_file",
                        arguments={
                            "path": "target.txt",
                            "old_string": "v2_line2",
                            "new_string": "v3_line2",
                        },
                    ),
                ]
            ),
            MockTurn(content="Recovered."),
        ]
    )
    stale_loop = AgentLoop(
        provider=stale_provider,
        store=reopened2,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=allow_stale),
        workspace=workspace,
        config=cfg,
    )
    _ = [ev async for ev in stale_loop.run_turn("Edit after external change")]

    results2 = {e.call_id: e for e in reopened2.events if isinstance(e, ToolResultEvent)}
    assert results2["c_stale_edit"].is_error
    assert "changed on disk" in results2["c_stale_edit"].content
    assert "c_stale_edit" not in stale_approvals
    assert not results2["c_after_reread"].is_error
    assert target.read_text(encoding="utf-8") == "external_edit\nv3_line2\n"


async def test_agent_loop_doom_loop_warns_stops_backfills_and_resets_on_write(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "app.py").write_text("value = 1\n", encoding="utf-8")

    cfg = _make_config(tmp_path)
    store = SessionStore.create(cfg.sessions_dir, session_id="20261129-195500-doom01")
    registry = ToolRegistry([ReadFileTool(), WriteFileTool(), EditFileTool(), ShellTool()])

    async def allow_once(_req: ApprovalRequest) -> ApprovalResponse:
        return "once"

    bad_edit_args = {"path": "app.py", "old_string": "not_found", "new_string": "value = 2"}
    provider = MockModelAdapter(
        [
            # 先读文件并通过第 1 次失败编辑
            MockTurn(
                tool_calls=[
                    ToolCall(id="c_read1", name="read_file", arguments={"path": "app.py"}),
                    ToolCall(id="c_fail1", name="edit_file", arguments=bad_edit_args),
                ]
            ),
            # 第 2 次失败 + 穿插一次只读成功（不应清零计数）
            MockTurn(
                tool_calls=[
                    ToolCall(id="c_fail2", name="edit_file", arguments=bad_edit_args),
                    ToolCall(id="c_read2", name="read_file", arguments={"path": "app.py"}),
                ]
            ),
            # 第 3 次失败应追加换思路警告
            MockTurn(
                tool_calls=[ToolCall(id="c_fail3", name="edit_file", arguments=bad_edit_args)]
            ),
            # 第 4 次失败继续警告
            MockTurn(
                tool_calls=[ToolCall(id="c_fail4", name="edit_file", arguments=bad_edit_args)]
            ),
            # 第 5 次失败触发熔断，同批次后续调用 c_after_stop 必须补写 cancelled 结果
            MockTurn(
                tool_calls=[
                    ToolCall(id="c_fail5", name="edit_file", arguments=bad_edit_args),
                    ToolCall(
                        id="c_after_stop", name="read_file", arguments={"path": "app.py"}
                    ),
                ]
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
    events = [ev async for ev in loop.run_turn("Fix app.py")]

    results = {e.call_id: e for e in store.events if isinstance(e, ToolResultEvent)}
    # 历史第 1、2 次失败未被改写；第 3、4 次末尾附加提醒；第 5 次附加熔断提示
    assert "[Warning:" not in results["c_fail1"].content
    assert "[Warning:" not in results["c_fail2"].content
    assert "[Warning:" in results["c_fail3"].content
    assert "[Warning:" in results["c_fail4"].content
    assert "[Doom loop detected:" in results["c_fail5"].content

    # 同批次后续调用已补写 cancelled，所有 tool_call 与 tool_result 严格成对
    assert results["c_after_stop"].status == "cancelled"
    assert results["c_after_stop"].is_error
    all_call_ids = {
        call.id
        for ev in store.events
        if isinstance(ev, AssistantMessageEvent)
        for call in ev.tool_calls
    }
    assert all_call_ids == set(results.keys())

    # 正确发出 doom_loop 错误与终止事件，且会话可无损 resume
    assert any(isinstance(e, ErrorEvent) and e.code == "doom_loop" for e in store.events)
    assert any(isinstance(e, TurnErrorEvent) and e.code == "doom_loop" for e in events)
    done_ev = [e for e in events if isinstance(e, TurnDoneEvent)][-1]
    assert done_ev.stop_reason == "doom_loop"

    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    assert project_messages(reopened.events) == project_messages(store.events)

    # 场景 2：写类工具成功应清零计数，不误伤“改代码后重跑测试”
    store2 = SessionStore.create(cfg.sessions_dir, session_id="20261129-195500-doom02")
    provider2 = MockModelAdapter(
        [
            MockTurn(tool_calls=[ToolCall(id="s1", name="shell", arguments={"command": "exit 1"})]),
            MockTurn(tool_calls=[ToolCall(id="s2", name="shell", arguments={"command": "exit 1"})]),
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments={"path": "fix.txt", "content": "fixed"},
                    )
                ]
            ),
            MockTurn(tool_calls=[ToolCall(id="s3", name="shell", arguments={"command": "exit 1"})]),
            MockTurn(tool_calls=[ToolCall(id="s4", name="shell", arguments={"command": "exit 1"})]),
            MockTurn(content="Finished after retry."),
        ]
    )
    loop2 = AgentLoop(
        provider=provider2,
        store=store2,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=allow_once),
        workspace=workspace,
        config=cfg,
    )
    events2 = [ev async for ev in loop2.run_turn("Run test and fix")]
    results2 = {e.call_id: e for e in store2.events if isinstance(e, ToolResultEvent)}
    assert "[Warning:" not in results2["s3"].content
    assert "[Warning:" not in results2["s4"].content
    done2 = [e for e in events2 if isinstance(e, TurnDoneEvent)][-1]
    assert done2.stop_reason == "stop"


async def test_auto_compaction_preserves_current_turn_read_state_and_resume(
    tmp_path: Path,
) -> None:
    """超过上下文阈值时自动压缩早期轮次，保留当前轮、写前必读状态，且 resume 后投影一致"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "notes.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")

    # 设定较小的 context_window，使第 1 轮长对话结束后在第 2 轮稳定触发 80% 自动压缩
    cfg = Config(
        oimate_home=tmp_path / ".oimate",
        context_window=900,
        compact_threshold=0.8,
        max_steps=10,
        shell_timeout_s=10,
    )
    store = SessionStore.create(cfg.sessions_dir, session_id="20261129-233500-cmp01")
    registry = ToolRegistry([ReadFileTool(), EditFileTool()])

    async def allow_once(_req: ApprovalRequest) -> ApprovalResponse:
        return "once"

    long_reply = "很长的历史分析记录" * 120
    provider = MockModelAdapter(
        [
            # 第 1 轮 step 1：读 notes.txt
            MockTurn(
                tool_calls=[ToolCall(id="r1", name="read_file", arguments={"path": "notes.txt"})]
            ),
            # 第 1 轮 step 2：产出较长回复，把上下文推高到 80% 以上
            MockTurn(content=long_reply),
            # 第 2 轮触发自动压缩：摘要调用（tools=[]）
            MockTurn(content="## 目标\n- 修改 notes.txt\n## 关键文件\n- notes.txt"),
            # 第 2 轮 step 1：基于压缩后上下文直接编辑之前读过的 notes.txt（写前必读仍应放行）
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="e1",
                        name="edit_file",
                        arguments={
                            "path": "notes.txt",
                            "old_string": "beta",
                            "new_string": "gamma",
                        },
                    )
                ]
            ),
            # 第 2 轮 step 2：最终回复
            MockTurn(content="Updated notes.txt to gamma."),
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

    # 第 1 轮不触发压缩（只有 1 轮）
    turn1_events = [ev async for ev in loop.run_turn("请先读取 notes.txt 并做详细分析")]
    assert not any(isinstance(ev, CompactionNoticeEvent) for ev in turn1_events)
    assert not any(isinstance(ev, CompactionEvent) for ev in store.events)

    # 第 2 轮触发自动压缩
    turn2_events = [ev async for ev in loop.run_turn("把 notes.txt 里的 beta 改成 gamma")]
    notices = [ev for ev in turn2_events if isinstance(ev, CompactionNoticeEvent)]
    assert len(notices) == 1
    assert notices[0].status == "compacted"
    assert notices[0].tokens_after < notices[0].tokens_before

    # 校验摘要请求不带工具，且发给主模型的压缩后请求无相邻 user 消息
    summary_req = provider.recorded_requests[2]
    assert summary_req.tools == []
    assert [m.role for m in summary_req.messages] == ["system", "user"]

    main_req = provider.recorded_requests[3]
    assert [m.role for m in main_req.messages] == ["system", "user", "assistant", "user"]
    assert COMPACTION_SUMMARY_HEADER in main_req.messages[1].content
    assert "<conversation_summary>" in main_req.messages[1].content
    assert main_req.messages[2].content == COMPACTION_SUMMARY_ACK
    assert "把 notes.txt 里的 beta 改成 gamma" in main_req.messages[3].content

    # 原始历史事件不删除，写前必读照常放行，文件内容已修改，resume 投影完全一致
    assert target.read_text(encoding="utf-8") == "alpha\ngamma\n"
    comp_events = [ev for ev in store.events if isinstance(ev, CompactionEvent)]
    assert len(comp_events) == 1
    assert any(ev.call_id == "r1" for ev in store.events if isinstance(ev, ToolResultEvent))

    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    assert project_messages(reopened.events) == project_messages(store.events)


@pytest.mark.parametrize(
    "bad_summary_turn",
    [
        MockTurn(content="   "),
        MockTurn(content="truncated summary", stop_reason="length"),
        MockTurn(error=RuntimeError("upstream 502")),
    ],
    ids=["empty", "length_truncated", "exception"],
)
async def test_auto_compaction_failure_preserves_history_and_continues_turn(
    tmp_path: Path,
    bad_summary_turn: MockTurn,
) -> None:
    """摘要失败时不写 CompactionEvent、记录 ErrorEvent 并提示，自动压缩继续用原上下文完成回答"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(
        oimate_home=tmp_path / ".oimate",
        context_window=600,
        compact_threshold=0.8,
        max_steps=5,
        shell_timeout_s=10,
    )
    store = SessionStore.create(cfg.sessions_dir, session_id="20261129-233600-cmpfail")
    provider = MockModelAdapter(
        [
            MockTurn(content="很长的旧回复内容" * 100),
            bad_summary_turn,
            MockTurn(content="Still answered with original history."),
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

    _ = [ev async for ev in loop.run_turn("第一轮提问")]
    events = [ev async for ev in loop.run_turn("第二轮提问")]

    assert not any(isinstance(ev, CompactionEvent) for ev in store.events)
    assert any(isinstance(ev, ErrorEvent) and ev.code == "compaction_failed" for ev in store.events)
    assert any(isinstance(ev, TurnErrorEvent) and ev.code == "compaction_failed" for ev in events)
    done_ev = [ev for ev in events if isinstance(ev, TurnDoneEvent)][-1]
    assert done_ev.stop_reason == "stop"


async def test_manual_compaction_skips_when_summary_not_shorter(tmp_path: Path) -> None:
    """生成的摘要不比原历史更短时，不写入 CompactionEvent 并提示跳过"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = _make_config(tmp_path)
    store = SessionStore.create(cfg.sessions_dir, session_id="20261129-233700-cmpgrow")
    provider = MockModelAdapter(
        [
            MockTurn(content="ok"),
            MockTurn(content="这是一段比原本短对话长很多的详细总结" * 20),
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

    _ = [ev async for ev in loop.run_turn("hi")]
    outcome = await loop.compact(manual=True)
    assert outcome.status == "skipped"
    assert outcome.not_shorter is True
    assert not any(isinstance(ev, CompactionEvent) for ev in store.events)


async def test_todo_write_survives_compaction_keeps_prefix_stable_and_clears_when_done(
    tmp_path: Path,
) -> None:
    """todo_write 不污染 system_prompt，压缩后保留未完成项、不破坏前缀缓存，全部完成后不再保留"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = _make_config(tmp_path)
    store = SessionStore.create(cfg.sessions_dir, session_id="20261130-011000-todocmp")

    provider = MockModelAdapter(
        [
            # 第 1 轮：提交包含已完成/进行中/待办/已取消的清单，然后给一段较长回复确保压缩能变短
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="call_todo_1",
                        name="todo_write",
                        arguments={
                            "todos": [
                                {"content": "分析需求", "status": "completed"},
                                {"content": "实现功能", "status": "in_progress"},
                                {"content": "补齐测试", "status": "pending"},
                                {"content": "废弃旧思路", "status": "cancelled"},
                            ]
                        },
                    )
                ]
            ),
            MockTurn(content="第一轮详细分析记录。" * 60),
            # 第 1 次手动压缩：摘要故意不提待办，验证 <active_todos> 由系统确定性注入
            MockTurn(
                content="## 目标\n完成重构\n\n## 已完成\n分析需求\n\n## 关键文件\n无\n\n## 待办\n无"
            ),
            # 第 2 轮：模型把剩余两项标为 completed，再给一段较长回复
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="call_todo_2",
                        name="todo_write",
                        arguments={
                            "todos": [
                                {"content": "实现功能", "status": "completed"},
                                {"content": "补齐测试", "status": "completed"},
                            ]
                        },
                    )
                ]
            ),
            MockTurn(content="第二轮已完成全部任务并验证通过。" * 60),
            # 第 2 次手动压缩：此时清单已全部完成，压缩后不应再出现 <active_todos>
            MockTurn(
                content="## 目标\n完成重构\n\n## 已完成\n全部完成\n\n## 关键文件\n无\n\n## 待办\n无"
            ),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=ToolRegistry([TodoWriteTool()]),
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=workspace,
        config=cfg,
    )

    _ = [ev async for ev in loop.run_turn("开始多步任务")]
    # system_prompt 绝不包含任务清单
    before_msgs = project_messages(store.events)
    assert "实现功能" not in before_msgs[0].content

    # 第一次压缩：只保留未完成项（in_progress + pending），不保留 completed / cancelled
    out1 = await loop.compact(manual=True)
    assert out1.status == "compacted"
    after_cmp1 = project_messages(store.events)
    summary_msg_after_cmp1 = after_cmp1[1].content
    assert "<active_todos>" in summary_msg_after_cmp1
    assert "1. [~] 实现功能" in summary_msg_after_cmp1
    assert "2. [ ] 补齐测试" in summary_msg_after_cmp1
    assert "分析需求" not in summary_msg_after_cmp1.split("<active_todos>")[1]
    assert "废弃旧思路" not in summary_msg_after_cmp1
    assert "实现功能" not in after_cmp1[0].content

    # resume 后投影结果完全一致
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    assert project_messages(reopened.events) == after_cmp1

    # 第 2 轮更新清单后，压缩点摘要消息（messages[1]）必须字节级保持不变以维持 Prefix Cache
    _ = [ev async for ev in loop.run_turn("继续完成剩余任务")]
    after_turn2 = project_messages(store.events)
    assert after_turn2[1].content == summary_msg_after_cmp1

    # 第 2 次压缩后，所有任务均已完成，不再注入 <active_todos>
    out2 = await loop.compact(manual=True)
    assert out2.status == "compacted"
    after_cmp2 = project_messages(store.events)
    assert "<active_todos>" not in after_cmp2[1].content


async def test_rules_frozen_mid_session_preserved_on_resume_and_reloaded_on_compact(
    tmp_path: Path,
) -> None:
    """AGENTS.md 在会话启动时冻结、中途与 resume 不变、压缩时重新读取（chat 模式同理）"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = _make_config(tmp_path)
    cfg.oimate_home.mkdir(parents=True, exist_ok=True)

    global_rule = cfg.oimate_home / "AGENTS.md"
    ws_rule = workspace / "AGENTS.md"
    global_rule.write_text("GLOBAL_RULE_V1", encoding="utf-8")
    ws_rule.write_text("WORKSPACE_RULE_V1", encoding="utf-8")

    store = SessionStore.create(cfg.sessions_dir, session_id="rules-lifecycle")
    provider = MockModelAdapter(
        [
            MockTurn(content="第一轮较长的助手回复内容，用于让后续手动压缩确实缩短上下文" * 15),
            MockTurn(content="第二轮较长的助手回复内容，用于验证会话中途不重读磁盘规则" * 15),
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

    _ = [ev async for ev in loop.run_turn("第一轮提问")]
    start_ev = store.events[0]
    assert isinstance(start_ev, SessionStartEvent)
    assert start_ev.rule_files == [str(global_rule.resolve()), str(ws_rule.resolve())]
    assert loop.active_rule_files() == start_ev.rule_files
    sys_turn1 = provider.recorded_requests[0].messages[0].content
    assert "GLOBAL_RULE_V1" in sys_turn1
    assert "WORKSPACE_RULE_V1" in sys_turn1

    # 会话中途修改磁盘上的 AGENTS.md，第 2 轮必须沿用冻结的系统提示词与 prefix_hash
    ws_rule.write_text("WORKSPACE_RULE_V2", encoding="utf-8")
    _ = [ev async for ev in loop.run_turn("第二轮提问")]
    sys_turn2 = provider.recorded_requests[1].messages[0].content
    assert sys_turn2 == sys_turn1
    assert "WORKSPACE_RULE_V2" not in sys_turn2

    # resume 恢复后同样不重读磁盘，继续使用冻结的规则与 rule_files
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    provider2 = MockModelAdapter(
        [
            MockTurn(content="第三轮恢复后的助手回复内容" * 12),
            MockTurn(content="## 摘要\n- 前三轮已完成"),
            MockTurn(content="第四轮已按新规则执行"),
        ]
    )
    loop2 = AgentLoop(
        provider=provider2,
        store=reopened,
        registry=ToolRegistry([]),
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=workspace,
        config=cfg,
    )
    assert loop2.active_rule_files() == start_ev.rule_files
    _ = [ev async for ev in loop2.run_turn("第三轮提问")]
    assert provider2.recorded_requests[0].messages[0].content == sys_turn1

    # 压缩时重新读取磁盘，新的 WORKSPACE_RULE_V2 进入 CompactionEvent 并生效
    outcome = await loop2.compact(manual=True)
    assert outcome.status == "compacted"
    comp_ev = [ev for ev in reopened.events if isinstance(ev, CompactionEvent)][-1]
    assert "WORKSPACE_RULE_V2" in comp_ev.system_prompt
    assert "WORKSPACE_RULE_V1" not in comp_ev.system_prompt
    assert comp_ev.prefix_hash != start_ev.prefix_hash
    assert comp_ev.rule_files == [str(global_rule.resolve()), str(ws_rule.resolve())]

    _ = [ev async for ev in loop2.run_turn("第四轮提问")]
    sys_turn4 = provider2.recorded_requests[-1].messages[0].content
    assert "WORKSPACE_RULE_V2" in sys_turn4
    assert "GLOBAL_RULE_V1" in sys_turn4


async def test_memory_lifecycle_frozen_mid_session_and_reloaded_on_compact(
    tmp_path: Path,
) -> None:
    """长期记忆在启动时全文冻结，会话中 memory 工具仅写盘不改前缀，压缩后进入新上下文"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = _make_config(tmp_path)
    cfg.memory_dir.mkdir(parents=True, exist_ok=True)
    (cfg.memory_dir / "USER.md").write_text("- User prefers Chinese.\n", encoding="utf-8")

    store = SessionStore.create(cfg.sessions_dir, session_id="memory-lifecycle")
    memory_tool = MemoryTool(memory_dir=cfg.memory_dir)

    async def allow_once(_req: ApprovalRequest) -> ApprovalResponse:
        return "once"

    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="m1",
                        name="memory",
                        arguments={
                            "action": "add",
                            "target": "memory",
                            "content": "Repo uses uv and pytest for testing.",
                        },
                    )
                ]
            ),
            MockTurn(content="已经把测试约定写入长期记忆，并附上一段较长的说明以便后续压缩" * 15),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=ToolRegistry([memory_tool]),
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=allow_once),
        workspace=workspace,
        config=cfg,
    )

    _ = [ev async for ev in loop.run_turn("记住我们用 uv 和 pytest")]
    start_ev = store.events[0]
    assert isinstance(start_ev, SessionStartEvent)
    assert start_ev.memory_summary == ["USER.md (23/1,500)"]
    assert loop.active_memory_summary() == ["USER.md (23/1,500)"]

    # 同轮写入 MEMORY.md 后，磁盘文件已更新，但模型第 2 步看到的 system_prompt 与 prefix_hash 不变
    assert "Repo uses uv and pytest for testing." in (cfg.memory_dir / "MEMORY.md").read_text(
        encoding="utf-8"
    )
    sys_step1 = provider.recorded_requests[0].messages[0].content
    sys_step2 = provider.recorded_requests[1].messages[0].content
    assert "User prefers Chinese." in sys_step1
    assert "Repo uses uv and pytest" not in sys_step1
    assert sys_step2 == sys_step1

    # resume 后不重新读盘，沿用启动时冻结的记忆摘要与系统提示词
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    provider2 = MockModelAdapter(
        [
            MockTurn(content="第二轮普通回复内容，继续保持较长上下文用于压缩" * 12),
            MockTurn(content="## 摘要\n- 已记录测试约定"),
            MockTurn(content="第三轮已看到新记忆"),
        ]
    )
    loop2 = AgentLoop(
        provider=provider2,
        store=reopened,
        registry=ToolRegistry([memory_tool]),
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=allow_once),
        workspace=workspace,
        config=cfg,
    )
    assert loop2.active_memory_summary() == ["USER.md (23/1,500)"]
    _ = [ev async for ev in loop2.run_turn("继续")]
    assert provider2.recorded_requests[0].messages[0].content == sys_step1

    # 压缩后重新读取磁盘，新写入的 MEMORY.md 进入 CompactionEvent 与下一轮 system_prompt
    outcome = await loop2.compact(manual=True)
    assert outcome.status == "compacted"
    comp_ev = [ev for ev in reopened.events if isinstance(ev, CompactionEvent)][-1]
    assert "Repo uses uv and pytest for testing." in comp_ev.system_prompt
    assert comp_ev.prefix_hash != start_ev.prefix_hash
    assert len(comp_ev.memory_summary) == 2
    assert loop2.active_memory_summary() == comp_ev.memory_summary

    _ = [ev async for ev in loop2.run_turn("现在记得测试约定了吗")]
    assert "Repo uses uv and pytest for testing." in (
        provider2.recorded_requests[-1].messages[0].content
    )


async def test_skills_index_frozen_on_demand_load_save_and_compact_refresh(
    tmp_path: Path,
) -> None:
    """Skills 启动时仅注入索引，chat 不注入，save_skill 不破坏前缀且压缩后刷新索引"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = _make_config(tmp_path)
    existing = cfg.skills_dir / "note-cleanup" / "SKILL.md"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_text(
        render_skill_markdown(
            "note-cleanup",
            "Clean up messy meeting notes.",
            "FULL_CLEANUP_INSTRUCTIONS",
        ),
        encoding="utf-8",
    )

    # 1) 纯对话会话（无 load_skill 工具）不注入 <skills> 索引
    chat_store = SessionStore.create(cfg.sessions_dir, session_id="skills-chat")
    chat_loop = AgentLoop(
        provider=MockModelAdapter([]),
        store=chat_store,
        registry=ToolRegistry([]),
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=workspace,
        config=cfg,
    )
    chat_start = chat_loop.ensure_started()
    assert "<skills>" not in chat_start.system_prompt
    assert chat_start.skill_names == []

    # 2) Agent 会话：启动时只注入名称+描述（不含正文），中途 save_skill + load_skill 不改前缀
    store = SessionStore.create(cfg.sessions_dir, session_id="skills-agent")
    load_tool = LoadSkillTool(skills_dir=cfg.skills_dir)
    save_tool = SaveSkillTool(skills_dir=cfg.skills_dir)

    async def allow_once(_req: ApprovalRequest) -> ApprovalResponse:
        return "once"

    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="s1",
                        name="save_skill",
                        arguments={
                            "name": "daily-log",
                            "description": "Summarize daily engineering work.",
                            "content": "DAILY_LOG_WORKFLOW_BODY",
                        },
                    ),
                    ToolCall(
                        id="l1",
                        name="load_skill",
                        arguments={"name": "daily-log"},
                    ),
                ]
            ),
            MockTurn(content="已经沉淀 daily-log 并按需读取了完整内容，附上说明方便后续压缩" * 15),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=ToolRegistry([load_tool, save_tool]),
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=allow_once),
        workspace=workspace,
        config=cfg,
    )

    _ = [ev async for ev in loop.run_turn("帮我沉淀一个 daily-log 技能并验证加载")]
    start_ev = store.events[0]
    assert isinstance(start_ev, SessionStartEvent)
    assert "note-cleanup" in start_ev.skill_names
    assert "daily-log" not in start_ev.skill_names
    sys_step1 = provider.recorded_requests[0].messages[0].content
    sys_step2 = provider.recorded_requests[1].messages[0].content
    assert "<skills>" in sys_step1
    assert "- note-cleanup: Clean up messy meeting notes." in sys_step1
    assert "FULL_CLEANUP_INSTRUCTIONS" not in sys_step1
    # 保存新 Skill 后本轮前缀字节级不变，但 load_skill 已能读到刚保存的正文
    assert sys_step2 == sys_step1
    tool_msgs = [m.content for m in provider.recorded_requests[1].messages if m.role == "tool"]
    assert any("DAILY_LOG_WORKFLOW_BODY" in content for content in tool_msgs)

    # 3) resume 保持启动时冻结的 skill_names；压缩后刷新索引包含 daily-log
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    provider2 = MockModelAdapter(
        [
            MockTurn(content="## 摘要\n- 已沉淀并验证 daily-log"),
            MockTurn(content="压缩后已能在索引中看到 daily-log"),
        ]
    )
    loop2 = AgentLoop(
        provider=provider2,
        store=reopened,
        registry=ToolRegistry([load_tool, save_tool]),
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=allow_once),
        workspace=workspace,
        config=cfg,
    )
    assert loop2.active_skill_names() == start_ev.skill_names
    outcome = await loop2.compact(manual=True)
    assert outcome.status == "compacted"
    comp_ev = [ev for ev in reopened.events if isinstance(ev, CompactionEvent)][-1]
    assert "daily-log" in comp_ev.skill_names
    assert "- daily-log: Summarize daily engineering work." in comp_ev.system_prompt
    assert "DAILY_LOG_WORKFLOW_BODY" not in comp_ev.system_prompt
    assert comp_ev.prefix_hash != start_ev.prefix_hash


async def test_auto_compaction_attempted_at_most_once_per_turn(tmp_path: Path) -> None:
    """同一轮多步执行中，自动压缩若在某步失败或未缩短，后续步数不再重复发起摘要调用"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_text("hello", encoding="utf-8")
    # 设一个很小的 context_window，使第 2 轮的第 1 步和第 2 步估算都超过压缩阈值
    cfg = Config(
        oimate_home=tmp_path / ".oimate",
        context_window=600,
        compact_threshold=0.5,
        max_steps=10,
    )
    store = SessionStore.create(cfg.sessions_dir, session_id="auto-compact-once")
    provider = MockModelAdapter(
        [
            # 第 1 轮普通回复（较长以撑过阈值）
            MockTurn(content="这是第一轮对话的长内容，用于把上下文推过自动压缩阈值" * 20),
            # 第 2 轮第 1 步前触发自动压缩：故意返回空摘要使其失败
            MockTurn(content=""),
            # 第 2 轮第 1 步主模型发起 1 次工具调用
            MockTurn(
                tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "a.txt"})],
                stop_reason="tool_calls",
            ),
            # 第 2 轮第 2 步主模型直接给出最终回复（若重复压缩，这里会被当作第 2 次摘要吃掉）
            MockTurn(content="已完成读取，且未在同轮内重复触发自动压缩。"),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=ToolRegistry([ReadFileTool()]),
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=workspace,
        config=cfg,
    )

    _ = [ev async for ev in loop.run_turn("第一轮")]
    events_turn2 = [ev async for ev in loop.run_turn("第二轮读取 a.txt")]
    comp_errors = [
        ev
        for ev in events_turn2
        if isinstance(ev, TurnErrorEvent) and ev.code == "compaction_failed"
    ]
    assert len(comp_errors) == 1
    assert any(isinstance(ev, TurnDoneEvent) and ev.steps == 2 for ev in events_turn2)
    # 总共只发了 4 次请求：轮 1 回复 + 轮 2 唯一一次摘要 + 轮 2 第 1 步 + 轮 2 第 2 步
    assert len(provider.recorded_requests) == 4


async def test_scratch_dir_isolated_in_runtime_context_preserves_prefix_and_approval(
    tmp_path: Path,
) -> None:
    """Agent 会话按需注入 scratch_dir 且不破坏跨会话前缀；写入仍受审批且在工作区环境运行"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "pkg_mod.py").write_text("VALUE = 42\n", encoding="utf-8")
    cfg = _make_config(tmp_path)

    # 1) 纯对话会话（无工具）不注入 scratch_dir
    chat_store = SessionStore.create(cfg.sessions_dir, session_id="scratch-chat")
    chat_loop = AgentLoop(
        provider=MockModelAdapter([MockTurn(content="ok")]),
        store=chat_store,
        registry=ToolRegistry([]),
        gatekeeper=Gatekeeper(cfg.policy),
        workspace=workspace,
        config=cfg,
    )
    _ = [ev async for ev in chat_loop.run_turn("hi")]
    chat_user_ev = next(ev for ev in chat_store.events if ev.type == "user_message")
    assert "scratch_dir:" not in chat_user_ev.runtime_context
    assert not chat_store.scratch_dir.exists()

    # 2) 两个不同 Agent 会话的 prefix_hash 必须完全一致（scratch_dir 不进入静态 system_prompt）
    s1 = SessionStore.create(cfg.sessions_dir, session_id="scratch-a1")
    s2 = SessionStore.create(cfg.sessions_dir, session_id="scratch-a2")
    script_path = str(s1.scratch_dir / "diag.py")
    approved_tools: list[str] = []

    async def record_approve(req: ApprovalRequest) -> ApprovalResponse:
        approved_tools.append(req.tool_name)
        return "once"

    provider1 = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments={
                            "path": script_path,
                            "content": (
                                "import os, pkg_mod\n"
                                "print(f'cwd={os.getcwd()} val={pkg_mod.VALUE}')\n"
                            ),
                        },
                    ),
                    ToolCall(
                        id="sh1",
                        name="shell",
                        arguments={"command": f'PYTHONPATH=. python3 "{script_path}"'},
                    ),
                ],
                stop_reason="tool_calls",
            ),
            MockTurn(content="诊断完成，工作区保持干净。"),
        ]
    )
    loop1 = AgentLoop(
        provider=provider1,
        store=s1,
        registry=ToolRegistry([WriteFileTool(), ShellTool()]),
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=record_approve),
        workspace=workspace,
        config=cfg,
    )
    loop2 = AgentLoop(
        provider=MockModelAdapter([MockTurn(content="ok")]),
        store=s2,
        registry=ToolRegistry([WriteFileTool(), ShellTool()]),
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=record_approve),
        workspace=workspace,
        config=cfg,
    )

    assert not s1.scratch_dir.exists()
    _ = [ev async for ev in loop1.run_turn("写个临时脚本验证工作区模块")]
    _ = [ev async for ev in loop2.run_turn("另一个会话")]

    start1 = s1.events[0]
    start2 = s2.events[0]
    assert isinstance(start1, SessionStartEvent) and isinstance(start2, SessionStartEvent)
    assert start1.prefix_hash == start2.prefix_hash
    assert str(s1.scratch_dir) not in start1.system_prompt

    # runtime_context 含 scratch_dir，write_file 与 shell 均经正常审批，且项目工作区零污染
    u1 = next(ev for ev in s1.events if ev.type == "user_message")
    assert f"scratch_dir: {s1.scratch_dir}" in u1.runtime_context
    assert approved_tools == ["write_file", "shell"]
    assert (s1.scratch_dir / "diag.py").is_file()
    assert not (workspace / "diag.py").exists()
    assert not s2.scratch_dir.exists()

    shell_res = next(
        ev for ev in s1.events if isinstance(ev, ToolResultEvent) and ev.tool_name == "shell"
    )
    assert shell_res.status == "ok"
    assert f"cwd={workspace.resolve()} val=42" in shell_res.content


async def test_agent_loop_auto_review_persists_usage_without_polluting_messages(
    tmp_path: Path,
) -> None:
    """自动审查放行时应落盘 ApprovalEvent.reviewer_usage 并计入总用量，且不污染主会话消息"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    store = SessionStore.create(cfg.sessions_dir, session_id="auto-review-loop")

    main_usage = TokenUsage(uncached_input_tokens=100, cache_read_tokens=200, output_tokens=30)
    review_usage = TokenUsage(uncached_input_tokens=50, cache_read_tokens=0, output_tokens=10)
    main_provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(id="call_sh", name="shell", arguments={"command": "echo auto_ok"}),
                ],
                usage=main_usage,
                stop_reason="tool_calls",
            ),
            MockTurn(content="执行完毕。", usage=main_usage),
        ]
    )
    reviewer_provider = MockModelAdapter(
        [MockTurn(content='{"risk":"low","decision":"allow"}', usage=review_usage)]
    )

    loop = AgentLoop(
        provider=main_provider,
        store=store,
        registry=ToolRegistry([ShellTool()]),
        gatekeeper=Gatekeeper(
            cfg.policy,
            approval_callback=None,
            reviewer=AutoReviewer(reviewer_provider),
        ),
        workspace=workspace,
        config=cfg,
    )

    events = [ev async for ev in loop.run_turn("帮我打印 auto_ok")]
    done = next(ev for ev in events if isinstance(ev, TurnDoneEvent))
    # 本轮与会话总用量应包含 2 次主模型调用 + 1 次审查模型调用
    expected_total = main_usage + main_usage + review_usage
    assert done.usage == expected_total
    assert loop.session_usage() == expected_total

    # SQLite 中 ApprovalEvent 持久化了 auto_approved 与 reviewer_usage，重开会话可完整恢复
    reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
    approvals = [ev for ev in reopened.events if isinstance(ev, ApprovalEvent)]
    assert len(approvals) == 1
    assert approvals[0].decision == "auto_approved"
    assert approvals[0].reviewer_usage == review_usage

    # 主对话第二次请求消息中完全不含审查模型提示词或 JSON 判决
    second_req = main_provider.recorded_requests[1]
    assert all("RISK CLASSIFICATION" not in m.content for m in second_req.messages)
    assert any("auto_ok" in m.content for m in second_req.messages if m.role == "tool")


async def test_tool_approval_emitted_before_tool_execution_completes(tmp_path: Path) -> None:
    """审批通过后应立刻产出 ToolApprovalEvent，而不必等待长耗时工具执行完成"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = _make_config(tmp_path)
    store = SessionStore.create(cfg.sessions_dir, session_id="approval-before-exec")

    allow_finish = asyncio.Event()
    executed = asyncio.Event()

    class _SlowTool:
        name = "slow_exec"
        description = "Waits for a signal before finishing."
        parameters = {"type": "object", "properties": {}, "additionalProperties": False}
        risk_level: RiskLevel = "exec"

        async def execute(self, arguments: dict[str, object], ctx: ToolContext) -> ToolResult:
            executed.set()
            await allow_finish.wait()
            return ToolResult(content="done")

    async def allow_once(_req: ApprovalRequest) -> ApprovalResponse:
        return "once"

    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[ToolCall(id="call_slow", name="slow_exec", arguments={})],
                stop_reason="tool_calls",
            ),
            MockTurn(content="All finished."),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        store=store,
        registry=ToolRegistry([_SlowTool()]),
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=allow_once),
        workspace=workspace,
        config=cfg,
    )

    seen_approval_before_finish = False
    async with asyncio.timeout(2.0):
        async for ev in loop.run_turn("run slow tool"):
            if isinstance(ev, ToolApprovalEvent):
                # 此时工具尚未进入执行，证明 ToolApprovalEvent 在工具执行前即被推送
                assert ev.decision == "ask_approved"
                assert not executed.is_set()
                seen_approval_before_finish = True
                allow_finish.set()
            elif isinstance(ev, ToolFinishEvent):
                assert seen_approval_before_finish
                assert executed.is_set()
                assert ev.status == "ok"

    assert seen_approval_before_finish
    assert executed.is_set()


def test_layer_dependency_boundaries() -> None:
    """检查四层架构 AST 依赖边界（含相对导入与跨包导出，阻止任何跨层反向依赖）"""
    src_root = Path(__file__).resolve().parent.parent / "src" / "oimate"
    pkg_parent = src_root.parent

    def collect_imported_modules(source: str, py_file: Path) -> set[str]:
        tree = ast.parse(source)
        pkg_parts = py_file.relative_to(pkg_parent).with_suffix("").parts[:-1]
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mods.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    up = node.level - 1
                    base_parts = pkg_parts[:-up] if up else pkg_parts
                    prefix = ".".join(base_parts)
                    if prefix and node.module:
                        target = f"{prefix}.{node.module}"
                    else:
                        target = node.module or prefix
                else:
                    target = node.module or ""
                if target:
                    mods.add(target)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    mods.add(f"{target}.{alias.name}" if target else alias.name)
        return mods

    def matches(mod: str, forbidden: str) -> bool:
        return mod == forbidden or mod.startswith(forbidden + ".")

    def assert_no_forbidden_imports(
        directory: Path, forbidden_list: tuple[str, ...], rule_name: str
    ) -> None:
        for path in directory.rglob("*.py"):
            mods = collect_imported_modules(path.read_text(encoding="utf-8"), path)
            for forbidden in forbidden_list:
                assert not any(
                    matches(m, forbidden) for m in mods
                ), f"{path} violates {rule_name} by importing {forbidden}"

    l0 = ("oimate.providers",)
    l1 = ("oimate.tools",)
    l2 = (
        "oimate.storage",
        "oimate.session",
        "oimate.policy",
        "oimate.core",
        "oimate.cron",
        "oimate.retrieval",
    )
    l3 = ("oimate.ui", "oimate.gateway", "oimate.api", "oimate.eval", "oimate.cli")
    ui_libs = ("rich", "prompt_toolkit")

    # 自测相对导入与父包属性导入解析，避免守卫静默漏检
    sample_file = src_root / "tools" / "web" / "fetch.py"
    sample_mods = collect_imported_modules(
        "from ...ui import terminal\nfrom ... import api\nfrom oimate import cli\n",
        sample_file,
    )
    assert any(matches(m, "oimate.ui") for m in sample_mods)
    assert any(matches(m, "oimate.api") for m in sample_mods)
    assert any(matches(m, "oimate.cli") for m in sample_mods)

    # L0 providers/ 独立于 L1/L2/L3 与终端库
    assert_no_forbidden_imports(src_root / "providers", l1 + l2 + l3 + ui_libs, "L0 boundary")

    # L1 tools/ 独立于 L0/L2/L3 与终端库
    assert_no_forbidden_imports(src_root / "tools", l0 + l2 + l3 + ui_libs, "L1 boundary")

    # L2 storage/ 底座不依赖任何同层或上下层业务包
    storage_forbidden = l0 + l1 + tuple(m for m in l2 if m != "oimate.storage") + l3 + ui_libs
    assert_no_forbidden_imports(src_root / "storage", storage_forbidden, "storage base layer rule")

    # L2 retrieval/ 禁止依赖 session/，公共存储能力统一复用 storage/
    assert_no_forbidden_imports(
        src_root / "retrieval", ("oimate.session",), "retrieval/session separation rule"
    )

    # 全部 L2 包禁止反向依赖 L3 或终端库
    for layer_dir in ("core", "cron", "retrieval", "session", "policy", "storage"):
        assert_no_forbidden_imports(
            src_root / layer_dir, l3 + ui_libs, "L2 zero-L3/UI boundary"
        )


def test_core_factory_assembly_mcp_dedup_history_restore_and_reviewer(tmp_path: Path) -> None:
    """验证 core/factory 统一装配：内置工具防覆盖、历史工具集还原与零温度审查器绑定"""
    from typing import Any

    from oimate.config import PolicyConfig
    from oimate.core.context import CHAT_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT
    from oimate.core.factory import (
        build_gatekeeper,
        build_session_registry,
        create_agent_loop,
    )

    class _FakeExtraTool:
        def __init__(self, name: str) -> None:
            self.name = name
            self.description = f"extra {name}"
            self.parameters = {"type": "object", "properties": {}}
            self.risk_level = "read"

        async def execute(self, args: dict[str, Any], ctx: Any) -> Any:
            return ToolResult(output=self.name)

    class _TempAwareProvider(MockModelAdapter):
        def __init__(self) -> None:
            super().__init__([])
            self.temp_calls: list[float | None] = []

        def with_temperature(self, temperature: float | None) -> _TempAwareProvider:
            self.temp_calls.append(temperature)
            return self

    base = ToolRegistry([ReadFileTool(), ShellTool()])
    dup_read = _FakeExtraTool("read_file")
    mcp_tool = _FakeExtraTool("mcp__demo__ping")

    # 1. 同名外部工具不覆盖内置工具，唯一外部工具正常并入
    merged = build_session_registry(base, extra_tools=[dup_read, mcp_tool])
    assert merged.names() == ["mcp__demo__ping", "read_file", "shell"]
    assert isinstance(merged.get("read_file"), ReadFileTool)

    # 2. 空 tool_names 表示 chat 会话；非空历史列表按原名单还原；strict 模式遇缺失报错
    assert build_session_registry(base, extra_tools=[mcp_tool], session_tool_names=[]).names() == []
    restored = build_session_registry(
        base,
        extra_tools=[mcp_tool],
        session_tool_names=["read_file"],
    )
    assert restored.names() == ["read_file"]
    with pytest.raises(ValueError, match="no_such_tool"):
        build_session_registry(base, session_tool_names=["read_file", "no_such_tool"], strict=True)

    # 3. build_gatekeeper 统一调用 with_temperature(0.0) 构造审查器
    provider = _TempAwareProvider()
    gk_with_rev = build_gatekeeper(
        PolicyConfig(approval_mode="manual"),
        provider=provider,
        approval_mode="auto",
        enable_reviewer=True,
    )
    assert gk_with_rev.approval_mode == "auto"
    assert gk_with_rev._reviewer is not None
    assert provider.temp_calls == [0.0]

    gk_no_rev = build_gatekeeper(
        PolicyConfig(approval_mode="auto"),
        provider=provider,
        enable_reviewer=False,
    )
    assert gk_no_rev._reviewer is None

    # 4. create_agent_loop 自动按 SessionStartEvent.tool_names 还原历史工具集保 Prefix Cache
    cfg = Config(oimate_home=tmp_path / ".oimate")
    ws = tmp_path / "ws"
    ws.mkdir()
    with SessionStore.create(cfg.sessions_dir) as store:
        first_loop = create_agent_loop(
            provider=provider,
            store=store,
            config=cfg,
            workspace=ws,
            base_registry=ToolRegistry([ReadFileTool()]),
        )
        start_ev = first_loop.ensure_started()
        assert start_ev.tool_names == ["read_file"]
        assert start_ev.system_prompt == DEFAULT_SYSTEM_PROMPT

        # 恢复同一会话时即使当前多了 shell 与 mcp 工具，仍还原为原 ["read_file"]
        resumed_loop = create_agent_loop(
            provider=provider,
            store=store,
            config=cfg,
            workspace=ws,
            base_registry=base,
            extra_tools=[mcp_tool],
        )
        assert resumed_loop.registry.names() == ["read_file"]
        assert resumed_loop.active_prefix_hash() == start_ev.prefix_hash

    # 5. 纯对话会话自动使用 CHAT_SYSTEM_PROMPT 且不挂载工具
    with SessionStore.create(cfg.sessions_dir) as chat_store:
        chat_loop = create_agent_loop(
            provider=provider,
            store=chat_store,
            config=cfg,
            workspace=ws,
            base_registry=base,
            session_tool_names=(),
            enable_reviewer=False,
        )
        chat_start = chat_loop.ensure_started()
        assert chat_loop.registry.names() == []
        assert chat_start.system_prompt == CHAT_SYSTEM_PROMPT

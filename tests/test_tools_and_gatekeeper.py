"""Tests for M1 tools (read_file, shell) and Gatekeeper policy rules."""

from __future__ import annotations

from pathlib import Path

from oimate.config import PolicyConfig
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse, Gatekeeper
from oimate.tools.base import ToolContext
from oimate.tools.filesystem import ReadFileTool
from oimate.tools.shell import ShellTool


async def test_read_file_tool_slices_and_handles_errors(tmp_path: Path) -> None:
    sample = tmp_path / "notes.txt"
    sample.write_text("line1\nline2\nline3\n", encoding="utf-8")
    binary = tmp_path / "bin.dat"
    binary.write_bytes(b"\x00\x01\x02binary")

    tool = ReadFileTool()
    ctx = ToolContext(workspace=tmp_path)

    ok = await tool.execute({"path": "notes.txt", "start_line": 2, "end_line": 3}, ctx)
    assert not ok.is_error
    assert "2: line2" in ok.content
    assert "3: line3" in ok.content
    assert "1: line1" not in ok.content

    missing = await tool.execute({"path": "missing.txt"}, ctx)
    assert missing.is_error

    bin_res = await tool.execute({"path": "bin.dat"}, ctx)
    assert bin_res.is_error and "binary" in bin_res.content.lower()


async def test_shell_tool_executes_and_handles_timeout(tmp_path: Path) -> None:
    tool = ShellTool()
    ctx = ToolContext(workspace=tmp_path, shell_timeout_s=5)

    ok = await tool.execute({"command": "echo hello_oimate"}, ctx)
    assert not ok.is_error
    assert ok.status == "ok"
    assert "hello_oimate" in ok.content

    fail = await tool.execute({"command": "exit 7"}, ctx)
    assert fail.is_error
    assert "exit_code: 7" in fail.content

    timed_out = await tool.execute({"command": "sleep 5", "timeout_s": 1}, ctx)
    assert timed_out.is_error
    assert timed_out.status == "timeout"


async def test_gatekeeper_rules_and_session_approval_scope() -> None:
    read_tool = ReadFileTool()
    shell_tool = ShellTool()
    prompts: list[ApprovalRequest] = []

    async def approve_session(req: ApprovalRequest) -> ApprovalResponse:
        prompts.append(req)
        return "session"

    gk = Gatekeeper(PolicyConfig(), approval_callback=approve_session)

    # Read tool is allowed automatically without prompting.
    d_read = await gk.authorize(call_id="c1", tool=read_tool, arguments={"path": "a.txt"})
    assert d_read.permitted and d_read.decision == "allow"
    assert len(prompts) == 0

    # First shell call prompts; user selects "session".
    d_sh1 = await gk.authorize(call_id="c2", tool=shell_tool, arguments={"command": "echo hi"})
    assert d_sh1.permitted and d_sh1.decision == "ask_approved" and d_sh1.scope == "session"
    assert len(prompts) == 1

    # Second shell call in the same process reuses session approval without prompting.
    d_sh2 = await gk.authorize(call_id="c3", tool=shell_tool, arguments={"command": "pwd"})
    assert d_sh2.permitted and d_sh2.scope == "session"
    assert len(prompts) == 1

    # Dangerous command is STILL hard-denied even after session approval!
    d_danger = await gk.authorize(
        call_id="c4", tool=shell_tool, arguments={"command": "rm -rf /"}
    )
    assert not d_danger.permitted and d_danger.decision == "deny"

    # Fresh Gatekeeper (simulating `oimate resume`) must prompt again.
    gk_resumed = Gatekeeper(PolicyConfig(), approval_callback=approve_session)
    d_sh3 = await gk_resumed.authorize(call_id="c5", tool=shell_tool, arguments={"command": "pwd"})
    assert d_sh3.permitted and len(prompts) == 2

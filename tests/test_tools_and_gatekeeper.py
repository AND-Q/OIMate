"""测试 M1 工具 read_file、shell 与 Gatekeeper 权限策略"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from oimate.config import PolicyConfig
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse, Gatekeeper
from oimate.tools import filesystem, shell
from oimate.tools.base import ToolContext
from oimate.tools.filesystem import MAX_LINE_CHARS, ReadFileTool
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

    # 只读工具默认自动放行，不弹窗确认
    d_read = await gk.authorize(call_id="c1", tool=read_tool, arguments={"path": "a.txt"})
    assert d_read.permitted and d_read.decision == "allow"
    assert len(prompts) == 0

    # 首次调用 shell 弹窗询问，用户选择 session 允许本会话复用
    d_sh1 = await gk.authorize(call_id="c2", tool=shell_tool, arguments={"command": "echo hi"})
    assert d_sh1.permitted and d_sh1.decision == "ask_approved" and d_sh1.scope == "session"
    assert len(prompts) == 1

    # 同一进程内再次调用 shell 直接复用会话授权，不再弹窗
    d_sh2 = await gk.authorize(call_id="c3", tool=shell_tool, arguments={"command": "pwd"})
    assert d_sh2.permitted and d_sh2.scope == "session"
    assert len(prompts) == 1

    # 即使选过“本会话总是允许”，危险命令依然会被硬拦截
    d_danger = await gk.authorize(
        call_id="c4", tool=shell_tool, arguments={"command": "rm -rf /"}
    )
    assert not d_danger.permitted and d_danger.decision == "deny"

    # 模拟 oimate resume 重开会话后新建 Gatekeeper，必须重新弹窗确认
    gk_resumed = Gatekeeper(PolicyConfig(), approval_callback=approve_session)
    d_sh3 = await gk_resumed.authorize(call_id="c5", tool=shell_tool, arguments={"command": "pwd"})
    assert d_sh3.permitted and len(prompts) == 2


async def test_read_file_rejects_special_and_oversized_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = ReadFileTool()
    ctx = ToolContext(workspace=tmp_path)

    # 拒绝 /dev/zero 等字符设备文件，避免无限读取
    if Path("/dev/zero").exists():
        dev_res = await tool.execute({"path": "/dev/zero"}, ctx)
        assert dev_res.is_error
        assert "not a regular file" in dev_res.content.lower()

    # 拒绝命名管道（FIFO），避免打开阻塞
    fifo_path = tmp_path / "pipe.fifo"
    os.mkfifo(fifo_path)
    fifo_res = await tool.execute({"path": "pipe.fifo"}, ctx)
    assert fifo_res.is_error
    assert "not a regular file" in fifo_res.content.lower()

    # 拒绝超过采集上限的超大文件
    big_file = tmp_path / "big.txt"
    big_file.write_text("x" * 200, encoding="utf-8")
    monkeypatch.setattr(filesystem, "MAX_READ_FILE_BYTES", 100)
    big_res = await tool.execute({"path": "big.txt"}, ctx)
    assert big_res.is_error
    assert "too large" in big_res.content.lower()


async def test_read_file_paginates_on_line_boundary_and_truncates_long_line(
    tmp_path: Path,
) -> None:
    # 多行文件超出单次字符上限时在行边界截断并提示续读行号
    many = tmp_path / "many.txt"
    many.write_text(
        "\n".join(f"line-{i:03d}-" + ("a" * 30) for i in range(1, 31)),
        encoding="utf-8",
    )
    tool = ReadFileTool()
    ctx = ToolContext(workspace=tmp_path, max_output_chars=260)

    page1 = await tool.execute({"path": "many.txt"}, ctx)
    assert not page1.is_error
    assert "Continue with read_file" in page1.content
    assert "start_line=" in page1.content
    # 从提示中解析下一次续读行号并验证续读内容衔接无遗漏
    marker = "start_line="
    next_start = int(page1.content.split(marker, 1)[1].split(")", 1)[0])
    assert next_start > 1
    assert f"# many.txt (lines 1-{next_start - 1} of 30)" in page1.content

    page2 = await tool.execute({"path": "many.txt", "start_line": next_start, "end_line": 30}, ctx)
    assert not page2.is_error
    assert f"{next_start}: line-{next_start:03d}-" in page2.content

    # 单行超过 MAX_LINE_CHARS 时截断该行并标注原始长度
    long_line_file = tmp_path / "long_line.txt"
    raw_len = MAX_LINE_CHARS + 500
    long_line_file.write_text("Z" * raw_len + "\nsecond\n", encoding="utf-8")
    long_res = await tool.execute({"path": "long_line.txt"}, ToolContext(workspace=tmp_path))
    assert not long_res.is_error
    assert f"[line truncated: {raw_len} chars total]" in long_res.content
    assert "2: second" in long_res.content


async def test_shell_tool_caps_output_without_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shell, "MAX_SHELL_CAPTURE_BYTES", 256)
    tool = ShellTool()
    ctx = ToolContext(workspace=tmp_path, shell_timeout_s=5)

    # 输出远超 256 字节（含超过操作系统常见管道缓冲的场景）时不应阻塞，且保留真实退出码
    cmd = "python3 -c \"import sys; sys.stdout.write('A' * 100000); sys.stderr.write('E' * 2000)\""
    res = await tool.execute({"command": cmd}, ctx)
    assert not res.is_error
    assert res.status == "ok"
    assert "exit_code: 0" in res.content
    assert "stdout truncated at capture limit: 256 bytes kept" in res.content
    assert "stderr truncated at capture limit: 256 bytes kept" in res.content

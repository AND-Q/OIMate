"""测试 M1 工具 read_file、shell 与 Gatekeeper 权限策略"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from oimate.config import PolicyConfig
from oimate.policy.doom_loop import DoomLoopDetector
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse, Gatekeeper
from oimate.policy.read_tracking import FileReadTracker, snapshot_written_file
from oimate.policy.reviewer import AutoReviewer, parse_review_decision
from oimate.providers.base import Message, StreamChunk, TokenUsage, ToolSpec
from oimate.tools import shell
from oimate.tools.base import ToolContext
from oimate.tools.filesystem import MAX_LINE_CHARS, EditFileTool, ReadFileTool, WriteFileTool
from oimate.tools.filesystem import edit as fs_edit
from oimate.tools.filesystem import read as fs_read
from oimate.tools.memory import MemoryTool
from oimate.tools.shell import ShellTool
from oimate.tools.skills import LoadSkillTool, SaveSkillTool
from oimate.tools.todo import MAX_TODO_CONTENT_CHARS, MAX_TODO_ITEMS, TodoWriteTool
from tests.mock_provider import MockModelAdapter, MockTurn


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


async def test_gatekeeper_rules_and_manual_mode_single_shot() -> None:
    """手动模式下每次写/执行均需单次人工确认（无会话级放行），危险命令与只读工具按硬规则处理"""
    read_tool = ReadFileTool()
    shell_tool = ShellTool()
    prompts: list[ApprovalRequest] = []

    async def approve_once(req: ApprovalRequest) -> ApprovalResponse:
        prompts.append(req)
        return "once"

    gk = Gatekeeper(PolicyConfig(approval_mode="manual"), approval_callback=approve_once)

    # 只读工具默认自动放行，不弹窗确认
    d_read = await gk.authorize(call_id="c1", tool=read_tool, arguments={"path": "a.txt"})
    assert d_read.permitted and d_read.decision == "allow"
    assert len(prompts) == 0

    # 手动模式下每次 shell 调用都单独确认，scope 固定为 once
    d_sh1 = await gk.authorize(call_id="c2", tool=shell_tool, arguments={"command": "echo hi"})
    assert d_sh1.permitted and d_sh1.decision == "ask_approved" and d_sh1.scope == "once"
    assert len(prompts) == 1

    d_sh2 = await gk.authorize(call_id="c3", tool=shell_tool, arguments={"command": "pwd"})
    assert d_sh2.permitted and d_sh2.decision == "ask_approved" and d_sh2.scope == "once"
    assert len(prompts) == 2

    # 危险命令直接硬拦截，不弹窗
    d_danger = await gk.authorize(
        call_id="c4", tool=shell_tool, arguments={"command": "rm -rf /"}
    )
    assert not d_danger.permitted and d_danger.decision == "deny"
    assert len(prompts) == 2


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
    monkeypatch.setattr(fs_read, "MAX_READ_FILE_BYTES", 100)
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


async def test_write_file_creates_parents_overwrites_and_rejects_invalid_targets(
    tmp_path: Path,
) -> None:
    tool = WriteFileTool()
    ctx = ToolContext(workspace=tmp_path)

    # 自动创建缺失父目录并写入新文件
    created = await tool.execute({"path": "nested/dir/hello.txt", "content": "a\nb\n"}, ctx)
    assert not created.is_error
    assert created.content.startswith("Created nested/dir/hello.txt")
    target = tmp_path / "nested/dir/hello.txt"
    assert target.read_text(encoding="utf-8") == "a\nb\n"

    # 覆写已有文件
    overwritten = await tool.execute({"path": "nested/dir/hello.txt", "content": "updated"}, ctx)
    assert not overwritten.is_error
    assert overwritten.content.startswith("Overwrote nested/dir/hello.txt")
    assert target.read_text(encoding="utf-8") == "updated"

    # 支持写入空文件
    empty = await tool.execute({"path": "empty.txt", "content": ""}, ctx)
    assert not empty.is_error
    assert "(0 bytes, 0 lines)" in empty.content
    assert (tmp_path / "empty.txt").read_bytes() == b""

    # 拒绝目录和命名管道（非普通文件）
    dir_res = await tool.execute({"path": "nested/dir", "content": "x"}, ctx)
    assert dir_res.is_error and "directory" in dir_res.content.lower()

    fifo_path = tmp_path / "out.fifo"
    os.mkfifo(fifo_path)
    fifo_res = await tool.execute({"path": "out.fifo", "content": "x"}, ctx)
    assert fifo_res.is_error and "not a regular file" in fifo_res.content.lower()

    # write_file 风险等级为 write，未配置审批回调时 Gatekeeper 默认拒绝
    gk = Gatekeeper(PolicyConfig())
    decision = await gk.authorize(
        call_id="cw1", tool=tool, arguments={"path": "a.txt", "content": "x"}
    )
    assert not decision.permitted and decision.decision == "ask_denied"


async def test_edit_file_replaces_uniquely_supports_replace_all_and_guards_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = EditFileTool()
    ctx = ToolContext(workspace=tmp_path)

    sample = tmp_path / "app.py"
    sample.write_bytes(b"foo = 1\r\nbar = 2\r\nfoo = 3\r\n")

    # 匹配多处但未开启 replace_all 时报错且不改文件
    ambiguous = await tool.execute(
        {"path": "app.py", "old_string": "foo", "new_string": "baz"}, ctx
    )
    assert ambiguous.is_error
    assert "matched 2 times" in ambiguous.content
    assert sample.read_bytes() == b"foo = 1\r\nbar = 2\r\nfoo = 3\r\n"

    # 唯一精确匹配替换成功，且保留原 CRLF 换行
    unique = await tool.execute(
        {"path": "app.py", "old_string": "bar = 2", "new_string": "bar = 20"}, ctx
    )
    assert not unique.is_error
    assert "replaced 1 occurrence" in unique.content
    assert sample.read_bytes() == b"foo = 1\r\nbar = 20\r\nfoo = 3\r\n"

    # replace_all=True 时替换全部匹配项
    all_res = await tool.execute(
        {"path": "app.py", "old_string": "foo", "new_string": "baz", "replace_all": True},
        ctx,
    )
    assert not all_res.is_error
    assert "replaced 2 occurrences" in all_res.content
    assert sample.read_bytes() == b"baz = 1\r\nbar = 20\r\nbaz = 3\r\n"

    # new_string 允许为空字符串，用于删除文本
    delete_res = await tool.execute(
        {"path": "app.py", "old_string": "bar = 20\r\n", "new_string": ""}, ctx
    )
    assert not delete_res.is_error
    assert sample.read_bytes() == b"baz = 1\r\nbaz = 3\r\n"

    # 未匹配时报错且不改文件
    missing_match = await tool.execute(
        {"path": "app.py", "old_string": "not_here", "new_string": "x"}, ctx
    )
    assert missing_match.is_error
    assert "not found" in missing_match.content.lower()
    assert sample.read_bytes() == b"baz = 1\r\nbaz = 3\r\n"

    # 拒绝空 old_string 与无变化替换
    empty_old = await tool.execute({"path": "app.py", "old_string": "", "new_string": "x"}, ctx)
    assert empty_old.is_error
    same_str = await tool.execute({"path": "app.py", "old_string": "baz", "new_string": "baz"}, ctx)
    assert same_str.is_error

    # 拒绝不存在的文件、二进制文件与非 UTF-8 文件
    no_file = await tool.execute({"path": "nope.txt", "old_string": "a", "new_string": "b"}, ctx)
    assert no_file.is_error and "not found" in no_file.content.lower()

    binary = tmp_path / "bin.dat"
    binary.write_bytes(b"\x00abc")
    bin_res = await tool.execute({"path": "bin.dat", "old_string": "a", "new_string": "b"}, ctx)
    assert bin_res.is_error and "binary" in bin_res.content.lower()

    non_utf8 = tmp_path / "latin.txt"
    non_utf8.write_bytes(b"\xff\xfehello")
    utf8_res = await tool.execute(
        {"path": "latin.txt", "old_string": "hello", "new_string": "hi"}, ctx
    )
    assert utf8_res.is_error and "utf-8" in utf8_res.content.lower()
    assert non_utf8.read_bytes() == b"\xff\xfehello"

    # 超过大小上限时拒绝编辑
    monkeypatch.setattr(fs_edit, "MAX_READ_FILE_BYTES", 5)
    big_res = await tool.execute({"path": "app.py", "old_string": "baz", "new_string": "x"}, ctx)
    assert big_res.is_error and "too large" in big_res.content.lower()

    # edit_file 风险等级为 write，未配置审批回调时 Gatekeeper 默认拒绝
    gk = Gatekeeper(PolicyConfig())
    decision = await gk.authorize(
        call_id="ce1",
        tool=tool,
        arguments={"path": "app.py", "old_string": "a", "new_string": "b"},
    )
    assert not decision.permitted and decision.decision == "ask_denied"


async def test_file_read_tracker_rules_pagination_truncation_and_staleness(
    tmp_path: Path,
) -> None:
    read_tool = ReadFileTool()
    ctx = ToolContext(workspace=tmp_path)
    tracker = FileReadTracker()

    # 1) 新建文件不受写前必读限制
    assert tracker.check_write("write_file", "new_file.txt", tmp_path) is None

    # 2) 未读过的已有文件，edit_file 和 write_file 均被拒绝
    doc = tmp_path / "doc.txt"
    doc.write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
    assert tracker.check_write("edit_file", "doc.txt", tmp_path) is not None
    assert tracker.check_write("write_file", "doc.txt", tmp_path) is not None

    # 3) 只读部分行（1-2）：允许 edit_file，但拒绝 write_file 整体覆写
    r1 = await read_tool.execute({"path": "doc.txt", "start_line": 1, "end_line": 2}, ctx)
    assert r1.metadata is not None
    tracker.record_read(r1.metadata)
    assert tracker.check_write("edit_file", "doc.txt", tmp_path) is None
    partial_err = tracker.check_write("write_file", "doc.txt", tmp_path)
    assert partial_err is not None and "partially read" in partial_err.lower()

    # 4) 跳行读（直接读第 4 行）不算连续完整读过，仍拒绝 write_file
    r_jump = await read_tool.execute({"path": "doc.txt", "start_line": 4, "end_line": 4}, ctx)
    assert r_jump.metadata is not None
    tracker.record_read(r_jump.metadata)
    assert tracker.check_write("write_file", "doc.txt", tmp_path) is not None

    # 5) 在文件未变的前提下连续分页补读 3-4 行后，允许 write_file
    r2 = await read_tool.execute({"path": "doc.txt", "start_line": 3, "end_line": 4}, ctx)
    assert r2.metadata is not None
    tracker.record_read(r2.metadata)
    assert tracker.check_write("write_file", "doc.txt", tmp_path) is None

    # 6) 文件被外部修改后，防陈旧拦截 edit_file 与 write_file
    doc.write_text("externally modified\n", encoding="utf-8")
    stale_err = tracker.check_write("edit_file", "doc.txt", tmp_path)
    assert stale_err is not None and "changed on disk" in stale_err.lower()
    assert tracker.check_write("write_file", "doc.txt", tmp_path) is not None

    # 7) 单行超长被截断的文件：即使读了全部行，也只允许 edit_file、拒绝 write_file
    long_doc = tmp_path / "long.txt"
    long_doc.write_text("X" * (MAX_LINE_CHARS + 50) + "\nend\n", encoding="utf-8")
    r_long = await read_tool.execute({"path": "long.txt"}, ctx)
    assert r_long.metadata is not None and r_long.metadata["line_truncated"] is True
    tracker.record_read(r_long.metadata)
    assert tracker.check_write("edit_file", "long.txt", tmp_path) is None
    trunc_err = tracker.check_write("write_file", "long.txt", tmp_path)
    assert trunc_err is not None and "edit_file" in trunc_err

    # 用 edit_file 把超长行改短后，重新从第 1 行分页读完应清除旧截断标记并允许 write_file
    edit_tool = EditFileTool()
    edit_res = await edit_tool.execute(
        {"path": "long.txt", "old_string": "X" * (MAX_LINE_CHARS + 50), "new_string": "short"},
        ctx,
    )
    assert not edit_res.is_error
    snap = snapshot_written_file("long.txt", tmp_path)
    assert snap is not None
    tracker.record_write(snap, full_write=False)
    p1 = await read_tool.execute({"path": "long.txt", "start_line": 1, "end_line": 1}, ctx)
    p2 = await read_tool.execute({"path": "long.txt", "start_line": 2, "end_line": 2}, ctx)
    assert p1.metadata is not None and p2.metadata is not None
    tracker.record_read(p1.metadata)
    tracker.record_read(p2.metadata)
    assert tracker.check_write("write_file", "long.txt", tmp_path) is None

    # 8) 空文件一次 read_file 后允许 write_file
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    r_empty = await read_tool.execute({"path": "empty.txt"}, ctx)
    assert r_empty.metadata is not None
    tracker.record_read(r_empty.metadata)
    assert tracker.check_write("write_file", "empty.txt", tmp_path) is None


def test_doom_loop_detector_thresholds_and_reset_rules() -> None:
    detector = DoomLoopDetector()

    # 同参数（键顺序不同也视为相同）第 1、2 次失败正常，第 3、4 次告警，第 5 次熔断
    assert detector.record(
        tool_name="edit_file", arguments={"path": "a.py", "old_string": "x"}, is_error=True
    ).action == "ok"
    assert detector.record(
        tool_name="edit_file", arguments={"old_string": "x", "path": "a.py"}, is_error=True
    ).action == "ok"

    # 中间穿插只读工具成功，不能清零 edit_file 的失败计数
    assert detector.record(
        tool_name="read_file",
        arguments={"path": "a.py"},
        is_error=False,
        risk_level="read",
    ).action == "ok"

    v3 = detector.record(
        tool_name="edit_file", arguments={"path": "a.py", "old_string": "x"}, is_error=True
    )
    assert v3.action == "warn" and v3.count == 3 and v3.hint is not None

    v4 = detector.record(
        tool_name="edit_file", arguments={"path": "a.py", "old_string": "x"}, is_error=True
    )
    assert v4.action == "warn" and v4.count == 4 and v4.hint is not None

    v5 = detector.record(
        tool_name="edit_file", arguments={"path": "a.py", "old_string": "x"}, is_error=True
    )
    assert v5.action == "stop" and v5.count == 5 and v5.hint is not None

    # 写入或执行类工具成功时清空全部失败计数
    detector.record(
        tool_name="write_file",
        arguments={"path": "a.py", "content": "ok"},
        is_error=False,
        risk_level="write",
    )
    after_reset = detector.record(
        tool_name="edit_file", arguments={"path": "a.py", "old_string": "x"}, is_error=True
    )
    assert after_reset.action == "ok" and after_reset.count == 1

    # 只读工具自身失败后若成功，应清掉自身的计数
    detector.record(tool_name="read_file", arguments={"path": "m.txt"}, is_error=True)
    detector.record(tool_name="read_file", arguments={"path": "m.txt"}, is_error=True)
    detector.record(
        tool_name="read_file",
        arguments={"path": "m.txt"},
        is_error=False,
        risk_level="read",
    )
    own_reset = detector.record(tool_name="read_file", arguments={"path": "m.txt"}, is_error=True)
    assert own_reset.action == "ok" and own_reset.count == 1


async def test_todo_write_tool_formats_validates_clears_and_auto_allows(tmp_path: Path) -> None:
    tool = TodoWriteTool()
    ctx = ToolContext(workspace=tmp_path)

    res = await tool.execute(
        {
            "todos": [
                {"content": "Read existing code", "status": "completed"},
                {"content": "Implement  todo_write\ntool", "status": "in_progress"},
                {"content": "Write tests", "status": "pending"},
                {"content": "Old approach", "status": "cancelled"},
            ]
        },
        ctx,
    )
    assert not res.is_error
    assert res.content.splitlines() == [
        "# Todo List (1 completed, 1 in_progress, 1 pending, 1 cancelled)",
        "1. [x] Read existing code",
        "2. [~] Implement todo_write tool",
        "3. [ ] Write tests",
        "4. [-] Old approach",
    ]
    assert res.metadata == {
        "todos": [
            {"content": "Read existing code", "status": "completed"},
            {"content": "Implement todo_write tool", "status": "in_progress"},
            {"content": "Write tests", "status": "pending"},
            {"content": "Old approach", "status": "cancelled"},
        ]
    }

    # 空列表清空清单
    cleared = await tool.execute({"todos": []}, ctx)
    assert not cleared.is_error
    assert cleared.content == "Todo list cleared (0 items)."
    assert cleared.metadata == {"todos": []}

    # 非法输入校验
    assert (await tool.execute({"todos": "not-a-list"}, ctx)).is_error
    assert (await tool.execute({"todos": ["not-a-dict"]}, ctx)).is_error
    assert (await tool.execute({"todos": [{"content": "   ", "status": "pending"}]}, ctx)).is_error
    assert (
        await tool.execute(
            {"todos": [{"content": "x" * (MAX_TODO_CONTENT_CHARS + 1), "status": "pending"}]},
            ctx,
        )
    ).is_error
    assert (await tool.execute({"todos": [{"content": "task", "status": "done"}]}, ctx)).is_error
    too_many = [{"content": f"t{i}", "status": "pending"} for i in range(MAX_TODO_ITEMS + 1)]
    assert (await tool.execute({"todos": too_many}, ctx)).is_error

    # Gatekeeper 自动放行 todo_write
    prompts: list[ApprovalRequest] = []

    async def deny_all(req: ApprovalRequest) -> ApprovalResponse:
        prompts.append(req)
        return "deny"

    gk = Gatekeeper(PolicyConfig(), approval_callback=deny_all)
    decision = await gk.authorize(call_id="c1", tool=tool, arguments={"todos": []})
    assert decision.permitted and decision.decision == "allow"
    assert prompts == []


async def test_gatekeeper_always_confirms_memory_writes(tmp_path: Path) -> None:
    """memory 工具每次写入必须人工确认，不受 allow_tools 与 auto 自动审查豁免"""
    tool = MemoryTool(memory_dir=tmp_path / "memory")
    prompts: list[ApprovalRequest] = []
    reviewer_provider = MockModelAdapter([MockTurn(content='{"risk":"low","decision":"allow"}')])

    async def approve_once(req: ApprovalRequest) -> ApprovalResponse:
        prompts.append(req)
        return "once"

    # 即便在 auto 模式、配置了 allow_tools=["memory"] 与审查器，仍直接由人工确认且不调审查器
    gk = Gatekeeper(
        PolicyConfig(approval_mode="auto", allow_tools=["memory"]),
        approval_callback=approve_once,
        reviewer=AutoReviewer(reviewer_provider),
    )
    d1 = await gk.authorize(
        call_id="m1",
        tool=tool,
        arguments={"action": "add", "target": "user", "content": "fact 1"},
    )
    d2 = await gk.authorize(
        call_id="m2",
        tool=tool,
        arguments={"action": "add", "target": "user", "content": "fact 2"},
    )
    assert d1.permitted and d1.decision == "ask_approved" and d1.scope == "once"
    assert d2.permitted and d2.decision == "ask_approved" and d2.scope == "once"
    assert len(prompts) == 2
    assert len(reviewer_provider.recorded_requests) == 0

    # 配置 deny_tools=["memory"] 时直接拒绝，不弹窗
    gk_denied = Gatekeeper(PolicyConfig(deny_tools=["memory"]), approval_callback=approve_once)
    d3 = await gk_denied.authorize(
        call_id="m3",
        tool=tool,
        arguments={"action": "add", "target": "user", "content": "fact 3"},
    )
    assert not d3.permitted and d3.decision == "deny"
    assert len(prompts) == 2


async def test_gatekeeper_load_skill_allows_and_save_skill_always_confirms(
    tmp_path: Path,
) -> None:
    """load_skill 自动放行；save_skill 每次保存强制人工确认，不受 allow_tools 与 auto 模式豁免"""
    load_tool = LoadSkillTool(skills_dir=tmp_path / "skills")
    save_tool = SaveSkillTool(skills_dir=tmp_path / "skills")
    prompts: list[ApprovalRequest] = []
    reviewer_provider = MockModelAdapter([MockTurn(content='{"risk":"low","decision":"allow"}')])

    async def approve_once(req: ApprovalRequest) -> ApprovalResponse:
        prompts.append(req)
        return "once"

    gk = Gatekeeper(
        PolicyConfig(approval_mode="auto", allow_tools=["save_skill"]),
        approval_callback=approve_once,
        reviewer=AutoReviewer(reviewer_provider),
    )
    d_load = await gk.authorize(call_id="l1", tool=load_tool, arguments={"name": "demo"})
    assert d_load.permitted and d_load.decision == "allow"
    assert prompts == []

    d_save1 = await gk.authorize(
        call_id="s1",
        tool=save_tool,
        arguments={"name": "demo", "description": "d", "content": "body"},
    )
    d_save2 = await gk.authorize(
        call_id="s2",
        tool=save_tool,
        arguments={"name": "demo2", "description": "d", "content": "body"},
    )
    assert d_save1.permitted and d_save1.decision == "ask_approved" and d_save1.scope == "once"
    assert d_save2.permitted and d_save2.decision == "ask_approved" and d_save2.scope == "once"
    assert len(prompts) == 2
    assert len(reviewer_provider.recorded_requests) == 0

    gk_denied = Gatekeeper(
        PolicyConfig(deny_tools=["save_skill"]),
        approval_callback=approve_once,
    )
    d_save3 = await gk_denied.authorize(
        call_id="s3",
        tool=save_tool,
        arguments={"name": "demo3", "description": "d", "content": "body"},
    )
    assert not d_save3.permitted and d_save3.decision == "deny"
    assert len(prompts) == 2


def test_parse_review_decision_protocol_validation() -> None:
    """验证审查 JSON 协议解析：合法组合与代码块包裹可通过，矛盾或非法输出一律报错"""
    assert parse_review_decision('{"risk":"low","decision":"allow"}') == ("low", "allow", "")
    assert parse_review_decision(
        '```json\n{"risk":"medium","decision":"deny","reason":"未授权监听端口"}\n```'
    ) == ("medium", "deny", "未授权监听端口")
    assert parse_review_decision('{"risk":"high","decision":"deny","reason":"exfil"}') == (
        "high",
        "deny",
        "exfil",
    )

    for bad in (
        "",
        "APPROVE",
        "[]",
        '{"risk":"high","decision":"allow"}',
        '{"risk":"low","decision":"deny","reason":"weird"}',
        '{"risk":"critical","decision":"deny"}',
        '{"risk":"medium","decision":"escalate"}',
        '{"risk":"medium","decision":"deny","reason":123}',
    ):
        with pytest.raises(ValueError):
            parse_review_decision(bad)


async def test_auto_reviewer_and_gatekeeper_auto_mode_flows() -> None:
    """验证自动审查放行、拒绝升级人工、超时/异常 fail-closed 以及无人值守拒绝"""
    shell_tool = ShellTool()
    review_usage = TokenUsage(uncached_input_tokens=40, cache_read_tokens=160, output_tokens=12)
    reviewer_provider = MockModelAdapter(
        [
            MockTurn(content='{"risk":"low","decision":"allow"}', usage=review_usage),
            MockTurn(
                content='{"risk":"medium","decision":"deny","reason":"未要求启动 0.0.0.0 监听"}',
                usage=review_usage,
            ),
            MockTurn(content="not valid json at all", usage=review_usage),
        ]
    )
    prompts: list[ApprovalRequest] = []

    async def approve_once(req: ApprovalRequest) -> ApprovalResponse:
        prompts.append(req)
        return "once"

    gk = Gatekeeper(
        PolicyConfig(approval_mode="auto"),
        approval_callback=approve_once,
        reviewer=AutoReviewer(reviewer_provider),
    )

    # 1) 硬规则直接拒绝危险命令，不调用审查模型也不弹窗
    d_hard = await gk.authorize(
        call_id="c0",
        tool=shell_tool,
        arguments={"command": "rm -rf /"},
        workspace="/tmp/ws",
        user_message="clean up",
    )
    assert not d_hard.permitted and d_hard.decision == "deny"
    assert len(reviewer_provider.recorded_requests) == 0
    assert len(prompts) == 0

    # 2) 审查通过：auto_approved 静默放行，记录 reviewer_usage 且最小输入不含工具定义
    d_allow = await gk.authorize(
        call_id="c1",
        tool=shell_tool,
        arguments={"command": "pytest -q"},
        workspace="/tmp/ws",
        user_message="run tests",
    )
    assert d_allow.permitted and d_allow.decision == "auto_approved"
    assert d_allow.reviewer_usage == review_usage
    assert len(prompts) == 0
    sent_req = reviewer_provider.recorded_requests[0]
    assert sent_req.tools == []
    assert "<user_request>\nrun tests\n</user_request>" in sent_req.messages[1].content
    assert "<tool_call>" in sent_req.messages[1].content

    # 3) 审查拒绝：降级人工确认，弹窗携带 reviewer_reason；用户批准一次后放行并保留用量
    d_escalated = await gk.authorize(
        call_id="c2",
        tool=shell_tool,
        arguments={"command": "python3 -m http.server 8000 --bind 0.0.0.0"},
        workspace="/tmp/ws",
        user_message="怎么看这个 html？",
    )
    assert d_escalated.permitted and d_escalated.decision == "ask_approved"
    assert d_escalated.reviewer_usage == review_usage
    assert len(prompts) == 1
    assert prompts[0].reviewer_reason == "未要求启动 0.0.0.0 监听"

    # 4) 审查输出无法解析：fail-closed 降级人工确认
    d_bad_json = await gk.authorize(
        call_id="c3",
        tool=shell_tool,
        arguments={"command": "echo hi"},
        workspace="/tmp/ws",
        user_message="say hi",
    )
    assert d_bad_json.permitted and d_bad_json.decision == "ask_approved"
    assert len(prompts) == 2
    assert prompts[1].reviewer_reason and "unparseable verdict" in prompts[1].reviewer_reason

    # 5) 审查超时 + 无人值守（无回调）：fail-closed 直接 ask_denied
    class _SlowProvider:
        model = "slow-model"

        async def stream(
            self,
            messages: list[Message],
            tools: list[ToolSpec],
        ) -> AsyncIterator[StreamChunk]:
            del messages, tools
            await asyncio.sleep(5)
            if False:
                yield  # pragma: no cover

    gk_unattended = Gatekeeper(
        PolicyConfig(approval_mode="auto"),
        approval_callback=None,
        reviewer=AutoReviewer(_SlowProvider(), timeout_s=0.05),
    )
    d_timeout = await gk_unattended.authorize(
        call_id="c4",
        tool=shell_tool,
        arguments={"command": "echo hi"},
        workspace="/tmp/ws",
        user_message="say hi",
    )
    assert not d_timeout.permitted and d_timeout.decision == "ask_denied"
    assert "timed out" in d_timeout.reason.lower()


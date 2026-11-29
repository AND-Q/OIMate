"""L2 写前必读与防陈旧状态追踪器，支持从会话事件流无损还原"""

from __future__ import annotations

import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oimate.session.events import SessionEvent, ToolResultEvent
from oimate.tools.filesystem import resolve_tool_path


@dataclass(frozen=True)
class FileReadState:
    """单个文件在本会话中的最新读/写快照"""

    mtime_ns: int
    size: int
    # 从第 1 行起连续无遗漏覆盖到的最后一行；0 表示未从第 1 行连续覆盖
    covered_end_line: int
    # 是否已完整且无单行截断地掌握当前版本全文（可安全整文件覆写）
    complete: bool
    # 读取当前文件版本时是否触发过单行超长截断
    line_truncated: bool


def snapshot_written_file(raw_path: str, workspace: Path) -> dict[str, Any] | None:
    """在 write_file 或 edit_file 成功后读取目标文件的最新磁盘快照"""
    target = resolve_tool_path(raw_path, workspace)
    try:
        st = target.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return {
        "path": str(target),
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
    }


class FileReadTracker:
    """追踪本会话通过 read_file 读过及通过 write_file/edit_file 改过的文件版本"""

    def __init__(self) -> None:
        self._files: dict[str, FileReadState] = {}

    @classmethod
    def from_events(cls, events: Sequence[SessionEvent]) -> FileReadTracker:
        """按事件顺序重放历史工具结果，供新会话初始化与 oimate resume 状态恢复"""
        tracker = cls()  # 初始化实例
        for ev in events:
            if (
                isinstance(ev, ToolResultEvent)
                and not ev.is_error
                and ev.status == "ok"
                and ev.metadata
            ):
                if ev.tool_name == "read_file":
                    tracker.record_read(ev.metadata)
                elif ev.tool_name == "write_file":
                    tracker.record_write(ev.metadata, full_write=True)
                elif ev.tool_name == "edit_file":
                    tracker.record_write(ev.metadata, full_write=False)
        return tracker

    def record_read(self, meta: Mapping[str, Any]) -> None:
        """记录一次成功的 read_file 读取，并在文件未变时累加连续分页进度"""
        path = meta.get("path")
        mtime_ns = meta.get("mtime_ns")
        size = meta.get("size")
        start_line = meta.get("start_line")
        end_line = meta.get("end_line")
        total_lines = meta.get("total_lines")
        line_truncated = meta.get("line_truncated")
        if (
            not isinstance(path, str)
            or not isinstance(mtime_ns, int)
            or not isinstance(size, int)
            or not isinstance(start_line, int)
            or not isinstance(end_line, int)
            or not isinstance(total_lines, int)
            or not isinstance(line_truncated, bool)
        ):
            return

        # 空文件一次读取即视为完整读过
        if total_lines == 0:
            self._files[path] = FileReadState(
                mtime_ns=mtime_ns,
                size=size,
                covered_end_line=0,
                complete=True,
                line_truncated=False,
            )
            return

        # 查出这个文件上次的记录
        prev = self._files.get(path)
        # 并判断它自上次记录之后有没有在磁盘上被修改过
        same_version = prev is not None and (prev.mtime_ns, prev.size) == (mtime_ns, size)

        # 单次从头到尾完整读完，直接按本次是否单行截断判定
        if start_line == 1 and end_line >= total_lines:
            covered = total_lines
            truncated_flag = line_truncated

        # 首次读取、磁盘文件版本变化，或编辑后首次从第 1 行重新分页读时，重置分页与截断进度
        elif not same_version or (
            prev is not None and prev.covered_end_line == 0 and start_line == 1
        ):
            # 从第 1 行开始读则覆盖到 end_line，否则尚未从头覆盖
            covered = end_line if start_line == 1 else 0
            truncated_flag = line_truncated
        else:
            assert prev is not None
            if start_line <= prev.covered_end_line + 1:
                covered = max(prev.covered_end_line, end_line)
            else:
                covered = prev.covered_end_line
            truncated_flag = prev.line_truncated or line_truncated

        already_complete = same_version and prev is not None and prev.complete
        complete = already_complete or (covered >= total_lines and not truncated_flag)
        self._files[path] = FileReadState(
            mtime_ns=mtime_ns,
            size=size,
            covered_end_line=covered,
            complete=complete,
            line_truncated=truncated_flag,
        )

    def record_write(self, meta: Mapping[str, Any], *, full_write: bool) -> None:
        """记录一次成功的 write_file 或 edit_file 写入，防止本会话连续编辑误拦"""
        path = meta.get("path")
        mtime_ns = meta.get("mtime_ns")
        size = meta.get("size")
        if not isinstance(path, str) or not isinstance(mtime_ns, int) or not isinstance(size, int):
            return

        if full_write:
            self._files[path] = FileReadState(
                mtime_ns=mtime_ns,
                size=size,
                covered_end_line=0,
                complete=True,
                line_truncated=False,
            )
            return

        prev = self._files.get(path)
        # 局部编辑不改变“此前是否完整读过”的性质，同时重置旧的分页行号进度
        self._files[path] = FileReadState(
            mtime_ns=mtime_ns,
            size=size,
            covered_end_line=0,
            complete=prev.complete if prev is not None else False,
            line_truncated=prev.line_truncated if prev is not None else False,
        )

    def check_write(self, tool_name: str, raw_path: str, workspace: Path) -> str | None:
        """在执行 write_file 或 edit_file 前校验必读与防陈旧；放行返回 None，拒绝返回提示"""
        target = resolve_tool_path(raw_path, workspace)
        # 新建文件 / 目录 ──▶ 放行
        if not target.exists() or target.is_dir():
            return None

        try:
            st = target.stat()
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None

        state = self._files.get(str(target))

        # 账本里没有（没用 read_file 读过）──▶ 拒绝，提示先 read_file
        if state is None:
            return (
                f"Error: '{raw_path}' has not been read in this session. "
                f"Call read_file on '{raw_path}' before modifying it."
            )

        # 磁盘 (mtime_ns, size) ≠ 账本（外部改过了）──▶ 拒绝，提示重读
        if (st.st_mtime_ns, st.st_size) != (state.mtime_ns, state.size):
            return (
                f"Error: '{raw_path}' has changed on disk since it was last read or modified. "
                f"Call read_file on '{raw_path}' to inspect the latest content before editing."
            )
            
        # write_file 覆写，但只读了部分行或有单行截断 ──▶ 拒绝，提示读完或改用 edit_file
        if tool_name == "write_file" and not state.complete:
            if state.line_truncated:
                return (
                    f"Error: '{raw_path}' had truncated long lines when read, so overwriting "
                    "the whole file with write_file could lose content. "
                    "Use edit_file for targeted changes instead."
                )
            return (
                f"Error: '{raw_path}' was only partially read in this session. "
                f"Read the remaining lines with read_file before overwriting '{raw_path}', "
                "or use edit_file for targeted changes."
            )

        return None

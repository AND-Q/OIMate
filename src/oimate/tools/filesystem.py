"""文件系统基础工具，提供 read_file、write_file 与 edit_file"""

from __future__ import annotations

import stat
from pathlib import Path
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult
from oimate.tools.path_safety import check_path_read, check_path_write

# 单次读取文件的大小上限（10 MB），防止误读超大文件撑爆内存
MAX_READ_FILE_BYTES = 10 * 1024 * 1024
# 单行返回的最大字符数，超出时截断该行并标注原始长度
MAX_LINE_CHARS = 2_000


def resolve_tool_path(raw_path: str, workspace: Path) -> Path:
    """将相对路径基于 workspace 解析为绝对路径"""
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = workspace / p
    return p.resolve()


class ReadFileTool:
    """读取 UTF-8 文本文件，支持按 1-based 闭区间指定起止行号"""

    name: str = "read_file"
    description: str = (
        "Read a text file from the workspace with 1-based line numbers. "
        "Optionally specify start_line and end_line (inclusive) to read a slice."
    )
    risk_level: RiskLevel = "read"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path to the file (relative to workspace or absolute).",
            },
            "start_line": {
                "type": "integer",
                "minimum": 1,
                "description": "Optional 1-based inclusive starting line number.",
            },
            "end_line": {
                "type": "integer",
                "minimum": 1,
                "description": "Optional 1-based inclusive ending line number.",
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    }

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_path = arguments.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return ToolResult(
                content="Error: 'path' must be a non-empty string.",
                is_error=True,
                status="error",
            )

        start_line = arguments.get("start_line")
        end_line = arguments.get("end_line")
        if start_line is not None and (not isinstance(start_line, int) or start_line < 1):
            return ToolResult(
                content="Error: 'start_line' must be an integer >= 1.",
                is_error=True,
                status="error",
            )
        if end_line is not None and (not isinstance(end_line, int) or end_line < 1):
            return ToolResult(
                content="Error: 'end_line' must be an integer >= 1.",
                is_error=True,
                status="error",
            )
        if start_line is not None and end_line is not None and end_line < start_line:
            return ToolResult(
                content="Error: 'end_line' must be >= 'start_line'.",
                is_error=True,
                status="error",
            )

        target, path_err = check_path_read(raw_path, ctx.workspace)
        if path_err is not None or target is None:
            return ToolResult(
                content=path_err or f"Error: invalid path: {raw_path}",
                is_error=True,
                status="error",
            )
        if not target.exists():
            return ToolResult(
                content=f"Error: file not found: {raw_path}",
                is_error=True,
                status="error",
            )
        if target.is_dir():
            return ToolResult(
                content=f"Error: path is a directory, not a file: {raw_path}",
                is_error=True,
                status="error",
            )

        try:
            st = target.stat()
        except OSError as exc:
            return ToolResult(
                content=f"Error reading file '{raw_path}': {exc}",
                is_error=True,
                status="error",
            )

        # 拒绝设备文件（如 /dev/zero）、FIFO 命名管道、Socket 等非普通文件，避免卡死或撑爆内存
        if not stat.S_ISREG(st.st_mode):
            return ToolResult(
                content=f"Error: '{raw_path}' is not a regular file.",
                is_error=True,
                status="error",
            )

        if st.st_size > MAX_READ_FILE_BYTES:
            return ToolResult(
                content=(
                    f"Error: '{raw_path}' is too large to read directly "
                    f"({st.st_size} bytes > {MAX_READ_FILE_BYTES} bytes limit). "
                    "Use shell (e.g. head, tail, sed) to inspect a slice."
                ),
                is_error=True,
                status="error",
            )

        try:
            raw_bytes = target.read_bytes()
        except OSError as exc:
            return ToolResult(
                content=f"Error reading file '{raw_path}': {exc}",
                is_error=True,
                status="error",
            )

        if b"\x00" in raw_bytes[:4096]:
            return ToolResult(
                content=f"Error: '{raw_path}' appears to be a binary file.",
                is_error=True,
                status="error",
            )

        text = raw_bytes.decode("utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        if total == 0:
            return ToolResult(
                content=f"(empty file: {raw_path})",
                metadata={
                    "path": str(target),
                    "mtime_ns": st.st_mtime_ns, # 文件最后修改时间
                    "size": st.st_size, # 文件大小
                    "start_line": 0,
                    "end_line": 0,
                    "total_lines": 0,
                    "line_truncated": False,
                },
            )

        start = start_line or 1
        end = min(end_line or total, total)
        if start > total:
            return ToolResult(
                content=f"Error: start_line {start} exceeds file length ({total} lines).",
                is_error=True,
                status="error",
            )

        # 预留顶部摘要行的字符数，正文按行边界分页截断，但始终至少返回 1 行
        header_reserve = len(f"# {raw_path} (lines {start}-{end} of {total})\n")
        body_budget = max(0, ctx.max_output_chars - header_reserve)

        numbered: list[str] = []
        used_chars = 0
        actual_end = start
        truncated = False
        line_truncated = False

        for lineno in range(start, end + 1):
            raw_line = lines[lineno - 1]
            # 单行过长时截断并标注原始长度，避免撑爆输出限制
            line_was_truncated = len(raw_line) > MAX_LINE_CHARS
            if line_was_truncated:
                display_line = (
                    f"{raw_line[:MAX_LINE_CHARS]}... "
                    f"[line truncated: {len(raw_line)} chars total]"
                )
            else:
                display_line = raw_line

            formatted = f"{lineno}: {display_line}"
            added = len(formatted) + (1 if numbered else 0)
            if numbered and used_chars + added > body_budget:
                truncated = True
                break
            numbered.append(formatted)
            used_chars += added
            actual_end = lineno
            if line_was_truncated:
                line_truncated = True

        # 顶部摘要行：标明文件路径、本次实际返回的起止行范围和总行数
        header = f"# {raw_path} (lines {start}-{actual_end} of {total})"
        result_text = header + "\n" + "\n".join(numbered)
        if truncated:
            result_text += (
                f"\n[Output truncated at char limit ({ctx.max_output_chars}). "
                f'Continue with read_file(path="{raw_path}", start_line={actual_end + 1})]'
            )
        return ToolResult(
            content=result_text,
            metadata={
                "path": str(target),
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
                "start_line": start,
                "end_line": actual_end,
                "total_lines": total,
                "line_truncated": line_truncated,
            },
        )


class WriteFileTool:
    """创建或覆写 UTF-8 文本文件，缺失的父目录会自动创建"""

    name: str = "write_file"
    description: str = (
        "Create a new UTF-8 text file or overwrite an existing one. "
        "Missing parent directories are created automatically."
    )
    risk_level: RiskLevel = "write"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path to the file (relative to workspace or absolute).",
            },
            "content": {
                "type": "string",
                "description": "Full text content to write to the file.",
            },
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    }

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_path = arguments.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return ToolResult(
                content="Error: 'path' must be a non-empty string.",
                is_error=True,
                status="error",
            )

        content = arguments.get("content")
        if not isinstance(content, str):
            return ToolResult(
                content="Error: 'content' must be a string.",
                is_error=True,
                status="error",
            )

        target, path_err = check_path_write(
            raw_path,
            ctx.workspace,
            oimate_home=ctx.oimate_home,
            session_id=ctx.session_id,
        )
        if path_err is not None or target is None:
            return ToolResult(
                content=path_err or f"Error: invalid path: {raw_path}",
                is_error=True,
                status="error",
            )
        existed = target.exists()
        if existed:
            if target.is_dir():
                return ToolResult(
                    content=f"Error: path is a directory, not a file: {raw_path}",
                    is_error=True,
                    status="error",
                )
            try:
                st = target.stat()
            except OSError as exc:
                return ToolResult(
                    content=f"Error inspecting file '{raw_path}': {exc}",
                    is_error=True,
                    status="error",
                )
            if not stat.S_ISREG(st.st_mode):
                return ToolResult(
                    content=f"Error: '{raw_path}' is not a regular file.",
                    is_error=True,
                    status="error",
                )

        encoded = content.encode("utf-8")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded)
        except OSError as exc:
            return ToolResult(
                content=f"Error writing file '{raw_path}': {exc}",
                is_error=True,
                status="error",
            )

        action = "Overwrote" if existed else "Created"
        line_count = len(content.splitlines())
        return ToolResult(
            content=f"{action} {raw_path} ({len(encoded)} bytes, {line_count} lines)."
        )


class EditFileTool:
    """对已有 UTF-8 文本文件执行精确文本替换，默认要求旧文本唯一匹配"""

    name: str = "edit_file"
    description: str = (
        "Edit an existing UTF-8 text file by replacing an exact text match. "
        "By default old_string must appear exactly once; set replace_all=true to replace all."
    )
    risk_level: RiskLevel = "write"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path to the file (relative to workspace or absolute).",
            },
            "old_string": {
                "type": "string",
                "description": "Exact existing text to replace (must be non-empty).",
            },
            "new_string": {
                "type": "string",
                "description": "Replacement text (may be empty to delete old_string).",
            },
            "replace_all": {
                "type": "boolean",
                "description": "Replace every occurrence of old_string when true (default: false).",
            },
        },
        "required": ["path", "old_string", "new_string"],
        "additionalProperties": False,
    }

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_path = arguments.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return ToolResult(
                content="Error: 'path' must be a non-empty string.",
                is_error=True,
                status="error",
            )

        old_string = arguments.get("old_string")
        if not isinstance(old_string, str) or not old_string:
            return ToolResult(
                content="Error: 'old_string' must be a non-empty string.",
                is_error=True,
                status="error",
            )

        new_string = arguments.get("new_string")
        if not isinstance(new_string, str):
            return ToolResult(
                content="Error: 'new_string' must be a string.",
                is_error=True,
                status="error",
            )

        replace_all = arguments.get("replace_all", False)
        if not isinstance(replace_all, bool):
            return ToolResult(
                content="Error: 'replace_all' must be a boolean.",
                is_error=True,
                status="error",
            )

        if old_string == new_string:
            return ToolResult(
                content="Error: 'old_string' and 'new_string' must be different.",
                is_error=True,
                status="error",
            )

        target, path_err = check_path_write(
            raw_path,
            ctx.workspace,
            oimate_home=ctx.oimate_home,
            session_id=ctx.session_id,
        )
        if path_err is not None or target is None:
            return ToolResult(
                content=path_err or f"Error: invalid path: {raw_path}",
                is_error=True,
                status="error",
            )
        if not target.exists():
            return ToolResult(
                content=f"Error: file not found: {raw_path}",
                is_error=True,
                status="error",
            )
        if target.is_dir():
            return ToolResult(
                content=f"Error: path is a directory, not a file: {raw_path}",
                is_error=True,
                status="error",
            )

        try:
            st = target.stat()
        except OSError as exc:
            return ToolResult(
                content=f"Error inspecting file '{raw_path}': {exc}",
                is_error=True,
                status="error",
            )

        if not stat.S_ISREG(st.st_mode):
            return ToolResult(
                content=f"Error: '{raw_path}' is not a regular file.",
                is_error=True,
                status="error",
            )

        if st.st_size > MAX_READ_FILE_BYTES:
            return ToolResult(
                content=(
                    f"Error: '{raw_path}' is too large to edit directly "
                    f"({st.st_size} bytes > {MAX_READ_FILE_BYTES} bytes limit)."
                ),
                is_error=True,
                status="error",
            )

        try:
            raw_bytes = target.read_bytes()
        except OSError as exc:
            return ToolResult(
                content=f"Error reading file '{raw_path}': {exc}",
                is_error=True,
                status="error",
            )

        if b"\x00" in raw_bytes[:4096]:
            return ToolResult(
                content=f"Error: '{raw_path}' appears to be a binary file.",
                is_error=True,
                status="error",
            )

        # 编辑前严格按 UTF-8 解码，避免替换非法字节后写回破坏原文件
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            return ToolResult(
                content=f"Error: '{raw_path}' is not valid UTF-8 ({exc}).",
                is_error=True,
                status="error",
            )

        count = text.count(old_string)
        if count == 0:
            return ToolResult(
                content=f"Error: 'old_string' not found in '{raw_path}'. File was not modified.",
                is_error=True,
                status="error",
            )
        if count > 1 and not replace_all:
            return ToolResult(
                content=(
                    f"Error: 'old_string' matched {count} times in '{raw_path}'. "
                    "Provide more surrounding context to make it unique, "
                    "or set replace_all=true. File was not modified."
                ),
                is_error=True,
                status="error",
            )

        updated = text.replace(old_string, new_string)
        try:
            target.write_bytes(updated.encode("utf-8"))
        except OSError as exc:
            return ToolResult(
                content=f"Error writing file '{raw_path}': {exc}",
                is_error=True,
                status="error",
            )

        unit = "occurrence" if count == 1 else "occurrences"
        return ToolResult(content=f"Edited {raw_path}: replaced {count} {unit}.")

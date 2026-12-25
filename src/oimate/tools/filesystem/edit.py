"""文件精确编辑工具（edit_file），默认要求旧文本唯一匹配且保留原换行风格"""

from __future__ import annotations

import stat
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult
from oimate.tools.filesystem.read import MAX_READ_FILE_BYTES
from oimate.tools.filesystem.safety import check_path_write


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

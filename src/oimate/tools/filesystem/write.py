"""文件写入工具（write_file），支持新建或覆写 UTF-8 文本文件并自动建父目录"""

from __future__ import annotations

import stat
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult
from oimate.tools.filesystem.safety import check_path_write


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

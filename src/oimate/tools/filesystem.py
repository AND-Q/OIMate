"""文件系统基础工具，当前提供 read_file。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult


def resolve_tool_path(raw_path: str, workspace: Path) -> Path:
    """将相对路径基于 workspace 解析为绝对路径。"""
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = workspace / p
    return p.resolve()


class ReadFileTool:
    """读取 UTF-8 文本文件，支持按 1-based 闭区间指定起止行号。"""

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

        target = resolve_tool_path(raw_path, ctx.workspace)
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
            return ToolResult(content=f"(empty file: {raw_path})")

        start = start_line or 1
        end = min(end_line or total, total)
        if start > total:
            return ToolResult(
                content=f"Error: start_line {start} exceeds file length ({total} lines).",
                is_error=True,
                status="error",
            )

        # numbered：由「行号: 该行内容」格式字符串组成的列表，行号从 1 开始计数
        numbered = [f"{lineno}: {lines[lineno - 1]}" for lineno in range(start, end + 1)]
        # header：顶部摘要行，依次标明文件路径、本次读取的起止行范围和总行数
        header = f"# {raw_path} (lines {start}-{end} of {total})"
        return ToolResult(content=header + "\n" + "\n".join(numbered))

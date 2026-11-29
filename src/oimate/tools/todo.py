"""计划复述工具（todo_write），供模型在多步任务中维护并复述当前清单"""

from __future__ import annotations

import re
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult

# 任务状态枚举与对应展示图标
TODO_STATUSES = ("pending", "in_progress", "completed", "cancelled")
TODO_STATUS_ICONS: dict[str, str] = {
    "pending": "[ ]",
    "in_progress": "[~]",
    "completed": "[x]",
    "cancelled": "[-]",
}
# 汇总计数时的固定展示顺序
_SUMMARY_STATUS_ORDER = ("completed", "in_progress", "pending", "cancelled")
# 防止模型单次提交过长清单撑爆上下文
MAX_TODO_ITEMS = 30
MAX_TODO_CONTENT_CHARS = 200
_WHITESPACE_RUN_RE = re.compile(r"\s+")


def format_todo_lines(todos: list[dict[str, str]]) -> list[str]:
    """将结构化任务列表格式化为带序号与状态标记的行列表"""
    lines: list[str] = []
    for idx, item in enumerate(todos, start=1):
        icon = TODO_STATUS_ICONS.get(item["status"], "[ ]")
        lines.append(f"{idx}. {icon} {item['content']}")
    return lines


class TodoWriteTool:
    """接收完整任务清单并返回格式化结果，清单随事件流落库，不写入 system prompt"""

    name: str = "todo_write"
    description: str = (
        "Update and recite the current task checklist for multi-step work. "
        "Submit the full list of items with statuses (pending, in_progress, completed, cancelled); "
        "pass an empty list to clear it."
    )
    risk_level: RiskLevel = "read"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "todos": {
                "type": "array",
                "description": (
                    f"Full current task checklist (0 to {MAX_TODO_ITEMS} items). "
                    "Pass [] to clear."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "Concise task description (non-empty).",
                        },
                        "status": {
                            "type": "string",
                            "enum": list(TODO_STATUSES),
                            "description": "Current status of the task.",
                        },
                    },
                    "required": ["content", "status"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["todos"],
        "additionalProperties": False,
    }

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del ctx  # todo_write 无状态，不依赖工作区
        raw_todos = arguments.get("todos")
        if not isinstance(raw_todos, list):
            return ToolResult(
                content="Error: 'todos' must be a list of task objects.",
                is_error=True,
                status="error",
            )
        if len(raw_todos) > MAX_TODO_ITEMS:
            return ToolResult(
                content=f"Error: 'todos' exceeds the maximum of {MAX_TODO_ITEMS} items.",
                is_error=True,
                status="error",
            )

        normalized: list[dict[str, str]] = []
        for idx, item in enumerate(raw_todos, start=1):
            if not isinstance(item, dict):
                return ToolResult(
                    content=f"Error: todo item #{idx} must be an object.",
                    is_error=True,
                    status="error",
                )
            raw_content = item.get("content")
            if not isinstance(raw_content, str) or not raw_content.strip():
                return ToolResult(
                    content=f"Error: todo item #{idx} 'content' must be a non-empty string.",
                    is_error=True,
                    status="error",
                )
            content = _WHITESPACE_RUN_RE.sub(" ", raw_content).strip()
            if len(content) > MAX_TODO_CONTENT_CHARS:
                return ToolResult(
                    content=(
                        f"Error: todo item #{idx} 'content' exceeds "
                        f"{MAX_TODO_CONTENT_CHARS} characters."
                    ),
                    is_error=True,
                    status="error",
                )

            status = item.get("status")
            if not isinstance(status, str) or status not in TODO_STATUSES:
                allowed = ", ".join(TODO_STATUSES)
                return ToolResult(
                    content=f"Error: todo item #{idx} 'status' must be one of: {allowed}.",
                    is_error=True,
                    status="error",
                )
            normalized.append({"content": content, "status": status})

        if not normalized:
            return ToolResult(
                content="Todo list cleared (0 items).",
                metadata={"todos": []},
            )

        counts = {st: 0 for st in TODO_STATUSES}
        for item in normalized:
            counts[item["status"]] += 1
        summary_parts = [f"{counts[st]} {st}" for st in _SUMMARY_STATUS_ORDER if counts[st] > 0]
        header = f"# Todo List ({', '.join(summary_parts)})"
        body = "\n".join([header, *format_todo_lines(normalized)])
        return ToolResult(content=body, metadata={"todos": normalized})

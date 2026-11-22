"""L1 工具协议、返回结果类型以及按名称字典序排序的注册表。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

RiskLevel = Literal["read", "write", "exec", "network"]
ToolStatus = Literal["ok", "error", "denied", "timeout", "cancelled"]


@dataclass(frozen=True)
class ToolContext:
    """提供给 L1 工具的无状态执行上下文。"""

    workspace: Path
    shell_timeout_s: int = 60


@dataclass(frozen=True)
class ToolResult:
    """返回给 L2 层的原始工具执行结果。"""

    content: str
    is_error: bool = False
    status: ToolStatus = "ok"


class Tool(Protocol):
    """所有 L1 工具需实现的协议。"""

    name: str
    description: str
    parameters: dict[str, Any]
    risk_level: RiskLevel

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult: ...


class ToolRegistry:
    """按工具名称字典序暴露工具的注册表，保证工具列表顺序确定。"""

    def __init__(self, tools: list[Tool] | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools or []:
            self.register(tool)

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Duplicate tool registration: '{tool.name}'")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools.keys())

    def all_sorted(self) -> list[Tool]:
        return [self._tools[name] for name in sorted(self._tools.keys())]

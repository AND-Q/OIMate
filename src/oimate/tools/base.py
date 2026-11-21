"""Tool protocol, result types, and deterministically sorted registry (Layer 1)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

RiskLevel = Literal["read", "write", "exec", "network"]
ToolStatus = Literal["ok", "error", "denied", "timeout", "cancelled"]


@dataclass(frozen=True)
class ToolContext:
    """Stateless execution context provided to L1 tools."""

    workspace: Path
    shell_timeout_s: int = 60


@dataclass(frozen=True)
class ToolResult:
    """Raw tool execution result returned to Layer 2."""

    content: str
    is_error: bool = False
    status: ToolStatus = "ok"


class Tool(Protocol):
    """Protocol implemented by every Layer 1 tool."""

    name: str
    description: str
    parameters: dict[str, Any]
    risk_level: RiskLevel

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult: ...


class ToolRegistry:
    """Registry that exposes tools in deterministic alphabetical order by name."""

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

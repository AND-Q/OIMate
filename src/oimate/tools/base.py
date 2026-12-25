"""L1 工具层协议、返回结果类型与按名称排序的工具注册表"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

RiskLevel = Literal["read", "write", "exec", "network"]
ToolStatus = Literal["ok", "error", "denied", "timeout", "cancelled"]


@dataclass(frozen=True)
class ToolContext:
    """传给 L1 工具的无状态执行上下文，包含工作目录、超时、输出上限与可选会话/调用 ID"""

    workspace: Path
    shell_timeout_s: int = 60
    max_output_chars: int = 12_000
    session_id: str | None = None
    call_id: str | None = None
    oimate_home: Path | None = None


@dataclass(frozen=True)
class ToolResult:
    """工具执行完返回给上层的原始结果"""

    content: str
    is_error: bool = False
    status: ToolStatus = "ok"
    # 可选结构化元信息（如文件读取快照），仅由 L2 消费与落库，不发给模型
    metadata: dict[str, Any] | None = None


class Tool(Protocol):
    """所有 L1 工具必须实现的统一接口"""

    name: str
    description: str
    parameters: dict[str, Any]
    risk_level: RiskLevel

    async def execute(
        self,
        arguments: dict[str, Any],
        ctx: ToolContext,
    ) -> ToolResult: ...


class ToolRegistry:
    """工具注册表：始终按工具名称字母序输出，避免工具顺序变化破坏 KV Cache"""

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

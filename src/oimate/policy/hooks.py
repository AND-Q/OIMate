"""L2 内置工具调用 Hook 管道，负责工具执行前拦截与执行后结果改写"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from oimate.providers.base import ToolCall
from oimate.session.events import SessionEvent
from oimate.tools.base import ToolResult


@dataclass(frozen=True)
class HookContext:
    """传给 Hook 的只读运行与会话上下文"""

    workspace: Path
    session_outputs_dir: Path
    oimate_home: Path
    events: tuple[SessionEvent, ...]


@dataclass(frozen=True)
class PreToolDecision:
    """PreToolUse Hook 的判定结果，allowed 为 False 时拦截本次工具调用"""

    allowed: bool = True
    reason: str = ""
    hook_name: str = ""

    @classmethod
    def allow(cls) -> PreToolDecision:
        """放行本次工具调用"""
        return cls(allowed=True)

    @classmethod
    def block(cls, reason: str, *, hook_name: str = "") -> PreToolDecision:
        """拦截本次工具调用并附带原因"""
        return cls(allowed=False, reason=reason, hook_name=hook_name)


class PreToolUseHook(Protocol):
    """工具执行前钩子协议"""

    name: str

    def pre_tool_use(self, call: ToolCall, ctx: HookContext) -> PreToolDecision: ...


class PostToolUseHook(Protocol):
    """工具执行后钩子协议，可返回改写后的 ToolResult"""

    name: str

    def post_tool_use(
        self,
        call: ToolCall,
        result: ToolResult,
        ctx: HookContext,
    ) -> ToolResult: ...


class HookPipeline:
    """按注册顺序串行执行 PreToolUse 与 PostToolUse 钩子的管道"""

    def __init__(
        self,
        *,
        pre_hooks: Sequence[PreToolUseHook] = (),
        post_hooks: Sequence[PostToolUseHook] = (),
    ) -> None:
        self._pre_hooks: tuple[PreToolUseHook, ...] = tuple(pre_hooks)
        self._post_hooks: tuple[PostToolUseHook, ...] = tuple(post_hooks)

    def run_pre(self, call: ToolCall, ctx: HookContext) -> PreToolDecision:
        """依次执行全部 PreToolUse 钩子，遇到首个拦截立即短路返回"""
        for hook in self._pre_hooks:
            decision = hook.pre_tool_use(call, ctx)
            if not decision.allowed:
                hook_name = decision.hook_name or hook.name
                return PreToolDecision.block(decision.reason, hook_name=hook_name)
        return PreToolDecision.allow()

    def run_post(self, call: ToolCall, result: ToolResult, ctx: HookContext) -> ToolResult:
        """依次执行全部 PostToolUse 钩子，将前一个钩子的输出传给下一个"""
        current = result
        for hook in self._post_hooks:
            current = hook.post_tool_use(call, current, ctx)
        return current

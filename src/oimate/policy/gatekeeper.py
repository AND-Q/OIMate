"""L2 工具调用权限检查器，决定自动放行、弹窗询问还是直接拒绝"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from oimate.config import PolicyConfig
from oimate.tools.base import Tool

ApprovalResponse = Literal["once", "session", "deny"]


@dataclass(frozen=True)
class ApprovalRequest:
    """需要人工确认的工具调用请求信息"""

    call_id: str
    tool_name: str
    arguments: dict[str, Any]
    reason: str


@dataclass(frozen=True)
class ApprovalDecision:
    """Gatekeeper 返回的审批结果，包含决定类型、原因与生效范围"""

    decision: Literal["allow", "ask_approved", "ask_denied", "deny"]
    reason: str
    scope: Literal["once", "session", "rule"]

    @property
    def permitted(self) -> bool:
        return self.decision in ("allow", "ask_approved")


ApprovalCallback = Callable[[ApprovalRequest], Awaitable[ApprovalResponse]]

# 内置默认拦截的危险 Shell 命令正则，如删根目录、格式化磁盘、Fork 炸弹等
DEFAULT_DENY_SHELL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "recursive delete of root or home",
        re.compile(
            r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*[rf]?\s+(/(\s|$)|/\*|~/?(\s|$)|\$HOME/?(\s|$))"
        ),
    ),
    ("filesystem format command (mkfs)", re.compile(r"\bmkfs(\.\w+)?\b")),
    ("raw disk overwrite (dd of=/dev/)", re.compile(r"\bdd\b.*\bof=/dev/")),
    ("fork bomb", re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:")),
    ("pipe remote download directly to shell", re.compile(r"\b(curl|wget)\b[^|]*\|\s*(ba)?sh\b")),
    ("system shutdown or reboot", re.compile(r"\b(shutdown|reboot|halt|poweroff)\b")),
)


# 无论白名单或会话授权如何设置，每次调用都必须人工确认的持久化高敏感工具
_ALWAYS_CONFIRM_TOOLS: frozenset[str] = frozenset({"memory", "save_skill"})


class Gatekeeper:
    """按策略判断工具是否可执行，并在当前进程内存中记录“本会话总是允许”的工具"""

    def __init__(
        self,
        policy: PolicyConfig | None = None,
        *,
        approval_callback: ApprovalCallback | None = None,
    ) -> None:
        self._policy = policy or PolicyConfig()
        self._approval_callback = approval_callback
        self._session_allowed: set[str] = set()
        self._extra_deny_patterns: list[tuple[str, re.Pattern[str]]] = [
            (f"custom deny rule '{pat}'", re.compile(pat))
            for pat in self._policy.deny_shell_patterns
        ]

    def _check_dangerous_shell(self, command: str) -> str | None:
        # 给它一条 shell 命令，它检查命令是否命中任何一条危险规则
        # 命中就返回拒绝原因，没命中就返回 None
        for label, pattern in (*DEFAULT_DENY_SHELL_PATTERNS, *self._extra_deny_patterns):
            if pattern.search(command):
                return f"Blocked dangerous shell command ({label})."
        return None

    async def authorize(
        self,
        *,
        call_id: str,
        tool: Tool,
        arguments: dict[str, Any],
    ) -> ApprovalDecision:
        # 1. 显式配在黑名单 deny_tools 里的工具直接拒绝
        if tool.name in self._policy.deny_tools:
            return ApprovalDecision(
                decision="deny",
                reason=f"Tool '{tool.name}' is denied by policy.",
                scope="rule",
            )

        # 2. 危险 Shell 命令硬拦截优先级最高，即使选过“本会话总是允许”也要拦住
        if tool.name == "shell":
            cmd = arguments.get("command")
            if isinstance(cmd, str):
                blocked = self._check_dangerous_shell(cmd)
                if blocked:
                    return ApprovalDecision(decision="deny", reason=blocked, scope="rule")

        # 3. 非强制确认工具：命中配置白名单，或属于只读/联网读取工具，直接自动放行
        always_confirm = tool.name in _ALWAYS_CONFIRM_TOOLS
        if not always_confirm:
            if tool.name in self._policy.allow_tools:
                return ApprovalDecision(
                    decision="allow",
                    reason=f"Tool '{tool.name}' is allowed by policy.",
                    scope="rule",
                )
            if tool.risk_level in ("read", "network"):
                reason = (
                    "Read-only tool allowed by default."
                    if tool.risk_level == "read"
                    else "Network tool allowed by default."
                )
                return ApprovalDecision(
                    decision="allow",
                    reason=reason,
                    scope="rule",
                )

            # 4. 命中当前进程的会话级授权；刻意不写磁盘，resume 恢复会话后需要重新确认
            if tool.name in self._session_allowed:
                return ApprovalDecision(
                    decision="allow",
                    reason=f"Tool '{tool.name}' approved for current session.",
                    scope="session",
                )

        # 5. 其余情况调用回调弹窗询问用户；未配置回调时默认拒绝，避免误放行
        if self._approval_callback is None:
            return ApprovalDecision(
                decision="ask_denied",
                reason=(
                    f"Tool '{tool.name}' requires approval, "
                    "but no approval handler is configured."
                ),
                scope="once",
            )

        reason = (
            f"Tool '{tool.name}' writes persistent state and always requires confirmation."
            if always_confirm
            else f"Tool '{tool.name}' (risk={tool.risk_level}) requires confirmation."
        )
        req = ApprovalRequest(
            call_id=call_id,
            tool_name=tool.name,
            arguments=arguments,
            reason=reason,
        )
        reply = await self._approval_callback(req)
        if reply == "session":
            if always_confirm:
                return ApprovalDecision(
                    decision="ask_approved",
                    reason=(
                        f"Approved once by user ('{tool.name}' always requires confirmation)."
                    ),
                    scope="once",
                )
            self._session_allowed.add(tool.name)
            return ApprovalDecision(
                decision="ask_approved",
                reason="Approved by user for current session.",
                scope="session",
            )
        if reply == "once":
            return ApprovalDecision(
                decision="ask_approved",
                reason="Approved once by user.",
                scope="once",
            )
        return ApprovalDecision(
            decision="ask_denied",
            reason="Denied by user.",
            scope="once",
        )

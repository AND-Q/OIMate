"""L2 工具调用的确定性 allow / ask / deny 权限守门器（Gatekeeper）。"""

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
    call_id: str
    tool_name: str
    arguments: dict[str, Any]
    reason: str


@dataclass(frozen=True)
class ApprovalDecision:
    decision: Literal["allow", "ask_approved", "ask_denied", "deny"]
    reason: str
    scope: Literal["once", "session", "rule"]

    @property
    def permitted(self) -> bool:
        return self.decision in ("allow", "ask_approved")


ApprovalCallback = Callable[[ApprovalRequest], Awaitable[ApprovalResponse]]

# 默认硬拦截的破坏性或远程代码执行 Shell 命令模式。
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


class Gatekeeper:
    """评估 allow / ask / deny 规则，并维护仅限当前进程的会话级授权。"""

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
        # 1. 显式工具级黑名单（deny_tools）始终具有最高优先级。
        if tool.name in self._policy.deny_tools:
            return ApprovalDecision(
                decision="deny",
                reason=f"Tool '{tool.name}' is denied by policy.",
                scope="rule",
            )

        # 2. 危险 Shell 命令硬拦截始终生效，即使该工具已被“本会话总是允许”。
        if tool.name == "shell":
            cmd = arguments.get("command")
            if isinstance(cmd, str):
                blocked = self._check_dangerous_shell(cmd)
                if blocked:
                    return ApprovalDecision(decision="deny", reason=blocked, scope="rule")

        # 3. 检查配置的白名单或只读风险等级。
        if tool.name in self._policy.allow_tools:
            return ApprovalDecision(
                decision="allow",
                reason=f"Tool '{tool.name}' is allowed by policy.",
                scope="rule",
            )
        if tool.risk_level == "read":
            return ApprovalDecision(
                decision="allow",
                reason="Read-only tool allowed by default.",
                scope="rule",
            )

        # 4. 仅限当前进程的会话级授权（刻意不持久化，resume 后需重新确认）。
        if tool.name in self._session_allowed:
            return ApprovalDecision(
                decision="allow",
                reason=f"Tool '{tool.name}' approved for current session.",
                scope="session",
            )

        # 5. 其余情况通过注入的回调请求人工审批（若未配置回调则默认拒绝，fail-closed）。
        if self._approval_callback is None:
            return ApprovalDecision(
                decision="ask_denied",
                reason=(
                    f"Tool '{tool.name}' requires approval, "
                    "but no approval handler is configured."
                ),
                scope="once",
            )

        req = ApprovalRequest(
            call_id=call_id,
            tool_name=tool.name,
            arguments=arguments,
            reason=f"Tool '{tool.name}' (risk={tool.risk_level}) requires confirmation.",
        )
        reply = await self._approval_callback(req)
        if reply == "session":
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

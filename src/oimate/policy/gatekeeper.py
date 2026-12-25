"""L2 工具调用权限检查器，支持自动审查与手动确认两种模式（无会话级放行）"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from oimate.config import PolicyConfig
from oimate.policy.reviewer import AutoReviewer
from oimate.providers.base import TokenUsage
from oimate.tools.base import Tool
from oimate.tools.web import detect_url_secret

ApprovalMode = Literal["auto", "manual"]
ApprovalResponse = Literal["once", "deny"]
ApprovalDecisionKind = Literal["allow", "auto_approved", "ask_approved", "ask_denied", "deny"]


@dataclass(frozen=True)
class ApprovalRequest:
    """需要人工确认的工具调用请求信息（供终端弹窗或未来 IM 渠道统一消费）"""

    call_id: str
    tool_name: str
    arguments: dict[str, Any]
    reason: str
    reviewer_reason: str | None = None


@dataclass(frozen=True)
class ApprovalDecision:
    """Gatekeeper 返回的审批结果，包含决定类型、原因、生效范围与审查 Token 消耗"""

    decision: ApprovalDecisionKind
    reason: str
    scope: Literal["once", "rule"]
    reviewer_usage: TokenUsage | None = None

    @property
    def permitted(self) -> bool:
        return self.decision in ("allow", "auto_approved", "ask_approved")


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


# 无论审批模式或白名单如何设置，每次调用都必须人工确认的持久化高敏感工具
_ALWAYS_CONFIRM_TOOLS: frozenset[str] = frozenset({"memory", "save_skill"})


def _is_readonly_cron_manage(tool_name: str, arguments: dict[str, Any]) -> bool:
    """判断 cron_manage 调用是否属于只读列表查询（action='list'）"""
    return tool_name == "cron_manage" and arguments.get("action") == "list"


def _requires_always_confirm(tool_name: str, arguments: dict[str, Any]) -> bool:
    """判断本次工具调用是否必须经人工确认（无人值守时直接安全拒绝）"""
    if tool_name in _ALWAYS_CONFIRM_TOOLS:
        return True
    return tool_name == "cron_manage" and not _is_readonly_cron_manage(tool_name, arguments)


class Gatekeeper:
    """按硬规则与当前审批模式（auto / manual）判定工具调用是否放行"""

    def __init__(
        self,
        policy: PolicyConfig | None = None,
        *,
        approval_callback: ApprovalCallback | None = None,
        reviewer: AutoReviewer | None = None,
    ) -> None:
        self._policy = policy or PolicyConfig()
        self._approval_callback = approval_callback
        self._reviewer = reviewer
        self._approval_mode: ApprovalMode = self._policy.approval_mode
        self._extra_deny_patterns: list[tuple[str, re.Pattern[str]]] = [
            (f"custom deny rule '{pat}'", re.compile(pat))
            for pat in self._policy.deny_shell_patterns
        ]

    @property
    def approval_mode(self) -> ApprovalMode:
        """当前生效的审批模式（进程内可随时通过 /mode 切换）"""
        return self._approval_mode

    def set_approval_mode(self, mode: ApprovalMode) -> None:
        """在当前会话进程内切换审批模式（auto 或 manual）"""
        self._approval_mode = mode

    def _check_dangerous_shell(self, command: str) -> str | None:
        # 检查 shell 命令是否命中任何内置或自定义危险正则
        for label, pattern in (*DEFAULT_DENY_SHELL_PATTERNS, *self._extra_deny_patterns):
            if pattern.search(command):
                return f"Blocked dangerous shell command ({label})."
        return None

    async def _ask_human(
        self,
        *,
        call_id: str,
        tool: Tool,
        arguments: dict[str, Any],
        reason: str,
        reviewer_reason: str | None = None,
        reviewer_usage: TokenUsage | None = None,
    ) -> ApprovalDecision:
        """通过回调向用户请求单次确认；无人值守（无回调）时直接安全拒绝"""
        if self._approval_callback is None:
            deny_reason = (
                f"{reviewer_reason} (no approval handler configured)."
                if reviewer_reason
                else (
                    f"Tool '{tool.name}' requires approval, "
                    "but no approval handler is configured."
                )
            )
            return ApprovalDecision(
                decision="ask_denied",
                reason=deny_reason,
                scope="once",
                reviewer_usage=reviewer_usage,
            )

        req = ApprovalRequest(
            call_id=call_id,
            tool_name=tool.name,
            arguments=arguments,
            reason=reason,
            reviewer_reason=reviewer_reason,
        )
        reply = await self._approval_callback(req)
        if reply == "once":
            return ApprovalDecision(
                decision="ask_approved",
                reason="Approved once by user.",
                scope="once",
                reviewer_usage=reviewer_usage,
            )
        deny_reason = (
            f"Denied by user (auto-review: {reviewer_reason})."
            if reviewer_reason
            else "Denied by user."
        )
        return ApprovalDecision(
            decision="ask_denied",
            reason=deny_reason,
            scope="once",
            reviewer_usage=reviewer_usage,
        )

    async def authorize(
        self,
        *,
        call_id: str,
        tool: Tool,
        arguments: dict[str, Any],
        workspace: str = "",
        user_message: str = "",
    ) -> ApprovalDecision:
        # 1. 显式配在黑名单 deny_tools 里的工具直接拒绝
        if tool.name in self._policy.deny_tools:
            return ApprovalDecision(
                decision="deny",
                reason=f"Tool '{tool.name}' is denied by policy.",
                scope="rule",
            )

        # 2. 硬拦截规则优先级最高（早于 allow_tools、自动放行与人工审批）
        if tool.name == "shell":
            cmd = arguments.get("command")
            if isinstance(cmd, str):
                blocked = self._check_dangerous_shell(cmd)
                if blocked:
                    return ApprovalDecision(decision="deny", reason=blocked, scope="rule")

        if tool.name == "web_fetch":
            url = arguments.get("url")
            if isinstance(url, str):
                secret_label = detect_url_secret(url)
                if secret_label is not None:
                    return ApprovalDecision(
                        decision="deny",
                        reason=(
                            "Blocked web_fetch URL containing sensitive credential "
                            f"({secret_label})."
                        ),
                        scope="rule",
                    )

        # 3. 非强制确认工具：命中配置白名单，或属于只读/联网读取工具，直接自动放行
        always_confirm = _requires_always_confirm(tool.name, arguments)
        if not always_confirm:
            if _is_readonly_cron_manage(tool.name, arguments):
                return ApprovalDecision(
                    decision="allow",
                    reason="Read-only cron_manage list action allowed by default.",
                    scope="rule",
                )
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

        # 4. 强制人工确认工具（memory / save_skill / cron_manage 写操作）：始终由用户亲自确认
        if always_confirm:
            return await self._ask_human(
                call_id=call_id,
                tool=tool,
                arguments=arguments,
                reason=(
                    f"Tool '{tool.name}' writes persistent state "
                    "and always requires confirmation."
                ),
            )

        # 5. 手动模式：直接由用户逐条确认
        base_reason = f"Tool '{tool.name}' (risk={tool.risk_level}) requires confirmation."
        if self._approval_mode == "manual":
            return await self._ask_human(
                call_id=call_id,
                tool=tool,
                arguments=arguments,
                reason=base_reason,
            )

        # 6. 自动模式：交给审查模型判定；未配置审查器、拒绝或异常时 fail-closed 升级人工确认
        if self._reviewer is None:
            return await self._ask_human(
                call_id=call_id,
                tool=tool,
                arguments=arguments,
                reason=base_reason,
                reviewer_reason=(
                    "Auto-reviewer is not configured; falling back to manual confirmation."
                ),
            )

        review = await self._reviewer.review(
            workspace=workspace,
            user_message=user_message,
            tool_name=tool.name,
            arguments=arguments,
            # 仅对外部 MCP 工具附带截断描述，帮助审查模型理解未知工具用途
            tool_description=tool.description if tool.name.startswith("mcp__") else "",
        )
        if review.decision == "allow":
            return ApprovalDecision(
                decision="auto_approved",
                reason=review.reason,
                scope="once",
                reviewer_usage=review.usage,
            )

        return await self._ask_human(
            call_id=call_id,
            tool=tool,
            arguments=arguments,
            reason=base_reason,
            reviewer_reason=review.reason,
            reviewer_usage=review.usage,
        )

"""L2 内置工具调用 Hook 管道，负责工具执行前拦截与执行后结果改写"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from oimate.providers.base import ToolCall
from oimate.session.events import SessionEvent
from oimate.tools.base import ToolResult

# 通用文件工具集合（写工具会额外触发系统目录与 OIMate 内部目录写保护）
_FILE_TOOLS = frozenset({"read_file", "write_file", "edit_file", "glob", "grep"})
_WRITE_FILE_TOOLS = frozenset({"write_file", "edit_file"})
_MEMORY_TOOLS = frozenset({"memory_read", "memory_write"})
_SKILL_WRITE_TOOLS = frozenset({"save_skill"})

# 读取会阻塞进程或泄漏运行态内存的设备与 /proc 文件
_BLOCKED_DEVICE_PATHS = frozenset(
    {
        "/dev/zero",
        "/dev/random",
        "/dev/urandom",
        "/dev/full",
        "/dev/stdin",
        "/dev/stdout",
        "/dev/stderr",
        "/dev/tty",
        "/dev/console",
        "/dev/fd/0",
        "/dev/fd/1",
        "/dev/fd/2",
    }
)
_BLOCKED_PROC_SUFFIXES = (
    "/fd/0",
    "/fd/1",
    "/fd/2",
    "/environ",
    "/cmdline",
    "/maps",
    "/smaps",
    "/mem",
)

# 放行的 .env 示例模板文件名（其余 .env / .env.* 一律视为敏感凭证文件）
_SAFE_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template", ".env.dist"})

# 用户家目录下禁止文件工具读写的凭证目录与文件
_HOME_SENSITIVE_DIRS = (".ssh", ".aws", ".gnupg", ".kube")
_HOME_SENSITIVE_FILES = (
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".docker/config.json",
)

# 禁止 write_file / edit_file 写入的系统敏感路径
_WRITE_SENSITIVE_SYSTEM_PATHS = (
    "/etc",
    "/private/etc",
    "/boot",
    "/usr",
    "/System",
    "/private/var/db",
    "/private/var/root",
    "/var/run/docker.sock",
    "/run/docker.sock",
)


def _normalize_for_deny(path: Path | str, *, case_insensitive: bool) -> str:
    """将路径转为用于黑名单前缀比对的字符串；macOS/Windows 下折叠大小写防绕过"""
    text = os.path.normpath(os.fspath(path))
    return text.casefold() if case_insensitive else text


def _is_under_path(target: Path | str, root: Path | str, *, case_insensitive: bool) -> bool:
    """判断 target 是否等于 root 或位于 root 目录之下"""
    t = _normalize_for_deny(target, case_insensitive=case_insensitive)
    r = _normalize_for_deny(root, case_insensitive=case_insensitive).rstrip(os.sep)
    return t == r or t.startswith(r + os.sep)


def _is_blocked_device_or_proc(raw_path: str) -> bool:
    """判断路径是否指向会阻塞或泄漏进程状态的设备文件或 /proc 敏感项"""
    norm = os.path.normpath(raw_path)
    if norm in _BLOCKED_DEVICE_PATHS:
        return True
    return norm.startswith("/proc/") and norm.endswith(_BLOCKED_PROC_SUFFIXES)


def _is_secret_env_file(name: str) -> bool:
    """判断文件名是否为 .env 类密钥文件（放行 .env.example 等模板）"""
    folded = name.casefold()
    if folded in _SAFE_ENV_TEMPLATES:
        return False
    return folded == ".env" or folded.startswith(".env.")


def _resolve_candidate(raw_path: str, base_dir: Path) -> Path:
    """展开波浪号并将相对路径基于 base_dir 解析为真实绝对路径"""
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    return candidate.resolve()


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


class PathSafetyHook:
    """路径安全检查钩子（Hermes 风格黑名单 + 专用目录隔离）

    放行工作区外的普通文件读取，满足个人助理跨目录查阅资料的需求；
    同时硬拦截设备文件、敏感凭证路径、.env 密钥文件以及系统/OIMate 自身敏感写路径
    """

    name: str = "path_safety"

    def __init__(
        self,
        *,
        home_dir: Path | None = None,
        case_insensitive: bool | None = None,
    ) -> None:
        self._home_dir = home_dir
        self._case_insensitive = (
            sys.platform in ("darwin", "win32") if case_insensitive is None else case_insensitive
        )

    def _effective_home(self) -> Path:
        return (self._home_dir or Path.home()).expanduser().resolve()

    def _check_scoped_root(self, raw_path: str, root: Path, label: str) -> PreToolDecision:
        """校验专用工具的路径严格落在指定根目录之内"""
        root_resolved = root.expanduser().resolve()
        target = _resolve_candidate(raw_path, root_resolved)
        if not _is_under_path(target, root_resolved, case_insensitive=False):
            return PreToolDecision.block(
                f"Path '{raw_path}' escapes the allowed {label} directory ({root_resolved})",
                hook_name=self.name,
            )
        return PreToolDecision.allow()

    def pre_tool_use(self, call: ToolCall, ctx: HookContext) -> PreToolDecision:
        """拦截高危路径、敏感凭证文件及越界的专用目录操作"""
        raw_path = call.arguments.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return PreToolDecision.allow()

        if call.name in _MEMORY_TOOLS:
            return self._check_scoped_root(raw_path, ctx.oimate_home / "memory", "memory")

        if call.name in _SKILL_WRITE_TOOLS:
            return self._check_scoped_root(raw_path, ctx.oimate_home / "skills", "skills")

        if call.name not in _FILE_TOOLS:
            return PreToolDecision.allow()

        expanded_raw = os.path.expanduser(raw_path)
        if _is_blocked_device_or_proc(expanded_raw):
            return PreToolDecision.block(
                f"Access to device or process file '{raw_path}' is blocked",
                hook_name=self.name,
            )

        resolved = _resolve_candidate(raw_path, ctx.workspace)
        if _is_blocked_device_or_proc(str(resolved)):
            return PreToolDecision.block(
                f"Resolved path '{resolved}' points to a blocked device or process file",
                hook_name=self.name,
            )

        if _is_secret_env_file(Path(expanded_raw).name) or _is_secret_env_file(resolved.name):
            return PreToolDecision.block(
                f"Access to secret environment file '{raw_path}' is blocked",
                hook_name=self.name,
            )

        home = self._effective_home()
        ci = self._case_insensitive
        for rel in (*_HOME_SENSITIVE_DIRS, *_HOME_SENSITIVE_FILES):
            sensitive = home / rel
            if _is_under_path(resolved, sensitive, case_insensitive=ci):
                return PreToolDecision.block(
                    f"Access to sensitive credential path '{raw_path}' is blocked",
                    hook_name=self.name,
                )

        if call.name in _WRITE_FILE_TOOLS:
            for sys_path in _WRITE_SENSITIVE_SYSTEM_PATHS:
                if _is_under_path(expanded_raw, sys_path, case_insensitive=ci) or _is_under_path(
                    resolved, sys_path, case_insensitive=ci
                ):
                    return PreToolDecision.block(
                        f"Writing to protected system path '{raw_path}' is blocked",
                        hook_name=self.name,
                    )
            oimate_home = ctx.oimate_home.expanduser().resolve()
            for internal in (oimate_home / "config.toml", oimate_home / "sessions"):
                if _is_under_path(resolved, internal, case_insensitive=ci):
                    return PreToolDecision.block(
                        f"Writing to internal OIMate storage '{raw_path}' is blocked",
                        hook_name=self.name,
                    )

        return PreToolDecision.allow()


def build_default_hooks() -> HookPipeline:
    """构建默认的内置 L2 Hook 管道"""
    return HookPipeline(pre_hooks=[PathSafetyHook()])

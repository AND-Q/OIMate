"""L1 文件化长期记忆存储与 memory 工具，读写 ~/.oimate/memory/USER.md 与 MEMORY.md"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from oimate.tools.base import RiskLevel, ToolContext, ToolResult

MemoryTarget = Literal["user", "memory"]

USER_FILENAME = "USER.md"
MEMORY_FILENAME = "MEMORY.md"
USER_CHAR_LIMIT = 1_500
MEMORY_CHAR_LIMIT = 2_500
MAX_MEMORY_RAW_BYTES = 1 * 1024 * 1024
USAGE_WARN_RATIO = 0.8

_TARGET_SPEC: dict[MemoryTarget, tuple[str, int]] = {
    "user": (USER_FILENAME, USER_CHAR_LIMIT),
    "memory": (MEMORY_FILENAME, MEMORY_CHAR_LIMIT),
}
_HEADING_RE = re.compile(r"^#{1,6}\s+")


@dataclass(frozen=True)
class MemoryFileSnapshot:
    """单个记忆文件的加载快照，加载时从不截断"""

    target: MemoryTarget
    filename: str
    path: Path
    entries: tuple[str, ...]
    content: str
    chars: int
    limit: int

    @property
    def summary_label(self) -> str:
        """返回供终端启动面板展示的简短用量标签，如 USER.md (120/1,500)"""
        return f"{self.filename} ({self.chars:,}/{self.limit:,})"


@dataclass(frozen=True)
class MemorySnapshot:
    """双文件长期记忆的完整加载结果"""

    user: MemoryFileSnapshot | None = None
    memory: MemoryFileSnapshot | None = None
    warnings: tuple[str, ...] = ()

    @property
    def has_content(self) -> bool:
        """是否至少有一份非空记忆文件"""
        return self.user is not None or self.memory is not None

    @property
    def summary_items(self) -> list[str]:
        """按固定顺序返回已加载记忆文件的摘要标签列表"""
        items: list[str] = []
        if self.user is not None:
            items.append(self.user.summary_label)
        if self.memory is not None:
            items.append(self.memory.summary_label)
        return items


def parse_memory_entries(text: str) -> list[str]:
    """将 Markdown 记忆文件解析为条目列表，兼容手工编辑的列表项与普通行"""
    entries: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or _HEADING_RE.match(stripped):
            continue
        if stripped.startswith(("- ", "* ", "+ ")):
            stripped = stripped[2:].strip()
        if stripped:
            entries.append(stripped)
    return entries


def normalize_entry_content(raw: str) -> str:
    """将输入内容规范化为单行短事实，避免多行文本破坏列表结构"""
    parts: list[str] = []
    for raw_line in raw.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith(("- ", "* ", "+ ")):
            stripped = stripped[2:].strip()
        if stripped:
            parts.append(stripped)
    return "; ".join(parts)


def render_memory_entries(entries: list[str]) -> str:
    """将记忆条目渲染为人类可读、可 grep 的标准 Markdown 列表"""
    return "\n".join(f"- {entry}" for entry in entries)


def _read_memory_file_text(path: Path) -> tuple[str | None, str | None]:
    """安全读取单个记忆文件，返回 (文本或 None, 告警信息或 None)；不存在时均返回 None"""
    try:
        st = path.stat()
    except FileNotFoundError:
        if path.is_symlink():
            return None, f"Skipped memory file {path}: broken symlink"
        return None, None
    except OSError as exc:
        return None, f"Skipped memory file {path}: {exc}"

    resolved = path.resolve()
    if not stat.S_ISREG(st.st_mode):
        return None, f"Skipped memory file {resolved}: not a regular file"
    if st.st_size > MAX_MEMORY_RAW_BYTES:
        return (
            None,
            f"Skipped memory file {resolved}: file size ({st.st_size:,} bytes) exceeds 1 MB limit",
        )

    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        return None, f"Skipped memory file {resolved}: {exc}"

    if b"\x00" in raw_bytes:
        return None, f"Skipped memory file {resolved}: appears to be a binary file"

    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, f"Skipped memory file {resolved}: file is not valid UTF-8"

    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return None, None
    return normalized, None


def load_memory_snapshot(memory_dir: Path) -> MemorySnapshot:
    """全文读取 USER.md 与 MEMORY.md（从不截断），供新会话启动、压缩重载与 /memory 使用"""
    warnings: list[str] = []
    loaded: dict[MemoryTarget, MemoryFileSnapshot | None] = {"user": None, "memory": None}

    for target, (filename, limit) in _TARGET_SPEC.items():
        path = memory_dir / filename
        text, warning = _read_memory_file_text(path)
        if warning is not None:
            warnings.append(warning)
            continue
        if text is None:
            continue
        entries = tuple(parse_memory_entries(text))
        loaded[target] = MemoryFileSnapshot(
            target=target,
            filename=filename,
            path=path.resolve(),
            entries=entries,
            content=text,
            chars=len(text),
            limit=limit,
        )

    return MemorySnapshot(
        user=loaded["user"],
        memory=loaded["memory"],
        warnings=tuple(warnings),
    )


def format_memory_block(snapshot: MemorySnapshot) -> str:
    """将已加载的双文件记忆格式化为注入 system_prompt 的 <memory> 块"""
    if not snapshot.has_content:
        return ""
    header = (
        "Persistent cross-workspace memory loaded at session start "
        "(frozen until compaction or a new session)."
    )
    sections: list[str] = []
    if snapshot.user is not None:
        sections.append(
            f'<user_profile chars="{snapshot.user.chars}" limit="{snapshot.user.limit}">\n'
            f"{snapshot.user.content}\n"
            "</user_profile>"
        )
    if snapshot.memory is not None:
        sections.append(
            f'<agent_memory chars="{snapshot.memory.chars}" limit="{snapshot.memory.limit}">\n'
            f"{snapshot.memory.content}\n"
            "</agent_memory>"
        )
    return "<memory>\n" + header + "\n\n" + "\n\n".join(sections) + "\n</memory>"


def _format_numbered_entries(entries: list[str]) -> str:
    """将现有条目格式化为带编号列表，便于容量已满或匹配失败时提示模型合并/修正"""
    if not entries:
        return "(no entries)"
    return "\n".join(f"{idx}. {entry}" for idx, entry in enumerate(entries, start=1))


def _atomic_write_text(path: Path, text: str) -> None:
    """通过同目录临时文件与 os.replace 原子写入记忆文件，防止中途中断破坏原文件"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


class MemoryTool:
    """长期记忆管理工具，支持对 USER.md 与 MEMORY.md 进行条目级新增、替换与删除"""

    name: str = "memory"
    risk_level: RiskLevel = "write"
    description: str = (
        "Manage persistent cross-workspace long-term memory stored in Markdown files "
        "(USER.md for user profile/preferences up to 1,500 chars; "
        "MEMORY.md for durable agent notes/environment/conventions up to 2,500 chars). "
        "Store ONLY short declarative facts useful across EVERY session; "
        "put multi-step procedures in Skills and large documents in workspace files. "
        "Writes update disk only and enter context on the next compaction or new session."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["add", "replace", "remove"],
                "description": (
                    "Operation to perform: 'add' appends a new short fact, "
                    "'replace' updates one existing entry matched by old_text, "
                    "'remove' deletes one existing entry matched by old_text."
                ),
            },
            "target": {
                "type": "string",
                "enum": ["user", "memory"],
                "description": (
                    "Target file: 'user' for USER.md (identity, preferences, habits) or "
                    "'memory' for MEMORY.md (environment facts, standing conventions, lessons)."
                ),
            },
            "content": {
                "type": "string",
                "description": (
                    "New short declarative fact (required for 'add' and 'replace'). "
                    "Stored as a single Markdown bullet entry."
                ),
            },
            "old_text": {
                "type": "string",
                "description": (
                    "Unique substring matching an existing entry to update or delete "
                    "(required for 'replace' and 'remove')."
                ),
            },
        },
        "required": ["action", "target"],
    }

    def __init__(self, memory_dir: Path | None = None) -> None:
        self._memory_dir = memory_dir or (Path.home() / ".oimate" / "memory")

    def _mutate_sync(self, arguments: dict[str, Any]) -> ToolResult:
        action = arguments.get("action")
        if action not in ("add", "replace", "remove"):
            return ToolResult(
                content="Error: 'action' must be one of 'add', 'replace', or 'remove'.",
                is_error=True,
                status="error",
            )

        target = arguments.get("target")
        if target not in _TARGET_SPEC:
            return ToolResult(
                content="Error: 'target' must be 'user' or 'memory'.",
                is_error=True,
                status="error",
            )

        filename, limit = _TARGET_SPEC[target]
        path = self._memory_dir / filename
        raw_text, read_err = _read_memory_file_text(path)
        if read_err is not None:
            return ToolResult(content=f"Error: {read_err}", is_error=True, status="error")

        entries = parse_memory_entries(raw_text) if raw_text is not None else []
        current_rendered = render_memory_entries(entries)
        current_chars = len(current_rendered)

        if action == "add":
            raw_content = arguments.get("content")
            if not isinstance(raw_content, str) or not normalize_entry_content(raw_content):
                return ToolResult(
                    content="Error: 'content' must be a non-empty string for action='add'.",
                    is_error=True,
                    status="error",
                )
            normalized = normalize_entry_content(raw_content)
            if normalized in entries:
                return ToolResult(
                    content=(
                        f"Entry already exists in {filename}; no changes made "
                        f"({current_chars:,}/{limit:,} chars, {len(entries)} entries)."
                    )
                )
            candidate = [*entries, normalized]
            new_rendered = render_memory_entries(candidate)
            if len(new_rendered) > limit:
                return ToolResult(
                    content=(
                        f"Error: cannot add entry to {filename} — would exceed limit "
                        f"({len(new_rendered):,}/{limit:,} chars, currently "
                        f"{current_chars:,}/{limit:,} chars).\n"
                        "Consolidate or remove stale entries first using action='replace' "
                        "or action='remove'. Current entries:\n"
                        f"{_format_numbered_entries(entries)}"
                    ),
                    is_error=True,
                    status="error",
                )
            updated_entries = candidate
            verb = "Added entry to"

        elif action == "replace":
            old_text = arguments.get("old_text")
            if not isinstance(old_text, str) or not old_text.strip():
                return ToolResult(
                    content="Error: 'old_text' must be a non-empty string for action='replace'.",
                    is_error=True,
                    status="error",
                )
            raw_content = arguments.get("content")
            if not isinstance(raw_content, str) or not normalize_entry_content(raw_content):
                return ToolResult(
                    content="Error: 'content' must be a non-empty string for action='replace'.",
                    is_error=True,
                    status="error",
                )
            idx, match_err = _find_unique_entry_index(entries, old_text.strip(), filename)
            if match_err is not None:
                return ToolResult(content=match_err, is_error=True, status="error")
            normalized = normalize_entry_content(raw_content)
            candidate = list(entries)
            candidate[idx] = normalized
            new_rendered = render_memory_entries(candidate)
            # 若原文件因手工编辑已超限，仍允许用更短的合并文本逐步瘦身
            if len(new_rendered) > limit and len(new_rendered) >= current_chars:
                return ToolResult(
                    content=(
                        f"Error: cannot replace entry in {filename} — result would exceed limit "
                        f"({len(new_rendered):,}/{limit:,} chars, currently "
                        f"{current_chars:,}/{limit:,} chars).\n"
                        "Shorten the merged text or remove stale entries first. Current entries:\n"
                        f"{_format_numbered_entries(entries)}"
                    ),
                    is_error=True,
                    status="error",
                )
            updated_entries = candidate
            verb = "Updated entry in"

        else:
            old_text = arguments.get("old_text")
            if not isinstance(old_text, str) or not old_text.strip():
                return ToolResult(
                    content="Error: 'old_text' must be a non-empty string for action='remove'.",
                    is_error=True,
                    status="error",
                )
            idx, match_err = _find_unique_entry_index(entries, old_text.strip(), filename)
            if match_err is not None:
                return ToolResult(content=match_err, is_error=True, status="error")
            updated_entries = [*entries[:idx], *entries[idx + 1 :]]
            new_rendered = render_memory_entries(updated_entries)
            verb = "Removed entry from"

        file_body = f"{new_rendered}\n" if new_rendered else ""
        try:
            _atomic_write_text(path, file_body)
        except OSError as exc:
            return ToolResult(
                content=f"Error writing {filename}: {exc}",
                is_error=True,
                status="error",
            )

        new_chars = len(new_rendered)
        usage_note = f"{new_chars:,}/{limit:,} chars ({len(updated_entries)} entries)"
        warn_note = (
            " Approaching capacity limit — consider consolidating soon."
            if new_chars >= int(limit * USAGE_WARN_RATIO)
            else ""
        )
        return ToolResult(
            content=(
                f"{verb} {filename} ({usage_note}).{warn_note} "
                "Saved to disk; updated memory will enter context on the next compaction "
                "or new session."
            )
        )

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del ctx
        return await asyncio.to_thread(self._mutate_sync, arguments)


def _find_unique_entry_index(
    entries: list[str],
    old_text: str,
    filename: str,
) -> tuple[int, str | None]:
    """按子串唯一匹配一条现有记忆，命中 0 条或多条时返回附带条目的错误说明"""
    matches = [idx for idx, entry in enumerate(entries) if old_text in entry]
    if not matches:
        return (
            -1,
            f"Error: no entry in {filename} matched '{old_text}'. Current entries:\n"
            f"{_format_numbered_entries(entries)}",
        )
    if len(matches) > 1:
        matched_lines = "\n".join(f"{i + 1}. {entries[i]}" for i in matches)
        return (
            -1,
            f"Error: '{old_text}' matched {len(matches)} entries in {filename}; "
            f"provide a more specific substring:\n{matched_lines}",
        )
    return matches[0], None

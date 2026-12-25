"""文件内容搜索工具（grep），支持正则与字面量匹配、文件过滤与结果截断"""

from __future__ import annotations

import asyncio
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult
from oimate.tools.filesystem.safety import check_path_read
from oimate.tools.search.common import (
    DEFAULT_IGNORED_DIRS,
    compile_glob_patterns,
    iter_walk_files,
    normalize_glob_pattern,
    resolve_display_base,
    resolve_search_dir,
)

# grep 单次最多返回的匹配行数
MAX_GREP_MATCHES = 100
# grep 单次目录搜索最多读取的文件数
MAX_GREP_SCANNED_FILES = 10_000
# grep 单文件大小上限（2 MB），防止目录扫描误读超大日志或打包产物
MAX_GREP_FILE_BYTES = 2 * 1024 * 1024
# grep 单条命中行的最大展示字符数，超出时以命中位置为中心截窗
MAX_GREP_LINE_CHARS = 300


@dataclass
class _GrepScanResult:
    """grep 扫描的内部聚合结果"""

    matches: list[str]
    matched_files: int
    truncated: bool
    scan_capped: bool
    display_root: str
    error: str | None = None


def _format_grep_line(line: str, match: re.Match[str], max_chars: int) -> str:
    """截断过长的命中行，超出上限时以命中位置为中心取窗并标注原始长度"""
    if len(line) <= max_chars:
        return line

    start_pos = match.start()
    if start_pos < max(0, max_chars - 40):
        return f"{line[:max_chars]}... [truncated: {len(line)} chars]"

    half = max_chars // 2
    win_start = max(0, start_pos - half)
    win_end = min(len(line), win_start + max_chars)
    win_start = max(0, win_end - max_chars)
    prefix = "..." if win_start > 0 else ""
    suffix = "..." if win_end < len(line) else ""
    return f"{prefix}{line[win_start:win_end]}{suffix} [truncated: {len(line)} chars]"


def _resolve_grep_target(raw_path: Any, workspace: Path) -> tuple[Path | None, str, str | None]:
    """解析并校验 grep 搜索目标（支持目录与单个普通文件），返回 (目标路径, 展示标签, 错误信息)"""
    if raw_path is None:
        root, err = resolve_search_dir(None, workspace)
        return root, str(workspace), err

    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "", "Error: 'path' must be a non-empty string."

    target, err = check_path_read(raw_path, workspace)
    if err is not None or target is None:
        return None, raw_path, err or f"Error: invalid path: {raw_path}"
    if not target.exists():
        return None, raw_path, f"Error: path not found: {raw_path}"

    if target.is_dir():
        try:
            with os.scandir(target):
                pass
        except OSError as exc:
            return None, raw_path, f"Error accessing directory '{raw_path}': {exc}"
        return target, raw_path, None

    try:
        st = target.stat()
    except OSError as exc:
        return None, raw_path, f"Error inspecting file '{raw_path}': {exc}"
    if not stat.S_ISREG(st.st_mode):
        return None, raw_path, f"Error: '{raw_path}' is not a regular file."
    return target, raw_path, None


def _scan_text_lines(
    text: str,
    display_path: str,
    regex: re.Pattern[str],
    matches: list[str],
    *,
    max_matches: int,
    max_line_chars: int,
) -> tuple[bool, bool]:
    """在单个文件的解码文本中逐行搜索，返回 (本文件是否命中, 是否触发总条数截断)"""
    file_matched = False
    for lineno, line in enumerate(text.splitlines(), start=1):
        found = regex.search(line)
        if found is None:
            continue
        if len(matches) >= max_matches:
            return file_matched, True
        snippet = _format_grep_line(line, found, max_line_chars)
        matches.append(f"{display_path}:{lineno}: {snippet}")
        file_matched = True
    return file_matched, False


def _scan_grep_target(
    target: Path,
    label: str,
    workspace: Path,
    regex: re.Pattern[str],
    glob_regexes: list[re.Pattern[str]] | None,
    *,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
    max_matches: int = MAX_GREP_MATCHES,
    max_scanned_files: int = MAX_GREP_SCANNED_FILES,
    max_file_bytes: int = MAX_GREP_FILE_BYTES,
    max_line_chars: int = MAX_GREP_LINE_CHARS,
) -> _GrepScanResult:
    """在后台线程执行单文件或目录的内容检索"""
    if not target.is_dir():
        workspace_resolved = workspace.expanduser().resolve()
        try:
            display_path = target.relative_to(workspace_resolved).as_posix()
        except ValueError:
            display_path = str(target)

        try:
            st = target.stat()
        except OSError as exc:
            return _GrepScanResult(
                [], 0, False, False, display_path, f"Error reading '{label}': {exc}"
            )
        if st.st_size > max_file_bytes:
            return _GrepScanResult(
                [],
                0,
                False,
                False,
                display_path,
                (
                    f"Error: '{label}' is too large to search directly "
                    f"({st.st_size} bytes > {max_file_bytes} bytes limit)."
                ),
            )
        if glob_regexes and not any(rx.match(target.name) for rx in glob_regexes):
            return _GrepScanResult([], 0, False, False, display_path)

        try:
            raw = target.read_bytes()
        except OSError as exc:
            return _GrepScanResult(
                [], 0, False, False, display_path, f"Error reading '{label}': {exc}"
            )
        if b"\x00" in raw[:4096]:
            return _GrepScanResult(
                [],
                0,
                False,
                False,
                display_path,
                f"Error: '{label}' appears to be a binary file.",
            )

        matches: list[str] = []
        file_matched, truncated = _scan_text_lines(
            raw.decode("utf-8", errors="replace"),
            display_path,
            regex,
            matches,
            max_matches=max_matches,
            max_line_chars=max_line_chars,
        )
        return _GrepScanResult(matches, 1 if file_matched else 0, truncated, False, display_path)

    in_workspace, root_rel_posix, display_root = resolve_display_base(target, workspace)
    matches = []
    matched_files = 0
    scanned_files = 0
    truncated = False
    scan_capped = False

    for full_path, rel_posix in iter_walk_files(target, ignored_dirs=ignored_dirs):
        if glob_regexes and not any(rx.match(rel_posix) for rx in glob_regexes):
            continue
        try:
            st = os.stat(full_path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_file_bytes:
            continue

        scanned_files += 1
        if scanned_files > max_scanned_files:
            scan_capped = True
            break

        try:
            raw = Path(full_path).read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue

        display_path = f"{root_rel_posix}{rel_posix}" if in_workspace else full_path
        file_matched, hit_limit = _scan_text_lines(
            raw.decode("utf-8", errors="replace"),
            display_path,
            regex,
            matches,
            max_matches=max_matches,
            max_line_chars=max_line_chars,
        )
        if file_matched:
            matched_files += 1
        if hit_limit:
            truncated = True
            break

    return _GrepScanResult(matches, matched_files, truncated, scan_capped, display_root)


class GrepTool:
    """按正则或字面量搜索文件内容，返回带路径和行号的匹配结果"""

    name: str = "grep"
    description: str = (
        "Search text files for a regular expression or literal string and return matching lines "
        "with file paths and 1-based line numbers. Searches the workspace by default, skips "
        "binary files and common ignored directories (.git, node_modules, .venv, etc.), and "
        "does not follow symlinks."
    )
    risk_level: RiskLevel = "read"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": (
                    "Regular expression (or literal text when fixed_strings=true) to search for."
                ),
            },
            "path": {
                "type": "string",
                "description": (
                    "Optional directory or file to search (relative to workspace or absolute; "
                    "defaults to workspace root)."
                ),
            },
            "fixed_strings": {
                "type": "boolean",
                "description": (
                    "Treat pattern as a literal substring instead of a regex when true "
                    "(default: false)."
                ),
            },
            "case_sensitive": {
                "type": "boolean",
                "description": "Perform case-sensitive matching (default: true).",
            },
            "glob": {
                "type": "string",
                "description": (
                    "Optional file filter glob (e.g. '*.py', 'src/**/*.ts'). "
                    "Patterns without '/' match at any depth."
                ),
            },
        },
        "required": ["pattern"],
        "additionalProperties": False,
    }

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_pattern = arguments.get("pattern")
        if not isinstance(raw_pattern, str) or not raw_pattern:
            return ToolResult(
                content="Error: 'pattern' must be a non-empty string.",
                is_error=True,
                status="error",
            )

        fixed_strings = arguments.get("fixed_strings", False)
        if not isinstance(fixed_strings, bool):
            return ToolResult(
                content="Error: 'fixed_strings' must be a boolean.",
                is_error=True,
                status="error",
            )

        case_sensitive = arguments.get("case_sensitive", True)
        if not isinstance(case_sensitive, bool):
            return ToolResult(
                content="Error: 'case_sensitive' must be a boolean.",
                is_error=True,
                status="error",
            )

        flags = 0 if case_sensitive else re.IGNORECASE
        regex_source = re.escape(raw_pattern) if fixed_strings else raw_pattern
        try:
            regex = re.compile(regex_source, flags)
        except re.error as exc:
            return ToolResult(
                content=f"Error: invalid regular expression '{raw_pattern}': {exc}",
                is_error=True,
                status="error",
            )

        glob_regexes: list[re.Pattern[str]] | None = None
        raw_glob = arguments.get("glob")
        if raw_glob is not None:
            norm_glob, glob_err = normalize_glob_pattern(raw_glob, field_name="glob")
            if glob_err is not None or norm_glob is None:
                return ToolResult(
                    content=glob_err or "Error: invalid glob filter.",
                    is_error=True,
                    status="error",
                )
            # 不含 '/' 的文件名过滤器（如 '*.py'）默认在任意层级生效，符合 rg -g 直觉
            effective_glob = norm_glob if "/" in norm_glob else f"**/{norm_glob}"
            glob_regexes, compile_err = compile_glob_patterns(effective_glob)
            if compile_err is not None or glob_regexes is None:
                return ToolResult(
                    content=compile_err or "Error: invalid glob filter.",
                    is_error=True,
                    status="error",
                )

        target, label, target_err = _resolve_grep_target(arguments.get("path"), ctx.workspace)
        if target_err is not None or target is None:
            return ToolResult(
                content=target_err or "Error: invalid path.",
                is_error=True,
                status="error",
            )

        result = await asyncio.to_thread(
            _scan_grep_target,
            target,
            label,
            ctx.workspace,
            regex,
            glob_regexes,
            max_matches=MAX_GREP_MATCHES,
            max_scanned_files=MAX_GREP_SCANNED_FILES,
            max_file_bytes=MAX_GREP_FILE_BYTES,
            max_line_chars=MAX_GREP_LINE_CHARS,
        )

        if result.error is not None:
            return ToolResult(content=result.error, is_error=True, status="error")

        if not result.matches:
            if result.scan_capped:
                return ToolResult(
                    content=(
                        f"No matches found for '{raw_pattern}' in {result.display_root} "
                        f"(stopped after scanning {MAX_GREP_SCANNED_FILES} files; "
                        "narrow 'path' or 'glob')."
                    )
                )
            return ToolResult(
                content=f"No matches found for '{raw_pattern}' in {result.display_root}"
            )

        match_unit = "match" if len(result.matches) == 1 else "matches"
        file_unit = "file" if result.matched_files == 1 else "files"

        if result.truncated:
            header = (
                f"# Showing first {len(result.matches)} {match_unit} "
                f"for '{raw_pattern}' in {result.display_root} (truncated)"
            )
        elif result.scan_capped:
            header = (
                f"# {len(result.matches)} {match_unit} in {result.matched_files} {file_unit} "
                f"for '{raw_pattern}' in {result.display_root} (scan capped)"
            )
        else:
            header = (
                f"# {len(result.matches)} {match_unit} in {result.matched_files} {file_unit} "
                f"for '{raw_pattern}' in {result.display_root}"
            )

        lines = [header, *result.matches]
        if result.truncated:
            lines.append(
                f"[Truncated: reached {MAX_GREP_MATCHES} match limit; more matches exist. "
                "Narrow 'pattern', 'path', or 'glob'.]"
            )
        elif result.scan_capped:
            lines.append(
                f"[Scan stopped after {MAX_GREP_SCANNED_FILES} files; results may be incomplete. "
                "Narrow 'path' or 'glob'.]"
            )

        return ToolResult(content="\n".join(lines))

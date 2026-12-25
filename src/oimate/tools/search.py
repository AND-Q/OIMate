"""文件搜索工具，提供 glob 文件名搜索、grep 文件内容搜索及复用的目录遍历辅助函数"""

from __future__ import annotations

import asyncio
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult
from oimate.tools.path_safety import (
    check_path_read,
    get_home_sensitive_paths,
    is_sensitive_path,
)

# 默认跳过的高噪点构建、缓存与版本控制目录
DEFAULT_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".next",
        ".nuxt",
        "dist",
        "build",
        "target",
    }
)

# glob 单次最多返回的结果条数
MAX_GLOB_RESULTS = 200
# glob 单次遍历最多扫描的文件条目数，避免误扫超大目录（如 / 或 ~）长时间卡死
MAX_SCANNED_ENTRIES = 50_000
# grep 单次最多返回的匹配行数
MAX_GREP_MATCHES = 100
# grep 单次目录搜索最多读取的文件数
MAX_GREP_SCANNED_FILES = 10_000
# grep 单文件大小上限（2 MB），防止目录扫描误读超大日志或打包产物
MAX_GREP_FILE_BYTES = 2 * 1024 * 1024
# grep 单条命中行的最大展示字符数，超出时以命中位置为中心截窗
MAX_GREP_LINE_CHARS = 300
# 单层花括号展开允许的最大子模式数，防止组合爆炸
_MAX_BRACE_EXPANSIONS = 64
_BRACE_GROUP_RE = re.compile(r"\{([^{}]*,[^{}]*)\}")


def resolve_search_dir(raw_path: Any, workspace: Path) -> tuple[Path | None, str | None]:
    """解析并校验搜索根目录，返回 (解析后的目录路径, 错误信息)"""
    if raw_path is None:
        root, err = check_path_read(str(workspace), workspace)
        label = str(workspace)
    else:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None, "Error: 'path' must be a non-empty string."
        root, err = check_path_read(raw_path, workspace)
        label = raw_path

    if err is not None or root is None:
        return None, err or f"Error: invalid path: {label}"
    if not root.exists():
        return None, f"Error: directory not found: {label}"
    if not root.is_dir():
        return None, f"Error: path is not a directory: {label}"

    try:
        with os.scandir(root):
            pass
    except OSError as exc:
        return None, f"Error accessing directory '{label}': {exc}"

    return root, None


def _resolve_display_base(root: Path, workspace: Path) -> tuple[bool, str, str]:
    """计算搜索根目录相对工作区的展示前缀，返回 (是否在工作区内, 路径前缀, 目录展示名)"""
    workspace_resolved = workspace.expanduser().resolve()
    try:
        root_rel = root.relative_to(workspace_resolved)
        root_rel_posix = "" if root_rel == Path(".") else f"{root_rel.as_posix()}/"
        display_root = "." if root_rel == Path(".") else root_rel.as_posix()
        return True, root_rel_posix, display_root
    except ValueError:
        return False, "", str(root)


def _iter_walk_files(
    root: Path,
    *,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
) -> Iterator[tuple[str, str]]:
    """按字典序遍历目录下的非软链接文件，原地剪枝忽略/敏感目录与软链接目录，并跳过敏感文件"""
    root_str = str(root)
    home_protected = get_home_sensitive_paths()
    for dirpath, dirnames, filenames in os.walk(
        root_str,
        topdown=True,
        onerror=lambda _err: None,
        followlinks=False,
    ):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in ignored_dirs
            and not os.path.islink(os.path.join(dirpath, d))
            and not is_sensitive_path(
                Path(os.path.join(dirpath, d)),
                home_protected=home_protected,
            )
        )

        if dirpath == root_str:
            rel_prefix = ""
        else:
            rel_dir = os.path.relpath(dirpath, root_str).replace(os.sep, "/")
            rel_prefix = f"{rel_dir}/"

        for fname in sorted(filenames):
            full_path = os.path.join(dirpath, fname)
            if os.path.islink(full_path):
                continue
            if is_sensitive_path(Path(full_path), home_protected=home_protected):
                continue
            yield full_path, f"{rel_prefix}{fname}"


def _expand_braces(pattern: str) -> list[str]:
    """展开花括号枚举（如 '**/*.{py,md}'），未闭合或不含逗号时原样保留"""
    results = [pattern]
    while True:
        next_results: list[str] = []
        expanded_any = False
        for pat in results:
            match = _BRACE_GROUP_RE.search(pat)
            if match is None:
                next_results.append(pat)
                continue
            expanded_any = True
            prefix = pat[: match.start()]
            suffix = pat[match.end() :]
            for option in match.group(1).split(","):
                next_results.append(f"{prefix}{option}{suffix}")
                if len(next_results) > _MAX_BRACE_EXPANSIONS:
                    return [pattern]
        results = next_results
        if not expanded_any:
            break
    return results


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """将 POSIX 风格 glob 模式转为锚定正则，支持 Python 3.12+ 下的 ** 零层匹配"""
    out: list[str] = [r"\A"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            # 查找闭合的 ']'，支持首字符为 '!'/'^' 的取反字符集
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(r"\[")
                i += 1
            else:
                stuff = pattern[i + 1 : j].replace("\\", r"\\")
                if stuff.startswith(("!", "^")):
                    # 取反字符集也不允许跨目录分隔符 '/'
                    out.append(f"[^/{stuff[1:]}]")
                else:
                    out.append(f"(?!/)[{stuff}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append(r"\Z")
    return re.compile("".join(out), re.DOTALL)


def _normalize_glob_pattern(
    raw_pattern: Any,
    *,
    field_name: str = "pattern",
) -> tuple[str | None, str | None]:
    """校验并规范化 glob 模式，拒绝绝对路径和 '..' 路径段"""
    if not isinstance(raw_pattern, str) or not raw_pattern.strip():
        return None, f"Error: '{field_name}' must be a non-empty string."

    normalized = raw_pattern.strip().replace("\\", "/")
    normalized = re.sub(r"/+", "/", normalized)
    while normalized.startswith("./"):
        normalized = normalized[2:]

    if not normalized:
        return None, f"Error: '{field_name}' must not be empty."
    if normalized.startswith("/"):
        return (
            None,
            f"Error: '{field_name}' must be a relative glob pattern; "
            "use 'path' to specify the search directory.",
        )
    if ".." in normalized.split("/"):
        return (
            None,
            f"Error: '{field_name}' must not contain '..'; "
            "use 'path' to specify the search directory.",
        )
    return normalized, None


def _compile_glob_patterns(pattern: str) -> tuple[list[re.Pattern[str]] | None, str | None]:
    """将规范化后的 glob 模式展开并编译为正则列表"""
    compiled: list[re.Pattern[str]] = []
    for sub_pattern in _expand_braces(pattern):
        try:
            compiled.append(_glob_to_regex(sub_pattern))
        except re.error as exc:
            return None, f"Error: invalid glob pattern '{pattern}': {exc}"
    return compiled, None


def _scan_glob_matches(
    root: Path,
    workspace: Path,
    regexes: list[re.Pattern[str]],
    *,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
    max_scanned: int = MAX_SCANNED_ENTRIES,
) -> tuple[list[str], bool, str]:
    """在后台线程中遍历目录并收集匹配路径，返回 (排序后的展示路径, 是否触发扫描上限, 目录展示名)"""
    in_workspace, root_rel_posix, display_root = _resolve_display_base(root, workspace)
    matches: list[str] = []
    scan_capped = False

    for visited, (full_path, rel_posix) in enumerate(
        _iter_walk_files(root, ignored_dirs=ignored_dirs),
        start=1,
    ):
        if visited > max_scanned:
            scan_capped = True
            break
        if any(rx.match(rel_posix) for rx in regexes):
            matches.append(f"{root_rel_posix}{rel_posix}" if in_workspace else full_path)

    matches.sort()
    return matches, scan_capped, display_root


class GlobTool:
    """按通配符列出匹配的文件路径，跳过常见忽略目录且不跟随软链接"""

    name: str = "glob"
    description: str = (
        "Find files matching a glob pattern (e.g. '**/*.py', 'src/**/*.{ts,tsx}', '*.md'). "
        "Searches the workspace by default, skips common ignored directories (.git, node_modules, "
        ".venv, etc.), does not follow symlinks, and returns sorted file paths."
    )
    risk_level: RiskLevel = "read"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": (
                    "Relative glob pattern to match file paths against "
                    "(supports '*', '?', '[...]', '**', and '{a,b}')."
                ),
            },
            "path": {
                "type": "string",
                "description": (
                    "Optional base directory to search (relative to workspace or absolute; "
                    "defaults to workspace root)."
                ),
            },
        },
        "required": ["pattern"],
        "additionalProperties": False,
    }

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        pattern, pat_err = _normalize_glob_pattern(arguments.get("pattern"))
        if pat_err is not None or pattern is None:
            return ToolResult(
                content=pat_err or "Error: invalid pattern.",
                is_error=True,
                status="error",
            )

        root, dir_err = resolve_search_dir(arguments.get("path"), ctx.workspace)
        if dir_err is not None or root is None:
            return ToolResult(
                content=dir_err or "Error: invalid path.",
                is_error=True,
                status="error",
            )

        regexes, compile_err = _compile_glob_patterns(pattern)
        if compile_err is not None or regexes is None:
            return ToolResult(
                content=compile_err or "Error: invalid pattern.",
                is_error=True,
                status="error",
            )

        matches, scan_capped, display_root = await asyncio.to_thread(
            _scan_glob_matches,
            root,
            ctx.workspace,
            regexes,
            max_scanned=MAX_SCANNED_ENTRIES,
        )

        total = len(matches)
        if total == 0:
            if scan_capped:
                return ToolResult(
                    content=(
                        f"No files matched '{pattern}' in {display_root} "
                        f"(stopped after scanning {MAX_SCANNED_ENTRIES} entries; "
                        "narrow 'path' or 'pattern')."
                    )
                )
            return ToolResult(content=f"No files matched '{pattern}' in {display_root}")

        shown = matches[:MAX_GLOB_RESULTS]
        truncated = total > MAX_GLOB_RESULTS
        total_label = f"{total}+" if scan_capped else str(total)
        unit = "file" if total == 1 and not scan_capped else "files"

        if truncated or scan_capped:
            header = (
                f"# Showing {len(shown)} of {total_label} {unit} "
                f"matched '{pattern}' in {display_root}"
            )
        else:
            header = f"# {total} {unit} matched '{pattern}' in {display_root}"

        lines = [header, *shown]
        if scan_capped and truncated:
            lines.append(
                f"[Scan stopped after {MAX_SCANNED_ENTRIES} entries; showing first {len(shown)} "
                f"of {total}+ matches. Narrow 'pattern' or 'path' to see more.]"
            )
        elif scan_capped:
            lines.append(
                f"[Scan stopped after {MAX_SCANNED_ENTRIES} entries; results may be incomplete. "
                "Narrow 'pattern' or 'path'.]"
            )
        elif truncated:
            lines.append(
                f"[Truncated: showing first {len(shown)} of {total} matches. "
                "Narrow 'pattern' or 'path' to see more.]"
            )

        return ToolResult(content="\n".join(lines))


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

    in_workspace, root_rel_posix, display_root = _resolve_display_base(target, workspace)
    matches = []
    matched_files = 0
    scanned_files = 0
    truncated = False
    scan_capped = False

    for full_path, rel_posix in _iter_walk_files(target, ignored_dirs=ignored_dirs):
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
            norm_glob, glob_err = _normalize_glob_pattern(raw_glob, field_name="glob")
            if glob_err is not None or norm_glob is None:
                return ToolResult(
                    content=glob_err or "Error: invalid glob filter.",
                    is_error=True,
                    status="error",
                )
            # 不含 '/' 的文件名过滤器（如 '*.py'）默认在任意层级生效，符合 rg -g 直觉
            effective_glob = norm_glob if "/" in norm_glob else f"**/{norm_glob}"
            glob_regexes, compile_err = _compile_glob_patterns(effective_glob)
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

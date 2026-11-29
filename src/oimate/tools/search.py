"""文件搜索工具，提供 glob 文件名搜索及复用的目录遍历辅助函数"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult
from oimate.tools.filesystem import resolve_tool_path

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
# 单次遍历最多扫描的文件条目数，避免误扫超大目录（如 / 或 ~）长时间卡死
MAX_SCANNED_ENTRIES = 50_000
# 单层花括号展开允许的最大子模式数，防止组合爆炸
_MAX_BRACE_EXPANSIONS = 64
_BRACE_GROUP_RE = re.compile(r"\{([^{}]*,[^{}]*)\}")


def resolve_search_dir(raw_path: Any, workspace: Path) -> tuple[Path | None, str | None]:
    """解析并校验搜索根目录，返回 (解析后的目录路径, 错误信息)"""
    if raw_path is None:
        root = workspace.expanduser().resolve()
        label = str(workspace)
    else:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None, "Error: 'path' must be a non-empty string."
        root = resolve_tool_path(raw_path, workspace)
        label = raw_path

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


def _normalize_glob_pattern(raw_pattern: Any) -> tuple[str | None, str | None]:
    """校验并规范化 glob 模式，拒绝绝对路径和 '..' 路径段"""
    if not isinstance(raw_pattern, str) or not raw_pattern.strip():
        return None, "Error: 'pattern' must be a non-empty string."

    normalized = raw_pattern.strip().replace("\\", "/")
    normalized = re.sub(r"/+", "/", normalized)
    while normalized.startswith("./"):
        normalized = normalized[2:]

    if not normalized:
        return None, "Error: 'pattern' must not be empty."
    if normalized.startswith("/"):
        return (
            None,
            "Error: 'pattern' must be a relative glob pattern; "
            "use 'path' to specify the search directory.",
        )
    if ".." in normalized.split("/"):
        return (
            None,
            "Error: 'pattern' must not contain '..'; use 'path' to specify the search directory.",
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
    workspace_resolved = workspace.expanduser().resolve()
    try:
        root_rel = root.relative_to(workspace_resolved)
        root_rel_posix = "" if root_rel == Path(".") else f"{root_rel.as_posix()}/"
        display_root = "." if root_rel == Path(".") else root_rel.as_posix()
        in_workspace = True
    except ValueError:
        root_rel_posix = ""
        display_root = str(root)
        in_workspace = False

    matches: list[str] = []
    visited = 0
    scan_capped = False
    root_str = str(root)

    for dirpath, dirnames, filenames in os.walk(
        root_str,
        topdown=True,
        onerror=lambda _err: None,
        followlinks=False,
    ):
        # 原地剪枝忽略目录与软链接目录，并排序保证扫描上限触发时行为确定
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in ignored_dirs and not os.path.islink(os.path.join(dirpath, d))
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
            visited += 1
            if visited > max_scanned:
                scan_capped = True
                matches.sort()
                return matches, scan_capped, display_root

            rel_posix = f"{rel_prefix}{fname}"
            if any(rx.match(rel_posix) for rx in regexes):
                if in_workspace:
                    matches.append(f"{root_rel_posix}{rel_posix}")
                else:
                    matches.append(full_path)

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

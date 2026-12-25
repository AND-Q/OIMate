"""文件名通配符搜索工具（glob）"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult
from oimate.tools.search.common import (
    DEFAULT_IGNORED_DIRS,
    compile_glob_patterns,
    iter_walk_files,
    normalize_glob_pattern,
    resolve_display_base,
    resolve_search_dir,
)

# glob 单次最多返回的结果条数
MAX_GLOB_RESULTS = 200
# glob 单次遍历最多扫描的文件条目数，避免误扫超大目录（如 / 或 ~）长时间卡死
MAX_SCANNED_ENTRIES = 50_000


def _scan_glob_matches(
    root: Path,
    workspace: Path,
    regexes: list[re.Pattern[str]],
    *,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
    max_scanned: int = MAX_SCANNED_ENTRIES,
) -> tuple[list[str], bool, str]:
    """在后台线程中遍历目录并收集匹配路径，返回 (排序后的展示路径, 是否触发扫描上限, 目录展示名)"""
    in_workspace, root_rel_posix, display_root = resolve_display_base(root, workspace)
    matches: list[str] = []
    scan_capped = False

    for visited, (full_path, rel_posix) in enumerate(
        iter_walk_files(root, ignored_dirs=ignored_dirs),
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
        pattern, pat_err = normalize_glob_pattern(arguments.get("pattern"))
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

        regexes, compile_err = compile_glob_patterns(pattern)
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

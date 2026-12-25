"""文件搜索公共底层：安全目录遍历、展示路径归一化与 POSIX glob 正则编译"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from oimate.tools.filesystem.safety import (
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


def resolve_display_base(root: Path, workspace: Path) -> tuple[bool, str, str]:
    """计算搜索根目录相对工作区的展示前缀，返回 (是否在工作区内, 路径前缀, 目录展示名)"""
    workspace_resolved = workspace.expanduser().resolve()
    try:
        root_rel = root.relative_to(workspace_resolved)
        root_rel_posix = "" if root_rel == Path(".") else f"{root_rel.as_posix()}/"
        display_root = "." if root_rel == Path(".") else root_rel.as_posix()
        return True, root_rel_posix, display_root
    except ValueError:
        return False, "", str(root)


def iter_walk_files(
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


def normalize_glob_pattern(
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


def compile_glob_patterns(pattern: str) -> tuple[list[re.Pattern[str]] | None, str | None]:
    """将规范化后的 glob 模式展开并编译为正则列表"""
    compiled: list[re.Pattern[str]] = []
    for sub_pattern in _expand_braces(pattern):
        try:
            compiled.append(_glob_to_regex(sub_pattern))
        except re.error as exc:
            return None, f"Error: invalid glob pattern '{pattern}': {exc}"
    return compiled, None

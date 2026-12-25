"""文件系统路径解析与安全校验：拦截明文凭证读写、软链接穿透及内部运行状态误写"""

from __future__ import annotations

import os
from pathlib import Path

# 放行的 .env 模板文件名（小写），不视为真实密钥文件
_ALLOWED_ENV_TEMPLATES: frozenset[str] = frozenset(
    {
        ".env.example",
        ".env.sample",
        ".env.template",
        ".env.dist",
    }
)

# 始终禁止通过通用文件/搜索工具读写的精确凭证文件名（小写）
_SENSITIVE_EXACT_FILENAMES: frozenset[str] = frozenset(
    {
        "daemon.env",
    }
)

# 家目录下禁止读写的敏感凭证目录或文件（相对 Path.home()）
_HOME_SENSITIVE_REL_PATHS: tuple[str, ...] = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".netrc",
    ".git-credentials",
)


def resolve_tool_path(raw_path: str, workspace: Path) -> Path:
    """将相对路径基于 workspace 解析为绝对路径"""
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = workspace / p
    return p.resolve()


def resolve_oimate_home(oimate_home: Path | None = None) -> Path:
    """解析 OIMate 数据根目录，优先使用显式参数，其次 OIMATE_HOME，最后 ~/.oimate"""
    if oimate_home is not None:
        return oimate_home.expanduser().resolve()
    env_home = os.environ.get("OIMATE_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".oimate").resolve()


def get_home_sensitive_paths() -> tuple[Path, ...]:
    """返回当前家目录下禁止访问的敏感凭证绝对路径列表"""
    home = Path.home().resolve()
    return tuple((home / rel).resolve() for rel in _HOME_SENSITIVE_REL_PATHS)


def _is_sensitive_filename(name: str) -> bool:
    """判断文件名是否属于明文凭证文件（大小写不敏感）"""
    lower = name.lower()
    if lower in _SENSITIVE_EXACT_FILENAMES:
        return True
    if lower == ".env":
        return True
    return lower.startswith(".env.") and lower not in _ALLOWED_ENV_TEMPLATES


def _candidate_paths(raw_path: str, workspace: Path) -> tuple[Path, Path]:
    """返回归一化未解软链路径与 resolve 后的真实目标路径，防止软链绕过"""
    expanded = Path(raw_path).expanduser()
    combined = expanded if expanded.is_absolute() else workspace / expanded
    lexical = Path(os.path.abspath(combined))
    resolved = combined.resolve()
    return lexical, resolved


def is_sensitive_path(path: Path, *, home_protected: tuple[Path, ...] | None = None) -> bool:
    """判断给定路径（或其祖先目录）是否命中凭证敏感规则"""
    if _is_sensitive_filename(path.name):
        return True
    protected_list = home_protected if home_protected is not None else get_home_sensitive_paths()
    return any(
        path == protected or path.is_relative_to(protected) for protected in protected_list
    )


def check_path_read(raw_path: str, workspace: Path) -> tuple[Path | None, str | None]:
    """校验读取或搜索路径是否安全，返回 (真实解析路径, 错误信息)"""
    lexical, resolved = _candidate_paths(raw_path, workspace)
    home_protected = get_home_sensitive_paths()
    if is_sensitive_path(lexical, home_protected=home_protected) or is_sensitive_path(
        resolved, home_protected=home_protected
    ):
        return (
            None,
            f"Error: access to sensitive credential path '{raw_path}' is blocked for safety.",
        )
    return resolved, None


def check_path_write(
    raw_path: str,
    workspace: Path,
    *,
    oimate_home: Path | None = None,
    session_id: str | None = None,
) -> tuple[Path | None, str | None]:
    """校验写入或编辑路径：禁止凭证路径，并禁止直接修改 OIMate 内部状态目录"""
    resolved, err = check_path_read(raw_path, workspace)
    if err is not None or resolved is None:
        return None, err

    lexical, _ = _candidate_paths(raw_path, workspace)
    base_home = resolve_oimate_home(oimate_home)
    memory_dir = base_home / "memory"
    skills_dir = base_home / "skills"
    index_dir = base_home / "index"
    sessions_dir = base_home / "sessions"
    allowed_scratch = (sessions_dir / session_id / "scratch").resolve() if session_id else None

    for candidate in (lexical, resolved):
        if candidate == memory_dir or candidate.is_relative_to(memory_dir):
            return (
                None,
                "Error: refusing to modify OIMate memory files directly; "
                "use the 'memory' tool instead.",
            )
        if candidate == skills_dir or candidate.is_relative_to(skills_dir):
            return (
                None,
                "Error: refusing to modify OIMate skills directly; "
                "use the 'save_skill' tool instead.",
            )
        if candidate == index_dir or candidate.is_relative_to(index_dir):
            return (
                None,
                "Error: refusing to modify OIMate internal index data directly.",
            )
        if candidate == sessions_dir or candidate.is_relative_to(sessions_dir):
            if allowed_scratch is not None and candidate.is_relative_to(allowed_scratch):
                continue
            return (
                None,
                "Error: refusing to modify OIMate session storage directly "
                "(only the current session scratch directory is writable).",
            )

    return resolved, None

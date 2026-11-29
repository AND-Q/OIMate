"""测试文件搜索工具（glob）的匹配语义、目录过滤、软链接处理与上限提示"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from oimate.config import PolicyConfig
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse, Gatekeeper
from oimate.tools import search
from oimate.tools.base import ToolContext
from oimate.tools.search import GlobTool


def _touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


async def test_glob_matching_sorting_and_brace_expansion(tmp_path: Path) -> None:
    _touch(tmp_path / "root.py")
    _touch(tmp_path / "README.md")
    _touch(tmp_path / "src" / "a.py")
    _touch(tmp_path / "src" / "nested" / "b.py")
    _touch(tmp_path / "src" / "nested" / "c.txt")
    _touch(tmp_path / "docs" / "guide.md")
    _touch(tmp_path / "file1.log")
    _touch(tmp_path / "file2.log")
    _touch(tmp_path / "filea.log")

    tool = GlobTool()
    ctx = ToolContext(workspace=tmp_path)

    # ** 应同时匹配 0 层与多层目录，且按路径字典序排列
    res_all_py = await tool.execute({"pattern": "**/*.py"}, ctx)
    assert not res_all_py.is_error
    lines = res_all_py.content.splitlines()
    assert lines[0] == "# 3 files matched '**/*.py' in ."
    assert lines[1:] == ["root.py", "src/a.py", "src/nested/b.py"]

    # 单层 * 不跨 '/'
    res_top_py = await tool.execute({"pattern": "*.py"}, ctx)
    assert res_top_py.content.splitlines()[1:] == ["root.py"]

    # 中间层 ** 支持 0 层目录（src/**/*.py 也能匹配 src/a.py）
    res_src_py = await tool.execute({"pattern": "src/**/*.py"}, ctx)
    assert res_src_py.content.splitlines()[1:] == ["src/a.py", "src/nested/b.py"]

    # 单层花括号展开与前导 './'、'\' 规范化
    res_braces = await tool.execute({"pattern": r"./**/*.{py,md}"}, ctx)
    assert res_braces.content.splitlines()[1:] == [
        "README.md",
        "docs/guide.md",
        "root.py",
        "src/a.py",
        "src/nested/b.py",
    ]

    # ? 与字符集 [0-9] / [!0-9]
    res_digits = await tool.execute({"pattern": "file[0-9].log"}, ctx)
    assert res_digits.content.splitlines()[1:] == ["file1.log", "file2.log"]

    res_non_digits = await tool.execute({"pattern": "file[!0-9].log"}, ctx)
    assert res_non_digits.content.splitlines()[1:] == ["filea.log"]

    # 无匹配时返回清晰提示且不是错误
    res_none = await tool.execute({"pattern": "**/*.rs"}, ctx)
    assert not res_none.is_error
    assert res_none.content == "No files matched '**/*.rs' in ."


async def test_glob_subdir_and_external_directory_display_paths(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    external = tmp_path / "external_notes"
    _touch(workspace / "src" / "oimate" / "cli.py")
    _touch(workspace / "src" / "oimate" / "config.py")
    _touch(workspace / "other.py")
    _touch(external / "plan.md")
    _touch(external / "sub" / "memo.md")

    tool = GlobTool()
    ctx = ToolContext(workspace=workspace)

    # 指定工作区内子目录时，按子目录匹配但展示相对工作区的路径
    res_sub = await tool.execute({"pattern": "*.py", "path": "src/oimate"}, ctx)
    assert not res_sub.is_error
    assert res_sub.content.splitlines() == [
        "# 2 files matched '*.py' in src/oimate",
        "src/oimate/cli.py",
        "src/oimate/config.py",
    ]

    # 指定工作区外普通目录时，返回可直接传给 read_file 的绝对路径
    res_ext = await tool.execute({"pattern": "**/*.md", "path": str(external)}, ctx)
    assert not res_ext.is_error
    resolved_ext = external.resolve()
    assert res_ext.content.splitlines() == [
        f"# 2 files matched '**/*.md' in {resolved_ext}",
        str(resolved_ext / "plan.md"),
        str(resolved_ext / "sub" / "memo.md"),
    ]


async def test_glob_skips_ignored_dirs_and_symlinks_but_keeps_dotfiles(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    _touch(workspace / "app.py")
    _touch(workspace / ".gitignore")
    _touch(workspace / ".github" / "workflows" / "ci.yml")
    _touch(workspace / ".git" / "config")
    _touch(workspace / "node_modules" / "pkg" / "index.js")
    _touch(workspace / ".venv" / "lib" / "site.py")
    _touch(workspace / "__pycache__" / "app.cpython-312.pyc")
    _touch(workspace / "dist" / "bundle.js")
    _touch(outside / "secret.py")

    # 软链接目录（含指向外部和指回自身形成环）与软链接文件均不跟随
    os.symlink(outside, workspace / "link_outside")
    os.symlink(workspace, workspace / "link_loop")
    os.symlink(outside / "secret.py", workspace / "link_file.py")

    tool = GlobTool()
    ctx = ToolContext(workspace=workspace)

    res = await tool.execute({"pattern": "**/*"}, ctx)
    assert not res.is_error
    assert res.content.splitlines()[1:] == [
        ".github/workflows/ci.yml",
        ".gitignore",
        "app.py",
    ]

    # 显式把 path 指向忽略目录本身时，仍可正常搜索其中内容
    res_dist = await tool.execute({"pattern": "*.js", "path": "dist"}, ctx)
    assert not res_dist.is_error
    assert res_dist.content.splitlines()[1:] == ["dist/bundle.js"]


async def test_glob_ignores_unreadable_subdirectory(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root 用户不受目录只读权限限制")

    _touch(tmp_path / "ok.py")
    locked = tmp_path / "locked"
    _touch(locked / "hidden.py")
    locked.chmod(0o000)
    try:
        res = await GlobTool().execute({"pattern": "**/*.py"}, ToolContext(workspace=tmp_path))
    finally:
        locked.chmod(0o755)

    assert not res.is_error
    assert res.content.splitlines()[1:] == ["ok.py"]


async def test_glob_result_limit_and_scan_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(12):
        _touch(tmp_path / f"f{i:02d}.py")

    tool = GlobTool()
    ctx = ToolContext(workspace=tmp_path)

    # 超出返回上限时只展示前 N 条，并在头部与末尾告知总匹配数
    monkeypatch.setattr(search, "MAX_GLOB_RESULTS", 5)
    res_trunc = await tool.execute({"pattern": "*.py"}, ctx)
    assert not res_trunc.is_error
    lines = res_trunc.content.splitlines()
    assert lines[0] == "# Showing 5 of 12 files matched '*.py' in ."
    assert lines[1:6] == ["f00.py", "f01.py", "f02.py", "f03.py", "f04.py"]
    assert "showing first 5 of 12 matches" in lines[-1]

    # 超出扫描条目上限时提前终止并提示
    monkeypatch.setattr(search, "MAX_GLOB_RESULTS", 200)
    monkeypatch.setattr(search, "MAX_SCANNED_ENTRIES", 4)
    res_capped = await tool.execute({"pattern": "*.py"}, ctx)
    assert not res_capped.is_error
    assert "4+" in res_capped.content
    assert "Scan stopped after 4 entries" in res_capped.content


async def test_glob_validation_errors(tmp_path: Path) -> None:
    sample_file = _touch(tmp_path / "only_file.txt")
    tool = GlobTool()
    ctx = ToolContext(workspace=tmp_path)

    for bad_pattern in ["", "   ", "./", "/etc/*.conf", "../secret/*.py", "a/../b.py", "[z-a].py"]:
        res = await tool.execute({"pattern": bad_pattern}, ctx)
        assert res.is_error, f"expected error for pattern={bad_pattern!r}"

    missing_dir = await tool.execute({"pattern": "*", "path": "no_such_dir"}, ctx)
    assert missing_dir.is_error and "not found" in missing_dir.content.lower()

    not_a_dir = await tool.execute({"pattern": "*", "path": str(sample_file)}, ctx)
    assert not_a_dir.is_error and "not a directory" in not_a_dir.content.lower()

    empty_path = await tool.execute({"pattern": "*", "path": "  "}, ctx)
    assert empty_path.is_error


async def test_glob_is_auto_allowed_by_gatekeeper() -> None:
    prompts: list[ApprovalRequest] = []

    async def deny_all(req: ApprovalRequest) -> ApprovalResponse:
        prompts.append(req)
        return "deny"

    gk = Gatekeeper(PolicyConfig(), approval_callback=deny_all)
    decision = await gk.authorize(call_id="c1", tool=GlobTool(), arguments={"pattern": "**/*.py"})
    assert decision.permitted and decision.decision == "allow"
    assert prompts == []

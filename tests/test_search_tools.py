"""测试文件搜索工具（glob）的匹配语义、目录过滤、软链接处理与上限提示"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from oimate.config import PolicyConfig
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse, Gatekeeper
from oimate.tools.base import ToolContext
from oimate.tools.search import GlobTool, GrepTool
from oimate.tools.search import glob as glob_mod
from oimate.tools.search import grep as grep_mod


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
    monkeypatch.setattr(glob_mod, "MAX_GLOB_RESULTS", 5)
    res_trunc = await tool.execute({"pattern": "*.py"}, ctx)
    assert not res_trunc.is_error
    lines = res_trunc.content.splitlines()
    assert lines[0] == "# Showing 5 of 12 files matched '*.py' in ."
    assert lines[1:6] == ["f00.py", "f01.py", "f02.py", "f03.py", "f04.py"]
    assert "showing first 5 of 12 matches" in lines[-1]

    # 超出扫描条目上限时提前终止并提示
    monkeypatch.setattr(glob_mod, "MAX_GLOB_RESULTS", 200)
    monkeypatch.setattr(glob_mod, "MAX_SCANNED_ENTRIES", 4)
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


async def test_grep_regex_literal_case_and_glob_filter(tmp_path: Path) -> None:
    _touch(tmp_path / "app.py", "def run():\n    return foo.bar(1)\n")
    _touch(tmp_path / "src" / "mod.py", "class Helper:\n    # FOO.BAR(1)\n    value = 42\n")
    _touch(tmp_path / "src" / "sub" / "deep.py", "def helper_fn():\n    pass\n")
    _touch(tmp_path / "README.md", "Helper docs: fooXbar(1)\n")

    tool = GrepTool()
    ctx = ToolContext(workspace=tmp_path)

    # 默认正则匹配且区分大小写
    res_re = await tool.execute({"pattern": r"def \w+\("}, ctx)
    assert not res_re.is_error
    assert res_re.content.splitlines() == [
        "# 2 matches in 2 files for 'def \\w+\\(' in .",
        "app.py:1: def run():",
        "src/sub/deep.py:1: def helper_fn():",
    ]

    # 字面量匹配（不把 '.' 和 '(' 当正则元字符）
    res_lit = await tool.execute({"pattern": "foo.bar(1)", "fixed_strings": True}, ctx)
    assert not res_lit.is_error
    assert res_lit.content.splitlines() == [
        "# 1 match in 1 file for 'foo.bar(1)' in .",
        "app.py:2:     return foo.bar(1)",
    ]

    # 字面量 + 忽略大小写
    res_ci = await tool.execute(
        {"pattern": "foo.bar(1)", "fixed_strings": True, "case_sensitive": False},
        ctx,
    )
    assert res_ci.content.splitlines()[1:] == [
        "app.py:2:     return foo.bar(1)",
        "src/mod.py:2:     # FOO.BAR(1)",
    ]

    # 无 '/' 的 glob 过滤器按任意层级生效
    res_glob = await tool.execute(
        {"pattern": "helper", "case_sensitive": False, "glob": "*.py"},
        ctx,
    )
    assert res_glob.content.splitlines()[1:] == [
        "src/mod.py:1: class Helper:",
        "src/sub/deep.py:1: def helper_fn():",
    ]

    # 含 '/' 的 glob 过滤器按相对路径生效
    res_glob_path = await tool.execute(
        {"pattern": "helper", "case_sensitive": False, "glob": "src/*.py"},
        ctx,
    )
    assert res_glob_path.content.splitlines()[1:] == ["src/mod.py:1: class Helper:"]

    # 无命中时不报错
    res_none = await tool.execute({"pattern": "no_such_symbol"}, ctx)
    assert not res_none.is_error
    assert res_none.content == "No matches found for 'no_such_symbol' in ."


async def test_grep_single_file_subdir_and_external_dir(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    external = tmp_path / "ext"
    _touch(workspace / "src" / "a.py", "alpha = 1\nbeta = 2\n")
    _touch(workspace / "root.py", "alpha = 0\n")
    _touch(external / "note.txt", "alpha external\n")

    tool = GrepTool()
    ctx = ToolContext(workspace=workspace)

    # 工作区子目录：返回相对工作区路径
    res_sub = await tool.execute({"pattern": "alpha", "path": "src"}, ctx)
    assert res_sub.content.splitlines() == [
        "# 1 match in 1 file for 'alpha' in src",
        "src/a.py:1: alpha = 1",
    ]

    # 单文件搜索
    res_file = await tool.execute({"pattern": "beta", "path": "src/a.py"}, ctx)
    assert res_file.content.splitlines() == [
        "# 1 match in 1 file for 'beta' in src/a.py",
        "src/a.py:2: beta = 2",
    ]

    # 外部目录：返回绝对路径
    res_ext = await tool.execute({"pattern": "alpha", "path": str(external)}, ctx)
    resolved_ext = external.resolve()
    assert res_ext.content.splitlines() == [
        f"# 1 match in 1 file for 'alpha' in {resolved_ext}",
        f"{resolved_ext / 'note.txt'}:1: alpha external",
    ]


async def test_grep_skips_binary_ignored_oversized_and_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    _touch(workspace / "ok.py", "NEEDLE here\n")
    _touch(workspace / ".git" / "HEAD", "NEEDLE in git\n")
    _touch(workspace / "node_modules" / "pkg.js", "NEEDLE in node_modules\n")
    (workspace / "bin.dat").write_bytes(b"\x00\x01NEEDLE binary")
    _touch(workspace / "big.txt", "NEEDLE " + "x" * 200)
    _touch(outside / "secret.txt", "NEEDLE outside\n")

    os.symlink(outside, workspace / "link_dir")
    os.symlink(workspace, workspace / "link_loop")
    os.symlink(outside / "secret.txt", workspace / "link_file.txt")

    tool = GrepTool()
    ctx = ToolContext(workspace=workspace)

    monkeypatch.setattr(grep_mod, "MAX_GREP_FILE_BYTES", 100)
    res_dir = await tool.execute({"pattern": "NEEDLE"}, ctx)
    assert not res_dir.is_error
    assert res_dir.content.splitlines()[1:] == ["ok.py:1: NEEDLE here"]

    # 显式针对单个二进制文件、超大文件或 FIFO 应直接报错
    res_bin = await tool.execute({"pattern": "NEEDLE", "path": "bin.dat"}, ctx)
    assert res_bin.is_error and "binary" in res_bin.content.lower()

    res_big = await tool.execute({"pattern": "NEEDLE", "path": "big.txt"}, ctx)
    assert res_big.is_error and "too large" in res_big.content.lower()

    fifo_path = workspace / "pipe.fifo"
    os.mkfifo(fifo_path)
    res_fifo = await tool.execute({"pattern": "NEEDLE", "path": "pipe.fifo"}, ctx)
    assert res_fifo.is_error and "not a regular file" in res_fifo.content.lower()


async def test_grep_line_truncation_match_limit_and_scan_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 超长单行：命中靠后时以命中位置为中心截窗，确保关键字可见
    long_line = ("a" * 200) + "TARGET_TOKEN" + ("b" * 200)
    _touch(tmp_path / "long.txt", long_line + "\n")

    tool = GrepTool()
    ctx = ToolContext(workspace=tmp_path)

    monkeypatch.setattr(grep_mod, "MAX_GREP_LINE_CHARS", 80)
    res_long = await tool.execute({"pattern": "TARGET_TOKEN", "path": "long.txt"}, ctx)
    assert not res_long.is_error
    matched_line = res_long.content.splitlines()[1]
    assert "TARGET_TOKEN" in matched_line
    assert "[truncated:" in matched_line

    # 命中条数上限早停
    for i in range(6):
        _touch(tmp_path / f"f{i}.py", "HIT line 1\nHIT line 2\n")
    monkeypatch.setattr(grep_mod, "MAX_GREP_MATCHES", 3)
    res_limit = await tool.execute({"pattern": "HIT", "glob": "*.py"}, ctx)
    assert not res_limit.is_error
    lines = res_limit.content.splitlines()
    assert lines[0] == "# Showing first 3 matches for 'HIT' in . (truncated)"
    assert len(lines) == 5  # 标题 + 3 条匹配 + 截断提示
    assert "reached 3 match limit" in lines[-1]

    # 文件扫描上限提前停止
    monkeypatch.setattr(grep_mod, "MAX_GREP_MATCHES", 100)
    monkeypatch.setattr(grep_mod, "MAX_GREP_SCANNED_FILES", 2)
    res_cap = await tool.execute({"pattern": "NEVER_MATCHES", "glob": "*.py"}, ctx)
    assert not res_cap.is_error
    assert "stopped after scanning 2 files" in res_cap.content


async def test_grep_validation_errors_and_gatekeeper(tmp_path: Path) -> None:
    tool = GrepTool()
    ctx = ToolContext(workspace=tmp_path)

    assert (await tool.execute({"pattern": ""}, ctx)).is_error
    bad_re = await tool.execute({"pattern": "[unclosed"}, ctx)
    assert bad_re.is_error and "invalid regular expression" in bad_re.content.lower()
    assert (await tool.execute({"pattern": "x", "fixed_strings": "yes"}, ctx)).is_error
    assert (await tool.execute({"pattern": "x", "case_sensitive": "no"}, ctx)).is_error
    assert (await tool.execute({"pattern": "x", "glob": "/abs/*.py"}, ctx)).is_error
    assert (await tool.execute({"pattern": "x", "path": "missing_dir"}, ctx)).is_error
    assert (await tool.execute({"pattern": "x", "path": "   "}, ctx)).is_error

    prompts: list[ApprovalRequest] = []

    async def deny_all(req: ApprovalRequest) -> ApprovalResponse:
        prompts.append(req)
        return "deny"

    gk = Gatekeeper(PolicyConfig(), approval_callback=deny_all)
    decision = await gk.authorize(call_id="c1", tool=tool, arguments={"pattern": "AgentLoop"})
    assert decision.permitted and decision.decision == "allow"
    assert prompts == []

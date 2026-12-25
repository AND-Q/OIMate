"""L1 文件路径安全校验测试：凭证拦截、软链穿透、搜索过滤与内部状态保护"""

from __future__ import annotations

from pathlib import Path

import pytest

from oimate.tools.base import ToolContext
from oimate.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from oimate.tools.search import GlobTool, GrepTool


@pytest.mark.asyncio
async def test_read_and_write_block_env_variants_and_allow_templates(tmp_path: Path) -> None:
    """拦截 .env、.env.*、大小写变体与 daemon.env，放行常见模板文件"""
    workspace = tmp_path / "ws"
    workspace.mkdir()

    blocked_names = [".env", ".ENV", ".env.local", ".env.production", "daemon.env", "Daemon.ENV"]
    for name in blocked_names:
        (workspace / name).write_text("SECRET=top-secret\n", encoding="utf-8")

    allowed_names = [".env.example", ".env.sample", ".env.template", ".env.dist"]
    for name in allowed_names:
        (workspace / name).write_text("API_KEY=your-key-here\n", encoding="utf-8")

    ctx = ToolContext(workspace=workspace, oimate_home=tmp_path / ".oimate")
    read_tool = ReadFileTool()
    write_tool = WriteFileTool()
    edit_tool = EditFileTool()

    for name in blocked_names:
        res_r = await read_tool.execute({"path": name}, ctx)
        assert res_r.is_error and "blocked" in res_r.content.lower()

        res_w = await write_tool.execute({"path": name, "content": "x=1\n"}, ctx)
        assert res_w.is_error and "blocked" in res_w.content.lower()

        res_e = await edit_tool.execute(
            {"path": name, "old_string": "SECRET", "new_string": "X"},
            ctx,
        )
        assert res_e.is_error and "blocked" in res_e.content.lower()

    for name in allowed_names:
        res_r = await read_tool.execute({"path": name}, ctx)
        assert not res_r.is_error
        assert "API_KEY=your-key-here" in res_r.content

        res_e = await edit_tool.execute(
            {"path": name, "old_string": "your-key-here", "new_string": "placeholder"},
            ctx,
        )
        assert not res_e.is_error


@pytest.mark.asyncio
async def test_block_home_credential_paths_and_symlink_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """拦截家目录凭证路径，且通过工作区软链接指向敏感文件时仍被阻止"""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    (fake_home / ".ssh").mkdir()
    ssh_key = fake_home / ".ssh" / "id_rsa"
    ssh_key.write_text("PRIVATE-KEY-DATA\n", encoding="utf-8")

    (fake_home / ".aws").mkdir()
    aws_cred = fake_home / ".aws" / "credentials"
    aws_cred.write_text("aws_secret_access_key=123\n", encoding="utf-8")

    (fake_home / ".gnupg").mkdir()
    gpg_file = fake_home / ".gnupg" / "secring.gpg"
    gpg_file.write_text("gpg-secret\n", encoding="utf-8")

    netrc = fake_home / ".netrc"
    netrc.write_text("password secret\n", encoding="utf-8")

    git_cred = fake_home / ".git-credentials"
    git_cred.write_text("https://user:token@github.com\n", encoding="utf-8")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".env").write_text("TOKEN=abc\n", encoding="utf-8")

    # 软链接绕过：工作区内无害文件名指向 .env 或 ~/.ssh/id_rsa
    link_to_env = workspace / "readme_copy.txt"
    link_to_env.symlink_to(workspace / ".env")
    link_to_ssh = workspace / "notes.txt"
    link_to_ssh.symlink_to(ssh_key)

    ctx = ToolContext(workspace=workspace, oimate_home=fake_home / ".oimate")
    read_tool = ReadFileTool()
    write_tool = WriteFileTool()
    edit_tool = EditFileTool()
    grep_tool = GrepTool()

    for target in (
        "~/.ssh/id_rsa",
        str(aws_cred),
        str(gpg_file),
        "~/.netrc",
        "~/.git-credentials",
        "readme_copy.txt",
        "notes.txt",
    ):
        res_r = await read_tool.execute({"path": target}, ctx)
        assert res_r.is_error and "blocked" in res_r.content.lower(), target

        res_w = await write_tool.execute({"path": target, "content": "overwrite\n"}, ctx)
        assert res_w.is_error and "blocked" in res_w.content.lower(), target

        res_e = await edit_tool.execute(
            {"path": target, "old_string": "a", "new_string": "b"},
            ctx,
        )
        assert res_e.is_error and "blocked" in res_e.content.lower(), target

        res_g = await grep_tool.execute({"pattern": ".*", "path": target}, ctx)
        assert res_g.is_error and "blocked" in res_g.content.lower(), target


@pytest.mark.asyncio
async def test_glob_and_grep_block_sensitive_root_and_skip_sensitive_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """glob 与 grep 拒绝直接搜索敏感根目录，遍历普通目录时静默跳过敏感目录与文件"""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    (fake_home / ".ssh").mkdir()
    (fake_home / ".ssh" / "id_ed25519").write_text("NEEDLE_SECRET_SSH\n", encoding="utf-8")
    (fake_home / ".netrc").write_text("NEEDLE_SECRET_NETRC\n", encoding="utf-8")
    (fake_home / "notes.md").write_text("NEEDLE_PUBLIC_NOTE\n", encoding="utf-8")

    workspace = fake_home / "project"
    workspace.mkdir()
    (workspace / "app.py").write_text("x = 'NEEDLE_APP'\n", encoding="utf-8")
    (workspace / ".env").write_text("KEY=NEEDLE_ENV\n", encoding="utf-8")
    (workspace / "daemon.env").write_text("KEY=NEEDLE_DAEMON\n", encoding="utf-8")
    (workspace / ".env.example").write_text("KEY=NEEDLE_EXAMPLE\n", encoding="utf-8")

    ctx = ToolContext(workspace=workspace, oimate_home=fake_home / ".oimate")
    glob_tool = GlobTool()
    grep_tool = GrepTool()

    # 直接指定敏感目录为搜索根目录必须报错
    assert (await glob_tool.execute({"pattern": "**/*", "path": "~/.ssh"}, ctx)).is_error
    assert (await grep_tool.execute({"pattern": "NEEDLE", "path": "~/.ssh"}, ctx)).is_error

    # 搜索工作区时跳过 .env 与 daemon.env，保留 app.py 与 .env.example
    glob_ws = await glob_tool.execute({"pattern": "**/*"}, ctx)
    assert not glob_ws.is_error
    glob_entries = set(glob_ws.content.splitlines()[1:])
    assert glob_entries == {"app.py", ".env.example"}

    grep_ws = await grep_tool.execute({"pattern": "NEEDLE"}, ctx)
    assert not grep_ws.is_error
    assert "NEEDLE_APP" in grep_ws.content
    assert "NEEDLE_EXAMPLE" in grep_ws.content
    assert "NEEDLE_ENV" not in grep_ws.content
    assert "NEEDLE_DAEMON" not in grep_ws.content

    # 搜索家目录时自动剪枝 ~/.ssh 并跳过 ~/.netrc
    grep_home = await grep_tool.execute({"pattern": "NEEDLE", "path": str(fake_home)}, ctx)
    assert not grep_home.is_error
    assert "NEEDLE_PUBLIC_NOTE" in grep_home.content
    assert "NEEDLE_SECRET_SSH" not in grep_home.content
    assert "NEEDLE_SECRET_NETRC" not in grep_home.content


@pytest.mark.asyncio
async def test_oimate_internal_state_write_protection_and_scratch_exception(tmp_path: Path) -> None:
    """禁止直接写入 memory/skills/index/sessions，放行当前会话 scratch 与运维配置 config.toml"""
    oimate_home = tmp_path / ".oimate"
    (oimate_home / "memory").mkdir(parents=True)
    (oimate_home / "memory" / "USER.md").write_text("- likes python\n", encoding="utf-8")
    (oimate_home / "skills" / "demo").mkdir(parents=True)
    (oimate_home / "skills" / "demo" / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    (oimate_home / "index").mkdir(parents=True)
    (oimate_home / "sessions" / "sess-1" / "scratch").mkdir(parents=True)
    (oimate_home / "sessions" / "sess-2" / "scratch").mkdir(parents=True)
    (oimate_home / "config.toml").write_text("[model]\nmodel = 'test'\n", encoding="utf-8")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    # 软链指向 memory/USER.md 也必须被拦截
    link_to_memory = workspace / "user_link.md"
    link_to_memory.symlink_to(oimate_home / "memory" / "USER.md")

    ctx = ToolContext(workspace=workspace, session_id="sess-1", oimate_home=oimate_home)
    read_tool = ReadFileTool()
    write_tool = WriteFileTool()
    edit_tool = EditFileTool()

    # 1. memory / skills / index / sessions 及跨会话 scratch 均禁止写入或编辑
    res_mem = await write_tool.execute(
        {"path": str(oimate_home / "memory" / "USER.md"), "content": "hacked\n"},
        ctx,
    )
    assert res_mem.is_error and "memory" in res_mem.content

    res_mem_link = await edit_tool.execute(
        {"path": "user_link.md", "old_string": "python", "new_string": "rust"},
        ctx,
    )
    assert res_mem_link.is_error and "memory" in res_mem_link.content

    res_skill = await write_tool.execute(
        {"path": str(oimate_home / "skills" / "demo" / "SKILL.md"), "content": "hacked\n"},
        ctx,
    )
    assert res_skill.is_error and "save_skill" in res_skill.content

    res_idx = await write_tool.execute(
        {"path": str(oimate_home / "index" / "notes_index.db"), "content": "corrupt"},
        ctx,
    )
    assert res_idx.is_error and "index" in res_idx.content.lower()

    res_db = await write_tool.execute(
        {"path": str(oimate_home / "sessions" / "sessions.db"), "content": "corrupt"},
        ctx,
    )
    assert res_db.is_error and "session" in res_db.content.lower()

    res_other_scratch = await write_tool.execute(
        {"path": str(oimate_home / "sessions" / "sess-2" / "scratch" / "a.py"), "content": "1"},
        ctx,
    )
    assert res_other_scratch.is_error

    # 2. 当前会话 scratch 允许读写，但仍不允许在 scratch 中创建 .env
    scratch_script = oimate_home / "sessions" / "sess-1" / "scratch" / "diag.py"
    res_ok_scratch = await write_tool.execute(
        {"path": str(scratch_script), "content": "print('ok')\n"},
        ctx,
    )
    assert not res_ok_scratch.is_error
    assert scratch_script.read_text(encoding="utf-8") == "print('ok')\n"

    res_env_in_scratch = await write_tool.execute(
        {"path": str(oimate_home / "sessions" / "sess-1" / "scratch" / ".env"), "content": "A=1"},
        ctx,
    )
    assert res_env_in_scratch.is_error

    # 3. 内部文件读取与运维配置 config.toml 读写均保持畅通（不误伤运维）
    res_read_mem = await read_tool.execute({"path": str(oimate_home / "memory" / "USER.md")}, ctx)
    assert not res_read_mem.is_error
    res_read_cfg = await read_tool.execute({"path": str(oimate_home / "config.toml")}, ctx)
    assert not res_read_cfg.is_error
    res_cfg_edit = await edit_tool.execute(
        {"path": str(oimate_home / "config.toml"), "old_string": "test", "new_string": "prod"},
        ctx,
    )
    assert not res_cfg_edit.is_error

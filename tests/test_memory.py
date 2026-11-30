"""测试文件化长期记忆加载、格式拼装与 memory 工具增改删及容量护栏"""

from __future__ import annotations

from pathlib import Path

from oimate.core.context import DEFAULT_SYSTEM_PROMPT, compose_system_prompt
from oimate.core.rules import RulesLoadResult
from oimate.tools.base import ToolContext
from oimate.tools.memory import (
    MEMORY_CHAR_LIMIT,
    USER_CHAR_LIMIT,
    MemoryTool,
    load_memory_snapshot,
)


def test_load_memory_snapshot_missing_and_never_truncates(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memory"
    # 目录尚未创建时静默返回空快照，不自动建目录
    empty = load_memory_snapshot(mem_dir)
    assert not empty.has_content
    assert empty.warnings == ()
    assert empty.summary_items == []
    assert not mem_dir.exists()
    assert compose_system_prompt(DEFAULT_SYSTEM_PROMPT, RulesLoadResult(), empty) == (
        DEFAULT_SYSTEM_PROMPT
    )

    # 手工写入超长 USER.md / MEMORY.md 时，加载阶段从不截断
    mem_dir.mkdir()
    long_user = "- " + ("U" * (USER_CHAR_LIMIT + 300))
    long_mem = "- " + ("M" * (MEMORY_CHAR_LIMIT + 500))
    (mem_dir / "USER.md").write_text(long_user, encoding="utf-8")
    (mem_dir / "MEMORY.md").write_text(long_mem, encoding="utf-8")

    snap = load_memory_snapshot(mem_dir)
    assert snap.has_content
    assert snap.user is not None and snap.user.content == long_user
    assert snap.memory is not None and snap.memory.content == long_mem
    assert snap.warnings == ()
    assert snap.summary_items == [
        f"USER.md ({len(long_user):,}/{USER_CHAR_LIMIT:,})",
        f"MEMORY.md ({len(long_mem):,}/{MEMORY_CHAR_LIMIT:,})",
    ]
    prompt = compose_system_prompt(DEFAULT_SYSTEM_PROMPT, RulesLoadResult(), snap)
    assert "<memory>" in prompt
    assert long_user in prompt
    assert long_mem in prompt


def test_load_memory_snapshot_skips_invalid_files_with_warnings(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memory"
    (mem_dir / "USER.md").mkdir(parents=True)
    (mem_dir / "MEMORY.md").write_bytes(b"bad\x00binary")

    snap = load_memory_snapshot(mem_dir)
    assert not snap.has_content
    assert len(snap.warnings) == 2
    assert "not a regular file" in snap.warnings[0]
    assert "binary" in snap.warnings[1]


async def test_memory_tool_add_replace_remove_and_dedup(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memory"
    tool = MemoryTool(memory_dir=mem_dir)
    ctx = ToolContext(workspace=tmp_path)

    # 1. 新增条目（多行内容规范化为单行，且自动剥离多余的 "- " 前缀）
    r1 = await tool.execute(
        {
            "action": "add",
            "target": "user",
            "content": "- Prefers concise Chinese replies\n- Uses macOS with uv",
        },
        ctx,
    )
    assert not r1.is_error
    assert "Added entry to USER.md" in r1.content
    assert (mem_dir / "USER.md").read_text(encoding="utf-8") == (
        "- Prefers concise Chinese replies; Uses macOS with uv\n"
    )

    # 2. 重复新增不重复落盘
    r_dup = await tool.execute(
        {
            "action": "add",
            "target": "user",
            "content": "Prefers concise Chinese replies; Uses macOS with uv",
        },
        ctx,
    )
    assert not r_dup.is_error
    assert "already exists" in r_dup.content

    # 3. 再新增一条，验证 replace 命中多条时拒绝并列出候选，唯一子串时成功替换
    assert not (
        await tool.execute(
            {"action": "add", "target": "user", "content": "Uses uv for Python projects"},
            ctx,
        )
    ).is_error

    r_ambig = await tool.execute(
        {
            "action": "replace",
            "target": "user",
            "old_text": "uv",
            "content": "Uses uv and pytest",
        },
        ctx,
    )
    assert r_ambig.is_error and "matched 2 entries" in r_ambig.content

    r_rep = await tool.execute(
        {
            "action": "replace",
            "target": "user",
            "old_text": "Python projects",
            "content": "Uses uv and ruff for Python projects",
        },
        ctx,
    )
    assert not r_rep.is_error and "Updated entry in USER.md" in r_rep.content
    assert "Uses uv and ruff for Python projects" in (mem_dir / "USER.md").read_text(
        encoding="utf-8"
    )

    # 4. 删除未命中时报错并列出现有条目；命中唯一条目时成功删除
    r_miss = await tool.execute(
        {"action": "remove", "target": "user", "old_text": "nonexistent"},
        ctx,
    )
    assert r_miss.is_error and "Current entries:" in r_miss.content

    r_del = await tool.execute(
        {"action": "remove", "target": "user", "old_text": "Prefers concise"},
        ctx,
    )
    assert not r_del.is_error and "Removed entry from USER.md" in r_del.content
    assert (mem_dir / "USER.md").read_text(encoding="utf-8") == (
        "- Uses uv and ruff for Python projects\n"
    )


async def test_memory_tool_capacity_limit_lists_entries_and_allows_shrinking(
    tmp_path: Path,
) -> None:
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    tool = MemoryTool(memory_dir=mem_dir)
    ctx = ToolContext(workspace=tmp_path)

    # 写到接近上限后尝试新增超限条目，应拒绝并列出全部现有条目提示合并
    (mem_dir / "USER.md").write_text(
        "- First durable fact " + ("A" * 700) + "\n- Second durable fact " + ("B" * 700) + "\n",
        encoding="utf-8",
    )
    r_over = await tool.execute(
        {"action": "add", "target": "user", "content": "C" * 200},
        ctx,
    )
    assert r_over.is_error
    assert "exceed limit" in r_over.content
    assert "Current entries:" in r_over.content
    assert "First durable fact" in r_over.content
    assert "Second durable fact" in r_over.content

    # 手工编辑已超限时：replace 缩短总长应放行，remove 应放行
    (mem_dir / "USER.md").write_text(
        "- Oversized entry " + ("X" * (USER_CHAR_LIMIT + 100)) + "\n- Extra note\n",
        encoding="utf-8",
    )
    r_grow = await tool.execute(
        {
            "action": "replace",
            "target": "user",
            "old_text": "Extra note",
            "content": "Even longer extra note",
        },
        ctx,
    )
    assert r_grow.is_error

    r_shrink = await tool.execute(
        {
            "action": "replace",
            "target": "user",
            "old_text": "Oversized entry",
            "content": "Consolidated short entry",
        },
        ctx,
    )
    assert not r_shrink.is_error
    assert (mem_dir / "USER.md").read_text(encoding="utf-8") == (
        "- Consolidated short entry\n- Extra note\n"
    )

"""测试 Skills 索引发现、frontmatter 解析、load_skill 按需加载与 save_skill 沉淀"""

from __future__ import annotations

from pathlib import Path

from oimate.core.context import DEFAULT_SYSTEM_PROMPT, compose_system_prompt
from oimate.core.rules import RulesLoadResult
from oimate.tools.base import ToolContext
from oimate.tools.skills import (
    MAX_SKILL_CONTENT_CHARS,
    MAX_SKILL_DESCRIPTION_CHARS,
    LoadSkillTool,
    SaveSkillTool,
    discover_skills,
    parse_skill_markdown,
    render_skill_markdown,
)


def _write_skill(root: Path, name: str, description: str, body: str) -> Path:
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_skill_markdown(name, description, body), encoding="utf-8")
    return path


def test_parse_skill_markdown_handles_quotes_and_multiline_description() -> None:
    text = (
        "---\n"
        "name: daily-brief\n"
        "description: >\n"
        "  Summarize daily notes\n"
        "  with citations.\n"
        "---\n\n"
        "# Steps\n1. Collect notes\n"
    )
    name, desc, body = parse_skill_markdown(text)
    assert name == "daily-brief"
    assert desc == "Summarize daily notes with citations."
    assert body == "# Steps\n1. Collect notes"

    # 带冒号与引号的描述经 render_skill_markdown 往返无损
    rendered = render_skill_markdown("demo-skill", 'Format: "A: B" #1', "Body line")
    assert parse_skill_markdown(rendered) == ("demo-skill", 'Format: "A: B" #1', "Body line")


def test_discover_skills_merges_builtin_and_user_sorted_without_body(tmp_path: Path) -> None:
    builtin_dir = tmp_path / "builtin"
    user_dir = tmp_path / "user_skills"
    _write_skill(builtin_dir, "zeta-flow", "Builtin zeta", "SECRET_ZETA_BODY")
    _write_skill(builtin_dir, "alpha-flow", "Builtin alpha", "SECRET_ALPHA_BUILTIN")
    # 同名用户 Skill 覆盖内置版本
    _write_skill(user_dir, "alpha-flow", "User alpha override", "SECRET_ALPHA_USER")
    _write_skill(user_dir, "mid-flow", "User mid", "SECRET_MID_BODY")

    snap = discover_skills(user_dir, builtin_skills_dir=builtin_dir)
    assert snap.warnings == ()
    assert [(s.name, s.source, s.description) for s in snap.skills] == [
        ("alpha-flow", "user", "User alpha override"),
        ("mid-flow", "user", "User mid"),
        ("zeta-flow", "builtin", "Builtin zeta"),
    ]

    # 索引拼入 system_prompt 时只含名称和描述，不含正文
    prompt = compose_system_prompt(DEFAULT_SYSTEM_PROMPT, RulesLoadResult(), None, snap)
    assert "<skills>" in prompt
    assert "- alpha-flow: User alpha override" in prompt
    assert "- mid-flow: User mid" in prompt
    assert "- zeta-flow: Builtin zeta" in prompt
    assert "SECRET_ZETA_BODY" not in prompt
    assert "SECRET_ALPHA_USER" not in prompt
    assert "SECRET_MID_BODY" not in prompt


def test_discover_skills_skips_invalid_skills_with_warnings(tmp_path: Path) -> None:
    builtin_dir = tmp_path / "builtin"
    user_dir = tmp_path / "user_skills"

    # 1) frontmatter name 与目录名不一致
    bad_dir = user_dir / "wrong-dir"
    bad_dir.mkdir(parents=True)
    (bad_dir / "SKILL.md").write_text(
        "---\nname: other-name\ndescription: mismatch\n---\nBody\n",
        encoding="utf-8",
    )
    # 2) 缺少 frontmatter
    no_fm = user_dir / "no-frontmatter"
    no_fm.mkdir()
    (no_fm / "SKILL.md").write_text("# Just markdown without frontmatter\n", encoding="utf-8")
    # 3) 二进制文件
    bin_dir = user_dir / "bin-skill"
    bin_dir.mkdir()
    (bin_dir / "SKILL.md").write_bytes(b"---\x00bad")

    snap = discover_skills(user_dir, builtin_skills_dir=builtin_dir)
    assert snap.skills == ()
    assert len(snap.warnings) == 3
    assert any("does not match directory" in w for w in snap.warnings)
    assert any("frontmatter" in w for w in snap.warnings)
    assert any("binary" in w for w in snap.warnings)


async def test_load_skill_tool_user_override_builtin_and_missing(tmp_path: Path) -> None:
    builtin_dir = tmp_path / "builtin"
    user_dir = tmp_path / "user_skills"
    _write_skill(builtin_dir, "research-brief", "Builtin brief", "BUILTIN_BODY")
    _write_skill(user_dir, "custom-flow", "Custom flow", "USER_CUSTOM_BODY")

    tool = LoadSkillTool(skills_dir=user_dir, builtin_skills_dir=builtin_dir)
    ctx = ToolContext(workspace=tmp_path)

    # 加载内置 Skill
    r_builtin = await tool.execute({"name": "research-brief"}, ctx)
    assert not r_builtin.is_error
    assert "source: builtin" in r_builtin.content
    assert "BUILTIN_BODY" in r_builtin.content

    # 用户新增同名 Skill 后，load_skill 实时优先加载用户版本
    _write_skill(user_dir, "research-brief", "User brief", "USER_OVERRIDE_BODY")
    r_override = await tool.execute({"name": "research-brief"}, ctx)
    assert not r_override.is_error
    assert "source: user" in r_override.content
    assert "USER_OVERRIDE_BODY" in r_override.content

    # 不存在时列出当前可用 Skill 名称；非法名称直接拒绝
    r_miss = await tool.execute({"name": "no-such-skill"}, ctx)
    assert r_miss.is_error
    assert "custom-flow" in r_miss.content
    assert "research-brief" in r_miss.content

    r_bad = await tool.execute({"name": "../escape"}, ctx)
    assert r_bad.is_error and "invalid skill name" in r_bad.content


async def test_save_skill_tool_validation_overwrite_and_containment(tmp_path: Path) -> None:
    user_dir = tmp_path / "user_skills"
    save_tool = SaveSkillTool(skills_dir=user_dir)
    load_tool = LoadSkillTool(skills_dir=user_dir, builtin_skills_dir=tmp_path / "empty_builtin")
    ctx = ToolContext(workspace=tmp_path)

    # 1) 正常保存新 Skill 到 user_dir/<name>/SKILL.md，随后可立即 load_skill
    r1 = await save_tool.execute(
        {
            "name": "weekly-review",
            "description": "Compile weekly progress and blockers.",
            "content": "# Weekly Review\n\n1. Gather highlights\n2. List blockers",
        },
        ctx,
    )
    assert not r1.is_error
    saved_path = user_dir / "weekly-review" / "SKILL.md"
    assert saved_path.is_file()

    loaded = await load_tool.execute({"name": "weekly-review"}, ctx)
    assert not loaded.is_error
    assert "1. Gather highlights" in loaded.content

    # 2) 默认 overwrite=False 拒绝覆盖已有 Skill；显式 overwrite=True 允许更新
    r_dup = await save_tool.execute(
        {
            "name": "weekly-review",
            "description": "Updated desc",
            "content": "Updated body",
        },
        ctx,
    )
    assert r_dup.is_error and "already exists" in r_dup.content

    r_upd = await save_tool.execute(
        {
            "name": "weekly-review",
            "description": "Updated desc",
            "content": "Updated body",
            "overwrite": True,
        },
        ctx,
    )
    assert not r_upd.is_error and "Updated skill 'weekly-review'" in r_upd.content
    assert "Updated body" in (await load_tool.execute({"name": "weekly-review"}, ctx)).content

    # 3) 各类非法输入校验：名称非法/路径穿越、描述超长、正文自带 frontmatter、正文超长
    for bad_name in ("BadName", "-leading", "a/b", "../evil", "has space", ""):
        res = await save_tool.execute(
            {"name": bad_name, "description": "ok", "content": "body"},
            ctx,
        )
        assert res.is_error

    assert (
        await save_tool.execute(
            {
                "name": "long-desc",
                "description": "d" * (MAX_SKILL_DESCRIPTION_CHARS + 1),
                "content": "body",
            },
            ctx,
        )
    ).is_error

    assert (
        await save_tool.execute(
            {
                "name": "dup-fm",
                "description": "desc",
                "content": "---\nname: dup-fm\n---\nBody",
            },
            ctx,
        )
    ).is_error

    assert (
        await save_tool.execute(
            {
                "name": "huge-body",
                "description": "desc",
                "content": "x" * (MAX_SKILL_CONTENT_CHARS + 1),
            },
            ctx,
        )
    ).is_error

    # 4) 拒绝通过软链接目录越界写入
    outside = tmp_path / "outside"
    outside.mkdir()
    (user_dir / "linked-skill").symlink_to(outside)
    r_sym = await save_tool.execute(
        {"name": "linked-skill", "description": "desc", "content": "body"},
        ctx,
    )
    assert r_sym.is_error and "symlink" in r_sym.content

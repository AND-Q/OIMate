"""测试全局与工作区 AGENTS.md 规则加载、双上限配额分配与单次首尾截断"""

from __future__ import annotations

from pathlib import Path

from oimate.core.context import DEFAULT_SYSTEM_PROMPT, compose_system_prompt
from oimate.core.rules import (
    MAX_RULE_RAW_BYTES,
    load_rules,
)


def test_load_rules_missing_files_returns_empty(tmp_path: Path) -> None:
    home = tmp_path / ".oimate"
    ws = tmp_path / "ws"
    home.mkdir()
    ws.mkdir()

    result = load_rules(oimate_home=home, workspace=ws)
    assert result.rules == ()
    assert result.warnings == ()
    assert result.rule_files == []
    assert compose_system_prompt(DEFAULT_SYSTEM_PROMPT, result) == DEFAULT_SYSTEM_PROMPT


def test_load_rules_order_and_ignores_other_files_and_subdirs(tmp_path: Path) -> None:
    home = tmp_path / ".oimate"
    ws = tmp_path / "ws"
    sub = ws / "sub"
    home.mkdir()
    sub.mkdir(parents=True)

    global_file = home / "AGENTS.md"
    ws_file = ws / "AGENTS.md"
    global_file.write_text("Global preference: reply concisely.", encoding="utf-8")
    ws_file.write_text("Workspace rule: use uv run pytest.", encoding="utf-8")
    # 非 AGENTS.md 与子目录 AGENTS.md 一律忽略
    (ws / "CLAUDE.md").write_text("Do not load CLAUDE.md", encoding="utf-8")
    (home / "CLAUDE.md").write_text("Do not load global CLAUDE.md", encoding="utf-8")
    (sub / "AGENTS.md").write_text("Do not load subdir AGENTS.md", encoding="utf-8")

    result = load_rules(oimate_home=home, workspace=ws)
    assert result.warnings == ()
    assert [(r.scope, r.path) for r in result.rules] == [
        ("global", global_file.resolve()),
        ("workspace", ws_file.resolve()),
    ]
    assert result.rule_files == [str(global_file.resolve()), str(ws_file.resolve())]

    prompt = compose_system_prompt(DEFAULT_SYSTEM_PROMPT, result)
    assert "<rules>" in prompt
    assert 'scope="global"' in prompt
    assert 'scope="workspace"' in prompt
    assert prompt.index("Global preference") < prompt.index("Workspace rule")
    assert "Do not load" not in prompt


def test_load_rules_deduplicates_when_workspace_equals_home(tmp_path: Path) -> None:
    home = tmp_path / ".oimate"
    home.mkdir()
    rule = home / "AGENTS.md"
    rule.write_text("Shared rule content.", encoding="utf-8")

    result = load_rules(oimate_home=home, workspace=home)
    assert len(result.rules) == 1
    assert result.rules[0].scope == "global"
    assert result.rules[0].path == rule.resolve()


def test_load_rules_skips_empty_and_warns_on_invalid_files(tmp_path: Path) -> None:
    # 1. 仅空白内容静默跳过，不产生告警
    home1 = tmp_path / "h1"
    ws1 = tmp_path / "w1"
    home1.mkdir()
    ws1.mkdir()
    (home1 / "AGENTS.md").write_text("   \n\t\n  ", encoding="utf-8")
    res1 = load_rules(oimate_home=home1, workspace=ws1)
    assert res1.rules == ()
    assert res1.warnings == ()

    # 2. 目录与二进制文件跳过并告警
    home2 = tmp_path / "h2"
    ws2 = tmp_path / "w2"
    (home2 / "AGENTS.md").mkdir(parents=True)
    ws2.mkdir()
    (ws2 / "AGENTS.md").write_bytes(b"hello\x00world")
    res2 = load_rules(oimate_home=home2, workspace=ws2)
    assert res2.rules == ()
    assert len(res2.warnings) == 2
    assert "not a regular file" in res2.warnings[0]
    assert "binary" in res2.warnings[1]

    # 3. 非法 UTF-8 与断链软链接跳过并告警
    home3 = tmp_path / "h3"
    ws3 = tmp_path / "w3"
    home3.mkdir()
    ws3.mkdir()
    (home3 / "AGENTS.md").write_bytes(b"\xff\xfe\xfd")
    (ws3 / "AGENTS.md").symlink_to(ws3 / "missing-target.md")
    res3 = load_rules(oimate_home=home3, workspace=ws3)
    assert res3.rules == ()
    assert len(res3.warnings) == 2
    assert "not valid UTF-8" in res3.warnings[0]
    assert "broken symlink" in res3.warnings[1]

    # 4. 超过 2 MB 原始体积上限跳过并告警
    home4 = tmp_path / "h4"
    ws4 = tmp_path / "w4"
    home4.mkdir()
    ws4.mkdir()
    (ws4 / "AGENTS.md").write_bytes(b"a" * (MAX_RULE_RAW_BYTES + 1))
    res4 = load_rules(oimate_home=home4, workspace=ws4)
    assert res4.rules == ()
    assert len(res4.warnings) == 1
    assert "exceeds 2 MB" in res4.warnings[0]


def test_load_rules_single_file_head_tail_truncation_and_omitted_headings(tmp_path: Path) -> None:
    home = tmp_path / ".oimate"
    ws = tmp_path / "ws"
    home.mkdir()
    ws.mkdir()

    head_section = "# Overview\n" + ("HEAD_RULE_LINE\n" * 60)
    middle_section = (
        "\n## Database Rules\n"
        + ("MIDDLE_DETAIL_LINE\n" * 40)
        + "\n```bash\n# Fake Comment Heading Inside Code Block\necho ok\n```\n"
        + "\n### Deployment Checklist\n"
        + ("MORE_MIDDLE_LINES\n" * 40)
    )
    tail_section = "\n## Final Guardrails\n" + ("TAIL_CONSTRAINT_LINE\n" * 35)
    rule_path = ws / "AGENTS.md"
    rule_path.write_text(head_section + middle_section + tail_section, encoding="utf-8")

    budget = 900
    result = load_rules(
        oimate_home=home,
        workspace=ws,
        max_file_chars=budget,
        max_total_chars=2_000,
    )
    assert len(result.rules) == 1
    rule = result.rules[0]
    assert rule.truncated is True
    assert rule.omitted_chars > 0
    assert len(rule.content) <= budget
    # 开头与结尾均被保留，且开头配额大于结尾配额（70% / 30%）
    assert rule.content.startswith("# Overview\nHEAD_RULE_LINE")
    assert rule.content.rstrip().endswith("TAIL_CONSTRAINT_LINE")
    marker_pos = rule.content.index("... [truncated ")
    marker_end = rule.content.index("] ...\n\n") + len("] ...\n\n")
    head_part = rule.content[:marker_pos]
    tail_part = rule.content[marker_end:]
    assert len(head_part) > len(tail_part) > 0
    # 省略标记包含完整文件路径、被略掉的章节标题，但不把代码块内注释误识别为标题
    assert str(rule_path.resolve()) in rule.content
    assert "Omitted sections:" in rule.content
    assert "Database Rules" in rule.content
    assert "Deployment Checklist" in rule.content
    assert "Fake Comment Heading" not in rule.content
    assert len(result.warnings) == 1
    assert "Rule file truncated:" in result.warnings[0]
    assert str(rule_path.resolve()) in result.warnings[0]


def test_load_rules_dual_budget_water_filling_no_double_truncation(tmp_path: Path) -> None:
    home = tmp_path / ".oimate"
    ws = tmp_path / "ws"
    home.mkdir()
    ws.mkdir()

    # 场景 A：全局很小（300），工作区很大（1,500），单文件 1,000、总计 1,100
    # 期望全局原样保留，工作区单次截断到 800（不出现双重省略标记）
    (home / "AGENTS.md").write_text("G" * 300, encoding="utf-8")
    (ws / "AGENTS.md").write_text("W" * 1_500, encoding="utf-8")
    res_a = load_rules(
        oimate_home=home,
        workspace=ws,
        max_file_chars=1_000,
        max_total_chars=1_100,
    )
    assert len(res_a.rules) == 2
    assert res_a.rules[0].truncated is False
    assert len(res_a.rules[0].content) == 300
    assert res_a.rules[1].truncated is True
    assert len(res_a.rules[1].content) <= 800
    assert res_a.rules[1].content.count("... [truncated ") == 1
    assert sum(len(r.content) for r in res_a.rules) <= 1_100
    assert len(res_a.warnings) == 1

    # 场景 B：两份都未超单文件上限（各 900 ≤ 1,000），但总和 1,800 > 1,200
    # 期望按水桶各分 600，各自只截断一次，总和 ≤ 1,200
    (home / "AGENTS.md").write_text("A" * 900, encoding="utf-8")
    (ws / "AGENTS.md").write_text("B" * 900, encoding="utf-8")
    res_b = load_rules(
        oimate_home=home,
        workspace=ws,
        max_file_chars=1_000,
        max_total_chars=1_200,
    )
    assert len(res_b.rules) == 2
    assert all(r.truncated for r in res_b.rules)
    assert all(len(r.content) <= 600 for r in res_b.rules)
    assert all(r.content.count("... [truncated ") == 1 for r in res_b.rules)
    assert sum(len(r.content) for r in res_b.rules) <= 1_200
    assert len(res_b.warnings) == 2

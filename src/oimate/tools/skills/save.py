"""Skill 沉淀保存工具（save_skill），严格校验路径与格式并原子写盘"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult
from oimate.tools.skills.store import (
    MAX_SKILL_CONTENT_CHARS,
    MAX_SKILL_DESCRIPTION_CHARS,
    SKILL_FILENAME,
    SKILL_NAME_RE,
    atomic_write_text,
    normalize_description,
    render_skill_markdown,
)


class SaveSkillTool:
    """将沉淀好的工作流保存为 ~/.oimate/skills/<name>/SKILL.md 的写入工具"""

    name: str = "save_skill"
    risk_level: RiskLevel = "write"
    description: str = (
        "Save a reusable workflow as a Skill under ~/.oimate/skills/<name>/SKILL.md. "
        "Requires user confirmation on every save. Provide a lowercase kebab-case name, "
        "a concise one-line description (<= 300 chars), and the Markdown instruction body "
        "(without YAML frontmatter). Set overwrite=true only when intentionally updating "
        "an existing user skill."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": (
                    "Skill name matching ^[a-z0-9][a-z0-9-]{0,63}$ (e.g. 'daily-digest')."
                ),
            },
            "description": {
                "type": "string",
                "description": "Concise one-line description shown in the Skills index (<= 300).",
            },
            "content": {
                "type": "string",
                "description": (
                    "Markdown instructions body without leading '---' YAML frontmatter "
                    "(<= 32,000 chars)."
                ),
            },
            "overwrite": {
                "type": "boolean",
                "description": "Allow replacing an existing user skill with the same name.",
            },
        },
        "required": ["name", "description", "content"],
    }

    def __init__(self, skills_dir: Path | None = None) -> None:
        self._skills_dir = skills_dir or (Path.home() / ".oimate" / "skills")

    def _save_sync(self, arguments: dict[str, Any]) -> ToolResult:
        raw_name = arguments.get("name")
        if not isinstance(raw_name, str) or not SKILL_NAME_RE.match(raw_name.strip()):
            return ToolResult(
                content=(
                    "Error: 'name' must match ^[a-z0-9][a-z0-9-]{0,63}$ "
                    "(lowercase letters, digits, and hyphens, starting with letter or digit)."
                ),
                is_error=True,
                status="error",
            )
        name = raw_name.strip()

        raw_desc = arguments.get("description")
        if not isinstance(raw_desc, str) or not normalize_description(raw_desc):
            return ToolResult(
                content="Error: 'description' must be a non-empty string.",
                is_error=True,
                status="error",
            )
        description = normalize_description(raw_desc)
        if len(description) > MAX_SKILL_DESCRIPTION_CHARS:
            return ToolResult(
                content=(
                    f"Error: 'description' is too long ({len(description)} chars; "
                    f"limit is {MAX_SKILL_DESCRIPTION_CHARS} chars)."
                ),
                is_error=True,
                status="error",
            )

        raw_content = arguments.get("content")
        if not isinstance(raw_content, str) or not raw_content.strip():
            return ToolResult(
                content="Error: 'content' must be a non-empty Markdown string.",
                is_error=True,
                status="error",
            )
        body = raw_content.replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(body) > MAX_SKILL_CONTENT_CHARS:
            return ToolResult(
                content=(
                    f"Error: 'content' is too long ({len(body):,} chars; "
                    f"limit is {MAX_SKILL_CONTENT_CHARS:,} chars)."
                ),
                is_error=True,
                status="error",
            )
        first_line = body.splitlines()[0].strip()
        if first_line == "---":
            return ToolResult(
                content=(
                    "Error: 'content' should contain only the Markdown body without leading "
                    "'---' YAML frontmatter (frontmatter is generated automatically)."
                ),
                is_error=True,
                status="error",
            )

        overwrite = arguments.get("overwrite", False)
        if not isinstance(overwrite, bool):
            return ToolResult(
                content="Error: 'overwrite' must be a boolean.",
                is_error=True,
                status="error",
            )

        root = self._skills_dir.resolve()
        raw_dir = root / name
        raw_file = raw_dir / SKILL_FILENAME
        if raw_dir.is_symlink() or raw_file.is_symlink():
            return ToolResult(
                content=f"Error: refusing to write through symlink at {raw_file}.",
                is_error=True,
                status="error",
            )
        target_dir = raw_dir.resolve()
        target_file = raw_file.resolve()
        if target_dir.parent != root or target_file.parent != target_dir:
            return ToolResult(
                content="Error: resolved skill path escapes the user skills directory.",
                is_error=True,
                status="error",
            )
        if target_file.exists() and not overwrite:
            return ToolResult(
                content=(
                    f"Error: user skill '{name}' already exists at {target_file}. "
                    "Inspect it with load_skill first, then pass overwrite=true to update it."
                ),
                is_error=True,
                status="error",
            )

        rendered = render_skill_markdown(name, description, body)
        try:
            atomic_write_text(target_file, rendered)
        except OSError as exc:
            return ToolResult(
                content=f"Error writing skill '{name}': {exc}",
                is_error=True,
                status="error",
            )

        verb = "Updated" if overwrite else "Saved"
        return ToolResult(
            content=(
                f"{verb} skill '{name}' at {target_file} ({len(rendered):,} chars). "
                "The Skills index will refresh on the next compaction or new session; "
                "you can already load it now with load_skill."
            )
        )

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del ctx
        return await asyncio.to_thread(self._save_sync, arguments)

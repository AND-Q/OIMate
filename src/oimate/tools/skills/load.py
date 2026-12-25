"""Skill 按需加载工具（load_skill），优先读取用户目录再回退内置目录"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult
from oimate.tools.skills.store import load_skill_document


class LoadSkillTool:
    """按名称读取 Skill 全文（SKILL.md）的只读工具"""

    name: str = "load_skill"
    risk_level: RiskLevel = "read"
    description: str = (
        "Load the full instructions of a workflow skill by its exact name from the Skills index. "
        "Checks user skills (~/.oimate/skills/) first, then built-in skills."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Exact skill name from the Skills index (e.g. 'research-brief').",
            }
        },
        "required": ["name"],
    }

    def __init__(
        self,
        skills_dir: Path | None = None,
        *,
        builtin_skills_dir: Path | None = None,
    ) -> None:
        self._skills_dir = skills_dir or (Path.home() / ".oimate" / "skills")
        self._builtin_skills_dir = builtin_skills_dir

    def _load_sync(self, arguments: dict[str, Any]) -> ToolResult:
        raw_name = arguments.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return ToolResult(
                content="Error: 'name' must be a non-empty string.",
                is_error=True,
                status="error",
            )
        doc, err = load_skill_document(
            raw_name.strip(),
            skills_dir=self._skills_dir,
            builtin_skills_dir=self._builtin_skills_dir,
        )
        if err is not None or doc is None:
            return ToolResult(
                content=err or "Error: skill could not be loaded.",
                is_error=True,
                status="error",
            )
        return ToolResult(
            content=(
                f"# Skill: {doc.name} (source: {doc.source}, path: {doc.path})\n\n"
                f"{doc.body}"
            )
        )

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del ctx
        return await asyncio.to_thread(self._load_sync, arguments)

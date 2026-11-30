"""L1 Skills 索引发现、按需加载（load_skill）与沉淀保存（save_skill）"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from oimate.tools.base import RiskLevel, ToolContext, ToolResult

SkillSource = Literal["builtin", "user"]

SKILL_FILENAME = "SKILL.md"
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_SKILL_DESCRIPTION_CHARS = 300
MAX_SKILL_CONTENT_CHARS = 32_000
MAX_SKILL_RAW_BYTES = 1 * 1024 * 1024
DEFAULT_BUILTIN_SKILLS_DIR = Path(__file__).resolve().parent.parent / "builtin_skills"


@dataclass(frozen=True)
class SkillSummary:
    """单个 Skill 的索引摘要，仅含名称、描述与来源路径，不含正文"""

    name: str
    description: str
    source: SkillSource
    path: Path


@dataclass(frozen=True)
class SkillDocument:
    """完整解析后的 Skill 文档，供 load_skill 按需返回正文"""

    name: str
    description: str
    source: SkillSource
    path: Path
    body: str


@dataclass(frozen=True)
class SkillsIndexSnapshot:
    """一次 Skills 索引扫描的结果，已按名称字典序稳定排序"""

    skills: tuple[SkillSummary, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def skill_names(self) -> list[str]:
        """按字典序返回已发现的 Skill 名称列表"""
        return [skill.name for skill in self.skills]


def _normalize_description(raw: str) -> str:
    """将描述文本合并为单行，避免索引列表断行错位"""
    return " ".join(raw.split())


def _unquote_yaml_scalar(value: str) -> str:
    """解析 YAML frontmatter 中的单行字符串值，兼容双引号、单引号与裸文本"""
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return stripped[1:-1]
        if isinstance(parsed, str):
            return parsed
        return stripped[1:-1]
    if len(stripped) >= 2 and stripped[0] == "'" and stripped[-1] == "'":
        return stripped[1:-1].replace("''", "'")
    return stripped


def _parse_frontmatter_fields(header_lines: list[str]) -> dict[str, str]:
    """轻量解析简单的 key: value 与折叠/字面量多行块，不引入额外 YAML 依赖"""
    fields: dict[str, str] = {}
    idx = 0
    total = len(header_lines)
    while idx < total:
        line = header_lines[idx]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        if ":" not in line or line[0].isspace():
            idx += 1
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip()
        val_stripped = raw_val.strip()
        if val_stripped in (">", ">-", "|", "|-"):
            block_lines: list[str] = []
            idx += 1
            while idx < total:
                next_line = header_lines[idx]
                if next_line.strip() == "":
                    block_lines.append("")
                    idx += 1
                elif next_line[0].isspace():
                    block_lines.append(next_line.strip())
                    idx += 1
                else:
                    break
            sep = "\n" if val_stripped.startswith("|") else " "
            fields[key] = sep.join(part for part in block_lines if part).strip()
            continue
        fields[key] = _unquote_yaml_scalar(raw_val)
        idx += 1
    return fields


def parse_skill_markdown(text: str) -> tuple[str, str, str]:
    """解析 SKILL.md 的 YAML frontmatter 与 Markdown 正文，格式非法时抛出 ValueError"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ValueError("missing opening '---' YAML frontmatter delimiter")

    close_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            close_idx = idx
            break
    if close_idx is None:
        raise ValueError("missing closing '---' YAML frontmatter delimiter")

    fields = _parse_frontmatter_fields(lines[1:close_idx])
    name = fields.get("name", "").strip()
    description = _normalize_description(fields.get("description", ""))
    body = "\n".join(lines[close_idx + 1 :]).strip()

    if not name:
        raise ValueError("frontmatter missing required 'name' field")
    if not SKILL_NAME_RE.match(name):
        raise ValueError(
            f"invalid skill name '{name}' (must match ^[a-z0-9][a-z0-9-]{{0,63}}$)"
        )
    if not description:
        raise ValueError("frontmatter missing required 'description' field")
    if not body:
        raise ValueError("skill body is empty")
    return name, description, body


def render_skill_markdown(name: str, description: str, body: str) -> str:
    """生成带合法 YAML frontmatter 的 SKILL.md 文本"""
    quoted_desc = json.dumps(description, ensure_ascii=False)
    return f"---\nname: {name}\ndescription: {quoted_desc}\n---\n\n{body.strip()}\n"


def _read_skill_file(
    path: Path,
    *,
    expected_name: str,
    source: SkillSource,
) -> tuple[SkillDocument | None, str | None]:
    """安全读取并校验单个 SKILL.md，返回 (文档或 None, 告警或 None)"""
    try:
        st = path.stat()
    except FileNotFoundError:
        if path.is_symlink():
            return None, f"Skipped skill file {path}: broken symlink"
        return None, None
    except OSError as exc:
        return None, f"Skipped skill file {path}: {exc}"

    resolved = path.resolve()
    if not stat.S_ISREG(st.st_mode):
        return None, f"Skipped skill file {resolved}: not a regular file"
    if st.st_size > MAX_SKILL_RAW_BYTES:
        return (
            None,
            f"Skipped skill file {resolved}: file size ({st.st_size:,} bytes) exceeds 1 MB limit",
        )

    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        return None, f"Skipped skill file {resolved}: {exc}"

    if b"\x00" in raw_bytes:
        return None, f"Skipped skill file {resolved}: appears to be a binary file"

    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, f"Skipped skill file {resolved}: file is not valid UTF-8"

    try:
        name, description, body = parse_skill_markdown(text)
    except ValueError as exc:
        return None, f"Skipped invalid skill {resolved}: {exc}"

    if name != expected_name:
        return (
            None,
            f"Skipped invalid skill {resolved}: frontmatter name '{name}' "
            f"does not match directory '{expected_name}'",
        )

    if len(description) > MAX_SKILL_DESCRIPTION_CHARS:
        description = description[: MAX_SKILL_DESCRIPTION_CHARS - 3].rstrip() + "..."

    return (
        SkillDocument(
            name=name,
            description=description,
            source=source,
            path=resolved,
            body=body,
        ),
        None,
    )


def discover_skills(
    skills_dir: Path,
    *,
    builtin_skills_dir: Path | None = None,
) -> SkillsIndexSnapshot:
    """扫描内置与用户 Skills 目录，同名时用户覆盖内置，按名称字典序返回索引"""
    builtin_root = builtin_skills_dir or DEFAULT_BUILTIN_SKILLS_DIR
    found: dict[str, SkillSummary] = {}
    warnings: list[str] = []

    roots: list[tuple[SkillSource, Path]] = [
        ("builtin", builtin_root),
        ("user", skills_dir),
    ]
    for source, root in roots:
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            warnings.append(f"Skipped skills directory {root}: {exc}")
            continue
        for child in children:
            if child.name.startswith(".") or child.name == "__pycache__":
                continue
            if not child.is_dir():
                continue
            skill_file = child / SKILL_FILENAME
            if not skill_file.exists() and not skill_file.is_symlink():
                continue
            doc, warning = _read_skill_file(
                skill_file,
                expected_name=child.name,
                source=source,
            )
            if warning is not None:
                warnings.append(warning)
                continue
            if doc is not None:
                found[doc.name] = SkillSummary(
                    name=doc.name,
                    description=doc.description,
                    source=doc.source,
                    path=doc.path,
                )

    ordered = tuple(found[name] for name in sorted(found))
    return SkillsIndexSnapshot(skills=ordered, warnings=tuple(warnings))


def load_skill_document(
    name: str,
    *,
    skills_dir: Path,
    builtin_skills_dir: Path | None = None,
) -> tuple[SkillDocument | None, str | None]:
    """按名称实时加载单个 Skill 全文（优先用户目录，其次内置目录）"""
    if not SKILL_NAME_RE.match(name):
        return (
            None,
            f"Error: invalid skill name '{name}' "
            "(use lowercase letters, digits, and hyphens only).",
        )

    builtin_root = builtin_skills_dir or DEFAULT_BUILTIN_SKILLS_DIR
    candidates: list[tuple[SkillSource, Path]] = [
        ("user", skills_dir / name / SKILL_FILENAME),
        ("builtin", builtin_root / name / SKILL_FILENAME),
    ]
    for source, skill_file in candidates:
        if not skill_file.exists() and not skill_file.is_symlink():
            continue
        doc, warning = _read_skill_file(skill_file, expected_name=name, source=source)
        if warning is not None:
            return None, f"Error: {warning}"
        if doc is not None:
            return doc, None

    available = discover_skills(skills_dir, builtin_skills_dir=builtin_root).skill_names
    avail_text = ", ".join(available) if available else "(none)"
    return None, f"Error: skill '{name}' not found. Available skills: {avail_text}"


def format_skills_index_block(snapshot: SkillsIndexSnapshot) -> str:
    """将已发现的 Skills 索引格式化为注入 system_prompt 的 <skills> 块（不含正文）"""
    if not snapshot.skills:
        return ""
    header = (
        "Reusable workflow skills are available. Only their names and descriptions are shown here. "
        "When a task matches a skill, call `load_skill` with its exact name before following it."
    )
    lines = [f"- {skill.name}: {skill.description}" for skill in snapshot.skills]
    return "<skills>\n" + header + "\n\n" + "\n".join(lines) + "\n</skills>"


def _atomic_write_text(path: Path, text: str) -> None:
    """通过同目录临时文件与 os.replace 原子写入 SKILL.md"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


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
        if not isinstance(raw_desc, str) or not _normalize_description(raw_desc):
            return ToolResult(
                content="Error: 'description' must be a non-empty string.",
                is_error=True,
                status="error",
            )
        description = _normalize_description(raw_desc)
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
            _atomic_write_text(target_file, rendered)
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

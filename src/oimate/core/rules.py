"""L2 全局与工作区规则（AGENTS.md）发现、双上限配额截断与格式化"""

from __future__ import annotations

import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

RULE_FILENAME = "AGENTS.md"
MAX_RULE_FILE_CHARS = 15_000
MAX_RULES_TOTAL_CHARS = 20_000
MAX_RULE_RAW_BYTES = 2 * 1024 * 1024
RULE_HEAD_RATIO = 0.7
MAX_OMITTED_HEADINGS = 10
_MAX_HEADINGS_SUMMARY_CHARS = 300
_HEADING_RE = re.compile(r"^#{1,6}\s+\S")

RuleScope = Literal["global", "workspace"]


@dataclass(frozen=True)
class LoadedRule:
    """单份已加载的规则文件及其截断统计信息"""

    scope: RuleScope
    path: Path
    content: str
    original_chars: int
    truncated: bool = False
    omitted_chars: int = 0


@dataclass(frozen=True)
class RulesLoadResult:
    """一次规则加载的完整结果，包含已加载规则列表与需要提示用户的告警"""

    rules: tuple[LoadedRule, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def rule_files(self) -> list[str]:
        """按加载顺序返回已生效规则文件的绝对路径列表"""
        return [str(rule.path) for rule in self.rules]


def _allocate_budgets(
    lengths: list[int],
    *,
    max_file_chars: int,
    max_total_chars: int,
) -> list[int]:
    """按单文件上限与总上限一次性计算每份规则的最终字符配额，避免二次截断"""
    if not lengths:
        return []
    budgets = [min(length, max_file_chars) for length in lengths]
    if sum(budgets) <= max_total_chars:
        return budgets
    if len(budgets) == 1:
        return [min(budgets[0], max_total_chars)]
    # 双文件总和超限时采用保底分配：未超半数的文件原样保留，另一份拿剩余配额
    half = max_total_chars // 2
    if budgets[0] <= half:
        budgets[1] = max_total_chars - budgets[0]
    elif budgets[1] <= half:
        budgets[0] = max_total_chars - budgets[1]
    else:
        budgets[0] = half
        budgets[1] = max_total_chars - half
    return budgets


def _extract_omitted_headings(
    text: str,
    start: int,
    end: int,
    *,
    limit: int = MAX_OMITTED_HEADINGS,
    max_summary_chars: int = _MAX_HEADINGS_SUMMARY_CHARS,
) -> list[str]:
    """扫描被省略区间的 Markdown 标题，跳过代码块中的井号注释"""
    headings: list[str] = []
    offset = 0
    in_fence = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
        elif not in_fence and start <= offset < end and _HEADING_RE.match(stripped):
            headings.append(stripped.lstrip("#").strip())
        offset += len(line)

    if not headings:
        return []
    selected: list[str] = []
    used_chars = 0
    for title in headings[:limit]:
        sep_len = 2 if selected else 0
        if selected and used_chars + sep_len + len(title) > max_summary_chars:
            selected.append("...")
            return selected
        selected.append(title)
        used_chars += sep_len + len(title)
    if len(headings) > limit:
        selected.append("...")
    return selected


def _build_truncation_marker(
    *,
    path: Path,
    total: int,
    omitted: int,
    headings: list[str],
) -> str:
    """组装首尾截断中间插入的省略说明，包含省略字数、章节标题与完整文件路径"""
    sections_part = f" Omitted sections: {'; '.join(headings)}." if headings else ""
    return (
        f"\n\n... [truncated {path}: omitted {omitted:,} of {total:,} chars.{sections_part} "
        f"Read the full file if you need the omitted details.] ...\n\n"
    )


def _truncate_head_tail(text: str, path: Path, budget: int) -> tuple[str, int]:
    """将超长规则按 70% 开头与 30% 结尾截断至 budget 内，返回截断后文本与省略字符数"""
    total = len(text)
    if total <= budget:
        return text, 0
    if budget <= 0:
        return "", total

    base_probe = _build_truncation_marker(path=path, total=total, omitted=total, headings=[])
    base_content_budget = budget - len(base_probe)
    if base_content_budget <= 0:
        # 极端小配额时直接保底切分，确保结果长度严格不超 budget
        return text[:budget], total - budget

    # 先按基础标记估算省略区间，提取被略掉的 Markdown 章节标题
    probe_head = int(base_content_budget * RULE_HEAD_RATIO)
    probe_tail = base_content_budget - probe_head
    headings = _extract_omitted_headings(
        text,
        probe_head,
        total - probe_tail,
        max_summary_chars=min(_MAX_HEADINGS_SUMMARY_CHARS, max(0, base_content_budget // 4)),
    )

    probe_marker = _build_truncation_marker(
        path=path,
        total=total,
        omitted=total,
        headings=headings,
    )
    content_budget = budget - len(probe_marker)
    if content_budget <= 0:
        headings = []
        probe_marker = base_probe
        content_budget = base_content_budget

    head_len = int(content_budget * RULE_HEAD_RATIO)
    tail_len = content_budget - head_len
    head = text[:head_len] if head_len > 0 else ""
    tail = text[-tail_len:] if tail_len > 0 else ""
    omitted = max(0, total - len(head) - len(tail))
    marker = _build_truncation_marker(
        path=path,
        total=total,
        omitted=omitted,
        headings=headings,
    )
    return f"{head}{marker}{tail}", omitted


def load_rules(
    *,
    oimate_home: Path,
    workspace: Path,
    max_file_chars: int = MAX_RULE_FILE_CHARS,
    max_total_chars: int = MAX_RULES_TOTAL_CHARS,
) -> RulesLoadResult:
    """依次读取全局与工作区根目录的 AGENTS.md，按双上限单次首尾截断后返回"""
    candidates: list[tuple[RuleScope, Path]] = [
        ("global", oimate_home / RULE_FILENAME),
        ("workspace", workspace / RULE_FILENAME),
    ]

    raw_items: list[tuple[RuleScope, Path, str]] = []
    warnings: list[str] = []
    seen_paths: set[Path] = set()

    for scope, candidate in candidates:
        try:
            st = candidate.stat()
        except FileNotFoundError:
            if candidate.is_symlink():
                warnings.append(f"Skipped rule file {candidate}: broken symlink")
            continue
        except OSError as exc:
            warnings.append(f"Skipped rule file {candidate}: {exc}")
            continue

        resolved = candidate.resolve()
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)

        if not stat.S_ISREG(st.st_mode):
            warnings.append(f"Skipped rule file {resolved}: not a regular file")
            continue
        if st.st_size > MAX_RULE_RAW_BYTES:
            warnings.append(
                f"Skipped rule file {resolved}: file size ({st.st_size:,} bytes) exceeds 2 MB limit"
            )
            continue

        try:
            raw_bytes = resolved.read_bytes()
        except OSError as exc:
            warnings.append(f"Skipped rule file {resolved}: {exc}")
            continue

        if b"\x00" in raw_bytes:
            warnings.append(f"Skipped rule file {resolved}: appears to be a binary file")
            continue

        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            warnings.append(f"Skipped rule file {resolved}: file is not valid UTF-8")
            continue

        normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not normalized:
            continue

        raw_items.append((scope, resolved, normalized))

    if not raw_items:
        return RulesLoadResult(rules=(), warnings=tuple(warnings))

    budgets = _allocate_budgets(
        [len(text) for _, _, text in raw_items],
        max_file_chars=max_file_chars,
        max_total_chars=max_total_chars,
    )

    loaded: list[LoadedRule] = []
    for (scope, path, text), budget in zip(raw_items, budgets, strict=True):
        original_chars = len(text)
        if original_chars > budget:
            clipped, omitted_chars = _truncate_head_tail(text, path, budget)
            loaded.append(
                LoadedRule(
                    scope=scope,
                    path=path,
                    content=clipped,
                    original_chars=original_chars,
                    truncated=True,
                    omitted_chars=omitted_chars,
                )
            )
            warnings.append(
                f"Rule file truncated: {path} "
                f"({original_chars:,} → {len(clipped):,} chars, omitted {omitted_chars:,} chars)"
            )
        else:
            loaded.append(
                LoadedRule(
                    scope=scope,
                    path=path,
                    content=text,
                    original_chars=original_chars,
                )
            )

    return RulesLoadResult(rules=tuple(loaded), warnings=tuple(warnings))


def format_rules_block(rules: tuple[LoadedRule, ...] | list[LoadedRule]) -> str:
    """将已加载的规则文件格式化为注入 system_prompt 的 <rules> 块"""
    if not rules:
        return ""
    header = (
        "Follow the user and workspace rules below. "
        "When global and workspace rules conflict, prefer the more specific workspace rules "
        "unless they violate core safety instructions."
    )
    sections = [
        f'<rule scope="{rule.scope}" path="{rule.path}">\n{rule.content}\n</rule>'
        for rule in rules
    ]
    return "<rules>\n" + header + "\n\n" + "\n\n".join(sections) + "\n</rules>"

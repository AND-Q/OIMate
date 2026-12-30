"""L2 公共 FTS5 文本检索辅助：CJK 分字插空、安全查询表达式构造与命中片段高亮"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

DEFAULT_SNIPPET_CHARS = 240

# 匹配单个 CJK 汉字用于分字插空，使 FTS5 unicode61 能精确检索 1~2 字及任意连续中文子串
_CJK_CHAR_RE = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])")
_SEARCHABLE_TOKEN_RE = re.compile(r"[0-9A-Za-z_\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_RAW_TERM_RE = re.compile(r"[0-9A-Za-z_.\-\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")


def prepare_fts_text(text: str) -> str:
    """在每个 CJK 字符两侧补空格并折叠空白，供 FTS5 unicode61 建索引与短语检索"""
    spaced = _CJK_CHAR_RE.sub(r" \1 ", text)
    return " ".join(spaced.split())


def build_fts_query(
    query: str,
    *,
    mode: Literal["and", "or"] = "and",
) -> tuple[str, list[str], list[str]]:
    """将用户关键词转为安全的 FTS5 查询表达式，返回 (fts_expr, phrases, highlight_terms)"""
    phrases: list[str] = []
    highlight_terms: list[str] = []

    for raw_part in query.strip().split():
        sub_tokens = _SEARCHABLE_TOKEN_RE.findall(prepare_fts_text(raw_part))
        if not sub_tokens:
            continue
        escaped = [tok.replace('"', '""') for tok in sub_tokens]
        phrases.append(f'"{" ".join(escaped)}"')

        cleaned = _RAW_TERM_RE.findall(raw_part)
        if cleaned:
            highlight_terms.append(" ".join(cleaned))

    if not phrases:
        return "", [], []

    joiner = " AND " if mode == "and" else " OR "
    return joiner.join(phrases), phrases, highlight_terms


def collapse_whitespace(text: str) -> str:
    """将多行与连续空白压缩为单空格，便于单行摘要和片段展示"""
    return " ".join(text.split())


def truncate_text(text: str, max_chars: int) -> str:
    """将单行文本截断至指定字符上限，超出时末尾附加省略号"""
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."


def make_snippet(
    raw_text: str,
    terms: Sequence[str],
    *,
    max_chars: int = DEFAULT_SNIPPET_CHARS,
) -> str:
    """在原文中定位首个命中关键词并居中截取片段，标注匹配词且严格不超过上限"""
    compact = collapse_whitespace(raw_text)
    if not compact:
        return ""

    # 优先匹配更长的完整关键词，避免短词抢占位置
    ordered_terms = sorted(
        {term.strip() for term in terms if term.strip()},
        key=len,
        reverse=True,
    )
    match_span: tuple[int, int] | None = None
    lower_compact = compact.lower()
    for term in ordered_terms:
        idx = lower_compact.find(term.lower())
        if idx != -1:
            match_span = (idx, idx + len(term))
            break

    if match_span is None:
        return truncate_text(compact, max_chars)

    start, end = match_span
    # 为 [...] 标记与前后省略号预留空间，保证最终输出严格不超过 max_chars
    inner_budget = max(20, max_chars - 8)
    if len(compact) <= inner_budget:
        win_start, win_end = 0, len(compact)
    else:
        lead = inner_budget // 3
        win_start = max(0, start - lead)
        win_end = min(len(compact), win_start + inner_budget)
        if win_end - win_start < inner_budget:
            win_start = max(0, win_end - inner_budget)

    segment = compact[win_start:win_end]
    rel_start = start - win_start
    rel_end = min(len(segment), end - win_start)
    if 0 <= rel_start < rel_end <= len(segment):
        segment = (
            segment[:rel_start] + "[" + segment[rel_start:rel_end] + "]" + segment[rel_end:]
        )

    prefix = "..." if win_start > 0 else ""
    suffix = "..." if win_end < len(compact) else ""
    return truncate_text(f"{prefix}{segment}{suffix}", max_chars)

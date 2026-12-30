"""纯文本与 Markdown 笔记扫描、安全读取与结构分块（零数据库与网络依赖）"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

# 扫描过滤与分块常量
NOTE_EXTENSIONS: frozenset[str] = frozenset({".md", ".markdown", ".txt"})
SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {"node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
)
MAX_NOTE_FILE_BYTES = 1 * 1024 * 1024
DEFAULT_CHUNK_MAX_CHARS = 900
DEFAULT_CHUNK_OVERLAP_CHARS = 150

_HEADING_LINE_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


@dataclass(frozen=True)
class NoteChunkDraft:
    """单篇笔记切分出的待入库分块，保留精确 1-based 起止行号与标题路径"""

    heading: str
    start_line: int
    end_line: int
    content: str


def build_chunk_context_text(file_path: str, heading: str, content: str) -> str:
    """将文件名与标题路径拼在分块正文前，提升 FTS5、向量与精排的上下文理解准确度"""
    filename = Path(file_path).name
    header = f"Title: {filename} | Section: {heading}" if heading else f"Title: {filename}"
    return f"{header}\n{content}"


def sha256_text(text: str) -> str:
    """计算文本 UTF-8 内容摘要，用于文件变更与分块校验"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _split_long_lines(
    lines: list[tuple[int, str]],
    *,
    max_chars: int,
    overlap_chars: int,
) -> list[tuple[int, int, str]]:
    """将一个段落内的多行按字符上限与重叠窗口切分为 (start_line, end_line, text) 列表"""
    if not lines:
        return []
    result: list[tuple[int, int, str]] = []
    idx = 0
    total = len(lines)
    while idx < total:
        # 处理单个超长无换行长行：按字符滑窗切分并保留同一行号
        line_no, first_text = lines[idx]
        if len(first_text) > max_chars:
            step = max(1, max_chars - min(overlap_chars, max_chars // 2))
            pos = 0
            while pos < len(first_text):
                piece = first_text[pos : pos + max_chars].strip()
                if piece:
                    result.append((line_no, line_no, piece))
                if pos + max_chars >= len(first_text):
                    break
                pos += step
            idx += 1
            continue

        cur: list[tuple[int, str]] = []
        cur_chars = 0
        while idx < total:
            ln, txt = lines[idx]
            added = len(txt) + (1 if cur else 0)
            if cur and cur_chars + added > max_chars:
                break
            cur.append((ln, txt))
            cur_chars += added
            idx += 1

        chunk_text = "\n".join(txt for _, txt in cur).strip()
        if chunk_text:
            result.append((cur[0][0], cur[-1][0], chunk_text))

        if idx >= total:
            break

        # 仅在后面仍有未切完内容时，从本块末尾回退若干行作为重叠上下文
        if overlap_chars > 0 and len(cur) > 1:
            back_chars = 0
            back_lines = 0
            for _, prev_txt in reversed(cur[1:]):
                back_chars += len(prev_txt) + 1
                back_lines += 1
                if back_chars >= overlap_chars:
                    break
            idx -= back_lines
    return result


def chunk_note_text(
    text: str,
    *,
    max_chars: int = DEFAULT_CHUNK_MAX_CHARS,
    overlap_chars: int = DEFAULT_CHUNK_OVERLAP_CHARS,
) -> list[NoteChunkDraft]:
    """按 Markdown 标题层级与段落边界切分纯文本笔记，精确记录 1-based 行号并避开代码块内假标题"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = normalized.split("\n")

    sections: list[tuple[str, list[tuple[int, str]]]] = []
    heading_stack: list[tuple[int, str]] = []
    current_heading = ""
    current_lines: list[tuple[int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    def _flush_section(*, skip_heading_only: bool = False) -> None:
        nonlocal current_lines
        trimmed = list(current_lines)
        while trimmed and not trimmed[0][1].strip():
            trimmed.pop(0)
        while trimmed and not trimmed[-1][1].strip():
            trimmed.pop()
        # 紧接子标题的孤立空标题行不单独成块（其标题已沉淀进子节的 heading 路径）
        is_orphan_heading = (
            skip_heading_only
            and len(trimmed) == 1
            and _HEADING_LINE_RE.match(trimmed[0][1]) is not None
        )
        if trimmed and not is_orphan_heading:
            sections.append((current_heading, trimmed))
        current_lines = []

    for line_no, line in enumerate(raw_lines, start=1):
        fence_match = _FENCE_LINE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
            current_lines.append((line_no, line))
            continue

        if not in_fence:
            heading_match = _HEADING_LINE_RE.match(line)
            if heading_match:
                _flush_section(skip_heading_only=True)
                level = len(heading_match.group(1))
                title = heading_match.group(2).strip()
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, title))
                current_heading = " > ".join(item[1] for item in heading_stack)
                current_lines.append((line_no, line))
                continue

        current_lines.append((line_no, line))

    _flush_section()

    chunks: list[NoteChunkDraft] = []
    for heading, sec_lines in sections:
        # 先按空行分段落，再尽量贪心合并相邻段落；超长段落交由行滑窗切分
        paragraphs: list[list[tuple[int, str]]] = []
        buf: list[tuple[int, str]] = []
        for item in sec_lines:
            if not item[1].strip():
                if buf:
                    paragraphs.append(buf)
                    buf = []
            else:
                buf.append(item)
        if buf:
            paragraphs.append(buf)

        packed: list[tuple[int, str]] = []
        packed_chars = 0

        def _emit_packed(target_heading: str) -> None:
            nonlocal packed, packed_chars
            if not packed:
                return
            joined = "\n".join(txt for _, txt in packed).strip()
            if joined:
                chunks.append(
                    NoteChunkDraft(
                        heading=target_heading,
                        start_line=packed[0][0],
                        end_line=packed[-1][0],
                        content=joined,
                    )
                )
            packed = []
            packed_chars = 0

        for para in paragraphs:
            para_text = "\n".join(txt for _, txt in para)
            if len(para_text) > max_chars:
                _emit_packed(heading)
                for s_line, e_line, piece in _split_long_lines(
                    para,
                    max_chars=max_chars,
                    overlap_chars=overlap_chars,
                ):
                    chunks.append(
                        NoteChunkDraft(
                            heading=heading,
                            start_line=s_line,
                            end_line=e_line,
                            content=piece,
                        )
                    )
                continue

            sep_cost = 2 if packed else 0
            if packed and packed_chars + sep_cost + len(para_text) > max_chars:
                _emit_packed(heading)
            if packed:
                # 用虚拟空行保持段间可读性，行号沿用前一段尾行
                packed.append((packed[-1][0], ""))
                packed_chars += 1
            packed.extend(para)
            packed_chars += len(para_text) + (1 if packed else 0)

        _emit_packed(heading)

    return chunks


def discover_note_files(note_dirs: Sequence[Path]) -> list[tuple[Path, Path, int, int]]:
    """安全扫描笔记目录，返回排序后的 (resolved_file, root_dir, mtime_ns, size) 列表"""
    discovered: dict[Path, tuple[Path, int, int]] = {}
    for root in note_dirs:
        resolved_root = root.expanduser().resolve()
        if not resolved_root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
            # 原地过滤隐藏目录与依赖/缓存目录，避免深入无关路径
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d not in SKIP_DIR_NAMES
            )
            cur_dir = Path(dirpath)
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                if Path(fname).suffix.lower() not in NOTE_EXTENSIONS:
                    continue
                candidate = cur_dir / fname
                try:
                    resolved_file = candidate.resolve(strict=True)
                    if not resolved_file.is_relative_to(resolved_root):
                        continue
                    st = resolved_file.stat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_size == 0 or st.st_size > MAX_NOTE_FILE_BYTES:
                    continue
                if resolved_file not in discovered:
                    discovered[resolved_file] = (resolved_root, st.st_mtime_ns, st.st_size)

    return [
        (fpath, meta[0], meta[1], meta[2])
        for fpath, meta in sorted(discovered.items(), key=lambda pair: str(pair[0]))
    ]


def read_utf8_note(path: Path) -> str | None:
    """安全读取 UTF-8 纯文本笔记，遇到二进制文件或非 UTF-8 内容时返回 None 跳过"""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw or len(raw) > MAX_NOTE_FILE_BYTES or b"\x00" in raw:
        return None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    return text if text.strip() else None

"""L2 纯文本笔记混合检索引擎：Markdown 结构分块、SQLite FTS5 + 向量 RRF + 可选 API 精排与评测"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import time
from array import array
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from oimate.config import Config
from oimate.providers.embedding import (
    EmbeddingAdapter,
    OpenAICompatEmbeddingAdapter,
    decode_vector,
    dot_product,
    encode_vector,
)
from oimate.providers.rerank import (
    OpenAICompatRerankAdapter,
    RerankAdapter,
)
from oimate.session.lock import (
    FileLock,
    SessionStorageBusyError,
    SessionStorageError,
    lock_path_for_internal,
)
from oimate.session.search import (
    _connect_index_readonly,
    _escape_like_prefix,
    _remove_sqlite_files,
    build_fts_query,
    make_snippet,
    prepare_fts_text,
)
from oimate.session.store import (
    _DB_BUSY_TIMEOUT_MS,
    _JOURNAL_SIZE_LIMIT_BYTES,
    _run_with_busy_retry,
    _run_write_tx,
)
from oimate.tools.base import RiskLevel, ToolContext, ToolResult

# 派生索引文件名，置于 <oimate_home>/index 下，随时可删除或从原笔记重建
NOTES_INDEX_FILENAME = "notes_index.db"

# SQLite application_id（ASCII "OIMN"），防止误覆写非 OIMate 数据库
_INDEX_APPLICATION_ID = 0x4F494D4E
_INDEX_SCHEMA_VERSION = 1
_INDEX_LOCK_TIMEOUT_S = 10.0

# 扫描过滤与分块常量
NOTE_EXTENSIONS: frozenset[str] = frozenset({".md", ".markdown", ".txt"})
SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {"node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
)
MAX_NOTE_FILE_BYTES = 1 * 1024 * 1024
DEFAULT_CHUNK_MAX_CHARS = 900
DEFAULT_CHUNK_OVERLAP_CHARS = 150

# 检索与展示常量
DEFAULT_SEARCH_LIMIT = 5
MAX_SEARCH_LIMIT = 10
MAX_SNIPPETS_PER_FILE = 2
MAX_SNIPPET_CHARS = 280
_CHANNEL_CANDIDATE_LIMIT = 50

_HEADING_LINE_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})")

RetrievalMode = Literal["auto", "fts", "vector", "hybrid", "hybrid+rerank"]
MatchKind = Literal["keyword", "semantic", "hybrid"]

_NOTES_SCHEMA_SQL = """
CREATE TABLE index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE note_files (
    file_path TEXT PRIMARY KEY,
    root_dir TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE note_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    root_dir TEXT NOT NULL,
    heading TEXT NOT NULL DEFAULT '',
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_note_chunks_file ON note_chunks(file_path);

CREATE VIRTUAL TABLE note_chunks_fts USING fts5(
    indexed_text,
    tokenize = 'unicode61'
);

CREATE TABLE note_chunk_vectors (
    chunk_id INTEGER PRIMARY KEY,
    model_key TEXT NOT NULL,
    dims INTEGER NOT NULL,
    vector BLOB NOT NULL
);
"""


@dataclass(frozen=True)
class NoteChunkDraft:
    """单篇笔记切分出的待入库分块，保留精确 1-based 起止行号与标题路径"""

    heading: str
    start_line: int
    end_line: int
    content: str


@dataclass(frozen=True)
class NoteSyncStats:
    """增量同步或全量重建后的统计摘要"""

    files_scanned: int
    files_updated: int
    files_removed: int
    total_files: int
    total_chunks: int
    embedded_added: int
    embedded_total: int
    pending_embed: int
    rebuilt: bool
    duration_ms: int


@dataclass(frozen=True)
class NotesIndexStatus:
    """笔记索引库的只读状态摘要，供 oimate index status 展示"""

    index_db: Path
    exists: bool
    note_dirs: tuple[str, ...]
    total_files: int
    total_chunks: int
    embedded_chunks: int
    embedding_model_key: str
    embedding_enabled: bool
    rerank_enabled: bool


@dataclass(frozen=True)
class NoteSnippet:
    """单篇命中笔记中的一个高分片段"""

    chunk_id: int
    heading: str
    start_line: int
    end_line: int
    snippet: str
    score: float
    match_kind: MatchKind


@dataclass(frozen=True)
class NoteSearchHit:
    """按笔记文件去重聚合后的检索命中项"""

    file_path: str
    root_dir: str
    updated_at: str
    score: float
    match_kind: MatchKind
    reranked: bool
    snippets: tuple[NoteSnippet, ...]


@dataclass(frozen=True)
class NotesSearchResponse:
    """笔记混合检索返回结果，记录命中列表、实际启用模式与待补算向量余量"""

    hits: tuple[NoteSearchHit, ...]
    mode_used: str
    relaxed_or: bool = False
    pending_embed: int = 0


@dataclass(frozen=True)
class RetrievalEvalCase:
    """单条离线检索评测用例，包含查询词与期望命中的笔记文件标识"""

    query: str
    expected: tuple[str, ...]
    path_prefix: str | None = None


@dataclass(frozen=True)
class ModeEvalSummary:
    """单个检索模式在一组评测用例上的量化指标汇总"""

    mode: str
    cases: int
    k: int
    hit_rate: float
    recall_at_k: float
    mrr: float
    ndcg_at_k: float
    avg_latency_ms: float


def build_chunk_context_text(file_path: str, heading: str, content: str) -> str:
    """将文件名与标题路径拼在分块正文前，提升 FTS5、向量与精排的上下文理解准确度"""
    filename = Path(file_path).name
    header = f"Title: {filename} | Section: {heading}" if heading else f"Title: {filename}"
    return f"{header}\n{content}"


def _sha256_text(text: str) -> str:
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


def _discover_note_files(note_dirs: Sequence[Path]) -> list[tuple[Path, Path, int, int]]:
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


def _read_utf8_note(path: Path) -> str | None:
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


def _iso_from_mtime_ns(mtime_ns: int) -> str:
    """将纳秒时间戳格式化为紧凑 UTC ISO 字符串"""
    dt = datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_short_time(iso_ts: str) -> str:
    """将 ISO UTC 时间格式化为 YYYY-MM-DD HH:MMZ"""
    if not iso_ts:
        return "unknown"
    return iso_ts[:16].replace("T", " ") + "Z"


def _build_path_filter_sql(path_prefix: str | None) -> tuple[str, list[str]]:
    """构造 SQL 层的大小写不敏感路径前缀/子串过滤子句（支持 ~ 展开），避免后过滤漏召回"""
    if not path_prefix or not path_prefix.strip():
        return "", []
    cleaned = path_prefix.strip()
    expanded = str(Path(cleaned).expanduser())
    raw_pat = f"%{_escape_like_prefix(cleaned.lower())}%"
    exp_pat = f"{_escape_like_prefix(expanded.lower())}%"
    return (
        "(LOWER(c.file_path) LIKE ? ESCAPE '\\' OR LOWER(c.file_path) LIKE ? ESCAPE '\\')",
        [exp_pat, raw_pat],
    )


class NotesHybridIndex:
    """管理纯文本笔记派生索引库（notes_index.db），支持增量同步、三阶段混合检索与离线评测"""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.index_dir = config.index_dir
        self.index_db = self.index_dir / NOTES_INDEX_FILENAME

    def note_dirs(self) -> list[Path]:
        """返回当前配置下实际存在的全部笔记目录"""
        return self.config.retrieval.resolved_note_dirs(self.config.oimate_home)

    def _index_lock(self) -> FileLock:
        """构造保护 notes_index.db 写入的跨进程文件锁"""
        return FileLock(
            lock_path_for_internal(self.index_dir, "notes_index"),
            owner="notes_index",
        )

    def _create_fresh_index(self) -> sqlite3.Connection:
        """在持锁状态下创建全新的 notes_index.db 并写入应用标识与 schema 版本"""
        self.index_dir.mkdir(parents=True, exist_ok=True)
        _remove_sqlite_files(self.index_db)
        conn = sqlite3.connect(
            self.index_db,
            timeout=_DB_BUSY_TIMEOUT_MS / 1000.0,
            isolation_level=None,
        )
        try:
            conn.execute(f"PRAGMA busy_timeout = {_DB_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute(f"PRAGMA journal_size_limit = {_JOURNAL_SIZE_LIMIT_BYTES}")
            _run_with_busy_retry(
                lambda: conn.execute("PRAGMA journal_mode = WAL").fetchone(),
                db_path=self.index_db,
            )
            conn.executescript(_NOTES_SCHEMA_SQL)

            def _init_meta(c: sqlite3.Connection) -> None:
                c.execute(f"PRAGMA application_id = {_INDEX_APPLICATION_ID}")
                c.execute(f"PRAGMA user_version = {_INDEX_SCHEMA_VERSION}")
                c.execute(
                    "INSERT INTO index_meta (key, value) VALUES ('embedding_model_key', '')"
                )

            _run_write_tx(conn, self.index_db, _init_meta)
        except Exception:
            conn.close()
            _remove_sqlite_files(self.index_db)
            raise
        return conn

    def _open_existing_index(self) -> sqlite3.Connection | None:
        """尝试打开已有笔记索引库；缺失/损坏/版本不符返回 None，锁忙直接抛异常"""
        if not self.index_db.is_file():
            return None
        try:
            conn = sqlite3.connect(
                self.index_db,
                timeout=_DB_BUSY_TIMEOUT_MS / 1000.0,
                isolation_level=None,
            )
        except sqlite3.DatabaseError:
            return None
        try:
            conn.execute(f"PRAGMA busy_timeout = {_DB_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute(f"PRAGMA journal_size_limit = {_JOURNAL_SIZE_LIMIT_BYTES}")
            app_id = int(
                _run_with_busy_retry(
                    lambda: conn.execute("PRAGMA application_id").fetchone()[0],
                    db_path=self.index_db,
                )
            )
            if app_id not in (0, _INDEX_APPLICATION_ID):
                conn.close()
                raise ValueError(
                    f"Refusing to overwrite {self.index_db}: unexpected SQLite "
                    f"application_id 0x{app_id:08X}."
                )
            version = int(
                _run_with_busy_retry(
                    lambda: conn.execute("PRAGMA user_version").fetchone()[0],
                    db_path=self.index_db,
                )
            )
            if app_id != _INDEX_APPLICATION_ID or version != _INDEX_SCHEMA_VERSION:
                conn.close()
                return None
            _run_with_busy_retry(
                lambda: (
                    conn.execute("SELECT key, value FROM index_meta LIMIT 1").fetchall(),
                    conn.execute("SELECT file_path FROM note_files LIMIT 1").fetchall(),
                    conn.execute("SELECT id FROM note_chunks LIMIT 1").fetchall(),
                    conn.execute("SELECT rowid FROM note_chunks_fts LIMIT 1").fetchall(),
                    conn.execute("SELECT chunk_id FROM note_chunk_vectors LIMIT 1").fetchall(),
                ),
                db_path=self.index_db,
            )
            return conn
        except SessionStorageBusyError:
            conn.close()
            raise
        except sqlite3.DatabaseError:
            conn.close()
            return None
        except BaseException:
            conn.close()
            raise

    def _delete_file_rows(self, conn: sqlite3.Connection, file_path: str) -> None:
        """在事务内删除指定笔记文件的旧分块、FTS 行与旧向量"""
        chunk_ids = [
            int(row[0])
            for row in conn.execute(
                "SELECT id FROM note_chunks WHERE file_path = ?",
                (file_path,),
            ).fetchall()
        ]
        for cid in chunk_ids:
            conn.execute("DELETE FROM note_chunks_fts WHERE rowid = ?", (cid,))
            conn.execute("DELETE FROM note_chunk_vectors WHERE chunk_id = ?", (cid,))
        conn.execute("DELETE FROM note_chunks WHERE file_path = ?", (file_path,))
        conn.execute("DELETE FROM note_files WHERE file_path = ?", (file_path,))

    def _insert_file_chunks(
        self,
        conn: sqlite3.Connection,
        *,
        file_path: str,
        root_dir: str,
        mtime_ns: int,
        size: int,
        sha256: str,
        updated_at: str,
        chunks: Sequence[NoteChunkDraft],
    ) -> None:
        """在事务内写入单篇笔记的文件元信息、分块表与 FTS5 倒排索引"""
        conn.execute(
            """
            INSERT OR REPLACE INTO note_files (
                file_path, root_dir, mtime_ns, size, sha256, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (file_path, root_dir, mtime_ns, size, sha256, updated_at),
        )
        for chunk in chunks:
            context_text = build_chunk_context_text(file_path, chunk.heading, chunk.content)
            content_hash = _sha256_text(context_text)
            cur = conn.execute(
                """
                INSERT INTO note_chunks (
                    file_path, root_dir, heading, start_line, end_line,
                    content, content_hash, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    file_path,
                    root_dir,
                    chunk.heading,
                    chunk.start_line,
                    chunk.end_line,
                    chunk.content,
                    content_hash,
                    updated_at,
                ),
            )
            chunk_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO note_chunks_fts (rowid, indexed_text) VALUES (?, ?)",
                (chunk_id, prepare_fts_text(context_text)),
            )

    def _sync_fts_locked(self, *, clear_existing: bool) -> tuple[int, int, int, int, int]:
        """持锁执行 FTS5 增量同步或重建，返回扫描、更新、删除及总文件与分块计数"""
        dirs = self.note_dirs()
        discovered = _discover_note_files(dirs)

        conn = self._open_existing_index()
        created_fresh = False
        if conn is None:
            conn = self._create_fresh_index()
            created_fresh = True

        with closing(conn) as idx_conn:
            existing_files: dict[str, tuple[str, int, int, str]] = {}
            if not clear_existing and not created_fresh:
                rows = _run_with_busy_retry(
                    lambda: idx_conn.execute(
                        "SELECT file_path, root_dir, mtime_ns, size, sha256 FROM note_files"
                    ).fetchall(),
                    db_path=self.index_db,
                )
                for fp, rd, mtime_ns, sz, digest in rows:
                    existing_files[str(fp)] = (str(rd), int(mtime_ns), int(sz), str(digest))

            current_paths: set[str] = set()
            to_upsert: list[tuple[str, str, int, int, str, str, list[NoteChunkDraft]]] = []
            to_touch: list[tuple[str, str, int, int, str]] = []

            for fpath, root_dir, mtime_ns, size in discovered:
                fp_str = str(fpath)
                rd_str = str(root_dir)
                current_paths.add(fp_str)
                prev = existing_files.get(fp_str)
                if (
                    prev is not None
                    and prev[0] == rd_str
                    and prev[1] == mtime_ns
                    and prev[2] == size
                ):
                    continue
                text = _read_utf8_note(fpath)
                if text is None:
                    current_paths.discard(fp_str)
                    continue
                digest = _sha256_text(text)
                updated_at = _iso_from_mtime_ns(mtime_ns)
                if prev is not None and prev[3] == digest:
                    to_touch.append((fp_str, rd_str, mtime_ns, size, updated_at))
                    continue
                chunks = chunk_note_text(text)
                if not chunks:
                    current_paths.discard(fp_str)
                    continue
                to_upsert.append((fp_str, rd_str, mtime_ns, size, digest, updated_at, chunks))

            removed_paths = (
                []
                if (clear_existing or created_fresh)
                else [fp for fp in existing_files if fp not in current_paths]
            )

            def _apply(c: sqlite3.Connection) -> None:
                if clear_existing and not created_fresh:
                    c.execute("DELETE FROM note_chunk_vectors")
                    c.execute("DELETE FROM note_chunks_fts")
                    c.execute("DELETE FROM note_chunks")
                    c.execute("DELETE FROM note_files")
                    c.execute(
                        "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, '')",
                        ("embedding_model_key",),
                    )
                for fp in removed_paths:
                    self._delete_file_rows(c, fp)
                for fp, rd, mtime_ns, sz, updated_at in to_touch:
                    c.execute(
                        """
                        UPDATE note_files
                        SET root_dir = ?, mtime_ns = ?, size = ?, updated_at = ?
                        WHERE file_path = ?
                        """,
                        (rd, mtime_ns, sz, updated_at, fp),
                    )
                    c.execute(
                        "UPDATE note_chunks SET root_dir = ?, updated_at = ? WHERE file_path = ?",
                        (rd, updated_at, fp),
                    )
                for fp, rd, mtime_ns, sz, digest, updated_at, chunks in to_upsert:
                    if not clear_existing and not created_fresh and fp in existing_files:
                        self._delete_file_rows(c, fp)
                    self._insert_file_chunks(
                        c,
                        file_path=fp,
                        root_dir=rd,
                        mtime_ns=mtime_ns,
                        size=sz,
                        sha256=digest,
                        updated_at=updated_at,
                        chunks=chunks,
                    )

            if clear_existing or created_fresh or removed_paths or to_touch or to_upsert:
                _run_write_tx(idx_conn, self.index_db, _apply)

            total_files = int(
                _run_with_busy_retry(
                    lambda: idx_conn.execute("SELECT COUNT(*) FROM note_files").fetchone()[0],
                    db_path=self.index_db,
                )
            )
            total_chunks = int(
                _run_with_busy_retry(
                    lambda: idx_conn.execute("SELECT COUNT(*) FROM note_chunks").fetchone()[0],
                    db_path=self.index_db,
                )
            )
            return len(discovered), len(to_upsert), len(removed_paths), total_files, total_chunks

    def sync_fts(self) -> NoteSyncStats:
        """仅同步本地 FTS5 笔记索引（增量扫描、清理删改文件）"""
        started = time.monotonic()
        lock = self._index_lock()
        lock.acquire(timeout=_INDEX_LOCK_TIMEOUT_S)
        try:
            scanned, updated, removed, total_files, total_chunks = self._sync_fts_locked(
                clear_existing=False
            )
        finally:
            lock.release()
        embedded_total = self._count_embedded_chunks()
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        return NoteSyncStats(
            files_scanned=scanned,
            files_updated=updated,
            files_removed=removed,
            total_files=total_files,
            total_chunks=total_chunks,
            embedded_added=0,
            embedded_total=embedded_total,
            pending_embed=max(0, total_chunks - embedded_total),
            rebuilt=False,
            duration_ms=duration_ms,
        )

    def _count_embedded_chunks(self, model_key: str | None = None) -> int:
        """只读统计已有向量条数"""
        if not self.index_db.is_file():
            return 0
        with closing(_connect_index_readonly(self.index_db)) as conn:
            if model_key:
                row = _run_with_busy_retry(
                    lambda: conn.execute(
                        "SELECT COUNT(*) FROM note_chunk_vectors WHERE model_key = ?",
                        (model_key,),
                    ).fetchone(),
                    db_path=self.index_db,
                )
            else:
                row = _run_with_busy_retry(
                    lambda: conn.execute("SELECT COUNT(*) FROM note_chunk_vectors").fetchone(),
                    db_path=self.index_db,
                )
            return int(row[0]) if row else 0

    def _ensure_embedding_model_key(self, model_key: str) -> None:
        """校验向量模型指纹；若切换模型则清空旧向量并更新指纹，不动 FTS5"""
        lock = self._index_lock()
        lock.acquire(timeout=_INDEX_LOCK_TIMEOUT_S)
        try:
            conn = self._open_existing_index()
            if conn is None:
                return
            with closing(conn) as idx_conn:
                row = _run_with_busy_retry(
                    lambda: idx_conn.execute(
                        "SELECT value FROM index_meta WHERE key = 'embedding_model_key'"
                    ).fetchone(),
                    db_path=self.index_db,
                )
                prev_key = str(row[0]) if row else ""
                if prev_key == model_key:
                    return

                def _reset_vectors(c: sqlite3.Connection) -> None:
                    c.execute("DELETE FROM note_chunk_vectors")
                    c.execute(
                        "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                        ("embedding_model_key", model_key),
                    )

                _run_write_tx(idx_conn, self.index_db, _reset_vectors)
        finally:
            lock.release()

    def _fetch_unembedded_chunks(
        self,
        model_key: str,
        *,
        max_chunks: int | None,
    ) -> tuple[list[tuple[int, str, str, str, str]], int]:
        """只读查询缺失向量的分块（优先最新块），返回 (待计算列表, 剩余总待算条数)"""
        if not self.index_db.is_file():
            return [], 0
        with closing(_connect_index_readonly(self.index_db)) as conn:
            total_pending = int(
                _run_with_busy_retry(
                    lambda: conn.execute(
                        """
                        SELECT COUNT(*)
                        FROM note_chunks AS c
                        LEFT JOIN note_chunk_vectors AS v
                          ON v.chunk_id = c.id AND v.model_key = ?
                        WHERE v.chunk_id IS NULL
                        """,
                        (model_key,),
                    ).fetchone()[0],
                    db_path=self.index_db,
                )
            )
            if total_pending == 0 or (max_chunks is not None and max_chunks <= 0):
                return [], total_pending
            sql = """
                SELECT c.id, c.file_path, c.heading, c.content, c.content_hash
                FROM note_chunks AS c
                LEFT JOIN note_chunk_vectors AS v
                  ON v.chunk_id = c.id AND v.model_key = ?
                WHERE v.chunk_id IS NULL
                ORDER BY c.id DESC
            """
            params: list[Any] = [model_key]
            if max_chunks is not None:
                sql += " LIMIT ?"
                params.append(max_chunks)
            rows = _run_with_busy_retry(
                lambda: conn.execute(sql, params).fetchall(),
                db_path=self.index_db,
            )
            items = [(int(r[0]), str(r[1]), str(r[2]), str(r[3]), str(r[4])) for r in rows]
            return items, total_pending

    def _store_vectors_locked(
        self,
        model_key: str,
        entries: Sequence[tuple[int, str, Sequence[float]]],
    ) -> int:
        """持短锁将一批向量写入 note_chunk_vectors，仅写入内容哈希仍匹配的分块"""
        if not entries:
            return 0
        lock = self._index_lock()
        lock.acquire(timeout=_INDEX_LOCK_TIMEOUT_S)
        try:
            conn = self._open_existing_index()
            if conn is None:
                return 0
            with closing(conn) as idx_conn:
                written = 0

                def _write(c: sqlite3.Connection) -> None:
                    nonlocal written
                    for chunk_id, expected_hash, vec in entries:
                        row = c.execute(
                            "SELECT content_hash FROM note_chunks WHERE id = ?",
                            (chunk_id,),
                        ).fetchone()
                        if row is None or str(row[0]) != expected_hash:
                            continue
                        c.execute(
                            """
                            INSERT OR REPLACE INTO note_chunk_vectors (
                                chunk_id, model_key, dims, vector
                            )
                            VALUES (?, ?, ?, ?)
                            """,
                            (chunk_id, model_key, len(vec), encode_vector(vec)),
                        )
                        written += 1

                _run_write_tx(idx_conn, self.index_db, _write)
                return written
        finally:
            lock.release()

    async def sync_vectors(
        self,
        embedder: EmbeddingAdapter,
        *,
        max_chunks: int | None = None,
    ) -> tuple[int, int]:
        """增量补算缺失分块的向量（网络请求期间不持文件锁），返回 (新增条数, 仍待补算条数)"""
        model_key = embedder.model_key
        await asyncio.to_thread(self._ensure_embedding_model_key, model_key)
        pending, total_pending = await asyncio.to_thread(
            self._fetch_unembedded_chunks,
            model_key,
            max_chunks=max_chunks,
        )
        if not pending:
            return 0, total_pending

        batch_size = max(1, self.config.retrieval.embedding.batch_size)
        written_total = 0
        for start in range(0, len(pending), batch_size):
            batch = pending[start : start + batch_size]
            texts = [
                build_chunk_context_text(fp, heading, content)
                for _, fp, heading, content, _ in batch
            ]
            vectors = await embedder.embed(texts)
            if len(vectors) != len(batch):
                raise RuntimeError(
                    f"Embedding adapter returned {len(vectors)} vectors for {len(batch)} chunks."
                )
            to_save = [
                (chunk_id, content_hash, vec)
                for (chunk_id, _, _, _, content_hash), vec in zip(batch, vectors, strict=True)
            ]
            written_total += await asyncio.to_thread(self._store_vectors_locked, model_key, to_save)

        remaining = max(0, total_pending - len(pending))
        return written_total, remaining

    async def rebuild(self, *, embedder: EmbeddingAdapter | None = None) -> NoteSyncStats:
        """从原始笔记文件全量重建索引；传入 embedder 时同步全量计算全部向量"""
        started = time.monotonic()

        def _do_fts_rebuild() -> tuple[int, int, int, int, int]:
            lock = self._index_lock()
            lock.acquire(timeout=_INDEX_LOCK_TIMEOUT_S)
            try:
                return self._sync_fts_locked(clear_existing=True)
            finally:
                lock.release()

        scanned, updated, removed, total_files, total_chunks = await asyncio.to_thread(
            _do_fts_rebuild
        )
        embedded_added = 0
        pending_embed = total_chunks
        if embedder is not None:
            embedded_added, pending_embed = await self.sync_vectors(embedder, max_chunks=None)
            embedded_total = await asyncio.to_thread(
                self._count_embedded_chunks, embedder.model_key
            )
        else:
            embedded_total = 0
            pending_embed = total_chunks

        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        return NoteSyncStats(
            files_scanned=scanned,
            files_updated=updated,
            files_removed=removed,
            total_files=total_files,
            total_chunks=total_chunks,
            embedded_added=embedded_added,
            embedded_total=embedded_total,
            pending_embed=pending_embed,
            rebuilt=True,
            duration_ms=duration_ms,
        )

    def status(self) -> NotesIndexStatus:
        """纯只读查看当前笔记索引库的覆盖情况与配置状态"""
        dirs = tuple(str(p) for p in self.note_dirs())
        emb_enabled = self.config.retrieval.embedding.enabled
        rr_enabled = self.config.retrieval.rerank.enabled
        if not self.index_db.is_file():
            return NotesIndexStatus(
                index_db=self.index_db,
                exists=False,
                note_dirs=dirs,
                total_files=0,
                total_chunks=0,
                embedded_chunks=0,
                embedding_model_key="",
                embedding_enabled=emb_enabled,
                rerank_enabled=rr_enabled,
            )
        with closing(_connect_index_readonly(self.index_db)) as conn:
            total_files = int(
                _run_with_busy_retry(
                    lambda: conn.execute("SELECT COUNT(*) FROM note_files").fetchone()[0],
                    db_path=self.index_db,
                )
            )
            total_chunks = int(
                _run_with_busy_retry(
                    lambda: conn.execute("SELECT COUNT(*) FROM note_chunks").fetchone()[0],
                    db_path=self.index_db,
                )
            )
            embedded_chunks = int(
                _run_with_busy_retry(
                    lambda: conn.execute("SELECT COUNT(*) FROM note_chunk_vectors").fetchone()[0],
                    db_path=self.index_db,
                )
            )
            row = _run_with_busy_retry(
                lambda: conn.execute(
                    "SELECT value FROM index_meta WHERE key = 'embedding_model_key'"
                ).fetchone(),
                db_path=self.index_db,
            )
            model_key = str(row[0]) if row else ""
        return NotesIndexStatus(
            index_db=self.index_db,
            exists=True,
            note_dirs=dirs,
            total_files=total_files,
            total_chunks=total_chunks,
            embedded_chunks=embedded_chunks,
            embedding_model_key=model_key,
            embedding_enabled=emb_enabled,
            rerank_enabled=rr_enabled,
        )

    def _search_fts_chunks(
        self,
        idx_conn: sqlite3.Connection,
        *,
        query: str,
        path_prefix: str | None,
        require_terms: bool = False,
    ) -> tuple[list[tuple[int, float]], list[str], bool]:
        """阶段 1A：FTS5 BM25 稀疏召回（SQL 预过滤路径），多词 AND 0 命中时自动 OR 放宽一次"""
        fts_and, phrases, highlight_terms = build_fts_query(query, mode="and")
        if not fts_and:
            if require_terms:
                raise ValueError(
                    "Query must contain at least one letter, number, or CJK character."
                )
            return [], [], False

        path_clause, path_params = _build_path_filter_sql(path_prefix)
        where_extra = f" AND {path_clause}" if path_clause else ""

        def _query_expr(expr: str) -> list[tuple[int, float]]:
            params: list[Any] = [expr, *path_params, _CHANNEL_CANDIDATE_LIMIT]
            rows = idx_conn.execute(
                f"""
                SELECT c.id, bm25(note_chunks_fts) AS raw_rank
                FROM note_chunks_fts AS f
                JOIN note_chunks AS c ON c.id = f.rowid
                WHERE note_chunks_fts MATCH ?{where_extra}
                ORDER BY raw_rank ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [(int(cid), abs(float(raw_rank))) for cid, raw_rank in rows]

        and_hits = _query_expr(fts_and)
        if and_hits or len(phrases) <= 1:
            return and_hits, highlight_terms, False

        fts_or, _, _ = build_fts_query(query, mode="or")
        or_hits = _query_expr(fts_or)
        return or_hits, highlight_terms, bool(or_hits)

    def _search_vector_chunks(
        self,
        idx_conn: sqlite3.Connection,
        *,
        query_vec: array[float],
        model_key: str,
        path_prefix: str | None,
        min_score: float,
    ) -> list[tuple[int, float]]:
        """阶段 1B：基于 SQL 路径预过滤与 math.sumprod 余弦相似度的向量召回"""
        path_clause, path_params = _build_path_filter_sql(path_prefix)
        where_extra = f" AND {path_clause}" if path_clause else ""
        params: list[Any] = [model_key, *path_params]
        rows = idx_conn.execute(
            f"""
            SELECT c.id, v.dims, v.vector
            FROM note_chunk_vectors AS v
            JOIN note_chunks AS c ON c.id = v.chunk_id
            WHERE v.model_key = ?{where_extra}
            """,
            params,
        ).fetchall()
        q_dims = len(query_vec)
        scored: list[tuple[int, float]] = []
        for cid, dims, blob in rows:
            if int(dims) != q_dims:
                continue
            sim = dot_product(query_vec, decode_vector(blob))
            if sim >= min_score:
                scored.append((int(cid), sim))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored[:_CHANNEL_CANDIDATE_LIMIT]

    def _load_chunks_by_ids(
        self,
        idx_conn: sqlite3.Connection,
        chunk_ids: Sequence[int],
    ) -> dict[int, tuple[str, str, str, int, int, str, str]]:
        """按分块 ID 批量加载元信息与正文"""
        if not chunk_ids:
            return {}
        placeholders = ",".join("?" for _ in chunk_ids)
        rows = idx_conn.execute(
            f"""
            SELECT id, file_path, root_dir, heading, start_line, end_line, content, updated_at
            FROM note_chunks
            WHERE id IN ({placeholders})
            """,
            list(chunk_ids),
        ).fetchall()
        return {
            int(r[0]): (str(r[1]), str(r[2]), str(r[3]), int(r[4]), int(r[5]), str(r[6]), str(r[7]))
            for r in rows
        }

    async def search(
        self,
        query: str,
        *,
        limit: int = DEFAULT_SEARCH_LIMIT,
        path_prefix: str | None = None,
        mode: RetrievalMode = "auto",
        embedder: EmbeddingAdapter | None = None,
        reranker: RerankAdapter | None = None,
        sync: bool = True,
        allow_lazy_embed: bool = True,
    ) -> NotesSearchResponse:
        """执行三阶段笔记混合检索（Sparse + Dense → RRF → 可选 API Rerank）并按文件去重聚合"""
        cleaned_query = query.strip()
        if not cleaned_query:
            raise ValueError("Query must not be empty.")
        clamped_limit = max(1, min(limit, MAX_SEARCH_LIMIT))
        ret_cfg = self.config.retrieval

        if mode == "auto":
            use_fts = True
            use_vector = embedder is not None
            use_rerank = reranker is not None
            effective_mode = (
                "hybrid+rerank"
                if (use_vector and use_rerank)
                else ("hybrid" if use_vector else ("fts+rerank" if use_rerank else "fts"))
            )
        elif mode == "fts":
            use_fts, use_vector, use_rerank = True, False, False
            effective_mode = "fts"
        elif mode == "vector":
            if embedder is None:
                raise RuntimeError("Vector mode requested but embedding is not configured/enabled.")
            use_fts, use_vector, use_rerank = False, True, False
            effective_mode = "vector"
        elif mode == "hybrid":
            if embedder is None:
                raise RuntimeError("Hybrid mode requested but embedding is not configured/enabled.")
            use_fts, use_vector, use_rerank = True, True, False
            effective_mode = "hybrid"
        elif mode == "hybrid+rerank":
            if embedder is None:
                raise RuntimeError(
                    "Hybrid+rerank mode requested but embedding is not configured/enabled."
                )
            if reranker is None:
                raise RuntimeError(
                    "Hybrid+rerank mode requested but rerank is not configured/enabled."
                )
            use_fts, use_vector, use_rerank = True, True, True
            effective_mode = "hybrid+rerank"
        else:
            raise ValueError(f"Unsupported retrieval mode: {mode}")

        if sync:
            await asyncio.to_thread(self.sync_fts)

        if not self.index_db.is_file():
            return NotesSearchResponse(hits=(), mode_used=effective_mode)

        pending_embed = 0
        query_vec: array[float] | None = None
        if use_vector:
            assert embedder is not None
            if sync and allow_lazy_embed:
                _, pending_embed = await self.sync_vectors(
                    embedder,
                    max_chunks=ret_cfg.lazy_embed_limit,
                )
            embedded_query = await embedder.embed([cleaned_query])
            if not embedded_query:
                raise RuntimeError("Embedding adapter returned empty query vector.")
            query_vec = array("f", embedded_query[0])

        def _stage1_and_2() -> tuple[
            list[tuple[int, float, MatchKind]],
            dict[int, tuple[str, str, str, int, int, str, str]],
            list[str],
            bool,
        ]:
            with closing(_connect_index_readonly(self.index_db)) as conn:
                fts_hits: list[tuple[int, float]] = []
                highlight_terms: list[str] = []
                relaxed_or = False
                if use_fts:
                    fts_hits, highlight_terms, relaxed_or = _run_with_busy_retry(
                        lambda: self._search_fts_chunks(
                            conn,
                            query=cleaned_query,
                            path_prefix=path_prefix,
                            require_terms=not use_vector,
                        ),
                        db_path=self.index_db,
                    )
                else:
                    _, _, highlight_terms = build_fts_query(cleaned_query, mode="and")

                vec_hits: list[tuple[int, float]] = []
                if use_vector and query_vec is not None and embedder is not None:
                    vec_hits = _run_with_busy_retry(
                        lambda: self._search_vector_chunks(
                            conn,
                            query_vec=query_vec,
                            model_key=embedder.model_key,
                            path_prefix=path_prefix,
                            min_score=ret_cfg.min_vector_score,
                        ),
                        db_path=self.index_db,
                    )

                fused = _fuse_candidates(
                    fts_hits=fts_hits,
                    vec_hits=vec_hits,
                    use_fts=use_fts,
                    use_vector=use_vector,
                    fts_weight=ret_cfg.fts_weight,
                    vector_weight=ret_cfg.vector_weight,
                    rrf_k=ret_cfg.rrf_k,
                    top_n=max(ret_cfg.rerank.top_n, clamped_limit * MAX_SNIPPETS_PER_FILE * 2),
                )
                chunk_map = _run_with_busy_retry(
                    lambda: self._load_chunks_by_ids(conn, [cid for cid, _, _ in fused]),
                    db_path=self.index_db,
                )
                return fused, chunk_map, highlight_terms, relaxed_or

        fused, chunk_map, highlight_terms, relaxed_or = await asyncio.to_thread(_stage1_and_2)
        if not fused:
            return NotesSearchResponse(
                hits=(),
                mode_used=effective_mode,
                relaxed_or=relaxed_or,
                pending_embed=pending_embed,
            )

        # 阶段 3：可选 API Rerank 精排，与阶段 2 RRF 排名加权融合
        ranked = fused
        did_rerank = False
        if use_rerank and reranker is not None:
            top_k_rr = min(len(fused), ret_cfg.rerank.top_n)
            rr_candidates = fused[:top_k_rr]
            rr_docs = [
                build_chunk_context_text(chunk_map[cid][0], chunk_map[cid][2], chunk_map[cid][5])
                for cid, _, _ in rr_candidates
                if cid in chunk_map
            ]
            valid_candidates = [item for item in rr_candidates if item[0] in chunk_map]
            if rr_docs:
                rr_items = await reranker.rerank(cleaned_query, rr_docs, top_n=len(rr_docs))
                rerank_pos = {item.index: rank for rank, item in enumerate(rr_items, start=1)}
                w_rr = ret_cfg.rerank.blend_weight
                w_base = 1.0 - w_rr
                k_val = ret_cfg.rrf_k
                blended: list[tuple[int, float, MatchKind]] = []
                for base_rank, (cid, _, mkind) in enumerate(valid_candidates, start=1):
                    rr_rank = rerank_pos.get(base_rank - 1)
                    score = w_base / (k_val + base_rank)
                    if rr_rank is not None:
                        score += w_rr / (k_val + rr_rank)
                    blended.append((cid, score, mkind))
                blended.sort(key=lambda item: (-item[1], item[0]))
                ranked = blended
                did_rerank = True

        # 按笔记文件去重聚合，每篇最多保留 MAX_SNIPPETS_PER_FILE 个高分片段
        grouped: dict[str, dict[str, Any]] = {}
        for cid, score, mkind in ranked:
            info = chunk_map.get(cid)
            if info is None:
                continue
            file_path, root_dir, heading, start_line, end_line, content, updated_at = info
            entry = grouped.get(file_path)
            if entry is None:
                entry = {
                    "file_path": file_path,
                    "root_dir": root_dir,
                    "updated_at": updated_at,
                    "best_score": score,
                    "match_kinds": set(),
                    "snippets": [],
                }
                grouped[file_path] = entry
            entry["match_kinds"].add(mkind)
            if score > entry["best_score"]:
                entry["best_score"] = score
            if len(entry["snippets"]) < MAX_SNIPPETS_PER_FILE:
                entry["snippets"].append(
                    NoteSnippet(
                        chunk_id=cid,
                        heading=heading,
                        start_line=start_line,
                        end_line=end_line,
                        snippet=make_snippet(content, highlight_terms, max_chars=MAX_SNIPPET_CHARS),
                        score=score,
                        match_kind=mkind,
                    )
                )

        ordered = sorted(
            grouped.values(),
            key=lambda item: (-item["best_score"], item["file_path"]),
        )[:clamped_limit]

        hits: list[NoteSearchHit] = []
        for item in ordered:
            kinds: set[MatchKind] = item["match_kinds"]
            if "hybrid" in kinds or ("keyword" in kinds and "semantic" in kinds):
                agg_kind: MatchKind = "hybrid"
            elif "semantic" in kinds:
                agg_kind = "semantic"
            else:
                agg_kind = "keyword"
            hits.append(
                NoteSearchHit(
                    file_path=item["file_path"],
                    root_dir=item["root_dir"],
                    updated_at=item["updated_at"],
                    score=item["best_score"],
                    match_kind=agg_kind,
                    reranked=did_rerank,
                    snippets=tuple(item["snippets"]),
                )
            )

        return NotesSearchResponse(
            hits=tuple(hits),
            mode_used=effective_mode,
            relaxed_or=relaxed_or,
            pending_embed=pending_embed,
        )


def _fuse_candidates(
    *,
    fts_hits: Sequence[tuple[int, float]],
    vec_hits: Sequence[tuple[int, float]],
    use_fts: bool,
    use_vector: bool,
    fts_weight: float,
    vector_weight: float,
    rrf_k: int,
    top_n: int,
) -> list[tuple[int, float, MatchKind]]:
    """合并双路召回候选：单路保持原始排序，双路采用加权 RRF 融合"""
    if use_fts and not use_vector:
        return [(cid, score, "keyword") for cid, score in fts_hits[:top_n]]
    if use_vector and not use_fts:
        return [(cid, score, "semantic") for cid, score in vec_hits[:top_n]]

    fts_rank = {cid: rank for rank, (cid, _) in enumerate(fts_hits, start=1)}
    vec_rank = {cid: rank for rank, (cid, _) in enumerate(vec_hits, start=1)}
    all_ids = set(fts_rank) | set(vec_rank)

    fused: list[tuple[int, float, MatchKind]] = []
    for cid in all_ids:
        rf = fts_rank.get(cid)
        rv = vec_rank.get(cid)
        score = 0.0
        if rf is not None:
            score += fts_weight / (rrf_k + rf)
        if rv is not None:
            score += vector_weight / (rrf_k + rv)
        if rf is not None and rv is not None:
            kind: MatchKind = "hybrid"
        elif rv is not None:
            kind = "semantic"
        else:
            kind = "keyword"
        fused.append((cid, score, kind))

    fused.sort(key=lambda item: (-item[1], item[0]))
    return fused[:top_n]


def build_embedding_adapter(config: Config) -> OpenAICompatEmbeddingAdapter | None:
    """按配置构造 L0 向量适配器；未启用时返回 None，启用但缺配置/密钥直接抛错"""
    emb = config.retrieval.embedding
    if not emb.enabled:
        return None
    base_url, model, api_key = config.resolve_embedding_endpoint()
    return OpenAICompatEmbeddingAdapter(
        base_url=base_url,
        model=model,
        api_key=api_key,
        dimensions=emb.dimensions,
        timeout_s=emb.timeout_s,
    )


def build_rerank_adapter(config: Config) -> OpenAICompatRerankAdapter | None:
    """按配置构造 L0 精排适配器；未启用时返回 None，启用但缺配置/密钥直接抛错"""
    rr = config.retrieval.rerank
    if not rr.enabled:
        return None
    base_url, model, api_key = config.resolve_rerank_endpoint()
    return OpenAICompatRerankAdapter(
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout_s=rr.timeout_s,
    )


def format_notes_search_response(response: NotesSearchResponse, query: str) -> str:
    """将笔记混合检索结果格式化为紧凑纯文本，引导模型按需用 read_file 精读"""
    if not response.hits:
        return (
            f"No matching notes found for query: {query!r} "
            f"(mode={response.mode_used})."
        )

    lines: list[str] = []
    if response.relaxed_or:
        lines.append("Note: No exact match for all terms; showing partial (OR) keyword matches.")
    lines.append(
        f"Found {len(response.hits)} matching note(s) for {query!r} "
        f"(mode={response.mode_used}):"
    )
    for idx, hit in enumerate(response.hits, start=1):
        badge = f"{hit.match_kind}+rerank" if hit.reranked else hit.match_kind
        lines.append(
            f"\n{idx}. Note {hit.file_path} ({badge}) "
            f"| updated {_format_short_time(hit.updated_at)}"
        )
        for snip in hit.snippets:
            heading_part = f" | {snip.heading}" if snip.heading else ""
            lines.append(
                f"   - [lines {snip.start_line}-{snip.end_line}{heading_part}] {snip.snippet}"
            )
    lines.append(
        "\nTip: Use read_file(path='...', offset=<start_line>, limit=80) to read the full section."
    )
    if response.pending_embed > 0:
        lines.append(
            f"Note: {response.pending_embed} note chunk(s) still awaiting vectors; "
            "run `oimate index rebuild` to finish full embedding."
        )
    return "\n".join(lines)


def _match_expected_target(file_path: str, expected_pattern: str) -> bool:
    """判断命中的笔记路径是否匹配评测集中的期望目标（支持精确路径、文件名或相对后缀）"""
    norm_file = Path(file_path).as_posix().lower()
    norm_exp = expected_pattern.strip().replace("\\", "/").lstrip("./").lower()
    if not norm_exp:
        return False
    if norm_file == norm_exp:
        return True
    if norm_file.endswith("/" + norm_exp):
        return True
    return Path(file_path).name.lower() == norm_exp


def compute_recall_at_k(
    retrieved_paths: Sequence[str],
    expected_targets: Sequence[str],
    k: int,
) -> float:
    """计算单条查询的 Recall@K（命中的不同期望目标数 / 期望目标总数）"""
    if not expected_targets:
        return 0.0
    top = retrieved_paths[:k]
    matched = sum(
        1 for exp in expected_targets if any(_match_expected_target(fp, exp) for fp in top)
    )
    return matched / len(expected_targets)


def compute_mrr(
    retrieved_paths: Sequence[str],
    expected_targets: Sequence[str],
    k: int,
) -> float:
    """计算单条查询的倒数排名 MRR@K（首个命中期望目标的排名倒数）"""
    for rank, fp in enumerate(retrieved_paths[:k], start=1):
        if any(_match_expected_target(fp, exp) for exp in expected_targets):
            return 1.0 / rank
    return 0.0


def compute_ndcg_at_k(
    retrieved_paths: Sequence[str],
    expected_targets: Sequence[str],
    k: int,
) -> float:
    """计算单条查询的二元相关性 nDCG@K，同一期望目标只计一次收益"""
    if not expected_targets:
        return 0.0
    seen_expected: set[int] = set()
    dcg = 0.0
    for rank, fp in enumerate(retrieved_paths[:k], start=1):
        hit_idx = next(
            (
                i
                for i, exp in enumerate(expected_targets)
                if i not in seen_expected and _match_expected_target(fp, exp)
            ),
            None,
        )
        if hit_idx is not None:
            seen_expected.add(hit_idx)
            dcg += 1.0 / math.log2(rank + 1)

    ideal_hits = min(k, len(expected_targets))
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_hits + 1))
    return (dcg / idcg) if idcg > 0 else 0.0


def load_eval_cases(path: Path) -> list[RetrievalEvalCase]:
    """从 JSON 数组或 JSONL 文件加载离线检索评测集（每项含 query 与 expected 列表）"""
    raw_text = path.read_text(encoding="utf-8")
    stripped = raw_text.strip()
    if not stripped:
        raise ValueError("Evaluation file must not be empty.")
    if path.suffix.lower() == ".jsonl" or (not stripped.startswith("[")):
        data: Any = [
            json.loads(line)
            for line in stripped.splitlines()
            if line.strip()
        ]
    else:
        data = json.loads(stripped)
    if not isinstance(data, list) or not data:
        raise ValueError("Evaluation file must be a non-empty JSON array of cases.")
    cases: list[RetrievalEvalCase] = []
    for idx, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Evaluation case #{idx} must be a JSON object.")
        query = item.get("query")
        expected = item.get("expected")
        if not isinstance(query, str) or not query.strip():
            raise ValueError(f"Evaluation case #{idx} requires a non-empty string 'query'.")
        if not isinstance(expected, list) or not expected or not all(
            isinstance(x, str) and x.strip() for x in expected
        ):
            raise ValueError(
                f"Evaluation case #{idx} requires a non-empty string list 'expected'."
            )
        raw_prefix = item.get("path_prefix")
        if raw_prefix is not None and not isinstance(raw_prefix, str):
            raise ValueError(f"Evaluation case #{idx} 'path_prefix' must be a string.")
        prefix_clean = (
            raw_prefix.strip() if isinstance(raw_prefix, str) and raw_prefix.strip() else None
        )
        cases.append(
            RetrievalEvalCase(
                query=query.strip(),
                expected=tuple(x.strip() for x in expected),
                path_prefix=prefix_clean,
            )
        )
    return cases


async def evaluate_notes_index(
    index: NotesHybridIndex,
    cases: Sequence[RetrievalEvalCase],
    *,
    modes: Sequence[RetrievalMode],
    k: int = 5,
    embedder: EmbeddingAdapter | None = None,
    reranker: RerankAdapter | None = None,
) -> list[ModeEvalSummary]:
    """在同一索引上对比多种检索模式，计算 Hit@K、Recall@K、MRR、nDCG@K 与平均耗时"""
    if not cases:
        raise ValueError("Evaluation cases must not be empty.")
    clamped_k = max(1, min(k, MAX_SEARCH_LIMIT))

    # 评测前一次性同步完 FTS 与向量，避免首次同步耗时污染各模式平均延迟
    await asyncio.to_thread(index.sync_fts)
    needs_vec = any(m in ("vector", "hybrid", "hybrid+rerank", "auto") for m in modes)
    if embedder is not None and needs_vec:
        await index.sync_vectors(embedder, max_chunks=None)

    summaries: list[ModeEvalSummary] = []
    for mode in modes:
        hits_count = 0
        recall_sum = 0.0
        mrr_sum = 0.0
        ndcg_sum = 0.0
        elapsed_ms_total = 0.0

        for case in cases:
            t0 = time.monotonic()
            resp = await index.search(
                case.query,
                limit=clamped_k,
                path_prefix=case.path_prefix,
                mode=mode,
                embedder=embedder if mode != "fts" else None,
                reranker=reranker if mode in ("hybrid+rerank", "auto") else None,
                sync=False,
                allow_lazy_embed=False,
            )
            elapsed_ms_total += (time.monotonic() - t0) * 1000.0
            retrieved = [hit.file_path for hit in resp.hits]
            rec = compute_recall_at_k(retrieved, case.expected, clamped_k)
            mrr = compute_mrr(retrieved, case.expected, clamped_k)
            ndcg = compute_ndcg_at_k(retrieved, case.expected, clamped_k)
            if mrr > 0.0:
                hits_count += 1
            recall_sum += rec
            mrr_sum += mrr
            ndcg_sum += ndcg

        n = len(cases)
        summaries.append(
            ModeEvalSummary(
                mode=mode,
                cases=n,
                k=clamped_k,
                hit_rate=hits_count / n,
                recall_at_k=recall_sum / n,
                mrr=mrr_sum / n,
                ndcg_at_k=ndcg_sum / n,
                avg_latency_ms=elapsed_ms_total / n,
            )
        )
    return summaries


class NotesSearchTool:
    """纯文本笔记混合检索工具（L2 实现 L1 Tool 协议，纯只读自动放行，不污染系统前缀）"""

    name: str = "notes_search"
    risk_level: RiskLevel = "read"
    description: str = (
        "Search local plain-text/Markdown notes in ~/.oimate/notes/ and configured note_dirs "
        "using SQLite FTS5 full-text search plus optional vector embeddings (RRF fusion) and "
        "optional API reranking. Returns matching file paths, exact line ranges, headings, and "
        "concise snippets; use read_file for full sections. "
        "For past conversation history, use session_search instead."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "Search query or keywords to look up in local Markdown/text notes "
                    "(e.g. 'prefix cache 策略' or '登录刷新')."
                ),
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_SEARCH_LIMIT,
                "description": (
                    f"Maximum number of matching note files to return "
                    f"(default {DEFAULT_SEARCH_LIMIT}, max {MAX_SEARCH_LIMIT})."
                ),
            },
            "path_prefix": {
                "type": "string",
                "description": (
                    "Optional directory prefix or filename substring to narrow note search scope."
                ),
            },
        },
        "required": ["query"],
    }

    def __init__(
        self,
        config: Config | None = None,
        *,
        embedder: EmbeddingAdapter | None = None,
        reranker: RerankAdapter | None = None,
    ) -> None:
        self._config = config or Config()
        self._index = NotesHybridIndex(self._config)
        self._embedder_override = embedder
        self._reranker_override = reranker

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del ctx
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            return ToolResult(
                content="Error: 'query' must be a non-empty string.",
                is_error=True,
                status="error",
            )
        raw_limit = arguments.get("limit")
        if raw_limit is not None and (
            isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1
        ):
            return ToolResult(
                content="Error: 'limit' must be a positive integer.",
                is_error=True,
                status="error",
            )
        raw_prefix = arguments.get("path_prefix")
        if raw_prefix is not None and not isinstance(raw_prefix, str):
            return ToolResult(
                content="Error: 'path_prefix' must be a string.",
                is_error=True,
                status="error",
            )
        path_prefix = (
            raw_prefix.strip() if isinstance(raw_prefix, str) and raw_prefix.strip() else None
        )

        try:
            embedder = (
                self._embedder_override
                if self._embedder_override is not None
                else build_embedding_adapter(self._config)
            )
            reranker = (
                self._reranker_override
                if self._reranker_override is not None
                else build_rerank_adapter(self._config)
            )
            response = await self._index.search(
                query.strip(),
                limit=raw_limit if raw_limit is not None else DEFAULT_SEARCH_LIMIT,
                path_prefix=path_prefix,
                embedder=embedder,
                reranker=reranker,
            )
        except (ValueError, RuntimeError, SessionStorageError, sqlite3.DatabaseError) as exc:
            return ToolResult(content=f"Error: {exc}", is_error=True, status="error")

        return ToolResult(content=format_notes_search_response(response, query.strip()))

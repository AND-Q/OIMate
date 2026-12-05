"""L2 跨会话全文检索：独立 SQLite FTS5 派生索引与 session_search 工具"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from oimate.session.lock import (
    FileLock,
    SessionStorageBusyError,
    SessionStorageError,
    lock_path_for_internal,
)
from oimate.session.store import (
    _DB_BUSY_TIMEOUT_MS,
    _DB_FILENAME,
    _JOURNAL_SIZE_LIMIT_BYTES,
    _run_with_busy_retry,
    _run_write_tx,
)
from oimate.tools.base import RiskLevel, ToolContext, ToolResult

# 派生索引文件名，与 sessions.db 同处 sessions 目录，随时可删除或重建
SEARCH_INDEX_FILENAME = "search_index.db"

# 派生索引同步与重建使用的跨进程文件锁等待上限（秒）
_INDEX_LOCK_TIMEOUT_S = 10.0

# SQLite application_id（ASCII "OIMS"），避免误操作或覆盖非 OIMate 搜索索引库
_INDEX_APPLICATION_ID = 0x4F494D53
_INDEX_SCHEMA_VERSION = 1

# 会话类型排序权重：定时任务会话降权，交互式会话保持满权重
INTERACTIVE_WEIGHT = 1.0
SCHEDULED_WEIGHT = 0.3

# 输出长度与分页上限
MAX_SNIPPET_CHARS = 240
MAX_PREVIEW_CHARS = 160
MAX_READ_MESSAGE_CHARS = 1_200
DEFAULT_SEARCH_LIMIT = 5
MAX_SEARCH_LIMIT = 10
DEFAULT_LIST_LIMIT = 10
MAX_LIST_LIMIT = 20
DEFAULT_READ_LIMIT = 10
MAX_READ_LIMIT = 20
MAX_SNIPPETS_PER_SESSION = 2
_FTS_CANDIDATE_LIMIT = 200

# 匹配单个 CJK 汉字用于分字插空，使 FTS5 unicode61 能精确检索 1~2 字及任意连续中文子串
_CJK_CHAR_RE = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])")
_SEARCHABLE_TOKEN_RE = re.compile(r"[0-9A-Za-z_\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_RAW_TERM_RE = re.compile(r"[0-9A-Za-z_.\-\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_INDEX_SCHEMA_SQL = """
CREATE TABLE index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE session_meta (
    session_id TEXT PRIMARY KEY,
    session_kind TEXT NOT NULL DEFAULT 'interactive',
    workspace TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    first_at TEXT NOT NULL DEFAULT '',
    last_at TEXT NOT NULL DEFAULT '',
    first_user_preview TEXT NOT NULL DEFAULT '',
    message_count INTEGER NOT NULL DEFAULT 0
);

CREATE VIRTUAL TABLE messages_fts USING fts5(
    indexed_text,
    session_id UNINDEXED,
    seq UNINDEXED,
    role UNINDEXED,
    created_at UNINDEXED,
    raw_content UNINDEXED,
    tokenize = 'unicode61'
);
"""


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


def _collapse_whitespace(text: str) -> str:
    """将多行与连续空白压缩为单空格，便于单行摘要和片段展示"""
    return " ".join(text.split())


def _truncate_text(text: str, max_chars: int) -> str:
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
    max_chars: int = MAX_SNIPPET_CHARS,
) -> str:
    """在原文中定位首个命中关键词并居中截取片段，标注匹配词且严格不超过上限"""
    compact = _collapse_whitespace(raw_text)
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
        return _truncate_text(compact, max_chars)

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
    return _truncate_text(f"{prefix}{segment}{suffix}", max_chars)


def _normalize_time_bound(raw: str, *, is_end: bool) -> str:
    """校验并规范化 ISO 日期或时间戳过滤边界（纯日期自动补齐当天起止时刻）"""
    value = raw.strip()
    if not value:
        raise ValueError("Time filter must be a non-empty ISO date or timestamp.")
    if _DATE_ONLY_RE.match(value):
        datetime.strptime(value, "%Y-%m-%d")
        return f"{value}T23:59:59.999Z" if is_end else f"{value}T00:00:00.000Z"
    parsed_input = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        datetime.fromisoformat(parsed_input)
    except ValueError as exc:
        raise ValueError(
            f"Invalid ISO date/timestamp '{raw}'. Expected YYYY-MM-DD or ISO-8601 timestamp."
        ) from exc
    return value


def _escape_like_prefix(prefix: str) -> str:
    """转义 SQL LIKE 通配符，供工作区路径前缀过滤使用"""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _format_short_time(iso_ts: str) -> str:
    """将 ISO UTC 时间戳格式化为紧凑的分钟级展示（YYYY-MM-DD HH:MMZ）"""
    if not iso_ts:
        return "unknown"
    return iso_ts[:16].replace("T", " ") + "Z"


def _connect_source_readonly(source_db: Path) -> sqlite3.Connection:
    """以纯只读模式打开 sessions.db，绝不创建文件也不争抢主库写锁"""
    uri = f"{source_db.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(
        uri,
        uri=True,
        timeout=_DB_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    conn.execute(f"PRAGMA busy_timeout = {_DB_BUSY_TIMEOUT_MS}")
    return conn


def _connect_index_readonly(index_db: Path) -> sqlite3.Connection:
    """以纯只读模式打开派生索引库，供并发查询无锁读取 WAL 快照"""
    uri = f"{index_db.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(
        uri,
        uri=True,
        timeout=_DB_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    conn.execute(f"PRAGMA busy_timeout = {_DB_BUSY_TIMEOUT_MS}")
    return conn


def _remove_sqlite_files(db_path: Path) -> None:
    """删除派生 SQLite 数据库文件及其附带的 WAL/SHM 临时文件"""
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        candidate.unlink(missing_ok=True)


@dataclass(frozen=True)
class IndexStats:
    """索引同步或重建后的统计信息"""

    sessions_indexed: int
    messages_indexed: int
    rebuilt: bool
    duration_ms: int


@dataclass(frozen=True)
class SearchSnippet:
    """单条命中的历史消息片段"""

    seq: int
    role: str
    created_at: str
    snippet: str
    score: float


@dataclass(frozen=True)
class SessionSearchHit:
    """按会话聚合后的检索命中项"""

    session_id: str
    session_kind: str
    workspace: str
    model: str
    first_at: str
    last_at: str
    message_count: int
    match_count: int
    score: float
    snippets: tuple[SearchSnippet, ...]


@dataclass(frozen=True)
class SearchResponse:
    """跨会话关键词检索结果，包含是否触发了 OR 放宽重试"""

    hits: tuple[SessionSearchHit, ...]
    relaxed_or: bool = False


@dataclass(frozen=True)
class IndexedSessionItem:
    """供无关键词浏览（action='list'）展示的会话摘要"""

    session_id: str
    session_kind: str
    workspace: str
    model: str
    first_at: str
    last_at: str
    message_count: int
    first_user_preview: str


@dataclass(frozen=True)
class SessionReadEntry:
    """按会话翻阅时的单条对话记录"""

    seq: int
    role: Literal["user", "assistant"]
    created_at: str
    content: str
    tool_names: tuple[str, ...] = ()
    truncated: bool = False
    original_chars: int = 0


@dataclass(frozen=True)
class SessionReadPage:
    """按会话分段或锚点翻阅返回的一页对话"""

    session_id: str
    session_kind: str
    workspace: str
    model: str
    first_at: str
    last_at: str
    total_messages: int
    start_index: int
    end_index: int
    entries: tuple[SessionReadEntry, ...]
    anchor_seq: int | None = None
    next_start_seq: int | None = None


class SessionSearchIndex:
    """管理独立派生全文索引库（search_index.db），只读扫描 sessions.db"""

    def __init__(self, sessions_dir: Path) -> None:
        self.sessions_dir = sessions_dir
        self.source_db = sessions_dir / _DB_FILENAME
        self.index_db = sessions_dir / SEARCH_INDEX_FILENAME

    def _index_lock(self) -> FileLock:
        """构造保护 search_index.db 同步与重建的跨进程文件锁"""
        return FileLock(
            lock_path_for_internal(self.sessions_dir, "search_index"),
            owner="search_index",
        )

    def _create_fresh_index(self) -> sqlite3.Connection:
        """在持有索引锁的前提下创建全新派生索引库，并写入 application_id 与 schema 版本"""
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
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
            conn.executescript(_INDEX_SCHEMA_SQL)

            def _init_meta(c: sqlite3.Connection) -> None:
                c.execute(f"PRAGMA application_id = {_INDEX_APPLICATION_ID}")
                c.execute(f"PRAGMA user_version = {_INDEX_SCHEMA_VERSION}")
                c.executemany(
                    "INSERT INTO index_meta (key, value) VALUES (?, ?)",
                    [
                        ("last_indexed_event_id", "0"),
                        ("source_first_id", ""),
                        ("source_first_created_at", ""),
                    ],
                )

            _run_write_tx(conn, self.index_db, _init_meta)
        except Exception:
            conn.close()
            _remove_sqlite_files(self.index_db)
            raise
        return conn

    def _open_existing_index(self) -> sqlite3.Connection | None:
        """尝试打开已有派生索引库；缺失/损坏/版本不符返回 None，锁忙抛出异常绝不误判为损坏"""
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
            # 校验核心表可正常读取，仅在非锁忙的数据库损坏时走自动重建
            _run_with_busy_retry(
                lambda: (
                    conn.execute("SELECT key, value FROM index_meta LIMIT 1").fetchall(),
                    conn.execute("SELECT session_id FROM session_meta LIMIT 1").fetchall(),
                    conn.execute("SELECT rowid FROM messages_fts LIMIT 1").fetchall(),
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

    def _read_meta(self, conn: sqlite3.Connection) -> dict[str, str]:
        return dict(
            _run_with_busy_retry(
                lambda: conn.execute("SELECT key, value FROM index_meta").fetchall(),
                db_path=self.index_db,
            )
        )

    def _read_source_bounds(self) -> tuple[int, str, int] | None:
        """只读获取 sessions.db 的首条事件 (min_id, created_at) 与最大事件 max_id"""
        if not self.source_db.is_file():
            return None
        with closing(_connect_source_readonly(self.source_db)) as src:
            row = _run_with_busy_retry(
                lambda: src.execute("SELECT MIN(id), MAX(id) FROM events").fetchone(),
                db_path=self.source_db,
            )
            if row is None or row[0] is None or row[1] is None:
                return None
            min_id, max_id = int(row[0]), int(row[1])
            first_row = _run_with_busy_retry(
                lambda: src.execute(
                    "SELECT created_at FROM events WHERE id = ?",
                    (min_id,),
                ).fetchone(),
                db_path=self.source_db,
            )
            first_created = str(first_row[0]) if first_row else ""
            return min_id, first_created, max_id

    def _apply_events(
        self,
        index_conn: sqlite3.Connection,
        rows: Sequence[tuple[int, str, int, str, str, str]],
        *,
        source_first_id: str,
        source_first_created_at: str,
        last_event_id: int,
        clear_existing: bool = False,
    ) -> None:
        """在单个显式 BEGIN IMMEDIATE 事务内增量写入或清空重填 session_meta 与 messages_fts"""

        def _write(conn: sqlite3.Connection) -> None:
            if clear_existing:
                conn.execute("DELETE FROM messages_fts")
                conn.execute("DELETE FROM session_meta")

            for event_id, session_id, seq, ev_type, created_at, payload in rows:
                try:
                    data = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if not isinstance(data, dict):
                    continue

                if ev_type == "session_start":
                    kind = str(data.get("session_kind") or "interactive")
                    workspace = str(data.get("workspace") or "")
                    model = str(data.get("model") or "")
                    start_at = str(data.get("created_at") or created_at)
                    conn.execute(
                        """
                        INSERT INTO session_meta (
                            session_id, session_kind, workspace, model,
                            first_at, last_at, first_user_preview, message_count
                        )
                        VALUES (?, ?, ?, ?, ?, ?, '', 0)
                        ON CONFLICT(session_id) DO UPDATE SET
                            session_kind = excluded.session_kind,
                            workspace = excluded.workspace,
                            model = excluded.model,
                            first_at = CASE
                                WHEN session_meta.first_at = ''
                                     OR excluded.first_at < session_meta.first_at
                                THEN excluded.first_at
                                ELSE session_meta.first_at
                            END,
                            last_at = CASE
                                WHEN excluded.last_at > session_meta.last_at
                                THEN excluded.last_at
                                ELSE session_meta.last_at
                            END
                        """,
                        (session_id, kind, workspace, model, start_at, start_at),
                    )
                    continue

                if ev_type not in ("user_message", "assistant_message"):
                    continue

                raw_content = data.get("content")
                if not isinstance(raw_content, str) or not raw_content.strip():
                    continue

                role = "user" if ev_type == "user_message" else "assistant"
                msg_at = str(data.get("created_at") or created_at)
                indexed_text = prepare_fts_text(raw_content)

                # 确保即使异常会话缺少 session_start 也有对应元信息行
                conn.execute(
                    """
                    INSERT OR IGNORE INTO session_meta (
                        session_id, session_kind, workspace, model,
                        first_at, last_at, first_user_preview, message_count
                    )
                    VALUES (?, 'interactive', '', '', ?, ?, '', 0)
                    """,
                    (session_id, msg_at, msg_at),
                )

                preview_candidate = (
                    _truncate_text(_collapse_whitespace(raw_content), MAX_PREVIEW_CHARS)
                    if role == "user"
                    else ""
                )
                conn.execute(
                    """
                    UPDATE session_meta
                    SET
                        first_at = CASE
                            WHEN first_at = '' OR ? < first_at THEN ?
                            ELSE first_at
                        END,
                        last_at = CASE
                            WHEN ? > last_at THEN ?
                            ELSE last_at
                        END,
                        first_user_preview = CASE
                            WHEN first_user_preview = '' AND ? != '' THEN ?
                            ELSE first_user_preview
                        END,
                        message_count = message_count + 1
                    WHERE session_id = ?
                    """,
                    (
                        msg_at,
                        msg_at,
                        msg_at,
                        msg_at,
                        preview_candidate,
                        preview_candidate,
                        session_id,
                    ),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO messages_fts (
                        rowid, indexed_text, session_id, seq, role, created_at, raw_content
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (event_id, indexed_text, session_id, seq, role, msg_at, raw_content),
                )

            conn.executemany(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                [
                    ("last_indexed_event_id", str(last_event_id)),
                    ("source_first_id", source_first_id),
                    ("source_first_created_at", source_first_created_at),
                ],
            )

        _run_write_tx(index_conn, self.index_db, _write)

    def _collect_stats(
        self,
        index_conn: sqlite3.Connection,
        *,
        rebuilt: bool,
        start_monotonic: float,
    ) -> IndexStats:
        sessions_count = int(
            _run_with_busy_retry(
                lambda: index_conn.execute("SELECT COUNT(*) FROM session_meta").fetchone()[0],
                db_path=self.index_db,
            )
        )
        messages_count = int(
            _run_with_busy_retry(
                lambda: index_conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0],
                db_path=self.index_db,
            )
        )
        duration_ms = max(0, int((time.monotonic() - start_monotonic) * 1000))
        return IndexStats(
            sessions_indexed=sessions_count,
            messages_indexed=messages_count,
            rebuilt=rebuilt,
            duration_ms=duration_ms,
        )

    def _rebuild_locked(self, started: float) -> IndexStats:
        """在持有 _search_index.lock 的前提下全量重建索引；有效库单事务原地覆写，不删文件"""
        existing = self._open_existing_index()
        bounds = self._read_source_bounds()
        rows: list[tuple[int, str, int, str, str, str]] = []
        source_first_id = ""
        source_first_created = ""
        last_event_id = 0
        if bounds is not None:
            min_id, first_created, max_id = bounds
            source_first_id = str(min_id)
            source_first_created = first_created
            last_event_id = max_id
            with closing(_connect_source_readonly(self.source_db)) as src:
                rows = _run_with_busy_retry(
                    lambda: src.execute(
                        """
                        SELECT id, session_id, sequence, type, created_at, payload
                        FROM events
                        WHERE type IN ('session_start', 'user_message', 'assistant_message')
                        ORDER BY id ASC
                        """
                    ).fetchall(),
                    db_path=self.source_db,
                )

        if existing is not None:
            with closing(existing) as idx_conn:
                self._apply_events(
                    idx_conn,
                    rows,
                    source_first_id=source_first_id,
                    source_first_created_at=source_first_created,
                    last_event_id=last_event_id,
                    clear_existing=True,
                )
                return self._collect_stats(idx_conn, rebuilt=True, start_monotonic=started)

        with closing(self._create_fresh_index()) as idx_conn:
            if bounds is not None:
                self._apply_events(
                    idx_conn,
                    rows,
                    source_first_id=source_first_id,
                    source_first_created_at=source_first_created,
                    last_event_id=last_event_id,
                    clear_existing=False,
                )
            return self._collect_stats(idx_conn, rebuilt=True, start_monotonic=started)

    def rebuild(self) -> IndexStats:
        """持跨进程索引锁全量重扫 sessions.db 重建搜索索引"""
        started = time.monotonic()
        lock = self._index_lock()
        lock.acquire(timeout=_INDEX_LOCK_TIMEOUT_S)
        try:
            return self._rebuild_locked(started)
        finally:
            lock.release()

    def sync(self) -> IndexStats:
        """持跨进程索引锁懒增量同步；缺失、损坏、版本不符或源库重置时自动全量重建"""
        started = time.monotonic()
        lock = self._index_lock()
        lock.acquire(timeout=_INDEX_LOCK_TIMEOUT_S)
        try:
            bounds = self._read_source_bounds()
            conn = self._open_existing_index()
            if conn is None:
                return self._rebuild_locked(started)

            needs_rebuild = False
            with closing(conn) as idx_conn:
                meta = self._read_meta(idx_conn)
                try:
                    last_id = int(meta.get("last_indexed_event_id", "0"))
                except ValueError:
                    needs_rebuild = True
                else:
                    if bounds is None:
                        if last_id > 0:
                            needs_rebuild = True
                        else:
                            return self._collect_stats(
                                idx_conn, rebuilt=False, start_monotonic=started
                            )
                    else:
                        min_id, first_created, max_id = bounds
                        prev_first_id = meta.get("source_first_id", "")
                        prev_first_created = meta.get("source_first_created_at", "")
                        source_changed = (
                            (prev_first_id and prev_first_id != str(min_id))
                            or (prev_first_created and prev_first_created != first_created)
                            or max_id < last_id
                        )
                        if source_changed:
                            needs_rebuild = True
                        elif max_id == last_id:
                            return self._collect_stats(
                                idx_conn, rebuilt=False, start_monotonic=started
                            )
                        else:
                            with closing(_connect_source_readonly(self.source_db)) as src:
                                rows = _run_with_busy_retry(
                                    lambda: src.execute(
                                        """
                                        SELECT id, session_id, sequence, type, created_at, payload
                                        FROM events
                                        WHERE id > ?
                                          AND type IN (
                                              'session_start',
                                              'user_message',
                                              'assistant_message'
                                          )
                                        ORDER BY id ASC
                                        """,
                                        (last_id,),
                                    ).fetchall(),
                                    db_path=self.source_db,
                                )
                            self._apply_events(
                                idx_conn,
                                rows,
                                source_first_id=str(min_id),
                                source_first_created_at=first_created,
                                last_event_id=max_id,
                            )
                            return self._collect_stats(
                                idx_conn, rebuilt=False, start_monotonic=started
                            )

            if needs_rebuild:
                return self._rebuild_locked(started)
            return IndexStats(sessions_indexed=0, messages_indexed=0, rebuilt=False, duration_ms=0)
        finally:
            lock.release()

    def search(
        self,
        query: str,
        *,
        limit: int = DEFAULT_SEARCH_LIMIT,
        exclude_session_id: str | None = None,
        include_subagents: bool = False,
        workspace: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> SearchResponse:
        """按关键词跨会话检索，先多词 AND，无结果且多词时自动 OR 放宽重试一次"""
        fts_and, phrases, highlight_terms = build_fts_query(query, mode="and")
        if not fts_and:
            raise ValueError("Query must contain at least one letter, number, or CJK character.")

        since_bound = _normalize_time_bound(since, is_end=False) if since else None
        until_bound = _normalize_time_bound(until, is_end=True) if until else None
        clamped_limit = max(1, min(limit, MAX_SEARCH_LIMIT))

        self.sync()
        if not self.index_db.is_file():
            return SearchResponse(hits=(), relaxed_or=False)

        with closing(_connect_index_readonly(self.index_db)) as idx_conn:
            hits = _run_with_busy_retry(
                lambda: self._run_fts_search(
                    idx_conn,
                    fts_expr=fts_and,
                    highlight_terms=highlight_terms,
                    limit=clamped_limit,
                    exclude_session_id=exclude_session_id,
                    include_subagents=include_subagents,
                    workspace=workspace,
                    since_bound=since_bound,
                    until_bound=until_bound,
                ),
                db_path=self.index_db,
            )
            if hits or len(phrases) <= 1:
                return SearchResponse(hits=tuple(hits), relaxed_or=False)

            fts_or, _, _ = build_fts_query(query, mode="or")
            relaxed_hits = _run_with_busy_retry(
                lambda: self._run_fts_search(
                    idx_conn,
                    fts_expr=fts_or,
                    highlight_terms=highlight_terms,
                    limit=clamped_limit,
                    exclude_session_id=exclude_session_id,
                    include_subagents=include_subagents,
                    workspace=workspace,
                    since_bound=since_bound,
                    until_bound=until_bound,
                ),
                db_path=self.index_db,
            )
            return SearchResponse(hits=tuple(relaxed_hits), relaxed_or=bool(relaxed_hits))

    def _run_fts_search(
        self,
        idx_conn: sqlite3.Connection,
        *,
        fts_expr: str,
        highlight_terms: Sequence[str],
        limit: int,
        exclude_session_id: str | None,
        include_subagents: bool,
        workspace: str | None,
        since_bound: str | None,
        until_bound: str | None,
    ) -> list[SessionSearchHit]:
        clauses = ["messages_fts MATCH ?"]
        params: list[Any] = [fts_expr]

        if exclude_session_id:
            clauses.append("f.session_id != ?")
            params.append(exclude_session_id)
        if not include_subagents:
            clauses.append("s.session_kind != 'subagent'")
        if workspace:
            ws = workspace.strip()
            if ws:
                clauses.append("(s.workspace = ? OR s.workspace LIKE ? ESCAPE '\\')")
                params.extend([ws, _escape_like_prefix(ws.rstrip("/")) + "/%"])
        if since_bound:
            clauses.append("f.created_at >= ?")
            params.append(since_bound)
        if until_bound:
            clauses.append("f.created_at <= ?")
            params.append(until_bound)

        sql = f"""
            SELECT
                f.session_id,
                f.seq,
                f.role,
                f.created_at,
                f.raw_content,
                bm25(messages_fts) AS raw_rank,
                s.session_kind,
                s.workspace,
                s.model,
                s.first_at,
                s.last_at,
                s.message_count
            FROM messages_fts AS f
            JOIN session_meta AS s ON s.session_id = f.session_id
            WHERE {' AND '.join(clauses)}
            ORDER BY raw_rank ASC
            LIMIT ?
        """
        params.append(_FTS_CANDIDATE_LIMIT)
        rows = idx_conn.execute(sql, params).fetchall()

        grouped: dict[str, dict[str, Any]] = {}
        for (
            session_id,
            seq,
            role,
            created_at,
            raw_content,
            raw_rank,
            session_kind,
            ws,
            model,
            first_at,
            last_at,
            msg_count,
        ) in rows:
            weight = SCHEDULED_WEIGHT if session_kind == "scheduled" else INTERACTIVE_WEIGHT
            # SQLite FTS5 bm25() 恒为负数（越负越相关），取绝对值后乘权重越大越相关
            msg_score = abs(float(raw_rank)) * weight
            entry = grouped.get(session_id)
            if entry is None:
                entry = {
                    "session_id": session_id,
                    "session_kind": session_kind,
                    "workspace": ws,
                    "model": model,
                    "first_at": first_at,
                    "last_at": last_at,
                    "message_count": int(msg_count),
                    "match_count": 0,
                    "best_score": 0.0,
                    "snippets": [],
                }
                grouped[session_id] = entry
            entry["match_count"] += 1
            if msg_score > entry["best_score"]:
                entry["best_score"] = msg_score
            if len(entry["snippets"]) < MAX_SNIPPETS_PER_SESSION:
                entry["snippets"].append(
                    SearchSnippet(
                        seq=int(seq),
                        role=str(role),
                        created_at=str(created_at),
                        snippet=make_snippet(str(raw_content), highlight_terms),
                        score=msg_score,
                    )
                )

        ordered = sorted(
            grouped.values(),
            key=lambda item: (item["best_score"], item["match_count"], item["last_at"]),
            reverse=True,
        )[:limit]

        return [
            SessionSearchHit(
                session_id=item["session_id"],
                session_kind=item["session_kind"],
                workspace=item["workspace"],
                model=item["model"],
                first_at=item["first_at"],
                last_at=item["last_at"],
                message_count=item["message_count"],
                match_count=item["match_count"],
                score=item["best_score"],
                snippets=tuple(item["snippets"]),
            )
            for item in ordered
        ]

    def list_recent(
        self,
        *,
        limit: int = DEFAULT_LIST_LIMIT,
        exclude_session_id: str | None = None,
        include_subagents: bool = False,
        workspace: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> list[IndexedSessionItem]:
        """按最近活跃时间倒序浏览历史会话，供无明确关键词时回忆"""
        since_bound = _normalize_time_bound(since, is_end=False) if since else None
        until_bound = _normalize_time_bound(until, is_end=True) if until else None
        clamped_limit = max(1, min(limit, MAX_LIST_LIMIT))

        self.sync()
        if not self.index_db.is_file():
            return []

        clauses = ["message_count > 0"]
        params: list[Any] = []
        if exclude_session_id:
            clauses.append("session_id != ?")
            params.append(exclude_session_id)
        if not include_subagents:
            clauses.append("session_kind != 'subagent'")
        if workspace:
            ws = workspace.strip()
            if ws:
                clauses.append("(workspace = ? OR workspace LIKE ? ESCAPE '\\')")
                params.extend([ws, _escape_like_prefix(ws.rstrip("/")) + "/%"])
        if since_bound:
            clauses.append("last_at >= ?")
            params.append(since_bound)
        if until_bound:
            clauses.append("first_at <= ?")
            params.append(until_bound)

        sql = f"""
            SELECT
                session_id,
                session_kind,
                workspace,
                model,
                first_at,
                last_at,
                message_count,
                first_user_preview
            FROM session_meta
            WHERE {' AND '.join(clauses)}
            ORDER BY last_at DESC, session_id DESC
            LIMIT ?
        """
        params.append(clamped_limit)

        with closing(_connect_index_readonly(self.index_db)) as idx_conn:
            rows = _run_with_busy_retry(
                lambda: idx_conn.execute(sql, params).fetchall(),
                db_path=self.index_db,
            )

        return [
            IndexedSessionItem(
                session_id=str(sid),
                session_kind=str(kind),
                workspace=str(ws),
                model=str(model),
                first_at=str(first_at),
                last_at=str(last_at),
                message_count=int(msg_count),
                first_user_preview=str(preview),
            )
            for sid, kind, ws, model, first_at, last_at, msg_count, preview in rows
        ]

    def read_session(
        self,
        session_id: str,
        *,
        start_seq: int = 1,
        around_seq: int | None = None,
        limit: int = DEFAULT_READ_LIMIT,
    ) -> SessionReadPage:
        """直接只读查询 sessions.db，按顺序分页或锚点窗口翻阅指定会话的对话记录"""
        sid = session_id.strip()
        if not sid:
            raise ValueError("'session_id' must be a non-empty string.")
        if not self.source_db.is_file():
            raise FileNotFoundError(f"Session '{sid}' not found (no session database exists yet).")

        clamped_limit = max(1, min(limit, MAX_READ_LIMIT))

        with closing(_connect_source_readonly(self.source_db)) as src:
            rows = _run_with_busy_retry(
                lambda: src.execute(
                    """
                    SELECT sequence, type, created_at, payload
                    FROM events
                    WHERE session_id = ?
                      AND type IN ('session_start', 'user_message', 'assistant_message')
                    ORDER BY sequence ASC
                    """,
                    (sid,),
                ).fetchall(),
                db_path=self.source_db,
            )

        if not rows:
            raise FileNotFoundError(f"Session '{sid}' not found.")

        session_kind = "interactive"
        workspace = ""
        model = ""
        first_at = ""
        last_at = ""
        entries: list[SessionReadEntry] = []

        for seq, ev_type, created_at, payload in rows:
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue

            ts = str(data.get("created_at") or created_at)
            if not first_at or (ts and ts < first_at):
                first_at = ts
            if ts > last_at:
                last_at = ts

            if ev_type == "session_start":
                session_kind = str(data.get("session_kind") or "interactive")
                workspace = str(data.get("workspace") or "")
                model = str(data.get("model") or "")
                continue

            if ev_type == "user_message":
                raw_content = str(data.get("content") or "")
                if not raw_content.strip():
                    continue
                entries.append(_build_read_entry(int(seq), "user", ts, raw_content, ()))
                continue

            if ev_type == "assistant_message":
                raw_content = str(data.get("content") or "")
                raw_calls = data.get("tool_calls") or []
                tool_names = tuple(
                    str(call.get("name"))
                    for call in raw_calls
                    if isinstance(call, dict) and call.get("name")
                )
                if not raw_content.strip() and not tool_names:
                    continue
                entries.append(
                    _build_read_entry(int(seq), "assistant", ts, raw_content, tool_names)
                )

        total = len(entries)
        if total == 0:
            return SessionReadPage(
                session_id=sid,
                session_kind=session_kind,
                workspace=workspace,
                model=model,
                first_at=first_at,
                last_at=last_at,
                total_messages=0,
                start_index=0,
                end_index=0,
                entries=(),
                anchor_seq=around_seq,
                next_start_seq=None,
            )

        if around_seq is not None:
            anchor_idx = min(range(total), key=lambda i: abs(entries[i].seq - around_seq))
            before = clamped_limit // 2
            slice_start = max(0, anchor_idx - before)
            slice_end = min(total, slice_start + clamped_limit)
            if slice_end - slice_start < clamped_limit:
                slice_start = max(0, slice_end - clamped_limit)
            page_entries = entries[slice_start:slice_end]
            resolved_anchor = entries[anchor_idx].seq
        else:
            start_idx = next(
                (i for i, item in enumerate(entries) if item.seq >= start_seq),
                total,
            )
            slice_start = start_idx
            slice_end = min(total, slice_start + clamped_limit)
            page_entries = entries[slice_start:slice_end]
            resolved_anchor = None

        next_start_seq = entries[slice_end].seq if slice_end < total else None
        return SessionReadPage(
            session_id=sid,
            session_kind=session_kind,
            workspace=workspace,
            model=model,
            first_at=first_at,
            last_at=last_at,
            total_messages=total,
            start_index=slice_start + 1 if page_entries else 0,
            end_index=slice_end if page_entries else 0,
            entries=tuple(page_entries),
            anchor_seq=resolved_anchor,
            next_start_seq=next_start_seq,
        )


def _build_read_entry(
    seq: int,
    role: Literal["user", "assistant"],
    created_at: str,
    raw_content: str,
    tool_names: tuple[str, ...],
) -> SessionReadEntry:
    """构造单条翻阅消息，超出 MAX_READ_MESSAGE_CHARS 时截断并标注原文长度"""
    original_chars = len(raw_content)
    if original_chars > MAX_READ_MESSAGE_CHARS:
        clipped = raw_content[: MAX_READ_MESSAGE_CHARS - 3].rstrip() + "..."
        return SessionReadEntry(
            seq=seq,
            role=role,
            created_at=created_at,
            content=clipped,
            tool_names=tool_names,
            truncated=True,
            original_chars=original_chars,
        )
    return SessionReadEntry(
        seq=seq,
        role=role,
        created_at=created_at,
        content=raw_content,
        tool_names=tool_names,
    )


def format_search_response(response: SearchResponse, query: str) -> str:
    """将检索结果格式化为清晰紧凑的纯文本，供模型阅读与继续翻阅"""
    if not response.hits:
        return f"No matching past sessions found for query: {query!r}"

    lines: list[str] = []
    if response.relaxed_or:
        lines.append(
            "Note: No exact match for all terms; showing partial (OR) matches."
        )
    lines.append(f"Found {len(response.hits)} matching session(s) for {query!r}:")

    for idx, hit in enumerate(response.hits, start=1):
        time_range = f"{_format_short_time(hit.first_at)} ~ {_format_short_time(hit.last_at)}"
        lines.append(
            f"\n{idx}. Session {hit.session_id} [{hit.session_kind}] "
            f"| {time_range} | matches={hit.match_count} | msgs={hit.message_count}"
        )
        lines.append(f"   model={hit.model or 'unknown'} | workspace={hit.workspace or 'unknown'}")
        for snip in hit.snippets:
            lines.append(
                f"   - [seq={snip.seq} {snip.role} {_format_short_time(snip.created_at)}] "
                f"{snip.snippet}"
            )
    lines.append(
        "\nTip: Use session_search(action='read', session_id='...', around_seq=<seq>) "
        "to inspect surrounding context, or start_seq=<seq> to paginate forward."
    )
    return "\n".join(lines)


def format_session_list(items: Sequence[IndexedSessionItem]) -> str:
    """将最近会话列表格式化为纯文本，供 action='list' 返回"""
    if not items:
        return "No matching past sessions found."

    lines = [f"Recent past sessions ({len(items)}):"]
    for idx, item in enumerate(items, start=1):
        time_range = f"{_format_short_time(item.first_at)} ~ {_format_short_time(item.last_at)}"
        lines.append(
            f"\n{idx}. Session {item.session_id} [{item.session_kind}] "
            f"| {time_range} | msgs={item.message_count}"
        )
        lines.append(
            f"   model={item.model or 'unknown'} | workspace={item.workspace or 'unknown'}"
        )
        if item.first_user_preview:
            lines.append(f"   preview: {item.first_user_preview}")
    lines.append(
        "\nTip: Use session_search(action='read', session_id='...', start_seq=1) "
        "to read a session."
    )
    return "\n".join(lines)


def format_read_page(page: SessionReadPage) -> str:
    """将单页会话对话格式化为纯文本，附带翻页游标提示"""
    time_range = f"{_format_short_time(page.first_at)} ~ {_format_short_time(page.last_at)}"
    header = (
        f"Session {page.session_id} [{page.session_kind}] | {time_range}\n"
        f"model={page.model or 'unknown'} | workspace={page.workspace or 'unknown'}"
    )
    if page.total_messages == 0:
        return f"{header}\n\n(Session has no user or assistant messages.)"
    if not page.entries:
        return (
            f"{header}\n"
            f"Showing 0 messages (total={page.total_messages}); "
            "requested start_seq is past the end of this session."
        )

    anchor_note = f" | anchor=seq:{page.anchor_seq}" if page.anchor_seq is not None else ""
    lines = [
        header,
        f"Showing messages {page.start_index}-{page.end_index} of {page.total_messages}"
        f"{anchor_note}:",
    ]
    for entry in page.entries:
        marker = " *" if page.anchor_seq is not None and entry.seq == page.anchor_seq else ""
        lines.append(
            f"\n[seq={entry.seq} {entry.role} {_format_short_time(entry.created_at)}]{marker}"
        )
        if entry.content:
            lines.append(entry.content)
        if entry.truncated:
            lines.append(
                f"(truncated at {MAX_READ_MESSAGE_CHARS} chars; "
                f"original {entry.original_chars} chars)"
            )
        if entry.tool_names:
            lines.append(f"[tools: {', '.join(entry.tool_names)}]")

    footer_parts: list[str] = []
    if page.start_index > 1:
        footer_parts.append(
            f"earlier messages exist (start_seq=1 or around_seq={page.entries[0].seq})"
        )
    if page.next_start_seq is not None:
        footer_parts.append(f"more messages available (next start_seq={page.next_start_seq})")
    else:
        footer_parts.append("end of session")
    lines.append("\nNavigation: " + "; ".join(footer_parts) + ".")
    return "\n".join(lines)


class SessionSearchTool:
    """跨会话历史检索与翻阅工具（L2 实现 L1 Tool 协议，纯只读自动放行）"""

    name: str = "session_search"
    risk_level: RiskLevel = "read"
    description: str = (
        "Search and read past conversation sessions stored locally (SQLite FTS5). "
        "Use action='search' with space-separated short keywords (e.g. '登录 超时' or 'MCP cache') "
        "to find relevant past sessions, snippets, and time ranges; "
        "use action='list' to browse recent past sessions when no keyword is clear; "
        "use action='read' with session_id (and around_seq or start_seq) to read turns. "
        "Excludes the current session and subagent sessions by default, "
        "and down-ranks scheduled sessions."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["search", "list", "read"],
                "description": (
                    "Operation: 'search' (keyword search across past sessions), "
                    "'list' (browse recent sessions without keywords), or "
                    "'read' (inspect dialogue turns of a specific session_id)."
                ),
            },
            "query": {
                "type": "string",
                "description": (
                    "Space-separated short keywords for action='search' "
                    "(e.g. '登录 超时' or 'prefix cache'). Required for action='search'."
                ),
            },
            "session_id": {
                "type": "string",
                "description": "Target session ID to inspect. Required for action='read'.",
            },
            "around_seq": {
                "type": "integer",
                "minimum": 1,
                "description": (
                    "Center event seq for action='read' to view surrounding dialogue context "
                    "(use a seq returned by action='search')."
                ),
            },
            "start_seq": {
                "type": "integer",
                "minimum": 1,
                "description": (
                    "Starting event seq for forward pagination in action='read' (default: 1). "
                    "Ignored when around_seq is set."
                ),
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "description": (
                    "Max results: sessions for 'search' (default 5, max 10) or 'list' "
                    "(default 10, max 20), or dialogue messages for 'read' (default 10, max 20)."
                ),
            },
            "since": {
                "type": "string",
                "description": (
                    "Optional lower UTC date/time filter for 'search'/'list' "
                    "(e.g. '2026-12-01' or ISO-8601 timestamp)."
                ),
            },
            "until": {
                "type": "string",
                "description": (
                    "Optional upper UTC date/time filter for 'search'/'list' "
                    "(e.g. '2026-12-04' or ISO-8601 timestamp)."
                ),
            },
            "workspace": {
                "type": "string",
                "description": (
                    "Optional workspace path prefix filter for 'search'/'list'. "
                    "Omit to search across all workspaces."
                ),
            },
            "include_subagents": {
                "type": "boolean",
                "description": (
                    "Whether to include subagent sessions in 'search'/'list' (default: false)."
                ),
            },
        },
        "required": ["action"],
    }

    def __init__(self, sessions_dir: Path | None = None) -> None:
        self._sessions_dir = sessions_dir or (Path.home() / ".oimate" / "sessions")
        self._index = SessionSearchIndex(self._sessions_dir)

    def _run_sync(self, arguments: dict[str, Any], current_session_id: str | None) -> ToolResult:
        action = arguments.get("action")
        if action not in ("search", "list", "read"):
            return ToolResult(
                content="Error: 'action' must be one of 'search', 'list', or 'read'.",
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

        if action == "search":
            query = arguments.get("query")
            if not isinstance(query, str) or not query.strip():
                return ToolResult(
                    content="Error: 'query' must be a non-empty string for action='search'.",
                    is_error=True,
                    status="error",
                )
            include_subagents = bool(arguments.get("include_subagents", False))
            since = _optional_str(arguments.get("since"), "since")
            until = _optional_str(arguments.get("until"), "until")
            workspace = _optional_str(arguments.get("workspace"), "workspace")
            if isinstance(since, ToolResult):
                return since
            if isinstance(until, ToolResult):
                return until
            if isinstance(workspace, ToolResult):
                return workspace
            try:
                response = self._index.search(
                    query,
                    limit=raw_limit if raw_limit is not None else DEFAULT_SEARCH_LIMIT,
                    exclude_session_id=current_session_id,
                    include_subagents=include_subagents,
                    workspace=workspace,
                    since=since,
                    until=until,
                )
            except (ValueError, SessionStorageError, sqlite3.DatabaseError) as exc:
                return ToolResult(content=f"Error: {exc}", is_error=True, status="error")
            return ToolResult(content=format_search_response(response, query.strip()))

        if action == "list":
            include_subagents = bool(arguments.get("include_subagents", False))
            since = _optional_str(arguments.get("since"), "since")
            until = _optional_str(arguments.get("until"), "until")
            workspace = _optional_str(arguments.get("workspace"), "workspace")
            if isinstance(since, ToolResult):
                return since
            if isinstance(until, ToolResult):
                return until
            if isinstance(workspace, ToolResult):
                return workspace
            try:
                items = self._index.list_recent(
                    limit=raw_limit if raw_limit is not None else DEFAULT_LIST_LIMIT,
                    exclude_session_id=current_session_id,
                    include_subagents=include_subagents,
                    workspace=workspace,
                    since=since,
                    until=until,
                )
            except (ValueError, SessionStorageError, sqlite3.DatabaseError) as exc:
                return ToolResult(content=f"Error: {exc}", is_error=True, status="error")
            return ToolResult(content=format_session_list(items))

        session_id = arguments.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            return ToolResult(
                content="Error: 'session_id' must be a non-empty string for action='read'.",
                is_error=True,
                status="error",
            )
        around_seq = arguments.get("around_seq")
        if around_seq is not None and (
            isinstance(around_seq, bool) or not isinstance(around_seq, int) or around_seq < 1
        ):
            return ToolResult(
                content="Error: 'around_seq' must be a positive integer.",
                is_error=True,
                status="error",
            )
        start_seq = arguments.get("start_seq", 1)
        if isinstance(start_seq, bool) or not isinstance(start_seq, int) or start_seq < 1:
            return ToolResult(
                content="Error: 'start_seq' must be a positive integer.",
                is_error=True,
                status="error",
            )
        try:
            page = self._index.read_session(
                session_id,
                start_seq=start_seq,
                around_seq=around_seq,
                limit=raw_limit if raw_limit is not None else DEFAULT_READ_LIMIT,
            )
        except (FileNotFoundError, ValueError, SessionStorageError, sqlite3.DatabaseError) as exc:
            return ToolResult(content=f"Error: {exc}", is_error=True, status="error")
        return ToolResult(content=format_read_page(page))

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments, ctx.session_id)


def _optional_str(value: Any, name: str) -> str | None | ToolResult:
    """校验可选字符串参数，类型不符时返回错误 ToolResult"""
    if value is None:
        return None
    if not isinstance(value, str):
        return ToolResult(
            content=f"Error: '{name}' must be a string.",
            is_error=True,
            status="error",
        )
    return value.strip() or None

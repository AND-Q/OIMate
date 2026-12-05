"""SQLite 格式的会话持久化存储，支持只追加写入、多进程并发安全与按 session_id 恢复"""

from __future__ import annotations

import os
import random
import re
import secrets
import sqlite3
import tempfile
import time
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from oimate.session.events import (
    SessionEvent,
    SessionKind,
    SessionStartEvent,
    parse_session_event,
)
from oimate.session.lock import (
    FileLock,
    SessionConflictError,
    SessionLockError,
    SessionStorageBusyError,
    is_sqlite_busy_error,
    lock_path_for_internal,
    lock_path_for_session,
)

# 所有会话共用 sessions 目录下的同一个数据库文件
_DB_FILENAME = "sessions.db"

# 落盘文件中单行折行宽度，小于 read_file 单行上限以保证可完整分页读完
SPILL_WRAP_WIDTH = 1_000

# 表结构版本，记录在 PRAGMA user_version 中；修改表结构时递增
_SCHEMA_VERSION = 1

# 短 SQLite busy_timeout 配合应用层随机抖动重试，避免多进程同步撞锁
_DB_BUSY_TIMEOUT_MS = 2_000
_DB_RETRY_BUDGET_S = 10.0
_DB_INIT_LOCK_TIMEOUT_S = 10.0

# 限制 WAL 文件自动回收上限为 64 MiB，防止长期运行后日志无限膨胀
_JOURNAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024

# 自动生成 session_id 极低概率撞锁时的最大重试次数
_CREATE_ID_RETRY_LIMIT = 5

# 每条事件一行，payload 保存完整事件 JSON；sequence、type 与 created_at 冗余存放，便于用 SQL 查看
# id 为全库递增且不复用的行号，供跨会话游标与全文索引引用；
# (session_id, sequence) 唯一，保证会话内序号不重复，并作为数据库级最后一道并发冲突兜底
_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE (session_id, sequence)
)
"""


def generate_session_id() -> str:
    """生成带 UTC 时间戳与随机后缀的会话 ID"""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    suffix = secrets.token_hex(3)
    return f"{stamp}-{suffix}"


def _run_with_busy_retry[T](
    operation: Callable[[], T],
    *,
    db_path: Path,
    budget_s: float | None = None,
) -> T:
    """对 SQLite 瞬态锁忙执行带随机抖动的有界退避重试，超限后抛出 SessionStorageBusyError"""
    effective_budget = _DB_RETRY_BUDGET_S if budget_s is None else budget_s
    started = time.monotonic()
    deadline = started + max(0.0, effective_budget)
    while True:
        try:
            return operation()
        except sqlite3.OperationalError as exc:
            if not is_sqlite_busy_error(exc):
                raise
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0.0:
                raise SessionStorageBusyError(
                    f"Session database {db_path} remained busy after "
                    f"{effective_budget:.1f}s: {exc}"
                ) from exc
            elapsed = now - started
            # 前 2 秒短抖动快试，之后放宽步长错峰，避免多进程惊群撞锁
            delay = random.uniform(0.02, 0.12) if elapsed < 2.0 else random.uniform(0.15, 0.45)
            time.sleep(min(remaining, delay))


def _initialize_schema_if_needed(conn: sqlite3.Connection, db_path: Path) -> int:
    """仅在冷启动（user_version==0）时串行开启 WAL、建表并写入 schema 版本"""
    init_lock = FileLock(
        lock_path_for_internal(db_path.parent, "db_init"),
        owner="db_init",
    )
    init_lock.acquire(timeout=_DB_INIT_LOCK_TIMEOUT_S)
    try:
        version = int(
            _run_with_busy_retry(
                lambda: conn.execute("PRAGMA user_version").fetchone()[0],
                db_path=db_path,
            )
        )
        if version != 0:
            return version

        # PRAGMA journal_mode = WAL 必须在事务外执行，且可能绕过 busy_timeout，需显式重试
        _run_with_busy_retry(
            lambda: conn.execute("PRAGMA journal_mode = WAL").fetchone(),
            db_path=db_path,
        )

        def _create_tables() -> int:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if cur == 0:
                    conn.execute(_SCHEMA)
                    conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                    cur = _SCHEMA_VERSION
                conn.execute("COMMIT")
                return cur
            except BaseException:
                if conn.in_transaction:
                    with suppress(sqlite3.DatabaseError):
                        conn.execute("ROLLBACK")
                raise

        return _run_with_busy_retry(_create_tables, db_path=db_path)
    finally:
        init_lock.release()


def _connect(db_path: Path) -> sqlite3.Connection:
    """打开显式事务 SQLite 连接；严格区分锁忙（SessionStorageBusyError）与损坏（ValueError）"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        db_path,
        timeout=_DB_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout = {_DB_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute(f"PRAGMA journal_size_limit = {_JOURNAL_SIZE_LIMIT_BYTES}")
        version = int(
            _run_with_busy_retry(
                lambda: conn.execute("PRAGMA user_version").fetchone()[0],
                db_path=db_path,
            )
        )
        if version == 0:
            version = _initialize_schema_if_needed(conn, db_path)
    except SessionStorageBusyError:
        conn.close()
        raise
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise ValueError(f"Session database {db_path} is unreadable: {exc}") from exc
    except BaseException:
        conn.close()
        raise
    if version != _SCHEMA_VERSION:
        conn.close()
        raise ValueError(
            f"Session database {db_path} has schema version {version}, "
            f"expected {_SCHEMA_VERSION}."
        )
    return conn


def _run_write_tx[T](
    conn: sqlite3.Connection,
    db_path: Path,
    operation: Callable[[sqlite3.Connection], T],
) -> T:
    """在显式 BEGIN IMMEDIATE 事务中执行写入，并仅对瞬态锁忙做抖动重试"""

    def _attempt() -> T:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = operation(conn)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                with suppress(sqlite3.DatabaseError):
                    conn.execute("ROLLBACK")
            raise

    return _run_with_busy_retry(_attempt, db_path=db_path)


def _load_session_events(db_path: Path, session_id: str) -> list[SessionEvent]:
    """从数据库读取并校验指定会话的全部事件"""
    rows: list[tuple[int, str]] = []
    if db_path.is_file():
        with closing(_connect(db_path)) as conn:
            rows = _run_with_busy_retry(
                lambda: conn.execute(
                    "SELECT sequence, payload FROM events WHERE session_id = ? ORDER BY sequence",
                    (session_id,),
                ).fetchall(),
                db_path=db_path,
            )
    if not rows:
        raise FileNotFoundError(f"Session '{session_id}' not found in {db_path}")
    events: list[SessionEvent] = []
    for sequence, payload in rows:
        try:
            events.append(parse_session_event(payload))
        except Exception as exc:
            raise ValueError(
                f"Corrupted event in {db_path} for session '{session_id}' "
                f"at sequence {sequence}: {exc}"
            ) from exc
    if not isinstance(events[0], SessionStartEvent):
        raise ValueError(
            f"Session '{session_id}' in {db_path} does not start with a session_start event."
        )
    return events


@dataclass(frozen=True)
class SessionSummary:
    """用于列举历史会话的摘要信息"""

    session_id: str
    created_at: str
    workspace: str
    model: str
    event_count: int
    session_kind: SessionKind = "interactive"
    parent_session_id: str | None = None
    subagent_label: str | None = None
    scheduled_job: str | None = None
    channel: str | None = None


class SessionStore:
    """管理单个会话在 SQLite 数据库中的事件记录，支持可选的跨进程会话独占写锁"""

    def __init__(
        self,
        sessions_dir: Path,
        session_id: str,
        *,
        existing_events: list[SessionEvent] | None = None,
        _lock: FileLock | None = None,
    ) -> None:
        self.sessions_dir = sessions_dir  # 会话目录，如 ~/.oimate/sessions
        self.session_id = session_id  # 会话 ID
        self.db_path = sessions_dir / _DB_FILENAME  # 所有会话共用的数据库文件路径
        self.outputs_dir = sessions_dir / session_id / "outputs"  # 超长工具输出的落盘目录
        self.scratch_dir = sessions_dir / session_id / "scratch"  # 临时诊断脚本与中间产物目录
        self._events: list[SessionEvent] = list(existing_events or [])  # 本会话事件的内存副本
        self._next_sequence = (self._events[-1].sequence + 1) if self._events else 1  # 下一个序号
        self._lock: FileLock | None = _lock  # 可选的同会话跨进程独占写锁

    @classmethod
    def create(
        cls,
        sessions_dir: Path,
        session_id: str | None = None,
        *,
        lock: bool = False,
        lock_timeout: float = 0.0,
        lock_owner: str = "cli",
    ) -> SessionStore:
        """创建新的会话存储实例；传 lock=True 时立即获取跨进程会话独占写锁"""
        sessions_dir.mkdir(parents=True, exist_ok=True)
        if not lock:
            sid = session_id or generate_session_id()
            return cls(sessions_dir=sessions_dir, session_id=sid)

        if session_id is not None:
            file_lock = FileLock(
                lock_path_for_session(sessions_dir, session_id),
                owner=lock_owner,
                session_id=session_id,
            )
            file_lock.acquire(timeout=lock_timeout)
            return cls(sessions_dir=sessions_dir, session_id=session_id, _lock=file_lock)

        # 自动生成 session_id 若极低概率与活跃锁冲突，重试生成新 ID
        last_exc: SessionLockError | None = None
        for _ in range(_CREATE_ID_RETRY_LIMIT):
            sid = generate_session_id()
            file_lock = FileLock(
                lock_path_for_session(sessions_dir, sid),
                owner=lock_owner,
                session_id=sid,
            )
            try:
                file_lock.acquire(timeout=0.0)
                return cls(sessions_dir=sessions_dir, session_id=sid, _lock=file_lock)
            except SessionLockError as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    @classmethod
    def open(
        cls,
        sessions_dir: Path,
        session_id: str,
        *,
        lock: bool = False,
        lock_timeout: float = 0.0,
        lock_owner: str = "cli",
    ) -> SessionStore:
        """从数据库读取并校验已有会话事件；传 lock=True 时严格先拿锁再读库，失败自动释放锁"""
        db_path = sessions_dir / _DB_FILENAME
        file_lock: FileLock | None = None
        if lock:
            file_lock = FileLock(
                lock_path_for_session(sessions_dir, session_id),
                owner=lock_owner,
                session_id=session_id,
            )
            file_lock.acquire(timeout=lock_timeout)
        try:
            events = _load_session_events(db_path, session_id)
        except BaseException:
            if file_lock is not None:
                file_lock.release()
            raise
        return cls(
            sessions_dir=sessions_dir,
            session_id=session_id,
            existing_events=events,
            _lock=file_lock,
        )

    @property
    def is_locked(self) -> bool:
        """当前实例是否持有同会话独占写锁"""
        return self._lock is not None and self._lock.is_locked

    def acquire_lock(self, *, timeout: float = 0.0, owner: str = "cli") -> FileLock:
        """为当前会话实例获取独占写锁（已持有时直接返回）"""
        if self._lock is not None and self._lock.is_locked:
            return self._lock
        file_lock = FileLock(
            lock_path_for_session(self.sessions_dir, self.session_id),
            owner=owner,
            session_id=self.session_id,
        )
        file_lock.acquire(timeout=timeout)
        self._lock = file_lock
        return file_lock

    def release_lock(self) -> None:
        """释放当前持有的会话独占写锁（幂等）"""
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    def close(self) -> None:
        """关闭会话存储并释放占用的独占写锁（幂等）"""
        self.release_lock()

    def reload(self) -> list[SessionEvent]:
        """重新从数据库加载本会话全部事件并刷新内存副本与下一个序号"""
        events = _load_session_events(self.db_path, self.session_id)
        self._events = events
        self._next_sequence = events[-1].sequence + 1
        return list(self._events)

    def __enter__(self) -> SessionStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def events(self) -> list[SessionEvent]:
        return list(self._events)

    def next_sequence(self) -> int:
        return self._next_sequence

    def append(self, event: SessionEvent) -> SessionEvent:
        """在显式 BEGIN IMMEDIATE 事务中追加新事件，序号冲突转为 SessionConflictError"""
        if event.sequence != self._next_sequence:
            raise ValueError(
                f"Expected next sequence {self._next_sequence}, "
                f"got {event.sequence} for {event.type}."
            )
        payload = event.model_dump_json()

        def _insert(conn: sqlite3.Connection) -> None:
            try:
                conn.execute(
                    "INSERT INTO events (session_id, sequence, type, created_at, payload) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        self.session_id,
                        event.sequence,
                        event.type,
                        event.created_at,
                        payload,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise SessionConflictError(
                    f"Sequence conflict for session '{self.session_id}' at sequence "
                    f"{event.sequence}: another process already wrote this sequence."
                ) from exc

        with closing(_connect(self.db_path)) as conn:
            _run_write_tx(conn, self.db_path, _insert)
        self._events.append(event)
        self._next_sequence += 1
        return event

    def write_tool_output(self, call_id: str, content: str) -> Path:
        """将超长工具输出按行折行后通过临时文件原子替换写入 outputs 目录，返回绝对路径"""
        self.outputs_dir.mkdir(parents=True, exist_ok=True)
        path = (self.outputs_dir / f"{_sanitize_call_id(call_id)}.txt").resolve()
        wrapped = _wrap_long_lines(content, SPILL_WRAP_WIDTH)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.outputs_dir,
                prefix=".spill-",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp.write(wrapped)
                tmp.flush()
                tmp_path = Path(tmp.name)
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        return path


def _sanitize_call_id(call_id: str) -> str:
    """将工具调用 ID 清洗为安全的文件名，防止路径分隔符或特殊字符导致路径越界"""
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", call_id).strip("._")
    return cleaned or "output"


def _wrap_long_lines(text: str, width: int = SPILL_WRAP_WIDTH) -> str:
    """将超过指定宽度的单行硬折成多行，普通短行保持原样"""
    chunks: list[str] = []
    for raw_line in text.splitlines(keepends=True):
        if raw_line.endswith("\r\n"):
            body, ending = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n"):
            body, ending = raw_line[:-1], "\n"
        else:
            body, ending = raw_line, ""
        if len(body) <= width:
            chunks.append(raw_line)
            continue
        for i in range(0, len(body), width):
            part = body[i : i + width]
            is_last = i + width >= len(body)
            chunks.append(part + (ending if is_last else "\n"))
    return "".join(chunks)


def list_sessions(
    sessions_dir: Path,
    *,
    include_subagents: bool = False,
) -> list[SessionSummary]:
    """无锁只读列出已有会话（按最近活跃倒序），默认过滤子代理，传 include_subagents=True 包含"""
    db_path = sessions_dir / _DB_FILENAME
    if not db_path.is_file():
        return []
    with closing(_connect(db_path)) as conn:
        rows = _run_with_busy_retry(
            lambda: conn.execute(
                """
                SELECT
                    e.session_id,
                    e.payload,
                    COUNT(c.id) AS event_count
                FROM events AS e
                JOIN events AS c ON c.session_id = e.session_id
                WHERE e.sequence = 1 AND e.type = 'session_start'
                GROUP BY e.session_id, e.payload
                ORDER BY MAX(c.id) DESC
                """
            ).fetchall(),
            db_path=db_path,
        )
    summaries: list[SessionSummary] = []
    for session_id, payload, event_count in rows:
        try:
            first = parse_session_event(payload)
        except Exception:
            continue
        if not isinstance(first, SessionStartEvent):
            continue
        if not include_subagents and first.session_kind == "subagent":
            continue
        summaries.append(
            SessionSummary(
                session_id=session_id,
                created_at=first.created_at,
                workspace=first.workspace,
                model=first.model,
                event_count=event_count,
                session_kind=first.session_kind,
                parent_session_id=first.parent_session_id,
                subagent_label=first.subagent_label,
                scheduled_job=first.scheduled_job,
                channel=first.channel,
            )
        )
    return summaries

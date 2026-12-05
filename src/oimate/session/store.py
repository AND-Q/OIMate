"""SQLite 格式的会话持久化存储，支持只追加写入与按 session_id 恢复"""

from __future__ import annotations

import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from oimate.session.events import (
    SessionEvent,
    SessionKind,
    SessionStartEvent,
    parse_session_event,
)

# 所有会话共用 sessions 目录下的同一个数据库文件
_DB_FILENAME = "sessions.db"

# 落盘文件中单行折行宽度，小于 read_file 单行上限以保证可完整分页读完
SPILL_WRAP_WIDTH = 1_000

# 表结构版本，记录在 PRAGMA user_version 中；修改表结构时递增
_SCHEMA_VERSION = 1

# 每条事件一行，payload 保存完整事件 JSON；sequence、type 与 created_at 冗余存放，便于用 SQL 查看
# id 为全库递增且不复用的行号，供跨会话游标与全文索引引用；
# (session_id, sequence) 唯一，保证会话内序号不重复，并让并发写同一会话时后写者直接失败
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


def _connect(db_path: Path) -> sqlite3.Connection:
    """打开数据库连接，首次使用时自动建表；文件损坏或版本不符时转为 ValueError 交给 CLI 提示"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        # 并发写锁争用时短暂等待，避免直接报 database is locked
        conn.execute("PRAGMA busy_timeout = 5000")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            # WAL 模式保存在数据库文件头中，仅需首次建库时开启，避免纯读路径触发写锁
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(_SCHEMA)
            conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            version = _SCHEMA_VERSION
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise ValueError(f"Session database {db_path} is unreadable: {exc}") from exc
    if version != _SCHEMA_VERSION:
        conn.close()
        raise ValueError(
            f"Session database {db_path} has schema version {version}, "
            f"expected {_SCHEMA_VERSION}."
        )
    return conn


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


class SessionStore:
    """管理单个会话在 SQLite 数据库中的事件记录"""

    def __init__(
        self,
        sessions_dir: Path,
        session_id: str,
        *,
        existing_events: list[SessionEvent] | None = None,
    ) -> None:
        self.sessions_dir = sessions_dir  # 会话目录，如 ~/.oimate/sessions
        self.session_id = session_id        # 会话id
        self.db_path = sessions_dir / _DB_FILENAME  # 所有会话共用的数据库文件路径
        self.outputs_dir = sessions_dir / session_id / "outputs"  # 超长工具输出的落盘目录
        self.scratch_dir = sessions_dir / session_id / "scratch"  # 临时诊断脚本与中间产物目录
        self._events: list[SessionEvent] = list(existing_events or [])  # 本会话事件的内存副本
        self._next_sequence = (self._events[-1].sequence + 1) if self._events else 1  # 下一个序号

    @classmethod
    def create(cls, sessions_dir: Path, session_id: str | None = None) -> SessionStore:
        """创建新的会话存储实例，必要时自动生成 session_id"""
        sessions_dir.mkdir(parents=True, exist_ok=True)
        sid = session_id or generate_session_id()
        return cls(sessions_dir=sessions_dir, session_id=sid)

    @classmethod
    def open(cls, sessions_dir: Path, session_id: str) -> SessionStore:
        """从数据库读取并校验已有会话事件，用于恢复历史会话"""
        db_path = sessions_dir / _DB_FILENAME
        rows: list[tuple[int, str]] = []
        # 查询数据库
        if db_path.is_file():
            with closing(_connect(db_path)) as conn:
                rows = conn.execute(
                    "SELECT sequence, payload FROM events WHERE session_id = ? ORDER BY sequence",
                    (session_id,),
                ).fetchall()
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
        return cls(sessions_dir=sessions_dir, session_id=session_id, existing_events=events)

    @property
    def events(self) -> list[SessionEvent]:
        return list(self._events)

    def next_sequence(self) -> int:
        return self._next_sequence

    def append(self, event: SessionEvent) -> SessionEvent:
        """立刻把一条新事件作为新行提交到数据库，绝不修改历史行"""
        if event.sequence != self._next_sequence:
            raise ValueError(
                f"Expected next sequence {self._next_sequence}, "
                f"got {event.sequence} for {event.type}."
            )
        with closing(_connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO events (session_id, sequence, type, created_at, payload) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    self.session_id,
                    event.sequence,
                    event.type,
                    event.created_at,
                    event.model_dump_json(),
                ),
            )
        self._events.append(event)
        self._next_sequence += 1
        return event

    def write_tool_output(self, call_id: str, content: str) -> Path:
        """将超长工具输出按行折行后写入本会话 outputs 目录，返回落盘文件绝对路径"""
        self.outputs_dir.mkdir(parents=True, exist_ok=True)
        path = (self.outputs_dir / f"{_sanitize_call_id(call_id)}.txt").resolve()
        path.write_text(_wrap_long_lines(content, SPILL_WRAP_WIDTH), encoding="utf-8")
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
    """列出已有会话，按最近活跃倒序排列；默认过滤子代理会话，传 include_subagents=True 时包含"""
    db_path = sessions_dir / _DB_FILENAME
    if not db_path.is_file():
        return []
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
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
        ).fetchall()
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
            )
        )
    return summaries

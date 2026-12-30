"""L2 公共 SQLite WAL 工具：只读快照连接、锁忙退避重试、写事务封装与安全清理"""

from __future__ import annotations

import random
import sqlite3
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from oimate.storage.lock import SessionStorageBusyError, is_sqlite_busy_error

# 短 SQLite busy_timeout 配合应用层随机抖动重试，避免多进程同步撞锁
DB_BUSY_TIMEOUT_MS = 2_000
DB_RETRY_BUDGET_S = 10.0

# 限制 WAL 文件自动回收上限为 64 MiB，防止长期运行后日志无限膨胀
JOURNAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024


def run_with_busy_retry[T](
    operation: Callable[[], T],
    *,
    db_path: Path,
    budget_s: float | None = None,
) -> T:
    """对 SQLite 瞬态锁忙执行带随机抖动的有界退避重试，超限后抛出 SessionStorageBusyError"""
    effective_budget = DB_RETRY_BUDGET_S if budget_s is None else budget_s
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


def run_write_tx[T](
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

    return run_with_busy_retry(_attempt, db_path=db_path)


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    """以纯只读 URI 模式打开 SQLite 库，绝不创建文件也不争抢写锁"""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(
        uri,
        uri=True,
        timeout=DB_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    conn.execute(f"PRAGMA busy_timeout = {DB_BUSY_TIMEOUT_MS}")
    return conn


def remove_sqlite_files(db_path: Path) -> None:
    """删除派生 SQLite 数据库文件及其附带的 WAL/SHM 临时文件"""
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        candidate.unlink(missing_ok=True)


def escape_like_prefix(prefix: str) -> str:
    """转义 SQL LIKE 通配符，供路径前缀或子串过滤使用"""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

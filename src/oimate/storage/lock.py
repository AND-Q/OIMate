"""L2 跨进程文件锁与存储并发异常定义"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import random
import re
import sqlite3
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

# 锁文件集中存放在数据目录下的 .locks/ 子目录，不额外污染各业务目录
LOCKS_DIRNAME = ".locks"

# 可直接作为锁文件名的安全会话 ID 模式（不含路径分隔符与前导点号）
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")

# 拿锁后校验 (st_dev, st_ino) 最多重试次数，防御极端情况下锁文件被外部删除替换
_INODE_VERIFY_ATTEMPTS = 3

# SQLite 标准扩展错误码基础值：5=SQLITE_BUSY，6=SQLITE_LOCKED
_SQLITE_BUSY_CODES = frozenset({5, 6})


class SessionStorageError(RuntimeError):
    """存储并发控制与文件锁异常基类"""


class SessionLockError(SessionStorageError):
    """目标会话或内部资源已被其他进程独占锁定"""

    def __init__(
        self,
        message: str,
        *,
        lock_path: Path,
        session_id: str | None = None,
        holder: LockHolder | None = None,
    ) -> None:
        super().__init__(message)
        self.lock_path = lock_path
        self.session_id = session_id
        self.holder = holder


class SessionConflictError(SessionStorageError):
    """数据库层检测到同一会话的序号冲突（UNIQUE 约束兜底拦截）"""


class SessionStorageBusyError(SessionStorageError):
    """SQLite 在重试预算内持续锁忙，绝不将其误判为数据库损坏"""


@dataclass(frozen=True)
class LockHolder:
    """锁文件中记录的当前持有者诊断信息"""

    pid: int | None = None
    owner: str | None = None
    acquired_at: str | None = None

    def format_brief(self) -> str:
        """格式化持有者摘要，供错误提示展示"""
        parts: list[str] = []
        if self.pid is not None:
            parts.append(f"pid={self.pid}")
        if self.owner:
            parts.append(f"owner={self.owner}")
        if self.acquired_at:
            parts.append(f"since {self.acquired_at}")
        return ", ".join(parts)


def is_sqlite_busy_error(exc: BaseException) -> bool:
    """判断 SQLite 异常是否属于瞬态锁忙（SQLITE_BUSY / SQLITE_LOCKED）"""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in _SQLITE_BUSY_CODES:
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def lock_path_for_session(sessions_dir: Path, session_id: str) -> Path:
    """返回指定会话对应的独占锁文件路径，确保任意 session_id 都不会越界或撞名"""
    locks_dir = sessions_dir / LOCKS_DIRNAME
    if _SAFE_SESSION_ID_RE.match(session_id):
        filename = f"session-{session_id}.lock"
    else:
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
        prefix = re.sub(r"[^A-Za-z0-9_-]", "_", session_id)[:24].strip("_") or "id"
        filename = f"session-{prefix}-{digest}.lock"
    return locks_dir / filename


def lock_path_for_internal(base_dir: Path, name: str) -> Path:
    """返回内部协调资源（如 _db_init、_search_index、_notes_index）对应的锁文件路径"""
    return base_dir / LOCKS_DIRNAME / f"_{name}.lock"


def read_lock_holder(lock_path: Path) -> LockHolder | None:
    """尽力读取锁文件中的持有者元数据，文件缺失、半写或非 JSON 时安全返回 None"""
    try:
        raw = lock_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid") if isinstance(data.get("pid"), int) else None
    owner = data.get("owner") if isinstance(data.get("owner"), str) else None
    acquired_at = data.get("acquired_at") if isinstance(data.get("acquired_at"), str) else None
    if pid is None and owner is None and acquired_at is None:
        return None
    return LockHolder(pid=pid, owner=owner, acquired_at=acquired_at)


def _format_lock_error_message(
    lock_path: Path,
    *,
    session_id: str | None,
    holder: LockHolder | None,
) -> str:
    holder_info = holder.format_brief() if holder is not None else ""
    suffix = f" ({holder_info})" if holder_info else ""
    if session_id:
        return (
            f"Session '{session_id}' is currently locked by another process{suffix}. "
            f"Close the other session first, or inspect read-only with: "
            f"oimate trace {session_id}"
        )
    return f"Resource lock '{lock_path.name}' is currently held by another process{suffix}."


class FileLock:
    """基于 POSIX flock 的跨进程独占文件锁，崩溃由内核自动释放且释放时不删除锁文件"""

    def __init__(
        self,
        path: Path,
        *,
        owner: str = "cli",
        session_id: str | None = None,
    ) -> None:
        self.path = path
        self.owner = owner
        self.session_id = session_id
        self._fd: int | None = None

    @property
    def is_locked(self) -> bool:
        """当前实例是否持有锁"""
        return self._fd is not None

    def acquire(self, timeout: float = 0.0) -> FileLock:
        """获取独占锁；timeout=0 时立即失败，timeout>0 时带随机抖动短暂排队重试"""
        if self._fd is not None:
            return self

        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
        deadline = time.monotonic() + max(0.0, timeout)

        while True:
            acquired_fd = self._try_acquire_once(flags)
            if acquired_fd is not None:
                self._fd = acquired_fd
                return self

            remaining = deadline - time.monotonic()
            if timeout <= 0.0 or remaining <= 0.0:
                holder = read_lock_holder(self.path)
                raise SessionLockError(
                    _format_lock_error_message(
                        self.path,
                        session_id=self.session_id,
                        holder=holder,
                    ),
                    lock_path=self.path,
                    session_id=self.session_id,
                    holder=holder,
                )
            time.sleep(min(remaining, random.uniform(0.015, 0.045)))

    def _try_acquire_once(self, flags: int) -> int | None:
        """单次非阻塞加锁并校验 (st_dev, st_ino) 一致性，被占用时返回 None"""
        for _ in range(_INODE_VERIFY_ATTEMPTS):
            fd = os.open(self.path, flags, 0o600)
            try:
                # 兜底确保子进程（shell / MCP）绝不继承锁文件描述符
                os.set_inheritable(fd, False)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                        os.close(fd)
                        return None
                    raise

                # 校验当前持锁 fd 与路径指向同一底层文件，防止锁到已被外部删除的游离 inode
                fd_stat = os.fstat(fd)
                try:
                    path_stat = os.stat(self.path)
                except FileNotFoundError:
                    os.close(fd)
                    continue
                if (fd_stat.st_dev, fd_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
                    os.close(fd)
                    continue

                payload = json.dumps(
                    {
                        "pid": os.getpid(),
                        "owner": self.owner,
                        "acquired_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, payload)
                return fd
            except BaseException:
                with suppress(OSError):
                    os.close(fd)
                raise
        return None

    def release(self) -> None:
        """释放文件锁并关闭描述符，绝不 unlink 锁文件以避免 inode 切换竞态"""
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            with suppress(OSError):
                os.close(fd)

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()

    def __del__(self) -> None:
        # 解释器退出阶段模块全局符号可能已被清理，仅作兜底静默释放
        fd = getattr(self, "_fd", None)
        if fd is None:
            return
        self._fd = None
        with suppress(Exception):
            os.close(fd)

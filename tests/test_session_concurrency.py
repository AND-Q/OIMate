"""测试多进程会话并发写入、同会话独占锁、只读不阻塞与派生索引并发安全"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
from contextlib import closing
from pathlib import Path

import pytest

from oimate import cli
from oimate.session.events import AssistantMessageEvent, SessionStartEvent, UserMessageEvent
from oimate.session.search import SessionSearchIndex
from oimate.session.store import SessionStore, list_sessions
from oimate.storage.lock import (
    LOCKS_DIRNAME,
    FileLock,
    SessionLockError,
    SessionStorageBusyError,
    lock_path_for_session,
)


def _make_start(session_id: str, *, tool_names: list[str] | None = None) -> SessionStartEvent:
    return SessionStartEvent(
        sequence=1,
        session_id=session_id,
        workspace="/tmp/ws",
        model="test-model",
        system_prompt="SYS",
        prefix_hash="deadbeef",
        tool_names=list(tool_names or []),
    )


def _spawn_python(code: str, *, env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(code)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=merged_env,
    )


def test_multiprocess_cold_start_and_concurrent_writes(tmp_path: Path) -> None:
    """8 个独立操作系统进程同时面对空白目录冷启动并并发写入不同会话，事件不丢、不乱序"""
    sessions_dir = tmp_path / "sessions"
    worker_count = 8
    events_per_worker = 25

    worker_script = """
    import sys
    from pathlib import Path
    from oimate.session.events import SessionStartEvent, UserMessageEvent
    from oimate.session.store import SessionStore

    sessions_dir = Path(sys.argv[1])
    sid = sys.argv[2]
    count = int(sys.argv[3])

    with SessionStore.create(sessions_dir, session_id=sid, lock=True, lock_owner="worker") as store:
        store.append(
            SessionStartEvent(
                sequence=1,
                session_id=sid,
                workspace="/tmp/ws",
                model="test-model",
                system_prompt="SYS",
                prefix_hash="h",
            )
        )
        for seq in range(2, count + 1):
            store.append(UserMessageEvent(sequence=seq, content=f"{sid}-msg-{seq}"))
    """

    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                textwrap.dedent(worker_script),
                str(sessions_dir),
                f"20261205-190000-w{idx:04d}",
                str(events_per_worker),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for idx in range(worker_count)
    ]

    for proc in procs:
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, f"worker failed: stdout={stdout!r} stderr={stderr!r}"

    summaries = list_sessions(sessions_dir)
    assert len(summaries) == worker_count
    assert all(s.event_count == events_per_worker for s in summaries)

    for idx in range(worker_count):
        sid = f"20261205-190000-w{idx:04d}"
        reopened = SessionStore.open(sessions_dir, sid)
        assert [ev.sequence for ev in reopened.events] == list(range(1, events_per_worker + 1))

    with closing(sqlite3.connect(sessions_dir / "sessions.db")) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        total_rows = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        assert total_rows == worker_count * events_per_worker


def test_same_session_lock_blocks_writer_allows_readonly_and_releases_on_sigkill(
    tmp_path: Path,
) -> None:
    """进程 A 持有同会话独占锁时，进程 B 写打开立即失败，只读不阻塞，且 SIGKILL 后内核瞬时释锁"""
    sessions_dir = tmp_path / "sessions"
    sid = "20261205-191000-lock01"
    with SessionStore.create(sessions_dir, session_id=sid, lock=True, lock_owner="init") as init_s:
        init_s.append(_make_start(sid))
        init_s.append(UserMessageEvent(sequence=2, content="initial turn"))

    holder_script = f"""
    import sys
    from pathlib import Path
    from oimate.session.store import SessionStore

    store = SessionStore.open(Path({str(sessions_dir)!r}), {sid!r}, lock=True, lock_owner="cli")
    print("LOCKED", flush=True)
    sys.stdin.readline()
    store.close()
    """
    proc = _spawn_python(holder_script)
    try:
        assert proc.stdout is not None
        ready = proc.stdout.readline().strip()
        assert ready == "LOCKED", proc.stderr.read() if proc.stderr else ""

        # 同会话写打开应立即失败并包含持有者 PID、owner 与只读 trace 提示
        with pytest.raises(SessionLockError) as exc_info:
            SessionStore.open(sessions_dir, sid, lock=True, lock_timeout=0.0, lock_owner="cli")
        msg = str(exc_info.value)
        assert f"pid={proc.pid}" in msg
        assert "owner=cli" in msg
        assert f"oimate trace {sid}" in msg
        assert exc_info.value.holder is not None
        assert exc_info.value.holder.pid == proc.pid

        # 只读打开、列举会话与只读翻阅均不被阻塞
        readonly = SessionStore.open(sessions_dir, sid, lock=False)
        assert len(readonly.events) == 2
        assert [s.session_id for s in list_sessions(sessions_dir)] == [sid]
        page = SessionSearchIndex(sessions_dir).read_session(sid)
        assert len(page.entries) == 1

        # 模拟进程被 SIGKILL 强杀：操作系统内核应瞬时释放 flock，无任何僵尸锁
        proc.kill()
        proc.wait(timeout=10)

        with SessionStore.open(sessions_dir, sid, lock=True, lock_owner="recovery") as recovered:
            assert recovered.is_locked
            recovered.append(UserMessageEvent(sequence=3, content="after crash"))
        assert len(SessionStore.open(sessions_dir, sid).events) == 3
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_lock_timeout_waits_then_reads_latest_events_after_handoff(tmp_path: Path) -> None:
    """lock_timeout>0 排队拿锁成功后，必须看到前一个进程释放前刚写入的最新事件（先锁后读）"""
    sessions_dir = tmp_path / "sessions"
    sid = "20261205-191500-handoff"
    with SessionStore.create(sessions_dir, session_id=sid, lock=True, lock_owner="cli") as init_s:
        init_s.append(_make_start(sid))

    writer_script = f"""
    import time
    from pathlib import Path
    from oimate.session.events import UserMessageEvent, AssistantMessageEvent
    from oimate.session.store import SessionStore

    with SessionStore.open(Path({str(sessions_dir)!r}), {sid!r}, lock=True, lock_owner="cli") as s:
        print("LOCKED", flush=True)
        time.sleep(0.25)
        s.append(UserMessageEvent(sequence=s.next_sequence(), content="from proc A"))
        s.append(AssistantMessageEvent(sequence=s.next_sequence(), content="reply A"))
    """
    proc = _spawn_python(writer_script)
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "LOCKED"

        # 等待进程 A 释放后自动接管，直接看到进程 A 刚写入的第 2、3 条事件
        with SessionStore.open(
            sessions_dir,
            sid,
            lock=True,
            lock_timeout=5.0,
            lock_owner="im",
        ) as handed:
            assert [ev.sequence for ev in handed.events] == [1, 2, 3]
            handed.append(UserMessageEvent(sequence=handed.next_sequence(), content="from proc B"))
        proc.wait(timeout=10)
        assert proc.returncode == 0
        assert [ev.sequence for ev in SessionStore.open(sessions_dir, sid).events] == [1, 2, 3, 4]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_lock_fd_not_inherited_by_child_subprocess_cloexec(tmp_path: Path) -> None:
    """持锁期间派生的子进程不得继承锁 fd（O_CLOEXEC），父进程释放后即使子进程存活也能立即重加锁"""
    sessions_dir = tmp_path / "sessions"
    sid = "20261205-192000-cloexec"
    store = SessionStore.create(sessions_dir, session_id=sid, lock=True, lock_owner="cli")
    assert store._lock is not None
    assert store._lock._fd is not None
    assert os.get_inheritable(store._lock._fd) is False

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2.0)"])
    try:
        # 释放父进程锁后，子进程仍在运行，但锁必须已立即释放
        store.close()
        assert not store.is_locked
        with SessionStore.create(
            sessions_dir,
            session_id=sid,
            lock=True,
            lock_timeout=0.0,
            lock_owner="next",
        ) as second:
            assert second.is_locked
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)


def test_lock_path_sanitization_release_keeps_file_and_reload(tmp_path: Path) -> None:
    """验证锁路径防越界、释锁保留文件、open 失败自动释锁与 reload 刷新"""
    sessions_dir = tmp_path / "sessions"
    tricky_path = lock_path_for_session(sessions_dir, "../escape/../../bad")
    assert tricky_path.parent == sessions_dir / LOCKS_DIRNAME

    # 打开不存在的会话失败时，不能残留锁
    with pytest.raises(FileNotFoundError):
        SessionStore.open(sessions_dir, "missing-session", lock=True, lock_owner="cli")
    with SessionStore.create(sessions_dir, session_id="missing-session", lock=True) as created:
        created.append(_make_start("missing-session"))
        lock_file = lock_path_for_session(sessions_dir, "missing-session")
        assert lock_file.is_file()
    # 释放后故意保留锁文件不 unlink，防 inode 切换竞态
    assert lock_file.is_file()

    # reload 应同步其他写入者新增的事件
    reader = SessionStore.open(sessions_dir, "missing-session", lock=False)
    assert len(reader.events) == 1
    with SessionStore.open(sessions_dir, "missing-session", lock=True) as writer:
        writer.append(UserMessageEvent(sequence=2, content="added later"))
    reloaded = reader.reload()
    assert [ev.sequence for ev in reloaded] == [1, 2]
    assert reader.next_sequence() == 3


@pytest.mark.asyncio
async def test_cli_resume_fails_fast_before_mcp_while_trace_stays_unblocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """会话被占用时 resume 在启动 MCP 前报 SessionLockError，而 trace 保持只读畅通"""
    home = tmp_path / ".oimate"
    sessions_dir = home / "sessions"
    sid = "20261205-192500-clilock"
    with SessionStore.create(sessions_dir, session_id=sid, lock=True, lock_owner="init") as s:
        s.append(_make_start(sid, tool_names=["read_file", "mcp__demo__ping"]))
        s.append(UserMessageEvent(sequence=2, content="hello"))

    monkeypatch.setenv("OIMATE_HOME", str(home))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    mcp_started = False

    async def _fail_if_mcp_started(_self: object) -> list[object]:
        nonlocal mcp_started
        mcp_started = True
        return []

    monkeypatch.setattr(cli.McpManager, "start_all", _fail_if_mcp_started)

    # 持有该会话独占锁，模拟另一个终端正在运行
    with SessionStore.open(sessions_dir, sid, lock=True, lock_owner="cli"):
        with pytest.raises(SessionLockError, match="currently locked"):
            await cli._run_async(cli.parse_args(["resume", sid]))
        assert mcp_started is False

        # 同时间 oimate trace 与 oimate sessions 均可无锁只读执行
        assert await cli._run_async(cli.parse_args(["trace", sid])) == 0
        assert await cli._run_async(cli.parse_args(["sessions"])) == 0


def test_sqlite_busy_never_misclassified_as_corruption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLITE_BUSY 超限时必须抛 SessionStorageBusyError，绝不误判为库损坏或删库重建索引"""
    import oimate.session.search as search_mod
    import oimate.session.store as store_mod
    import oimate.storage.sqlite as sqlite_mod

    sessions_dir = tmp_path / "sessions"
    sid = "20261205-193000-busy01"
    with SessionStore.create(sessions_dir, session_id=sid, lock=True) as s:
        s.append(_make_start(sid))
        s.append(UserMessageEvent(sequence=2, content="keep my index intact"))

    index = SessionSearchIndex(sessions_dir)
    initial_stats = index.sync()
    assert initial_stats.messages_indexed == 1

    # 缩短测试等待窗口，快速验证锁忙分支
    monkeypatch.setattr(sqlite_mod, "DB_BUSY_TIMEOUT_MS", 50)
    monkeypatch.setattr(sqlite_mod, "DB_RETRY_BUDGET_S", 0.15)
    monkeypatch.setattr(store_mod, "DB_BUSY_TIMEOUT_MS", 50)
    monkeypatch.setattr(search_mod, "DB_BUSY_TIMEOUT_MS", 50)

    # 1) 外部独占事务锁住 sessions.db，append 应报 SessionStorageBusyError（而非损坏）
    blocker_db = sqlite3.connect(sessions_dir / "sessions.db", isolation_level=None)
    try:
        blocker_db.execute("BEGIN EXCLUSIVE")
        writer = SessionStore.open(sessions_dir, sid, lock=False)
        with pytest.raises(SessionStorageBusyError):
            writer.append(UserMessageEvent(sequence=3, content="blocked"))
    finally:
        blocker_db.execute("ROLLBACK")
        blocker_db.close()

    # 先写入一条新事件让 search_index.db 的 sync 确实需要进入写事务
    with SessionStore.open(sessions_dir, sid, lock=True) as s:
        s.append(UserMessageEvent(sequence=3, content="new event waiting for index"))

    # 2) 外部独占事务锁住 search_index.db，sync 应报 SessionStorageBusyError 且绝不删库
    inode_before = os.stat(index.index_db).st_ino
    blocker_idx = sqlite3.connect(index.index_db, isolation_level=None)
    try:
        blocker_idx.execute("BEGIN EXCLUSIVE")
        with pytest.raises(SessionStorageBusyError):
            index.sync()
    finally:
        blocker_idx.execute("ROLLBACK")
        blocker_idx.close()

    # 解锁后原有索引文件未被删除替换，且增量同步能补齐新消息
    assert os.stat(index.index_db).st_ino == inode_before
    resp = index.search("intact")
    assert len(resp.hits) == 1
    assert resp.hits[0].session_id == sid
    resp_new = index.search("waiting")
    assert len(resp_new.hits) == 1


def test_search_index_multiprocess_sync_rebuild_and_concurrent_search(tmp_path: Path) -> None:
    """多进程同时触发 sync、in-place rebuild 与 search 时不报错、不重复计数且有效库不换 inode"""
    sessions_dir = tmp_path / "sessions"
    session_count = 5
    turns_per_session = 2  # 每会话 2 user + 2 assistant = 4 条索引消息

    for idx in range(session_count):
        sid = f"20261205-194000-idx{idx:02d}"
        with SessionStore.create(sessions_dir, session_id=sid, lock=True) as s:
            s.append(_make_start(sid))
            for turn in range(turns_per_session):
                s.append(
                    UserMessageEvent(
                        sequence=s.next_sequence(),
                        content=f"讨论 alpha 方案 session {idx} turn {turn}",
                    )
                )
                s.append(
                    AssistantMessageEvent(
                        sequence=s.next_sequence(),
                        content=f"已记录 alpha 结论 {idx}-{turn}",
                    )
                )

    # 先初始化有效索引库并记录其 inode，验证后续并发 rebuild 原地覆写不删除文件
    index = SessionSearchIndex(sessions_dir)
    index.sync()
    inode_before = os.stat(index.index_db).st_ino

    worker_script = """
    import sys
    from pathlib import Path
    from oimate.session.search import SessionSearchIndex

    sessions_dir = Path(sys.argv[1])
    mode = sys.argv[2]
    idx = SessionSearchIndex(sessions_dir)

    if mode == "search":
        for _ in range(5):
            res = idx.search("alpha", limit=10)
            assert len(res.hits) == 5, f"expected 5 hits, got {len(res.hits)}"
    elif mode == "rebuild":
        for _ in range(3):
            stats = idx.rebuild()
            assert stats.sessions_indexed == 5
            assert stats.messages_indexed == 20
    elif mode == "list":
        for _ in range(5):
            items = idx.list_recent(limit=10)
            assert len(items) == 5
    """

    modes = ["search", "search", "search", "rebuild", "rebuild", "list"]
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", textwrap.dedent(worker_script), str(sessions_dir), mode],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for mode in modes
    ]

    for mode, proc in zip(modes, procs, strict=True):
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, f"{mode} worker failed: stdout={stdout!r} stderr={stderr!r}"

    # 校验有效索引库原地重建未替换文件且每会话 message_count 精确等于 4（无重复累加）
    assert os.stat(index.index_db).st_ino == inode_before
    items = index.list_recent(limit=10)
    assert len(items) == session_count
    assert all(item.message_count == turns_per_session * 2 for item in items)


def test_file_lock_preserves_file_and_detects_missing_holder(tmp_path: Path) -> None:
    """空锁文件或损坏元数据下，竞争失败仍应稳定抛出 SessionLockError"""
    lock_file = tmp_path / ".locks" / "custom.lock"
    lock_a = FileLock(lock_file, owner="alpha")
    lock_a.acquire()
    try:
        # 人为把锁文件写坏为非 JSON，验证另一个竞争者不会在解析元数据时崩溃
        lock_file.write_text("{broken json", encoding="utf-8")
        lock_b = FileLock(lock_file, owner="beta")
        with pytest.raises(SessionLockError) as exc_info:
            lock_b.acquire(timeout=0.0)
        assert exc_info.value.holder is None
    finally:
        lock_a.release()
    assert lock_file.is_file()

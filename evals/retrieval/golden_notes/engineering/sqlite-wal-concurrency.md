# SQLite WAL 多进程并发备忘

最后更新：2026-10-08

## 为什么选 SQLite 而不是 PostgreSQL

个人本地优先应用的核心诉求是零运维、单文件可拷贝备份。SQLite 开启 `WAL` 模式后支持多读单写，非常适合 CLI、飞书常驻守护进程与 Cron 共享同一份事件库。

## 关键 PRAGMA 配置

```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;
PRAGMA busy_timeout = 2000;
PRAGMA journal_size_limit = 67108864;
```

### 写锁与竞态处理

- 写事务统一走显式 `BEGIN IMMEDIATE ... COMMIT`，避免读事务升级写锁时直接抛出 `SQLITE_BUSY`。
- 同一会话的独占写权限使用 POSIX `fcntl.flock(LOCK_EX | LOCK_NB)` 加 `O_CLOEXEC`，防止子进程继承文件描述符导致锁无法释放。

## 常见报错排查

### `database is locked`

如果同时在终端 `resume` 和飞书单聊发送消息，且锁超时设置为 0，会立即提示会话被占用并打印持有者 PID，此时可改用只读命令 `oimate trace <session_id>` 排查。

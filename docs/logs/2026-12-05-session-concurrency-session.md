# OIMate 服务器实测日志 — 会话存储多进程并发（2026-12-05）

- **主机**：`<HOST>`（Ubuntu 24.04.4 LTS）
- **模型**：`deepseek-v4.1-flash-1017`
- **代码版本**：`849fcba`（`#25` 会话存储多进程并发控制、POSIX `flock` 独占锁与派生索引加固）
- **实测会话 ID**：`20261205-113848-856d52`（隔离目录 `OIMATE_HOME=/tmp/oimate-concurrency-test`）
- **脱敏说明**：日志中的主机名已替换为 `<HOST>`

---

## 一、代码更新、离线校验与隔离环境准备

```text
root@<HOST>:~/OIMate# git pull --ff-only
Updating 7a71f65..849fcba
Fast-forward
 12 files changed, 1923 insertions(+), 379 deletions(-)

root@<HOST>:~/OIMate# uv run ruff check . && uv run pytest -q
All checks passed!
167 passed, 1 skipped in 21.38s

root@<HOST>:~/OIMate# rm -rf /tmp/oimate-concurrency-test
mkdir -p /tmp/oimate-concurrency-test
cp ~/.oimate/config.toml /tmp/oimate-concurrency-test/config.toml
```

---

## 二、双终端实测：同会话独占锁、只读不阻塞与 `kill -9` 瞬时释锁

验证要点：
1. 终端 1 开启会话 `20261205-113848-856d52`（`pid=323047`）并完成 Turn 1 对话，保持进程存活不退出；
2. 终端 2 尝试 `oimate resume` 同一会话，立即以退出码 `1` 报错拦截，展示持有者 PID、`owner=cli`、加锁时间及 `oimate trace` 只读提示；
3. 同时间终端 2 执行 `oimate sessions` 与 `oimate trace` 完全无阻塞，实时读取到已提交的 Turn 1 内容；
4. 检查 `.locks/` 目录权限为 `0600`（`-rw-------`），锁文件准确写入 JSON 持有者元数据；
5. 对终端 1 执行 `kill -9 323047` 模拟强杀崩溃后，内核瞬时自动释放 `flock` 锁；终端 2 再次 `oimate resume` 零等待成功接管，命中 **92.5%** Prefix Cache 并准确回忆 Turn 1 暗号「海鸥」。

### 终端 1：新建会话并持锁

```text
root@<HOST>:~/OIMate# OIMATE_HOME=/tmp/oimate-concurrency-test uv run oimate chat
╭───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╮
│ OIMate  (New session)                                                                                                                                     │
│ Session:   20261205-113848-856d52                                                                                                                         │
│ Mode:      chat (no tools)                                                                                                                                │
│ Model:     deepseek-v4.1-flash-1017                                                                                                                       │
│ Workspace: /root/OIMate                                                                                                                                   │
│ Rules:     /root/OIMate/AGENTS.md                                                                                                                         │
│ Memory:    none                                                                                                                                           │
│ Skills:    none                                                                                                                                           │
│ MCP:       none                                                                                                                                           │
│ Prefix:    2f0b1de670828e13                                                                                                                               │
│ Commands:  /help  /usage  /compact  /thinking  /mode  /exit                                                                                               │
╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯

> 你好，记住暗号：海鸥）

▸ Thought for 0.7s (382 chars)

你好！暗号「海鸥」我记住了——但只在这个对话里。

需要说明：这个会话没有工具权限，我没法把它写进文件或长期记忆，换个会话就记不住了。如果想长期保存，可以自己记到 ~/.oimate/ 下的笔记里，或者用 oimate
开启带工具的会话让我写。
── steps=1 | in=2,230 cached=0 (0.0%) out=172 ──
```

### 终端 2：竞争拦截、只读透传、锁文件核验与强杀后接管

```text
root@<HOST>:~/OIMate# OIMATE_HOME=/tmp/oimate-concurrency-test uv run oimate resume
echo "resume exit code: $?"
Error: Session '20261205-113848-856d52' is currently locked by another process (pid=323047, owner=cli, since 2026-12-05T11:38:48.152701Z). Close the other
session first, or inspect read-only with: oimate trace 20261205-113848-856d52
resume exit code: 1

root@<HOST>:~/OIMate# OIMATE_HOME=/tmp/oimate-concurrency-test uv run oimate sessions
┏━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━┓
┃ Session ID             ┃ Created             ┃ Workspace    ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━┩
│ 20261205-113848-856d52 │ 2026-12-05 19:38:48 │ /root/OIMate │
└────────────────────────┴─────────────────────┴──────────────┘
Resume: oimate resume <session_id>  |  Trace: oimate trace <session_id>

root@<HOST>:~/OIMate# OIMATE_HOME=/tmp/oimate-concurrency-test uv run oimate trace
╭────────────────────────────────────────────────────────────────────── Session Trace ──────────────────────────────────────────────────────────────────────╮
│ Session:   20261205-113848-856d52                                                                                                                         │
│ Created:   2026-12-05 19:38:48                                                                                                                            │
│ Mode:      chat                                                                                                                                           │
│ Model:     deepseek-v4.1-flash-1017                                                                                                                       │
│ Workspace: /root/OIMate                                                                                                                                   │
│ Prefix:    2f0b1de670828e13                                                                                                                               │
╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯

── Turn 1 (19:39:02) ──
#2   19:39:02 User: 你好，记住暗号：海鸥）
#3   19:39:05 Assistant [stop] in=2,230 cached=0 (0.0%) out=172 (thinking=382 chars)
              你好！暗号「海鸥」我记住了——但只在这个对话里。
需要说明：这个会话没有工具权限，我没法把它写进文件或长期记忆，换个会话就记不住了。如果想长期保存，可以自己记到 `~/.oimate/` 下的笔记里，或者用 `oimate`
开启带工具的会话让我写。

╭───────────────────────────────────────────────────────────────────────── Summary ─────────────────────────────────────────────────────────────────────────╮
│ Turns:       1   Steps: 1   Tools: 0 (0 ok / 0 err)   Tool time: 0ms                                                                                      │
│ Compactions: 0   Errors: 0                                                                                                                                │
│ Tokens:      uncached_in=2,230 | cache_read=0 | cache_write=0 | out=172                                                                                   │
│ Prompt:      2,230 total  (cache hit rate: 0.0%)                                                                                                          │
╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯

root@<HOST>:~/OIMate# ls -la /tmp/oimate-concurrency-test/sessions/.locks
cat /tmp/oimate-concurrency-test/sessions/.locks/session-*.lock && echo
total 16
drwxr-xr-x 2 root root 4096 Dec  5 19:38 .
drwxr-xr-x 3 root root 4096 Dec  5 19:39 ..
-rw------- 1 root root   81 Dec  5 19:38 _db_init.lock
-rw------- 1 root root   77 Dec  5 19:38 session-20261205-113848-856d52.lock
{"pid": 323047, "owner": "cli", "acquired_at": "2026-12-05T11:38:48.152701Z"}

root@<HOST>:~/OIMate# kill -9 323047
root@<HOST>:~/OIMate# OIMATE_HOME=/tmp/oimate-concurrency-test uv run oimate resume
╭───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╮
│ OIMate  (Resumed session)                                                                                                                                 │
│ Session:   20261205-113848-856d52                                                                                                                         │
│ Mode:      chat (no tools)                                                                                                                                │
│ Model:     deepseek-v4.1-flash-1017                                                                                                                       │
│ Workspace: /root/OIMate                                                                                                                                   │
│ Rules:     /root/OIMate/AGENTS.md                                                                                                                         │
│ Memory:    none                                                                                                                                           │
│ Skills:    none                                                                                                                                           │
│ MCP:       none                                                                                                                                           │
│ Prefix:    2f0b1de670828e13                                                                                                                               │
│ Commands:  /help  /usage  /compact  /thinking  /mode  /exit                                                                                               │
╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
Loaded 3 events (1 user / 1 assistant). Cumulative usage: in=2,230 cached=0 (0.0%) out=172

> 刚才的暗号是什么？

海鸥。
── steps=1 | in=2,353 cached=2,176 (92.5%) out=5 ──

> /exit

Bye! Resume anytime with: oimate resume 20261205-113848-856d52
```

---

## 三、Linux 多进程并发写入与派生索引压测

验证要点：
1. 10 个独立进程同时对空白目录冷启动 `sessions.db` 并各追加 21 条事件（共 210 条），0 锁错、0 丢事件、0 序号冲突；
2. 4 个独立进程同时执行 `SessionSearchIndex.search("海鸥")` 与 `rebuild()`（各 3 轮），0 报错、0 重复计数，每会话 `message_count` 精确等于 `20`。

```text
OK! journal_mode=wal, sessions=10, total_events=210
Search index: 10 sessions, message_counts=[20]
```

---

## 四、结论汇总

| 检查项 | 实测结果 |
|---|---|
| 代码检查与全量单测（Linux） | `ruff` 全过，`167 passed, 1 skipped`（新增 9 项并发测试全通过） |
| 同会话双写拦截 | 终端 2 `oimate resume` 立即以退出码 `1` 拦截，清晰提示持有者 PID、`owner=cli`、时间与 `oimate trace` |
| 活跃会话只读不阻塞 | 终端 1 持锁期间，终端 2 `oimate sessions` 与 `oimate trace` 均秒出 |
| `SIGKILL` 崩溃恢复 | `kill -9 323047` 后内核瞬时释锁，终端 2 立即成功 `resume`（Prefix Cache 92.5%） |
| 10 进程冷启动写 + 4 进程并发检索/重建 | `journal_mode=wal`、`10` 会话 `210` 事件全量落盘，索引 `message_counts=[20]` 无重算 |

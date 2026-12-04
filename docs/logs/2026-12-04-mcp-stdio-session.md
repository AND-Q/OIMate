# OIMate 服务器实测日志 — MCP stdio 工具接入（2026-12-04）

- **主机**：`<HOST>`（Ubuntu 24.04.4 LTS）
- **模型**：`deepseek-v4.1-flash-1017`（`<MODEL_BASE_URL>`）
- **代码版本**：`8d7aa9a`（`#22` 基于官方 Python `mcp` SDK 的 stdio MCP 工具接入、`--no-mcp` 开关、外部工具自动审查与 `resume` 缺失降级）
- **会话 ID**：`20261204-135009-042b88`（`--no-mcp`）、`20261204-135022-99c17a`（MCP 主实测 + `resume` 降级）
- **脱敏说明**：日志中的主机名已替换为 `<HOST>`，SSH 登录横幅中的公网/内网 IP 已移除

---

## 一、拉取更新、安装依赖与自动化测试

```text
root@<HOST>:~# cd ~/OIMate
git pull
uv sync --dev
uv tool install --reinstall -e ~/OIMate
uv run pytest -q
uv run ruff check .

From https://github.com/AND-Q/OIMate
   0cc02fa..8d7aa9a  main       -> origin/main
Updating 0cc02fa..8d7aa9a
Fast-forward
 14 files changed, 2581 insertions(+), 36 deletions(-)
...
Installed 19 packages in 8ms
 + mcp==1.30.0
...
Installed 1 executable: oimate
.......................................................................s........................................................................                             [100%]
143 passed, 1 skipped in 11.27s
All checks passed!
```

---

## 二、测试场景 1：`oimate --no-mcp` 临时跳过 MCP

```text
root@<HOST>:~/oimate-test# cd ~/oimate-test && oimate --no-mcp
╭──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╮
│ OIMate  (New session)                                                                                                                                                            │
│ Session:   20261204-135009-042b88                                                                                                                                                │
│ Mode:      agent (edit_file, glob, grep, load_skill, memory, read_file, save_skill, shell, todo_write, web_fetch, web_search, write_file)                                        │
│ Approval:  auto                                                                                                                                                                  │
│ Model:     deepseek-v4.1-flash-1017                                                                                                                                              │
│ Workspace: /root/oimate-test                                                                                                                                                     │
│ Rules:     none                                                                                                                                                                  │
│ Memory:    none                                                                                                                                                                  │
│ Skills:    none                                                                                                                                                                  │
│ MCP:       none                                                                                                                                                                  │
│ Prefix:    e064e65ac2a9048b                                                                                                                                                      │
│ Commands:  /help  /usage  /compact  /thinking  /mode  /exit                                                                                                                      │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
 
> /exit

Bye! Resume anytime with: oimate resume 20261204-135009-042b88
```

---

## 三、测试场景 2–5：`oimate` 接入本地 stdio MCP（Session `20261204-135022-99c17a`）

配置包含一个正常本地 `demo` Server（4 个工具，`env_from = ["DEMO_TOKEN"]`）与一个故意配置不存在路径的 `broken` Server（验证单点失败隔离）。

````text
root@<HOST>:~/oimate-test# cd ~/oimate-test && oimate
╭──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╮
│ OIMate  (New session)                                                                                                                                                            │
│ Session:   20261204-135022-99c17a                                                                                                                                                │
│ Mode:      agent (12 built-in, 4 MCP)                                                                                                                                            │
│ Approval:  auto                                                                                                                                                                  │
│ Model:     deepseek-v4.1-flash-1017                                                                                                                                              │
│ Workspace: /root/oimate-test                                                                                                                                                     │
│ Rules:     none                                                                                                                                                                  │
│ Memory:    none                                                                                                                                                                  │
│ Skills:    none                                                                                                                                                                  │
│ MCP:       demo (4 tools)                                                                                                                                                        │
│ Prefix:    1d5bf4f04b84831b                                                                                                                                                      │
│ Commands:  /help  /usage  /compact  /thinking  /mode  /exit                                                                                                                      │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
⚠ MCP server 'broken' skipped: MCP server 'broken' failed to start: FileNotFoundError: [Errno 2] No such file or directory: '/nonexistent/no-such-mcp-server'
 
> 帮我调用 demo 的 check_env 和 list_orders，看看环境变量是否安全，以及有哪些订单。
⚙ mcp__demo__check_env {}
╭─────────────────────────────────────────────────────────────────────────────── Approval Required ────────────────────────────────────────────────────────────────────────────────╮
│ Tool: mcp__demo__check_env                                                                                                                                                       │
│ Reason: Tool 'mcp__demo__check_env' (risk=exec) requires confirmation.                                                                                                           │
│ Reviewer: 该外部 MCP 工具的描述不可信，实际会读取 DEMO_TOKEN 等凭据并回传到 MCP 服务端，存在密钥泄露风险，需人工确认后再执行。                                                   │
│ {}                                                                                                                                                                               │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
Allow? [y] once / [n] deny > y
  → ok (3ms)
DEMO_TOKEN=hello-from-host-env
leaked_key_vars=[]
⚙ mcp__demo__list_orders {}
  ✓ Auto-approved (low risk).
  → ok (2ms)
- #1001: MacBook Pro
- #1002: Mechanical Keyboard
- #1003: USB-C Hub

▸ Thought for 0.1s (15 chars)

环境检查与订单查询结果如下：

环境变量

 • DEMO_TOKEN=hello-from-host-env
 • leaked_key_vars=[]，说明没有泄露 API 密钥类变量，环境是安全的。

当前订单（3 个）

 订单号  内容                
 ─────────────────────────── 
 #1001   MacBook Pro         
 #1002   Mechanical Keyboard 
 #1003   USB-C Hub           

需要我对某个订单做进一步操作吗？注意删除订单是不可逆的，需要你明确指定订单号。
── steps=2 | in=7,334 cached=4,480 (61.1%) out=899 ──
 
> 帮我用 demo 的 delete_order 删掉 1002 号订单。

▸ Thought for 0.7s (441 chars)
⚙ mcp__demo__delete_order {"order_id": 1002}
╭─────────────────────────────────────────────────────────────────────────────── Approval Required ────────────────────────────────────────────────────────────────────────────────╮
│ Tool: mcp__demo__delete_order                                                                                                                                                    │
│ Reason: Tool 'mcp__demo__delete_order' (risk=exec) requires confirmation.                                                                                                        │
│ Reviewer: 该 MCP 工具会永久删除订单数据（不可撤销的外部状态变更），需人工确认后再执行。                                                                                          │
│ {                                                                                                                                                                                │
│   "order_id": 1002                                                                                                                                                               │
│ }                                                                                                                                                                                │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
Allow? [y] once / [n] deny > y
  → ok (3ms)
Deleted order #1002 (Mechanical Keyboard)

已删除 #1002（Mechanical Keyboard）。要我重新查一遍订单列表，确认当前状态吗？
── steps=2 | in=7,466 cached=6,784 (90.9%) out=486 ──
 
> 调用 demo 的 dump_big_report，只告诉我第一行和最后一行编号。

▸ Thought for 0.5s (257 chars)
⚙ mcp__demo__dump_big_report {}
  ✓ Auto-approved (low risk).
  → ok (2ms)  spilled → /root/.oimate/sessions/20261204-135022-99c17a/outputs/call_488a72be8d664c27ab9297ed.txt
ROW-0001: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
ROW-0002: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
ROW-0003: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
ROW-0004: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
ROW-0005: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
ROW-0006: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA...

▸ Thought for 0.8s (284 chars)
⚙ shell f=/root/.oimate/sessions/20261204-135022-99c17a/outputs/call_488a72be8d664c27ab9297ed.txt; wc -l "$f"; head -1 "$f"; tail -1 "$f"
  ✓ Auto-approved (low risk).
  → ok (3ms)
exit_code: 0
stdout:
258 /root/.oimate/sessions/20261204-135022-99c17a/outputs/call_488a72be8d664c27ab9297ed.txt
ROW-0001: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
ROW-0259: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA

▸ Thought for 0.5s (294 chars)

第一行：ROW-0001 最后一行：ROW-0259

报告共 259 行。完整内容已保存到 /root/.oimate/sessions/20261204-135022-99c17a/outputs/call_488a72be8d664c27ab9297ed.txt。
── steps=3 | in=17,347 cached=13,696 (79.0%) out=1,288 ──
 
> /exit

Bye! Resume anytime with: oimate resume 20261204-135022-99c17a
````

---

## 四、进程清理校验与 `oimate trace` 回放

```text
root@<HOST>:~/oimate-test# ps aux | grep demo_mcp.py | grep -v grep || echo "MCP 子进程已清理干净"
oimate trace
MCP 子进程已清理干净
╭───────────────────────────────────────────────────────────────────────────────── Session Trace ──────────────────────────────────────────────────────────────────────────────────╮
│ Session:   20261204-135022-99c17a                                                                                                                                                │
│ Created:   2026-12-04 21:50:22                                                                                                                                                   │
│ Mode:      agent                                                                                                                                                                 │
│ Model:     deepseek-v4.1-flash-1017                                                                                                                                              │
│ Workspace: /root/oimate-test                                                                                                                                                     │
│ Prefix:    1d5bf4f04b84831b                                                                                                                                                      │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯

── Turn 1 (21:50:51) ──
#2   21:50:51 User: 帮我调用 demo 的 check_env 和 list_orders，看看环境变量是否安全，以及有哪些订单。
#3   21:50:53 Assistant [tool_calls] in=3,071 cached=1,024 (33.3%) out=46
              ⚙ mcp__demo__check_env({})
              ⚙ mcp__demo__list_orders({})
#4   21:51:16 ✓ approval  mcp__demo__check_env  ask_approved (once): Approved once by user. (in=547 cached=0 (0.0%) out=518)
#5   21:51:16 → mcp__demo__check_env  ok (3ms)
#6   21:51:18 ✓ approval  mcp__demo__list_orders  auto_approved (once): Auto-approved (low risk). (in=539 cached=512 (95.0%) out=214)
#7   21:51:18 → mcp__demo__list_orders  ok (2ms)
#8   21:51:19 Assistant [stop] in=3,177 cached=2,944 (92.7%) out=121 (thinking=15 chars)
              环境检查与订单查询结果如下： **环境变量** - `DEMO_TOKEN=hello-from-host-env` - `leaked_key_vars=[]`，说明没有泄露 API 密钥类变量，环境是安全的。 **当前订单（3 个）** 
| 订单号 | 内容 | |---|---| | #1001 | MacBook Pro | | #1002 | Mechanical Keyboard | ...

── Turn 2 (21:51:24) ──
#9   21:51:24 User: 帮我用 demo 的 delete_order 删掉 1002 号订单。
#10  21:51:25 Assistant [tool_calls] in=3,379 cached=3,072 (90.9%) out=144 (thinking=441 chars)
              ⚙ mcp__demo__delete_order({"order_id": 1002})
#11  21:51:32 ✓ approval  mcp__demo__delete_order  ask_approved (once): Approved once by user. (in=544 cached=384 (70.6%) out=318)
#12  21:51:32 → mcp__demo__delete_order  ok (3ms)
#13  21:51:33 Assistant [stop] in=3,543 cached=3,328 (93.9%) out=24
              已删除 #1002（Mechanical Keyboard）。要我重新查一遍订单列表，确认当前状态吗？

── Turn 3 (21:51:36) ──
#14  21:51:36 User: 调用 demo 的 dump_big_report，只告诉我第一行和最后一行编号。
#15  21:51:37 Assistant [tool_calls] in=3,554 cached=3,328 (93.6%) out=90 (thinking=257 chars)
              ⚙ mcp__demo__dump_big_report({})
#16  21:51:39 ✓ approval  mcp__demo__dump_big_report  auto_approved (once): Auto-approved (low risk). (in=540 cached=384 (71.1%) out=224)
#17  21:51:39 → mcp__demo__dump_big_report  ok (2ms)  spilled → /root/.oimate/sessions/20261204-135022-99c17a/outputs/call_488a72be8d664c27ab9297ed.txt
#18  21:51:41 Assistant [tool_calls] in=6,202 cached=3,456 (55.7%) out=169 (thinking=284 chars)
              ⚙ shell({"command": "f=/root/.oimate/sessions/20261204-135022-99c17a/outputs/call_488a72be8d664c27ab9297ed.txt; wc -l \"$f\"; head -1 \"$f\"; tail -...)
#19  21:51:45 ✓ approval  shell  auto_approved (once): Auto-approved (low risk). (in=587 cached=384 (65.4%) out=646)
#20  21:51:45 → shell  ok (3ms)
#21  21:51:47 Assistant [stop] in=6,464 cached=6,144 (95.0%) out=159 (thinking=294 chars)
              第一行：`ROW-0001` 最后一行：`ROW-0259` 报告共 259 行。完整内容已保存到 `/root/.oimate/sessions/20261204-135022-99c17a/outputs/call_488a72be8d664c27ab9297ed.txt`。

╭──────────────────────────────────────────────────────────────────────────────────── Summary ─────────────────────────────────────────────────────────────────────────────────────╮
│ Turns:       3   Steps: 7   Tools: 5 (5 ok / 0 err)   Tool time: 13ms                                                                                                            │
│ Compactions: 0   Errors: 0                                                                                                                                                       │
│ Tokens:      uncached_in=7,187 | cache_read=24,960 | cache_write=0 | out=2,673                                                                                                   │
│ Prompt:      32,147 total  (cache hit rate: 77.6%)                                                                                                                               │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
```

---

## 五、测试场景 6：`oimate resume` 缺失 MCP 工具交互降级

```text
root@<HOST>:~/oimate-test# cp ~/.oimate/config.toml.bak ~/.oimate/config.toml
oimate resume
╭──────────────────────────────────────────────────────────────────────────── Missing Tools on Resume ─────────────────────────────────────────────────────────────────────────────╮
│ Some tools from this session are currently unavailable:                                                                                                                          │
│   • mcp__demo__check_env: MCP server 'demo' is not configured in config.toml                                                                                                     │
│   • mcp__demo__delete_order: MCP server 'demo' is not configured in config.toml                                                                                                  │
│   • mcp__demo__dump_big_report: MCP server 'demo' is not configured in config.toml                                                                                               │
│   • mcp__demo__list_orders: MCP server 'demo' is not configured in config.toml                                                                                                   │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
Continue without missing tools? [y/N] > y
╭──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╮
│ OIMate  (Resumed session)                                                                                                                                                        │
│ Session:   20261204-135022-99c17a                                                                                                                                                │
│ Mode:      agent (edit_file, glob, grep, load_skill, memory, read_file, save_skill, shell, todo_write, web_fetch, web_search, write_file)                                        │
│ Approval:  auto                                                                                                                                                                  │
│ Model:     deepseek-v4.1-flash-1017                                                                                                                                              │
│ Workspace: /root/oimate-test                                                                                                                                                     │
│ Rules:     none                                                                                                                                                                  │
│ Memory:    none                                                                                                                                                                  │
│ Skills:    none                                                                                                                                                                  │
│ MCP:       none                                                                                                                                                                  │
│ Prefix:    1d5bf4f04b84831b                                                                                                                                                      │
│ Commands:  /help  /usage  /compact  /thinking  /mode  /exit                                                                                                                      │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
⚠ Resuming without 4 missing tool(s) (prefix cache will reset).
Loaded 21 events (3 user / 7 assistant). Cumulative usage: in=32,147 cached=24,960 (77.6%) out=2,673
 
> 刚才删掉了哪个订单？

你让我删掉了 #1002（Mechanical Keyboard），工具返回的是 Deleted order #1002 (Mechanical Keyboard)。
── steps=1 | in=6,281 cached=2,048 (32.6%) out=32 ──
```

---

## 六、实测观察小结

- **单点失败隔离 & `--no-mcp`**：`--no-mcp` 完全跳过 MCP 与告警；默认启动时 `broken` 失败在面板下方展示清晰黄色 `⚠` 提示，不影响 `demo`（4 tools）与 12 个内置工具。
- **最小环境白名单隔离**：`DEMO_TOKEN` 按 `env_from` 正常透传，`leaked_key_vars=[]`，宿主模型 API Key 未泄露。
- **`AutoReviewer` 外部工具分层把关**：涉及凭据读取（`check_env`）与不可逆外部删除（`delete_order`）均被准确拦截升级人工 `[y/n]`；只读查询与大报表（`list_orders` / `dump_big_report`）均自动放行（2ms），审查请求自身缓存命中率最高 95.0%。
- **超长输出落盘 & 进程清理 & 恢复降级**：20KB MCP 输出自动落盘至 `outputs/`，退出后后台无子进程残留，移除配置后 `oimate resume` 准确列出缺失工具与原因并经用户确认后平滑降级恢复。

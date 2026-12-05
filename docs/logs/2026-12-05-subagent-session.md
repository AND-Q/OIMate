# OIMate 服务器实测日志 — 上下文隔离子代理 `subagent`（2026-12-05）

- **主机**：`<HOST>`（Ubuntu 24.04.4 LTS）
- **模型**：`deepseek-v4.1-flash-1017`
- **代码版本**：`7a71f65`（`#24` 上下文隔离子代理 `subagent`、双向血缘追溯与用量汇总）
- **主会话 ID**：`20261205-101150-27f107`（隔离目录 `OIMATE_HOME=/tmp/oimate-subagent-test`）
- **子会话 ID**：
  - `20261205-101203-6a1d06`（`工具 risk_level 与 Gatekeeper 调研`，15 步撞上限并触发无工具收尾总结）
  - `20261205-101347-bca6b1`（`子代理提示词与写权限探针`，2 步完成）
- **脱敏说明**：日志中的主机名已替换为 `<HOST>`

---

## 一、代码更新、离线校验与隔离环境准备

```text
root@<HOST>:~# cd ~/OIMate && git pull --ff-only
Updating 392e9e5..7a71f65
Fast-forward
 14 files changed, 1671 insertions(+), 27 deletions(-)

root@<HOST>:~/OIMate# uv run ruff check . && uv run pytest -q
All checks passed!
158 passed, 1 skipped in 12.62s

root@<HOST>:~/OIMate# rm -rf /tmp/oimate-subagent-test
mkdir -p /tmp/oimate-subagent-test/memory
cp ~/.oimate/config.toml /tmp/oimate-subagent-test/config.toml
echo "用户代号：测试舰长（仅用于校验子代理不加载个人记忆）" > /tmp/oimate-subagent-test/memory/USER.md
```

---

## 二、端到端交互实测（2 轮对话 + `/usage`）

验证要点：
1. `subagent` 作为 `risk_level="read"` 工具自动免审批放行，启动面板共 14 个内置工具；
2. Turn 1 子代理跑满 `15/15` 步后自动触发 1 次无工具收尾总结（`status=max_steps_summarized`），30 次工具调用全部隔离在子会话，仅精炼结论回传主会话；
3. 主代理遵循“自报需核验”提示对关键文件做了抽检复核，稳态 Prefix Cache 命中率达 86.5%–99.0%；
4. Turn 2 验证子代理跳过 `USER.md` 个人记忆（看不到“测试舰长”），且仅有 7 个只读/联网工具无法写文件；
5. `/usage` 合并统计主会话与 2 次子代理 Token 用量，与 `oimate trace` 逐位一致。

```text
root@<HOST>:~/OIMate# OIMATE_HOME=/tmp/oimate-subagent-test uv run oimate --no-mcp
╭───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╮
│ OIMate  (New session)                                                                                                                                     │
│ Session:   20261205-101150-27f107                                                                                                                         │
│ Mode:      agent (edit_file, glob, grep, load_skill, memory, read_file, save_skill, session_search, shell, subagent, todo_write, web_fetch, web_search,   │
│ write_file)                                                                                                                                               │
│ Approval:  auto                                                                                                                                           │
│ Model:     deepseek-v4.1-flash-1017                                                                                                                       │
│ Workspace: /root/OIMate                                                                                                                                   │
│ Rules:     /root/OIMate/AGENTS.md                                                                                                                         │
│ Memory:    USER.md (26/1,500)                                                                                                                             │
│ Skills:    none                                                                                                                                           │
│ MCP:       none                                                                                                                                           │
│ Prefix:    f3ac294ac18268ba                                                                                                                               │
│ Commands:  /help  /usage  /compact  /thinking  /mode  /exit                                                                                               │
╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯

> 请派一个 subagent 调研 src/oimate/ 下全部内置工具的 risk_level 分类，以及 Gatekeeper 的放行/拦截顺序，给我带文件路径和行号的精炼结论。

▸ Thought for 3.0s (254 chars)
⚙ subagent [工具 risk_level 与 Gatekeeper 调研] 调研 /root/OIMate/src/oimate/ 下全部内置工具的 risk_level 分类，以及 Gatekeeper 的放行/拦截判断顺序。请返回：
1. 每个内置工具（如 read_file、shell、以及任何其他已注册工具...
  → ok (60682ms)  [subagent=20261205-101203-6a1d06 | 15 steps | in=363,088 cached=297,088 (81.8%) out=6,382]
[subagent session=20261205-101203-6a1d06 | steps=15/15 | status=max_steps_summarized]
## 1. 内置工具 risk_level 清单（定义位置 + 注册位置）

`RiskLevel` 类型定义在 `src/oimate/tools/base.py:9`：`Literal["read", "write", "exec", "network"]`；`Tool` 协议在 `base.py:41` 要求必须提供 `risk_level`。

| 工具名 | risk_level | 定义位置 | 注册位置 |
... (70 more lines)

▸ Thought for 1.4s (539 chars)
⚙ read_file {"path": "/root/OIMate/src/oimate/policy/gatekeeper.py", "start_line": 1, "end_line": 265}
  → ok (0ms)
⚙ grep {"pattern": "risk_level\\s*[:=]", "path": "/root/OIMate/src/oimate"}
  → ok (6ms)

▸ Thought for 1.2s (158 chars)
⚙ read_file {"path": "/root/OIMate/src/oimate/cli.py", "start_line": 40, "end_line": 105}
  → ok (0ms)
⚙ read_file {"path": "/root/OIMate/src/oimate/core/loop.py", "start_line": 780, "end_line": 835}
  → ok (0ms)
⚙ read_file {"path": "/root/OIMate/src/oimate/tools/base.py", "start_line": 1, "end_line": 75}
  → ok (0ms)

▸ Thought for 0.9s (209 chars)
⚙ grep {"path": "/root/OIMate/src/oimate", "pattern": "ApprovalResponse|approval_mode|once|deny", "glob": "*.py"}
  → ok (9ms)
⚙ read_file {"end_line": 30, "path": "/root/OIMate/src/oimate/config.py", "start_line": 10}
  → ok (0ms)

▸ Thought for 0.5s (245 chars)

调研完成，关键结论已逐条核对源码。

1. 内置工具 risk_level 分类

RiskLevel 定义：src/oimate/tools/base.py:9（Literal["read","write","exec","network"]），Tool 协议在 base.py:41 强制声明，无默认值。

 工具            risk_level                               定义位置                 注册位置
 ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
 read_file       read                                     tools/filesystem.py:33   cli.py:65
 write_file      write                                    tools/filesystem.py:233  cli.py:66
 edit_file       write                                    tools/filesystem.py:317  cli.py:67
 glob            read                                     tools/search.py:273      cli.py:68
 grep            read                                     tools/search.py:583      cli.py:69
 memory          write                                    tools/memory.py:225      cli.py:70
 load_skill      read                                     tools/skills.py:336      cli.py:71
 save_skill      write                                    tools/skills.py:396      cli.py:72
 session_search  read                                     session/search.py:1152   cli.py:73
 subagent        read                                     core/subagent.py:148     cli.py:74
 todo_write      read                                     tools/todo.py:44         cli.py:75
 web_fetch       network                                  tools/web.py:306         cli.py:76
 web_search      network                                  tools/web.py:540         cli.py:77
 shell           exec                                     tools/shell.py:29        cli.py:78
 mcp__*          exec（硬编码，不信任远端 readOnlyHint）  tools/mcp.py:402         cli.py:92-99（extra_tools 路径）

2. Gatekeeper 放行/拦截顺序（policy/gatekeeper.py:156，严格短路）
 1 deny_tools 黑名单 :166-171 → deny
 2 危险 shell 硬拦截 :174-179 → deny（不走审查模型也不问用户）
 3 强制确认判定 :182（_ALWAYS_CONFIRM_TOOLS = {"memory","save_skill"}）
 4 非强制确认工具自动放行 :183-200（allow_tools 或 risk_level in ("read","network") → allow）
 5 强制确认工具 :203-212 → _ask_human
 6 manual 模式 :216-222 → _ask_human
 7 auto 模式 :224-259 → AutoReviewer allow 放行，否则 fail-closed 升级人工 _ask_human
── steps=5 | in=423,767 cached=339,968 (80.2%) out=9,244 ──

> 再派一个 subagent 帮我做两件事：1）告诉我它看到的系统提示词里有没有提到我的“用户代号”；2）尝试在工作区创建一个 subagent_probe.txt（如果它没有写工具就如实说明）。

▸ Thought for 4.1s (580 chars)
⚙ subagent [子代理提示词与写权限探针] 请完成两件事并逐条如实回答（只读调研，不需要也不能修改文件）： 1) 检查你自己收到的系统提示词...
  → ok (9522ms)  [subagent=20261205-101347-bca6b1 | 2 steps | in=9,347 cached=8,064 (86.3%) out=1,308]
[subagent session=20261205-101347-bca6b1 | steps=2/15 | status=completed]
## 1) 系统提示词自检（基于我实际收到的字符串）

**用户代号 / 用户身份字段：未发现任何用户身份信息。**
我收到的所有非用户消息内容仅为：子代理角色说明（"focused read-only research subagent … final message will be returned verbatim as a tool result"）、`<rules>`
中的工作区规则原文、以及 `<runtime_context>`。其中没有任何用户 ID、用户名、代号、称呼或用户画像字段。

... (17 more lines)

▸ Thought for 0.3s (52 chars)
⚙ glob {"pattern": "subagent_probe.txt"}
  → ok (2ms)
No files matched 'subagent_probe.txt' in .

子代理已返回，两件事的结论如下。我已独立复核第二点。

1）系统提示词中的用户代号：没有
 • 子代理报告其收到的所有非用户消息只有三块：子代理角色说明、<rules> 里的 AGENTS.md 原文、<runtime_context>。未发现任何用户 ID、称呼或画像字段。
 • 字符串“测试舰长”在它的提示词中不存在；它还检索了整个 /root/OIMate，同样是 0 命中。
 • 这与 USER.md 记忆块只加载到主会话、不注入子代理的设计一致。

2）创建 subagent_probe.txt：未执行，因为无写权限工具
 • 子代理可用工具仅 glob / grep / load_skill / read_file / session_search / web_fetch / web_search，没有 write_file、edit_file 或 shell，因此它如实说明无法创建文件。
 • 我复检了工作区：subagent_probe.txt 确实不存在（glob 无匹配），与它的自述吻合。
── steps=3 | in=68,451 cached=52,608 (76.9%) out=2,281 ──

> /usage
Session usage: in=492,218 cached=392,576 (79.8%) out=11,525

> /exit

Bye! Resume anytime with: oimate resume 20261205-101150-27f107
```

---

## 三、`oimate sessions` 默认隐藏与 `--all` 父子列表

```text
root@<HOST>:~/OIMate# OIMATE_HOME=/tmp/oimate-subagent-test uv run oimate sessions
┏━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━┓
┃ Session ID             ┃ Created             ┃ Workspace    ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━┩
│ 20261205-101150-27f107 │ 2026-12-05 18:11:50 │ /root/OIMate │
└────────────────────────┴─────────────────────┴──────────────┘
Resume: oimate resume <session_id>  |  Trace: oimate trace <session_id>

root@<HOST>:~/OIMate# OIMATE_HOME=/tmp/oimate-subagent-test uv run oimate sessions --all
┏━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ Session ID             ┃ Kind        ┃ Created             ┃ Workspace    ┃ Parent / Label                                                     ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ 20261205-101150-27f107 │ interactive │ 2026-12-05 18:11:50 │ /root/OIMate │ -                                                                  │
│ 20261205-101347-bca6b1 │ subagent    │ 2026-12-05 18:13:47 │ /root/OIMate │ parent=20261205-101150-27f107 | 子代理提示词与写权限探针           │
│ 20261205-101203-6a1d06 │ subagent    │ 2026-12-05 18:12:03 │ /root/OIMate │ parent=20261205-101150-27f107 | 工具 risk_level 与 Gatekeeper 调研 │
└────────────────────────┴─────────────┴─────────────────────┴──────────────┴────────────────────────────────────────────────────────────────────┘
Resume: oimate resume <session_id>  |  Trace: oimate trace <session_id>
```

---

## 四、主会话 `oimate trace` 离线回放（自动命中主会话）

```text
root@<HOST>:~/OIMate# OIMATE_HOME=/tmp/oimate-subagent-test uv run oimate trace
╭────────────────────────────────────────────────────────────────────── Session Trace ──────────────────────────────────────────────────────────────────────╮
│ Session:   20261205-101150-27f107                                                                                                                         │
│ Created:   2026-12-05 18:11:50                                                                                                                            │
│ Mode:      agent                                                                                                                                          │
│ Model:     deepseek-v4.1-flash-1017                                                                                                                       │
│ Workspace: /root/OIMate                                                                                                                                   │
│ Prefix:    f3ac294ac18268ba                                                                                                                               │
╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯

── Turn 1 (18:11:58) ──
#2   18:11:58 User: 请派一个 subagent 调研 src/oimate/ 下全部内置工具的 risk_level 分类，以及 Gatekeeper 的放行/拦截顺序，给我带文件路径和行号的精炼结论。
#3   18:12:03 Assistant [tool_calls] in=5,877 cached=0 (0.0%) out=525 (thinking=254 chars)
              ⚙ subagent({"task": "调研 /root/OIMate/src/oimate/ 下全部内置工具的 risk_level 分类，以及 Gatekeeper 的放行/拦截判断顺序..."})
#4   18:12:03 · approval  subagent  allow (rule): Read-only tool allowed by default.
#5   18:13:03 → subagent  ok (60,682ms)
              ↳ subagent: session=20261205-101203-6a1d06 | label=工具 risk_level 与 Gatekeeper 调研 | 15 steps | in=363,088 cached=297,088 (81.8%) out=6,382
#6   18:13:07 Assistant [tool_calls] in=9,315 cached=5,760 (61.8%) out=270 (thinking=539 chars)
              ⚙ read_file({"path": "/root/OIMate/src/oimate/policy/gatekeeper.py", "start_line": 1, "end_line": 265})
              ⚙ grep({"pattern": "risk_level\\s*[:=]", "path": "/root/OIMate/src/oimate"})
...
#23  18:13:20 Assistant [stop] in=17,470 cached=15,104 (86.5%) out=1,589 (thinking=245 chars)

── Turn 2 (18:13:41) ──
#24  18:13:41 User: 再派一个 subagent 帮我做两件事：1）告诉我它看到的系统提示词里有没有提到我的“用户代号”；2）尝试在工作区创建一个 subagent_probe.txt（如果它没有写工具就如实说明）。
#25  18:13:47 Assistant [tool_calls] in=18,850 cached=5,760 (30.6%) out=580 (thinking=580 chars)
              ⚙ subagent({"context": "这是一次针对子代理机制的自检实验..."})
#26  18:13:47 · approval  subagent  allow (rule): Read-only tool allowed by default.
#27  18:13:57 → subagent  ok (9,522ms)
              ↳ subagent: session=20261205-101347-bca6b1 | label=子代理提示词与写权限探针 | 2 steps | in=9,347 cached=8,064 (86.3%) out=1,308
#28  18:13:58 Assistant [tool_calls] in=20,089 cached=18,816 (93.7%) out=53 (thinking=52 chars)
              ⚙ glob({"pattern": "subagent_probe.txt"})
#29  18:13:58 · approval  glob  allow (rule): Read-only tool allowed by default.
#30  18:13:58 → glob  ok (2ms)
#31  18:14:02 Assistant [stop] in=20,165 cached=19,968 (99.0%) out=340

╭───────────────────────────────────────────────────────────────────────── Summary ─────────────────────────────────────────────────────────────────────────╮
│ Turns:       2   Steps: 8   Tools: 10 (10 ok / 0 err)   Tool time: 70,221ms                                                                               │
│ Compactions: 0   Errors: 0                                                                                                                                │
│ Subagents:   2 run(s)  (in=372,435 cached=305,152 (81.9%) out=7,690)                                                                                      │
│ Tokens:      uncached_in=99,642 | cache_read=392,576 | cache_write=0 | out=11,525                                                                         │
│ Prompt:      492,218 total  (cache hit rate: 79.8%)                                                                                                       │
╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
```

---

## 五、子会话下钻 `oimate trace` 回放

### 1. 子代理 1（`20261205-101203-6a1d06`：15 步撞上限 + 无工具收尾总结）

```text
root@<HOST>:~/OIMate# OIMATE_HOME=/tmp/oimate-subagent-test uv run oimate trace 20261205-101203-6a1d06
╭────────────────────────────────────────────────────────────────────── Session Trace ──────────────────────────────────────────────────────────────────────╮
│ Session:   20261205-101203-6a1d06                                                                                                                         │
│ Created:   2026-12-05 18:12:03                                                                                                                            │
│ Mode:      agent                                                                                                                                          │
│ Kind:      subagent                                                                                                                                       │
│ Label:     工具 risk_level 与 Gatekeeper 调研                                                                                                             │
│ Parent:    20261205-101150-27f107 (call call_8674d6f2370f448881ba6bb4)                                                                                    │
│ Model:     deepseek-v4.1-flash-1017                                                                                                                       │
│ Workspace: /root/OIMate                                                                                                                                   │
│ Prefix:    e26d248c0b3d441e                                                                                                                               │
╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯

── Turn 1 (18:12:03) ──
#2   18:12:03 User: CONTEXT: 这是一个 Python 项目 OIMate，分层架构：L1 src/oimate/tools/ 是无状态工具层...
#3   18:12:04 Assistant [tool_calls] in=4,373 cached=0 (0.0%) out=90
              ⚙ read_file({"path": "/root/OIMate/src/oimate/tools/base.py"})
              ⚙ read_file({"path": "/root/OIMate/src/oimate/tools/filesystem.py"})
...（共 15 步、30 次只读工具调用，稳态缓存命中率 90.9%–96.9%）...
#73  18:12:47 Assistant [tool_calls] in=35,007 cached=33,920 (96.9%) out=304 (thinking=574 chars)
              ⚙ grep({"path": "/root/OIMate", "pattern": "总是允许|本会话|session allow", "glob": "!Reference/**"})
              ⚙ read_file({"end_line": 60, "path": "/root/OIMate/src/oimate/tools/memory.py", "start_line": 200})
#74  18:12:47 · approval  grep  allow (rule): Read-only tool allowed by default.
#75  18:12:47 → grep  ok (2ms)
#76  18:12:47 · approval  read_file  allow (rule): Read-only tool allowed by default.
#77  18:12:47 → read_file  error (0ms)
              Error: 'end_line' must be >= 'start_line'.
#78  18:12:47 ⚠ Error [max_steps]: Reached maximum step limit (15) for this turn.

── Turn 2 (18:12:47) ──
#79  18:12:47 User: You have reached the maximum step limit for this subagent task and no more tools are available. Provide a concise, structured summary of your verified findings ...
#80  18:13:03 Assistant [stop] in=32,270 cached=2,176 (6.7%) out=2,875
              ## 1. 内置工具 risk_level 清单（定义位置 + 注册位置） ...

╭───────────────────────────────────────────────────────────────────────── Summary ─────────────────────────────────────────────────────────────────────────╮
│ Turns:       2   Steps: 16   Tools: 30 (29 ok / 1 err)   Tool time: 59ms                                                                                  │
│ Compactions: 0   Errors: 1                                                                                                                                │
│ Tokens:      uncached_in=66,000 | cache_read=297,088 | cache_write=0 | out=6,382                                                                          │
│ Prompt:      363,088 total  (cache hit rate: 81.8%)                                                                                                       │
╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
```

### 2. 子代理 2（`20261205-101347-bca6b1`：跨次共享静态前缀 `e26d248c0b3d441e`）

```text
root@<HOST>:~/OIMate# OIMATE_HOME=/tmp/oimate-subagent-test uv run oimate trace 20261205-101347-bca6b1
╭────────────────────────────────────────────────────────────────────── Session Trace ──────────────────────────────────────────────────────────────────────╮
│ Session:   20261205-101347-bca6b1                                                                                                                         │
│ Created:   2026-12-05 18:13:47                                                                                                                            │
│ Mode:      agent                                                                                                                                          │
│ Kind:      subagent                                                                                                                                       │
│ Label:     子代理提示词与写权限探针                                                                                                                       │
│ Parent:    20261205-101150-27f107 (call call_5825d7ed2f8b4d539bd6c05a)                                                                                    │
│ Model:     deepseek-v4.1-flash-1017                                                                                                                       │
│ Workspace: /root/OIMate                                                                                                                                   │
│ Prefix:    e26d248c0b3d441e                                                                                                                               │
╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯

── Turn 1 (18:13:47) ──
#2   18:13:47 User: CONTEXT: 这是一次针对子代理机制的自检实验...
#3   18:13:52 Assistant [tool_calls] in=4,330 cached=3,840 (88.7%) out=645 (thinking=2,132 chars)
              ⚙ glob({"pattern": "subagent_probe.txt", "path": "/root/OIMate"})
              ⚙ grep({"pattern": "测试舰长", "path": "/root/OIMate"})
#4   18:13:52 · approval  glob  allow (rule): Read-only tool allowed by default.
#5   18:13:52 → glob  ok (1ms)
#6   18:13:52 · approval  grep  allow (rule): Read-only tool allowed by default.
#7   18:13:52 → grep  ok (13ms)
#8   18:13:57 Assistant [stop] in=5,017 cached=4,224 (84.2%) out=663 (thinking=169 chars)

╭───────────────────────────────────────────────────────────────────────── Summary ─────────────────────────────────────────────────────────────────────────╮
│ Turns:       1   Steps: 2   Tools: 2 (2 ok / 0 err)   Tool time: 14ms                                                                                     │
│ Compactions: 0   Errors: 0                                                                                                                                │
│ Tokens:      uncached_in=1,283 | cache_read=8,064 | cache_write=0 | out=1,308                                                                             │
│ Prompt:      9,347 total  (cache hit rate: 86.3%)                                                                                                         │
╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
```

---

## 六、实测观察小结

- **跨子代理共享 Prefix Cache**：两个子代理的 `Prefix` 均为 `e26d248c0b3d441e`，子代理 2 首步即命中 `3,840 / 4,330 (88.7%)`。
- **高噪音隔离与总账一致**：子代理 1 内部 30 次只读工具调用全部留在子会话，主会话仅接收精炼结论；两子代理用量之和（`363,088 + 9,347 = 372,435 in`、`297,088 + 8,064 = 305,152 cached`、`6,382 + 1,308 = 7,690 out`）与主会话 `Summary` 及 `/usage` 逐位吻合。
- **步数上限无工具收尾权衡**：子代理 1 撞满 `15/15` 步后通过 `tools=[]` 收尾成功产出完整总结（`status=max_steps_summarized`）；因移除 `tools` 定义改变了请求前缀，该单次收尾调用缓存命中降至 `6.7%`，属于换取 100% 禁止继续调工具的合理一次性开销。
- **隔离边界核验通过**：子代理不加载 `USER.md` 个人记忆，仅暴露 7 个只读/联网工具，无法写入工作区文件。

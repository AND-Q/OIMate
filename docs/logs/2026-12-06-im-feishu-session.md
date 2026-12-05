# OIMate 服务器实测日志 — 飞书 IM 通道与统一常驻服务（2026-12-06）

- **主机**：`<HOST>`（Ubuntu 24.04.4 LTS）
- **模型**：`deepseek-v4.1-flash-1017`
- **代码版本**：`dd38c65`（`#27` 飞书官方长连接、双向审批桥、统一常驻后台服务融合 Cron 与系统开机自启托管）
- **实测会话 ID**：
  - 飞书单聊交互会话：`20261205-170638-a9b401`（`channel=feishu`）
  - 统一服务内自动触发定时会话：`20261205-170715-b4039a`（`job=im-ping`）
- **隔离目录**：`OIMATE_HOME=/tmp/oimate-im-test`
- **脱敏说明**：日志中的主机名、飞书 `app_id` 与密钥已分别替换为 `<HOST>`、`cli_<APP_ID>` 与 `<APP_SECRET>`

---

## 一、服务器拉取代码、同步依赖与全量测试

```text
root@<HOST>:~# cd ~/OIMate
git pull --ff-only
uv sync
uv run ruff check . && uv run pytest -q
Updating 39ff216..dd38c65
Fast-forward
 17 files changed, 4689 insertions(+), 25 deletions(-)
Installed 8 packages in 128ms
 + lark-oapi==1.9.0
All checks passed!
209 passed, 1 skipped, 1 warning in 35.03s
```

---

## 二、飞书开放平台配置与隔离环境启动 `oimate serve`

配置要点：
1. 在飞书个人团队下创建企业自建应用（避免 `@豆包账号` 个人账号体系的 OpenAPI `21001` 策略限制）；
2. 开启「机器人」能力并开通 `im:message`、`im:message:send_as_bot`、`im:message.p2p_msg:readonly` 权限；
3. 先在服务器启动 `oimate serve` 建立 WebSocket 长连接，再在飞书后台保存「长连接接收事件（`im.message.receive_v1`）」与「长连接接收回调（`card.action.trigger`）」并发布版本。

```bash
rm -rf /tmp/oimate-im-test
mkdir -p /tmp/oimate-im-test
cp ~/.oimate/config.toml /tmp/oimate-im-test/config.toml

cat <<'EOF' >> /tmp/oimate-im-test/config.toml

[im]
workspace = "/root/OIMate"
approval_timeout_s = 180
use_mcp = true
enable_cron = true

[im.feishu]
enabled = true
domain = "feishu"
app_id = "cli_<APP_ID>"
app_secret_env = "FEISHU_APP_SECRET"
allowed_open_ids = []
EOF

export FEISHU_APP_SECRET="<APP_SECRET>"
OIMATE_HOME=/tmp/oimate-im-test uv run oimate serve
```

统一常驻服务启动日志：

```text
Note: [im.feishu].allowed_open_ids is empty (p2p private chats allowed). Verify app visibility in Feishu Admin, or send /status for your open_id.
OIMate unified daemon started (im=feishu, cron=on, workspace=/root/OIMate). Press Ctrl+C to stop.
[feishu] Long-connection WebSocket started (domain=feishu, app_id=cli_<APP_ID>).
OIMate cron scheduler started (dir=/tmp/oimate-im-test/cron). Press Ctrl+C to stop.
```

---

## 三、飞书单聊端到端验收（3 轮交互 + 定时自动触发推送）

验证要点：
1. **Turn 1（文件读取 + 单卡片原地刷新）**：发送 `帮我读取 pyproject.toml，说出项目名和 Python 版本要求。` → 先出「思考中…」卡片，原地刷新后输出完整 Markdown 卡片与统计页脚（`2 steps · 5.5s · in=13,586 (cache 6,528, 48.0%) · out=133`），第 2 步起 Prefix Cache 命中率即达 **92.7%**；
2. **Turn 2（交互卡片按钮审批建定时任务）**：发送 `帮我建一个定时任务叫 im-ping，每分钟运行一次，工作区用 /root/OIMate，指令是读取 pyproject.toml 用一句话汇报项目名和版本。` → 弹出橙色审批卡片，点击「✅ 允许本次」后 3 秒内同步回写置灰并弹出成功提示，3ms 完成 `jobs.toml` 写入（缓存命中 **95.5% / 94.3%**）；
3. **融合 Cron 自动触发与主动推送**：建完任务后无需另开 `oimate cron start`，仅 6 秒后（`01:07:15`）统一后台服务中的 `CronRunner.serve()` 即热加载触发 `im-ping`，生成独立会话 `20261205-170715-b4039a` 并将结果卡片主动推送回飞书单聊窗口；
4. **Turn 3（快车道文字审批 `y` 暂停任务）**：发送 `暂停 im-ping 定时任务` → 弹出橙色审批卡片后直接打字回复 `y` 批准执行，2ms 暂停完成（缓存命中 **92.8% / 98.5%**）。

---

## 四、跨端会话互通（`oimate sessions` / `oimate trace`）与 `systemd` 预览

```text
root@<HOST>:~# OIMATE_HOME=/tmp/oimate-im-test uv run oimate sessions --all
┏━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━┓
┃ Session ID             ┃ Kind        ┃ Created             ┃ Workspace    ┃ Parent / Label ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━┩
│ 20261205-170638-a9b401 │ interactive │ 2026-12-06 01:06:38 │ /root/OIMate │ channel=feishu │
│ 20261205-170715-b4039a │ scheduled   │ 2026-12-06 01:07:15 │ /root/OIMate │ job=im-ping    │
└────────────────────────┴─────────────┴─────────────────────┴──────────────┴────────────────┘
Resume: oimate resume <session_id>  |  Trace: oimate trace <session_id>

root@<HOST>:~# OIMATE_HOME=/tmp/oimate-im-test uv run oimate trace 20261205-170638-a9b401
╭─────────────────────────────────────────────────── Session Trace ────────────────────────────────────────────────────╮
│ Session:   20261205-170638-a9b401                                                                                    │
│ Created:   2026-12-06 01:06:38                                                                                       │
│ Mode:      agent                                                                                                     │
│ Channel:   feishu                                                                                                    │
│ Model:     deepseek-v4.1-flash-1017                                                                                  │
│ Workspace: /root/OIMate                                                                                              │
│ Prefix:    b74c36d8c224e8b1                                                                                          │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯

── Turn 1 (01:06:38) ──
#2   01:06:38 User: 帮我读取 pyproject.toml，说出项目名和 Python 版本要求。
#3   01:06:40 Assistant [tool_calls] in=6,547 cached=0 (0.0%) out=43
              ⚙ read_file({"path": "pyproject.toml"})
#4   01:06:41 · approval  read_file  allow (rule): Read-only tool allowed by default.
#5   01:06:41 → read_file  ok (0ms)
#6   01:06:43 Assistant [stop] in=7,039 cached=6,528 (92.7%) out=90
              - 项目名：`oimate`（版本 0.1.0） - Python 版本要求：`>=3.12`（ruff 的 `target-version` 也是 `py312`） 依赖里有
httpx、lark-oapi、mcp、openai、prompt-toolkit、pydantic、rich；dev 组是 pytest、pytest-asyncio、ruff。

── Turn 2 (01:07:01) ──
#7   01:07:01 User: 帮我建一个定时任务叫 im-ping，每分钟运行一次，工作区用 /root/OIMate，指令是读取 pyproject.toml 用一句话汇报项目名和版本。
#8   01:07:04 Assistant [tool_calls] in=7,236 cached=6,912 (95.5%) out=257 (thinking=389 chars)
              ⚙ cron_manage({"action": "create", "name": "im-ping", "schedule": "* * * * *", "workspace": "/root/OIMate", "prompt": "读取工作区的
pyproject.toml，用一句话汇报项目名和版本号...)
#9   01:07:09 ✓ approval  cron_manage  ask_approved (once): Approved once by user.
#10  01:07:09 → cron_manage  ok (3ms)
#11  01:07:12 Assistant [stop] in=7,598 cached=7,168 (94.3%) out=164 (thinking=83 chars)
              任务已建好： - 名称：`im-ping` - 计划：`* * * * *`（每分钟），下次触发 2026-12-06 01:08（本地时区 UTC+8） - 工作区：`/root/OIMate` - 权限：`manual`（只读工具，够用）
- 指令：读 `pyproject.toml`，一句话汇报项目名和版本 注意它需要 `oimate serve` 或 `oimate cron start`...

── Turn 3 (01:07:30) ──
#12  01:07:30 User: 暂停 im-ping 定时任务
#13  01:07:32 Assistant [tool_calls] in=7,721 cached=7,168 (92.8%) out=59
              ⚙ cron_manage({"action": "pause", "name": "im-ping"})
#14  01:07:37 ✓ approval  cron_manage  ask_approved (once): Approved once by user.
#15  01:07:37 → cron_manage  ok (2ms)
#16  01:07:39 Assistant [stop] in=7,800 cached=7,680 (98.5%) out=23
              `im-ping` 已暂停，配置保留，需要时用 resume（恢复）即可。

╭────────────────────────────────────────────────────── Summary ───────────────────────────────────────────────────────╮
│ Turns:       3   Steps: 6   Tools: 3 (3 ok / 0 err)   Tool time: 5ms                                                 │
│ Compactions: 0   Errors: 0                                                                                           │
│ Tokens:      uncached_in=8,485 | cache_read=35,456 | cache_write=0 | out=636                                         │
│ Prompt:      43,941 total  (cache hit rate: 80.7%)                                                                   │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
```

`oimate service install --dry-run` 预览生成（自动识别 Linux root → `/etc/systemd/system/oimate.service`，无明文密钥，带 `RestartPreventExitStatus=78`）：

```ini
[Unit]
Description=OIMate Unified IM & Cron Daemon
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/root/OIMate/.venv/bin/oimate serve
Environment="OIMATE_HOME=/tmp/oimate-im-test"
Restart=on-failure
RestartSec=5
RestartPreventExitStatus=78
KillMode=mixed
TimeoutStopSec=30
StandardOutput=append:/tmp/oimate-im-test/logs/daemon.log
StandardError=append:/tmp/oimate-im-test/logs/daemon.log

[Install]
WantedBy=multi-user.target
```

---

## 五、联调顺手修复的细节

- 实测 `service install --dry-run` 时发现 `resolve_oimate_command()` 优先查找了 `PATH` 中的全局旧版 `oimate`，已优化为优先取当前运行环境 `sys.executable` 同目录下的 `oimate` 可执行文件并补齐单元测试。

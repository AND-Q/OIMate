# OIMate 服务器部署与实测日志 — FastAPI SSE 远程网关与 Nginx HTTPS 上线（2026-12-11）

- **主机**：`<HOST>`（华为云新加坡 Flexus L 实例，Ubuntu 24.04.4 LTS，2C 2G）
- **公网入口**：`https://<API_DOMAIN>`（Nginx 1.24 + Let's Encrypt 自动 HTTPS + HTTP/2，免 ICP 备案）
- **模型**：`deepseek-v4.1-flash-1017`
- **代码版本**：`8abcd19` → `65c0b89`（新增基于 FastAPI 的远程 SSE 网关并集成至统一常驻后台 `oimate serve`，补充 `POST /v1/sessions/{id}/compact` 手动压缩接口）
- **实测会话 ID**：`20261211-144105-09b9c4`（`mode=agent`，`channel=oi`，16 个内置工具）
- **脱敏说明**：日志中的主机名、公网 IP、域名、邮箱、模型接口地址与 Bearer Token 已分别替换为 `<HOST>`、`<SERVER_IP>`、`<API_DOMAIN>`、`<EMAIL>`、`<MODEL_BASE_URL>` 与 `<OIMATE_API_TOKEN>`

---

## 一、总体生产部署架构

```text
Mac 本地（OI 启动器 / 终端）
    │  HTTPS (TLS 1.3 + HTTP/2) + Authorization: Bearer <OIMATE_API_TOKEN>
    ▼
新加坡云服务器公网入口（安全组仅放行 TCP 80 / 443，不开放 8765）
    │  Nginx 1.24（Let's Encrypt 自动证书 + certbot.timer 自动续期 + proxy_buffering off）
    │  内核 TCP 拥塞控制：fq + BBR
    ▼  http://127.0.0.1:8765（仅本机回环）
OIMate 统一常驻服务（/etc/systemd/system/oimate.service → oimate serve）
    ├─ FastAPI + Uvicorn 远程 SSE 网关（src/oimate/api/server.py，默认关闭 /docs 与 /openapi.json）
    ├─ Cron 分钟级定时调度器（~/.oimate/cron/jobs.toml）
    └─ 可选飞书长连接网关（共用同一份 sessions.db / memory / skills / notes / MCP 工具池）
```

---

## 二、域名 DNS 解析与华为云安全组配置

1. **阿里云云解析 DNS**：
   - 清理旧服务器废弃记录（原 `www` / `@`）；
   - 新增独立子域名 A 记录：`<API_DOMAIN>` → `<SERVER_IP>`（线路：默认，TTL：10 分钟）。
2. **华为云 Flexus L 安全组（`sg-default-smb`）入方向规则**：
   - 放行 `TCP: 80,443`，源地址 `0.0.0.0/0`，优先级 `1`，描述 `OIMate HTTPS`；
   - 保留原有 `TCP: 22`（SSH）；
   - **未开放 `8765`**，确保无法绕过 Nginx 直接访问明文 HTTP 端口。

---

## 三、服务器拉取代码、同步依赖与全量测试

```text
root@<HOST>:~# cd ~/OIMate && git pull --ff-only && uv sync && uv run pytest -q
From https://github.com/AND-Q/OIMate
   9df916d..8abcd19  main       -> origin/main
Updating 9df916d..8abcd19
Fast-forward
 12 files changed, 2742 insertions(+), 11 deletions(-)
Resolved 61 packages in 1ms
      Built oimate @ file:///root/OIMate
Installed 4 packages in 2ms
 + annotated-doc==0.0.7
 + fastapi==0.167.0
 ~ oimate==0.1.0 (from file:///root/OIMate)
 + opentelemetry-api==1.46.1
228 passed, 1 skipped, 1 warning in 31.17s
```

*(本地 macOS 开发环境同样通过 `uv run --no-sync ruff check .` 与 `uv run --no-sync pytest -q`：**229 passed**。)*

---

## 四、OIMate 配置、密钥隔离与 `systemd` 常驻服务上线

### 1. `~/.oimate/config.toml`（脱敏）

```toml
[model]
base_url = "<MODEL_BASE_URL>"
model = "deepseek-v4.1-flash-1017"
api_key_env = "DEEPSEEK_API_KEY"
context_window = 1048576

[runtime]
compact_threshold = 0.8
max_steps = 25
shell_timeout_s = 60
max_tool_output_chars = 12000

[web_search]
provider = "tavily"
api_key_env = "TAVILY_API_KEY"
timeout_s = 20.0

[policy]
allow_tools = []
deny_tools = []
deny_shell_patterns = []

[im]
workspace = "/root/OIMate"
enable_cron = true
use_mcp = true

[api]
enabled = true
host = "127.0.0.1"
port = 8765
token_env = "OIMATE_API_TOKEN"
```

### 2. `~/.oimate/daemon.env`（`chmod 600`，供 `systemd` 自动加载，不入库不落 `config.toml`）

包含变量键：
- `DEEPSEEK_API_KEY`
- `TAVILY_API_KEY`
- `OIMATE_API_TOKEN`（`openssl rand -hex 24` 生成的 48 位随机密钥）

### 3. 注册开机自启与本机健康检查

```text
root@<HOST>:~/OIMate# uv run oimate service install
Wrote systemd service file: /etc/systemd/system/oimate.service
Enabled and started oimate.service (system).
Logs: /root/.oimate/logs/daemon.log

root@<HOST>:~/OIMate# uv run oimate service status
Installed (/etc/systemd/system/oimate.service) — systemd state: active

root@<HOST>:~/OIMate# tail -n 20 ~/.oimate/logs/daemon.log
OIMate unified daemon started (api=127.0.0.1:8765, cron=on, workspace=/root/OIMate). Press Ctrl+C to stop.
OIMate cron scheduler started (dir=/root/.oimate/cron). Press Ctrl+C to stop.
[api] HTTP+SSE gateway listening on http://127.0.0.1:8765

root@<HOST>:~/OIMate# curl -sS -H "Authorization: Bearer <OIMATE_API_TOKEN>" http://127.0.0.1:8765/v1/health
{"status":"ok","model":"deepseek-v4.1-flash-1017","workspace":"/root/OIMate","approval_mode":"auto","tools_count":16}
```

---

## 五、Nginx 反向代理、Certbot 自动 HTTPS 与网络调优

### 1. Nginx 站点配置（`/etc/nginx/sites-available/oimate`，含 Certbot HTTPS 与 HTTP/2）

```nginx
server {
    listen 80;
    server_name <API_DOMAIN>;
    # 由 Certbot 自动配置 301 重定向至 HTTPS
}

server {
    listen 443 ssl http2;
    server_name <API_DOMAIN>;

    ssl_certificate /etc/letsencrypt/live/<API_DOMAIN>/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/<API_DOMAIN>/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;

    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # 关闭响应缓冲并放宽长连接超时，确保 SSE 实时逐字推送与等待审批不断连
        proxy_buffering off;
        proxy_cache off;
        chunked_transfer_encoding on;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }
}
```

### 2. Certbot 证书签发记录

```text
Requesting a certificate for <API_DOMAIN>
Successfully received certificate.
Certificate is saved at: /etc/letsencrypt/live/<API_DOMAIN>/fullchain.pem
Key is saved at:         /etc/letsencrypt/live/<API_DOMAIN>/privkey.pem
This certificate expires on 2027-03-11.
Certbot has set up a scheduled task to automatically renew this certificate in the background.
Successfully deployed certificate for <API_DOMAIN> to /etc/nginx/sites-enabled/oimate
Congratulations! You have successfully enabled HTTPS on https://<API_DOMAIN>
```

### 3. Linux 内核 TCP BBR 与 HTTP/2 调优

```text
# 开启前：net.ipv4.tcp_congestion_control = cubic
# 写入 /etc/sysctl.conf 并生效：
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr

# Nginx 1.24 启用 HTTP/2：
sudo sed -i 's/listen 443 ssl;/listen 443 ssl http2;/' /etc/nginx/sites-available/oimate
nginx: the configuration file /etc/nginx/nginx.conf syntax is ok
nginx: configuration file /etc/nginx/nginx.conf test is successful
```

---

## 六、公网 HTTPS + SSE 端到端实测验收

### 1. 健康检查、创建 `channel=oi` 会话与流式工具调用问答

```text
# GET https://<API_DOMAIN>/v1/health
{"status":"ok","model":"deepseek-v4.1-flash-1017","workspace":"/root/OIMate","approval_mode":"auto","tools_count":16}

# POST https://<API_DOMAIN>/v1/sessions  {"mode":"agent","channel":"oi"}
SID=20261211-144105-09b9c4

# POST https://<API_DOMAIN>/v1/sessions/20261211-144105-09b9c4/turns
# {"message":"读取 pyproject.toml，用一句话说出项目名和版本号"}
event: turn_start
data: {"session_id":"20261211-144105-09b9c4","turn_id":"turn_f5d58658a797","mode":"agent","approval_mode":"auto"}

event: tool_start
data: {"call_id":"call_bbc048180a7f43a2a80a5006","tool_name":"read_file","arguments":{"path":"pyproject.toml"}}

event: tool_approval
data: {"call_id":"call_bbc048180a7f43a2a80a5006","tool_name":"read_file","decision":"allow","reason":"Read-only tool allowed by default.","scope":"rule"}

event: tool_finish
data: {"call_id":"call_bbc048180a7f43a2a80a5006","tool_name":"read_file","status":"ok","is_error":false,"duration_ms":0,"preview":"# pyproject.toml (lines 1-46 of 46) ...","artifact_path":null,"subagent_session_id":null,"subagent_label":null,"subagent_steps":null}

event: text_delta
data: {"text":"项目名是 `"}

event: text_delta
data: {"text":"oimate`，版本号"}

event: text_delta
data: {"text":"是 `0.1."}

event: text_delta
data: {"text":"0`。"}

event: turn_done
data: {"steps":2,"stop_reason":"stop","usage":{"uncached_input_tokens":7394,"cache_read_tokens":6656,"cache_write_tokens":0,"output_tokens":64,"prompt_tokens":14050,"cache_hit_rate":0.4737}}
```

验证结论：
- Nginx 反代未缓冲 SSE，前端实时逐帧收到 `turn_start` → `tool_start` → `tool_approval` → `tool_finish`（0ms）→ `text_delta`（逐字流式）→ `turn_done`；
- 首轮 2 步中第 2 步即命中 Prefix Cache `6,656` tokens（首轮总命中率 `47.4%`）。

### 2. Mac 本地直连与晚高峰网络延迟实测（22:45–22:48 CST）

- **Mac 本地实测连通**：
  `curl -sS -H "Authorization: Bearer <OIMATE_API_TOKEN>" https://<API_DOMAIN>/v1/health` → `200 OK`。
- **开启 BBR + HTTP/2 前**（`curl` 每次新建冷连接）：
  - 不丢包基准：`TCP 188–212ms | TLS 385–427ms | Total 0.62–0.93s`；
  - 晚高峰偶发 SYN 丢包：`TCP 1.20s`（1 秒重传）。
- **开启 BBR + HTTP/2 后**（`curl` 每次新建冷连接）：
  - 不丢包基准下降至：`DNS 2ms | TCP 129–136ms | TLS 278ms`；
  - 晚高峰（22:48 CST）国内宽带普通国际出口仍有偶发 1s / 2s 丢包重传；实际在 Mac OI 中由 `URLSession` 复用 HTTP/2 长连接后可避免每次新建连接重传。

### 3. 补充 `/compact` 手动压缩接口与服务器热更新（`65c0b89`）

在网关中补齐第 8 个端点 `POST /v1/sessions/{session_id}/compact`：
- **安全与并发**：强制 Bearer 鉴权；同会话正有活跃 turn 时返回 `409 session_busy`，跨进程被 CLI / 飞书持锁时返回 `409 session_locked`，不存在返回 `404 session_not_found`；
- **执行与返回**：按会话原始 `mode`（`agent` / `chat`）恢复 `AgentLoop` 并调用 `loop.compact(manual=True)`，刷新冻结静态前缀后落库 `CompactionEvent`，返回：
  ```json
  {
    "session_id": "20261211-144105-09b9c4",
    "status": "compacted | skipped | failed",
    "tokens_before": 18200,
    "tokens_after": 3100,
    "reason": "",
    "not_shorter": false,
    "warnings": [],
    "prefix_hash": "9a1b2c3d4e5f6789"
  }
  ```
- **自动化验证**：本地新增 `test_manual_compact_endpoint_compacted_skipped_and_conflict`（覆盖 `404` / 短会话 `skipped` / 长对话 `compacted` / 锁冲突 `409`），全量 `uv run pytest -q` 升至 **230 passed**，`ruff check .` 零告警。
- **服务器热更新记录**：
  ```text
  root@<HOST>:~/OIMate# cd ~/OIMate && git pull --ff-only && sudo systemctl restart oimate.service && uv run oimate service status
  From https://github.com/AND-Q/OIMate
     8abcd19..65c0b89  main       -> origin/main
  Updating 8abcd19..65c0b89
  Fast-forward
   3 files changed, 476 insertions(+), 2 deletions(-)
  Installed (/etc/systemd/system/oimate.service) — systemd state: active
  ```
- **公网验证命令**：
  ```bash
  curl -sS -X POST -H "Authorization: Bearer <OIMATE_API_TOKEN>" \
    "https://<API_DOMAIN>/v1/sessions/20261211-144105-09b9c4/compact"; echo
  ```

---

## 七、已上线远程 API 契约速查（供第二阶段 Mac OI 接入对照）

所有 `/v1/*` 接口均需携带请求头 `Authorization: Bearer <OIMATE_API_TOKEN>`（缺失或错误返回 `401`）；默认关闭 `/docs`、`/redoc` 与 `/openapi.json`（返回 `404`）。

| 方法与路径 | 请求体 / 查询参数 | 响应说明 |
| :--- | :--- | :--- |
| `GET /v1/health` | 无 | `200`：`status`、`model`、`workspace`、`approval_mode`、`tools_count` |
| `GET /v1/sessions` | `?limit=20&channel=oi&include_subagents=false` | `200`：按最近活跃倒序返回会话摘要列表（含 `mode`、`preview`） |
| `POST /v1/sessions` | 可选 `{"mode":"agent"\|"chat","channel":"oi","approval_mode":"auto"\|"manual"}` | `201`：创建并冻结静态前缀，返回 `session_id`、`prefix_hash`、`tool_names` |
| `GET /v1/sessions/{id}` | 无 | `200`：无锁只读返回会话元信息、累计 `usage` 与历史 `turns`（含工具摘要） |
| `POST /v1/sessions/{id}/turns` | `{"message":"...","approval_mode":"auto"\|"manual"}` | `200` SSE 流（`turn_start` / `reasoning_delta` / `text_delta` / `tool_start` / `approval_required` / `tool_approval` / `tool_finish` / `compaction` / `turn_done` / `turn_cancelled` / `error` + `: ping` 保活）；并发占用返回 `409` |
| `POST /v1/sessions/{id}/approvals/{approval_id}` | `{"approved":true\|false}` | `200` 唤醒挂起审批；不存在返回 `404`，已处理返回 `409` |
| `POST /v1/sessions/{id}/cancel` | 无 | `200` 取消运行中轮次并由 L2 补写配对 `cancelled` `tool_result` |
| `POST /v1/sessions/{id}/compact` | 无 | `200` 手动触发上下文压缩，返回 `status`（`compacted`/`skipped`/`failed`）与压缩前后 Token 数；锁冲突返回 `409` |

---

## 八、服务器配置路径与日常运维速查

### 1. 关键配置文件清单（按路径速查）

| 配置项 | 服务器路径 | 说明 |
| :--- | :--- | :--- |
| OIMate 主配置 | `/root/.oimate/config.toml` | 模型、工具策略、`[im]`、`[api]`、`[retrieval]` |
| 后台服务密钥 | `/root/.oimate/daemon.env`（`chmod 600`） | `DEEPSEEK_API_KEY`、`TAVILY_API_KEY`、`OIMATE_API_TOKEN` 等 |
| OIMate 运行日志 | `/root/.oimate/logs/daemon.log` | `oimate serve` 统一后台标准输出与错误日志 |
| 会话数据库 | `/root/.oimate/sessions/sessions.db` | 所有 CLI / API / 飞书 / Cron 会话事件库（SQLite WAL） |
| 定时任务清单 | `/root/.oimate/cron/jobs.toml` | Cron 任务声明文件（分钟级热加载） |
| `systemd` 托管文件 | `/etc/systemd/system/oimate.service` | 由 `oimate service install` 自动生成 |
| Nginx 站点配置 | `/etc/nginx/sites-available/oimate` | 反代 `127.0.0.1:8765`、HTTPS、HTTP/2、关闭 SSE 缓冲 |
| HTTPS 证书目录 | `/etc/letsencrypt/live/<API_DOMAIN>/` | Let's Encrypt 证书与私钥（`certbot.timer` 自动续期） |
| 内核 BBR 参数 | `/etc/sysctl.conf` | `net.core.default_qdisc = fq` 与 `tcp_congestion_control = bbr` |

### 2. 日常运维常用命令

```bash
# 查看后台服务状态与最近日志
cd ~/OIMate && uv run oimate service status
tail -n 50 ~/.oimate/logs/daemon.log

# 修改 config.toml 或 daemon.env 后重启生效
sudo systemctl restart oimate.service

# 拉取 OIMate 新代码并重启后台
cd ~/OIMate && git pull --ff-only && uv sync && sudo systemctl restart oimate.service

# 查看当前 OIMATE_API_TOKEN（填到 Mac OI 钥匙串用）
grep '^OIMATE_API_TOKEN=' ~/.oimate/daemon.env | cut -d= -f2-

# 查看近期会话（含 OI / 飞书 / Cron）与回放任意会话
cd ~/OIMate && uv run oimate sessions --all
cd ~/OIMate && uv run oimate trace <session_id>

# 检查 Nginx 配置、重载及测试 HTTPS 证书自动续期
sudo nginx -t && sudo systemctl reload nginx
sudo certbot certificates
sudo certbot renew --dry-run
```


# OIMate 远程 API 接口文档（v1）

> 适用范围：任意外部客户端（桌面启动器、Web UI、自动化脚本等）对接云端常驻的 `oimate serve`（FastAPI + SSE 网关，源码见 `src/oimate/api/server.py`）。
> 机器可读 OpenAPI 3.1 规范：由 FastAPI 自动导出的 [docs/openapi.json](openapi.json)（可导入 Postman / Apifox / Swagger 或供代码生成）；本文档补充 SSE 事件流细节与交互时序。

---

## 一、接入基础

### 1. 基础地址与传输协议
- **生产入口**：`https://<API_DOMAIN>`（由前置 Nginx 提供 TLS 与 HTTP/2，后端仅监听本机 `127.0.0.1:8765`）
- **请求编码**：`Content-Type: application/json`（UTF-8）
- **流式协议**：对话执行接口返回标准 Server-Sent Events（`text/event-stream; charset=utf-8`）
- **文档端点**：生产实例默认关闭 `/docs`、`/redoc` 与 `/openapi.json`（均返回 `404`）

### 2. 鉴权规则
所有 `/v1/*` 接口（含 `/v1/health`）均强制校验 Bearer Token：

```http
Authorization: Bearer <OIMATE_API_TOKEN>
```

- 服务端采用常量时间比对（`hmac.compare_digest`）；
- 缺失请求头、前缀非 `Bearer ` 或 Token 不匹配时返回 `401 Unauthorized`。

### 3. 统一错误响应格式

所有非 2xx 错误均返回统一 JSON 结构：

```json
{
  "error": {
    "code": "unauthorized",
    "message": "Missing or invalid Bearer token."
  }
}
```

| HTTP 状态码 | `error.code` | 触发原因 |
| :---: | :--- | :--- |
| `401` | `unauthorized` | 缺失或无效的 `Authorization: Bearer` 令牌 |
| `404` | `session_not_found` | 指定的 `session_id` 不存在 |
| `404` | `approval_not_found` | 指定的 `approval_id` 不存在、不属于该会话或已结束 |
| `409` | `session_busy` | 同一 `session_id` 当前已有正在运行的对话轮次 |
| `409` | `session_locked` | 该会话正被其他进程（如终端 CLI、飞书 IM）持锁占用 |
| `409` | `approval_already_resolved` | 该 `approval_id` 已被重复提交或已超时结束 |
| `422` | `validation_error` | 请求参数或 JSON 字段未通过校验 |
| `500` | `session_corrupted` | 会话数据库记录损坏无法解析 |

### 4. 核心行为与并发约定
- **模式冻结（Prefix Cache 不变量）**：每个会话在 `POST /v1/sessions` 创建时确定 `mode`（`agent` 或 `chat`）并冻结工具集与静态前缀；同一会话后续调用 `/turns` 或 `/compact` 均沿用创建时的 `mode`，中途不动态增删工具。
- **单会话串行**：同一 `session_id` 同时仅允许一个活跃 turn（并受跨进程文件锁保护），并发写入直接返回 `409`。
- **审批模式切换**：`approval_mode`（`auto` / `manual`）可在建会话时指定，也可在每次 `POST /turns` 请求体中动态覆盖（服务端按进程内存记住该会话最新设置，缺省回退服务端 `config.policy.approval_mode`）。
- **连接断开保护**：若客户端在 SSE 流传输中途断开连接或调用 `/cancel`，服务端会自动取消后台任务并由内核补写配对的 `cancelled` 工具结果、释放会话锁，确保会话日志始终完整可恢复。

---

## 二、接口总览

| # | 方法与路径 | 用途 |
| :---: | :--- | :--- |
| 1 | `GET /v1/health` | 校验连通性、Token 与服务端基础元信息 |
| 2 | `GET /v1/sessions` | 列出云端已有会话（按最近活跃倒序，支持 `channel` 过滤） |
| 3 | `POST /v1/sessions` | 创建新会话（`agent` 或 `chat`）并冻结静态前缀 |
| 4 | `GET /v1/sessions/{session_id}` | 无锁只读拉取会话元信息、累计用量与历史轮次 |
| 5 | `POST /v1/sessions/{session_id}/turns` | 发送一条消息并以 **SSE 事件流** 接收实时执行过程与回复 |
| 6 | `POST /v1/sessions/{session_id}/approvals/{approval_id}` | 提交挂起工具调用的人工审批结果（允许 / 拒绝） |
| 7 | `POST /v1/sessions/{session_id}/cancel` | 主动取消该会话当前运行中的轮次 |
| 8 | `POST /v1/sessions/{session_id}/compact` | 手动触发该会话的上下文压缩 |

---

## 三、接口详情

### 1. 健康检查 — `GET /v1/health`

用于客户端「测试连接」与展示服务端运行概览。

- **响应 `200 OK`**：
  ```json
  {
    "status": "ok",
    "model": "deepseek-v4.1-flash-1017",
    "workspace": "/root/OIMate",
    "approval_mode": "auto",
    "tools_count": 16,
    "context_window": 1048576,
    "compact_threshold": 0.8
  }
  ```

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `status` | `string` | 固定 `"ok"` |
| `model` | `string` | 服务端当前配置的模型名称 |
| `workspace` | `string` | 服务端默认工作区绝对路径 |
| `approval_mode` | `"auto" \| "manual"` | 服务端默认审批模式 |
| `tools_count` | `integer` | `agent` 模式当前可用工具总数（内置工具 + 已连接 MCP 工具） |
| `context_window` | `integer` | 服务端配置的模型上下文窗口大小（单位：Token） |
| `compact_threshold` | `number` | 自动触发上下文压缩的窗口占比阈值（如 `0.8` 表示 80%） |

---

### 2. 列出会话 — `GET /v1/sessions`

按最近活跃时间倒序返回云端会话摘要列表。

- **Query 参数**：

| 参数 | 类型 | 必填 | 默认值 | 说明 |
| :--- | :--- | :---: | :---: | :--- |
| `limit` | `integer` | 否 | `20` | 返回条数上限，范围 `1..100` |
| `channel` | `string` | 否 | `null` | 按入口渠道精确过滤（如 `oi`、`feishu`、`api`），不传返回全部 |
| `include_subagents` | `boolean` | 否 | `false` | 是否包含派生的只读子代理会话 |

- **响应 `200 OK`**：
  ```json
  {
    "sessions": [
      {
        "session_id": "20261211-144105-09b9c4",
        "mode": "agent",
        "channel": "oi",
        "session_kind": "interactive",
        "workspace": "/root/OIMate",
        "model": "deepseek-v4.1-flash-1017",
        "created_at": "2026-12-11T14:41:05.123Z",
        "updated_at": "2026-12-11T14:41:12.456Z",
        "event_count": 6,
        "preview": "读取 pyproject.toml，用一句话说出项目名和版本号"
      }
    ]
  }
  ```

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `session_id` | `string` | 会话唯一 ID |
| `mode` | `"agent" \| "chat"` | 会话模式（由首条事件是否挂载工具决定） |
| `channel` | `string \| null` | 入口渠道标识（终端会话为 `null`，飞书为 `"feishu"`） |
| `session_kind` | `"interactive" \| "subagent" \| "scheduled"` | 会话类型 |
| `workspace` | `string` | 会话绑定的云端工作区路径 |
| `model` | `string` | 创建会话时记录的模型名 |
| `created_at` | `string` | 创建时间（UTC ISO-8601，精确到毫秒） |
| `updated_at` | `string` | 最后一条事件时间（UTC ISO-8601） |
| `event_count` | `integer` | 该会话已落库的事件总数 |
| `preview` | `string` | 最近一条用户消息的单行摘要（最多 120 字符） |

---

### 3. 创建会话 — `POST /v1/sessions`

创建新会话、冻结静态前缀并写入 `session_start` 事件。允许空请求体（等价于 `{}`）。

- **请求体（可选 JSON 对象）**：

| 字段 | 类型 | 必填 | 默认值 | 校验规则 |
| :--- | :--- | :---: | :---: | :--- |
| `mode` | `"agent" \| "chat"` | 否 | `"agent"` | `agent` 挂载全部内置与 MCP 工具；`chat` 无工具纯对话 |
| `channel` | `string` | 否 | `"api"` | 匹配 `^[A-Za-z0-9_-]{1,32}$`（建议客户端传独立标识，如 `"oi"`） |
| `approval_mode` | `"auto" \| "manual" \| null` | 否 | `null` | 缺省沿用服务端 `config.policy.approval_mode` |

- **响应 `201 Created`**：
  ```json
  {
    "session_id": "20261211-144105-09b9c4",
    "mode": "agent",
    "channel": "oi",
    "workspace": "/root/OIMate",
    "model": "deepseek-v4.1-flash-1017",
    "created_at": "2026-12-11T14:41:05.123Z",
    "prefix_hash": "553194fa5e2388bf",
    "approval_mode": "auto",
    "tool_names": ["cron_manage", "edit_file", "glob", "grep", "load_skill", "memory", "notes_search", "read_file", "save_skill", "session_search", "shell", "subagent", "todo_write", "web_fetch", "web_search", "write_file"]
  }
  ```

---

### 4. 获取会话详情与历史 — `GET /v1/sessions/{session_id}`

无锁只读拉取指定会话的元信息、整会话累计 Token 用量与按轮次整理好的历史问答及工具执行摘要（供客户端启动或切换会话时恢复展示）。

- **响应 `200 OK`**：
  ```json
  {
    "session_id": "20261211-144105-09b9c4",
    "mode": "agent",
    "channel": "oi",
    "session_kind": "interactive",
    "workspace": "/root/OIMate",
    "model": "deepseek-v4.1-flash-1017",
    "created_at": "2026-12-11T14:41:05.123Z",
    "updated_at": "2026-12-11T14:41:12.456Z",
    "prefix_hash": "553194fa5e2388bf",
    "approval_mode": "auto",
    "tool_names": ["..."],
    "usage": {
      "uncached_input_tokens": 7394,
      "cache_read_tokens": 6656,
      "cache_write_tokens": 0,
      "output_tokens": 64,
      "prompt_tokens": 14050,
      "cache_hit_rate": 0.4737
    },
    "context": {
      "tokens": 6842,
      "window": 1048576,
      "compact_threshold": 0.8,
      "usage_ratio": 0.0065
    },
    "turns": [
      {
        "sequence": 2,
        "created_at": "2026-12-11T14:41:05.500Z",
        "user_message": "读取 pyproject.toml，用一句话说出项目名和版本号",
        "assistant_message": "项目名是 `oimate`，版本号是 `0.1.0`。",
        "tools": [
          {
            "call_id": "call_bbc048180a7f43a2a80a5006",
            "tool_name": "read_file",
            "status": "ok",
            "is_error": false,
            "duration_ms": 0
          }
        ]
      }
    ]
  }
  ```

- **错误**：`404 session_not_found`、`500 session_corrupted`。

---

### 5. 发送消息与流式对话 — `POST /v1/sessions/{session_id}/turns`

向指定会话发起一轮对话，服务端加锁打开会话并以 **SSE** 实时推送执行事件与文本增量。

- **请求体**：

| 字段 | 类型 | 必填 | 默认值 | 说明 |
| :--- | :--- | :---: | :---: | :--- |
| `message` | `string` | 是 | — | 用户输入，去除首尾空白后不能为空 |
| `approval_mode` | `"auto" \| "manual" \| null` | 否 | `null` | 可选覆盖本轮及后续默认审批模式 |

- **前置错误（未进入 SSE 流前直接返回 JSON）**：
  - `404 session_not_found`：会话不存在
  - `409 session_busy`：该会话当前已有活跃轮次正在执行
  - `409 session_locked`：该会话被其他进程持锁占用
  - `422 validation_error`：`message` 为空或字段非法

- **成功响应头（`200 OK`）**：
  ```http
  Content-Type: text/event-stream; charset=utf-8
  Cache-Control: no-cache, no-transform
  Connection: keep-alive
  X-Accel-Buffering: no
  ```

- **SSE 帧格式与心跳**：
  - 每条业务事件严格按双换行分隔：
    ```text
    event: <event_name>
    data: <single-line JSON>

    ```
  - 空闲超过 `sse_ping_interval_s`（默认 `15.0s`，例如模型长思考、工具执行或等待人工审批期间）时，服务端推送一行 SSE 注释作为保活心跳：
    ```text
    : ping

    ```
    客户端应忽略所有以 `:` 开头的注释行。

- **全部 11 种 SSE 事件定义**：

| `event` 名称 | 触发时机 | `data` JSON 结构 |
| :--- | :--- | :--- |
| `turn_start` | 轮次开始（恒为首帧） | `{"session_id": str, "turn_id": str, "mode": "agent"\|"chat", "approval_mode": "auto"\|"manual"}` |
| `reasoning_delta` | 思考模型流式输出思考片段 | `{"text": str}` |
| `text_delta` | 模型流式输出正文片段（与工具输出严格隔离） | `{"text": str}` |
| `tool_start` | 某次工具调用即将进入审批/执行 | `{"call_id": str, "tool_name": str, "arguments": object}` |
| `approval_required` | Gatekeeper 需要人工确认，后台挂起等待审批接口回传 | `{"approval_id": str, "call_id": str, "tool_name": str, "reason": str, "reviewer_reason": str\|null, "arguments": object, "timeout_s": int}` |
| `tool_approval` | Gatekeeper 审批得出最终结论 | `{"call_id": str, "tool_name": str, "decision": "allow"\|"auto_approved"\|"ask_approved"\|"ask_denied"\|"deny", "reason": str, "scope": "once"\|"rule"}` |
| `tool_finish` | 工具执行结束（含被拒/超时/报错/子代理摘要） | `{"call_id": str, "tool_name": str, "status": "ok"\|"error"\|"denied"\|"timeout"\|"cancelled", "is_error": bool, "duration_ms": int, "preview": str, "artifact_path": str\|null, "subagent_session_id": str\|null, "subagent_label": str\|null, "subagent_steps": int\|null}` |
| `compaction` | 本轮触发了自动上下文压缩 | `{"status": "compacted"\|"skipped", "tokens_before": int, "tokens_after": int, "reason": str}` |
| `turn_done` | 本轮正常结束（终结帧） | `{"steps": int, "stop_reason": str, "usage": TokenUsage, "context": ContextStatus}` |
| `turn_cancelled` | 本轮因 `/cancel` 或断连被取消（终结帧） | `{"session_id": str, "turn_id": str}` |
| `error` | 执行期间出现错误（如模型接口异常、内部错误） | `{"code": str, "message": str}` |

> **说明**：
> - `tool_finish.preview` 为单行裁剪预览（最多 400 字符）；若触发超长输出落盘，`artifact_path` 为云端落盘路径。
> - `TokenUsage` 结构统一为：`{"uncached_input_tokens": int, "cache_read_tokens": int, "cache_write_tokens": int, "output_tokens": int, "prompt_tokens": int, "cache_hit_rate": float}`（`cache_hit_rate` 为 `0.0..1.0` 四位小数，如 `0.9234` 表示 `92.34%`）。
> - `ContextStatus` 结构统一为：`{"tokens": int, "window": int, "compact_threshold": float, "usage_ratio": float}`，其中 `tokens` 与服务端自动压缩、`/compact` 同口径（按当前投影上下文与工具定义估算，压缩后会立刻下降），`usage_ratio` 为 `round(tokens / window, 4)`。

---

### 6. 提交工具审批 — `POST /v1/sessions/{session_id}/approvals/{approval_id}`

当 SSE 推送 `approval_required` 事件时，客户端通过此接口提交人工决定，唤醒云端挂起的工具调用。

- **请求体**：
  ```json
  {
    "approved": true
  }
  ```
- **响应 `200 OK`**：
  ```json
  {
    "status": "accepted",
    "approval_id": "apr_a1b2c3d4e5f60718",
    "approved": true
  }
  ```
- **超时与错误**：
  - 若在 `approval_timeout_s`（默认 180 秒）内未提交，云端自动按拒绝（`ask_denied`）继续执行并收尾，随后关闭该 `approval_id`；
  - `approval_id` 不存在、不属于该 `session_id` 或已超时清理 → `404 approval_not_found`；
  - 已被处理过再次提交 → `409 approval_already_resolved`。

---

### 7. 取消当前轮次 — `POST /v1/sessions/{session_id}/cancel`

主动中断指定会话正在运行中的轮次（包括正在等待人工审批、模型流式输出或工具执行中的状态）。

- **请求体**：无
- **响应 `200 OK`**：
  - 正在取消：
    ```json
    {
      "status": "cancelling",
      "session_id": "20261211-144105-09b9c4",
      "turn_id": "turn_f5d58658a797"
    }
    ```
  - 当前无运行中任务：
    ```json
    {
      "status": "idle",
      "session_id": "20261211-144105-09b9c4"
    }
    ```

---

### 8. 手动上下文压缩 — `POST /v1/sessions/{session_id}/compact`

手动触发指定会话的非破坏式上下文压缩（保留最近完整轮次，将较早历史生成结构化摘要并刷新静态前缀快照写入 `compaction` 事件）。

- **请求体**：无
- **响应 `200 OK`**：
  ```json
  {
    "session_id": "20261211-144105-09b9c4",
    "status": "compacted",
    "tokens_before": 18200,
    "tokens_after": 3100,
    "reason": "",
    "not_shorter": false,
    "warnings": [],
    "prefix_hash": "9a1b2c3d4e5f6789",
    "context": {
      "tokens": 3100,
      "window": 1048576,
      "compact_threshold": 0.8,
      "usage_ratio": 0.003
    }
  }
  ```

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `session_id` | `string` | 会话 ID |
| `status` | `"compacted" \| "skipped" \| "failed"` | `compacted` 成功压缩；`skipped` 历史太短无需压缩；`failed` 摘要模型失败（原历史不变） |
| `tokens_before` | `integer` | 压缩前估算上下文 Token 数 |
| `tokens_after` | `integer` | 压缩后估算上下文 Token 数 |
| `reason` | `string` | 跳过或失败原因说明（成功时通常为空串） |
| `not_shorter` | `boolean` | 压缩后是否未比压缩前更短 |
| `warnings` | `string[]` | 重载规则/记忆时的可选告警列表 |
| `prefix_hash` | `string` | 压缩后当前生效的静态前缀短哈希 |
| `context` | `ContextStatus` | 压缩后的当前活跃上下文窗口占用估算 |

- **错误**：`404 session_not_found`、`409 session_busy`（当前有轮次在跑）、`409 session_locked`（被外部进程持锁）、`500 session_corrupted`。

---

## 四、典型交互时序（含审批与取消）

```text
Client                                   OIMate API (FastAPI + SSE)
  │                                                  │
  │ 1. GET /v1/health                                │
  ├─────────────────────────────────────────────────►│ 200 {status:"ok", model, tools_count}
  │                                                  │
  │ 2. GET /v1/sessions?channel=oi&limit=1           │
  ├─────────────────────────────────────────────────►│ 200 {sessions:[...]} (有则 GET /v1/sessions/{id})
  │    (无历史或开新会话) POST /v1/sessions           │
  ├─────────────────────────────────────────────────►│ 201 {session_id, mode, prefix_hash}
  │                                                  │
  │ 3. POST /v1/sessions/{id}/turns {message}        │
  ├─────────────────────────────────────────────────►│ 200 text/event-stream
  │◄══════════ event: turn_start ════════════════════│
  │◄══════════ event: tool_start ════════════════════│
  │◄══════════ event: approval_required (apr_xxx) ═══│ (后台协程挂起，每 15s 发 : ping 保活)
  │                                                  │
  │ 4. POST /v1/sessions/{id}/approvals/apr_xxx      │
  │    {approved: true}                              │
  ├─────────────────────────────────────────────────►│ 200 {status:"accepted"}
  │◄══════════ event: tool_approval (ask_approved) ══│
  │◄══════════ event: tool_finish (status:"ok") ═════│
  │◄══════════ event: text_delta (逐字流式正文) ══════│
  │◄══════════ event: turn_done (steps, usage) ══════│ (流关闭，释放会话锁)
  │                                                  │
  │ (可选中断) POST /v1/sessions/{id}/cancel          │
  ├─────────────────────────────────────────────────►│ 200 {status:"cancelling"} + 补写 cancelled
  │                                                  │
  │ (可选压缩) POST /v1/sessions/{id}/compact         │
  ├─────────────────────────────────────────────────►│ 200 {status:"compacted", tokens_before, after}
```

---

## 五、`curl` 联调参考

```bash
BASE_URL="https://<API_DOMAIN>"
TOKEN="<OIMATE_API_TOKEN>"

# 1. 健康检查
curl -sS -H "Authorization: Bearer $TOKEN" "$BASE_URL/v1/health"; echo

# 2. 创建会话（agent 模式，自定义 channel）
SID=$(curl -sS -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mode":"agent","channel":"oi","approval_mode":"auto"}' \
  "$BASE_URL/v1/sessions" | python3 -c "import sys,json; print(json.load(sys.stdin)['session_id'])")

# 3. 发送流式问答（SSE）
curl -N -sS -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"message":"读取 pyproject.toml，说出项目名和版本"}' \
  "$BASE_URL/v1/sessions/$SID/turns"

# 4. 查看会话列表与详情
curl -sS -H "Authorization: Bearer $TOKEN" "$BASE_URL/v1/sessions?channel=oi&limit=10"; echo
curl -sS -H "Authorization: Bearer $TOKEN" "$BASE_URL/v1/sessions/$SID"; echo

# 5. 提交审批（收到 approval_required 时在另一个终端执行）
curl -sS -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"approved":true}' \
  "$BASE_URL/v1/sessions/$SID/approvals/<approval_id>"; echo

# 6. 取消当前轮次 / 手动压缩上下文
curl -sS -X POST -H "Authorization: Bearer $TOKEN" "$BASE_URL/v1/sessions/$SID/cancel"; echo
curl -sS -X POST -H "Authorization: Bearer $TOKEN" "$BASE_URL/v1/sessions/$SID/compact"; echo
```

<div align="center">

# OIMate

**本地优先、极简可控、对 KV Prefix Cache 友好的个人 AI Agent Harness**

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![uv](https://img.shields.io/badge/Managed%20by-uv-DE5FE9)](https://docs.astral.sh/uv/)
[![Tests](https://img.shields.io/badge/Tests-239%20passed-2ea44f)](#开发与测试)
[![Ruff](https://img.shields.io/badge/Lint-Ruff-D7FF64?logo=ruff&logoColor=black)](https://docs.astral.sh/ruff/)
[![Architecture](https://img.shields.io/badge/Architecture-4--Layer%20Strict-0969DA)](#系统架构)

**中文** · [English](README_EN.md)

[快速开始](#快速开始) · [功能一览](#功能一览) · [核心设计](#核心工程特性) · [系统架构](#系统架构) · [内置工具与命令](#内置工具与命令速查) · [配置参考](#完整配置示例) · [实测数据](#实测与评测数据)

</div>

<br>

<table>
  <tr>
    <td align="center" width="74%">
      <img src="docs/images/demo-oi-desktop.jpg" alt="OI 桌面端通过 FastAPI HTTP+SSE 网关调用 OIMate 演示" width="100%">
      <br>
      <sub><b>OI 桌面端</b>（FastAPI HTTP+SSE 网关）：思考折叠、工具耗时轨迹与流式 Markdown</sub>
    </td>
    <td align="center" width="26%">
      <img src="docs/images/demo-feishu-mobile.jpg" alt="飞书手机端单聊交互卡片与缓存命中率页脚演示" width="100%">
      <br>
      <sub><b>飞书单聊</b>（WebSocket 长连接）：卡片回复与 <code>98.2%</code> Cache 命中页脚</sub>
    </td>
  </tr>
</table>

---

## 为什么做 OIMate？

**核心理念：`Agent = Model + Harness`**。模型负责推理与决策，Harness 负责上下文工程、工具执行、安全护栏、持久化与可观测性。

OIMate 不依赖 LangChain / LangGraph 等重型编排框架，也不引入 `torch` / `faiss` 等重量级本地机器学习依赖；核心运行时用克制的 Python 3.12 代码实现，主循环一目了然，同时覆盖从**终端交互**、**本地笔记混合检索**到**飞书 IM 双向审批 + 定时任务常驻守护**的完整个人助理闭环。

> **真实生产级实测**：在云端 Ubuntu 服务器上连续驻留 **16.5 小时**（跨日经历 9h15m 与 5h30m 静默），通过手机飞书单聊完成 **38 轮、135 步、97 次工具调用**（含 2 次 15 步只读子代理协同），全程 **0 框架错误**，819 万总输入 Token 实现 **92.3% Prefix Cache 命中率**。详见 [飞书长程实测日志](docs/logs/2026-12-06-im-feishu-session.md)。

---

## 功能一览

下面先用一张表概览 OIMate 当前已落地的全部能力；想了解背后的缓存、并发、安全与检索实现细节，请继续看下一节「核心工程特性」。

| 能力域 | 已实现功能 |
| :--- | :--- |
| **多端对话与会话互通** | 交互式终端 Agent（`oimate`）与无工具纯对话（`oimate chat`）；流式 Markdown 渲染与 Thinking 折叠（`/thinking [on\|off]`）；`resume` 跨端恢复（终端可直接续接飞书或定时任务会话）；飞书 WebSocket 单聊与流式单卡片刷新；可选 FastAPI HTTP+SSE 远程网关（供桌面端/脚本接入）；`OIMATE_HOME` 多环境隔离 |
| **文件、搜索与命令** | `read_file` 行号分页读取；`write_file` 新建/覆写、`edit_file` 精确唯一替换；`glob` 文件模式匹配与 `grep` 正则检索；`shell` 异步执行与超时清理；每会话独立 `scratch/` 临时目录与超长输出落盘分页续读 |
| **联网调研** | `web_search`（Tavily 联网搜索）与 `web_fetch`（网页正文抓取与纯文本提取），外部结果统一包裹 `<untrusted_content>` 隔离边界 |
| **记忆、规则与知识库** | 全局与工作区 `AGENTS.md` 自动加载；文件化长期记忆（`USER.md` / `MEMORY.md`）与 `memory` 管理；可复用工作流 Skills（`load_skill` / `save_skill`）；跨历史会话全文检索（`session_search`）；纯文本/Markdown 笔记三阶段混合检索（`notes_search`） |
| **规划、子代理与 MCP** | `todo_write` 多步任务清单维护；`subagent` 派生独立上下文只读子代理并仅回传精炼摘要；通过标准 Stdio MCP Client 接入外部工具并做命名空间隔离 |
| **定时任务与常驻后台** | 声明式 `~/.oimate/cron/jobs.toml` 调度与分钟级热加载；对话内通过 `cron_manage` 增删查改与启停；`oimate serve` 单进程统一托管飞书 IM、HTTP+SSE 网关与 Cron 并主动推送结果卡片；`oimate service` 一键管理 `systemd` / `launchd` 开机自启 |
| **安全护栏与分级审批** | `auto`（审查模型自动放行 + 不确定/拒绝升人工）与 `manual`（逐条确认）双模式，支持 `/mode` 实时切换；危险 Shell 正则硬拦截；写前必读与防陈旧；Doom-Loop 连续失败熔断；`memory`、`save_skill` 及非 `list` `cron_manage` 强制人工确认；飞书交互卡片与 `y`/`n` 文字双向审批 |
| **上下文与会话恢复** | 上下文接近阈值自动压缩与手动 `/compact`（保留原始历史，支持二次连续压缩）；Append-only SQLite WAL 会话库；多进程文件锁防并发覆盖；`Ctrl+C` 优雅中断且会话始终可恢复 |
| **可观测、运维与评测** | `sessions` 会话列表与索引重建；`trace` 回放完整时间线、工具耗时、子代理汇总与 Cache 命中率；`eval` 12 题端到端基准、上下文压缩召回评测、真实会话只读压缩回放与离线 A/B 对比；`index` 笔记索引运维与 `Hit@K` / `Recall@K` / `MRR` / `nDCG@K` 离线评测 |
| **多模型与安全配置** | 任意 OpenAI 兼容模型（OpenAI / DeepSeek / Qwen / Ollama 等），支持推理模型全轮 `reasoning_content` 回放与多厂商 Cache 用量统计；可选 `/v1/embeddings` 与 `/v1/rerank`（或 `/reranks`）；`config.toml` + 环境变量 + CLI 三层配置，所有密钥仅从环境变量读取 |

---

## 核心工程特性

### 1. KV Prefix Cache 优先的上下文工程
- **静态前缀冻结与哈希校验**：System Prompt、按字典序固定排列的 Tool Schema、全局/工作区 `AGENTS.md`、长期记忆全文及 Skills 索引在会话启动时冻结为快照，并写入 `prefix_hash`；一个压缩周期内保持字节级不变。
- **确定性纯函数投影**：发给模型的 `messages` 由 SQLite 事件流纯函数投影生成，不读磁盘；动态时间与工作区状态在写入 `user_message` 时即固化进事件，确保同一事件流在 `resume` 或重放时字节级一致。
- **写时落盘（Spill-on-Write）**：超长工具输出在入库前自动落盘至 `sessions/<id>/outputs/<call_id>.txt`（按 1,000 字符折行以便分页续读），上下文仅保留首尾片段与文件路径，不回溯改写历史消息，避免击穿缓存。
- **非破坏式自动压缩**：输入接近上下文阈值（默认 80%）时，在完整轮次边界安全切分（绝不拆开成对的 `assistant_message` 与 `tool_result`），将待压缩历史整理为纯文本抄本，通过独立的无工具摘要请求生成结构化摘要并追加 `compaction` 事件，原始历史完整留存。
- **无副作用计划复述**：`todo_write` 仅将格式化清单写入尾部 `tool_result`，绝不污染 System Prompt，在长任务中保持计划聚焦且不破坏前缀缓存。

### 2. 事件溯源、多进程并发安全与可观测性
- **单一 SQLite WAL 事件库**：所有会话以 append-only 方式写入 `~/.oimate/sessions/sessions.db`，每条事件立即提交，天然支持 `resume`、`sessions`、`trace` 与跨端互通（终端可直接 `resume` 飞书或定时任务会话）。
- **工具调用严格成对**：无论执行成功、被拒、超时、熔断或 `Ctrl+C` 优雅取消，每个 `tool_call` 必然配对写入唯一一条 `tool_result`，保证任意时刻中断后均可无损恢复。
- **多进程会话并发守卫**：通过跨进程会话文件锁、`BEGIN IMMEDIATE` 写事务抖动重试与 `(session_id, sequence)` 唯一序号约束，防止 CLI、飞书 IM、SSE 网关与 Cron 同时写入造成静默覆盖。
- **多厂商 Usage 归一化**：L0 将输入 Token 归一化为 `uncached_input_tokens` / `cache_read_tokens` / `cache_write_tokens` / `output_tokens` 四个互斥分桶，统一兼容 OpenAI、Qwen 与 DeepSeek 缓存读取口径（`cache_write_tokens` 当前固定为 `0`），并支持新一代思考模型全轮 `reasoning_content` 回放（Preserved Thinking）以保持跨轮前缀字节稳定。

### 3. 确定性安全护栏与分层审批
所有工具调用均经过固定管线：**参数校验 → 写前必读与防陈旧检查（`write_file` / `edit_file`） → Gatekeeper 审批 → 执行 → 超长输出写时落盘（非 `read_file`） → Doom-Loop 检测与写入 `tool_result`**。
- **双审批模式（`auto` / `manual`）**：
  - `auto`（默认）：由独立的无前缀 `AutoReviewer` 审查模型评估中低风险写/执行/外部 MCP 调用，安全则自动放行，拿不准或拒绝时 fail-closed 升级为人工确认；
  - `manual`：每次非只读/非联网默认放行调用弹窗确认（`[y]` 本次允许 / `[n]` 拒绝，无会话级免确认授权）。
- **硬性底线不可绕过**：危险 Shell 命令正则硬拦截、写前必读与防陈旧检查（`read_tracking`）、`web_fetch` 仅限 `http/https` + 禁 URL 内嵌凭证 + 响应体与重定向跳数上限 + `<untrusted_content>` 不可信边界包裹、Doom-Loop 熔断（同参数连续失败 3 次提醒换策略、5 次终止），以及 `memory`、`save_skill` 与非只读 `cron_manage` 写操作强制人工确认。

### 4. 三层正交的个性化与知识体系
OIMate 将长期知识清晰拆分为三个互不重叠的维度，零冗余索引、不膨胀提示词：

| 层次 | 载体 | 检索方式 | 典型用途 |
| :--- | :--- | :--- | :--- |
| **长期记忆 & Skills** | `~/.oimate/memory/{USER,MEMORY}.md`<br>`~/.oimate/skills/<name>/SKILL.md` | 记忆全文与 Skills 索引进入静态前缀；Skill 正文通过 `load_skill` 按需加载 | 用户偏好、稳定约定、沉淀可复用的工作流 |
| **历史会话检索** | `~/.oimate/sessions/search_index.db`（从 `sessions.db` 派生） | `session_search`（SQLite FTS5，跨会话检索并按需回溯） | 查找过去做过的排查、命令与结论 |
| **纯文本笔记混合检索** | `~/.oimate/notes/` + 自定义 `note_dirs` | `notes_search`（三阶段漏斗：FTS5 BM25 + 可选向量余弦 → RRF 融合 → 可选 `/v1/rerank` / `/reranks` 精排） | 精准检索个人 Markdown / 纯文本知识库 |

> 笔记索引库 `~/.oimate/index/notes_index.db` 完全采用 Python 标准库 `sqlite3` + Python 3.12 C 级 `math.sumprod` + `httpx` 实现，零重型 ML 依赖；支持按标题层级切块、增量同步、模型变更指纹校验，以及 `oimate index eval` 离线检索评测（`Hit@K`、`Recall@K`、`MRR`、`nDCG@K`）。

### 5. 生态扩展与全天候多端触达
- **Stdio MCP Client**：基于官方 `mcp` SDK 接入任意外部 stdio MCP Server，自动做命名空间隔离，且外部工具同样受 Gatekeeper 权限与审批管控。
- **只读子代理（`subagent`）**：针对大型调研或代码审查派生独立上下文窗口的只读子代理，执行完毕仅回传精炼摘要，避免主会话上下文爆炸，并将子代理 Token 消耗汇总至父会话 `trace`。
- **统一常驻服务（`oimate serve`：飞书 IM + HTTP+SSE 网关 + Cron）**：
  - 官方飞书 WebSocket 长连接（无需公网 IP 或 Webhook 域名），流式单卡片原地刷新；
  - 交互卡片按钮 + 聊天文字快车道（回复 `y`/`n`）双向审批；
  - 内置可选 **FastAPI HTTP+SSE 远程网关**（`src/oimate/api/`，Bearer Token 鉴权、会话管理、流式对话、异步审批、取消与手动 `/compact`），完整接口说明见 [docs/api.md](docs/api.md) 与 [docs/openapi.json](docs/openapi.json)；
  - 同进程融合 `CronRunner` 定时任务引擎，支持对话内通过 `cron_manage` 建任务、热加载执行并将结果卡片主动推送回飞书；
  - 内置 `oimate service install` 一键生成并托管 `systemd`（Linux）或 `launchd`（macOS）开机自启服务。

---

## 系统架构

OIMate 遵循**自上而下的四层单向依赖架构**（L1 与 L0 相互独立），并由 `tests/test_loop_integration.py::test_layer_dependency_boundaries` 在测试阶段对 `tools/` 与 L2（`core/`、`session/`、`policy/`）执行 AST 导入边界校验（校验 `tools/` 不依赖 `providers`/`core`/`session`/`ui`，L2 不依赖 `ui`/`rich`/`prompt_toolkit`）：

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│  L3  Surface & Ops      cli.py, eval/, ui/, im/, api/                        │
│      • Rich + prompt_toolkit 流式终端（Thinking 折叠、流式 Markdown、HITL 审批）  │
│      • 飞书长连接网关、FastAPI HTTP+SSE 网关 & 统一常驻服务（serve / service）   │
│      • 运维与评测：oimate sessions / trace / eval / cron / index              │
└───────────────────────────────────────┬──────────────────────────────────────┘
                                        │  AsyncIterator[HarnessEvent] + ApprovalCallback
                                        ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  L2  Harness Runtime    core/, session/, policy/            [零 UI 框架依赖]  │
│      • core/     AgentLoop、纯函数 Context 投影、非破坏式 Compaction、Rules、    │
│                  Subagent、Cron 调度、Notes 混合检索索引                       │
│      • session/  Append-only SQLite WAL、跨进程会话锁、Spill-on-Write、FTS5 检索 │
│      • policy/   Gatekeeper、AutoReviewer、Read-before-Write、Doom-Loop       │
└───────────────────┬─────────────────────────────────────────┬────────────────┘
                    │ Tool 协议                                │ ModelAdapter 协议
                    ▼                                         ▼
┌───────────────────────────────────────────┐   ┌──────────────────────────────┐
│  L1  Capability & Knowledge   tools/      │   │  L0  Model Provider          │
│      • 文件系统、搜索、Shell、Web          │   │      providers/              │
│      • Memory、Skills、Todo、Stdio MCP    │   │      • OpenAI 兼容流式对话    │
│      • 无状态设计，不感知会话与 UI          │   │      • /v1/embeddings 向量   │
│                                           │   │      • /v1/rerank(/reranks)  │
└───────────────────────────────────────────┘   └──────────────────────────────┘
```

### 核心流程架构图

<details>
<summary><b>点击展开：飞书 IM 双向审批与统一常驻服务架构（im-feishu-flow.png）</b></summary>

![飞书 IM 与统一常驻服务架构](docs/images/im-feishu-flow.png)

</details>

<details>
<summary><b>点击展开：纯文本笔记三阶段混合检索与离线评测架构（notes-hybrid-search-flow.png）</b></summary>

![纯文本笔记三阶段混合检索架构](docs/images/notes-hybrid-search-flow.png)

</details>

<details>
<summary><b>点击展开：非破坏式自动压缩与 Prefix Cache 稳定流程（compaction-flow.png）</b></summary>

![自动压缩流程](docs/images/compaction-flow.png)

</details>

<details>
<summary><b>点击展开：只读子代理隔离与结果汇总流程（subagent-flow.png）</b></summary>

![子代理流程](docs/images/subagent-flow.png)

</details>

<details>
<summary><b>点击展开：Stdio MCP 客户端接入与审批管线（mcp-stdio-flow.png）</b></summary>

![MCP 接入流程](docs/images/mcp-stdio-flow.png)

</details>

<details>
<summary><b>点击展开：多进程会话并发控制与乐观锁架构（session-concurrency-flow.png）</b></summary>

![多进程会话并发架构](docs/images/session-concurrency-flow.png)

</details>

> 仓库 [docs/images/](docs/images/) 目录共包含 **26 张**高清设计流程图，完整覆盖每一项核心机制（自动审查、写前必读、Doom-Loop、Spill-on-Write、Skills、Memory、Cron、Eval 等）。

---

## 快速开始

### 环境要求
- Python **3.12+**
- [uv](https://docs.astral.sh/uv/) 包管理器
- 任意 **OpenAI 兼容接口** 的模型服务（OpenAI / DeepSeek / Qwen / 本地 Ollama 等）

### 1. 克隆与安装

```bash
git clone https://github.com/AND-Q/OIMate.git
cd OIMate
uv sync
```

### 2. 配置模型与 API Key

OIMate **绝不将明文密钥写入配置文件**，所有 API Key 均通过环境变量读取。

```bash
mkdir -p ~/.oimate

cat <<'EOF' > ~/.oimate/config.toml
[model]
base_url = "https://api.deepseek.com/v1"
model = "deepseek-chat"
api_key_env = "DEEPSEEK_API_KEY"
context_window = 128000

[policy]
approval_mode = "auto"   # "auto"（模型自动审查 + 高危升人工）或 "manual"（全程人工确认）
EOF

export DEEPSEEK_API_KEY="sk-your-key"
```

### 3. 启动对话与回放

```bash
# 启动 Agent 模式（带全部 16 个内置工具 + 已配置的 MCP 工具）
uv run oimate

# 启动纯对话模式（不挂载工具，适合轻量问答）
uv run oimate chat

# 恢复最近一次（或指定 ID 的）会话，自动按原模式恢复
uv run oimate resume [session_id]

# 查看历史会话列表与详细执行时间线（含步数、工具耗时与 Prefix Cache 命中率）
uv run oimate sessions --all
uv run oimate trace [session_id]
```

> **隔离测试技巧**：任意命令前加 `OIMATE_HOME=/tmp/oimate-sandbox` 即可使用完全独立的数据目录与配置，不影响个人日常 `~/.oimate/` 环境。

---

## 内置工具与命令速查

### 16 个内置工具

工具注册表按名称字典序稳定输出，保证 Tool Schema 在整个会话内字节级不变：

| 类别 | 工具名 | 风险级别 | 说明 |
| :--- | :--- | :---: | :--- |
| **文件系统** | `read_file` | `read` | 行号分页读取，防过长行撑爆上下文 |
| | `write_file` | `write` | 新建或完整覆写（覆写已有文件受写前必读保护） |
| | `edit_file` | `write` | 精确唯一字符串替换（受写前必读与防陈旧保护） |
| | `glob` / `grep` | `read` | 快速文件模式匹配与正则内容检索 |
| **命令执行** | `shell` | `exec` | 异步进程组执行，支持超时清理与危险命令硬拦截 |
| **联网能力** | `web_search` | `network` | 对接 Tavily 搜索 API（Key 走环境变量 `TAVILY_API_KEY`） |
| | `web_fetch` | `network` | 抓取网页并转纯文本，仅允许 `http/https`、禁 URL 内嵌凭证、限响应体与重定向跳数，并包裹 `<untrusted_content>` |
| **知识与记忆** | `memory` | `write` | 读写 `~/.oimate/memory/{USER,MEMORY}.md`（带容量校验） |
| | `load_skill` / `save_skill` | `read` / `write` | 按需加载 Skill 正文，或将成功工作流沉淀为可复用 Skill |
| | `session_search` | `read` | 跨历史会话 SQLite FTS5 全文检索 |
| | `notes_search` | `read` | 纯文本笔记三阶段混合检索（FTS5 + 向量 + 精排） |
| **编排与调度** | `todo_write` | `read` | 无副作用任务清单更新，借尾部消息实现计划复述 |
| | `subagent` | `read` | 派生独立上下文只读子代理，仅回传精炼摘要 |
| | `cron_manage` | `write` | 通过自然语言创建、查看、暂停、恢复或删除定时任务 |

### CLI 子命令速查

| 命令 | 用途 |
| :--- | :--- |
| `oimate [--workspace DIR] [--model M] [--base-url URL] [--api-key-env ENV] [--no-mcp]` | 启动交互式 Agent 会话 |
| `oimate chat [--workspace DIR] [--model M] [--base-url URL] [--api-key-env ENV]` | 启动无工具纯对话会话 |
| `oimate resume [session_id] [--workspace DIR] [--model M] [--base-url URL] [--api-key-env ENV]` | 恢复指定或最近一次会话 |
| `oimate sessions [--all] [--limit N] [--reindex]` | 列出交互、子代理与定时任务会话，或强制重建 `search_index.db` |
| `oimate trace [session_id]` | 回放会话时间线、工具耗时、子代理汇总与 Cache 命中率 |
| `oimate eval [--suite {agent,compaction,all}] [--tasks LIST] [--runs N] [--session-id ID] [--keep-failed] [--input-price USD] [--cache-read-price USD] [--output-price USD] [--json-out PATH] [--compare A B]` | 在隔离临时环境运行 12 题端到端 / 压缩召回基准、只读回放真实会话压缩或离线 A/B 对比 |
| `oimate cron {list,status,run,tick,start,pause,resume,remove}` | 管理与执行 `~/.oimate/cron/jobs.toml` 定时任务 |
| `oimate serve [--workspace DIR] [--no-im] [--no-api] [--no-cron] [--no-mcp] [--env-file PATH]` | 启动统一常驻后台（飞书 IM 长连接网关 + FastAPI HTTP+SSE 网关 + Cron 调度器） |
| `oimate service {install,uninstall,status}` | 注册或管理 `systemd` / `launchd` 开机自启守护服务（`install` 支持 `--workspace`、`--env-file`、`--no-im`、`--no-api`、`--no-cron`、`--no-mcp`、`--dry-run`） |
| `oimate index {status,rebuild,search,eval}` | 管理本地笔记混合索引（`rebuild [--no-embed]`、`search QUERY [--limit N] [--path PREFIX] [--mode MODE]`、`eval DATASET [--k K] [--modes LIST] [--notes-dir DIR] [--json-out PATH]`） |

### 交互式斜杠命令

- **终端会话**：`/help` · `/usage` · `/mode [auto|manual]` · `/thinking [on|off]` · `/compact` · `/exit`（`/quit`）
- **飞书单聊**：`/help` · `/status` · `/new` · `/mode [auto|manual]` · `/usage` · `/compact` · `/cancel`（`/stop`）

---

## 完整配置示例

`~/.oimate/config.toml` 支持按需启用以下任意模块（未配置项自动使用安全默认值）：

```toml
[model]
base_url = "https://api.deepseek.com/v1"
model = "deepseek-chat"
api_key_env = "DEEPSEEK_API_KEY"
context_window = 128000

[runtime]
compact_threshold = 0.8
max_steps = 25
subagent_max_steps = 15
shell_timeout_s = 60
max_tool_output_chars = 12000

[policy]
approval_mode = "auto"            # "auto" 或 "manual"
allow_tools = []                  # 额外默认放行的工具名
deny_tools = []                   # 硬禁用工具名
deny_shell_patterns = []          # 追加的危险 shell 正则拦截规则

[web_search]
provider = "tavily"
base_url = "https://api.tavily.com"
api_key_env = "TAVILY_API_KEY"    # export TAVILY_API_KEY=...

# 可选：接入任意外部 stdio MCP Server
[mcp.servers.filesystem]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem", "/path/to/dir"]
enabled = true
env_from = []                     # 按变量名从当前环境透传密钥

# 可选：统一常驻后台服务公共配置（oimate serve / oimate.service）
[daemon]
workspace = "~"
enable_cron = true
use_mcp = true

# 可选：FastAPI HTTP+SSE 远程网关（export OIMATE_API_TOKEN=...）
[api]
enabled = false
host = "127.0.0.1"
port = 8765
token_env = "OIMATE_API_TOKEN"

# 可选：飞书 IM 通道（export FEISHU_APP_SECRET=...）
[im]
approval_timeout_s = 180

[im.feishu]
enabled = false
domain = "feishu"                 # "feishu"（国内）或 "lark"（海外）
app_id = "cli_xxxxxxxxxxxx"
app_secret_env = "FEISHU_APP_SECRET"
allowed_open_ids = []             # 建议填入自己的 open_id（单聊发 /status 获取）

# 可选：纯文本笔记混合检索（默认自动索引 ~/.oimate/notes/，FTS5 零配置开箱即用）
[retrieval]
note_dirs = ["~/Notes"]
include_default_notes_dir = true
fts_weight = 0.5
vector_weight = 0.5
rrf_k = 10

[retrieval.embedding]
enabled = false                   # 开启后启用 FTS5 + 向量混合召回
base_url = "https://api.siliconflow.cn/v1"
model = "BAAI/bge-m3"
api_key_env = "SILICONFLOW_API_KEY"  # 本地 Ollama 等免 Key 服务可设为空串 ""
batch_size = 32                   # 单批嵌入条数（阿里云百炼等接口可调为 10）

[retrieval.rerank]
enabled = false                   # 开启后接入 /v1/rerank（或显式 /reranks）API 精排
base_url = "https://api.siliconflow.cn/v1"
model = "BAAI/bge-reranker-v2-m3"
api_key_env = "SILICONFLOW_API_KEY"
```

---

## 目录布局

### 运行数据目录（`~/.oimate/`，支持 `OIMATE_HOME` 覆盖）

```text
~/.oimate/
├── config.toml                       # 主配置（不含明文密钥）
├── daemon.env                        # 可选：常驻服务环境变量文件（建议 chmod 600）
├── AGENTS.md                         # 可选：全局个人规则（与工作区 AGENTS.md 共同进入静态前缀）
├── sessions/
│   ├── sessions.db                   # Append-only SQLite WAL 会话事件库
│   ├── search_index.db               # 派生的跨会话 FTS5 全文索引库（可用 --reindex 重建）
│   └── <session_id>/
│       ├── outputs/<call_id>.txt     # 超长工具输出落盘目录（Spill-on-Write）
│       └── scratch/                  # 会话隔离临时工作目录
├── im/
│   └── state.json                    # IM 聊天绑定、定时推送目标与消息去重表
├── memory/
│   ├── USER.md                       # 用户画像与长期偏好
│   └── MEMORY.md                     # Agent 跨会话长期笔记
├── skills/<name>/SKILL.md            # 用户自定义与沉淀的可复用 Skills
├── notes/                            # 默认纯文本/Markdown 笔记目录
├── index/notes_index.db              # 纯文本笔记派生混合检索索引（可随时 rebuild）
├── cron/
│   ├── jobs.toml                     # 声明式定时任务清单（支持分钟级热加载）
│   └── state.json                    # 定时任务最近运行记录与关联会话 ID
└── logs/daemon.log                   # 常驻后台服务日志
```

### 源码结构

```text
src/oimate/
├── cli.py                            # L3: 全部 CLI 子命令与默认工具装配
├── eval/                             # L3: 12 题端到端评测、上下文压缩召回评测与 A/B 对比
├── config.py                         # Pydantic 配置加载与环境变量覆盖
├── ui/                               # L3: Rich + prompt_toolkit 终端与流式 Markdown 渲染
├── im/                               # L3: 飞书长连接通道、双向审批网关、systemd/launchd 托管
├── api/                              # L3: FastAPI HTTP+SSE 远程网关（鉴权、流式对话、异步审批）
├── core/                             # L2: loop, context, compaction, rules, subagent, cron, notes_index
├── session/                          # L2: events, store (WAL), lock (多进程锁), search (FTS5)
├── policy/                           # L2: gatekeeper, reviewer, read_tracking, doom_loop
├── tools/                            # L1: filesystem, search, shell, web, memory, skills, todo, mcp
└── providers/                        # L0: base, openai_compat, embeddings (/v1/embeddings & /v1/rerank|/reranks)
```

---

## 实测与评测数据

所有实测均在云端 Ubuntu 服务器上针对真实模型完成，脱敏完整日志与原始 JSON 基线归档于 [docs/logs/](docs/logs/)：

| 实测场景 | 关键指标 | 脱敏日志 |
| :--- | :--- | :--- |
| **飞书 IM 16.5 小时跨日长程压测** | 38 轮 · 135 步 · 97 次工具调用 · 2 次 15 步只读子代理 · **0 Errors** · 总输入 `8,187,778` tokens · **Prefix Cache 命中率 92.3%**（连续对话单步 97%–99.9%） | [2026-12-06-im-feishu-session.md](docs/logs/2026-12-06-im-feishu-session.md) |
| **全轮 Preserved Thinking 缓存压测** | 10 轮 / 26 步（含 1 次 15 步子代理）· **9/9 次跨轮边界精确命中**（`⌊上轮末步 in / 64⌋ × 64`）· 主会话 **93.6%**（综合 88.3%） | [2026-12-13-preserved-thinking-cache-benchmark.md](docs/logs/2026-12-13-preserved-thinking-cache-benchmark.md) |
| **端到端 Agent 12 题基准评测** | **12/12（100.0%）** · 平均 4.58 步 · 总输入 `305,176` tokens · **Prefix Cache 命中率 93.4%** · 总预估费用 **`$0.0164`** | [2026-12-15-agent-eval-12tasks.md](docs/logs/2026-12-15-agent-eval-12tasks.md) |
| **上下文压缩召回评测** | 3 场景 / 16 条确定性探针 · 规则判分 **15/16（93.8%）**（事实召回 16/16）· 平均释放 **62.0%** Token · 探针阶段 Cache 命中率 83.4% | [2026-12-15-compaction-recall-eval.md](docs/logs/2026-12-15-compaction-recall-eval.md) |
| **Golden Set 40 题四路检索对比** | 20 篇中英混合笔记（`K=5`）：`fts` 87.5% / MRR 0.8562 → `vector` / `hybrid+rerank` **100.0% / MRR 1.0000**（`hybrid` 100.0% / MRR 0.9875） | [2026-12-15-retrieval-golden-eval.md](docs/logs/2026-12-15-retrieval-golden-eval.md) |
| **LongMemEval-s 四路大语料检索对比** | 20 题 / 150 篇会话 / 3,714 切块（`K=5`）：`fts` → `vector` → `hybrid` → `hybrid+rerank` 严格递进，`Recall@5` **81.7% → 95.0%**、`MRR@5` **0.8000 → 0.9000**、`nDCG@5` **0.7683 → 0.9115** | [2026-12-15-retrieval-longmemeval-eval.md](docs/logs/2026-12-15-retrieval-longmemeval-eval.md) |
| **FastAPI HTTP+SSE 网关 / 并发 / MCP / Subagent / Cron 验收** | 远程 SSE 网关与 Nginx HTTPS 部署、跨进程锁与乐观并发冲突拒绝、Stdio MCP 接入与 Gatekeeper 审批、只读子代理摘要回传、Cron 热加载执行均在真实服务器跑通 | [docs/logs/](docs/logs/) |

---

## 开发与测试

```bash
# 运行全部 239 项单元测试与不变量集成测试（使用 MockModelAdapter，零 API 成本）
uv run pytest -v

# 代码风格与静态检查
uv run ruff check .
```

自动化测试覆盖全部核心工程不变量：
- L1（`tools/`）与 L2（`core/`、`session/`、`policy/`）AST 依赖边界守卫（`test_layer_dependency_boundaries`）
- 静态前缀字节级不变性、非破坏式压缩安全边界切分、`tool_call` / `tool_result` 严格成对与中断恢复
- 写前必读与防陈旧、URL 协议与重定向/体积限制、Doom-Loop 熔断、`AutoReviewer` 审查降级
- 多进程会话文件锁与 `(session_id, sequence)` 唯一约束并发冲突、Stdio MCP 生命周期、FastAPI HTTP+SSE 网关与 OpenAPI 文档一致性、飞书卡片与文字审批桥、笔记三阶段检索与离线指标计算

---

## 当前边界与说明

- **模型协议**：当前主要面向 OpenAI 兼容协议（覆盖 OpenAI / DeepSeek / Qwen / Ollama 等），向量与精排分别对接标准 `/v1/embeddings` 与 `/v1/rerank`（兼容显式 `/reranks` 后缀）。
- **隔离边界**：当前版本通过应用层确定性护栏（危险命令正则硬拦截、写前必读与防陈旧、`web_fetch` 协议与不可信内容包裹、模型/人工分级审批）保障安全，**尚未内置路径凭证黑名单、工具输出自动脱敏、`web_fetch` 私网 SSRF 拦截、审批后二次写盘复查，以及 OS 级容器或 `sandbox-exec` 沙箱**（均在 [docs/todo.md](docs/todo.md) 规划跟踪中）；执行不受信任脚本时请在独立工作区或容器内运行。
- **更多设计文档**：远程接口文档见 [docs/api.md](docs/api.md) 与 [docs/openapi.json](docs/openapi.json)；早期架构设计规划见 [docs/OIMate.md](docs/OIMate.md)，待办与演进路线见 [docs/todo.md](docs/todo.md)。

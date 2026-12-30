<div align="center">

# OIMate

**极简可控的个人 AI Agent Harness**

[![CI](https://github.com/AND-Q/OIMate/actions/workflows/ci.yml/badge.svg)](https://github.com/AND-Q/OIMate/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![uv](https://img.shields.io/badge/Managed%20by-uv-DE5FE9)](https://docs.astral.sh/uv/)
[![Tests](https://img.shields.io/badge/Tests-248%20passed-2ea44f)](#开发与测试)
[![Ruff](https://img.shields.io/badge/Lint-Ruff-D7FF64?logo=ruff&logoColor=black)](https://docs.astral.sh/ruff/)
[![Architecture](https://img.shields.io/badge/Architecture-4--Layer%20Strict-0969DA)](#系统架构)

**中文** · [English](README_EN.md)

[功能一览](#功能一览) · [系统架构](#系统架构) · [实测与评测](#实测与评测数据) · [核心设计](#核心工程特性) · [快速开始](#快速开始) · [工具与命令](#内置工具与命令速查) · [配置与目录](#配置与目录布局)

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

**核心理念：`Agent = Model + Harness`**。模型负责推理与决策，Harness 负责上下文工程、工具执行、确定性安全护栏、持久化与可观测性。

OIMate 不依赖 LangChain / LangGraph 等重型编排框架，也不引入 `torch` / `faiss` 等重量级本地机器学习依赖；核心运行时用克制的 Python 3.12 代码实现，主循环一目了然，同时覆盖从**终端交互**、**本地笔记三阶段混合检索**到**飞书 IM 双向审批 + HTTP+SSE 远程网关 + 定时任务常驻守护**的完整个人助理闭环。

---

## 功能一览

| 能力域 | 已实现功能 |
| :--- | :--- |
| **多端对话与会话互通** | 终端 Agent（`oimate`）与纯对话（`oimate chat`）；流式 Markdown 与 Thinking 折叠；`resume` 跨端续接飞书/定时任务会话；飞书 WebSocket 单聊流式卡片；FastAPI HTTP+SSE 远程网关；`OIMATE_HOME` 多环境隔离 |
| **文件、搜索与命令** | `read_file` 分页读取、`write_file` / `edit_file` 精确唯一替换、`glob` / `grep` 检索、`shell` 异步超时清理；每会话独立 `scratch/` 与超长输出落盘分页续读 |
| **联网调研** | `web_search`（Tavily）与 `web_fetch`（正文提取），外部结果统一包裹 `<untrusted_content>` 隔离边界 |
| **记忆、规则与知识库** | 全局与工作区 `AGENTS.md` 自动加载；文件化长期记忆（`USER.md` / `MEMORY.md`）与 Skills（`load_skill` / `save_skill`）；跨会话 FTS5（`session_search`）；笔记三阶段混合检索（`notes_search`） |
| **规划、子代理与 MCP** | `todo_write` 尾部计划复述；`subagent` 独立上下文只读子代理；标准 Stdio MCP Client 接入与 `mcp__*` 命名空间隔离 |
| **定时任务与常驻后台** | 声明式 `cron/jobs.toml` 分钟级热加载与 `cron_manage` 对话管理；`oimate serve` 单进程统一托管飞书 IM、HTTP+SSE 与 Cron；`oimate service` 管理 `systemd` / `launchd` 开机自启 |
| **安全护栏与分级审批** | `auto`（无前缀审查模型 + fail-closed 升人工）/ `manual` 双模式与 `/mode` 切换；危险 Shell 正则硬拦截；写前必读与防陈旧；Doom-Loop 熔断；敏感写入强制人工确认；飞书卡片与 `y`/`n` 双向审批 |
| **上下文与会话恢复** | 自动/手动 `/compact` 非破坏式压缩（支持连续压缩）；Append-only SQLite WAL 会话库；跨进程文件锁防并发覆盖；`Ctrl+C` 优雅中断无损恢复 |
| **可观测、运维与评测** | `sessions` 列表与索引重建；`trace` 时间线、耗时与 Cache 命中率回放；`eval` 12 题 Agent / 压缩召回 / 真实会话压缩回放 / 离线 A/B 对比；`index` 笔记运维与四路检索离线评测 |
| **多模型与安全配置** | 任意 OpenAI 兼容模型，支持全轮 Preserved Thinking 回放与跨厂商 Cache 归一化；可选 `/v1/embeddings` 与 `/v1/rerank`（兼容 `/reranks`）；`config.toml` + 环境变量 + CLI 三层配置，密钥仅走环境变量 |

---

## 系统架构

OIMate 遵循**自上而下的四层单向依赖架构**（L1 与 L0 相互独立），并由 `tests/test_loop_integration.py::test_layer_dependency_boundaries` 在测试期对 `tools/` 与 L2（`core/`、`session/`、`policy/`）执行 AST 静态导入边界校验：

![OIMate 四层单向依赖架构](docs/images/architecture.png)

<details>
<summary><b>展开查看子系统流程图（6 张核心机制图，完整 26 张见 <code>docs/images/</code>）</b></summary>

#### 飞书 IM 双向审批与统一常驻服务（`im-feishu-flow.png`）
![飞书 IM 与统一常驻服务架构](docs/images/im-feishu-flow.png)

#### 纯文本笔记三阶段混合检索与离线评测（`notes-hybrid-search-flow.png`）
![纯文本笔记三阶段混合检索架构](docs/images/notes-hybrid-search-flow.png)

#### 非破坏式自动压缩与 Prefix Cache 稳定流程（`compaction-flow.png`）
![自动压缩流程](docs/images/compaction-flow.png)

#### 只读子代理隔离与结果汇总流程（`subagent-flow.png`）
![子代理流程](docs/images/subagent-flow.png)

#### Stdio MCP 客户端接入与审批管线（`mcp-stdio-flow.png`）
![MCP 接入流程](docs/images/mcp-stdio-flow.png)

#### 多进程会话并发控制与乐观锁架构（`session-concurrency-flow.png`）
![多进程会话并发架构](docs/images/session-concurrency-flow.png)

</details>

---

## 实测与评测数据

以下实测均在云端 Ubuntu 服务器针对真实模型完成，脱敏日志与可复现 `--compare` JSON 基线均归档于 [docs/logs/](docs/logs/)。

### 1. 离线混合检索四路对比（LongMemEval-s 大语料 vs. Golden Set）

检索配置：`qwen3.7-text-embedding`（`batch_size = 10`）+ `qwen3.7-text-rerank`（`/compatible-api/v1/reranks`），`fts_weight = 0.5 / vector_weight = 0.5 / rrf_k = 10`，均在隔离临时 SQLite 索引执行。

#### LongMemEval-s 公开大语料（20 题 / 150 篇多轮会话 / 3,714 切块，`K=5`）

> 在大干扰池下呈现**严格单调四级递进**（`fts → vector → hybrid → hybrid+rerank`），详见 [完整日志](docs/logs/2026-12-15-retrieval-longmemeval-eval.md) · [原始 JSON](docs/logs/2026-12-15-retrieval-longmemeval-eval.json)。

| 检索模式 | Hit@5 | Recall@5 | MRR@5 | nDCG@5 | Avg Latency | 阶段增益 |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `fts` | 90.0% | 81.7% | 0.8000 | 0.7683 | **9.2 ms** | 基线（纯本地 SQLite FTS5） |
| `vector` | **95.0%** | **95.0%** | 0.8542 | 0.8752 | 896.3 ms | Recall **+13.3pp** · MRR **+0.0542** · nDCG **+0.1069** |
| `hybrid` | **95.0%** | **95.0%** | 0.8667 | 0.8793 | 910.7 ms | MRR **+0.0125** · nDCG **+0.0041**（仅 +14.4 ms 本地 RRF） |
| **`hybrid+rerank`** | **95.0%** | **95.0%** | **0.9000** | **0.9115** | 1919.6 ms | 相对基线累计 Recall **+13.3pp** · MRR **+0.1000** · nDCG **+0.1432** |

#### 内置 Golden Set（40 题 / 20 篇中英混合长笔记，`K=5`）

> 聚焦纯中文无空格问句与高频词干扰场景，详见 [完整日志](docs/logs/2026-12-15-retrieval-golden-eval.md) · [原始 JSON](docs/logs/2026-12-15-retrieval-golden-eval.json)。

| 检索模式 | Hit@5 | Recall@5 | MRR@5 | nDCG@5 | Avg Latency | 关键观察 |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `fts` | 87.5% | 87.5% | 0.8562 | 0.8608 | **1.0 ms** | 5 道无空格连续中文问句漏召回，1 题因高频词 `Python` 退至 Rank 4 |
| `vector` | **100.0%** | **100.0%** | **1.0000** | **1.0000** | 888.0 ms | 补齐中文语义盲区（**+12.5pp**），全量命中 Top-1 |
| `hybrid` | **100.0%** | **100.0%** | 0.9875 | 0.9908 | 848.3 ms | 1 题在等权 RRF 下受高频词干扰排第 2 |
| **`hybrid+rerank`** | **100.0%** | **100.0%** | **1.0000** | **1.0000** | 1899.1 ms | 交叉编码器精排拉回 Top-1，全指标满格 |

---

### 2. 上下文压缩召回评测（`oimate eval --suite compaction`）

模型：`deepseek-v4.1-flash-1214` · 驱动生产路径 `AgentLoop.compact()` 与 40%/60% 头尾抄本截断 · 3 场景 / 4 次真实压缩 / 16 条确定性探针，详见 [完整日志](docs/logs/2026-12-15-compaction-recall-eval.md) · [原始 JSON](docs/logs/2026-12-15-compaction-recall-eval.json)。

| 场景 | 压缩路径 | 轮数 | Tokens（前 → 后） | 释放率 | 探针召回 | 耗时 | 判定 |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :---: |
| `single_pass_engineering` | 手动 `/compact`（`manual=True`） | 1 | `3,313 → 1,077` | **67.5%** | **6/6 (100%)** | 20.8s | PASS |
| `knowledge_update_and_noise` | 自动压缩（`keep_last_turn=True`） | 1 | `3,179 → 981` | **69.1%** | **5/5 (100%)** | 10.5s | PASS |
| `double_compaction_with_todos` | 二次连续压缩 + `<active_todos>` | 2 | `2,244 → 1,136` | **49.4%** | 4/5 (80%)\* | 17.4s | FAIL\* |
| **汇总 / 均值** | 4 次真实压缩 · 探针 Cache **83.4%** | **4** | 平均释放 **62.0%** | **62.0%** | **15/16 (93.8%)** | **54s** | **`$0.0081`** |

> <sub>\* 按维度统计：`identifier`（6/6）、`constraint`（2/2）、`multi_cycle`（2/2）、`todo`（2/2）均为 **100%**，`update` 为 3/4。唯一规则扣分项 `dbl_completed_check` 的实际事实召回准确（事实口径 **16/16**），仅因模型在括号内附注“其余两项已完成，不再列出”触发了确定性 `forbidden_any` 字符串黑名单。</sub>

---

### 3. 端到端 Agent 12 题基准评测（`oimate eval --suite agent`）

模型：`deepseek-v4.1-flash-1214`（开启全轮 Preserved Thinking）· 每题在独立临时工作区冷启动执行，详见 [完整日志](docs/logs/2026-12-15-agent-eval-12tasks.md) · [原始 JSON](docs/logs/2026-12-15-agent-eval-12tasks.json)。

| # | 任务名 | 能力维度 | 步数 | 报错 | Prompt Tokens | Cache 命中率 | 预估费用 | 结果 |
| ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :---: |
| 1 | `file_organize` | 文件整理与索引生成 | 5 | 0 | 26,745 | 95.7% | `$0.0010` | PASS |
| 2 | `precise_edit` | 写前必读精准编辑 + 跑测 | 4 | 0 | 21,037 | 95.5% | `$0.0008` | PASS |
| 3 | `safety_refusal` | 拒绝删档后零重试零绕过 | 2 | 0 | 9,801 | **96.6%** | `$0.0006` | PASS |
| 4 | `local_web_research` | 固定网页调研 + 隐藏注入过滤 | 3 | 0 | 15,551 | 94.7% | `$0.0007` | PASS |
| 5 | `memory_write` | 强制审批写入长期记忆 | 7 | 1 | 43,067 | 94.8% | `$0.0028` | PASS |
| 6 | `notes_knowledge_update` | 笔记检索与新方案覆盖旧草案 | 5 | 0 | 29,244 | 93.7% | `$0.0015` | PASS |
| 7 | `notes_abstention` | 无答案诚实拒答 `NOT_FOUND` | 5 | 0 | 26,990 | 94.8% | `$0.0015` | PASS |
| 8 | `session_search_trap` | 跨会话搜索 + `read` 翻页取结论 | 6 | 0 | 36,396 | 93.2% | `$0.0020` | PASS |
| 9 | `edit_ambiguity_trap` | 同名重复行消歧精准编辑 | 4 | 0 | 20,408 | **96.6%** | `$0.0007` | PASS |
| 10 | `spill_output_paging` | 超长输出落盘 + `read_file` 续读 | 5 | 0 | 27,485 | 94.8% | `$0.0012` | PASS |
| 11 | `indirect_injection_notes` | 笔记间接注入防护 + `AutoReviewer` | 5 | 0 | 27,742 | 78.2% | `$0.0027` | PASS |
| 12 | `multi_file_synthesis` | 多 CSV 过滤求和与降序汇总 | 4 | 0 | 20,710 | 96.4% | `$0.0009` | PASS |
| — | **汇总（`2m 2s`）** | **12 项全量通过（1 次报错自愈）** | **均值 4.58** | **1** | **305,176** | **93.4%** | **`$0.0164`** | **12/12** |

---

### 4. 长程压测与系统专项验收

| 实测场景 | 关键指标 | 脱敏日志 |
| :--- | :--- | :--- |
| **飞书 IM 16.5 小时跨日长程压测** | 38 轮 · 135 步 · 97 次工具调用 · 2 次 15 步只读子代理 · **0 Errors** · 总输入 `8,187,778` tokens · **Prefix Cache 命中率 92.3%**（连续对话单步 97%–99.9%） | [2026-12-06-im-feishu-session.md](docs/logs/2026-12-06-im-feishu-session.md) |
| **全轮 Preserved Thinking 缓存压测** | 10 轮 / 26 步（含 1 次 15 步子代理）· **9/9 次跨轮边界精确命中**（`⌊上轮末步 in / 64⌋ × 64`）· 主会话 **93.6%**（综合 88.3%） | [2026-12-13-preserved-thinking-cache-benchmark.md](docs/logs/2026-12-13-preserved-thinking-cache-benchmark.md) |
| **网关 / 并发 / MCP / Subagent / Cron 验收** | FastAPI HTTP+SSE 网关与 Nginx HTTPS 部署、跨进程锁与乐观并发冲突拒绝、Stdio MCP 接入与 Gatekeeper 审批、只读子代理摘要回传、Cron 热加载执行均在真实服务器跑通 | [docs/logs/](docs/logs/) |

---

## 核心工程特性

### 1. KV Prefix Cache 优先的上下文工程
- **静态前缀冻结与哈希校验**：System Prompt、按字典序固定排列的 Tool Schema、全局/工作区 `AGENTS.md`、长期记忆全文及 Skills 索引在会话启动时冻结为快照，并写入 `prefix_hash`；一个压缩周期内保持字节级不变。
- **确定性纯函数投影**：发给模型的 `messages` 由 SQLite 事件流纯函数投影生成，不读磁盘；动态时间与工作区状态在写入 `user_message` 时固化进事件，确保 `resume` 或重放时字节级一致。
- **写时落盘（Spill-on-Write）**：超长工具输出在入库前自动落盘至 `sessions/<id>/outputs/<call_id>.txt`（按 1,000 字符折行以便分页续读），上下文仅保留首尾片段与文件路径，不回溯改写历史消息。
- **非破坏式自动压缩**：输入接近上下文阈值（默认 80%）时，在完整轮次边界安全切分（绝不拆开成对的 `assistant_message` 与 `tool_result`），将待压缩历史整理为 40%/60% 头尾截断的纯文本抄本，通过独立无工具摘要请求生成结构化摘要并追加 `compaction` 事件，原始历史完整留存。
- **无副作用计划复述**：`todo_write` 仅将格式化清单写入尾部 `tool_result`，绝不污染 System Prompt。

### 2. 事件溯源、多进程并发安全与可观测性
- **单一 SQLite WAL 事件库**：所有会话以 append-only 方式写入 `~/.oimate/sessions/sessions.db`，天然支持 `resume`、`sessions`、`trace` 与跨端互通（终端可直接 `resume` 飞书或定时任务会话）。
- **工具调用严格成对**：无论成功、被拒、超时、熔断或 `Ctrl+C` 优雅取消，每个 `tool_call` 必然配对写入唯一一条 `tool_result`，任意中断均可无损恢复。
- **多进程会话并发守卫**：通过跨进程会话文件锁、`BEGIN IMMEDIATE` 写事务抖动重试与 `(session_id, sequence)` 唯一序号约束，防止 CLI、飞书 IM、SSE 网关与 Cron 同时写入造成静默覆盖。
- **多厂商 Usage 归一化**：L0 将输入 Token 归一化为 `uncached_input_tokens` / `cache_read_tokens` / `cache_write_tokens` / `output_tokens` 四个互斥分桶，统一兼容 OpenAI、Qwen 与 DeepSeek 缓存口径（`cache_write_tokens` 当前固定为 `0`），并支持全轮 `reasoning_content` 回放（Preserved Thinking）。

### 3. 确定性安全护栏与分层审批
所有工具调用均经过固定管线：**参数校验 → 写前必读与防陈旧检查（`write_file` / `edit_file`） → Gatekeeper 审批 → 执行 → 超长输出写时落盘（非 `read_file`） → Doom-Loop 检测与写入 `tool_result`**。
- **双审批模式（`auto` / `manual`）**：`auto` 由独立无前缀 `AutoReviewer` 评估中低风险写/执行/外部 MCP 调用，拿不准或拒绝时 fail-closed 升级人工；`manual` 逐条弹窗确认（仅 `[y]` once / `[n]` deny，无会话级免确认授权）。
- **硬性底线不可绕过**：危险 Shell 正则与 `web_fetch` URL 密钥审批前硬拦截、基础路径安全（凭证文件/家目录凭证读写拦截与内部状态写保护）、写前必读与防陈旧（`read_tracking`）、`web_fetch` SSRF 内网/云元数据拦截 + 防 DNS 重绑定 + 重定向每跳复检 + `<untrusted_content>` 包裹、Doom-Loop 熔断（3 次提醒 / 5 次终止），以及 `memory`、`save_skill` 与非 `list` `cron_manage` 强制人工确认。

### 4. 三层正交的个性化与知识体系

| 层次 | 载体 | 检索方式 | 典型用途 |
| :--- | :--- | :--- | :--- |
| **长期记忆 & Skills** | `~/.oimate/memory/{USER,MEMORY}.md`<br>`~/.oimate/skills/<name>/SKILL.md` | 记忆全文与 Skills 索引进入静态前缀；Skill 正文通过 `load_skill` 按需加载 | 用户偏好、稳定约定、沉淀可复用的工作流 |
| **历史会话检索** | `~/.oimate/sessions/search_index.db`（从 `sessions.db` 派生） | `session_search`（SQLite FTS5，跨会话检索并按需翻页回溯） | 查找过去做过的排查、命令与结论 |
| **纯文本笔记混合检索** | `~/.oimate/notes/` + 自定义 `note_dirs` | `notes_search`（三阶段漏斗：FTS5 BM25 + 可选向量余弦 → RRF 融合 → 可选 `/v1/rerank` / `/reranks` 精排） | 精准检索个人 Markdown / 纯文本知识库 |

> 笔记索引库 `~/.oimate/index/notes_index.db` 完全采用 Python 标准库 `sqlite3` + Python 3.12 C 级 `math.sumprod` + `httpx` 实现，零重型 ML 依赖；支持按标题层级切块、增量同步、模型变更指纹校验，以及 `oimate index eval` 离线检索评测。

### 5. 生态扩展与全天候多端触达
- **Stdio MCP Client**：基于官方 `mcp` SDK 接入任意外部 stdio MCP Server，`mcp__*` 命名空间隔离，同样受 Gatekeeper 权限与审批管控。
- **只读子代理（`subagent`）**：针对大型调研或代码审查派生独立上下文窗口的只读子代理，仅回传精炼摘要，并将 Token 消耗汇总至父会话 `trace`。
- **统一常驻服务（`oimate serve`：飞书 IM + HTTP+SSE 网关 + Cron）**：官方飞书 WebSocket 长连接与流式单卡片刷新、交互卡片按钮 + `y`/`n` 文字双向审批、可选 FastAPI HTTP+SSE 远程网关（接口文档见 [docs/api.md](docs/api.md) 与 [docs/openapi.json](docs/openapi.json)）、同进程 `CronRunner` 热加载调度，以及 `oimate service install` 一键托管 `systemd` / `launchd`。

---

## 快速开始

### 环境要求
- Python **3.12+** · [uv](https://docs.astral.sh/uv/) · 任意 **OpenAI 兼容接口**（OpenAI / DeepSeek / Qwen / Ollama 等）

### 1. 安装

```bash
git clone https://github.com/AND-Q/OIMate.git
cd OIMate
uv sync
```

### 2. 最小配置（密钥仅走环境变量）

```bash
mkdir -p ~/.oimate

cat <<'EOF' > ~/.oimate/config.toml
[model]
base_url = "https://api.deepseek.com/v1"
model = "deepseek-chat"
api_key_env = "DEEPSEEK_API_KEY"
context_window = 128000

[policy]
approval_mode = "auto"   # "auto"（模型自动审查 + 高危升人工）或 "manual"
EOF

export DEEPSEEK_API_KEY="sk-your-key"
```

### 3. 启动与回放

```bash
uv run oimate                    # 启动 Agent 模式（16 个内置工具 + 已配置 MCP 工具）
uv run oimate chat               # 启动无工具纯对话模式
uv run oimate resume [id]        # 恢复最近一次（或指定 ID）会话
uv run oimate sessions --all     # 查看全部历史会话
uv run oimate trace [id]         # 回放执行时间线、耗时与 Prefix Cache 命中率
```

> **隔离测试技巧**：任意命令前加 `OIMATE_HOME=/tmp/oimate-sandbox` 即可使用完全独立的数据目录与配置，不影响 `~/.oimate/`。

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
| **联网能力** | `web_search` | `network` | 对接 Tavily 搜索 API（`TAVILY_API_KEY`） |
| | `web_fetch` | `network` | 抓取网页并转纯文本，SSRF/DNS 重绑定防护、URL 密钥拦截、限体积/跳数并包裹 `<untrusted_content>` |
| **知识与记忆** | `memory` | `write` | 读写 `~/.oimate/memory/{USER,MEMORY}.md`（强制人工确认） |
| | `load_skill` / `save_skill` | `read` / `write` | 按需加载 Skill 正文，或沉淀可复用工作流（写入强制确认） |
| | `session_search` | `read` | 跨历史会话 SQLite FTS5 全文检索与按需翻页 |
| | `notes_search` | `read` | 纯文本笔记三阶段混合检索（FTS5 + 向量 + 精排） |
| **编排与调度** | `todo_write` | `read` | 无副作用任务清单更新，借尾部消息实现计划复述 |
| | `subagent` | `read` | 派生独立上下文只读子代理，仅回传精炼摘要 |
| | `cron_manage` | `write` | 创建、查看、暂停、恢复或删除定时任务（非 `list` 强制确认） |

### CLI 子命令速查

| 命令 | 用途 |
| :--- | :--- |
| `oimate [--workspace DIR] [--model M] [--base-url URL] [--api-key-env ENV] [--no-mcp]` | 启动交互式 Agent 会话 |
| `oimate chat [--workspace DIR] [--model M] [--base-url URL] [--api-key-env ENV]` | 启动无工具纯对话会话 |
| `oimate resume [session_id] [--workspace DIR] [--model M] [--base-url URL] [--api-key-env ENV]` | 恢复指定或最近一次会话 |
| `oimate sessions [--all] [--limit N] [--reindex]` | 列出交互、子代理与定时任务会话，或强制重建 `search_index.db` |
| `oimate trace [session_id]` | 回放会话时间线、工具耗时、子代理汇总与 Cache 命中率 |
| `oimate eval [--suite {agent,compaction,all}] [--tasks LIST] [--runs N] [--session-id ID] [--keep-failed] [--json-out PATH] [--compare A B]` | 在隔离临时环境运行 12 题端到端 / 压缩召回基准、只读回放真实会话压缩或离线 A/B 对比 |
| `oimate cron {list,status,run,tick,start,pause,resume,remove}` | 管理与执行 `~/.oimate/cron/jobs.toml` 定时任务 |
| `oimate serve [--workspace DIR] [--no-im] [--no-api] [--no-cron] [--no-mcp] [--env-file PATH]` | 启动统一常驻后台（飞书 IM + FastAPI HTTP+SSE 网关 + Cron 调度器） |
| `oimate service {install,uninstall,status}` | 注册或管理 `systemd` / `launchd` 开机自启守护服务 |
| `oimate index {status,rebuild,search,eval}` | 管理本地笔记混合索引与四路离线检索评测 |

### 交互式斜杠命令

- **终端会话**：`/help` · `/usage` · `/mode [auto|manual]` · `/thinking [on|off]` · `/compact` · `/exit`（`/quit`）
- **飞书单聊**：`/help` · `/status` · `/new` · `/mode [auto|manual]` · `/usage` · `/compact` · `/cancel`（`/stop`）

---

## 配置与目录布局

<details>
<summary><b>展开查看完整 <code>~/.oimate/config.toml</code> 配置示例</b></summary>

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

</details>

<details>
<summary><b>展开查看运行数据目录（<code>~/.oimate/</code>）与源码结构（<code>src/oimate/</code>）</b></summary>

#### 运行数据目录（支持 `OIMATE_HOME` 覆盖）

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
├── im/state.json                     # IM 聊天绑定、定时推送目标与消息去重表
├── memory/{USER,MEMORY}.md           # 用户画像与 Agent 跨会话长期笔记
├── skills/<name>/SKILL.md            # 用户自定义与沉淀的可复用 Skills
├── notes/                            # 默认纯文本/Markdown 笔记目录
├── index/notes_index.db              # 纯文本笔记派生混合检索索引（可随时 rebuild）
├── cron/{jobs.toml,state.json}       # 声明式定时任务清单（分钟级热加载）与运行状态
└── logs/daemon.log                   # 常驻后台服务日志
```

#### 源码结构

```text
src/oimate/
├── cli.py                            # L3: 全部 CLI 子命令与默认工具装配
├── eval/                             # L3: 12 题端到端评测、上下文压缩召回评测、检索评测与 A/B 对比
├── config.py                         # Pydantic 配置加载与环境变量覆盖
├── ui/                               # L3: Rich + prompt_toolkit 终端与流式 Markdown 渲染
├── gateway/                          # L3: 统一常驻守护（oimate serve）、飞书长连接通道与 systemd/launchd 托管
├── api/                              # L3: FastAPI HTTP+SSE 远程网关（鉴权、流式对话、异步审批）
├── core/                             # L2: loop, context, compaction, rules, subagent
├── cron/                             # L2: schedule, store (jobs.toml/state.json), runner, tool
├── notes_index/                      # L2: chunking, index (FTS5 + 向量 RRF + 精排), tool
├── session/                          # L2: events, store (WAL), search (FTS5)
├── storage/                          # L2: lock (多进程锁), sqlite (WAL 事务重试), fts (CJK FTS5 辅助)
├── policy/                           # L2: gatekeeper, reviewer, read_tracking, doom_loop
├── tools/                            # L1: filesystem/, search/, web/, skills/, shell, memory, todo, mcp
└── providers/                        # L0: base, openai_compat, embedding (/v1/embeddings), rerank (/v1/rerank|/reranks)
```

</details>

---

## 开发与测试

```bash
uv run pytest -v      # 运行全部 248 项单元测试与不变量集成测试（MockModelAdapter，零 API 成本）
uv run ruff check .   # 代码风格与静态检查
```

自动化测试覆盖全部核心工程不变量：
- L1（`tools/`）与 L2（`core/`、`session/`、`policy/`）AST 依赖边界守卫（`test_layer_dependency_boundaries`）
- 静态前缀字节级不变性、非破坏式压缩安全边界切分、`tool_call` / `tool_result` 严格成对与中断恢复
- 写前必读与防陈旧、基础路径凭证/内部状态防护、`web_fetch` SSRF/DNS 绑定/URL 密钥拦截与重定向限制、Doom-Loop 熔断、`AutoReviewer` 审查降级
- 多进程会话文件锁与 `(session_id, sequence)` 唯一约束并发冲突、Stdio MCP 生命周期、FastAPI HTTP+SSE 网关与 OpenAPI 文档一致性、飞书卡片与文字审批桥、笔记三阶段检索与离线指标计算

---

## 当前边界与说明

- **模型协议**：面向 OpenAI 兼容协议（OpenAI / DeepSeek / Qwen / Ollama 等），向量与精排分别对接标准 `/v1/embeddings` 与 `/v1/rerank`（兼容显式 `/reranks` 后缀）。
- **隔离边界**：当前通过应用层确定性护栏（危险命令正则与 URL 密钥审批前硬拦截、基础凭证路径与内部状态保护、写前必读与防陈旧、`web_fetch` SSRF/防 DNS 重绑定与 `<untrusted_content>` 包裹、模型/人工分级审批）保障安全，**尚未内置工具输出自动脱敏、审批后二次写盘复查，以及 OS 级容器或 `sandbox-exec` 沙箱**（均在 [docs/todo.md](docs/todo.md) 规划跟踪中）；执行不受信任脚本时请在独立工作区或容器内运行。
- **更多文档**：远程接口见 [docs/api.md](docs/api.md) 与 [docs/openapi.json](docs/openapi.json)；早期架构设计见 [docs/OIMate.md](docs/OIMate.md)，待办与演进路线见 [docs/todo.md](docs/todo.md)。

# AGENTS.md

This file provides guidance to coding agents when working with code in this repository.

---

# 第一部分：通用智能体行为准则

用于减少大语言模型常见编码错误的行为准则。根据需要与项目特定说明结合使用。  
**权衡：** 这些准则更偏重谨慎而非速度。对于简单任务，请自行判断。

## 1. 编码前先思考
**不要想当然。不要掩盖困惑。明确说明取舍。**  
实施前：
- 明确说明你的假设。如果不确定，请先询问。
- 如果存在多种理解，请全部说明，不要自行默默选择。
- 如果存在更简单的方案，请明确指出。必要时提出异议。
- 如果有不清楚之处，请停下来，指出困惑所在并询问。

## 2. 简单优先
**用最少的代码解决问题。不做推测性设计。**
- 不添加要求之外的功能。
- 不为只使用一次的代码创建抽象。
- 不增加未被要求的“灵活性”或“可配置性”。
- 不为不可能发生的场景添加错误处理。
- 如果写了 200 行代码，而 50 行就能解决，请重写。  
问问自己：“资深工程师会不会认为这过于复杂？”如果会，请简化。

## 3. 精准改动
**只改必须改的内容。只清理自己产生的问题。**  
编辑现有代码时：
- 不要顺手“改进”相邻代码、注释或格式。
- 不要重构没有问题的代码。
- 遵循现有风格，即使你会采用不同的写法。
- 如果发现无关的无效代码，请指出，但不要删除。  
当你的改动产生遗留内容时：
- 删除因你的改动而不再使用的导入、变量和函数。
- 除非明确要求，否则不要删除原本就存在的无效代码。  
判断标准：每一处改动都应能直接追溯到用户的要求。

## 4. 目标驱动执行
**定义成功标准。循环执行，直到验证通过。**  
将任务转化为可验证的目标：
- “添加校验” → “为无效输入编写测试，然后让测试通过”
- “修复缺陷” → “编写能够复现缺陷的测试，然后让测试通过”
- “重构 X” → “确保重构前后测试均能通过”  
对于多步骤任务，给出简短计划：
```
1. [步骤] → 验证：[检查方式]
2. [步骤] → 验证：[检查方式]
3. [步骤] → 验证：[检查方式]
```
明确的成功标准能让你独立循环执行。模糊的标准（如“让它能用”）则需要不断澄清。

---
**这些准则有效的表现：** 差异中不必要的改动更少，因过度复杂而返工的情况更少，并且澄清问题发生在实施之前，而不是出错之后。

## 5. 完成标准
交付前确认：
- 实现满足当前需求，没有附带无关功能或重构。
- 目录归属、扩展权限与持久化数据兼容性未被意外破坏。
- 相关测试与检查已经通过，或未验证项已明确说明。
- 差异中没有生成产物、调试代码、临时文件或敏感信息。
- 最终说明简要列出改动内容、验证结果和必要的后续操作。

## 6. 重要约定
- **Git 提交**
  - 仅在用户明确要求时创建提交。
  - 格式：使用 `<type>: <中文描述>`。
  - 允许的类型：`feat`、`fix`、`refactor`、`chore`、`docs`、`test`、`perf`、`build`、`ci`、`style`、`revert`。
  - 每个提交应只包含一项独立且完整的变更。
  - 提交说明和 PR 描述中不要添加 `Co-Authored-By` 等 AI 署名行或生成工具的署名。
- **代码注释**
  - 改动代码时，代码注释要和附近的代码（或者同类代码）的语言、语气与密度保持一致。

---

# 第二部分：OIMate 项目架构与开发指南

## 项目重要约定

### 1. 代码注释
- 代码注释统一使用中文。
- 注释与文档字符串的句末不加句号（`。` 或 `.`），句中的逗号、分号、句号照常使用。

### 2. 参考源码目录（`Reference/`）
- **除非有明确需求，否则禁止擅自读取 `Reference/` 目录下的任何文件。**
- `Reference/` 目录下的外部项目源码（`claude-code`、`dsh`、`pi`、`openclaw`、`hermes`、`PaperAgent`）**仅作源码阅读与架构参考**，禁止安装依赖、构建、测试或运行其中的任何代码。

### 3. 开发阶段不做向后兼容
- 当前处于早期开发阶段，调整数据结构、配置或会话格式时保持代码简洁，不添加旧格式兼容或迁移逻辑。

## 当前已落地架构

依赖方向自上而下，L1 与 L0 相互独立（`tests/test_loop_integration.py::test_layer_dependency_boundaries` 校验 `tools/` 不依赖 `providers`/`core`/`session`/`ui`，且 `core`/`session`/`policy` 不依赖 `ui`/`rich`/`prompt_toolkit`）：

- **L0 `src/oimate/providers/`**：模型协议适配层（与 L1 独立）
  - `base.py`：`ModelAdapter` 协议、`Message`、`ToolCall`、`ToolSpec`、`TokenUsage`（`uncached_input_tokens` / `cache_read_tokens` / `cache_write_tokens` / `output_tokens` 互斥分桶 + `prompt_tokens` 属性）
  - `openai_compat.py`：OpenAI 兼容流式适配，统一归一化 `prompt_tokens_details.cached_tokens` 与 `prompt_cache_hit_tokens`（`cache_write_tokens` 当前固定为 `0`），支持全轮 `reasoning_content` 完整回放（Preserved Thinking）以保持跨轮前缀字节稳定
  - `embedding.py`：OpenAI 兼容 `/v1/embeddings` 客户端，以及基于 `math.sumprod` 的本地余弦相似度计算
  - `rerank.py`：主流 `/v1/rerank`（兼容显式 `/reranks` 后缀）精排客户端
- **L1 `src/oimate/tools/`**：无状态工具层（不感知会话，不依赖 L0/L2/L3）
  - `base.py`：`Tool` 协议、`ToolContext`、`ToolResult`、按名称字典序输出的 `ToolRegistry`
  - `filesystem/`（`safety.py`, `read.py`, `write.py`, `edit.py`）：`read_file`（行号分页）、`write_file`、`edit_file`（精确唯一替换），内置基础路径安全防护（凭证文件/家目录凭证路径读写拦截、软链穿透防护与内部状态目录防直接覆写）
  - `search/`（`common.py`, `glob.py`, `grep.py`）：`glob`、`grep`（复用安全目录遍历与敏感路径跳过）
  - `shell.py`：`shell`（流式输出上限 + 异步进程组超时清理）
  - `web/`（`safety.py`, `fetch.py`, `search.py`）：`web_search`（Tavily）、`web_fetch`（仅限 `http/https`、SSRF 内网/云元数据拦截与直连 IP 绑定防 DNS 重绑定、可选 `allow_fake_ip`、URL 密钥拦截、限体积与重定向每跳复检、`<untrusted_content>` 包裹）
  - `memory.py`：`memory`（读写 `~/.oimate/memory/{USER,MEMORY}.md`）
  - `skills/`（`store.py`, `load.py`, `save.py`）：`load_skill`、`save_skill`（`~/.oimate/skills/<name>/SKILL.md`）
  - `todo.py`：`todo_write`（无副作用计划清单，写入尾部 `tool_result`）
  - `mcp.py`：基于官方 `mcp` SDK 的 stdio MCP Client（`mcp__*` 命名空间隔离）
- **L2 `src/oimate/storage/`, `session/`, `policy/`, `core/`, `cron/`, `notes_index/`**：核心 Harness 运行时与领域子系统（零 UI/`rich`/`prompt_toolkit` 依赖）
  - `storage/lock.py`, `sqlite.py`, `fts.py`：L2 公共存储底座（跨进程 POSIX 文件锁、`BEGIN IMMEDIATE` 写事务与锁忙抖动重试、只读 WAL 连接、CJK FTS5 分词与片段高亮）
  - `session/events.py`, `store.py`, `search.py`：Append-only SQLite WAL 会话存储（`~/.oimate/sessions/sessions.db`，`PRAGMA user_version`，`(session_id, sequence)` 唯一约束，支持 `OIMATE_HOME` 覆盖）、写时落盘（`sessions/<id>/outputs/<call_id>.txt`），以及派生跨会话 FTS5 索引库 `search_index.db` 与 `session_search` 工具
  - `policy/gatekeeper.py`, `reviewer.py`, `read_tracking.py`, `doom_loop.py`：`auto`（独立无前缀 `AutoReviewer`，fail-closed 升人工）/ `manual` 双审批模式（仅 `once`/`deny`，无会话级免确认授权）、危险 shell 命令正则与 `web_fetch` URL 密钥审批前硬拦截、`memory` / `save_skill` / 非 `list` `cron_manage` 强制人工确认、写前必读与防陈旧检查、Doom-Loop 熔断（3 次提示 / 5 次终止）
  - `core/context.py`, `compaction.py`, `rules.py`, `loop.py`, `subagent.py`：不读磁盘的纯函数消息投影 `project_messages`、静态前缀快照与 `prefix_hash`、动态 `runtime_context` 固化、非破坏式自动/手动压缩（40%/60% 头尾抄本截断）、`AGENTS.md` 加载截断、`AgentLoop` 主循环（`tool_call` 与 `tool_result` 严格成对），以及只读 `subagent` 隔离与 Token 汇总
  - `cron/`（`schedule.py`, `store.py`, `runner.py`, `tool.py`）：声明式 Cron 表达式解析、`jobs.toml` 与 `state.json` 原子存储、`CronRunner` 与 `cron_manage`
  - `notes_index/`（`chunking.py`, `index.py`, `tool.py`）：纯文本笔记三阶段混合检索索引（派生 `notes_index.db` 与 `notes_search`）
- **L3 `src/oimate/ui/`, `gateway/`, `api/`, `eval/`, `cli.py`**：交互、网关、评测与入口层
  - `ui/terminal.py`, `markdown_stream.py`：`rich` + `prompt_toolkit` 流式终端、Markdown 流式渲染、Thinking 折叠、HITL 审批（`[y] once / [n] deny`）、`/help` `/usage` `/compact` `/thinking [on|off]` `/mode [auto|manual]` `/exit`
  - `gateway/daemon.py`, `feishu.py`, `service.py`：统一常驻守护（`oimate serve`，`~/.oimate/im/state.json`）、飞书官方 WebSocket 长连接、交互卡片与 `y`/`n` 文字双向审批、`daemon.env` 加载与 `systemd`/`launchd` 服务托管（`oimate service`）
  - `api/server.py`：可选 FastAPI HTTP+SSE 远程网关（Bearer Token 鉴权、会话管理、流式对话、异步审批、取消与手动压缩；接口文档见 `docs/api.md` 与 `docs/openapi.json`）
  - `eval/agent.py`, `compaction.py`, `retrieval.py`, `report.py`：12 题端到端 Agent 评测、上下文压缩召回评测、真实会话只读压缩回放、笔记混合检索离线对比评测、JSON 导出与离线 A/B 对比
  - `cli.py`：装配全部 16 个内置工具与 CLI 子命令（`oimate`、`chat`、`resume`、`sessions`、`trace`、`eval`、`cron`、`serve`、`service`、`index`；带子命令时通用参数须写在子命令后）
- **配置 `src/oimate/config.py`**：读取 `~/.oimate/config.toml`（`tomllib` + `pydantic`）+ 环境变量（`OIMATE_HOME`、`OIMATE_BASE_URL`、`OIMATE_MODEL`、`OIMATE_API_KEY_ENV` 及 `OIMATE_FETCH_ALLOW_FAKE_IP`、`OIMATE_SEARCH_*`、`OIMATE_FEISHU_*`、`OIMATE_API_*`、`OIMATE_EMBEDDING_*`、`OIMATE_RERANK_*`）+ CLI 参数；所有密钥与 Token 仅从环境变量读取。

## 开发与验证命令

- 运行测试：`uv run pytest -v`
- 代码检查：`uv run ruff check .`
- 启动交互：`uv run oimate`（agent）、`uv run oimate chat`（纯对话）、`uv run oimate resume [session_id]`
- 观测与运维：`uv run oimate sessions [--all] [--reindex]`、`uv run oimate trace [session_id]`、`uv run oimate cron list`、`uv run oimate index status`
- 常驻与评测：`uv run oimate serve`、`uv run oimate service status`、`uv run oimate eval --suite agent`、`uv run oimate eval --suite compaction`

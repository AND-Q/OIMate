# AGENTS.md

This file provides guidance to coding agents when working with code in this repository.

---

# 第一部分：通用智能体行为准则

## 1. 编码前先思考
- 实施前明确说明你的假设；存在多种理解或不确定之处时先询问，不默默拍板。
- 存在更简单方案时明确指出，必要时提出异议。

## 2. 简单优先
- 用最少的代码解决问题，不做推测性设计。
- 不添加要求之外的功能、配置项或“灵活性”，不为只用一次的代码创建抽象。
- 不为不可能发生的场景添加防御性错误处理。

## 3. 精准改动
- 每一处改动都应能直接追溯到当前需求，不顺手修改相邻代码、注释或格式，不重构无问题代码。
- 遵循现有代码风格，即使你会采用不同的写法。
- 清理因本次改动产生的无用导入、变量和函数；发现无关的既有无效代码时仅指出，不擅自删除。

## 4. 目标驱动执行
- 将任务转化为可验证的目标（如先写复现/边界测试再实现、重构前后回归测试全绿），循环验证直至通过。
- 多步骤任务先给出简短的「步骤 → 验证方式」计划。

## 5. 完成标准
交付前确认：
- 实现满足当前需求，没有附带无关功能或重构。
- 架构边界、权限约束与既有持久化/接口契约未被意外破坏。
- 相关测试与检查已通过，未验证项已明确说明。
- 差异中没有生成产物、调试代码、临时文件或敏感信息。
- 最终说明简要列出改动内容、验证结果与必要的后续操作。

## 6. 重要约定
- **Git 提交**
  - 仅在用户明确要求时创建提交。
  - 格式：`<type>(<scope>): <中文描述>`（明确属于单一模块时填写小写英文 `scope`，跨模块或通用改动可省略为 `<type>: <中文描述>`）；允许的类型：`feat`、`fix`、`refactor`、`chore`、`docs`、`test`、`perf`、`build`、`ci`、`style`、`revert`。
  - 每个提交只包含一项独立且完整的变更。
  - 提交说明和 PR 描述中禁止添加 `Co-Authored-By` 等 AI 或工具署名。
- **代码注释**
  - 改动代码时，代码注释与附近同类代码的语言、语气和密度保持一致。

---

# 第二部分：OIMate 项目架构与开发指南

## 项目重要约定

1. **代码注释**：统一使用中文；注释与文档字符串的句末不加句号（`。` 或 `.`），句中标点照常使用。
2. **参考源码目录（`Reference/`）**：除非用户明确要求，否则禁止擅自读取 `Reference/` 下的任何文件；其中外部项目源码仅作阅读与架构参考，禁止安装依赖、构建、测试或运行。
3. **早期开发不做向后兼容**：调整数据结构、配置或会话格式时保持简洁，不编写旧格式兼容或迁移逻辑。

## 四层架构与依赖边界

依赖方向自上而下，L1 与 L0 相互独立。详细设计与待办见 `docs/OIMate.md`、`docs/api.md`、`docs/openapi.json`、`docs/todo.md`。

| 层级 | 目录 / 模块 | 职责与归属 |
| --- | --- | --- |
| **L0 模型适配** | `src/oimate/providers/` | `base.py`、`openai_compat.py`（Preserved Thinking）、`embedding.py`、`rerank.py` |
| **L1 无状态工具** | `src/oimate/tools/` | `Tool` 协议、`filesystem/`、`search/`、`web/`、`skills/`、`shell.py`、`memory.py`、`todo.py`、`mcp.py`（不感知会话） |
| **L2 核心运行时** | `src/oimate/{storage,session,policy,core,cron,retrieval}/` | 公共 SQLite/锁/FTS 底座（`storage/`）、事件库与会话检索（`session/`）、审批/防陈旧/熔断（`policy/`）、主循环/压缩/子代理（`core/`）、定时任务（`cron/`）、笔记混合检索（`retrieval/`） |
| **L3 交互与运维** | `src/oimate/{ui,gateway,api,eval}/`、`cli.py` | 终端 UI（`ui/`）、常驻守护与飞书长连接（`gateway/`）、FastAPI HTTP+SSE 网关（`api/`）、离线评测（`eval/`）、CLI 入口（`cli.py`） |
| **配置** | `src/oimate/config.py` | `~/.oimate/config.toml` + `OIMATE_*` 环境变量 + CLI 参数；所有密钥与 Token 仅从环境变量读取 |

**AST 强校验边界**（`tests/test_loop_integration.py::test_layer_dependency_boundaries`，含相对导入解析）：
- `providers/`（L0）禁止依赖 `tools/`、L2、L3 与终端库。
- `tools/`（L1）禁止依赖 `providers/`、L2、L3 与终端库。
- `storage/` 作为 L2 底座，禁止依赖任何同层或上下层业务包（`providers`/`tools`/其余 L2/L3 与终端库）。
- `retrieval/` 禁止依赖 `session/`，公共存储能力统一复用 `storage/`。
- 所有 L2 包（`core`/`cron`/`retrieval`/`session`/`policy`/`storage`）禁止依赖 L3（`ui`/`gateway`/`api`/`eval`/`cli`）、`rich` 与 `prompt_toolkit`。

## 关键不变量与防踩坑红线

- **Prefix Cache 与 Preserved Thinking**：静态前缀在会话创建时固化并计算 `prefix_hash`，工具列表按名称字典序输出，动态 `runtime_context` 固化在对应用户轮，全轮 `reasoning_content` 完整回放；禁止追溯改写历史轮次消息或工具参数，避免击穿 KV Prefix Cache。
- **消息投影与事件完整性**：`core/context.py::project_messages` 保持不读磁盘的纯函数；无论审批拒绝、异常还是取消，`tool_call` 与 `tool_result` 必须严格成对落库；上下文压缩只追加 `CompactionEvent`，绝不删除或覆写历史事件。
- **安全与审批边界**：危险 `shell` 正则与 `web_fetch` URL 密钥拦截在审批前硬执行，手动模式也不可绕过；`memory`、`save_skill` 与非 `list` 的 `cron_manage` 强制人工确认；`AutoReviewer` 独立无前缀且 fail-closed 升人工；绝不将真实密钥写入配置、日志或测试。
- **OpenAPI 强同步**：修改 `src/oimate/api/server.py` 接口或模型后，必须同步更新 `docs/openapi.json` 与 `docs/api.md`（`tests/test_api.py::test_openapi_schema_matches_exported_doc` 强校验完全一致）。
- **线上磁盘路径稳定**：重构代码包或模块名时，不要顺手更改 `~/.oimate/` 下已有持久化路径（`sessions/sessions.db`、`sessions/search_index.db`、`index/notes_index.db`、`im/state.json`、`daemon.env`、`cron/{jobs.toml,state.json}`），避免孤立或丢失线上状态。
- **测试纪律**：默认 `pytest` 必须完全离线、零真实网络与密钥依赖；回归用例优先合入对应模块既有测试文件，不按单个缺陷另建零散测试文件。

## 开发与验证命令

- 代码检查：`uv run ruff check .`
- 运行测试：`uv run pytest -v`（快速回归：`uv run pytest -q`）
- 启动交互：`uv run oimate`（agent）、`uv run oimate chat`（纯对话）、`uv run oimate resume [session_id]`
- 观测与运维：`uv run oimate sessions [--all] [--reindex]`、`uv run oimate trace [session_id]`、`uv run oimate cron list`、`uv run oimate index status`
- 常驻与评测：`uv run oimate serve`、`uv run oimate service status`、`uv run oimate eval --suite agent`、`uv run oimate eval --suite compaction`
- CLI 参数陷阱：带子命令时，通用参数（如 `--model`、`--mode`）须写在子命令**之后**。

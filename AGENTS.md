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

## 当前已落地架构（M1）

依赖方向严格自上而下（`tests/test_loop_integration.py::test_layer_dependency_boundaries` 强制校验）：

- **L0 `src/oimate/providers/`**：模型协议适配层（与 L1 独立）
  - `base.py`：`ModelAdapter` 协议、`Message`、`ToolCall`、`ToolSpec`、`TokenUsage`（`uncached_input_tokens` / `cache_read_tokens` / `cache_write_tokens` / `output_tokens` 互斥分桶 + `prompt_tokens` 属性）
  - `openai_compat.py`：OpenAI 兼容流式适配，统一归一化 `prompt_tokens_details.cached_tokens` 与 `prompt_cache_hit_tokens`，支持全轮 `reasoning_content` 完整回放（Preserved Thinking）以保持跨轮前缀字节稳定
- **L1 `src/oimate/tools/`**：无状态工具层（不感知会话，不依赖 L0/L2/L3）
  - `base.py`：`Tool` 协议、`ToolContext`、`ToolResult`、按名称字典序输出的 `ToolRegistry`
  - `filesystem.py`：`read_file`
  - `shell.py`：`shell`（异步进程组超时清理）
- **L2 `src/oimate/session/`, `policy/`, `core/`**：核心 Harness 运行时（零 UI/`rich`/`prompt_toolkit` 依赖）
  - `session/events.py` & `store.py`：Append-only SQLite 会话存储（`~/.oimate/sessions/sessions.db`，标准库 `sqlite3`，WAL 模式，所有会话共用 `events` 表，`(session_id, sequence)` 唯一，支持 `OIMATE_HOME` 覆盖）与 `SessionStore.open` 恢复
  - `policy/gatekeeper.py`：`allow / ask / deny` 审批与危险 shell 命令硬拦截；"本会话总是允许"仅存进程内存，`resume` 后重置
  - `core/context.py`：不读磁盘的纯函数消息投影 `project_messages`、静态前缀哈希 `compute_prefix_hash`、动态 `runtime_context` 固化
  - `core/loop.py`：`AgentLoop` 主循环、事件流 `HarnessEvent`、`tool_call` 与 `tool_result` 严格成对（含拒绝/错误/取消补写）
- **L3 `src/oimate/ui/`, `cli.py`**：交互与入口层
  - `ui/terminal.py`：`rich` + `prompt_toolkit` 流式终端、HITL 审批（`y/a/n`）、`/help` `/usage` `/exit`
  - `cli.py`：`oimate`（agent，带全部内置工具）/ `oimate chat`（纯对话，不带工具，使用 `CHAT_SYSTEM_PROMPT`）/ `oimate resume [session_id]`（按 `session_start.tool_names` 恢复会话原来的模式）
- **配置 `src/oimate/config.py`**：读取 `~/.oimate/config.toml`（`tomllib`）+ 环境变量（`OIMATE_HOME`、`OIMATE_BASE_URL`、`OIMATE_MODEL`、`OIMATE_API_KEY_ENV`）+ CLI 参数；API Key 仅从环境变量读取。

## 开发与验证命令

- 运行测试：`uv run pytest -v`
- 代码检查：`uv run ruff check .`
- 启动对话：`uv run oimate`（agent）、`uv run oimate chat`（纯对话）或 `uv run oimate resume [session_id]`

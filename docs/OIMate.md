# OIMate 项目总体

> 定位：本机运行、面向个人的通用 Personal Agent；既是大厂 AI Agent 工程实习的作品集，也是我后续长期自用的个人 Agent 产品。
> 目标：先交付一个可演示、可评测、架构主流的最小完整成品（v0.1），再在此基础上迭代。
> 能力路线：**通用能力 = 文件系统 + Shell + Web**；**个性化 = 文件化 Memory + 可沉淀的 Skills**。演示场景以个人助理为主（调研简报、资料整理、笔记沉淀），而非单纯的编程助手。

---

## 1. 设计原则与主流 Harness 借鉴

核心理念：**`Agent = Model + Harness`**。模型负责决策，Harness 负责上下文、工具、安全与可观测。

**设计原则**

1. **极简核心、不套框架**：不依赖 LangChain / LangGraph 等重型框架，主循环可以一口气读完。
2. **上下文工程优先**：围绕 KV Cache 命中率、超长输出落盘、压缩与计划复述来组织上下文。
3. **确定性护栏优先于提示词护栏**：安全、边界、循环保护都由代码强制执行，不依赖模型自觉。
4. **运行时与界面解耦**：核心运行时只产出事件流，终端 / 未来的 Web UI 只是消费者。
5. **可观测、可评测**：每次会话可回放，每项能力有测试，整体效果有真实模型评测。

---

## 2. 技术栈与运行数据目录

- **技术栈**：Python 3.12+，使用 `uv` 管理依赖与虚拟环境。
- **核心依赖（克制极简）**：`openai`、`httpx`、`pydantic`、`rich`、`prompt-toolkit`；配置读取用标准库 `tomllib`，会话存储用标准库 `sqlite3`，HTML 文本提取用标准库 `html.parser`。开发工具：`pytest`、`pytest-asyncio`、`ruff`。
- **模型接入**：v0.1 仅实现 **OpenAI 兼容协议**（覆盖 OpenAI / DeepSeek / Qwen 等），通过 `base_url` + `model` 切换；API Key 从环境变量读取，不写入配置文件。
- **持久化目录**：默认 `~/.oimate/`（支持 `OIMATE_HOME` 覆盖，便于隔离测试）：
  - `config.toml`：模型、上下文窗口、权限规则与审批模式
  - `AGENTS.md`：全局个人规则（可选）
  - `sessions/sessions.db`：Append-only 事件溯源会话日志（SQLite，WAL 模式，`PRAGMA user_version` 记录表结构版本；所有会话共用 `events` 表，自增主键 `id`，`(session_id, sequence)` 唯一）
  - `sessions/<session_id>/outputs/<call_id>.txt`：超长工具输出落盘目录
  - `memory/MEMORY.md`（Agent 笔记）与 `memory/USER.md`（用户画像）：可读、可 `grep` 的长期记忆文件，各有字符上限，会话开始时全文进入静态前缀
  - `skills/<name>/SKILL.md`：用户自定义与沉淀的 Skills（v0.1 约定 frontmatter 仅支持 `---` 块内的单行 `key: value` 子集：`name`、`description`）
- **工作区规则**：启动时直接读取当前工作区根目录的 `AGENTS.md`（若存在，不需要用户确认），与全局规则一起进入静态前缀；只认 `AGENTS.md`，不读其他规则文件和子目录规则；规则文件是软链接且指向敏感文件（工作区规则还包括指向工作区外）时拒绝加载。

---

## 3. 分层架构与依赖边界

层号即依赖方向：**高层依赖低层，禁止反向依赖**。L1 与 L0 相互独立，都只被 L2 使用。

```text
L3  Surface & Ops      cli.py, ui/, ops/
    • Rich + prompt_toolkit 终端：流式输出、HITL 审批、少量斜杠命令
    • oimate trace（会话回放 + Cache 命中率）/ oimate eval（真实模型评测）
        │  只通过 AsyncIterator[HarnessEvent] + ApprovalCallback 与 L2 交互
        ▼
L2  Harness Runtime    core/, session/, policy/        [零 UI 依赖]
    • Agent Loop：工具调用循环、max_steps、Doom-Loop 熔断、优雅取消
    • Context Engine：事件 → Messages 确定性投影、静态前缀冻结、自动压缩
    • Session Store：Append-only SQLite、Resume、Spill-on-Write
    • Policy：预检 → Gatekeeper(手动 / 模型审批) → 写前必读复查 → Execute → 脱敏
        │                         │
        ▼                         ▼
L1  Capability & Knowledge        L0  Model Provider
    tools/, knowledge/,               providers/
    builtin_skills/                   • OpenAI 兼容适配（流式、tool calls、usage 归一化）
    • 8 个原语工具 + 4 个元工具        • ModelAdapter 协议与归一化数据类型
    • Tool 协议 + 注册表
    • Skills 索引与加载、Memory 读写
```

**边界约定**

- L2 只依赖 L1 的 `Tool` 协议与 L0 的 `ModelAdapter` 协议，不依赖具体实现；例外是 `tools/path_safety.py` 这类共享检查函数，`AgentLoop` 可直接调用做审批前预检。
- 工具只返回原始结果；截断、落盘、脱敏等由 L2 统一处理，工具本身不感知会话。
- 需要回调运行时的工具（如 v0.1.x 的 `spawn_subagent`）定义在 L2，由 L2 在启动时注册，避免 L1 → L2 的循环依赖。

---

## 4. 核心工程不变量（Invariants）

每条不变量都必须有对应的自动化测试（使用 MockModelAdapter）。

1. **事件溯源是唯一事实源**
   - 会话事件在 SQLite 中只追加（每条事件 `INSERT` 一行并立即提交），不修改历史行。事件类型：`session_start`、`user_message`、`assistant_message`（含可选 `reasoning`、tool calls 与 usage）、`tool_result`、`approval`、`compaction`、`error`。
   - 发给模型的 Messages 由事件流确定性投影生成（自最近一次 `compaction` 起）；投影为纯函数、不读磁盘，同一事件流投影结果必须字节级一致。
   - 冻结后的静态前缀快照（`system_prompt` 与 `prefix_hash`）直接固化在 `session_start` 与 `compaction` 事件中；动态上下文（时间、工作区状态、提醒）在写入 `user_message` 事件时就**固化进事件**，投影时不重新计算。
   - 由此天然支持 `resume`、`trace` 与回放测试。

2. **Prefix Cache 稳定纪律与 Token 口径归一化**
   - 静态前缀 = System Prompt + 按名称排序的 Tool Schema + 会话启动时的规则（`AGENTS.md`）/ Memory 全文 / Skills 索引快照。在一个压缩周期内保持字节级不变，并通过事件中记录的 `prefix_hash` 校验。
   - 工具集在会话内固定，不动态增删；`todo_write` 为无副作用纯工具（校验列表并将格式化清单写入 `tool_result`，绝不写入 System Prompt），借尾部消息自然实现计划复述且不破 Cache。
   - 会话中写入的 Memory 通过工具结果立即可见；到下一次压缩时重新读取并固化新快照到 `compaction` 事件（或新会话进入 `session_start`）。
   - L0 将 usage 统一归一化为互斥分桶字段：`uncached_input_tokens`、`cache_read_tokens`、`cache_write_tokens`、`output_tokens`，通过 `prompt_tokens` 属性汇总总输入并作为 `cache_hit_rate` 的统一分母，兼容 OpenAI 的 `prompt_tokens_details.cached_tokens`、DeepSeek 的 `prompt_cache_hit_tokens` 及后续 Anthropic 缓存写入计费；同时兼容思考模型的 `reasoning_content`（同轮工具调用按规回传，跨用户轮次可裁剪）。

3. **写时落盘与非破坏式压缩**
   - 工具输出超过阈值时，在 `PostToolUse` 脱敏之后、写入 `tool_result` 之前即落盘到 `sessions/<id>/outputs/<call_id>.txt`，上下文只保留首尾片段与文件路径；之后不再改写历史输出，避免击穿 KV Cache。`read_file` 不走落盘，以免“落盘 → 读回 → 再落盘”循环：单次读取上限沿用同一阈值，超出时在行边界截断并返回续读行号，单行过长时截断该行；落盘文件写入时把过长的行折成多行，保证能分页读完。
   - 每次模型调用前检查估算输入，接近上下文窗口阈值（默认 80%）时触发自动压缩：切分点必须落在完整对话/工具轮次边界（绝不拆开成对的 `assistant_message` 与 `tool_result`），保留最近完整轮次，由模型对更早历史生成结构化摘要（目标 / 已完成 / 关键文件 / 待办），连同刷新后的静态前缀快照一起追加 `compaction` 事件，原始日志保留不动。
   - Token 估算基于上一轮真实 usage 加新增内容的字符估算（中文按每字约 1 token），不引入额外分词依赖；阈值按上下文窗口扣除输出预留后计算，模型接口报上下文超限时先压缩再重试一次。
   - 摘要请求复用当前会话前缀（保留工具定义以免改变前缀渲染），在尾部追加摘要指令；模型返回工具调用、输出被截断或格式不符都视为失败，此时不写 `compaction` 事件、本轮不再自动重试并告知用户。用户当前的提问必须留在保留部分；摘要前注明“仅供参考，只回应摘要之后的消息”，且不与紧随其后的用户消息形成相邻的同角色消息。

4. **工具调用与结果严格成对**
   - 每个 tool call 必须且只能对应一条 `tool_result` 事件，包括被拒绝、执行出错、超时、用户取消、熔断等情况（写入对应状态）。
   - 错误信息原样保留在上下文中，供模型自我纠正，不静默吞掉。
   - 保证任意时刻中断后 `resume`，投影出的 Messages 都能被 API 正常接受。

5. **确定性安全门控**
   - 所有工具调用都按 `参数校验 → 预检（写工具：路径安全 + 写前必读）→ Gatekeeper 审批 → 写前必读复查 → Execute（文件工具内含路径安全兜底）→ 脱敏 → Spill-on-Write → 写入 tool_result` 的固定顺序执行。规则就能确定的拒绝在审批前完成，不调审查模型、不弹窗；审批通过后、写盘前再查一次文件是否被改过，避免覆盖用户在确认期间做的修改。v0.1 不建立通用 Hook 管道，内置检查都是普通函数，在固定位置直接调用；检查未通过时同样写入配对的错误 `tool_result`。
   - 路径安全检查（`tools/path_safety.py`，由 `AgentLoop` 在审批前对写工具预检一次，文件工具在访问磁盘前再调用兜底）：采用黑名单与专用目录隔离（家目录凭证读写都拦截，比 Hermes 更严；需要查看时只能经审批用 `shell` 读取），允许个人助理读取工作区外普通资料，同时用 `realpath` + macOS `casefold()` 硬拦截设备文件、`.env`、家目录凭证（`~/.ssh` / `~/.aws` 等）与系统/OIMate 内部敏感写路径；个人记忆只能通过 `memory` 工具写入 `~/.oimate/memory/`，Skill 沉淀只能通过 `save_skill` 写入 `~/.oimate/skills/`。
   - 写前必读检查（`policy/read_tracking.py`，由 `AgentLoop` 在 Gatekeeper 之前调用，审批通过后、写盘前再复查一次）：基于当前会话事件流中已成功的 `read_file` 记录，校验 `edit_file` 编辑或 `write_file` 覆写已存在文件前目标文件已被读取且未过期（新建文件免读）；`write_file` 整体覆写还要求完整且未脱敏的读取（文件未变时连续分页读到末尾也算）；保持 L1 工具无状态且 `resume` 后同样生效。
   - 脱敏（`policy/redaction.py`，由 `AgentLoop` 在工具执行后调用）：API Key / Token 等凭证在落盘和写入工具结果事件前替换为不可复用的占位符，并在 `ToolResultEvent` 记录 `redacted`。规则按输出来源切换：特征明显的密钥（固定前缀、JWT、私钥块、连接串密码）始终脱敏；按变量名判断的赋值规则只在 `shell` 导出环境变量（`env`、`printenv`、`export`、`set`）或读取 `.env*`、凭证文件时启用，避免误伤源码。
   - 默认策略：只读工具 allow；写文件、`shell` 与网络工具（`web_search` / `web_fetch`）为 ask（`web_fetch` 防止提示词注入经 URL 参数外泄，且内置仅 `http/https`、拦截私网/回环 IP 防 SSRF 及响应体大小上限；URL 中出现密钥特征时在审批前直接拒绝；`web_fetch` / `web_search` 的返回内容标记为不可信内容）；命中硬拦截规则直接 deny。v0.1 无 OS 级沙箱，这一点在文档中如实说明。
   - 审批模式（`policy/gatekeeper.py` + `policy/approval_review.py`，由 `approval_mode` 切换，默认 `model`）：
     - 手动模式 `manual`：全程不调用模型，未命中硬拦截的 ask 调用按 `会话授权 → 人工确认` 处理。“本会话总是允许”仅在当前进程内存有效，`resume` 后重新确认；危险命令（`rm -r`、`git push --force`、`git reset --hard`、`sudo` 等）与指令文件写入不受会话授权覆盖。
     - 自动模式 `model`：没有会话授权，未命中硬拦截的 ask 调用交给审查模型。审查模型只看到工作区路径、用户最近一条消息与本次工具调用，不带会话前缀；`APPROVE` 执行，`DENY`（含拿不准、超时与回复不合规）时弹窗展示理由，由用户确认本次调用。无人值守环境中 `DENY` 直接拒绝。
     - 两种模式下，写入 `AGENTS.md` / `SOUL.md` / `CLAUDE.md` 等指令文件（含 shell 重定向写入）以及写入记忆，每次都必须人工确认，不经模型审查。模型审查只替代人工点击，叠加在上述确定性护栏之上，不替代任何确定性检查。
   - `edit_file` 采用精确字符串替换，要求匹配唯一（写前必读由写前必读检查强制执行）。

6. **循环护栏与优雅取消**
   - 单轮强制 `max_steps` 上限。
   - Doom-Loop 检测：同一工具 + 相同参数连续失败 3 次时注入换策略提示，5 次时终止本轮；中间有写入或执行类工具成功时计数清零，只读工具成功不清零。
   - `Ctrl+C` 中断当前轮次而不退出程序；为未完成的 tool call 补写 `cancelled` 结果，会话日志始终保持可恢复状态。

---

## 5. 目录结构规划

```text
OIMate/
├── pyproject.toml
├── README.md
├── AGENTS.md
├── docs/
│   └── OIMate.md
├── config.example.toml
├── src/oimate/
│   ├── __init__.py
│   ├── cli.py                       # 入口：oimate（agent，带工具）/ chat（纯对话）/ resume / sessions / trace / eval
│   ├── config.py                    # ~/.oimate/config.toml + 环境变量
│   ├── providers/                   # L0
│   │   ├── base.py                  # ModelAdapter 协议、Message、StreamChunk、TokenUsage
│   │   └── openai_compat.py         # OpenAI 兼容协议（流式、tool calls、usage 归一化）
│   ├── tools/                       # L1
│   │   ├── base.py                  # Tool 协议、ToolResult、按名称排序的注册表
│   │   ├── filesystem.py            # read_file, write_file, edit_file, glob, grep
│   │   ├── shell.py                 # 异步 shell（超时、输出上限）
│   │   ├── web.py                   # web_search（默认对接 DeepSeek 独立端点 /v1/tools/search，Key 走环境变量）、web_fetch（仅 http/https、防 SSRF、大小上限、HTML → 文本）
│   │   ├── meta.py                  # todo_write（纯回显）、load_skill、save_skill、memory
│   │   └── path_safety.py           # 文件工具共享的路径安全检查（黑名单、专用目录隔离）
│   ├── knowledge/                   # L1
│   │   ├── rules.py                 # 全局 / 工作区 AGENTS.md 加载
│   │   ├── skills.py                # SKILL.md 扫描：索引注入前缀，按需加载全文
│   │   └── memory.py                # MEMORY.md / USER.md 读写与容量校验
│   ├── builtin_skills/
│   │   ├── research-brief/SKILL.md  # 多源调研汇总为结构化简报
│   │   └── skill-distill/SKILL.md   # 经用户确认，将成功流程沉淀为新 Skill
│   ├── session/                     # L2
│   │   ├── events.py                # 事件 Pydantic Schema
│   │   └── store.py                 # Append-only SQLite、Resume、Spill-on-Write
│   ├── policy/                      # L2
│   │   ├── gatekeeper.py            # allow / ask / deny 规则、危险命令识别与手动 / 模型审批模式
│   │   ├── approval_review.py       # 模型审查请求构造与结论解析
│   │   ├── read_tracking.py         # 写前必读与防陈旧检查（基于会话事件流）
│   │   └── redaction.py             # 工具结果凭证脱敏
│   ├── core/                        # L2
│   │   ├── context.py               # 事件 → Messages 投影、静态前缀构建与哈希
│   │   ├── compaction.py            # 自动压缩
│   │   └── loop.py                  # 主循环、Doom-Loop、步数与取消保护
│   ├── ui/                          # L3
│   │   └── terminal.py              # 流式渲染、审批交互、斜杠命令（/help /usage /compact /exit）
│   └── ops/                         # L3
│       ├── trace.py                 # 会话回放：时间线、每轮 usage、Cache 命中率
│       └── eval_runner.py           # 真实模型评测执行与报告
├── evals/
│   └── tasks/                       # 5 个可复现任务（TOML，含确定性检查器）
└── tests/                           # 单元测试 + 不变量集成测试（含 mock_provider.py，零 API 成本）
```

**测试与评测的分工**

- `tests/`：用 Mock 模型验证 Harness 正确性（第 4 节每条不变量至少一个用例），CI 可跑，零成本。
- `evals/`：用真实模型验证 Agent 效果。每个任务包含初始工作区、指令与确定性检查（文件存在 / 内容匹配等）；报告成功率、步数、Token、Cache 命中率与成本；支持 `--repeat k` 观察稳定性。

---

## 6. 版本边界与演进路线

- **v0.1（当前目标，最小完整成品）**：OpenAI 兼容 CLI Personal Agent。包含：分层架构、事件溯源与 Resume、Prefix Cache 纪律与实时指标、写时落盘与自动压缩、分级权限与内置安全检查、12 个工具（8 原语 + `todo_write` / `load_skill` / `save_skill` / `memory`）、`AGENTS.md` 规则、渐进式 Skills（2 个内置）、文件化 Memory、`trace` 与 `eval`。
- **v0.1.x（面试高频亮点，紧随其后）**：
  1. Stdio MCP Client（基于官方 `mcp` SDK，MCP 工具同样经过 Gatekeeper）
  2. Subagent（只读工具集、独立上下文、只回传精炼摘要）
- **v0.2（实用增强）**：OS 级命令沙箱（macOS `sandbox-exec` / Docker）。
- **v0.3（长期个人产品）**：主动式定时 / 事件触发、轻量 IM 通道、可选的混合检索记忆。
- **候选扩展（不定版本，按实际使用需求排期）**：模型请求重试与退避、Anthropic 原生适配（显式 `cache_control` 断点）、本地 Web UI（消费同一事件流）、用户可配置的命令型 Hooks（届时引入 `policy/hooks.py` 管道，脚本协议沿用 Claude Code 格式），以及 `docs/todo.md` 中的其余候选项。

---

## 7. v0.1 分步实现与验证计划

按"先跑通、再加固"推进：M1 结束时就要能真实对话。

1. **M1：最小可用闭环（Walking Skeleton）**
   - 范围：`pyproject.toml`、`config.py`、`providers/`（OpenAI 兼容）、`tests/mock_provider.py`、`session/`（追加 + Resume）、`core/loop.py`（基础循环）、`read_file` + `shell`、Gatekeeper 的 ask 交互、最简流式终端、`oimate` / `oimate resume`。
   - 验证：`pytest` 覆盖 usage 归一化、会话追加 / 恢复、Mock 多轮工具调用；用真实 API 完成一次"读文件 + 执行命令"的对话并成功 resume；`ruff check .` 无报错。
2. **M2：Harness 核心加固**
   - 范围：`core/context.py`（纯函数投影 + 前缀快照与哈希）、Spill-on-Write、`core/compaction.py`（安全边界切分）、`tools/path_safety.py`（路径安全）、`policy/read_tracking.py`（写前必读）、`policy/redaction.py`（脱敏）、`policy/approval_review.py`（模型审查）、工具调用预检与复查、Doom-Loop、取消与 tool call / result 成对补写。
   - 验证：第 4 节每条不变量各有集成测试，包括前缀字节不变断言、压缩安全切分与新快照投影正确、中断后 resume 的 Messages 合法、路径越界与密钥脱敏、会话授权不覆盖危险命令与指令文件、模型审查各类结论的处理、预检未通过不弹窗、确认期间外部修改不被覆盖。
3. **M3：能力层与知识层**
   - 范围：其余文件工具、`web_search`、`web_fetch`、`todo_write`、`memory`、`load_skill` / `save_skill` + Skills 索引、`AGENTS.md` 加载、2 个内置 Skill。
   - 验证：`edit_file` 唯一匹配与写前必读、路径穿越、shell 超时、`web_search` / `web_fetch` 边界与 SSRF 防护、前缀中只含 Skills 索引而不含全文、Memory 与工作区隔离。
4. **M4：可观测、评测与发布**
   - 范围：`ops/trace.py`、`ops/eval_runner.py` + 5 个评测任务、`oimate sessions`、`config.example.toml`、README（架构图、演示 GIF、评测与 Cache 指标）。
   - 验证：`oimate eval` 用真实模型产出报告；`oimate trace <id>` 正确展示时间线与 Cache 命中率；全量 `pytest` + `ruff` 通过。

**v0.1 完成标准**：新用户按 README 配好 API Key 后，5 分钟内能完成一次带工具调用、权限审批、Memory 写入的真实对话，且能 `resume` 与 `trace`；全部测试通过；README 中有真实评测数据。

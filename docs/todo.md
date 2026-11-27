# OIMate TODO List

## [x] 1. Pre/PostToolUse Hook 管道

- **需求描述**：
  - 在 L2 建立内置 Python Hook 管道，让安全校验与输出处理以统一拦截链执行，保持 L1 工具无状态。
- **需要做到**：
  - 在 `src/oimate/policy/hooks.py` 定义 `PreToolUse` / `PostToolUse` Hook 接口与串行执行管道；
  - 在 `AgentLoop` 中固定按 `PreToolUse Hooks → Gatekeeper → Execute → PostToolUse Hooks → Spill-on-Write → 写入 ToolResultEvent` 顺序串联；
  - `PreToolUse` 拦截工具调用时同样补写配对的 `ToolResultEvent`，保证工具调用与结果严格成对。

## [x] 2. 路径安全边界校验（PathSafetyHook）

- **需求描述**：
  - 采用 Hermes 风格的高危黑名单 + 专用目录隔离：允许个人助理读取工作区外的普通资料（如 `~/Downloads`），同时堵住当前 `read_file` 可无审批读取 `~/.ssh`、`.env`、设备文件及写入系统敏感路径的漏洞。
- **需要做到**：
  - 作为 `PreToolUse` Hook 对所有文件工具的 `path` 做 `expanduser` 与 `realpath` 解析，在 macOS/Windows 下对黑名单比对启用 `casefold()` 防大小写绕过；
  - 硬拦截设备与 `/proc` 敏感文件、`.env` 密钥文件（放行 `.env.example` 等模板）、家目录凭证目录/文件（`~/.ssh`、`~/.aws`、`~/.gnupg`、`~/.kube` 等），以及通过符号链接指向这些路径的逃逸；
  - 写工具额外硬拦截系统敏感路径（`/etc`、`/private/etc`、`docker.sock` 等）与 OIMate 内部 `config.toml`、`sessions/` 目录（保留 `read_file` 只读当前会话 `outputs/`），专用工具 `memory_read`/`memory_write` 与 `save_skill` 分别严格限定在 `memory/` 与 `skills/`；
  - 在 `cli.py` 接入默认 `HookPipeline`，集成测试覆盖普通外部文件放行、敏感路径/大小写/软链接拦截、系统写保护与专用目录隔离。

## [ ] 3. 工具输出敏感凭证脱敏（SecretRedactionHook）

- **需求描述**：
  - 避免文件读取或命令输出中意外包含的 API Key / Token 进入落盘文件、工具结果事件与模型上下文。
- **需要做到**：
  - 作为 `PostToolUse` Hook，在结果进入写时落盘、SQLite `tool_result` 与上下文之前统一对常见密钥与 Token 模式替换为固定脱敏占位符；
  - 脱敏仅替换敏感片段，保留周围上下文结构以便模型继续排查问题；
  - 集成测试确认脱敏后模型收到的 `tool` 消息、落盘输出文件以及 `sessions.db` 的 `tool_result` 记录中均无明文凭证残留（不覆盖用户消息和工具调用参数）。

## [ ] 4. 超长工具输出写时落盘（Spill-on-Write）与采集上限

- **需求描述**：
  - 在采集阶段限制内存占用并在脱敏后立即将超长输出落盘截断，防止单次大输出打爆内存或上下文，且不在后续轮次改写历史以保护 KV Cache。
- **需要做到**：
  - 采集层先做安全上限：`read_file` 校验目标为常规文件（拒绝 `/dev/zero` 等设备文件）并设读取字节上限，`shell` 改为流式按字节上限读取而非一次性无界 `communicate()`；
  - 在 `AgentLoop` 中（`PostToolUse` 脱敏之后）检查结果是否超过 `config.max_tool_output_chars`，超阈值时将脱敏后的完整内容写入 `~/.oimate/sessions/<session_id>/outputs/<call_id>.txt`，并将路径记入 `ToolResultEvent.artifact_path`；
  - 写入事件流与上下文的 `content` 仅保留首尾片段和落盘路径提示，后续轮次绝不回溯改写历史输出；
  - 单元测试覆盖设备文件拒绝、超阈值先脱敏再落盘、未超阈值直出以及 `resume` 后投影字节一致。

## [ ] 5. 写前必读与防陈旧校验（ReadBeforeEditHook）

- **需求描述**：
  - 强制模型在修改已有文件前，必须在本会话中先读取过该文件的最新版本，避免盲改或基于过期内容覆盖外部变更。
- **需要做到**：
  - 作为 `PreToolUse` Hook，按 `call_id` 关联事件流中的 `assistant_message.tool_calls`（路径参数）与成功的 `tool_result`（含读取时间/文件元数据），还原当前会话已读文件集合；
  - `edit_file` 修改文件，或 `write_file` 覆写**已存在文件**时，若目标路径未读取过，或文件在读取后已被外部/`shell` 修改（mtime/内容变化），直接拦截并提示重新 `read_file`（`write_file` 新建不存在的文件免读），保持 L1 工具无状态；
  - 集成测试验证未读先改/覆写拦截、新建文件放行、先读后改放行、外部修改后拦截以及 `resume` 后已读状态延续生效。

## [ ] 6. 静态前缀哈希校验（`prefix_hash`）

- **需求描述**：
  - 落实设计文档的前缀稳定不变量，在运行期和 `resume` 时显式校验静态前缀未发生意外漂移。
- **需要做到**：
  - 在 `AgentLoop` 每次构建发往模型的请求时（或通过不变量校验方法）核对当前 `system_prompt` + 排序 `ToolSpec` 的哈希与最近一条 `SessionStartEvent` / `CompactionEvent` 中记录的 `prefix_hash` 一致；
  - `resume` 恢复会话时，若重建出的静态前缀哈希与事件记录不一致，给出清晰告警或按规则处理；
  - 集成测试增加单压缩周期内多轮请求静态前缀字节级不变断言。

## [ ] 7. Doom-Loop 死循环检测与熔断

- **需求描述**：
  - 防止模型陷入同一工具同参数连续失败的死循环，空耗 Token 或卡死单轮对话。
- **需要做到**：
  - 在 `AgentLoop` 中按工具名与规范化参数哈希追踪单轮内连续失败次数，工具执行成功后重置；
  - 连续失败 3 次时仅在当前 `tool_result` 末尾追加换策略提示，不修改历史消息以保持 Prefix Cache 稳定；
  - 连续失败 5 次时终止本轮、写入 `ErrorEvent` 并通知终端，保证所有 `tool_call` 与 `tool_result` 严格成对。

## [ ] 8. 自动上下文压缩与 `/compact` 命令

- **需求描述**：
  - 在输入逼近模型上下文窗口上限时非破坏式压缩早期历史，延长有效对话长度而不修改原始日志，同时准确计入压缩本身的 Token 消耗。
- **需要做到**：
  - 在 `src/oimate/core/compaction.py` 基于上一轮真实 `prompt_tokens` 加新增字符估算当前输入量，每次调用模型前检查阈值（默认 80%）；
  - 切分点必须落在完整对话/工具轮次边界，绝不拆开成对的 `assistant_message` 与 `tool_result`，保留最近完整轮次；
  - 生成摘要的请求沿用当前会话前缀（`system_prompt`、工具定义与历史）并在尾部追加摘要指令，最大化命中已有 Prefix Cache；
  - 在 `CompactionEvent` 增加 `usage: TokenUsage` 字段并纳入 `session_usage()` 统计，将结构化摘要（目标 / 已完成 / 关键文件 / 待办）与刷新后的静态前缀快照、`prefix_hash` 一并追加写入；
  - 在终端新增 `/compact` 手动压缩命令，集成测试验证安全切分、压缩费用计入、纯函数投影字节一致与 `resume` 合法性。

## [ ] 9. 文件写入工具（write_file）

- **需求描述**：
  - 支持在工作区内创建或覆写文本文件，满足生成简报、笔记与脚本的需求。
- **需要做到**：
  - 在 `src/oimate/tools/filesystem.py` 实现 `write_file`（风险级别 `write`，默认需审批），写入前自动创建缺失父目录；
  - 工具本身无状态、不感知会话，敏感路径与系统写保护由 `PathSafetyHook` 拦截，覆写已存在文件的写前必读由 `ReadBeforeEditHook` 拦截（新建文件免读）；
  - 单元测试覆盖新建文件、自动建父目录、已读后覆写文件、未读覆写拦截及非法参数报错。

## [ ] 10. 文件精确编辑工具（edit_file）

- **需求描述**：
  - 支持对已有文件进行小范围、确定性的文本替换，避免整文件重写带来误改。
- **需要做到**：
  - 在 `src/oimate/tools/filesystem.py` 实现 `edit_file`（风险级别 `write`），采用精确字符串替换并要求旧文本在文件中唯一匹配；
  - 匹配 0 次或匹配多次时返回明确错误且不修改文件；若旧文本包含 `SecretRedactionHook` 的脱敏占位符，返回明确提示引导模型缩小替换范围避开敏感行；
  - 写前必读与防陈旧由 `ReadBeforeEditHook` 强制执行，单元测试覆盖唯一替换、0 匹配、多匹配、含脱敏占位符提示与未读拦截。

## [ ] 11. 文件名搜索工具（glob）

- **需求描述**：
  - 让模型快速按通配符列出工作区内的文件结构，无需依赖 `shell` 拼装 `find`。
- **需要做到**：
  - 在 `src/oimate/tools/filesystem.py` 实现 `glob`（风险级别 `read`，默认放行），默认跳过 `.git`、`.venv`、`__pycache__`、`node_modules` 等目录；
  - 工具内部禁止跟随指向工作区外的符号链接，并对所有匹配结果用 `realpath` 二次过滤，挡住 `../../**` 与外部符号链接逃逸；
  - 返回按路径排序且带数量上限的匹配列表，超限时提示总匹配数，单元测试覆盖通配匹配、逃逸过滤与数量上限。

## [ ] 12. 文件内容搜索工具（grep）

- **需求描述**：
  - 让模型按关键字或正则在工作区文本文件中快速定位匹配行。
- **需要做到**：
  - 在 `src/oimate/tools/filesystem.py` 实现 `grep`（风险级别 `read`，默认放行），支持正则/字面量匹配、可选路径过滤并跳过二进制与忽略目录；
  - 工具内部禁止跟随指向工作区外的符号链接，并对扫描文件用 `realpath` 二次校验确保严格留在工作区内；
  - 输出带文件路径和行号的匹配结果并限制最大返回条数，单元测试覆盖正则匹配、路径限定、符号链接逃逸拦截与数量上限。

## [ ] 13. 网页正文抓取工具（web_fetch）

- **需求描述**：
  - 支持安全抓取指定网页并提取纯文本正文，供调研汇总和资料阅读使用。
- **需要做到**：
  - 在 `src/oimate/tools/web.py` 实现 `web_fetch`（风险级别 `network`，默认 `ask`），使用 `httpx` 请求并用标准库 `html.parser` 提取纯文本；
  - 仅允许 `http/https` 协议，强制限制超时与响应体字节上限，显式拦截私网、回环、链路本地/云元数据（`169.254.0.0/16`）、IPv6 回环（`::1`）及 IPv4-mapped IPv6 地址；
  - 禁用隐式自动重定向改为手动逐跳校验协议与解析 IP，并保证校验通过的 IP 与实际连接目标一致以防 DNS 重绑定；
  - 单元测试（mock 网络层）覆盖协议拒绝、各类内网/元数据 IP 拦截、重定向跳往内网拦截、响应体截断与 HTML 正文提取。

## [ ] 14. 联网搜索工具（web_search）

- **需求描述**：
  - 为调研类个人助理任务提供联网检索入口，无需用户预先提供 URL，且与主对话模型解耦并完整经过 Harness 审批与事件流。
- **需要做到**：
  - 在 `src/oimate/tools/web.py` 实现 `web_search`（风险级别 `network`，默认 `ask`），默认通过 `httpx` 对接 DeepSeek 独立搜索端点 `POST https://api.deepseek.com/v1/tools/search`（`query` / `count` / `need_content=false`），返回标题、链接与摘要；
  - 在 `config.toml` 支持独立 `[search]` 配置（`base_url` 与 `api_key_env`，默认 `DEEPSEEK_API_KEY`），Key 仅从环境变量读取，未配置时返回清晰错误提示而非崩溃；
  - 单元测试（mock `httpx`）覆盖请求载荷与正常返回解析、缺 Key 提示与上游超时/错误分支。

## [ ] 15. 计划复述工具（todo_write）

- **需求描述**：
  - 让模型在多步复杂任务中借尾部工具消息持续复述当前计划，降低长上下文下的目标漂移且不破坏 Prefix Cache。
- **需要做到**：
  - 在 `src/oimate/tools/meta.py` 实现无副作用纯工具 `todo_write`（风险级别 `read`），校验任务项结构并将格式化清单作为 `tool_result` 返回；
  - 绝不将待办列表写入 System Prompt，也不维护跨会话隐式状态；
  - 单元测试覆盖参数校验、格式化输出以及调用前后静态前缀哈希不变。

## [ ] 16. 全局与工作区规则加载（AGENTS.md）

- **需求描述**：
  - 启动时自动读取用户全局偏好与当前工作区约定，使 Agent 在不同目录下遵循对应规则，同时防止超大规则文件撑爆前缀。
- **需要做到**：
  - 在 `src/oimate/knowledge/rules.py` 按顺序加载 `~/.oimate/AGENTS.md`（若存在）与当前工作区 `AGENTS.md`（若存在），设置单文件与总字符上限并在超限时截断告警；
  - 将加载到的规则内容并入会话启动时的静态前缀快照并固化进 `SessionStartEvent`（压缩时重新快照进入 `CompactionEvent`）；
  - 单元测试覆盖仅全局、仅工作区、两者共存、均不存在以及超长截断告警。

## [ ] 17. 文件化长期记忆（`memory_read` / `memory_write`）

- **需求描述**：
  - 提供透明、可读、可 `grep` 的跨工作区个人长期记忆，支持在会话中查询和沉淀用户偏好与事实。
- **需要做到**：
  - 在 `src/oimate/knowledge/memory.py` 管理 `~/.oimate/memory/MEMORY.md`（索引）与 `memory/*.md` 的列举、读取、写入与关键字检索，校验所有路径严格限定在 `~/.oimate/memory/` 内；
  - 启动时仅将 `MEMORY.md` 索引快照写入静态前缀，会话中写入通过工具结果立即可见，下一次压缩或新会话再进入静态前缀；
  - 在 `src/oimate/tools/meta.py` 拆分为 `memory_read`（列表/读取/检索，风险 `read` 默认放行）与 `memory_write`（创建/更新，风险 `write` 默认审批），不改动现有 `Tool` 与 `Gatekeeper` 协议。

## [ ] 18. 渐进式 Skills 索引、按需加载与受控沉淀（`load_skill` / `save_skill`）

- **需求描述**：
  - 支持将常用个人工作流封装为 `SKILL.md`，平时只注入轻量索引省 Token，命中时按需读取全文，并支持经审批沉淀新 Skill。
- **需要做到**：
  - 在 `src/oimate/knowledge/skills.py` 扫描内置 `builtin_skills/` 与 `~/.oimate/skills/*/SKILL.md`，手写轻量解析器解析 `---` 块内单行 `key: value`（`name`、`description`）；
  - 启动时仅将按名称排序的索引表写入静态前缀，绝不提前注入正文；
  - 在 `src/oimate/tools/meta.py` 实现 `load_skill`（风险 `read`，按名称读取全文）与 `save_skill`（风险 `write` 默认审批，严格校验名称并限定仅写入 `~/.oimate/skills/<name>/SKILL.md`，校验合法 frontmatter）；
  - 测试验证前缀仅含索引、`load_skill` 读取正文、`save_skill` 路径越界拦截与正常沉淀。

## [ ] 19. 内置个人助理演示 Skills

- **需求描述**：
  - 提供面向个人助理典型场景的开箱即用示范 Skill，验证并展示渐进式 Skills 与经验沉淀闭环。
- **需要做到**：
  - 编写 `src/oimate/builtin_skills/research-brief/SKILL.md`，规范多源调研汇总为带引用结构化简报的流程；
  - 编写 `src/oimate/builtin_skills/skill-distill/SKILL.md`，规范经用户确认后通过 `save_skill` 将成功流程沉淀为 `~/.oimate/skills/<name>/SKILL.md` 的步骤；
  - 单元测试验证两个内置 Skill 的 frontmatter 可被正常扫描索引且可通过 `load_skill` 加载全文。

## [ ] 20. 历史会话列表命令（`oimate sessions`）

- **需求描述**：
  - 让用户在终端里直接查看本机保存的历史会话，方便挑选指定会话执行 `resume` 或 `trace`。
- **需要做到**：
  - 在 `src/oimate/cli.py` 新增 `oimate sessions` 子命令，调用 `list_sessions()` 按最近活跃倒序以表格输出会话 ID、模式（`agent` / `chat`）、创建时间、工作区、模型与事件数；
  - 无历史会话时给出友好空态提示；
  - 单元测试验证命令参数解析与表格输出内容。

## [ ] 21. 会话轨迹回放命令（`oimate trace`）

- **需求描述**：
  - 提供离线可观测回放工具，直观检查任意会话的执行步骤、耗时、Token 分桶与 Prefix Cache 命中率。
- **需要做到**：
  - 在 `src/oimate/ops/trace.py` 实现会话轨迹统计与渲染，并在 `cli.py` 接入 `oimate trace [session_id]`（缺省回放最近活跃会话）；
  - 按时间线展示轮次、工具调用状态与耗时、压缩事件，汇总展示所有 `assistant_message` 与 `compaction` 的 `uncached_input` / `cache_read` / `cache_write` / `output` 与 `Cache Hit Rate %`；
  - 单元测试覆盖多轮含压缩、拒绝与失败事件的会话指标计算准确性。

## [ ] 22. 真实模型评测套件（`oimate eval`）

- **需求描述**：
  - 建立可复现、确定性判分的真实模型评测流程，量化衡量 OIMate 的任务成功率、稳定性、缓存命中率与成本。
- **需要做到**：
  - 在 `evals/tasks/` 编写 5 个 TOML 评测任务（含初始工作区夹具、指令与确定性检查器，覆盖文件整理、精确编辑、安全拒答、本地固定 HTTP 服务的确定性调研、以及记忆写入）；
  - 在 `src/oimate/ops/eval_runner.py` 实现评测执行器并在 `cli.py` 接入 `oimate eval`：每个用例同时隔离临时工作区与临时 `OIMATE_HOME`（避免污染真实 `~/.oimate/memory`），明确非交互评测审批策略，支持 `--repeat k` 与模型单价配置；
  - 输出成功率、平均步数、Token 分桶、Prefix Cache 命中率与估算费用报告，并补充基于 `MockModelAdapter` 的执行器单元测试。

## [ ] 23. 示例配置、README 与全局安装收口

- **需求描述**：
  - 补齐开源仓库文档与开箱配置模板，让新用户在 5 分钟内完成配置、对话、`resume` 与 `trace`。
- **需要做到**：
  - 在仓库根目录新增 `config.example.toml`（示范字面值与 `*_env` 两种配置方式，不含真实密钥）；
  - 编写 `README.md` 并在 `pyproject.toml` 中关联，包含四层架构图、核心 Harness 工程亮点、`uv tool install --editable` 全局安装说明、v0.1 无 OS 级沙箱说明、真实模型评测与 Cache 命中率数据；
  - 同步更新 `AGENTS.md` 中的已落地架构与命令说明，确认全量 `pytest` 与 `ruff` 通过。

## [ ] 24. Stdio MCP Client 接入

- **需求描述**：
  - 通过标准 MCP 协议接入外部工具生态，而不破坏现有核心分层、安全门控与历史会话恢复。
- **需要做到**：
  - 基于官方 `mcp` SDK 实现 Stdio MCP Client，读取配置启动并发现外部工具；
  - 将发现的 MCP 工具适配注册到 `ToolRegistry`，并强制经过 `Gatekeeper` 审批与 Hooks 管道；
  - 保持单会话内工具列表固定，同时明确 `resume` 遇到历史会话依赖的 MCP 服务未启动或工具缺失时的提示与降级/阻断行为（适配 `build_session_setup`）。

## [ ] 25. 上下文隔离 Subagent（`spawn_subagent`）

- **需求描述**：
  - 在面对高噪音的目录探查或资料阅读子任务时，派生独立上下文子循环，仅将精炼摘要带回主会话。
- **需要做到**：
  - 在 L2 实现 `spawn_subagent` 工具与子循环执行器并由 L2 启动时注册，避免 L1 → L2 循环依赖；
  - 子代理仅授予只读工具集、拥有独立上下文窗口与更小的 `max_steps` 上限；
  - 在 `SessionStartEvent` 增加可选 `parent_session_id` 关联子运行轨迹，并将子代理 Token 用量汇总计入主会话统计，主会话仅接收最终精炼结论。

## [ ] 26. Anthropic 原生模型适配

- **需求描述**：
  - 原生支持 Anthropic Messages 协议，精准利用显式缓存断点并统计缓存写入成本。
- **需要做到**：
  - 在 L0 新增 Anthropic 适配器，实现 `ModelAdapter` 协议并支持流式文本、思考块与工具调用，扩展消息推理结构以保留并原样回传 Anthropic 思考块的 `signature`；
  - 自动在静态前缀与稳定对话边界挂载 `cache_control: {"type": "ephemeral"}` 断点，且总数严格不超过 4 个；
  - 将 `input_tokens`、`cache_read_input_tokens`、`cache_creation_input_tokens`、`output_tokens` 准确映射到 `TokenUsage` 互斥分桶。

## [ ] 27. OS 级命令沙箱隔离

- **需求描述**：
  - 弥补仅靠正则与工作区 Hook 的安全边界，为 `shell` 命令执行提供操作系统级隔离。
- **需要做到**：
  - 抽象可切换的命令沙箱执行后端，将命令的文件系统写权限限制在工作区内并可选禁网（支持 Docker 长期方案，兼顾 macOS `sandbox-exec` 轻量模式并注明其已被苹果标记弃用的风险）；
  - 在配置中支持选择沙箱后端并在启动信息中清晰提示当前隔离级别；
  - 补充验证测试确认沙箱内无法修改工作区外文件。

## [ ] 28. SessionStore 多进程并发写入与连接管理

- **需求描述**：
  - 为本地 Web UI、定时任务与 IM 通道等多入口共享会话提供可靠的并发写入与连接复用底座。
- **需要做到**：
  - 改造 `SessionStore` 以支持受控连接生命周期与多进程安全写入（解决当前单写者内存 `_events` 假设与并发序列号冲突问题）；
  - 明确同会话并发写入的加锁/刷新或排他租约机制，保证事件顺序与缓存视图一致；
  - 补充多连接/多进程并发读写回归测试。

## [ ] 29. 本地 Web UI

- **需求描述**：
  - 在不改动 L2 运行时的前提下，提供可视化的本地网页交互面板与实时指标展示。
- **需要做到**：
  - 在 L3 新增本地 HTTP/SSE（或 WebSocket）服务层，直接消费 `AgentLoop` 产出的 `HarnessEvent` 流并桥接 HITL 审批回调；
  - 前端展示流式对话、工具调用详情、权限确认弹窗以及实时 Token 与 Prefix Cache 命中率面板；
  - 基于多进程安全的 `SessionStore` 与 CLI 共享同一份 SQLite 会话存储，支持跨界面 `resume`。

## [ ] 30. 用户可配置的命令型 Hooks

- **需求描述**：
  - 允许用户在配置文件中挂载自定义外部命令作为 `PreToolUse` / `PostToolUse` Hook，扩展自动化检查。
- **需要做到**：
  - 在 `config.toml` 中定义 Hook 触发时机、工具匹配条件与执行命令，向子进程传入结构化 JSON 上下文；
  - 支持 Hook 通过退出码或输出决定放行、拦截或附加提示，并强制超时保护；
  - 单元测试覆盖放行、拦截与超时降级行为。

## [ ] 31. 主动式定时与事件触发

- **需求描述**：
  - 让 OIMate 从被动问答演进为可按计划主动执行的个人助理（如每日简报、定时整理）。
- **需要做到**：
  - 新增本地轻量定时调度器，支持按 Cron 表达式配置周期任务并指定工作区与指令；
  - 每次触发生成独立可追溯会话记录，在非交互环境下对未预先放权的 `ask` 工具默认安全拒绝（fail-closed）；
  - 支持查看最近触发状态与执行结果。

## [ ] 32. 轻量 IM 通道接入

- **需求描述**：
  - 允许用户通过手机端常用聊天工具（如飞书 / Telegram）远程驱动本机 OIMate。
- **需要做到**：
  - 在 L3 实现薄 Channel Adapter，将 IM 消息映射为 `AgentLoop.run_turn` 调用，并将回复与审批请求回传至聊天窗口；
  - 严格校验允许交互的用户白名单，未授权消息直接忽略；
  - 复用同一 SQLite 会话存储，支持与本机 CLI 互查历史。

## [ ] 33. 混合检索增强记忆

- **需求描述**：
  - 当长期记忆笔记与历史会话数量大幅增长时，在保持纯文本透明可读的前提下提升召回准确率。
- **需要做到**：
  - 基于 SQLite FTS5 全文检索结合可选本地向量检索，为 `~/.oimate/memory/` 与历史会话提供混合召回接口；
  - 索引可随时从原始 Markdown 文件与 `events` 表重建，不引入不可检查的黑盒真相源；
  - 保持静态前缀仅注入轻量索引，检索结果按需通过工具注入尾部上下文。

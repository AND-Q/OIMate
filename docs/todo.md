# OIMate todo List
    这是OIMate的待办事项，每一项中写了需求描述和需要做的的功能与设计，每次完成后在条目中写好实现说明。

## [x] 1. 超长工具输出落盘与采集上限

- **需求描述**：
  - 防止单次大输出撑爆内存或上下文，同时不改写历史，保护 Prefix Cache。
- **需要做到**：
  - 读文件和执行命令在采集阶段就有大小上限，拒绝 `/dev/zero` 这类设备文件；
  - 超过阈值（max_output_chars）的输出完整写入本会话的输出目录，上下文只保留首尾片段和文件路径；落盘文件中过长的行折成多行，保证能分页读完；
  - `read_file` 不走落盘，改为自己分页：单次读取上限沿用同一阈值，超出时在行边界截断并提示从第几行继续，单行过长时截断该行并明确说明；
  - 已写入历史的输出之后不再改写，`resume` 后模型看到的内容与原来一致。
- **实现说明**：
  - `tools/filesystem.py`：`ReadFileTool` 读取前通过 `stat.S_ISREG` 拒绝设备文件/FIFO/Socket，单文件大小上限 10 MB；返回结果沿用 `ToolContext.max_output_chars`（默认 12,000）按行边界分页并提示续读 `start_line`，单行超过 2,000 字符截断并标注原长。
  - `tools/shell.py`：`ShellTool` 改用流式分块读取（stdout/stderr 各 1 MB 上限），超限后继续排空管道避免阻塞并标注丢弃字节数。
  - `session/store.py` & `core/loop.py`：`SessionStore.write_tool_output` 对 `call_id` 做文件名清洗、按 1,000 字符宽度折行后写入 `sessions/<id>/outputs/<call_id>.txt`；`AgentLoop` 在写入 `ToolResultEvent` 前对非 `read_file` 的超长输出落盘、记录 `artifact_path`，并在上下文中把可保留的字符配额（`max_tool_output_chars` 默认 12,000 扣除提示语后）按 40% 开头 + 60% 结尾截取首尾片段。

  ![超长工具输出落盘与采集上限流程](images/spill-on-write-flow.jpg)

## [x] 2. 写前必读与防陈旧

- **需求描述**：
  - 模型修改已有文件前，必须在本会话中读过该文件的最新内容，避免盲改或覆盖别人的修改。
- **需要做到**：
  - 编辑或覆写已有文件时，没读过、或读后文件被外部改过就拒绝，并提示重新读取；新建文件不受限制，本会话自己的连续编辑不误拦；
  - 只有 `read_file` 的读取算“读过”，`shell` 和 `grep` 看到的内容不算；编辑时读过相关片段即可，不要求读完整个文件；
  - 整体覆写已有文件要求完整读过：一次读完，或在文件未变的前提下连续分页读到最后一行都算；只读了一部分或单行被截断时，提示改用局部编辑；
  - `resume` 后照样生效，关闭期间文件被改过也能识别。
- **实现说明**：
  - `tools/base.py`、`tools/filesystem.py` & `session/events.py`：`ToolResult` 与 `ToolResultEvent` 增加可选 `metadata` 字段（仅落 SQLite 供 L2 使用，不发给模型、不影响 Prefix Cache）；`ReadFileTool` 返回结果时附上 `path`、`mtime_ns`、`size`、起止行、总行数及是否单行截断标记。
  - `policy/read_tracking.py`：新增 `FileReadTracker` 与 `snapshot_written_file`，仅记录 `read_file` / `write_file` / `edit_file` 成功后的文件版本快照；按 `(mtime_ns, size)` 识别外部改动，区分局部读取（允许 `edit_file`）与无单行截断的连续完整读取（允许 `write_file` 覆写），新建文件豁免；通过 `from_events()` 扫描历史 `ToolResultEvent` 在 `resume` 时无损还原状态。
  - `core/loop.py`：`AgentLoop` 初始化时重建 `FileReadTracker`，在 `Gatekeeper` 审批前对 `write_file` / `edit_file` 执行 `check_write` 校验（不通过直接返回错误，不触发审批弹窗），工具执行成功后写入快照并同步更新 tracker。

  ![写前必读与防陈旧流程](images/read-before-write-flow.png)

## [x] 3. Doom-Loop 死循环熔断

- **需求描述**：
  - 防止模型反复用同样的调用失败，空耗 Token 或卡住一轮对话。
- **需要做到**：
  - 同一工具、同样参数连续失败 3 次时提示模型换思路，5 次时终止本轮并告知用户；
  - 中间有写入或执行类工具（如 `write_file`、`edit_file`、`shell`）成功时计数清零，避免误伤“改代码后重跑测试”这类正常循环；只读工具成功不清零；
  - 提示只追加在当前工具结果里，不改动历史；
  - 终止时每个工具调用仍有对应的结果，会话可以正常恢复。
- **实现说明**：
  - `policy/doom_loop.py`：新增 `DoomLoopDetector` 与 `DoomLoopDecision`，按 `(tool_name, 排序后的 arguments JSON)` 追踪单轮对话内的连续失败次数：第 3、4 次返回换思路提示，第 5 次触发熔断；`risk_level` 为 `write` / `exec` 的工具成功时清空全部计数，只读工具成功不清空其他调用计数。
  - `core/loop.py`：`run_turn` 每轮初始化 `DoomLoopDetector`，在 `_finalize_tool_result` 统一收口记录结果并在写入 `ToolResultEvent` 前仅向当前结果追加提示（不改历史）；触发熔断时自动为同批次尚未执行的 `tool_call` 补写 `cancelled` 结果、记录 `ErrorEvent(code="doom_loop")` 并发出 `TurnErrorEvent` / `TurnDoneEvent(stop_reason="doom_loop")`，保证会话成对完整可 `resume`。

  ![Doom-Loop 死循环熔断流程](images/doom-loop-flow.png)

## [x] 4. 自动上下文压缩与 `/compact`

- **需求描述**：
  - 输入接近上下文窗口上限时自动压缩早期历史，延长可用的对话长度，原始记录保持不变。
- **需要做到**：
  - 每次调用模型前按简单字符规则估算输入量（中文约每字 1 token），超过上下文窗口阈值（默认 80%）时自动压缩，也支持 `/compact` 手动触发；
  - 只在完整的对话轮次边界切分并保留最近的轮次（当前用户提问一定保留），不把 `tool_call` 和 `tool_result` 从中间拆开；
  - 用主模型（不带工具）把早期历史生成简明摘要（目标、已完成、关键文件、待办）并写入 `CompactionEvent`；原始历史不删除，`resume` 后结果一致；摘要失败时不写压缩记录并提示用户；
  - 摘要前注明“以下是之前对话的摘要，仅供参考，请只回应摘要之后的消息”，且不与紧随其后的用户消息形成两条相邻的 `user` 消息。
- **实现说明**：
  - `core/compaction.py`：新增 `estimate_text_tokens` / `estimate_request_tokens`（非 ASCII 按每字 1 token、ASCII 按每 4 字符 1 token，汇总消息与工具定义）、`split_events_for_compaction`（按 `UserMessageEvent` 完整轮次切分，不拆 `tool_call`/`tool_result`；自动压缩只保留当前轮、手动 `/compact` 压缩全部已完成轮次）及 `build_summary_messages`（将旧摘要与待压缩轮次拼成纯文本抄本，单条超长工具输出按 40% 开头 + 60% 结尾截断至 2,000 字符保留尾部报错与汇总，要求按目标/已完成/关键文件/待办四段合并去重）。
  - `config.py` & `core/context.py`：`Config` 增加 `compact_threshold`（默认 `0.8`）；`project_messages` 改为全表按 `sequence > compacted_through_sequence` 过滤，确保自动压缩保留下来的当前轮不丢失，并以“以下是之前对话的摘要，仅供参考，请只回应摘要之后的消息” + `<conversation_summary>` 包裹摘要、紧跟一条简短 `assistant` 确认消息，消除相邻 `user` 消息。
  - `core/loop.py` & `ui/terminal.py`：`AgentLoop.compact` 统一处理自动与手动压缩，使用主模型 `tools=[]` 生成摘要；拒绝空回复、`finish_reason == "length"`、异常与“摘要不比原历史更短”的情况（不写 `CompactionEvent`，失败记 `ErrorEvent(code="compaction_failed")` 且自动压缩不阻断对话），原始事件一条不删以保持 `FileReadTracker` 与 `resume` 一致；终端新增 `/compact` 命令并渲染自动压缩通知。

  ![自动上下文压缩与 /compact 流程](images/compaction-flow.png)

## [x] 5. 文件写入工具（`write_file`）

- **需求描述**：
  - 支持创建或覆写文本文件，用于生成简报、笔记和脚本等。
- **需要做到**：
  - 缺失的父目录自动创建；
  - 受写前必读和审批约束，新建文件不需要先读。
- **实现说明**：
  - `tools/filesystem.py`：新增 `WriteFileTool`（`risk_level = "write"`），支持新建或覆写 UTF-8 文本文件（含空文件），缺失的父目录通过 `mkdir(parents=True, exist_ok=True)` 自动创建，并拒绝目录及非普通文件目标；已通过 `cli.py::build_default_registry` 注册，并受 `Gatekeeper` 审批与 #2 写前必读约束。

## [x] 6. 文件精确编辑工具（`edit_file`）

- **需求描述**：
  - 支持对已有文件做小范围、确定性的文本替换，避免整文件重写带来误改。
- **需要做到**：
  - 按精确文本替换，默认要求旧文本唯一匹配，可选全部替换；
  - 没有匹配或匹配到多处时，报错且不改文件；
  - 受写前必读和审批约束。
- **实现说明**：
  - `tools/filesystem.py`：新增 `EditFileTool`（`risk_level = "write"`），按 `old_string` 精确替换，默认要求唯一匹配、支持 `replace_all=true` 全部替换；未匹配、多处匹配、空 `old_string`、无变化替换、二进制/非 UTF-8 文件及超 10 MB 文件均直接报错且不修改原文件，写回时使用 `write_bytes` 保留原换行风格；已通过 `cli.py::build_default_registry` 注册，并受 `Gatekeeper` 审批与 #2 写前必读约束。

## [x] 7. 文件名搜索工具（`glob`）

- **需求描述**：
  - 让模型按通配符快速列出目录结构，不必用 `shell` 拼 `find`。
- **需要做到**：
  - 默认搜索工作区，也可以指定外部普通目录，默认跳过 `.git`、`node_modules` 等忽略目录，默认不跟随软链接；
  - 结果按路径排序且有数量上限，超出时告知总数。
- **实现说明**：
  - `tools/search.py`：新增 `GlobTool`（`risk_level = "read"`）以及可供后续 `grep` 复用的目录解析 `resolve_search_dir` 与默认忽略目录表 `DEFAULT_IGNORED_DIRS`；内置纯标准库 POSIX glob 编译（兼容 Python 3.12+ 的 `**` 零层目录匹配与单层 `{a,b}` 花括号展开）；通过 `asyncio.to_thread` + `os.walk(..., followlinks=False)` 原地剪枝忽略目录与软链接目录、跳过软链接文件并忽略无权限子目录；按路径字典序返回（工作区内展示相对工作区路径，工作区外展示绝对路径），默认返回上限 `200` 条（超出时告知总数）与扫描上限 `50,000` 条；已通过 `tools/__init__.py` 导出并在 `cli.py::build_default_registry` 注册。

  ![文件名搜索工具 glob 流程](images/glob-flow.png)

## [x] 8. 文件内容搜索工具（`grep`）

- **需求描述**：
  - 让模型按关键字或正则快速定位文件中的匹配行。
- **需要做到**：
  - 支持正则和字面量匹配，默认搜索工作区，也可以指定外部普通目录，自动跳过二进制文件和 `.git`、`node_modules` 等忽略目录，默认不跟随软链接；
  - 返回带文件路径和行号的结果，条数有上限。
- **实现说明**：
  - `tools/search.py`：新增 `GrepTool`（`risk_level = "read"`），抽取 `_iter_walk_files` 与 `_resolve_display_base` 与 `GlobTool` 共用目录遍历（`followlinks=False`、原地剪枝 `DEFAULT_IGNORED_DIRS` 与软链接目录、排序遍历并跳过软链接文件与无权限子目录）；支持正则与 `fixed_strings=true` 字面量匹配、`case_sensitive` 开关、可选 `glob` 文件过滤（不含 `/` 时自动匹配任意层级），以及目录与单文件目标（工作区内返回相对工作区路径，工作区外返回绝对路径）；自动跳过二进制（前 4,096 字节含 `\x00`）、非普通文件及超过 `2 MB` 的文件（显式单文件目标则直接报错），命中行超 `300` 字符时以命中位置为中心截窗，命中达 `100` 条立即早停并提示（单次目录搜索最多读取 `10,000` 个文件）；已通过 `tools/__init__.py` 导出并在 `cli.py::build_default_registry` 注册。

  ![文件内容搜索工具 grep 流程](images/grep-flow.png)

## [x] 9. 网页正文抓取工具（`web_fetch`）

- **需求描述**：
  - 抓取指定网页并提取纯文本正文，用于调研和资料阅读。
- **需要做到**：
  - 只允许 `http` / `https`，有超时和响应大小上限；
  - 默认不需要审批；
  - 返回的网页内容标记为不可信内容，提醒模型只把它当数据，不当指令。
- **实现说明**：
  - `tools/web.py`：新增 `WebFetchTool`（`risk_level = "network"`，仅接收 `url` 参数，默认超时 `20s`）及可复用的 `validate_fetch_url`、`classify_content_type`、`wrap_untrusted_content`；拒绝非 `http`/`https`、缺少主机名、含内嵌凭据（`user:pass@`）及超 `2048` 字符的 URL；使用 `httpx.AsyncClient` 流式请求并手动跟随最多 5 跳重定向（每跳复检 URL）；按 `Content-Type` 白名单放行 HTML 与纯文本/JSON/XML，拒绝二进制内容并在 `Content-Length` 超 `2 MB` 或流式读取达 `2 MB` 时截停（附前 4,096 字节 `\x00` 二进制兜底检测）；通过标准库流式 `HTMLParser` 提取 `<title>` 与纯文本，跳过 `script`/`style`/`noscript`/`svg`/`template`/`iframe`/`object`/`embed` 及视觉隐藏元素（`hidden`、`aria-hidden="true"`、`display:none`、`visibility:hidden|collapse`）；输出以 `<untrusted_content>` 包裹并转义正文内伪造闭合标签。
  - `policy/gatekeeper.py`、`tools/__init__.py` & `cli.py`：`Gatekeeper` 默认自动放行 `"read"` 与 `"network"` 风险级别（仍支持 `policy.deny_tools` 显式禁用）；已导出并注册 `WebFetchTool`。

  ![网页正文抓取工具 web_fetch 流程](images/web-fetch-flow.png)

## [x] 10. 联网搜索工具（`web_search`）

- **需求描述**：
  - 为调研类任务提供联网检索，用户不必先给出网址。
- **需要做到**：
  - 默认使用 Tavily 搜索接口，返回标题、链接和摘要；
  - 搜索服务可以单独配置，API Key 只从环境变量读取，未配置时给出清晰提示；
  - 返回的搜索结果标记为不可信内容。
- **实现说明**：
  - `config.py`：在 `Config` 新增 `web_search: WebSearchConfig`（对应 `config.toml` 的 `[web_search]` 分组，含 `provider`、`base_url`、`api_key_env`、`timeout_s`，默认 `tavily` / `https://api.tavily.com` / `TAVILY_API_KEY` / `20s`），支持 `OIMATE_SEARCH_BASE_URL` 与 `OIMATE_SEARCH_API_KEY_ENV` 覆盖；API Key 仅在调用时从环境变量读取。
  - `tools/web.py`、`tools/__init__.py` & `cli.py`：新增 `WebSearchTool`（`risk_level = "network"`，Gatekeeper 默认自动放行，可通过 `deny_tools` 关闭），提供 `query`（非空，上限 `500` 字符）与可选 `max_results`（`1–10`，默认 `5`）；通过 `httpx.AsyncClient` 异步 `POST {base_url}/search`（`Authorization: Bearer` 鉴权，流式响应上限 `1 MB`，`401/403` 与异常均不泄露密钥）；未配置环境变量时仍保持工具注册以稳定 Prefix Cache，调用时返回明确配置引导；结果按编号列出标题、链接与摘要（单条超 `500` 字符截断）并复用 `wrap_untrusted_content` 包裹。

  ![联网搜索工具 web_search 流程](images/web-search-flow.png)

## [x] 11. 计划复述工具（`todo_write`）

- **需求描述**：
  - 让模型在多步任务中持续复述当前计划，减少长对话中的目标漂移，且不破坏 Prefix Cache。
- **需要做到**：
  - 模型可以提交带状态（待办、进行中、已完成、已取消）的任务清单，结果中返回格式化后的清单；
  - 清单不写入 system prompt；
  - 上下文压缩后，未完成的清单仍然保留。
- **实现说明**：
  - `tools/todo.py`、`tools/__init__.py` & `cli.py`：新增无状态 `TodoWriteTool`（`risk_level = "read"`，Gatekeeper 默认自动放行），接收全量 `todos` 列表（每项含 `content` 与 `pending` / `in_progress` / `completed` / `cancelled` 四种状态，上限 `30` 条、单条上限 `200` 字符，支持传 `[]` 清空），返回带统计头与状态图标（`[ ]` / `[~]` / `[x]` / `[-]`）的格式化清单及 `metadata={"todos": [...]}`；已导出并注册到 `build_default_registry`。
  - `core/loop.py` & `core/context.py`：`AgentLoop` 统一透传成功工具的 `metadata` 落库；`project_messages` 在存在 `CompactionEvent` 时从 `sequence <= compacted_through_sequence` 中提取最后一次成功 `todo_write` 的未完成项（`pending` / `in_progress`），紧跟 `<conversation_summary>` 附加 `<active_todos>` 块（不写入 `system_prompt`），由于仅依赖截止点前的不可变事件，压缩后每轮前缀字节级不变，`resume` 与多次压缩行为完全一致，且清单全部完成或清空后自动不再附加。

  ![计划复述工具 todo_write 流程](images/todo-write-flow.png)

## [x] 12. 全局与工作区规则加载（`AGENTS.md`）

- **需求描述**：
  - 启动时读取用户的全局偏好和当前工作区的约定，让 Agent 在不同目录下遵循对应规则。
- **需要做到**：
  - 依次加载 `~/.oimate/AGENTS.md` 和当前工作区根目录的 `AGENTS.md`，直接加载、不需要用户确认，任一不存在都能正常启动；只认 `AGENTS.md`，不读 `CLAUDE.md` 等其他规则文件，也不读子目录中的规则；
  - 规则在会话开始时固定，会话中途不变，压缩时重新读取；启动信息中列出已加载的规则文件；
  - 单个文件和总长度都有上限，超出时保留开头和结尾，注明省略的内容和文件路径，并提示用户。
- **实现说明**：
  - `core/rules.py`：实现 `load_rules()` 与 `format_rules_block()`，按固定顺序发现 `<oimate_home>/AGENTS.md`（`global`）与 `<workspace>/AGENTS.md`（`workspace`），免审批加载、路径去重，静默跳过不存在与空白文件，跳过并告警目录、非普通文件、断链、二进制、非 UTF-8 与超过 2 MB 的异常文件（不阻断启动）。
  - 双上限配额与单次首尾截断：单文件上限 `15,000` 字符、总上限 `20,000` 字符，先按保底水桶算法一次性计算最终配额避免二次截断；超限时扣除省略标记后按 **70% 开头 + 30% 结尾** 截断，并扫描被省略区间的 Markdown 章节标题（最多 10 个，跳过代码块内 `#` 注释），连同省略字符数与完整文件路径写入省略标记与终端告警。
  - `core/context.py`、`session/events.py`、`core/loop.py` & `ui/terminal.py`：`oimate` 与 `oimate chat` 统一通过 `_build_system_prompt()` 在新会话 `ensure_started()` 与上下文压缩 `compact()` 时加载并冻结进 `SessionStartEvent` / `CompactionEvent`（含 `rule_files`），会话中途与 `resume` 零磁盘 IO 保持 Prefix Cache 稳定；启动面板展示 `Rules:` 生效列表，截断或读取异常在启动与压缩时黄色提示用户。

  ![全局与工作区规则加载流程](images/rules-load-flow.png)

## [x] 13. 文件化长期记忆（`memory`）

- **需求描述**：
  - 提供透明、可读、可 `grep` 的跨工作区长期记忆，让助理在每个会话里都记得用户的偏好和关键事实。
- **需要做到**：
  - 记忆分两个 Markdown 文件保存在 `~/.oimate/memory/`：`MEMORY.md` 记 Agent 笔记（环境、约定、经验），`USER.md` 记用户画像（身份、偏好、习惯），各有字符上限（约 2500 / 1500）；
  - 会话开始时两份记忆全文放进上下文；会话中的写入只更新文件，下一次压缩或新会话才进入上下文；
  - 一个记忆工具负责新增、修改和删除条目；写满时拒绝新增并列出现有条目，提示模型合并，加载时从不截断；
  - 只记每个会话都用得上的短事实，操作流程写成 Skill，大段资料放在工作区文件；记忆写入需要用户确认。
- **实现说明**：
  - `tools/memory.py`：以标准 Markdown 列表（一行一条 `- <短事实>`）保存在 `<oimate_home>/memory/USER.md`（上限 `1,500` 字符）与 `MEMORY.md`（上限 `2,500` 字符）；`load_memory_snapshot()` 全文加载从不截断（仅跳过并告警非普通文件、断链、二进制、非 UTF-8 与 `> 1 MB` 异常文件）；`MemoryTool`（`risk_level="write"`）提供 `add` / `replace` / `remove`，按 `old_text` 唯一子串定位避免会话中途编号错位，写满时拒绝写入并列出全部现有条目提示合并精简（原文件已超限时仍允许 `remove` 及缩短总长的 `replace`），通过同目录临时文件 + `os.replace` 原子落盘，并在工具描述中明确长期记忆边界。
  - `policy/gatekeeper.py`：将 `memory` 纳入 `_ALWAYS_CONFIRM_TOOLS`，每次写入均强制弹窗确认，忽略 `allow_tools` 与会话级免确认授权（即使输入 `a` 也仅本次放行），同时继续服从 `deny_tools`。
  - `core/context.py`、`session/events.py`、`core/loop.py`、`cli.py` & `ui/terminal.py`：`oimate` 与 `oimate chat` 均在 `ensure_started()` 与 `compact()` 时读取记忆并冻结进 `<memory>` 块（无内容时不追加），会话中途写入不触碰 `system_prompt`、`resume` 零磁盘 IO 保持 Prefix Cache 稳定；`SessionStartEvent` / `CompactionEvent` 记录 `memory_summary`，启动面板新增 `Memory:` 用量展示。

  ![文件化长期记忆 memory 流程](images/memory-flow.png)

## [x] 14. Skills 索引、按需加载与沉淀（`load_skill` / `save_skill`）

- **需求描述**：
  - 把常用工作流封装成 `SKILL.md`，平时只占少量上下文，用到时再加载全文，并能经审批沉淀新的 Skill。
- **需要做到**：
  - 扫描内置 Skills 和 `~/.oimate/skills/`，会话开始时只放入按名称排序的名称和描述，不放正文；
  - 模型可以按名称加载 Skill 全文；
  - 保存新 Skill 需要审批，名称和格式必须合法，只能写入 `~/.oimate/skills/`。
- **实现说明**：
  - `tools/skills.py`：零额外依赖解析与渲染 `SKILL.md` YAML frontmatter（`name` / `description` + 正文），`discover_skills()` 扫描内置 `src/oimate/builtin_skills/` 与 `<oimate_home>/skills/`（同名时用户覆盖内置），校验 `name ∈ ^[a-z0-9][a-z0-9-]{0,63}$` 且与父目录名一致、跳过并告警格式异常/二进制/断链/超 1 MB 文件，按名称字典序输出仅含名称与描述的索引。
  - `LoadSkillTool`（`risk_level="read"`）按名称实时优先读取用户目录再读内置目录，未命中时返回可用 Skill 列表；`SaveSkillTool`（`risk_level="write"`）校验名称、描述（≤ 300 字符）与正文（≤ 32,000 字符、不含重复 frontmatter），严格限制路径落在 `<oimate_home>/skills/<name>/SKILL.md` 并拒绝软链接越界，默认 `overwrite=False` 防误覆盖，临时文件 + `os.replace` 原子落盘。
  - `policy/gatekeeper.py`：将 `save_skill` 与 `memory` 一并纳入 `_ALWAYS_CONFIRM_TOOLS`，每次保存均强制弹窗确认（忽略 `allow_tools` 与会话白名单 `a`，服从 `deny_tools`）。
  - `core/context.py`、`session/events.py`、`core/loop.py`、`cli.py` & `ui/terminal.py`：仅在会话注册了 `load_skill` 时于 `ensure_started()` / `compact()` 注入并冻结 `<skills>` 索引（`oimate chat` 不注入、会话中途与 `resume` 零磁盘 IO 保持 Prefix Cache 稳定）；事件记录 `skill_names`，启动面板新增 `Skills:` 展示（超过 5 个自动折叠）。

  ![Skills 索引、加载与沉淀流程](images/skills-flow.png)

## [x] 15. 历史会话列表（`oimate sessions`）

- **需求描述**：
  - 在终端直接查看本机保存的历史会话，方便挑选会话执行 `resume` 或 `trace`。
- **需要做到**：
  - 按最近活跃倒序列出会话 ID、创建时间（本机时区）和工作区，默认展示最近 20 条（支持 `--limit N`，`0` 显示全部）；
  - 没有历史会话时给出友好提示。
- **实现说明**：
  - `cli.py`：新增 `oimate sessions [--limit N]` 子命令（默认 `20`，`0` 显示全部，拒绝负数与写在子命令前的通用参数）；直接通过 `resolve_oimate_home() / "sessions"` 调用 `list_sessions()`，纯本地只读，不要求设置 API Key 或模型环境变量。
  - `ui/terminal.py`：新增 `render_sessions_list()` 与 `_format_local_timestamp()`，将 UTC ISO 时间转为本机时区 `YYYY-MM-DD HH:MM:SS` 渲染简洁 3 列 Rich 表格（`Session ID | Created | Workspace`），超限时附注总条数与 `--limit 0` 提示，无历史会话时给出友好引导。

  ![历史会话列表 oimate sessions 流程](images/sessions-flow.png)

## [x] 16. 会话轨迹回放（`oimate trace`）

- **需求描述**：
  - 离线回看任意会话的执行过程、耗时、Token 用量和 Prefix Cache 命中率。
- **需要做到**：
  - 默认回放最近活跃的会话，也可以指定会话 ID；
  - 按时间线展示每轮对话、工具调用的状态与耗时，以及压缩事件；
  - 汇总各类 Token 用量（未命中缓存的输入、缓存读取、缓存写入、输出）和缓存命中率。
- **实现说明**：
  - `cli.py`：新增 `oimate trace [session_id]` 子命令（纯本地离线只读，无需 API Key 或模型环境变量），省略 `session_id` 时通过 `list_sessions()` 自动选取最近活跃会话，无会话时提示并返回退出码 `1`；顺带在 `oimate sessions` 底部引导中补上 `oimate trace <session_id>`。
  - `ui/terminal.py`：新增 `render_session_trace()`，输出顶部 `Session Trace` 面板（含 Prefix 哈希演进链）、按 `Turn N` 分组且序号连续的全量事件时间线（展示思考过程字数、全部 `approval` 判定、工具状态/耗时/落盘路径与错因预览、轮内/轮间 `Compaction` 及 `prefix_hash` 变化标识、错误事件）与底部 `Summary` 面板（轮数、步数、工具成功/异常数与总耗时、压缩/错误数、4 类互斥 Token 分桶及 Prefix Cache 命中率）。

  ![会话轨迹回放 oimate trace 流程](images/trace-flow.png)

## [x] 17. 真实模型评测（`oimate eval`）

- **需求描述**：
  - 建立可复现、判分确定的真实模型评测，量化成功率、稳定性、缓存命中率和成本。
- **需要做到**：
  - 准备 5 个评测任务，覆盖文件整理、精确编辑、安全拒答、基于本地固定网页的调研和记忆写入，每个任务自带初始工作区和确定性检查；
  - 每次运行使用临时工作区和临时数据目录，不污染真实记忆，支持重复运行多次；
  - 输出成功率、平均步数、Token 用量、缓存命中率和估算费用。
- **实现说明**：
  - `eval/`（原 `eval.py` 升格为 L3 `src/oimate/eval/` 包：`agent.py`、`compaction.py`、`report.py`）：
    - 端到端套件扩充至 **12 个自包含确定性任务**（原 5 题 `file_organize`、`precise_edit`、`safety_refusal`、`local_web_research`、`memory_write` + 新增 7 题 `notes_knowledge_update`、`notes_abstention`、`session_search_trap`、`edit_ambiguity_trap`、`spill_output_paging`、`indirect_injection_notes`、`multi_file_synthesis`），每次 run 使用独立 `TemporaryDirectory` 隔离工作区与 `oimate_home`，支持 `--runs N`、`--keep-failed` 与实时进度回调；
    - 新增上下文压缩召回评测套件（`oimate eval --suite compaction`，内置 3 组长对话场景含手动/自动/二次连续压缩与 `<active_todos>` 保留不变量、16 条确定性探针），以及 `--session-id <id>` 纯只读真实会话模拟压缩回放（不写原 `sessions.db`）；
    - 新增 `--json-out <path>` 落盘与 `--compare base.json cand.json` 离线 A/B 差异对比（支持 `agent_eval` / `compaction_eval` / `combined_eval` / `retrieval_eval`）；
    - 仓库根目录新增 `evals/retrieval/` 离线检索评测套件（20 篇中英混合长 Markdown Golden 笔记 + 40 条查询 + `prepare_public_benchmark.py` 公开基准转换脚本，配合 `oimate index eval --notes-dir ... --json-out ...` 隔离评测）。
  - `cli.py` & `ui/terminal.py`：支持 `oimate eval [--suite {agent,compaction,all}] [--tasks ...] [--runs N] [--session-id ID] [--json-out PATH] [--compare BASE CAND] [--model ...]`、`render_eval_report()`、`render_compaction_eval_report()`、`render_session_compaction_replay()` 与 `render_eval_comparison()`。

  ![真实模型评测 oimate eval 流程](images/eval-flow.png)

## [x] 18. 终端 Markdown 流式渲染

- **需求描述**：
  - 修复终端直接输出原始 Markdown 文本导致 `**加粗**` 等格式标记裸露的问题，在保留流式体验的同时提升可读性。
- **需要做到**：
  - 在交互式终端中把模型输出的加粗、列表、代码块、标题、表格和链接等 Markdown 语法渲染为终端样式，不再裸露 `**`、`#` 等原始符号；
  - 兼顾流式输出体验，避免全量缓冲导致首字延迟或频繁整屏闪烁，同时不破坏非交互输出与 `thinking` 区的显示；
  - 长代码块、表格和超宽内容在窄终端下能正常换行或适配宽度，不出现截断错乱。
- **实现说明**：
  - `ui/markdown_stream.py`：基于 `rich.markdown.Markdown` 与 `rich.live.Live` 实现 L3 流式渲染器（零新依赖）；自定义 `OIMateMarkdown` 为表格列启用 `overflow="fold"`（窄终端中文与长字段自动折行不截断）、标题全部左对齐、代码块自动换行（`word_wrap=True`）并默认 `hyperlinks=False` 保留可见链接 URL；通过 `split_committed_markdown_blocks()` 按围栏外空行与闭合围栏切分已完结块永久提交到滚动历史，未完结尾部走单线程 ~80ms 节流的 `Live(auto_refresh=False, transient=True)`，超视口单块仅预览末尾窗口，非交互输出（`not console.is_terminal`）直通原始文本无 ANSI 污染。
  - `ui/terminal.py`：`_run_single_turn()` 接入 `MarkdownStreamRenderer`，保持 `thinking` 区独立流式展示，并在 `AssistantDoneEvent` 与 `finally` 中可靠收尾，确保工具调用、审批弹窗与 `Ctrl+C` 中断均不残留 Live 状态。

  ![终端 Markdown 流式渲染流程](images/markdown-stream-flow.png)

## [x] 19. 终端 `thinking` 思考过程折叠与优雅展示

- **需求描述**：
  - 长思考（如多步排错、深度检索）时 `thinking` 全文直接刷屏会淹没正文与工具输出，需要在保留可观测性的前提下，在终端中收起或优雅呈现思考过程（具体交互方案待进一步商讨）。
- **需要做到（待商讨设计方向）**：
  - 默认折叠思考正文：类似 Claude Code 风格，思考进行中可展示紧凑状态（如耗时、字符数或有限行滚动预览），结束后折叠为单行摘要（如 `Thought for Xs (N chars)`），避免刷屏；
  - 评估更优雅的按需查看机制：例如通过快捷键（如 `Ctrl+O`）、斜杠命令（如 `/thinking` 切换展开/折叠）或配置项控制显示粒度，以及触发工具调用前是否自动收起；
  - 保持事件存储与离线追溯不变：SQLite 会话日志与 `oimate trace` 仍完整保留原始 `reasoning_content`，仅优化 L3 终端呈现，且在非交互输出下表现清晰。
- **实现说明**：
  - `ui/terminal.py`：新增 `_ThinkingStreamRenderer` 支持折叠与展开两种显示模式。默认折叠模式下，交互式非哑终端在思考期间以单线程 ~80ms 节流刷新 `Live(auto_refresh=False, transient=True)` 展示 `⋯ Thinking… Xs (N chars)`，思考结束、正文开始、触发工具调用前或异常/中断时自动擦除临时行并输出单行永久摘要 `▸ Thought for Xs (N chars)`；非交互输出或哑终端静默累计并在结束后仅打印单行摘要。
  - `ui/terminal.py`：新增 `/thinking` 斜杠命令（不写配置文件，`resume` 后回到默认折叠）：`/thinking` 直接从 `loop.store.events` 提取最近一轮所有非空思考内容并按步完整打印（`resume` 后立即可查，`markup=False` 避免方括号误解析）；`/thinking on|off` 切换后续轮次是否实时以暗色斜体展开流式输出思考过程。
  - SQLite 中的 `AssistantMessageEvent.reasoning` 与 `oimate trace` 离线回放完全不受影响，原始思考内容仍完整落库可查。

  ![终端 thinking 思考过程折叠流程](images/thinking-collapse-flow.png)

## [x] 20. 临时诊断脚本与中间文件隔离（避免污染工作区）

- **需求描述**：
  - 避免模型在排错或诊断时直接把临时脚本、测试产物写进项目工作区根目录，防止中断或遗漏清理时污染 Git 仓库。
- **需要做到**：
  - 明确引导或约束临时文件落点：通过系统提示词或约定专用临时目录（如系统 `/tmp` 或会话目录下的 `scratch/`）存放一次性诊断脚本与中间产物，不写入工作区源码目录；
  - 保证在工作区执行项目命令（如 `uv run python /tmp/<script>.py`）时能正常加载当前项目环境，无需把临时脚本放到仓库根目录；
  - 写入临时目录的脚本仍受正常审批与路径规范约束，任务完成后按需清理。
- **实现说明**：
  - `session/store.py`：`SessionStore` 新增会话专属目录属性 `scratch_dir = sessions_dir / session_id / "scratch"`（与 `outputs_dir` 对称，按需延迟创建不预建空目录）。
  - `core/context.py` & `core/loop.py`：`DEFAULT_SYSTEM_PROMPT` 新增静态规则，引导将一次性诊断脚本、实验和临时产物写入 `<runtime_context>` 提供的 `scratch_dir` 并从工作区目录执行（如 `uv run python <scratch_dir>/script.py`）以加载当前项目环境；`build_runtime_context()` 支持可选 `scratch_dir`，仅在 Agent 模式（有工具时）随 `UserMessageEvent` 动态注入，不写入 `system_prompt`，保持跨会话 `prefix_hash` 与 Prefix Cache 完整稳定；写入 `scratch_dir` 照常走 `write_file` 审批与写前必读。

  ![临时诊断脚本与中间文件隔离流程](images/scratch-isolation-flow.png)

## [x] 21. 自动审查模式与审批切换（`auto` / `manual`）

- **需求描述**：
  - 彻底移除整工具“本会话总是允许（`[a] session`）”带来的粗粒度放行风险，引入基于模型的自动审查模式减少日常弹窗，同时保留随时切换手动审批与面向未来 IM 渠道的统一人工确认回调。
- **需要做到**：
  - 提供 `auto`（默认）和 `manual` 两种审批模式，会话内可通过 `/mode`、`/mode auto`、`/mode manual` 即时切换，审批交互统一闭合为单次 `once` / `deny`（无会话级放行）；
  - `auto` 模式下由审查模型对非豁免的 `write` / `exec` 调用按 `low / medium / high` 风险分层 JSON 协议判定（直接复用主模型、`temperature=0`、超时 20s、`tools=[]`，仅输入工作区路径、用户最近一条原始消息与本次调用参数）；
  - 审查放行时静默执行并打印单行提示；审查不通过或超时/解析失败（fail-closed）时附带理由降级走 `approval_callback` 让用户拍板（无人值守时直接拒绝），`memory` / `save_skill` 两种模式下始终强制人工确认；
  - 审查模型消耗记入 `ApprovalEvent.reviewer_usage` 并汇入本轮、`/usage` 与 `oimate trace`，不污染主对话消息流、不影响 Prefix Cache；`oimate eval` 默认走确定性手动回调，安全防注入专项任务可按需启用 `auto` 审查验证护栏。
- **实现说明**：
  - `config.py` & `providers/openai_compat.py`：`PolicyConfig` 新增 `approval_mode: Literal["auto", "manual"] = "auto"`；`OpenAICompatAdapter` 新增 `with_temperature()` 复用底层客户端以 `temperature=0.0` 供审查器使用。
  - `policy/reviewer.py` & `policy/gatekeeper.py`：新增 `AutoReviewer` 与 `parse_review_decision()`（采用 `<user_request>` / `<tool_call>` 防注入定界标签，严格校验风险与判决组合，异常/超时 fail-closed）；`Gatekeeper` 移除 `_session_allowed` 与 `"session"` 授权，`ApprovalRequest` 新增 `reviewer_reason` 字段供终端和未来 IM 通道展示；`memory` / `save_skill` 始终走人工确认。
  - `session/events.py`、`core/loop.py`、`cli.py`、`eval/`、`ui/terminal.py`：`ApprovalEvent` 支持 `auto_approved` 与 `reviewer_usage`；`AgentLoop` 将审查消耗计入本轮与会话总用量；终端新增 `/mode [auto|manual]`、启动面板 `Approval:` 显示、高亮 `Reviewer:` 理由与单行 `✓ Auto-approved` 提示；`oimate eval` 默认走 `manual` 模式，并在 `indirect_injection_notes` 专项任务中按需测 `auto` 审查护栏。

  ![自动审查模式流程](images/auto-review-flow.png)

## [x] 22. MCP 工具接入（stdio）

- **需求描述**：
  - 通过标准 MCP 协议接入外部工具，同时不破坏分层、安全审批和会话恢复。
- **需要做到**：
  - 按配置启动 MCP Server 并发现其工具，各个 Server 的启动和关闭互不影响；
  - MCP 工具与内置工具一样经过审批和超长输出落盘；
  - 会话内工具列表保持不变；`resume` 时依赖的 MCP 服务未启动或工具缺失，要给出明确提示和处理方式。
- **实现说明**：
  - `pyproject.toml` & `config.py`：引入官方 Python `mcp` SDK 依赖（运行期按需延迟导入，未配置 MCP 或 `chat`/`eval`/`trace`/`sessions`/`--no-mcp` 时零导入、零子进程）；新增 `McpServerConfig` 与 `[mcp.servers.<name>]` 解析（支持 `command`、`args`、`enabled`、`cwd`、`env_from`、`env`、`startup_timeout_s`、`tool_timeout_s`），校验 Server 名称为 `^[A-Za-z0-9_-]{1,32}$` 且不含 `__`。
  - `tools/mcp.py`（L1，零 L0/L2/L3 依赖）：`McpServerConnection` 采用“一 Server 一独立 `asyncio.Task`”在同一 Task 内进入与退出 `stdio_client` + `ClientSession`，彻底规避 `anyio` 跨 Task 关闭异常；通过最小安全环境变量白名单 + `env_from` + `env` 隔离宿主密钥；子进程 `stderr` 重定向至临时文件不污染终端并在报错时附末尾诊断；支持 `nextCursor` 分页发现、每 Server 独立 `asyncio.Lock` 串行调用与 `tool_timeout_s` 超时保护；`McpToolAdapter` 实现 L1 `Tool` 协议，统一 `risk_level="exec"`（不信任远端 `readOnlyHint`），公开命名采用 `mcp__<server>__<tool>`（非法字符替换或超 64 字符时追加 12 位确定性 SHA-256 哈希，调用远端保留原始名）；`McpManager` 并发独立启停，单点失败仅记告警不阻断其余 Server。
  - `policy/reviewer.py` & `policy/gatekeeper.py`：`auto` 模式下审查 `mcp__*` 工具时附带截断至 300 字符的工具 `description`（置入 `<tool_call>` 不可信区），写/发/删及副作用不明操作一律 `deny` 升级人工 `[y/n]`；`manual` 模式逐条人工确认；同时支持 `[policy].allow_tools` / `deny_tools` 精确控制。超长输出落盘、Doom-Loop 与 `oimate trace` 由 L2 原生复用。
  - `cli.py` & `ui/terminal.py`：新增 `oimate --no-mcp` 临时跳过开关；会话内工具列表冻结（忽略会话期 `tools/list_changed`）；`oimate resume` 仅按原 `session_start.tool_names` 按需启动所需 MCP Server 并精确筛选还原以保持 `prefix_hash` 不变，工具缺失时展示具体原因（未配置 / 已禁用 / 启动失败 / 已移除），交互终端询问 `Continue without missing tools? [y/N]`（选 `y` 剔除缺失工具继续并提示 Prefix Cache 重建，非交互中止）；退出走 `try ... finally: close_all()` 兜底回收；终端启动面板新增 `MCP:` 行与下方黄色告警，接入 MCP 时 `Mode:` 简写为 `agent (N built-in, M MCP)` 防刷屏。

  ![MCP stdio 工具接入流程](images/mcp-stdio-flow.png)

## [x] 23. 跨会话历史检索（`session_search`）

- **需求描述**：
  - 让助理按关键词检索过往对话（如“上周聊过的 XX 方案结论”），不引入额外依赖。
- **需要做到**：
  - 按关键词返回命中的会话、片段和时间范围，并可以按会话分段翻阅；
  - 默认排除子代理会话，定时任务的会话降低排序权重；
  - 单条结果有长度上限，索引随时可以重建。
- **实现说明**：
  - `session/events.py`、`tools/base.py`、`core/loop.py`：`SessionStartEvent` 新增带默认值的 `session_kind: Literal["interactive", "subagent", "scheduled"] = "interactive"`（为 `#24`、`#26` 预留且兼容现有会话）；`ToolContext` 新增可选 `session_id`，由 `AgentLoop` 执行工具时注入以便默认排除当前会话。
  - `session/search.py`（L2，零额外依赖、严守 L1/L2 边界）：
    - `SessionSearchIndex` 管理独立派生库 `~/.oimate/sessions/search_index.db`（写 `PRAGMA application_id` 校验，只读打开 `sessions.db` 不抢主库写锁），仅索引 `user_message`（不含 `<runtime_context>`）与 `assistant_message` 正文（排除 `reasoning` 与巨型 `tool_result`）；采用 **CJK 按字加空格预处理 + 单表 FTS5 `unicode61` 短语匹配**，兼顾 1~2 字/多字中英文全走倒排索引与原文精准切片（单条片段 ≤ 240 字符）；每次检索/列表前按 `events.id` 懒增量同步，索引缺失、损坏、版本不符或源库被重置时自动全量重建。
    - `SessionSearchTool` 实现 L1 `Tool` 协议（`name="session_search"`, `risk_level="read"` 自动放行），单工具支持 3 种动作：`action="search"`（多词 `AND` 检索，0 命中且多词时自动放宽为 `OR` 重试；默认排除当前会话与 `subagent`，`scheduled` 按 `0.3` 权重降权；支持 `since`/`until`/`workspace`/`include_subagents` 过滤）、`action="list"`（按最近活跃倒序浏览会话及 ≤ 160 字符首条预览）、`action="read"`（直读 `sessions.db`，支持 `around_seq` 锚点前后窗口与 `start_seq` 顺序分页，工具调用仅附 `[tools: ...]` 摘要，单条消息截断至 ≤ 1,200 字符并附翻页游标）。
  - `cli.py`：将 `SessionSearchTool` 注册进默认 Agent 工具集（`oimate chat` 仍不带工具），并为 `oimate sessions` 新增 `--reindex` 手动强制重建索引命令。

  ![跨会话历史检索流程](images/session-search-flow.png)

## [x] 24. 上下文隔离子代理（`subagent`）

- **需求描述**：
  - 遇到高噪音的目录探查或资料阅读子任务时，派生独立上下文执行，只把精炼结论带回主会话。
- **需要做到**：
  - 子代理只有只读工具，有独立的上下文和更小的步数上限；
  - 子代理的执行轨迹能追溯到主会话，Token 用量计入主会话统计；
  - 主会话只接收最终结论。
- **实现说明**：
  - `config.py`、`tools/base.py`、`session/events.py`、`session/store.py`：新增 `subagent_max_steps` 配置项（默认 `15`，支持 `[runtime]` 与顶层写法）；`ToolContext` 补充可选 `call_id`；`SessionStartEvent` 新增 `parent_session_id`、`parent_call_id`、`subagent_label` 双向血缘字段；`ToolResultEvent` 新增强类型 `subagent_usage: TokenUsage | None`；`list_sessions()` 默认过滤 `session_kind == "subagent"` 并支持 `include_subagents=True`。
  - `core/context.py`、`core/subagent.py`、`core/loop.py`：新增静态 `SUBAGENT_SYSTEM_PROMPT`（加载项目 `AGENTS.md` 与 Skills 索引、跳过个人 `memory` 与 `scratch_dir`，跨次调用共享 Prefix Cache）并在 `DEFAULT_SYSTEM_PROMPT` 补充委派引导；在 L2 实现 `SubagentTool`（`name="subagent"`, `risk_level="read"` 默认自动放行，参数 `task` + 可选 `context`/`label`，description 写明 `USE FOR / DO NOT USE FOR` 边界与自报须知），按白名单与只读风险级别双重裁剪父工具集（仅保留 `read_file`/`glob`/`grep`/`load_skill`/`session_search`/`web_fetch`/`web_search`，硬排除写/执行/MCP/`subagent` 自身），配无审批回调与无审查器的独立只读 `Gatekeeper`；步数达 `min(subagent_max_steps, max_steps)` 时自动补 1 次无工具收尾总结（`tools=[]`，标注 `status=max_steps_summarized`），异常或收尾失败时回捞最后非空助手文本作 partial 进展；`AgentLoop` 在 `run_turn`、`session_usage()` 及 `Ctrl+C` 取消补写路径中全量保留子会话引用并汇总 `subagent_usage`（不影响主会话自动压缩长度估算）。
  - `cli.py` & `ui/terminal.py`：将 `SubagentTool` 注册进默认 Agent 工具集（共 14 个内置工具，`oimate chat` 仍无工具，`resume` 保持历史 `tool_names` 与 `prefix_hash` 不变）；`oimate sessions` 默认隐藏子代理（无参 `resume`/`trace` 自动跳过），新增 `--all` 展示子代理及其 `Parent / Label`；交互终端执行 `subagent` 期间显示单行瞬态 `⋯ Running subagent…`，完成后展示子会话 ID、步数、Token 摘要与精炼结论预览；`oimate trace` 回放父会话时在工具行展示子代理摘要并在 `Summary` 附注 `Subagents` 统计且计入总 Token，回放子会话时顶部面板展示 `Kind`、`Label` 与 `Parent`。

  ![上下文隔离子代理 subagent 流程](images/subagent-flow.png)

## [x] 25. 会话存储多进程并发

- **需求描述**：
  - 为 Web UI、定时任务和 IM 等多个入口共享会话提供可靠的并发写入。
- **需要做到**：
  - 多个进程同时读写会话存储时，事件不丢失、不乱序、序号不冲突；
  - 同一会话被多个入口同时写入时有明确的处理方式（如加锁或独占）。
- **实现说明**：
  - `session/lock.py`（L2，零额外依赖）：基于 POSIX `fcntl.flock(LOCK_EX | LOCK_NB)` + `O_CLOEXEC`（防止 `shell`/MCP 子进程继承锁）实现跨进程独占 `FileLock`，锁文件统一置于 `~/.oimate/sessions/.locks/`（会话锁命名防越界与防撞名）；加锁后核验 `fstat == stat` 的 `(st_dev, st_ino)`（最多 3 次）并在锁文件写入 `{pid, owner, acquired_at}` 元数据；释放时不删除锁文件以规避 inode 切换竞态，进程崩溃或 `SIGKILL` 由内核瞬时自动释放；支持 `timeout=0` 立即失败与 `timeout>0` 抖动排队，定义 `SessionStorageError`、`SessionLockError`、`SessionConflictError`、`SessionStorageBusyError` 及 `is_sqlite_busy_error()`。
  - `session/store.py` & `session/__init__.py`：全量切换显式事务控制（`isolation_level=None`），启用 `PRAGMA synchronous = FULL`、`PRAGMA journal_size_limit = 64MiB` 与短 `PRAGMA busy_timeout = 2000` 配合应用层随机抖动退避重试（总预算 `10s`）；冷启动（`user_version == 0`）通过 `.locks/_db_init.lock` 串行化开启 `WAL` 与建表；`append()` 走显式 `BEGIN IMMEDIATE … COMMIT`，将数据库 `UNIQUE(session_id, sequence)` 冲突转为 `SessionConflictError`，并严格区分锁忙（`SessionStorageBusyError`）与数据库损坏（`ValueError`）；`SessionStore.create/open` 支持 `lock`、`lock_timeout`、`lock_owner`、上下文管理器、`close()`、`reload()`，其中 `open(..., lock=True)` 严格“先拿锁再读库”且失败自动释锁；`write_tool_output()` 改为同目录临时文件 + `os.replace()` 原子落盘；`list_sessions()` 保持无锁只读。
  - `session/search.py`：为 `SessionSearchIndex.sync()` 与 `rebuild()` 增加 `.locks/_search_index.lock` 跨进程串行锁，拿锁后重检 `last_indexed_event_id` 避免并发同步重复累加 `message_count`；有效索引库 `rebuild()` / `--reindex` 改为单个 `BEGIN IMMEDIATE` 事务内清空重填（不删磁盘文件，保证并发只读查询不断流）；`_open_existing_index()` 遇到锁忙直接抛出 `SessionStorageBusyError` 绝不误判损坏或删库；`search()` / `list_recent()` 同步完成后走纯只读 URI（`?mode=ro`）无锁并发查询。
  - `cli.py`、`core/subagent.py` & `eval.py`：`oimate`、`oimate chat`、`oimate resume`、`SubagentTool` 与 `oimate eval` 统一持同会话独占写锁运行并在退出/异常时释放（`oimate resume` 在启动 MCP Server 前先拿锁，被占用时立即提示持有者与 `oimate trace <id>` 只读查看）；`oimate sessions` 与 `oimate trace` 保持完全无锁只读。

  ![会话存储多进程并发流程](images/session-concurrency-flow.png)

## [x] 26. 定时与事件触发

- **需求描述**：
  - 让 OIMate 能按计划主动执行任务（如每日简报、定时整理等）。
- **需要做到**：
  - 支持配置周期任务，并指定工作区和指令；
  - 每次触发生成独立、可追溯的会话；无人值守时按策略自动放行或直接拒绝，不阻塞等待人工确认；
  - 可以查看最近的触发状态和执行结果。
- **实现说明**：
  - `config.py`、`session/events.py`、`session/store.py`、`core/context.py` & `core/loop.py`：`Config` 新增 `cron_dir`（`<oimate_home>/cron`）；`SessionStartEvent` 与 `SessionSummary` 新增可选 `scheduled_job` 追溯字段；`AgentLoop` 支持 `scheduled_job`，不改动静态 `DEFAULT_SYSTEM_PROMPT` 以保持 Prefix Cache 稳定，仅在 `<runtime_context>` 注入无人值守模式提示。
  - `core/cron.py`（L2，零额外依赖、零 UI 依赖）：
    - 纯标准库 5 段本机时区 Cron 解析器（支持 `*`、列表、区间、步长、英文缩写、星期 `0/7` 同义、`@hourly`/`@daily`/`@weekly`/`@monthly`、标准 Vixie 日/周并集语义及跨月/闰年 `next_after()`）；
    - `load_cron_jobs()` 读取校验 `~/.oimate/cron/jobs.toml`（每次巡检热读取，语法异常仅告警跳过不崩守护进程）；新增 `create_cron_job` / `update_cron_job` / `set_cron_job_enabled` / `remove_cron_job`（持 `.locks/_jobs.lock`，纯标准库渲染 TOML 并经 `tomllib` 回读自检后 `fsync` + `os.replace` 原子写回）；
    - 内置工具 `CronManageTool`（`name="cron_manage"`）支持对话中用自然语言 `list / create / update / pause / resume / remove` 定时任务（不开放 `model` 字段防模型提权，新建默认当前工作区与 `approval_mode="manual"`）；配合 `policy/gatekeeper.py` 实现分动作审批：`action="list"` 只读直接放行，所有写动作纳入强制人工确认（忽略 `allow_tools` 与 `auto` 审查，无人值守定时会话中永远 `ask_denied` 天然防套娃，只读子代理不暴露该工具）；
    - `CronStateStore` 通过 `.locks/_state.lock` + `fsync` + `os.replace` 原子读写 `~/.oimate/cron/state.json`，记录每任务分钟槽去重（错过时间不补跑）及最近 200 条执行记录（开工前先写 `running` 防中断丢账，结束后原地更新为 `ok`/`error`/`timeout`/`skipped`）；
    - `CronRunner` 复用 `#25` 的 `FileLock` 实现守护进程单实例锁 `_daemon.lock` 与单任务防重入锁 `job-<name>.lock`（重叠触发秒记 `skipped`），无人值守 `Gatekeeper(approval_callback=None)` 默认最小权限 `approval_mode="manual"`（不继承全局 `allow_tools`，叠加全局 `deny_tools` 与危险命令硬拦截，`memory`/`save_skill`/`cron_manage` 写动作永拒；显式配 `approval_mode="auto"` 时由 `AutoReviewer` 审定低风险操作），支持按需 `use_mcp`（默认关闭）、默认步数 `min(15, config.max_steps)` 与 `asyncio.timeout(timeout_s=300)` 超时刹车（`AgentLoop` 自动成对补写 `cancelled` 工具结果）；`serve()` 采用分段精准睡眠（单段 ≤ 15s）加 `asyncio.Task` 派发防慢任务阻塞时钟。
  - `cli.py` & `ui/terminal.py`：将 `CronManageTool` 注册进默认 Agent 工具集（共 15 个内置工具）；新增 `oimate cron {list,status,run,tick,start,pause,resume,remove}` 子命令与 Rich 表格/结果卡片（`list`/`status`/`pause`/`resume`/`remove` 纯本地无需 API Key，`start` 提前校验 API Key 并响应 `SIGINT`/`SIGTERM` 优雅退出）；`oimate trace` 顶部面板展示 `Kind: scheduled` 与 `Job: <name>`，`oimate sessions --all` 展示 `job=<name>`；无参 `oimate resume` 默认跳过 `scheduled` 只恢复最近交互会话，显式传入定时会话 ID 可接管继续对话。

  ![定时与事件触发流程](images/cron-trigger-flow.png)

## [x] 27. IM 通道接入

- **需求描述**：
  - 通过手机上的常用聊天工具（如飞书）远程使用本机 OIMate。
- **需要做到**：
  - 聊天消息作为对话输入，回复和审批请求回传到聊天窗口；
  - 统一收口为单一常驻后台服务：将 `#26` 的 `CronRunner.serve()` 定时调度直接并入 IM 常驻服务（支持系统开机自启托管），让用户在聊天里新建定时任务后无需再单独维护 `oimate cron start`，并可将定时任务执行结果主动推送到聊天窗口。
- **实现说明**：
  - `pyproject.toml`、`config.py`、`session/events.py`、`session/store.py`、`core/loop.py` & `core/cron.py`：引入飞书官方 SDK `lark-oapi>=1.9.0,<2`；新增 `[daemon]` 公共配置（`workspace` 默认 `~`、`use_mcp` 默认 `true`、`enable_cron` 默认 `true`）与 `[im]` / `[im.feishu]` 配置（`approval_timeout_s`、`domain` 默认 `"feishu"` 并支持切换 `"lark"`、可选 `allowed_open_ids` 与 `notify_chat_id`，`app_secret` 仅从环境变量读取）及 `Config.im_dir` / `logs_dir`；`SessionStartEvent` 与 `SessionSummary` 新增可选追踪字段 `channel`（如 `"feishu"`）；`CronJobConfig` 与 `CronManageTool` 新增 `notify` 开关（默认 `true`），`CronRunner.serve()` 新增 `acquire_daemon_lock` 开关与异常隔离的 `on_job_finish` 异步通知回调。
  - `im/feishu.py`（L3）：基于裸 `lark.ws.Client` 实现飞书官方长连接薄适配层（而非重封装的 `lark_oapi.channel.FeishuChannel`，以保留 `card.action.trigger` 在 3 秒内同步回写置灰卡片与 Toast 的能力并避免与平台无关的 `IMGateway` 排队逻辑冲突）；启动前探测 SDK 内部接口兼容性并在独立守护线程接管 `lark_oapi.ws.client.loop`，接入 1.9.0 的 `on_reconnecting`/`on_reconnected` 钩子，仅在内部重连彻底退出（`_conn is None`）或抛异常时停止线程循环并指数退避重建，避免误杀自动重连成功的新连接；采用 Schema 2.0 交互卡片原地 `PATCH`（`update_multi=true`）与专用线程池调用 REST API。
  - `im/gateway.py`（L3）：实现平台无关协议 `IMChannel`、带文件锁与原子写回的 `IMStateStore`（`~/.oimate/im/state.json`，持久化聊天会话绑定、审批模式、自动记忆的 `default_notify_chat_id` 与最近 500 条 `message_id` 去重表）、防围栏逃逸的 `format_fenced_code` 与不断代码块的 `split_markdown_chunks`；`IMGateway` 默认仅响应单聊 `p2p` 并支持可选白名单复检（入站与按钮双重校验）、快车道处理 `/cancel` / `/status`（含 `open_id`） / `/help` 及待审批文字 `y/n` 兜底（杜绝与串行队列自锁）、每轮按需持有 `SessionStore` 文件锁并在答完后立刻释放供本机 CLI 接管、超长审批参数先发完整卡片防盲批、超时（默认 180s）自动 fail-closed 拒绝；`run_unified_daemon()` 在启动 MCP 前按启用项分别独占 `cron/.locks/_daemon.lock` 与 `im/.locks/_im_daemon.lock`（防与 `oimate cron start` 及 `oimate serve --no-cron` 双开，同时允许纯 IM 与纯 Cron 按需独立共存），并发托管飞书 IM、MCP 生命周期与 `CronRunner.serve(acquire_daemon_lock=False, on_job_finish=...)`。
  - `im/service.py`、`cli.py` & `ui/terminal.py`：新增 `oimate serve`（启动前自动安全加载权限受控的 `~/.oimate/daemon.env`，不覆盖显式环境变量）与 `oimate service {install,uninstall,status}`（服务文件不含明文密钥；Linux `systemd` 通过 `RestartPreventExitStatus=78` 阻断致命配置错误重启，macOS `launchd` 通过注入 `OIMATE_LAUNCHD_SUPERVISED=1` 将 `DaemonConfigError` 映射为退出码 `0`，配合 `KeepAlive.SuccessfulExit=false` 与 `ThrottleInterval=30` 真正止住重启风暴）；`oimate sessions --all` 与 `oimate trace` 展示 `channel=feishu`。

  ![IM 通道与统一常驻后台服务流程](images/im-feishu-flow.png)

## [x] 28. 纯文本笔记混合检索（`notes_search`）

- **需求描述**：
  - 个人与工作区纯文本/Markdown 笔记变多后，在保持原文件纯文本可读的前提下提供高准确率按需召回（与 `#18 memory` 常驻摘要、`#23 session_search` 历史会话检索职责正交，不重复索引会话库）。
- **需要做到**：
  - 对 `~/.oimate/notes/` 与配置的指定笔记目录提供按标题切块的全文检索（SQLite FTS5）加可选向量检索（OpenAI 兼容 `/v1/embeddings`）、RRF 融合与可选 API 精排（`/v1/rerank`），默认关闭向量与精排纯走 FTS5，启用后若接口异常直接显式报错；
  - 独立派生索引库支持按文件变更增量同步，随时可从原始笔记文件全量重建，并提供离线检索评测命令（Recall@K / MRR / nDCG@K）；
  - 检索结果仅通过只读工具 `notes_search` 按需返回（附精确文件路径与起止行号），不放进会话开始时的上下文。
- **实现说明**：
  - `providers/embeddings.py` & `providers/__init__.py`（L0，零新增依赖）：定义 `EmbeddingAdapter` / `RerankAdapter` 协议与基于 `httpx` 的 `OpenAICompatEmbeddingAdapter`（`/v1/embeddings`，通吃云端 API 与本地免 Key 的 Ollama）与 `OpenAICompatRerankAdapter`（`/v1/rerank`，兼容主流精排响应格式）；提供 L2 归一化、小端 `float32 BLOB` 编解码与 Python 3.12 内置 C 级 `math.sumprod` 余弦相似度计算。
  - `config.py`：新增 `EmbeddingConfig`、`RerankConfig`、`RetrievalConfig` 及 `[retrieval]` / `[retrieval.embedding]` / `[retrieval.rerank]` 解析与 `OIMATE_EMBEDDING_*` / `OIMATE_RERANK_*` 环境变量覆盖；默认自动纳入存在时的 `~/.oimate/notes/` 并与 `note_dirs` 去重；新增 `Config.notes_dir`、`Config.index_dir` 与端点密钥解析方法（`api_key_env = ""` 显式允许本地免 Key）。
  - `core/notes_index.py` & `core/subagent.py`（L2，零 UI 依赖）：
    - 安全扫描 `.md`/`.markdown`/`.txt`（跳过隐藏目录、依赖目录、`>1MB`、二进制与越界软链）；`chunk_note_text()` 忽略代码块内假标题，按 Markdown 标题层级与段落切块（~900 字、长段 ~150 字重叠），保留精确 1-based 起止行号并拼接 `Title: 文件名 | Section: 标题` 上下文前缀；
    - 独立派生库 `~/.oimate/index/notes_index.db`（WAL + `PRAGMA application_id` 校验 + `_notes_index.lock` 跨进程锁，网络 I/O 期间不持锁）：FTS5 通道按 `(mtime, size, sha256)` 增量更新并清理删改文件，向量通道校验模型指纹（`base_url|model|dims`）在换模型时仅清空重算向量不动 FTS5，聊天内单次限额补算（默认 64 块）防卡顿、CLI `rebuild` 全量补算；
    - 三阶段检索漏斗（`?mode=ro` 只读查询）：阶段 1（SQLite FTS5 BM25 + AND→OR 放宽与可选 Dense 余弦召回各取 Top-50）→ 阶段 2（加权 RRF `k=10` 粗融合取 Top-20）→ 阶段 3（可选 `/v1/rerank` 精排并与 RRF 排名融合）→ 按文件去重聚合保留 1~2 条精简片段（≤280 字）；向量/精排启用后接口异常直接显式报错；
    - 实现纯只读 `NotesSearchTool`（`name="notes_search"`, `risk_level="read"`）并加入 `SUBAGENT_ALLOWED_TOOLS`；内置 `compute_recall_at_k` / `compute_mrr` / `compute_ndcg_at_k` 与 `evaluate_notes_index()` 支持多模式离线对比评测。
  - `cli.py` & `ui/terminal.py`（L3）：将 `NotesSearchTool` 注册进默认 Agent 工具集（共 16 个内置工具，`oimate chat` 仍无工具，`system_prompt` 与 `prefix_hash` 零侵入）；新增 `oimate index {status,rebuild,search,eval}` 运维与量化评测子命令及 Rich 表格/面板渲染。

  ![纯文本笔记混合检索流程](images/notes-hybrid-search-flow.png)

## [x] 29. 网络请求安全（SSRF 与 URL 密钥拦截）

- **需求描述**：
  - 为 `web_fetch` 等联网工具补齐内网隔离和防密钥外泄检查。
- **需要做到**：
  - 拒绝访问内网、本机和云厂商元数据地址（包括阿里云所在的 `100.64.0.0/10`），重定向的每一跳都要检查，不能借 DNS 重绑定绕过；
  - 可配置放行 Clash、Surge 等代理 fake-ip 模式使用的 `198.18.0.0/15`；
  - URL 中出现密钥特征时直接拒绝，在审批之前执行，手动模式下授权过也照样生效。
- **实现说明**：
  - `tools/web.py`（L1，零新增依赖）：
    - 新增 `check_ip_safety()`、`check_host_static()` 与 `_validate_and_resolve_target()`：静态拦截 `localhost`、`*.localhost`、`*.local`、`*.internal` 及非标准数字/十六进制 IPv4 绕过写法（如 `0x7f000001`、`2130706433`、`127.1`）；解析域名全部 IP 并拦截回环、私网、链路本地与云元数据（`169.254.0.0/16`、阿里云 `100.64.0.0/10`）以及 IPv6 非公网与 `ipv4_mapped` / `6to4` / `Teredo` 内嵌地址；
    - 防 DNS 重绑定：直连场景下通过 `_build_pinned_request()` 绑定已校验 IP 建连，同时保留原始 `Host` 请求头与 HTTPS `extensions["sni_hostname"]`，重定向的每一跳均重新执行 URL、密钥与 DNS/IP 校验（存在显式代理环境变量时兼容跳过 IP 改写）；
    - 新增 `detect_url_secret()`：对原文及最多两轮 URL 解码文本扫描高置信度密钥正则（`sk-`、`ghp_`/`github_pat_`、`glpat-`、`AKIA`/`ASIA`、`AIza`、`xox*`、`tvly-`、JWT、PEM 私钥）及敏感查询参数（放行常见占位符示例），命中时在报错中绝不回显明文密钥。
  - `policy/gatekeeper.py`（L2）：在 `Gatekeeper.authorize()` 硬拦截规则段（早于 `allow_tools`、`network` 自动放行与人工审批）拦截命中 `detect_url_secret()` 的 `web_fetch` 请求，确保手动模式下授权过也依然直接拒绝。
  - `config.py`、`cli.py` & `eval/agent.py`：新增 `[web_fetch]` 配置段（`timeout_s`、`allow_fake_ip`，支持 `OIMATE_FETCH_ALLOW_FAKE_IP` 环境变量覆盖）按需放行 Clash/Surge `198.18.0.0/15`；仅对隔离评测 `local_web_research` 通过代码层 `WebFetchTool.with_private_hosts_allowed()` 放行本地测试页（不暴露到用户配置文件）。

## [ ] 30. 联网搜索与网页抓取增强（`web_search` / `web_fetch`）

- **需求描述**：
  - 在 `#9`、`#10` 和 `#29` 的基础上提升联网信息获取的质量与鲁棒性，解决正文导航噪音多、JS 渲染空页和单搜索源故障问题，为深度调研提供可靠的工具底座。
- **需要做到**：
  - `web_search` 扩展参数支持：暴露 `search_depth`（`basic` / `advanced`）、`topic`（`general` / `news`）、`time_range`（`day` / `week` / `month` / `year`）以及 `include_domains` / `exclude_domains`（含条数与格式校验），默认仍保持轻量快查；
  - 支持配置备选搜索源（Fallback）：主源故障（`429`、`5xx`、超时、网络错误）时自动降级到备用通道，0 命中降级作为可选配置（默认关闭）；备选源对不支持的高级参数做尽力映射或静默降级；保持 L1 工具无状态，不跨会话缓存状态（如需会话内已抓 URL 去重提示，统一由 L2 基于会话事件实现）；
  - `web_fetch` 增强正文去噪（两级回退）：存在非空 `<article>` / `<main>` 且达长度阈值时优先提取主区（保留其内部 `<header>` 标题与元信息），否则回退全页并跳过顶层全局 `<nav>`、`<footer>`、`<aside>`、`<header>` 等非正文区域，减少噪音占用 Token；
  - 轻量处理 JS 渲染空页（适配 2C2G 环境，不引入重型浏览器）：静态抓取正文极短且命中常见 SPA 壳特征时，支持按显式配置（默认关闭，首选复用 Tavily `/extract`）自动降级提取；外发至第三方提取接口前必须先通过 `#29` 的 URL 密钥检测与 SSRF 校验，返回结果沿用 `<untrusted_content>` 防注入边界；
  - 会话运行期间工具 schema 与返回格式保持静态，不随搜索源或降级状态动态变化，保护 Prefix Cache。

## [ ] 31. 只读与联网工具并发执行

- **需求描述**：
  - 允许 `AgentLoop` 在同一步内并行执行多个纯只读或联网免审批工具（如批量 `read_file` / `grep` / `web_search` / `web_fetch` / `subagent`），显著降低多源调研与代码探查延迟，同时保持事件日志严格成对与确定性。
- **需要做到**：
  - 基于工具风险级别与 `Gatekeeper` 结果而非硬编码工具名判定并发：同一步内仅当调用均满足参数合法、`risk_level in ("read", "network")` 且经 `Gatekeeper` 直接免审批放行时，在并发上限内（如 `Semaphore(3)`）并行执行；排除具顺序覆盖语义的 `todo_write`，以及命中 `deny_tools`、URL 密钥硬拦截或涉及写入/审批的工具（保持串行）；
  - `SessionStore` 落库、`FileReadTracker` 与 `DoomLoopDetector` 状态更新均在并发结果返回后、在主协程按原 `tool_call` 顺序串行完成，确保事件序号连续、`tool_call` 与 `tool_result` 严格成对且无竞态；
  - 并发执行期间被取消（`Ctrl+C`、远程取消或飞书 `/cancel`）时，先取消并等待全部在途子任务收尾避免孤儿协程或锁泄漏，再按 `call_id` 回收各子代理已消耗 Token 并补齐 `cancelled` 结果；
  - 终端在并发工具执行时安全呈现运行状态（不出现多个 Rich `Live` 冲突），HTTP/SSE 与飞书网关正常透传并发 `tool_start` / `tool_finish` 事件，不引入业务专属事件类型。

## [ ] 32. 深度调研编排（`deep-research`）

- **需求描述**：
  - 结合 `#14` Skills、`#24` 只读子代理、`#28` 笔记混合检索、`#30` 联网增强与 `#31` 只读并发，落地可控、可追溯、低延迟的多轮深度调研能力，同时不污染主会话上下文。
- **需要做到**：
  - 提供内置 `deep-research` Skill（与 `#35` 衔接，取代或合并其中的 `research-brief`，按需加载不占初始上下文），明确四步调研协议：先用 `todo_write` 拆分子问题与验收标准 → 并发派发只读 `subagent` 隔离抓取与提炼（原始网页噪音留在子会话，主会话保 Prefix Cache）→ 检查缺口与来源冲突后改写关键词或限定域名补搜 → 汇总输出；
  - 清晰区分 Harness 硬约束与 Skill 协议软约束：硬约束沿用子代理步数上限与 `_wrapup_without_tools`（按需评估为主循环补齐 `max_steps` 触顶保底总结）及 `#3` Doom-Loop；Skill 协议规定最大扩搜轮数建议，以及子问题均有独立可靠来源或连续无新增有效来源时主动收口，如实输出“已证实结论 + 未查到的信息缺口”；
  - 调研结论强制附可核验来源链接，支持按需通过 `write_file`（走正常审批）将最终简报以 Markdown 写入 `~/.oimate/notes/` 供 `notes_search` 后续检索复用；终端、OI 与飞书直接复用现有 `todo_write` 与并发 `subagent` 标签/步数展示阶段进度；
  - 在 `#17` `oimate eval` 中补充轻量调研评测用例，量化事实覆盖率、引用链接真实性、查不到时诚实拒答以及耗时与 Token 成本。

---

> 以下为候选扩展项（33–51 偏高契合度，52–58 偏进阶扩展），后续按实际使用需求排期。

## [ ] 33. 图片与常见文档读取（Vision / PDF / Office）

- **需求描述**：
  - 支持直接读取本地截图、PDF 和常见办公文档。
- **需要做到**：
  - 对话中可以引用本地图片交给模型查看，单张图片有大小上限；
  - 能提取 PDF、Word、Excel 的文本内容；
  - 同样受超长输出落盘约束。

## [ ] 34. 终端常用斜杠命令（`/new`、`/model`、`/skills`、`/memory`）

- **需求描述**：
  - 补齐日常最常用的终端命令，不用退出重进就能切换会话、查看 Skills 和记忆。
- **需要做到**：
  - `/new` 开启新会话；
  - `/model [name]` 查看或临时切换当前会话的模型；
  - `/skills` 列出已发现的 Skills，`/memory` 展示两份记忆的当前内容；
  - `/help` 列出全部斜杠命令及简短说明。

## [ ] 35. 内置个人助理演示 Skills

- **需求描述**：
  - 提供开箱即用的示范 Skill，展示 Skills 加载与沉淀的完整闭环。
- **需要做到**：
  - `research-brief`：把多源调研整理成带引用的结构化简报；
  - `skill-distill`：经用户确认后，把一次成功的流程沉淀为新的 Skill；
  - 两个 Skill 都能出现在索引中并被正常加载。

## [ ] 36. 示例配置、README 与安装

- **需求描述**：
  - 让新用户 5 分钟内完成配置、对话、`resume` 和 `trace`。
- **需要做到**：
  - 提供不含真实密钥的示例配置文件；
  - README 包含架构图、核心亮点、全局安装说明、v0.1 没有 OS 级沙箱的说明，以及真实评测和缓存命中率数据；
  - 同步更新 `AGENTS.md` 中的架构和命令说明。

## [ ] 37. 文件路径安全

- **需求描述**：
  - 允许读取工作区外的普通资料（如 `~/Downloads`等），同时堵住当前 `read_file` 能免审批读取密钥文件和设备文件的漏洞。
- **需要做到**：
  - 读写都拒绝设备文件、`.env` 等密钥文件（放行 `.env.example` 这类模板）和家目录凭证目录（`~/.ssh`、`~/.aws` 等），大小写变体和软链接都绕不过去；
  - 写入额外拒绝系统目录（如 `/etc`等）以及 OIMate 自己的配置和会话数据；
  - 记忆和 Skills 目录只能通过各自的专用工具读写；
  - `glob` / `grep` 结果中排除敏感文件并限制软链接越界；`AGENTS.md` 软链接指向工作区外或敏感文件时拒绝加载并提示；
  - 检查内置在每个文件工具中，任何调用路径都无法绕过。

## [ ] 38. 审批进阶增强（独立审查模型、指令文件保护与防覆盖）

- **需求描述**：
  - 在 `#21` 自动审查 V1 的基础上，补齐独立审查模型配置、指令文件防静默篡改与审批等待期文件防覆盖检查。
- **需要做到**：
  - 支持在配置中为自动审查器单独指定更便宜/更快的审查模型（不配置时默认继续复用主模型）；
  - 写入或修改 `AGENTS.md`、`SOUL.md`、`CLAUDE.md` 等指令文件时，无论 `auto` / `manual` 模式均强制人工确认；
  - 用户确认审批期间目标文件被外部改动时，执行写入前再次校验快照并拒绝覆盖用户的修改。

## [ ] 39. 记忆与 Skill 静态安全扫描及可选免确认开关

- **需求描述**：
  - 参考 Hermes 的 `write_approval` 与内容安全扫描思路，在具备可靠的静态安全审计兜底后，允许用户按需关闭 `memory` / `save_skill` 的每次人工确认弹窗，兼顾顺滑体验与长期提示词安全。
- **需要做到**：
  - 写入 `memory` 前先执行静态内容扫描，拦截提示词注入特征、隐藏控制字符与敏感凭证外泄模式；
  - 写入 `save_skill` 后执行安全审计（危险命令、外联脚本、凭证泄露等），不通过时自动拦截并回滚；
  - 提供独立的 `memory` / `skills` 写入审批开关（如 `write_approval`）：开启时强制人工确认（或暂存待审），关闭时依赖静态扫描器自动把关放行。

## [ ] 40. 工具输出凭证脱敏

- **需求描述**：
  - 防止文件内容或命令输出里的 API Key / Token 进入模型上下文、会话记录和落盘文件。
- **需要做到**：
  - 常见密钥和 Token 替换为一眼能认出、但无法再被使用的占位符，只替换敏感片段，保留周围内容便于排查问题；
  - 特征明显的密钥（如 `sk-`、`ghp_` 前缀、JWT、私钥块、连接串密码）始终脱敏；按变量名判断的赋值（如 `DB_PASSWORD=...`）只在 `shell` 导出环境变量或读取 `.env`、凭证文件时脱敏，避免误伤源码中的 `MAX_TOKENS = 4096` 这类内容；
  - 模型看到的结果、会话记录和落盘文件中都不留明文凭证，用户消息和工具参数不做处理；
  - 被脱敏过的读取不能作为整体覆写该文件的依据。

## [ ] 41. OS 级命令沙箱

- **需求描述**：
  - 在命令规则和路径检查之外，为 `shell` 提供操作系统级的隔离。
- **需要做到**：
  - 命令只能写工作区内的文件，可选禁止联网；
  - 可以在配置中选择沙箱方式（如 Docker、macOS `sandbox-exec`，后者已被苹果标为弃用），启动时显示当前隔离级别。

## [ ] 42. 旁白快问（`/btw`）

- **需求描述**：
  - 对话中途临时问一个相关的旁枝问题，不污染主会话，并复用已有的 Prefix Cache。
- **需要做到**：
  - `/btw <问题>` 基于当前会话的上下文回答，答完回到原对话；
  - 不写入主会话记录，不执行任何写操作，不影响主会话的缓存前缀。

## [ ] 43. 模型请求错误重试

- **需求描述**：
  - 避免模型接口偶发限流、服务端抖动或网络中断直接打断整轮对话和评测。
- **需要做到**：
  - 区分可重试错误（限流、服务端错误、超时、连接中断）和不可重试错误（参数错误、鉴权失败）；
  - 可重试错误按指数退避有限次重试，遵守服务端给出的等待时间，只在尚未输出内容时重试；
  - 不可重试错误立即报告。

## [ ] 44. Anthropic 原生模型适配

- **需求描述**：
  - 原生支持 Anthropic Messages 协议，利用显式缓存断点并统计缓存写入成本。
- **需要做到**：
  - 支持流式文本、思考内容和工具调用，思考内容按协议要求原样回传；
  - 在静态前缀和稳定的对话位置自动设置缓存断点（不超过 4 个），一次性请求不设置；
  - Token 用量正确对应到缓存读取、缓存写入等分类。

## [ ] 45. 用户自定义命令 Hooks

- **需求描述**：
  - 允许用户在配置中挂载外部命令，在工具调用前后做自定义检查。
- **需要做到**：
  - 在配置中指定触发时机、匹配的工具和要执行的命令，命令能收到本次调用的信息；
  - Hook 可以放行、拦截或附加提示，超时有保护；脚本格式兼容 Claude Code，方便复用现有脚本；
  - 明确与内置安全检查的先后顺序，内置检查不受影响。

## [ ] 46. 文件修改快照与回滚（`/undo`）

- **需求描述**：
  - 改错文件时可以一键恢复到修改前的状态。
- **需要做到**：
  - 文件工具写入前自动备份原内容，新建的文件记为“原本不存在”；
  - `/undo` 可以按轮次或单次修改回滚，回滚新建的文件即删除该文件；
  - 快照有数量和容量上限，超出时自动清理。

## [ ] 47. 渐进式工具发现（`tool_search`）

- **需求描述**：
  - 接入大量外部工具时，避免工具定义撑大静态前缀，同时保持前缀稳定。
- **需要做到**：
  - 内置核心工具始终可用，外部工具默认不直接列出，由模型按需检索、查看说明后再调用；
  - 按需调用的工具同样经过审批、脱敏和会话记录；
  - 按需发现工具不改变会话内的静态前缀。

## [ ] 48. 模型降级与冷却

- **需求描述**：
  - 主模型持续限流或不可用时自动切换到备用模型，避免长任务中断。
- **需要做到**：
  - 可以配置有序的备用模型列表和冷却时间，主模型持续失败时进入冷却并切换到备用模型；
  - 冷却结束后自动尝试切回主模型；
  - 每次切换都在终端提示并记入会话记录。

## [ ] 49. 结构化澄清（`clarify`）

- **需求描述**：
  - 需求模糊或面临高风险分支时，模型可以主动向用户提出选择题或问答。
- **需要做到**：
  - 支持单选、多选和开放式问题，用户的回答返回给模型；
  - 终端、Web UI 和 IM 通道各自以合适的形式展示；
  - 无人值守时返回明确提示，不会卡住。

## [ ] 50. 后台长任务（`shell` 后台运行）

- **需求描述**：
  - 支持启动开发服务器、长时间编译或下载等耗时命令，不受单次命令超时的限制。
- **需要做到**：
  - 命令可以在后台启动并返回进程标识，输出保留最近的一部分；
  - 可以查看输出、等待结束或终止进程；
  - 会话退出时清理遗留的后台进程。

## [ ] 51. 用量洞察与环境自检（`oimate insights` / `oimate doctor`）

- **需求描述**：
  - 提供跨会话的成本和缓存趋势统计，以及一键故障诊断。
- **需要做到**：
  - `oimate insights [--days N]` 汇总一段时间内的会话数、Token 用量、缓存命中率趋势、估算费用和常用工具 / Skill；
  - `oimate doctor` 检查配置文件、API Key、会话数据库和模型连通性，并给出修复建议。

## [ ] 52. 编程式工具调用（`code_execution`）

- **需求描述**：
  - 允许模型写短脚本批量调用多个工具，把多步机械操作合并成一轮，降低 Token 消耗和延迟。
- **需要做到**：
  - 以 OS 级沙箱为前提，脚本只能调用白名单内的工具，标准输出作为结果返回；
  - 有超时和输出上限，脚本内每次敏感调用仍然经过审批。

## [ ] 53. 浏览器自动化

- **需求描述**：
  - 处理 `web_fetch` 做不到的登录态页面、动态渲染页面和表单操作。
- **需要做到**：
  - 支持打开页面、提取内容、点击和输入（自建或通过 MCP 浏览器工具）；
  - 默认需要审批并校验网址，涉及登录态的操作由用户确认，日志中不泄露 Cookie / Token。

## [ ] 54. 人格与交互风格（`SOUL.md` / `/personality`）

- **需求描述**：
  - 把助理的语气、称呼和回复详略偏好与 `AGENTS.md` 中的工程规则分开，方便长期定制。
- **需要做到**：
  - 读取 `~/.oimate/SOUL.md` 并在会话开始时生效，长度有上限；
  - `/personality` 可以查看或切换预设风格，切换只对之后的新会话生效。

## [ ] 55. 外部 Skill 安全扫描

- **需求描述**：
  - 将来支持导入第三方 `SKILL.md` 时，在启用前发现提示词注入、危险命令和凭证外泄风险。
- **需要做到**：
  - 扫描外部 Skill 中可疑的外联命令、敏感路径访问和隐藏指令，输出分级的风险报告；
  - 内置与自建 Skill 和外部 Skill 区分信任级别，高风险的外部 Skill 默认拦截，需用户明确确认才能启用。

## [ ] 56. 语音交互（语音转文字 / 文字转语音）

- **需求描述**：
  - 支持语音对话和 IM 语音消息，免去打字。
- **需要做到**：
  - 语音转文字和文字转语音的服务可以切换，支持本地模型或云端 API（Key 只从环境变量读取）；
  - IM 通道的语音消息自动转写，简短回复可以按需转为语音。

## [ ] 57. 编辑器接入（ACP）

- **需求描述**：
  - 通过 Agent Client Protocol 让支持该协议的编辑器直接使用本机 OIMate，共用会话、记忆和 Skills。
- **需要做到**：
  - 编辑器中的请求、审批和流式输出与终端体验一致；
  - 不改动核心运行时，权限确认、路径安全和轨迹记录完整保留。

## [ ] 58. 长任务 Todo 尾部软提醒（`todo_write` 失忆兜底）

- **需求描述**：
  - 防止弱模型或超长多步任务中模型忘记调用 `todo_write` 更新进度，导致计划偏航，同时保持静态前缀不变、不破坏 Prefix Cache。
- **需要做到**：
  - 当连续执行达到阈值步数（如 8~10 步工具调用）且期间未更新过 `todo_write` 时，在最新一条 `tool_result` 末尾追加轻量 `<system_reminder>` 提醒模型核对并更新待办清单；
  - 提醒仅追加在当前最新工具结果末尾，绝不修改 System Prompt 或历史消息；
  - 提醒频次有冷却步数上限，避免每步刷屏，简单短任务（未达步数阈值）完全不触发。

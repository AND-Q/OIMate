<div align="center">

# OIMate

**A Local-First, Minimal, Observable, KV Prefix-Cache-Friendly Personal AI Agent Harness**

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![uv](https://img.shields.io/badge/Managed%20by-uv-DE5FE9)](https://docs.astral.sh/uv/)
[![Tests](https://img.shields.io/badge/Tests-239%20passed-2ea44f)](#development--testing)
[![Ruff](https://img.shields.io/badge/Lint-Ruff-D7FF64?logo=ruff&logoColor=black)](https://docs.astral.sh/ruff/)
[![Architecture](https://img.shields.io/badge/Architecture-4--Layer%20Strict-0969DA)](#architecture)

[中文](README.md) · **English**

[Quick Start](#quick-start) · [Features](#feature-overview) · [Core Design](#core-engineering-highlights) · [Architecture](#architecture) · [Tools & CLI](#built-in-tools--cli-reference) · [Configuration](#full-configuration-example) · [Benchmarks & Logs](#live-evaluation--soak-test-results)

</div>

<br>

<table>
  <tr>
    <td align="center" width="74%">
      <img src="docs/images/demo-oi-desktop.jpg" alt="OI desktop client connected to OIMate via FastAPI HTTP+SSE gateway" width="100%">
      <br>
      <sub><b>OI Desktop</b> (FastAPI HTTP+SSE gateway): collapsed thinking, tool latency trace & streaming Markdown</sub>
    </td>
    <td align="center" width="26%">
      <img src="docs/images/demo-feishu-mobile.jpg" alt="Feishu mobile DM card reply with 98.2% Prefix Cache hit footer" width="100%">
      <br>
      <sub><b>Feishu DM</b> (WebSocket long connection): card reply & <code>98.2%</code> cache-hit footer</sub>
    </td>
  </tr>
</table>

---

## Why OIMate?

**Core philosophy: `Agent = Model + Harness`.** The model handles reasoning and decision-making; the harness owns context engineering, tool execution, deterministic safety guardrails, persistence, and observability.

OIMate intentionally avoids heavy orchestration frameworks (such as LangChain / LangGraph) and heavyweight local ML dependencies (`torch`, `faiss`, etc.). Built with clean, readable Python 3.12 code, its core loop can be read in one sitting while delivering an end-to-end personal assistant workflow — spanning **terminal interaction**, **hybrid local notes retrieval**, **Feishu/Lark IM two-way approvals**, and a **unified background daemon with Cron scheduling**.

> **Real-World Production Soak Test**: Ran continuously for **16.5 hours** on a cloud Ubuntu server (surviving 9h15m and 5h30m idle intervals), completing **38 turns, 135 steps, and 97 tool calls** via mobile Feishu chat (including two 15-step read-only subagent runs) with **0 framework errors** and a **92.3% overall Prefix Cache hit rate** across 8.19M prompt tokens. See the [redacted Feishu soak test log](docs/logs/2026-12-06-im-feishu-session.md).

---

## Feature Overview

Here is a complete at-a-glance map of every capability currently implemented in OIMate; the following **Core Engineering Highlights** section explains how caching, concurrency, safety, and retrieval work under the hood.

| Area | Implemented Capabilities |
| :--- | :--- |
| **Multi-Surface Chat & Continuity** | Interactive terminal Agent (`oimate`) and tool-free chat (`oimate chat`); streaming Markdown & collapsible thinking (`/thinking [on\|off]`); cross-surface `resume` (resume Feishu or Cron sessions directly from the terminal); Feishu/Lark WebSocket DM with single-card streaming updates; optional FastAPI HTTP+SSE remote gateway (for desktop launchers/scripts); `OIMATE_HOME` environment isolation |
| **Filesystem, Search & Shell** | Paginated `read_file`; `write_file` and exact-unique `edit_file`; `glob` pattern matching and `grep` regex search; async `shell` with timeout process-group cleanup; per-session `scratch/` directory and spill-on-write pagination for oversized tool outputs |
| **Web Research** | `web_search` (Tavily) and `web_fetch` (HTML-to-text fetcher), wrapping all external output inside `<untrusted_content>` boundaries |
| **Memory, Rules & Knowledge** | Automatic loading of global/workspace `AGENTS.md`; file-backed long-term memory (`USER.md` / `MEMORY.md`) via `memory`; reusable workflows as Skills (`load_skill` / `save_skill`); cross-session FTS5 search (`session_search`); 3-stage hybrid search over plain-text/Markdown notes (`notes_search`) |
| **Planning, Subagents & MCP** | `todo_write` checklist tracking; isolated read-only `subagent` runs returning concise summaries; standard Stdio MCP client integration with namespace isolation |
| **Cron & Unified Daemon** | Declarative `~/.oimate/cron/jobs.toml` scheduling with minute-level hot reload; `cron_manage` for creating, listing, pausing, resuming, and removing jobs; `oimate serve` hosting Feishu IM, HTTP+SSE API, and Cron in one process with proactive card push; `oimate service` managing `systemd` / `launchd` auto-start |
| **Safety & Tiered Approvals** | `auto` (review model + fail-closed human escalation) and `manual` (prompt every write/exec) modes with live `/mode` switching; dangerous shell regex blocking; read-before-write & staleness checks; Doom-Loop circuit breaking; mandatory human confirmation for `memory`, `save_skill`, and non-`list` `cron_manage`; Feishu card buttons + `y`/`n` chat approvals |
| **Context & Crash Recovery** | Auto and manual `/compact` summarization (preserving raw history and supporting repeated compactions); append-only SQLite WAL event store; cross-process file locks against concurrent overwrites; graceful `Ctrl+C` turn cancellation with resumable logs |
| **Observability, Ops & Eval** | `sessions` listing and index rebuilding; `trace` timeline, tool latency, subagent rollup, and cache-hit replay; `eval` 12-task agent suite, compaction recall suite, read-only real-session compaction replay, and offline A/B comparison; `index` management and `Hit@K` / `Recall@K` / `MRR` / `nDCG@K` benchmarking |
| **Models & Secure Config** | Any OpenAI-compatible API (OpenAI, DeepSeek, Qwen, Ollama, etc.) with full `reasoning_content` replay and cross-provider cache-hit normalization; optional `/v1/embeddings` and `/v1/rerank` (or `/reranks`); layered `config.toml` + env + CLI config with all secrets read strictly from env vars |

---

## Core Engineering Highlights

### 1. KV Prefix-Cache-First Context Engineering
- **Frozen Static Prefix with Hash Verification**: System prompt, lexicographically sorted Tool Schemas, global/workspace `AGENTS.md` rules, long-term memory, and Skills index are snapshotted at session start with a recorded `prefix_hash`, staying byte-for-byte identical within each compaction cycle.
- **Deterministic Pure-Function Projection**: Messages sent to the LLM are projected purely from the SQLite event stream without reading disk; dynamic runtime context (timestamps, workspace state) is frozen into `user_message` events upon creation, guaranteeing byte-exact replay on `resume` or `trace`.
- **Spill-on-Write**: Oversized tool outputs are spilled to `sessions/<id>/outputs/<call_id>.txt` before persistence (soft-wrapped to 1,000 chars per line for pagination), keeping only head/tail previews and file paths in context without mutating historical messages or invalidating KV cache.
- **Non-Destructive Auto-Compaction**: When estimated prompt usage approaches the context limit (default 80%), OIMate splits strictly on complete turn boundaries (never separating paired `assistant_message` and `tool_result` events), renders the target turns into a plain-text transcript, generates a structured summary via an isolated, tool-free summary request, and appends a `compaction` event while preserving full raw history.
- **Side-Effect-Free Plan Recitation**: `todo_write` writes formatted task checklists only into trailing `tool_result` entries rather than mutating the System Prompt, keeping long tasks focused without breaking prefix caching.

### 2. Event Sourcing, Multi-Process Concurrency & Observability
- **Single SQLite WAL Event Store**: Every session appends events immediately to `~/.oimate/sessions/sessions.db`, enabling seamless `resume`, `sessions`, `trace`, and cross-surface continuity (you can `oimate resume` a Feishu or Cron session directly in the terminal).
- **Strict `tool_call` / `tool_result` Pairing**: Whether a tool call succeeds, is denied, times out, triggers circuit-breaking, or is cancelled via `Ctrl+C`, it always records a paired `tool_result` so interrupted sessions remain valid and resumable.
- **Multi-Process Concurrency Guard**: Cross-process session file locks, jittered retries on `BEGIN IMMEDIATE` write transactions, and a unique `(session_id, sequence)` constraint prevent silent overwrites when CLI, Feishu IM, the SSE gateway, and Cron access sessions concurrently.
- **Cross-Provider Token Usage Normalization**: L0 normalizes usage into four mutually exclusive buckets (`uncached_input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `output_tokens`) across OpenAI, Qwen, and DeepSeek cache-read formats (`cache_write_tokens` is currently `0`), and supports full-history `reasoning_content` replay (Preserved Thinking) for byte-stable prompt prefixes across turns.

### 3. Deterministic Safety Guardrails & Tiered Approval
Every tool call passes through a fixed pipeline: **schema validation → read-before-write & staleness check (`write_file` / `edit_file`) → Gatekeeper approval → execution → spill-on-write (non-`read_file`) → Doom-Loop check & `tool_result` persistence**.
- **Dual Approval Modes (`auto` / `manual`)**:
  - `auto` (default): A standalone, prefix-free `AutoReviewer` model evaluates low/medium-risk write, exec, or external MCP calls; safe actions run automatically while uncertain or denied calls fail closed and escalate to human confirmation.
  - `manual`: Prompts the user for every non-read-only, non-default-allowed tool call (`[y]` allow once / `[n]` deny; no in-memory session-wide allowlist).
- **Hard Guardrails That Cannot Be Bypassed**: Dangerous shell command regex blocking, Read-before-Write staleness checks (`read_tracking`), `web_fetch` `http/https`-only + no embedded URL credentials + size/redirect limits + `<untrusted_content>` wrapper, Doom-Loop circuit breaking (hint after 3 identical failures, stop after 5), and mandatory human confirmation for `memory`, `save_skill`, and non-read-only `cron_manage` writes.

### 4. Three Orthogonal Layers of Personalization & Knowledge
OIMate separates long-term knowledge into three non-overlapping layers with zero redundant indexing and no prompt bloat:

| Layer | Storage | Retrieval Mechanism | Primary Use Case |
| :--- | :--- | :--- | :--- |
| **Long-Term Memory & Skills** | `~/.oimate/memory/{USER,MEMORY}.md`<br>`~/.oimate/skills/<name>/SKILL.md` | Full memory + Skills index frozen in static prefix; full skill bodies loaded on demand via `load_skill` | Stable user preferences, durable conventions, reusable workflows |
| **Past Session Search** | `~/.oimate/sessions/search_index.db` (derived from `sessions.db`) | `session_search` (SQLite FTS5 across past conversations) | Recalling prior investigations, commands, and decisions |
| **Plain-Text Notes Hybrid Search** | `~/.oimate/notes/` + custom `note_dirs` | `notes_search` (3-stage funnel: FTS5 BM25 + optional dense cosine → RRF fusion → optional `/v1/rerank` or `/reranks`) | Precision retrieval over personal Markdown / plain-text notes |

> The derived index `~/.oimate/index/notes_index.db` uses only Python's standard `sqlite3`, Python 3.12's C-level `math.sumprod`, and `httpx` — zero heavy ML packages. It supports heading-aware chunking, incremental sync, embedding model fingerprint invalidation, and offline retrieval benchmarking via `oimate index eval` (`Hit@K`, `Recall@K`, `MRR`, `nDCG@K`).

### 5. Ecosystem Extensibility & Always-On Multi-Surface Access
- **Stdio MCP Client**: Connects to external stdio MCP servers using the official `mcp` SDK with namespace isolation and full Gatekeeper approval enforcement.
- **Read-Only Subagents (`subagent`)**: Spawns isolated read-only subagents for deep research or codebase inspection, returning only a distilled summary to protect the parent context window while rolling up subagent token usage into parent `trace` reports.
- **Unified Always-On Daemon (`oimate serve`: Feishu/Lark IM + HTTP+SSE Gateway + Cron)**:
  - Official Feishu WebSocket long connection (no public IP or webhook domain required) with single-card in-place streaming updates;
  - Two-way approvals via interactive card buttons or fast-track chat replies (`y` / `n`);
  - Optional built-in **FastAPI HTTP+SSE remote gateway** (`src/oimate/api/` with Bearer token auth, session management, streaming turns, async approvals, cancellation, and manual `/compact`) — see [docs/api.md](docs/api.md) and [docs/openapi.json](docs/openapi.json);
  - In-process `CronRunner` scheduler supporting conversational job creation (`cron_manage`), minute-level hot reload, and proactive result push to Feishu;
  - Built-in `oimate service install` for `systemd` (Linux) and `launchd` (macOS) auto-start management.

---

## Architecture

OIMate enforces a **top-down 4-layer dependency hierarchy** (L1 and L0 are mutually independent). `tests/test_loop_integration.py::test_layer_dependency_boundaries` statically checks imports via AST for `tools/` (blocking `providers`, `core`, `session`, `ui`) and L2 (`core/`, `session/`, `policy/`, blocking `ui`, `rich`, `prompt_toolkit`):

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│  L3  Surface & Ops      cli.py, eval/, ui/, im/, api/                        │
│      • Rich + prompt_toolkit streaming CLI (thinking collapse, MD, HITL)     │
│      • Feishu WS gateway, FastAPI HTTP+SSE API & daemon (serve / service)    │
│      • Ops & benchmarking: oimate sessions / trace / eval / cron / index     │
└───────────────────────────────────────┬──────────────────────────────────────┘
                                        │  AsyncIterator[HarnessEvent] + ApprovalCallback
                                        ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  L2  Harness Runtime    core/, session/, policy/           [Zero UI imports] │
│      • core/     AgentLoop, pure Context projection, non-destructive         │
│                  Compaction, Rules, Subagent, Cron, Notes Hybrid Index       │
│      • session/  Append-only SQLite WAL, cross-process locks, Spill, FTS5    │
│      • policy/   Gatekeeper, AutoReviewer, Read-before-Write, Doom-Loop      │
└───────────────────┬─────────────────────────────────────────┬────────────────┘
                    │ Tool Protocol                            │ ModelAdapter Protocol
                    ▼                                         ▼
┌───────────────────────────────────────────┐   ┌──────────────────────────────┐
│  L1  Capability & Knowledge   tools/      │   │  L0  Model Provider          │
│      • Filesystem, Search, Shell, Web     │   │      providers/              │
│      • Memory, Skills, Todo, Stdio MCP    │   │      • OpenAI-compat chat    │
│      • Stateless; unaware of sessions/UI  │   │      • /v1/embeddings        │
│                                           │   │      • /v1/rerank(/reranks)  │
└───────────────────────────────────────────┘   └──────────────────────────────┘
```

### Key Architecture Diagrams

<details>
<summary><b>Expand: Feishu IM Two-Way Approval & Unified Daemon Flow (im-feishu-flow.png)</b></summary>

![Feishu IM and Unified Daemon Architecture](docs/images/im-feishu-flow.png)

</details>

<details>
<summary><b>Expand: 3-Stage Hybrid Notes Retrieval & Offline Eval Flow (notes-hybrid-search-flow.png)</b></summary>

![Plain-Text Notes Hybrid Retrieval Architecture](docs/images/notes-hybrid-search-flow.png)

</details>

<details>
<summary><b>Expand: Non-Destructive Auto-Compaction & Prefix Cache Flow (compaction-flow.png)</b></summary>

![Auto-Compaction Flow](docs/images/compaction-flow.png)

</details>

<details>
<summary><b>Expand: Read-Only Subagent Isolation & Token Rollup Flow (subagent-flow.png)</b></summary>

![Subagent Flow](docs/images/subagent-flow.png)

</details>

<details>
<summary><b>Expand: Stdio MCP Client & Gatekeeper Pipeline (mcp-stdio-flow.png)</b></summary>

![MCP Stdio Flow](docs/images/mcp-stdio-flow.png)

</details>

<details>
<summary><b>Expand: Multi-Process Session Concurrency & Optimistic Locking (session-concurrency-flow.png)</b></summary>

![Multi-Process Session Concurrency Flow](docs/images/session-concurrency-flow.png)

</details>

> The [docs/images/](docs/images/) directory contains **26 high-resolution architecture diagrams** covering every subsystem (auto-review, read-before-write, doom-loop, spill-on-write, skills, memory, cron, eval, and more).

---

## Quick Start

### Prerequisites
- Python **3.12+**
- [uv](https://docs.astral.sh/uv/) package manager
- Any **OpenAI-compatible** LLM endpoint (OpenAI, DeepSeek, Qwen, local Ollama, etc.)

### 1. Clone & Install

```bash
git clone https://github.com/AND-Q/OIMate.git
cd OIMate
uv sync
```

### 2. Configure Model & API Key

OIMate **never stores plaintext secrets in config files**; all API keys are read strictly from environment variables.

```bash
mkdir -p ~/.oimate

cat <<'EOF' > ~/.oimate/config.toml
[model]
base_url = "https://api.deepseek.com/v1"
model = "deepseek-chat"
api_key_env = "DEEPSEEK_API_KEY"
context_window = 128000

[policy]
approval_mode = "auto"   # "auto" (model review + human escalation) or "manual"
EOF

export DEEPSEEK_API_KEY="sk-your-key"
```

### 3. Launch & Inspect Sessions

```bash
# Start Agent mode (all 16 built-in tools + configured MCP tools)
uv run oimate

# Start pure chat mode (zero tools, lightweight conversation)
uv run oimate chat

# Resume the latest (or specified) session in its original mode
uv run oimate resume [session_id]

# List sessions and inspect timelines (step latency, tool results, Prefix Cache rate)
uv run oimate sessions --all
uv run oimate trace [session_id]
```

> **Isolated Sandbox Tip**: Prefix any command with `OIMATE_HOME=/tmp/oimate-sandbox` to run against a completely isolated state directory without touching `~/.oimate/`.

---

## Built-in Tools & CLI Reference

### 16 Built-in Tools

The registry emits tool schemas in deterministic lexicographical order to preserve KV Prefix Cache stability:

| Category | Tool | Risk | Description |
| :--- | :--- | :---: | :--- |
| **Filesystem** | `read_file` | `read` | Line-numbered paginated reader with long-line protection |
| | `write_file` | `write` | Create or overwrite files (overwrites require full prior read) |
| | `edit_file` | `write` | Unique exact-match edits (enforces read-before-write & staleness checks) |
| | `glob` / `grep` | `read` | Fast filename pattern matching and regex content search |
| **Execution** | `shell` | `exec` | Async process-group execution with timeout cleanup and denylist checks |
| **Web** | `web_search` | `network` | Tavily web search integration (`TAVILY_API_KEY` via env) |
| | `web_fetch` | `network` | HTML-to-text web fetcher (`http/https` only, no embedded URL credentials, size/redirect limits, `<untrusted_content>` wrapper) |
| **Knowledge** | `memory` | `write` | Read/write `~/.oimate/memory/{USER,MEMORY}.md` with size limits |
| | `load_skill` / `save_skill` | `read` / `write` | On-demand skill loading and workflow distillation into `SKILL.md` |
| | `session_search` | `read` | Cross-session SQLite FTS5 full-text search |
| | `notes_search` | `read` | 3-stage hybrid search over plain-text/Markdown notes |
| **Orchestration** | `todo_write` | `read` | Side-effect-free checklist updates via trailing tool results |
| | `subagent` | `read` | Spawns an isolated read-only subagent returning a concise summary |
| | `cron_manage` | `write` | Create, list, pause, resume, or remove scheduled jobs conversationally |

### CLI Subcommands

| Command | Purpose |
| :--- | :--- |
| `oimate [--workspace DIR] [--model M] [--base-url URL] [--api-key-env ENV] [--no-mcp]` | Start an interactive Agent session |
| `oimate chat [--workspace DIR] [--model M] [--base-url URL] [--api-key-env ENV]` | Start a tool-free conversation session |
| `oimate resume [session_id] [--workspace DIR] [--model M] [--base-url URL] [--api-key-env ENV]` | Resume a saved session (defaults to latest) |
| `oimate sessions [--all] [--limit N] [--reindex]` | List interactive, subagent, and scheduled sessions, or rebuild `search_index.db` |
| `oimate trace [session_id]` | Replay session timeline, tool durations, subagents, and cache metrics |
| `oimate eval [--suite {agent,compaction,all}] [--tasks LIST] [--runs N] [--session-id ID] [--keep-failed] [--input-price USD] [--cache-read-price USD] [--output-price USD] [--json-out PATH] [--compare A B]` | Run 12-task agent / compaction recall benchmarks, read-only compaction replay, or offline A/B comparison |
| `oimate cron {list,status,run,tick,start,pause,resume,remove}` | Manage and execute `~/.oimate/cron/jobs.toml` scheduled jobs |
| `oimate serve [--workspace DIR] [--no-im] [--no-api] [--no-cron] [--no-mcp] [--env-file PATH]` | Run the unified daemon (Feishu IM gateway + FastAPI HTTP+SSE gateway + Cron scheduler) |
| `oimate service {install,uninstall,status}` | Manage OS auto-start services (`systemd` / `launchd`; `install` supports `--workspace`, `--env-file`, `--no-im`, `--no-api`, `--no-cron`, `--no-mcp`, `--dry-run`) |
| `oimate index {status,rebuild,search,eval}` | Manage the local notes hybrid index (`rebuild [--no-embed]`, `search QUERY [--limit N] [--path PREFIX] [--mode MODE]`, `eval DATASET [--k K] [--modes LIST] [--notes-dir DIR] [--json-out PATH]`) |

### Interactive Slash Commands

- **Terminal**: `/help` · `/usage` · `/mode [auto|manual]` · `/thinking [on|off]` · `/compact` · `/exit` (`/quit`)
- **Feishu DM**: `/help` · `/status` · `/new` · `/mode [auto|manual]` · `/usage` · `/compact` · `/cancel` (`/stop`)

---

## Full Configuration Example

`~/.oimate/config.toml` supports enabling any optional capability on demand:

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
approval_mode = "auto"            # "auto" or "manual"
allow_tools = []                  # Additional tools allowed without prompting
deny_tools = []                   # Hard-blocked tools
deny_shell_patterns = []          # Additional regex patterns to block in shell

[web_search]
provider = "tavily"
base_url = "https://api.tavily.com"
api_key_env = "TAVILY_API_KEY"    # export TAVILY_API_KEY=...

# Optional: Connect external stdio MCP servers
[mcp.servers.filesystem]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem", "/path/to/dir"]
enabled = true
env_from = []                     # Pass secret env vars by name into MCP process

# Optional: Unified daemon shared settings (oimate serve / oimate.service)
[daemon]
workspace = "~"
enable_cron = true
use_mcp = true

# Optional: FastAPI HTTP+SSE gateway (export OIMATE_API_TOKEN=...)
[api]
enabled = false
host = "127.0.0.1"
port = 8765
token_env = "OIMATE_API_TOKEN"

# Optional: Feishu/Lark IM channel (export FEISHU_APP_SECRET=...)
[im]
approval_timeout_s = 180

[im.feishu]
enabled = false
domain = "feishu"                 # "feishu" (CN) or "lark" (Global)
app_id = "cli_xxxxxxxxxxxx"
app_secret_env = "FEISHU_APP_SECRET"
allowed_open_ids = []             # Recommended: add your open_id (send /status in DM)

# Optional: Plain-text notes hybrid search (FTS5 works out-of-the-box on ~/.oimate/notes/)
[retrieval]
note_dirs = ["~/Notes"]
include_default_notes_dir = true
fts_weight = 0.5
vector_weight = 0.5
rrf_k = 10

[retrieval.embedding]
enabled = false                   # Enable dense vector recall alongside FTS5
base_url = "https://api.siliconflow.cn/v1"
model = "BAAI/bge-m3"
api_key_env = "SILICONFLOW_API_KEY"  # Set "" for keyless local servers (e.g., Ollama)
batch_size = 32                   # Embedding batch size (use 10 for Aliyun DashScope limits)

[retrieval.rerank]
enabled = false                   # Enable /v1/rerank (or explicit /reranks) API reranking stage
base_url = "https://api.siliconflow.cn/v1"
model = "BAAI/bge-reranker-v2-m3"
api_key_env = "SILICONFLOW_API_KEY"
```

---

## Directory Layout

### Runtime State (`~/.oimate/`, overridable via `OIMATE_HOME`)

```text
~/.oimate/
├── config.toml                       # Main config (no plaintext secrets)
├── daemon.env                        # Optional daemon env file (chmod 600 recommended)
├── AGENTS.md                         # Optional global rules (loaded into static prefix)
├── sessions/
│   ├── sessions.db                   # Append-only SQLite WAL event store
│   ├── search_index.db               # Derived cross-session FTS5 index (rebuild via --reindex)
│   └── <session_id>/
│       ├── outputs/<call_id>.txt     # Spilled oversized tool outputs (Spill-on-Write)
│       └── scratch/                  # Per-session scratch directory
├── im/
│   └── state.json                    # IM chat bindings, Cron push target & dedup history
├── memory/
│   ├── USER.md                       # Long-term user profile & preferences
│   └── MEMORY.md                     # Durable agent notes
├── skills/<name>/SKILL.md            # User-defined and distilled reusable skills
├── notes/                            # Default plain-text / Markdown notes directory
├── index/notes_index.db              # Derived hybrid notes index (safe to rebuild anytime)
├── cron/
│   ├── jobs.toml                     # Declarative Cron schedule (hot-reloaded per minute)
│   └── state.json                    # Recent scheduled run history & session IDs
└── logs/daemon.log                   # Unified background daemon log
```

### Source Tree

```text
src/oimate/
├── cli.py                            # L3: All CLI subcommands & default registry wiring
├── eval/                             # L3: 12-task agent eval, compaction recall eval & A/B compare
├── config.py                         # Pydantic config schema & env overrides
├── ui/                               # L3: Rich + prompt_toolkit streaming terminal
├── im/                               # L3: Feishu WS channel, approval gateway, systemd/launchd
├── api/                              # L3: FastAPI HTTP+SSE gateway (auth, streaming, async approvals)
├── core/                             # L2: loop, context, compaction, rules, subagent, cron, notes_index
├── session/                          # L2: events, store (WAL), lock (multi-process), search (FTS5)
├── policy/                           # L2: gatekeeper, reviewer, read_tracking, doom_loop
├── tools/                            # L1: filesystem, search, shell, web, memory, skills, todo, mcp
└── providers/                        # L0: base, openai_compat, embeddings (/v1/embeddings & /v1/rerank|/reranks)
```

---

## Live Evaluation & Soak Test Results

All live verifications were executed on cloud Ubuntu servers against real LLM APIs. Full redacted transcripts and raw JSON baselines are archived under [docs/logs/](docs/logs/):

| Verification | Key Metrics | Redacted Log |
| :--- | :--- | :--- |
| **16.5-Hour Feishu IM Overnight Soak Test** | 38 turns · 135 steps · 97 tool calls · 2 × 15-step subagents · **0 Errors** · `8,187,778` total prompt tokens · **92.3% Prefix Cache hit rate** (97%–99.9% per active step) | [2026-12-06-im-feishu-session.md](docs/logs/2026-12-06-im-feishu-session.md) |
| **Preserved Thinking Cache Benchmark** | 10 turns / 26 steps (+ 1 × 15-step subagent) · **9/9 exact cross-turn cache boundary hits** (`⌊prev_step_in / 64⌋ × 64`) · **93.6%** main session (88.3% overall) | [2026-12-13-preserved-thinking-cache-benchmark.md](docs/logs/2026-12-13-preserved-thinking-cache-benchmark.md) |
| **12-Task End-to-End Agent Eval** | **12/12 (100.0%)** · avg 4.58 steps · `305,176` prompt tokens · **93.4% Prefix Cache hit rate** · est. total cost **`$0.0164`** | [2026-12-15-agent-eval-12tasks.md](docs/logs/2026-12-15-agent-eval-12tasks.md) |
| **Compaction Recall Eval** | 3 scenarios / 16 deterministic probes · **15/16 (93.8%)** rule score (16/16 factual recall) · avg **62.0%** tokens freed · 83.4% probe-stage cache hit rate | [2026-12-15-compaction-recall-eval.md](docs/logs/2026-12-15-compaction-recall-eval.md) |
| **Golden Set 4-Mode Retrieval (40 Cases)** | 20 bilingual notes (`K=5`): `fts` 87.5% / MRR 0.8562 → `vector` & `hybrid+rerank` **100.0% / MRR 1.0000** (`hybrid` 100.0% / MRR 0.9875) | [2026-12-15-retrieval-golden-eval.md](docs/logs/2026-12-15-retrieval-golden-eval.md) |
| **LongMemEval-s 4-Mode Retrieval** | 20 queries / 150 sessions / 3,714 chunks (`K=5`): monotonic progression `fts` → `vector` → `hybrid` → `hybrid+rerank` (`Recall@5` **81.7% → 95.0%**, `MRR@5` **0.8000 → 0.9000**, `nDCG@5` **0.7683 → 0.9115**) | [2026-12-15-retrieval-longmemeval-eval.md](docs/logs/2026-12-15-retrieval-longmemeval-eval.md) |
| **FastAPI HTTP+SSE Gateway / Concurrency / MCP / Subagent / Cron** | Remote SSE gateway + Nginx HTTPS deployment, cross-process locking & conflict rejection, Stdio MCP + Gatekeeper approval, read-only subagent rollup, and Cron hot-reload all verified live | [docs/logs/](docs/logs/) |

---

## Development & Testing

```bash
# Run all 239 unit & invariant integration tests (MockModelAdapter, zero API cost)
uv run pytest -v

# Lint and static checks
uv run ruff check .
```

The test suite enforces core engineering invariants automatically:
- AST dependency boundary checks for `tools/` and L2 (`core/`, `session/`, `policy/`) (`test_layer_dependency_boundaries`)
- Byte-exact static prefix invariance, safe compaction boundaries, strict `tool_call`/`tool_result` pairing & cancellation recovery
- Read-before-write & staleness checks, URL scheme/redirect/size guards, Doom-Loop circuit breaking, and `AutoReviewer` escalation
- Multi-process session locks & `(session_id, sequence)` conflict detection, Stdio MCP lifecycle, FastAPI HTTP+SSE gateway & OpenAPI doc sync, Feishu card/text approval bridge, and 3-stage notes retrieval + offline metrics

---

## Current Scope & Limitations

- **Model Protocol**: Targets OpenAI-compatible APIs (OpenAI, DeepSeek, Qwen, Ollama, etc.), with optional `/v1/embeddings` and `/v1/rerank` (plus explicit `/reranks` suffix) adapters.
- **Execution Isolation**: Relies on application-layer guardrails (dangerous shell regex blocking, read-before-write & staleness checks, `web_fetch` scheme & `<untrusted_content>` guards, and tiered model/human approval) and **does not yet bundle path/credential denylists, automatic tool-output redaction, private-IP SSRF blocking, post-approval write re-checks, or an OS-level container / `sandbox-exec` sandbox** (tracked in [docs/todo.md](docs/todo.md)). Run untrusted scripts inside an isolated directory or container.
- **Further Reading**: Remote API reference is in [docs/api.md](docs/api.md) and [docs/openapi.json](docs/openapi.json); early design notes are in [docs/OIMate.md](docs/OIMate.md) and the active roadmap is in [docs/todo.md](docs/todo.md) (in Chinese).

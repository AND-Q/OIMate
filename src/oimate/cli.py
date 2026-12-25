"""OIMate 命令行入口，属于 L3 交互层"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import sys
import tempfile
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import asdict
from pathlib import Path

from rich.console import Console
from rich.markup import escape as escape_markup

from oimate.api import ApiRuntime, serve_api
from oimate.config import Config, load_config, resolve_oimate_home
from oimate.core.context import CHAT_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT
from oimate.core.cron import (
    JOBS_FILENAME,
    CronManageTool,
    CronRunner,
    CronStateStore,
    load_cron_jobs,
    remove_cron_job,
    set_cron_job_enabled,
)
from oimate.core.loop import AgentLoop
from oimate.core.notes_index import (
    NotesHybridIndex,
    NotesSearchTool,
    RetrievalMode,
    build_embedding_adapter,
    build_rerank_adapter,
    evaluate_notes_index,
    load_eval_cases,
)
from oimate.core.subagent import SubagentTool
from oimate.eval import (
    CompactionCaseResult,
    EvalRunResult,
    agent_report_to_dict,
    compaction_report_to_dict,
    compare_eval_files,
    replay_session_compaction,
    resolve_pricing,
    run_compaction_eval_suite,
    run_eval_suite,
    select_compaction_cases,
    select_eval_tasks,
    write_eval_json,
)
from oimate.im import (
    EXIT_CONFIG_ERROR,
    LAUNCHD_SUPERVISED_ENV,
    DaemonConfigError,
    FeishuChannel,
    build_service_plan,
    default_daemon_env_path,
    install_service,
    load_env_file,
    run_unified_daemon,
    service_status,
    uninstall_service,
)
from oimate.policy.gatekeeper import Gatekeeper
from oimate.policy.reviewer import AutoReviewer
from oimate.providers.openai_compat import OpenAICompatAdapter
from oimate.session.events import SessionStartEvent
from oimate.session.search import SessionSearchIndex, SessionSearchTool
from oimate.session.store import SessionStore, list_sessions
from oimate.tools.base import Tool, ToolRegistry
from oimate.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from oimate.tools.mcp import McpManager, McpServerSpec, parse_mcp_server_name
from oimate.tools.memory import MemoryTool
from oimate.tools.search import GlobTool, GrepTool
from oimate.tools.shell import ShellTool
from oimate.tools.skills import LoadSkillTool, SaveSkillTool
from oimate.tools.todo import TodoWriteTool
from oimate.tools.web import WebFetchTool, WebSearchTool
from oimate.ui.terminal import (
    TerminalUI,
    render_compaction_eval_report,
    render_cron_jobs,
    render_cron_run_result,
    render_cron_status,
    render_eval_comparison,
    render_eval_report,
    render_notes_eval_report,
    render_notes_index_status,
    render_notes_search_results,
    render_session_compaction_replay,
    render_session_trace,
    render_sessions_list,
)


def build_default_registry(config: Config | None = None) -> ToolRegistry:
    """注册内置基础工具，ToolRegistry 会自动按名称字典序排序"""
    search_tool = (
        WebSearchTool(
            provider=config.web_search.provider,
            base_url=config.web_search.base_url,
            api_key_env=config.web_search.api_key_env,
            timeout_s=config.web_search.timeout_s,
        )
        if config is not None
        else WebSearchTool()
    )
    memory_tool = MemoryTool(memory_dir=config.memory_dir if config is not None else None)
    skills_dir = config.skills_dir if config is not None else None
    sessions_dir = config.sessions_dir if config is not None else None
    effective_config = config or Config()
    return ToolRegistry(
        [
            CronManageTool(cron_dir=effective_config.cron_dir),
            ReadFileTool(),
            WriteFileTool(),
            EditFileTool(),
            GlobTool(),
            GrepTool(),
            memory_tool,
            LoadSkillTool(skills_dir=skills_dir),
            SaveSkillTool(skills_dir=skills_dir),
            NotesSearchTool(config=effective_config),
            SessionSearchTool(sessions_dir=sessions_dir),
            SubagentTool(config=effective_config),
            TodoWriteTool(),
            WebFetchTool(
                timeout_s=effective_config.web_fetch.timeout_s,
                allow_fake_ip=effective_config.web_fetch.allow_fake_ip,
            ),
            search_tool,
            ShellTool(),
        ]
    )


def build_session_setup(
    tool_names: list[str],
    config: Config | None = None,
    extra_tools: Sequence[Tool] | None = None,
) -> tuple[ToolRegistry, str]:
    """按会话的工具名列表组装工具集与系统提示词；列表为空表示 oimate chat 的纯对话会话"""
    available: dict[str, Tool] = {
        tool.name: tool for tool in build_default_registry(config).all_sorted()
    }
    for tool in extra_tools or ():
        # 内置工具名优先，防止外部 MCP 工具覆盖内置工具
        if tool.name not in available:
            available[tool.name] = tool
    missing = [name for name in tool_names if name not in available]
    if missing:
        raise ValueError(f"Session uses tools that are no longer available: {', '.join(missing)}")
    registry = ToolRegistry([available[name] for name in tool_names])
    system_prompt = DEFAULT_SYSTEM_PROMPT if tool_names else CHAT_SYSTEM_PROMPT
    return registry, system_prompt


def _build_mcp_specs(
    config: Config,
    workspace: Path,
    *,
    only_servers: set[str] | None = None,
) -> list[McpServerSpec]:
    """将配置中的 stdio MCP Server 转换为 L1 启动规格，按名称排序并跳过已禁用项"""
    specs: list[McpServerSpec] = []
    for name, srv in sorted(config.mcp_servers.items()):
        if only_servers is not None and name not in only_servers:
            continue
        if not srv.enabled:
            continue
        if srv.cwd and srv.cwd.strip():
            raw_cwd = Path(srv.cwd).expanduser()
            cwd = raw_cwd.resolve() if raw_cwd.is_absolute() else (workspace / raw_cwd).resolve()
        else:
            cwd = workspace
        specs.append(
            McpServerSpec(
                name=name,
                command=srv.command,
                args=tuple(srv.args),
                cwd=cwd,
                env_from=tuple(srv.env_from),
                env=dict(srv.env),
                startup_timeout_s=srv.startup_timeout_s,
                tool_timeout_s=srv.tool_timeout_s,
            )
        )
    return specs


def _diagnose_missing_tools(
    missing: Sequence[str],
    config: Config,
    mcp_manager: McpManager,
) -> list[str]:
    """为 resume 时缺失的每个工具生成明确原因，方便终端提示与排错"""
    details: list[str] = []
    for name in missing:
        server = parse_mcp_server_name(name)
        if server is None:
            details.append(f"{name}: built-in tool is no longer available")
        elif server not in config.mcp_servers:
            details.append(f"{name}: MCP server '{server}' is not configured in config.toml")
        elif not config.mcp_servers[server].enabled:
            details.append(f"{name}: MCP server '{server}' is disabled in config.toml")
        elif server in mcp_manager.failed_servers:
            details.append(f"{name}: {mcp_manager.failed_servers[server]}")
        else:
            details.append(f"{name}: tool is no longer exposed by MCP server '{server}'")
    return details


# 主命令与子命令都支持的通用参数，对应 argparse 里的属性名
_COMMON_FLAGS = ("model", "base_url", "api_key_env", "workspace")


def _add_common_flags(
    parser: argparse.ArgumentParser,
    *,
    top_level: bool = False,
    include_workspace: bool = True,
) -> None:
    """给解析器添加 --model、--base-url、--api-key-env 及可选 --workspace 通用参数

    主命令上的参数存到 top_ 前缀的属性里，用来发现写在子命令前面的情况
    """
    prefix = "top_" if top_level else ""
    parser.add_argument(
        "--model",
        dest=f"{prefix}model",
        metavar="MODEL",
        help="Override model name (e.g. deepseek-chat, gpt-4o-mini).",
    )
    parser.add_argument(
        "--base-url",
        dest=f"{prefix}base_url",
        metavar="BASE_URL",
        help="Override OpenAI-compatible API base URL.",
    )
    parser.add_argument(
        "--api-key-env",
        dest=f"{prefix}api_key_env",
        metavar="API_KEY_ENV",
        help="Environment variable name holding the API key (default: OPENAI_API_KEY).",
    )
    if include_workspace:
        parser.add_argument(
            "--workspace",
            dest=f"{prefix}workspace",
            metavar="WORKSPACE",
            type=Path,
            default=None,
            help="Workspace root directory (default: current working directory).",
        )


def build_parser() -> argparse.ArgumentParser:
    """构建 oimate 命令行参数解析器，支持 chat 与 resume 子命令"""
    parser = argparse.ArgumentParser(
        prog="oimate",
        description=(
            "OIMate — local-first Personal Agent. "
            "Run without a subcommand to start an agent session with tools."
        ),
    )
    _add_common_flags(parser, top_level=True)
    parser.add_argument(
        "--no-mcp",
        dest="top_no_mcp",
        action="store_true",
        default=False,
        help="Skip starting configured MCP servers for this new agent session.",
    )

    sub = parser.add_subparsers(dest="command")

    chat_p = sub.add_parser("chat", help="Start a conversation-only session (no tools).")
    _add_common_flags(chat_p)

    resume_p = sub.add_parser(
        "resume",
        help="Resume an existing session in its original mode (defaults to latest).",
    )
    resume_p.add_argument("session_id", nargs="?", help="Session ID to resume.")
    _add_common_flags(resume_p)

    sessions_p = sub.add_parser(
        "sessions",
        help="List saved sessions ordered by most recently active.",
    )
    sessions_p.add_argument(
        "--limit",
        type=int,
        default=20,
        metavar="N",
        help="Maximum number of sessions to show (default: 20, 0 for all).",
    )
    sessions_p.add_argument(
        "--reindex",
        action="store_true",
        default=False,
        help="Force rebuild the full-text search index (search_index.db) from sessions.db.",
    )
    sessions_p.add_argument(
        "--all",
        action="store_true",
        default=False,
        help="Include subagent sessions (hidden by default).",
    )

    trace_p = sub.add_parser(
        "trace",
        help="Replay a saved session timeline with tool durations, token usage, and cache rate.",
    )
    trace_p.add_argument(
        "session_id",
        nargs="?",
        help="Session ID to trace (defaults to latest active session).",
    )

    eval_p = sub.add_parser(
        "eval",
        help="Run deterministic agent/compaction benchmarks or compare saved eval JSON reports.",
    )
    _add_common_flags(eval_p, include_workspace=False)
    eval_p.add_argument(
        "--suite",
        choices=("agent", "compaction", "all"),
        default="agent",
        help="Benchmark suite to run: agent (default), compaction, or all.",
    )
    eval_p.add_argument(
        "--tasks",
        default=None,
        metavar="LIST",
        help="Comma-separated subset of tasks/cases to run (defaults to all in selected suite).",
    )
    eval_p.add_argument(
        "--runs",
        type=int,
        default=1,
        metavar="N",
        help="Number of repeated runs per task/case (default: 1).",
    )
    eval_p.add_argument(
        "--session-id",
        default=None,
        metavar="ID",
        help=(
            "With --suite compaction, replay compaction read-only against a real session in "
            "sessions.db without modifying the database."
        ),
    )
    eval_p.add_argument(
        "--json-out",
        type=Path,
        default=None,
        metavar="PATH",
        help="Write structured evaluation results to a JSON file for archiving or A/B comparison.",
    )
    eval_p.add_argument(
        "--compare",
        nargs=2,
        type=Path,
        default=None,
        metavar=("BASE_JSON", "CAND_JSON"),
        help="Compare two saved eval JSON reports offline (no API key required).",
    )
    eval_p.add_argument(
        "--input-price",
        type=float,
        default=None,
        metavar="USD",
        help="Override uncached input price in USD per 1M tokens.",
    )
    eval_p.add_argument(
        "--cache-read-price",
        type=float,
        default=None,
        metavar="USD",
        help="Override cached input price in USD per 1M tokens.",
    )
    eval_p.add_argument(
        "--output-price",
        type=float,
        default=None,
        metavar="USD",
        help="Override output price in USD per 1M tokens.",
    )
    eval_p.add_argument(
        "--keep-failed",
        action="store_true",
        help="Preserve workspace and session trace directories in temp storage for failed runs.",
    )

    cron_p = sub.add_parser(
        "cron",
        help="Manage and run scheduled jobs configured in ~/.oimate/cron/jobs.toml.",
    )
    cron_sub = cron_p.add_subparsers(dest="cron_action")

    cron_sub.add_parser("list", help="List configured scheduled jobs and their next run times.")

    cron_status_p = cron_sub.add_parser(
        "status",
        help="Show recent scheduled/manual cron run records and session IDs.",
    )
    cron_status_p.add_argument(
        "job_name",
        nargs="?",
        default=None,
        help="Optional job name to filter run history.",
    )
    cron_status_p.add_argument(
        "--limit",
        type=int,
        default=20,
        metavar="N",
        help="Maximum number of records to show (default: 20, 0 for all).",
    )

    cron_run_p = cron_sub.add_parser(
        "run",
        help="Trigger a configured cron job immediately (manual / external event trigger).",
    )
    cron_run_p.add_argument("job_name", help="Name of the job in jobs.toml to run now.")
    _add_common_flags(cron_run_p, include_workspace=False)

    cron_tick_p = cron_sub.add_parser(
        "tick",
        help="Check due jobs for the current local minute once, run them, and exit.",
    )
    _add_common_flags(cron_tick_p, include_workspace=False)

    cron_start_p = cron_sub.add_parser(
        "start",
        help="Start the foreground cron scheduler loop (reloads jobs.toml each minute).",
    )
    _add_common_flags(cron_start_p, include_workspace=False)

    cron_pause_p = cron_sub.add_parser("pause", help="Pause (disable) a configured cron job.")
    cron_pause_p.add_argument("job_name", help="Name of the job to pause.")

    cron_resume_p = cron_sub.add_parser("resume", help="Resume (enable) a paused cron job.")
    cron_resume_p.add_argument("job_name", help="Name of the job to resume.")

    cron_remove_p = cron_sub.add_parser("remove", help="Remove a configured cron job.")
    cron_remove_p.add_argument("job_name", help="Name of the job to remove.")

    serve_p = sub.add_parser(
        "serve",
        help="Run the unified background daemon (Feishu IM, HTTP+SSE API, and cron scheduler).",
    )
    _add_common_flags(serve_p)
    serve_p.add_argument(
        "--no-cron",
        action="store_true",
        default=False,
        help="Disable the embedded cron scheduler loop.",
    )
    serve_p.add_argument(
        "--no-im",
        action="store_true",
        default=False,
        help="Disable IM channels.",
    )
    serve_p.add_argument(
        "--no-api",
        action="store_true",
        default=False,
        help="Disable the HTTP+SSE remote API gateway.",
    )
    serve_p.add_argument(
        "--no-mcp",
        action="store_true",
        default=False,
        help="Skip starting configured MCP servers for IM sessions.",
    )
    serve_p.add_argument(
        "--env-file",
        type=Path,
        default=None,
        metavar="PATH",
        help="Optional KEY=VALUE env file (defaults to ~/.oimate/daemon.env if present).",
    )

    service_p = sub.add_parser(
        "service",
        help="Install, uninstall, or inspect OS auto-start service (launchd / systemd).",
    )
    service_sub = service_p.add_subparsers(dest="service_action")

    svc_install_p = service_sub.add_parser(
        "install",
        help="Register and start OIMate unified daemon as an OS auto-start service.",
    )
    svc_install_p.add_argument(
        "--workspace",
        type=Path,
        default=None,
        metavar="WORKSPACE",
        help="Optional workspace path passed to `oimate serve`.",
    )
    svc_install_p.add_argument(
        "--env-file",
        type=Path,
        default=None,
        metavar="PATH",
        help="Optional env file path passed to `oimate serve --env-file`.",
    )
    svc_install_p.add_argument(
        "--no-cron",
        action="store_true",
        default=False,
        help="Pass --no-cron to `oimate serve`.",
    )
    svc_install_p.add_argument(
        "--no-im",
        action="store_true",
        default=False,
        help="Pass --no-im to `oimate serve`.",
    )
    svc_install_p.add_argument(
        "--no-api",
        action="store_true",
        default=False,
        help="Pass --no-api to `oimate serve`.",
    )
    svc_install_p.add_argument(
        "--no-mcp",
        action="store_true",
        default=False,
        help="Pass --no-mcp to `oimate serve`.",
    )
    svc_install_p.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print the generated service file without installing it.",
    )

    service_sub.add_parser("uninstall", help="Stop and remove the installed OS auto-start service.")
    service_sub.add_parser("status", help="Show whether the OS auto-start service is active.")

    index_p = sub.add_parser(
        "index",
        help="Manage, search, and evaluate the local plain-text notes hybrid index.",
    )
    index_sub = index_p.add_subparsers(dest="index_action")
    index_sub.add_parser("status", help="Show notes index statistics and configured directories.")
    index_rebuild_p = index_sub.add_parser(
        "rebuild",
        help="Rebuild the notes index from scratch (re-scans all configured note_dirs).",
    )
    index_rebuild_p.add_argument(
        "--no-embed",
        action="store_true",
        default=False,
        help="Rebuild FTS5 index only and skip vector embedding even if enabled in config.",
    )
    index_search_p = index_sub.add_parser(
        "search",
        help="Search indexed notes directly from the terminal.",
    )
    index_search_p.add_argument("query", help="Search query text.")
    index_search_p.add_argument(
        "--limit",
        type=int,
        default=5,
        metavar="N",
        help="Maximum number of matching note files to return (default: 5, max: 10).",
    )
    index_search_p.add_argument(
        "--path",
        dest="path_prefix",
        default=None,
        metavar="PREFIX",
        help="Optional directory prefix or filename substring filter.",
    )
    index_search_p.add_argument(
        "--mode",
        choices=("auto", "fts", "vector", "hybrid", "hybrid+rerank"),
        default="auto",
        help="Retrieval mode override (default: auto based on config).",
    )
    index_eval_p = index_sub.add_parser(
        "eval",
        help="Evaluate retrieval metrics (Hit@K, Recall@K, MRR, nDCG@K) on a JSON/JSONL dataset.",
    )
    index_eval_p.add_argument(
        "dataset",
        type=Path,
        help=(
            "Path to JSON array or JSONL of "
            "{query, expected: [...], path_prefix?} evaluation cases."
        ),
    )
    index_eval_p.add_argument(
        "--k",
        type=int,
        default=5,
        metavar="K",
        help="Cutoff K for Hit@K / Recall@K / MRR@K / nDCG@K (default: 5, max: 10).",
    )
    index_eval_p.add_argument(
        "--modes",
        default=None,
        metavar="LIST",
        help="Comma-separated modes to compare (e.g. fts,vector,hybrid,hybrid+rerank).",
    )
    index_eval_p.add_argument(
        "--notes-dir",
        dest="notes_dirs",
        action="append",
        type=Path,
        default=None,
        metavar="DIR",
        help=(
            "Evaluate against specific note directory/directories in an isolated temporary index "
            "(repeatable; never modifies ~/.oimate/index/notes_index.db)."
        ),
    )
    index_eval_p.add_argument(
        "--json-out",
        type=Path,
        default=None,
        metavar="PATH",
        help="Write structured retrieval evaluation report JSON to this path.",
    )

    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行参数；带子命令时通用参数必须写在子命令后面，写在前面时报错退出"""
    parser = build_parser()
    args = parser.parse_args(argv)
    top_values = {name: getattr(args, f"top_{name}") for name in _COMMON_FLAGS}
    if args.command is None:
        # 不带子命令时，主命令上的参数就是最终取值
        for name, value in top_values.items():
            setattr(args, name, value)
        args.no_mcp = args.top_no_mcp
    elif any(value is not None for value in top_values.values()):
        parser.error(
            f"options must come after the subcommand, e.g. 'oimate {args.command} --model ...'"
        )
    elif args.top_no_mcp:
        parser.error(
            "--no-mcp must be used with `oimate` or after `oimate serve` / `oimate service install`"
        )
    if args.command == "sessions" and args.limit < 0:
        parser.error("--limit must be >= 0")
    if args.command == "cron":
        if not args.cron_action:
            parser.error(
                "cron requires an action: list, status, run, tick, start, pause, resume, or remove"
            )
        if args.cron_action == "status" and args.limit < 0:
            parser.error("--limit must be >= 0")
    if args.command == "service" and not args.service_action:
        parser.error("service requires an action: install, uninstall, or status")
    if args.command == "index":
        if not args.index_action:
            parser.error("index requires an action: status, rebuild, search, or eval")
        if args.index_action == "search" and args.limit < 1:
            parser.error("--limit must be >= 1")
        if args.index_action == "eval" and args.k < 1:
            parser.error("--k must be >= 1")
    if args.command == "eval":
        if args.runs < 1:
            parser.error("--runs must be >= 1")
        for flag, val in (
            ("--input-price", args.input_price),
            ("--cache-read-price", args.cache_read_price),
            ("--output-price", args.output_price),
        ):
            if val is not None and val < 0:
                parser.error(f"{flag} must be >= 0")
        if args.session_id is not None and args.suite != "compaction":
            parser.error("--session-id requires --suite compaction")
        if args.tasks is not None:
            names = [part.strip() for part in args.tasks.split(",") if part.strip()]
            try:
                if args.suite == "compaction":
                    select_compaction_cases(names)
                elif args.suite == "agent":
                    select_eval_tasks(names)
                else:
                    parser.error("--tasks cannot be combined with --suite all")
            except ValueError as exc:
                parser.error(str(exc))
    return args


def _build_loop(
    config: Config,
    store: SessionStore,
    workspace: Path,
    ui: TerminalUI,
    tool_names: list[str],
    *,
    extra_tools: Sequence[Tool] | None = None,
) -> AgentLoop:
    """创建模型适配器、工具注册表与 Gatekeeper，组装成 AgentLoop；找不到 API Key 时报错"""
    api_key = config.resolve_api_key()
    provider = OpenAICompatAdapter(
        api_key=api_key,
        model=config.model,
        base_url=config.base_url,
        temperature=config.temperature,
    )
    registry, system_prompt = build_session_setup(
        tool_names,
        config=config,
        extra_tools=extra_tools,
    )
    reviewer = AutoReviewer(provider.with_temperature(0.0))
    gatekeeper = Gatekeeper(config.policy, approval_callback=ui.approve, reviewer=reviewer)
    return AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=gatekeeper,
        workspace=workspace,
        config=config,
        system_prompt=system_prompt,
    )


def _build_cron_runner(config: Config) -> CronRunner:
    """组装 L2 CronRunner，注入真实模型适配器、内置工具与按需启动的 MCP 管理器"""

    def _make_provider(job_cfg: Config) -> OpenAICompatAdapter:
        api_key = job_cfg.resolve_api_key()
        return OpenAICompatAdapter(
            api_key=api_key,
            model=job_cfg.model,
            base_url=job_cfg.base_url,
            temperature=job_cfg.temperature,
        )

    @contextlib.asynccontextmanager
    async def _open_mcp_tools(job_cfg: Config, workspace: Path) -> AsyncIterator[list[Tool]]:
        manager = McpManager(_build_mcp_specs(job_cfg, workspace))
        try:
            yield await manager.start_all()
        finally:
            await manager.close_all()

    return CronRunner(
        config=config,
        provider_factory=_make_provider,
        registry_factory=build_default_registry,
        mcp_tools_factory=_open_mcp_tools,
    )


async def _run_cron_command(args: argparse.Namespace, console: Console) -> int:
    """执行 oimate cron {list,status,run,tick,start} 子命令"""
    action = args.cron_action
    if action == "list":
        cron_dir = resolve_oimate_home() / "cron"
        jobs = load_cron_jobs(cron_dir)
        latest = CronStateStore(cron_dir).latest_run_by_job()
        render_cron_jobs(
            console,
            jobs,
            latest,
            jobs_path=cron_dir / JOBS_FILENAME,
        )
        return 0

    if action == "status":
        cron_dir = resolve_oimate_home() / "cron"
        all_runs = CronStateStore(cron_dir).list_runs(job_name=args.job_name, limit=0)
        render_cron_status(
            console,
            all_runs,
            job_name=args.job_name,
            limit=args.limit,
        )
        return 0

    if action == "pause":
        cron_dir = resolve_oimate_home() / "cron"
        job = set_cron_job_enabled(cron_dir, args.job_name, enabled=False)
        console.print(f"[yellow]Paused[/yellow] cron job '[cyan]{escape_markup(job.name)}[/cyan]'.")
        return 0

    if action == "resume":
        cron_dir = resolve_oimate_home() / "cron"
        job = set_cron_job_enabled(cron_dir, args.job_name, enabled=True)
        console.print(f"[green]Resumed[/green] cron job '[cyan]{escape_markup(job.name)}[/cyan]'.")
        return 0

    if action == "remove":
        cron_dir = resolve_oimate_home() / "cron"
        job = remove_cron_job(cron_dir, args.job_name)
        console.print(f"[red]Removed[/red] cron job '[cyan]{escape_markup(job.name)}[/cyan]'.")
        return 0

    config = load_config(
        model_override=args.model,
        base_url_override=args.base_url,
        api_key_env_override=args.api_key_env,
    )
    runner = _build_cron_runner(config)

    if action == "run":
        console.print(f"[dim]Running cron job '{escape_markup(args.job_name)}'…[/dim]")
        record = await runner.run_job_by_name(args.job_name)
        render_cron_run_result(console, record)
        return 0 if record.status == "ok" else 1

    if action == "tick":
        records = await runner.tick(
            on_start=lambda job, slot: console.print(
                f"[dim][{escape_markup(slot)}] Triggered job '{escape_markup(job.name)}'…[/dim]"
            ),
            on_finish=lambda rec: render_cron_run_result(console, rec),
        )
        if not records:
            console.print("[dim]No scheduled jobs due for this minute.[/dim]")
            return 0
        has_failure = any(rec.status in ("error", "timeout") for rec in records)
        return 1 if has_failure else 0

    if action == "start":
        # 启动常驻守护进程前提前校验 API Key，避免等到任务触发才发现环境变量缺失
        config.resolve_api_key()
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        installed_signals: list[signal.Signals] = []
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
                installed_signals.append(sig)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            await runner.serve(
                on_log=lambda msg: console.print(escape_markup(msg)),
                stop_event=stop_event,
            )
        finally:
            for sig in installed_signals:
                with contextlib.suppress(NotImplementedError, RuntimeError):
                    loop.remove_signal_handler(sig)
        return 0

    raise ValueError(f"Unsupported cron action: {action}")


async def _run_serve_command(args: argparse.Namespace, console: Console) -> int:
    """运行统一常驻后台服务：单进程并发承载飞书长连接 IM 网关与 Cron 定时调度"""
    oimate_home = resolve_oimate_home()
    if args.env_file is not None:
        env_path = args.env_file.expanduser().resolve()
        if not env_path.is_file():
            raise DaemonConfigError(f"Env file not found: {env_path}")
        load_env_file(
            env_path,
            on_warn=lambda m: console.print(f"[yellow]{escape_markup(m)}[/yellow]"),
        )
    else:
        default_env = default_daemon_env_path(oimate_home)
        load_env_file(
            default_env,
            on_warn=lambda m: console.print(f"[yellow]{escape_markup(m)}[/yellow]"),
        )

    try:
        config = load_config(
            model_override=args.model,
            base_url_override=args.base_url,
            api_key_env_override=args.api_key_env,
        )
    except (RuntimeError, ValueError) as exc:
        raise DaemonConfigError(str(exc)) from exc

    enable_im = (not args.no_im) and config.im.feishu.enabled
    enable_api = (not args.no_api) and config.api.enabled
    enable_cron = (not args.no_cron) and config.daemon.enable_cron
    use_mcp = (not args.no_mcp) and config.daemon.use_mcp
    workspace = (
        args.workspace.expanduser().resolve()
        if args.workspace is not None
        else config.daemon.resolved_workspace()
    )

    if not args.no_im and not config.im.feishu.enabled and not enable_api:
        console.print(
            "[dim]Note: [im.feishu].enabled and [api].enabled are false; starting cron scheduler "
            "only. Enable [im.feishu] or [api] in config.toml if needed.[/dim]"
        )

    def _make_provider(job_cfg: Config) -> OpenAICompatAdapter:
        api_key = job_cfg.resolve_api_key()
        return OpenAICompatAdapter(
            api_key=api_key,
            model=job_cfg.model,
            base_url=job_cfg.base_url,
            temperature=job_cfg.temperature,
        )

    def _make_channel(cfg: Config) -> FeishuChannel:
        return FeishuChannel(
            app_id=cfg.im.feishu.resolve_app_id(),
            app_secret=cfg.im.feishu.resolve_app_secret(),
            domain=cfg.im.feishu.domain,
            on_log=lambda msg: console.print(escape_markup(msg)),
        )

    @contextlib.asynccontextmanager
    async def _open_cron_mcp_tools(job_cfg: Config, job_ws: Path) -> AsyncIterator[list[Tool]]:
        manager = McpManager(_build_mcp_specs(job_cfg, job_ws))
        try:
            yield await manager.start_all()
        finally:
            await manager.close_all()

    @contextlib.asynccontextmanager
    async def _open_gateway_mcp(
        gw_cfg: Config,
        gw_ws: Path,
    ) -> AsyncIterator[tuple[list[Tool], dict[str, int]]]:
        manager = McpManager(_build_mcp_specs(gw_cfg, gw_ws))
        try:
            tools = await manager.start_all()
            for warn in manager.warnings:
                console.print(f"[yellow]MCP warning:[/yellow] {escape_markup(warn)}")
            yield tools, dict(manager.connected_servers)
        finally:
            await manager.close_all()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
            installed_signals.append(sig)
        except (NotImplementedError, RuntimeError):
            pass

    async def _run_api_server(
        api_cfg: Config,
        api_ws: Path,
        api_token: str,
        api_mcp_tools: Sequence[Tool],
        api_stopper: asyncio.Event,
        api_log: Callable[[str], None],
    ) -> None:
        runtime = ApiRuntime(
            config=api_cfg,
            workspace=api_ws,
            bearer_token=api_token,
            provider_factory=_make_provider,
            registry_factory=build_default_registry,
            mcp_tools=api_mcp_tools,
            on_log=api_log,
        )
        await serve_api(runtime, stop_event=api_stopper, on_log=api_log)

    try:
        await run_unified_daemon(
            config=config,
            workspace=workspace,
            enable_im=enable_im,
            enable_api=enable_api,
            enable_cron=enable_cron,
            use_mcp=use_mcp,
            channel_factory=_make_channel if enable_im else None,
            api_server_factory=_run_api_server if enable_api else None,
            provider_factory=_make_provider,
            registry_factory=build_default_registry,
            cron_mcp_tools_factory=_open_cron_mcp_tools,
            gateway_mcp_factory=_open_gateway_mcp,
            on_log=lambda msg: console.print(escape_markup(msg)),
            stop_event=stop_event,
        )
    finally:
        for sig in installed_signals:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)
    return 0


def _run_service_command(args: argparse.Namespace, console: Console) -> int:
    """执行 oimate service {install,uninstall,status} 系统开机自启托管子命令"""
    oimate_home = resolve_oimate_home()
    logs_dir = oimate_home / "logs"
    action = args.service_action

    if action == "install":
        plan = build_service_plan(
            oimate_home=oimate_home,
            logs_dir=logs_dir,
            workspace=args.workspace,
            env_file=args.env_file,
            no_cron=args.no_cron,
            no_im=args.no_im,
            no_api=args.no_api,
            no_mcp=args.no_mcp,
        )
        lines = install_service(plan, logs_dir=logs_dir, dry_run=args.dry_run)
        for line in lines:
            console.print(escape_markup(line))
        env_hint_path = (
            args.env_file.expanduser().resolve()
            if args.env_file
            else default_daemon_env_path(oimate_home)
        )
        if not args.dry_run and not env_hint_path.is_file():
            console.print(
                f"[yellow]Reminder:[/yellow] create {escape_markup(str(env_hint_path))} "
                "(chmod 600) with your API key and FEISHU_APP_SECRET if not set globally."
            )
        return 0

    plan = build_service_plan(oimate_home=oimate_home, logs_dir=logs_dir)
    if action == "uninstall":
        for line in uninstall_service(plan):
            console.print(escape_markup(line))
        return 0

    if action == "status":
        active, detail = service_status(plan)
        style = "green" if active else "yellow"
        console.print(f"[{style}]{escape_markup(detail)}[/{style}]")
        return 0 if active else 1

    raise ValueError(f"Unsupported service action: {action}")


async def _run_index_command(args: argparse.Namespace, console: Console) -> int:
    """执行 oimate index {status,rebuild,search,eval} 笔记索引运维与评测命令"""
    config = load_config()
    index = NotesHybridIndex(config)
    action = args.index_action

    if action == "status":
        render_notes_index_status(console, index.status())
        return 0

    if action == "rebuild":
        embedder = None if args.no_embed else build_embedding_adapter(config)
        stats = await index.rebuild(embedder=embedder)
        vec_note = (
            f", {stats.embedded_total} vector(s)"
            if embedder is not None
            else " (FTS5 only)"
        )
        console.print(
            f"Rebuilt notes index: {stats.total_files} file(s), "
            f"{stats.total_chunks} chunk(s){vec_note} ({stats.duration_ms} ms)."
        )
        return 0

    if action == "search":
        mode: RetrievalMode = args.mode
        embedder = None if mode == "fts" else build_embedding_adapter(config)
        reranker = (
            build_rerank_adapter(config)
            if mode in ("auto", "hybrid+rerank")
            else None
        )
        response = await index.search(
            args.query,
            limit=args.limit,
            path_prefix=args.path_prefix,
            mode=mode,
            embedder=embedder,
            reranker=reranker,
        )
        render_notes_search_results(console, response, args.query)
        return 0

    if action == "eval":
        cases = load_eval_cases(args.dataset)
        embedder = build_embedding_adapter(config)
        reranker = build_rerank_adapter(config)
        if args.modes is not None:
            valid_modes = {"auto", "fts", "vector", "hybrid", "hybrid+rerank"}
            modes: list[RetrievalMode] = []
            for part in args.modes.split(","):
                cleaned = part.strip()
                if not cleaned:
                    continue
                if cleaned not in valid_modes:
                    raise ValueError(f"Unsupported evaluation mode: {cleaned!r}")
                modes.append(cleaned)  # type: ignore[arg-type]
            if not modes:
                raise ValueError("--modes must specify at least one mode.")
        else:
            modes = ["fts"]
            if embedder is not None:
                modes.extend(["vector", "hybrid"])
                if reranker is not None:
                    modes.append("hybrid+rerank")

        override_dirs: list[Path] = []
        if args.notes_dirs:
            for raw_dir in args.notes_dirs:
                resolved = raw_dir.expanduser().resolve()
                if not resolved.is_dir():
                    raise ValueError(f"--notes-dir does not exist or is not a directory: {raw_dir}")
                override_dirs.append(resolved)

        if override_dirs:
            with tempfile.TemporaryDirectory(prefix="oimate-index-eval-") as tmp_home:
                isolated_retrieval = config.retrieval.model_copy(
                    update={
                        "note_dirs": [str(p) for p in override_dirs],
                        "include_default_notes_dir": False,
                    }
                )
                isolated_cfg = config.model_copy(
                    update={
                        "oimate_home": Path(tmp_home),
                        "retrieval": isolated_retrieval,
                    }
                )
                eval_index = NotesHybridIndex(isolated_cfg)
                summaries = await evaluate_notes_index(
                    eval_index,
                    cases,
                    modes=modes,
                    k=args.k,
                    embedder=embedder,
                    reranker=reranker,
                )
                effective_dirs = [str(p) for p in override_dirs]
        else:
            summaries = await evaluate_notes_index(
                index,
                cases,
                modes=modes,
                k=args.k,
                embedder=embedder,
                reranker=reranker,
            )
            effective_dirs = [
                str(p) for p in config.retrieval.resolved_note_dirs(config.oimate_home)
            ]

        render_notes_eval_report(console, summaries)
        if args.json_out is not None:
            payload = {
                "kind": "retrieval_eval",
                "dataset": str(args.dataset),
                "k": args.k,
                "cases": len(cases),
                "notes_dirs": effective_dirs,
                "modes": list(modes),
                "retrieval_config": {
                    "fts_weight": config.retrieval.fts_weight,
                    "vector_weight": config.retrieval.vector_weight,
                    "rrf_k": config.retrieval.rrf_k,
                    "embedding_model": (
                        config.retrieval.embedding.model
                        if config.retrieval.embedding.enabled
                        else None
                    ),
                    "rerank_model": (
                        config.retrieval.rerank.model
                        if config.retrieval.rerank.enabled
                        else None
                    ),
                },
                "summaries": [asdict(s) for s in summaries],
            }
            out_path = write_eval_json(args.json_out, payload)
            console.print(f"[dim]Saved retrieval eval JSON to {out_path}[/dim]")
        return 0

    raise ValueError(f"Unsupported index action: {action}")


async def _run_async(args: argparse.Namespace) -> int:
    """按子命令新建、恢复或列举会话，返回进程退出码"""
    console = Console()
    if args.command == "sessions":
        sessions_dir = resolve_oimate_home() / "sessions"
        if args.reindex:
            stats = SessionSearchIndex(sessions_dir).rebuild()
            console.print(
                f"Rebuilt search index: {stats.sessions_indexed} session(s), "
                f"{stats.messages_indexed} message(s) ({stats.duration_ms} ms)."
            )
            return 0
        render_sessions_list(
            console,
            list_sessions(sessions_dir, include_subagents=args.all),
            limit=args.limit,
            show_kind=args.all,
        )
        return 0

    if args.command == "trace":
        sessions_dir = resolve_oimate_home() / "sessions"
        trace_session_id: str | None = args.session_id
        if not trace_session_id:
            recent = list_sessions(sessions_dir)
            if not recent:
                console.print("[red]No existing sessions found to trace.[/red]")
                return 1
            trace_session_id = recent[0].session_id
        store = SessionStore.open(sessions_dir, trace_session_id)
        render_session_trace(console, store.events)
        return 0

    if args.command == "eval":
        if args.compare is not None:
            base_path, cand_path = args.compare
            comparison = compare_eval_files(base_path, cand_path)
            render_eval_comparison(console, comparison)
            return 0

        config = load_config(
            model_override=args.model,
            base_url_override=args.base_url,
            api_key_env_override=args.api_key_env,
        )
        api_key = config.resolve_api_key()
        selected_names = (
            [part.strip() for part in args.tasks.split(",") if part.strip()]
            if args.tasks is not None
            else None
        )
        pricing = resolve_pricing(
            config.model,
            input_price=args.input_price,
            cache_read_price=args.cache_read_price,
            output_price=args.output_price,
        )

        def _make_provider() -> OpenAICompatAdapter:
            return OpenAICompatAdapter(
                api_key=api_key,
                model=config.model,
                base_url=config.base_url,
                temperature=config.temperature,
            )

        # 模式 1：针对本机真实会话做纯只读模拟压缩回放
        if args.session_id is not None:
            replay = await replay_session_compaction(
                sessions_dir=config.sessions_dir,
                session_id=args.session_id,
                config=config,
                provider=_make_provider(),
                pricing=pricing,
            )
            render_session_compaction_replay(console, replay)
            if args.json_out is not None:
                out_path = write_eval_json(
                    args.json_out,
                    {
                        "kind": "session_compaction_replay",
                        "session_id": replay.session_id,
                        "model": replay.model,
                        "total_events": replay.total_events,
                        "compacted_turns": replay.compacted_turns,
                        "tokens_before": replay.tokens_before,
                        "tokens_after": replay.tokens_after,
                        "compression_ratio": round(replay.compression_ratio, 6),
                        "active_todos_count": replay.active_todos_count,
                        "summary_text": replay.summary_text,
                        "error": replay.error,
                        "duration_s": round(replay.duration_s, 4),
                        "cost_usd": (
                            round(replay.cost_usd, 6) if replay.cost_usd is not None else None
                        ),
                    },
                )
                console.print(f"[dim]Saved replay JSON to {out_path}[/dim]")
            return 0 if replay.error is None else 1

        # 模式 2：端到端 Agent 套件 / 压缩召回套件 / 两者串联
        agent_report = None
        compaction_report = None

        if args.suite in ("agent", "all"):
            agent_task_filter = selected_names if args.suite == "agent" else None
            tasks = select_eval_tasks(agent_task_filter)

            def _on_progress(done: int, total: int, result: EvalRunResult) -> None:
                status = "[green]PASS[/green]" if result.passed else "[red]FAIL[/red]"
                detail = "" if result.passed else f" — {escape_markup(result.reason)}"
                idx_label = escape_markup(f"[{done}/{total}]")
                console.print(
                    f"[dim]{idx_label}[/dim] {escape_markup(result.task_name)} "
                    f"(run {result.run_index}/{args.runs}) ... "
                    f"{status} [dim]({result.steps} steps, {result.duration_s:.1f}s)[/dim]{detail}"
                )

            agent_report = await run_eval_suite(
                tasks=tasks,
                runs=args.runs,
                base_config=config,
                provider_factory=_make_provider,
                registry_factory=build_default_registry,
                pricing=pricing,
                keep_failed=args.keep_failed,
                on_run_complete=_on_progress,
            )
            render_eval_report(console, agent_report)

        if args.suite in ("compaction", "all"):
            comp_filter = selected_names if args.suite == "compaction" else None
            comp_cases = select_compaction_cases(comp_filter)

            def _on_comp_progress(done: int, total: int, result: CompactionCaseResult) -> None:
                status = "[green]PASS[/green]" if result.passed else "[red]FAIL[/red]"
                idx_label = escape_markup(f"[{done}/{total}]")
                console.print(
                    f"[dim]{idx_label}[/dim] {escape_markup(result.case_name)} "
                    f"(run {result.run_index}/{args.runs}) ... "
                    f"{status} [dim](freed {result.compression_ratio * 100:.1f}%, "
                    f"recall {result.probes_passed}/{result.probes_total}, "
                    f"{result.duration_s:.1f}s)[/dim]"
                )

            compaction_report = await run_compaction_eval_suite(
                cases=comp_cases,
                runs=args.runs,
                model=config.model,
                provider_factory=_make_provider,
                pricing=pricing,
                on_case_complete=_on_comp_progress,
            )
            render_compaction_eval_report(console, compaction_report)

        if args.json_out is not None:
            if agent_report is not None and compaction_report is not None:
                payload = {
                    "kind": "combined_eval",
                    "model": config.model,
                    "agent": agent_report_to_dict(agent_report),
                    "compaction": compaction_report_to_dict(compaction_report),
                }
            elif agent_report is not None:
                payload = agent_report_to_dict(agent_report)
            else:
                assert compaction_report is not None
                payload = compaction_report_to_dict(compaction_report)
            out_path = write_eval_json(args.json_out, payload)
            console.print(f"[dim]Saved eval JSON to {out_path}[/dim]")

        all_ok = (agent_report is None or agent_report.all_passed) and (
            compaction_report is None or compaction_report.all_passed
        )
        return 0 if all_ok else 1

    if args.command == "cron":
        return await _run_cron_command(args, console)

    if args.command == "serve":
        return await _run_serve_command(args, console)

    if args.command == "service":
        return _run_service_command(args, console)

    if args.command == "index":
        return await _run_index_command(args, console)

    ui = TerminalUI(console=console)
    config = load_config(
        model_override=args.model,
        base_url_override=args.base_url,
        api_key_env_override=args.api_key_env,
    )

    if args.command == "resume":
        session_id: str | None = args.session_id
        if not session_id:
            recent = [
                s for s in list_sessions(config.sessions_dir) if s.session_kind == "interactive"
            ]
            if not recent:
                console.print(
                    "[red]No existing interactive sessions found to resume. "
                    "Use 'oimate sessions' and 'oimate resume <session_id>' "
                    "to resume a scheduled session.[/red]"
                )
                return 1
            session_id = recent[0].session_id
        # 先拿同会话独占写锁再读库与启动 MCP，避免会话已被占用时白启动子进程
        with SessionStore.open(
            config.sessions_dir,
            session_id,
            lock=True,
            lock_owner="cli",
        ) as store:
            start_ev = store.events[0]
            assert isinstance(start_ev, SessionStartEvent)
            workspace = (
                args.workspace.expanduser().resolve()
                if args.workspace is not None
                else Path(start_ev.workspace)
            )
            # 仅按历史会话用到的 MCP Server 按需启动，纯对话或无 MCP 的老会话零启动开销
            needed_servers = {
                srv
                for name in start_ev.tool_names
                if (srv := parse_mcp_server_name(name)) is not None
            }
            mcp_manager = McpManager(
                _build_mcp_specs(config, workspace, only_servers=needed_servers)
                if needed_servers
                else []
            )
            try:
                mcp_tools = await mcp_manager.start_all()
                builtin_names = set(build_default_registry(config).names())
                available_names = builtin_names | {tool.name for tool in mcp_tools}
                missing = [name for name in start_ev.tool_names if name not in available_names]
                resume_warnings = list(mcp_manager.warnings)
                target_tool_names = list(start_ev.tool_names)

                if missing:
                    details = _diagnose_missing_tools(missing, config, mcp_manager)
                    confirm_fn = getattr(ui, "confirm_resume_without_missing_tools", None)
                    allow_continue = (
                        await confirm_fn(details) if callable(confirm_fn) else False
                    )
                    if not allow_continue:
                        console.print(
                            "[red]Resume aborted because required tools are unavailable.[/red]"
                        )
                        return 1
                    target_tool_names = [
                        name for name in start_ev.tool_names if name in available_names
                    ]
                    resume_warnings.append(
                        f"Resuming without {len(missing)} missing tool(s) "
                        "(prefix cache will reset)."
                    )

                active_mcp_counts: dict[str, int] = {}
                for srv in mcp_manager.connected_servers:
                    active_mcp_counts[srv] = 0
                for name in target_tool_names:
                    srv = parse_mcp_server_name(name)
                    if srv is not None:
                        active_mcp_counts[srv] = active_mcp_counts.get(srv, 0) + 1
                set_mcp_status = getattr(ui, "set_mcp_status", None)
                if callable(set_mcp_status):
                    set_mcp_status(active_mcp_counts, resume_warnings)

                # 按会话创建时记录（或确认降级后）的工具集恢复，纯对话会话恢复后仍然不带工具
                loop = _build_loop(
                    config,
                    store,
                    workspace,
                    ui,
                    target_tool_names,
                    extra_tools=mcp_tools,
                )
                await ui.run(loop, resumed=True)
                return 0
            finally:
                await mcp_manager.close_all()

    workspace = (
        args.workspace.expanduser().resolve() if args.workspace is not None else Path.cwd()
    )
    # oimate chat 只对话、不带工具；不带子命令的 oimate 带全套内置工具与启用的 MCP 工具
    if args.command == "chat":
        with SessionStore.create(config.sessions_dir, lock=True, lock_owner="cli") as store:
            loop = _build_loop(config, store, workspace, ui, [])
            await ui.run(loop, resumed=False)
        return 0

    mcp_manager = McpManager(
        [] if args.no_mcp else _build_mcp_specs(config, workspace)
    )
    try:
        mcp_tools = await mcp_manager.start_all()
        builtin_names = build_default_registry(config).names()
        builtin_set = set(builtin_names)
        extra_unique = [tool for tool in mcp_tools if tool.name not in builtin_set]
        tool_names = sorted([*builtin_names, *(tool.name for tool in extra_unique)])
        set_mcp_status = getattr(ui, "set_mcp_status", None)
        if callable(set_mcp_status):
            set_mcp_status(mcp_manager.connected_servers, mcp_manager.warnings)
        with SessionStore.create(config.sessions_dir, lock=True, lock_owner="cli") as store:
            loop = _build_loop(
                config,
                store,
                workspace,
                ui,
                tool_names,
                extra_tools=extra_unique,
            )
            await ui.run(loop, resumed=False)
        return 0
    finally:
        await mcp_manager.close_all()


def main(argv: list[str] | None = None) -> None:
    """CLI 主入口，负责解析参数并启动异步对话循环"""
    args = parse_args(argv)
    try:
        exit_code = asyncio.run(_run_async(args))
    except DaemonConfigError as exc:
        Console(stderr=True).print(f"[bold red]Configuration Error:[/bold red] {exc}")
        # macOS launchd 的 KeepAlive(SuccessfulExit=false) 仅在退出码为 0 时停止重启
        if os.environ.get(LAUNCHD_SUPERVISED_ENV) == "1":
            sys.exit(0)
        sys.exit(EXIT_CONFIG_ERROR)
    except (RuntimeError, FileNotFoundError, ValueError) as exc:
        Console(stderr=True).print(f"[bold red]Error:[/bold red] {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()

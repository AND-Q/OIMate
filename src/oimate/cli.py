"""OIMate 命令行入口，属于 L3 交互层"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from rich.console import Console
from rich.markup import escape as escape_markup

from oimate.config import Config, load_config, resolve_oimate_home
from oimate.core.context import CHAT_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT
from oimate.core.loop import AgentLoop
from oimate.core.subagent import SubagentTool
from oimate.eval import (
    EvalRunResult,
    resolve_pricing,
    run_eval_suite,
    select_eval_tasks,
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
    render_eval_report,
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
            ReadFileTool(),
            WriteFileTool(),
            EditFileTool(),
            GlobTool(),
            GrepTool(),
            memory_tool,
            LoadSkillTool(skills_dir=skills_dir),
            SaveSkillTool(skills_dir=skills_dir),
            SessionSearchTool(sessions_dir=sessions_dir),
            SubagentTool(config=effective_config),
            TodoWriteTool(),
            WebFetchTool(),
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
        help="Run deterministic benchmark tasks in isolated temporary workspaces.",
    )
    _add_common_flags(eval_p, include_workspace=False)
    eval_p.add_argument(
        "--tasks",
        default=None,
        metavar="LIST",
        help="Comma-separated subset of tasks to run (defaults to all 5 built-in tasks).",
    )
    eval_p.add_argument(
        "--runs",
        type=int,
        default=1,
        metavar="N",
        help="Number of repeated runs per task (default: 1).",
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
    elif any(value is not None for value in top_values.values()):
        parser.error(
            f"options must come after the subcommand, e.g. 'oimate {args.command} --model ...'"
        )
    elif args.no_mcp:
        parser.error("--no-mcp can only be used when starting a new agent session (`oimate`)")
    if args.command == "sessions" and args.limit < 0:
        parser.error("--limit must be >= 0")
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
        if args.tasks is not None:
            names = [part.strip() for part in args.tasks.split(",") if part.strip()]
            try:
                select_eval_tasks(names)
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
        config = load_config(
            model_override=args.model,
            base_url_override=args.base_url,
            api_key_env_override=args.api_key_env,
        )
        api_key = config.resolve_api_key()
        task_names = (
            [part.strip() for part in args.tasks.split(",") if part.strip()]
            if args.tasks is not None
            else None
        )
        tasks = select_eval_tasks(task_names)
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

        def _on_progress(done: int, total: int, result: EvalRunResult) -> None:
            status = "[green]PASS[/green]" if result.passed else "[red]FAIL[/red]"
            detail = "" if result.passed else f" — {escape_markup(result.reason)}"
            idx_label = escape_markup(f"[{done}/{total}]")
            console.print(
                f"[dim]{idx_label}[/dim] {escape_markup(result.task_name)} "
                f"(run {result.run_index}/{args.runs}) ... "
                f"{status} [dim]({result.steps} steps, {result.duration_s:.1f}s)[/dim]{detail}"
            )

        report = await run_eval_suite(
            tasks=tasks,
            runs=args.runs,
            base_config=config,
            provider_factory=_make_provider,
            registry_factory=build_default_registry,
            pricing=pricing,
            keep_failed=args.keep_failed,
            on_run_complete=_on_progress,
        )
        render_eval_report(console, report)
        return 0 if report.all_passed else 1

    ui = TerminalUI(console=console)
    config = load_config(
        model_override=args.model,
        base_url_override=args.base_url,
        api_key_env_override=args.api_key_env,
    )

    if args.command == "resume":
        session_id: str | None = args.session_id
        if not session_id:
            recent = list_sessions(config.sessions_dir)
            if not recent:
                console.print("[red]No existing sessions found to resume.[/red]")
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
    except (RuntimeError, FileNotFoundError, ValueError) as exc:
        Console(stderr=True).print(f"[bold red]Error:[/bold red] {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()

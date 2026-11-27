"""OIMate 命令行入口，属于 L3 交互层"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from rich.console import Console

from oimate.config import Config, load_config
from oimate.core.loop import AgentLoop
from oimate.policy.gatekeeper import Gatekeeper
from oimate.providers.openai_compat import OpenAICompatAdapter
from oimate.session.events import SessionStartEvent
from oimate.session.store import SessionStore, list_sessions
from oimate.tools.base import ToolRegistry
from oimate.tools.filesystem import ReadFileTool
from oimate.tools.shell import ShellTool
from oimate.ui.terminal import TerminalUI


def build_default_registry() -> ToolRegistry:
    """注册 M1 版本的内置基础工具，ToolRegistry 会自动按名称排序"""
    return ToolRegistry([ReadFileTool(), ShellTool()])


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    """给解析器添加 --model、--base-url、--api-key-env、--workspace 四个通用参数"""
    parser.add_argument("--model", help="Override model name (e.g. deepseek-chat, gpt-4o-mini).")
    parser.add_argument("--base-url", help="Override OpenAI-compatible API base URL.")
    parser.add_argument(
        "--api-key-env",
        help="Environment variable name holding the API key (default: OPENAI_API_KEY).",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="Workspace root directory (default: current working directory).",
    )


def build_parser() -> argparse.ArgumentParser:
    """构建 oimate 命令行参数解析器，支持 chat 与 resume 子命令"""
    parser = argparse.ArgumentParser(
        prog="oimate",
        description="OIMate — local-first Personal Agent.",
    )
    _add_common_flags(parser)

    sub = parser.add_subparsers(dest="command")

    chat_p = sub.add_parser("chat", help="Start a new interactive chat session.")
    _add_common_flags(chat_p)

    resume_p = sub.add_parser("resume", help="Resume an existing session (defaults to latest).")
    resume_p.add_argument("session_id", nargs="?", help="Session ID to resume.")
    _add_common_flags(resume_p)

    return parser


def _build_loop(
    config: Config,
    store: SessionStore,
    workspace: Path,
    ui: TerminalUI,
) -> AgentLoop:
    """创建模型适配器、工具注册表与 Gatekeeper，组装成 AgentLoop；找不到 API Key 时报错"""
    api_key = config.resolve_api_key()
    provider = OpenAICompatAdapter(
        api_key=api_key,
        model=config.model,
        base_url=config.base_url,
        temperature=config.temperature,
    )
    registry = build_default_registry()
    gatekeeper = Gatekeeper(config.policy, approval_callback=ui.approve)
    return AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=gatekeeper,
        workspace=workspace,
        config=config,
    )


async def _run_async(args: argparse.Namespace) -> int:
    """按子命令新建或恢复会话并启动终端界面，返回进程退出码"""
    console = Console()
    ui = TerminalUI(console=console)
    config = load_config(
        model_override=args.model,
        base_url_override=args.base_url,
        api_key_env_override=args.api_key_env,
    )

    command = args.command or "chat"
    if command == "resume":
        session_id: str | None = args.session_id
        if not session_id:
            recent = list_sessions(config.sessions_dir)
            if not recent:
                console.print("[red]No existing sessions found to resume.[/red]")
                return 1
            session_id = recent[0].session_id
        store = SessionStore.open(config.sessions_dir, session_id)
        start_ev = store.events[0]
        assert isinstance(start_ev, SessionStartEvent)
        workspace = (
            args.workspace.expanduser().resolve()
            if args.workspace is not None
            else Path(start_ev.workspace)
        )
        loop = _build_loop(config, store, workspace, ui)
        await ui.run(loop, resumed=True)
        return 0

    workspace = (
        args.workspace.expanduser().resolve() if args.workspace is not None else Path.cwd()
    )
    store = SessionStore.create(config.sessions_dir)
    loop = _build_loop(config, store, workspace, ui)
    await ui.run(loop, resumed=False)
    return 0


def main(argv: list[str] | None = None) -> None:
    """CLI 主入口，负责解析参数并启动异步对话循环"""
    parser = build_parser()
    args = parser.parse_args(argv)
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

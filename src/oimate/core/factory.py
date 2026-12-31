"""L2 统一装配工厂，收拢工具注册、审批守卫与 AgentLoop 构造逻辑"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from oimate.config import Config, PolicyConfig
from oimate.core.context import CHAT_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT
from oimate.core.loop import AgentLoop
from oimate.policy.gatekeeper import ApprovalCallback, ApprovalMode, Gatekeeper
from oimate.policy.reviewer import AutoReviewer
from oimate.providers.base import ModelAdapter
from oimate.session.events import SessionKind, SessionStartEvent
from oimate.session.store import SessionStore
from oimate.tools.base import Tool, ToolRegistry
from oimate.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from oimate.tools.memory import MemoryTool
from oimate.tools.search import GlobTool, GrepTool
from oimate.tools.shell import ShellTool
from oimate.tools.skills import LoadSkillTool, SaveSkillTool
from oimate.tools.todo import TodoWriteTool
from oimate.tools.web import WebFetchTool, WebSearchTool


def build_default_registry(config: Config | None = None) -> ToolRegistry:
    """注册全部内置工具，ToolRegistry 会自动按名称字典序排序"""
    # 延迟导入 L2 领域工具，避免 cron/retrieval/session/subagent 与 core.factory 循环导入
    from oimate.core.subagent import SubagentTool
    from oimate.cron.tool import CronManageTool
    from oimate.retrieval.tool import NotesSearchTool
    from oimate.session.search import SessionSearchTool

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


def build_session_registry(
    base_registry: ToolRegistry,
    *,
    extra_tools: Sequence[Tool] = (),
    session_tool_names: Sequence[str] | None = None,
    strict: bool = False,
) -> ToolRegistry:
    """合并基础工具与外部扩展工具（内置优先防覆盖），并按需还原历史会话工具集"""
    available: dict[str, Tool] = {tool.name: tool for tool in base_registry.all_sorted()}
    for tool in extra_tools:
        # 内置工具名优先，防止外部 MCP 工具覆盖内置工具
        if tool.name not in available:
            available[tool.name] = tool

    if session_tool_names is None:
        return ToolRegistry(list(available.values()))
    if len(session_tool_names) == 0:
        return ToolRegistry()

    missing = [name for name in session_tool_names if name not in available]
    if missing and strict:
        raise ValueError(f"Session uses tools that are no longer available: {', '.join(missing)}")

    selected = [available[name] for name in session_tool_names if name in available]
    return ToolRegistry(selected) if selected else ToolRegistry(list(available.values()))


def build_session_setup(
    tool_names: Sequence[str],
    config: Config | None = None,
    extra_tools: Sequence[Tool] | None = None,
) -> tuple[ToolRegistry, str]:
    """按会话工具名列表组装工具集与系统提示词；空列表表示纯对话会话"""
    registry = build_session_registry(
        build_default_registry(config),
        extra_tools=extra_tools or (),
        session_tool_names=tool_names,
        strict=True,
    )
    system_prompt = DEFAULT_SYSTEM_PROMPT if tool_names else CHAT_SYSTEM_PROMPT
    return registry, system_prompt


def build_gatekeeper(
    policy: PolicyConfig,
    *,
    provider: ModelAdapter | None = None,
    approval_mode: ApprovalMode | None = None,
    approval_callback: ApprovalCallback | None = None,
    enable_reviewer: bool = True,
) -> Gatekeeper:
    """统一组装 Gatekeeper 与零温度 AutoReviewer"""
    effective_policy = (
        PolicyConfig(
            approval_mode=approval_mode,
            allow_tools=list(policy.allow_tools),
            deny_tools=list(policy.deny_tools),
            deny_shell_patterns=list(policy.deny_shell_patterns),
        )
        if approval_mode is not None
        else policy
    )
    reviewer: AutoReviewer | None = None
    if enable_reviewer and provider is not None:
        with_temp = getattr(provider, "with_temperature", None)
        reviewer_provider = with_temp(0.0) if callable(with_temp) else provider
        reviewer = AutoReviewer(reviewer_provider)
    return Gatekeeper(
        effective_policy,
        approval_callback=approval_callback,
        reviewer=reviewer,
    )


def create_agent_loop(
    *,
    provider: ModelAdapter,
    store: SessionStore,
    config: Config,
    workspace: Path,
    base_registry: ToolRegistry | None = None,
    extra_tools: Sequence[Tool] = (),
    session_tool_names: Sequence[str] | None = None,
    strict_tools: bool = False,
    system_prompt: str | None = None,
    policy: PolicyConfig | None = None,
    approval_mode: ApprovalMode | None = None,
    approval_callback: ApprovalCallback | None = None,
    enable_reviewer: bool = True,
    session_kind: SessionKind = "interactive",
    channel: str = "cli",
    scheduled_job: str | None = None,
) -> AgentLoop:
    """统一装配 AgentLoop，自动处理 MCP 去重、历史工具集还原与审查器绑定"""
    effective_tool_names = session_tool_names
    if (
        effective_tool_names is None
        and store.events
        and isinstance(store.events[0], SessionStartEvent)
    ):
        effective_tool_names = store.events[0].tool_names

    resolved_base = (
        base_registry if base_registry is not None else build_default_registry(config)
    )
    registry = build_session_registry(
        resolved_base,
        extra_tools=extra_tools,
        session_tool_names=effective_tool_names,
        strict=strict_tools,
    )
    is_chat = effective_tool_names is not None and len(effective_tool_names) == 0
    effective_prompt = (
        system_prompt
        if system_prompt is not None
        else (CHAT_SYSTEM_PROMPT if is_chat else DEFAULT_SYSTEM_PROMPT)
    )
    gatekeeper = build_gatekeeper(
        policy or config.policy,
        provider=provider,
        approval_mode=approval_mode,
        approval_callback=approval_callback,
        enable_reviewer=enable_reviewer,
    )
    return AgentLoop(
        provider=provider,
        store=store,
        registry=registry,
        gatekeeper=gatekeeper,
        workspace=workspace,
        config=config,
        system_prompt=effective_prompt,
        session_kind=session_kind,
        channel=channel,
        scheduled_job=scheduled_job,
    )

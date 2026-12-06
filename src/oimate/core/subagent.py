"""L2 上下文隔离子代理工具（subagent），派生独立只读会话并只回传精炼结论"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from oimate.config import Config, PolicyConfig
from oimate.core.context import SUBAGENT_SYSTEM_PROMPT, project_messages
from oimate.core.loop import AgentLoop, TurnDoneEvent, TurnErrorEvent
from oimate.policy.gatekeeper import Gatekeeper
from oimate.providers.base import (
    ModelAdapter,
    ModelResponse,
    ResponseDoneChunk,
    TokenUsage,
)
from oimate.session.events import (
    AssistantMessageEvent,
    SessionEvent,
    UserMessageEvent,
)
from oimate.session.store import SessionStore
from oimate.tools.base import RiskLevel, Tool, ToolContext, ToolRegistry, ToolResult

# 子代理允许继承的只读/联网读取工具白名单（硬排除写文件、命令执行、MCP 与 subagent 自身）
SUBAGENT_ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "glob",
        "grep",
        "load_skill",
        "notes_search",
        "session_search",
        "web_fetch",
        "web_search",
    }
)

_MAX_LABEL_CHARS = 80

_MAX_STEPS_WRAPUP_PROMPT = (
    "You have reached the maximum step limit for this subagent task and no more tools are "
    "available. Provide a concise, structured summary of your verified findings so far "
    "(including concrete file paths, line numbers, or URLs), and clearly list what remains "
    "unverified."
)


def _normalize_label(raw: Any) -> str | None:
    """规范化子代理短标签：折叠空白、过长截断，空白时返回 None"""
    if not isinstance(raw, str):
        return None
    cleaned = " ".join(raw.split())
    if not cleaned:
        return None
    if len(cleaned) > _MAX_LABEL_CHARS:
        return cleaned[: _MAX_LABEL_CHARS - 1].rstrip() + "…"
    return cleaned


def _build_subagent_prompt(task: str, context: str | None) -> str:
    """将可选背景与任务说明拼装为子代理首条用户消息，保持系统提示词纯静态"""
    if context and context.strip():
        return f"CONTEXT:\n{context.strip()}\n\nTASK:\n{task}"
    return task


def _last_nonempty_assistant_text(events: Sequence[SessionEvent]) -> str:
    """回捞子会话中最后一条非空的助手正文文本，用于正常收尾或异常时的部分进展恢复"""
    for ev in reversed(events):
        if isinstance(ev, AssistantMessageEvent) and ev.content.strip():
            return ev.content.strip()
    return ""


def _filter_readonly_tools(tools: Sequence[Tool], *, exclude_name: str) -> list[Tool]:
    """按白名单与只读风险级别双重裁剪父工具列表，严格禁止写操作与递归调用"""
    filtered: list[Tool] = []
    seen: set[str] = set()
    for tool in tools:
        if tool.name == exclude_name or tool.name in seen:
            continue
        if tool.name not in SUBAGENT_ALLOWED_TOOLS:
            continue
        if tool.risk_level not in ("read", "network"):
            continue
        seen.add(tool.name)
        filtered.append(tool)
    return filtered


def _format_subagent_output(
    *,
    session_id: str,
    steps: int,
    max_steps: int,
    stop_reason: str,
    body: str,
) -> str:
    """为回传主会话的子代理结论加上紧凑元数据头，便于追踪但不夹带中间噪音"""
    header = f"[subagent session={session_id} | steps={steps}/{max_steps} | status={stop_reason}]"
    text = body.strip()
    return f"{header}\n{text}" if text else header


async def _wrapup_without_tools(sub_loop: AgentLoop) -> str | None:
    """步数耗尽后追加 1 次无工具收尾总结调用，并将问答完整落入子会话日志与 Token 统计"""
    sub_loop.store.append(
        UserMessageEvent(
            sequence=sub_loop.store.next_sequence(),
            content=_MAX_STEPS_WRAPUP_PROMPT,
            runtime_context="",
        )
    )
    messages = project_messages(sub_loop.store.events)
    response: ModelResponse | None = None
    try:
        async for chunk in sub_loop.provider.stream(messages, []):
            if isinstance(chunk, ResponseDoneChunk):
                response = chunk.response
    except asyncio.CancelledError:
        raise
    except Exception:
        return None

    if response is None:
        return None

    sub_loop.store.append(
        AssistantMessageEvent(
            sequence=sub_loop.store.next_sequence(),
            content=response.content,
            reasoning=response.reasoning,
            tool_calls=[],
            usage=response.usage,
            stop_reason=response.stop_reason or "stop",
        )
    )
    text = response.content.strip()
    return text if text else None


class SubagentTool:
    """派生上下文隔离的只读子代理执行高噪音探查/调研任务，仅把精炼结论带回主会话"""

    name = "subagent"
    risk_level: RiskLevel = "read"
    description = (
        "Delegate a self-contained read-only exploration or research subtask to an isolated "
        "subagent with its own context window and step budget. Only the final distilled summary "
        "is returned to this conversation.\n"
        "USE FOR: multi-file codebase investigation, broad directory searches, reading lengthy "
        "documentation/web pages, or reviewing multiple past sessions where raw outputs would "
        "clutter the main context.\n"
        "DO NOT USE FOR: reading 1-2 known files or running a single grep (call read_file/grep "
        "directly), making file edits or running shell commands (subagent is strictly read-only), "
        "or tasks requiring user clarification.\n"
        "IMPORTANT: The subagent cannot see this conversation's history — provide all necessary "
        "context and expected output format in `task`/`context`. Treat the returned summary as a "
        "self-report and verify critical facts directly before making risky changes."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": (
                    "Clear, self-contained research or exploration instructions, including what "
                    "questions to answer and what concrete evidence (paths, lines, URLs) to return."
                ),
            },
            "context": {
                "type": "string",
                "description": (
                    "Optional background, known clues, or constraints from the main conversation "
                    "that the subagent needs because it cannot see parent history."
                ),
            },
            "label": {
                "type": "string",
                "description": (
                    "Optional short 3-6 word label describing this subtask for terminal status "
                    "and trace display."
                ),
            },
        },
        "required": ["task"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        config: Config,
        provider: ModelAdapter | None = None,
        parent_tools: Sequence[Tool] | None = None,
    ) -> None:
        self._config = config
        self._provider = provider
        self._parent_tools: list[Tool] | None = (
            list(parent_tools) if parent_tools is not None else None
        )
        # 追踪执行中的子会话，供父 AgentLoop 在 Ctrl+C 取消时回收已消耗 Token 与子会话 ID
        self._active_runs: dict[str, tuple[SessionStore, str | None, int]] = {}

    def bind_subagent_runtime(
        self,
        provider: ModelAdapter,
        parent_tools: Sequence[Tool],
    ) -> None:
        """在父 AgentLoop 初始化时补齐尚未显式绑定的模型适配器与父工具集合"""
        if self._provider is None:
            self._provider = provider
        if self._parent_tools is None:
            self._parent_tools = list(parent_tools)

    def consume_cancelled_run(
        self,
        call_id: str,
    ) -> tuple[TokenUsage, dict[str, Any]] | None:
        """取走被取消调用已产生的子会话元信息与累计 Token，避免中断时丢账或断链"""
        entry = self._active_runs.pop(call_id, None)
        if entry is None:
            return None
        sub_store, label, max_steps = entry
        usage = TokenUsage()
        steps = 0
        for ev in sub_store.events:
            if isinstance(ev, AssistantMessageEvent):
                steps += 1
                usage = usage + ev.usage
        meta: dict[str, Any] = {
            "subagent_session_id": sub_store.session_id,
            "subagent_steps": steps,
            "subagent_max_steps": max_steps,
            "subagent_stop_reason": "cancelled",
        }
        if label:
            meta["subagent_label"] = label
        return usage, meta

    async def execute(
        self,
        arguments: dict[str, Any],
        ctx: ToolContext,
    ) -> ToolResult:
        raw_task = arguments.get("task")
        if not isinstance(raw_task, str) or not raw_task.strip():
            return ToolResult(
                content="Error: 'task' must be a non-empty string.",
                is_error=True,
                status="error",
            )
        task = raw_task.strip()

        raw_context = arguments.get("context")
        if raw_context is not None and not isinstance(raw_context, str):
            return ToolResult(
                content="Error: 'context' must be a string if provided.",
                is_error=True,
                status="error",
            )
        label = _normalize_label(arguments.get("label"))

        if self._provider is None:
            return ToolResult(
                content="Error: subagent tool is not bound to a model provider.",
                is_error=True,
                status="error",
            )

        readonly_tools = _filter_readonly_tools(
            self._parent_tools or (),
            exclude_name=self.name,
        )
        if not readonly_tools:
            return ToolResult(
                content="Error: no read-only tools are available for the subagent.",
                is_error=True,
                status="error",
            )

        sub_max_steps = min(self._config.subagent_max_steps, self._config.max_steps)
        sub_config = self._config.model_copy(update={"max_steps": sub_max_steps})
        sub_policy = PolicyConfig(
            approval_mode="manual",
            allow_tools=[],
            deny_tools=list(self._config.policy.deny_tools),
            deny_shell_patterns=[],
        )
        # 子代理严禁弹窗交互或调审查模型：仅保留只读/联网自动放行，其余一律 fail-closed 拒绝
        sub_gatekeeper = Gatekeeper(sub_policy, approval_callback=None, reviewer=None)
        sub_store = SessionStore.create(
            self._config.sessions_dir,
            lock=True,
            lock_owner="subagent",
        )
        sub_loop = AgentLoop(
            provider=self._provider,
            store=sub_store,
            registry=ToolRegistry(readonly_tools),
            gatekeeper=sub_gatekeeper,
            workspace=ctx.workspace,
            config=sub_config,
            system_prompt=SUBAGENT_SYSTEM_PROMPT,
            session_kind="subagent",
            parent_session_id=ctx.session_id,
            parent_call_id=ctx.call_id,
            subagent_label=label,
        )

        prompt = _build_subagent_prompt(task, raw_context)
        if ctx.call_id:
            self._active_runs[ctx.call_id] = (sub_store, label, sub_max_steps)

        steps = 0
        stop_reason = "completed"
        turn_error: str | None = None
        run_exception: Exception | None = None
        wrapup_text: str | None = None
        cancelled = False

        try:
            try:
                async for ev in sub_loop.run_turn(prompt):
                    if isinstance(ev, TurnDoneEvent):
                        steps = ev.steps
                        stop_reason = ev.stop_reason
                    elif isinstance(ev, TurnErrorEvent):
                        turn_error = f"{ev.code}: {ev.message}"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                run_exception = exc

            if run_exception is None and stop_reason == "max_steps":
                # 步数耗尽时再补 1 次无工具收尾调用，避免前几步调研成果白费
                wrapup_text = await _wrapup_without_tools(sub_loop)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            sub_store.close()
            if not cancelled and ctx.call_id:
                self._active_runs.pop(ctx.call_id, None)

        if steps == 0:
            steps = sum(1 for ev in sub_store.events if isinstance(ev, AssistantMessageEvent))

        is_error = False
        result_stop_reason = "completed"
        body = ""

        if run_exception is not None:
            is_error = True
            result_stop_reason = "error"
            partial = _last_nonempty_assistant_text(sub_store.events)
            body = f"Subagent failed with error: {run_exception}"
            if partial:
                body += f"\n\nLast partial findings:\n{partial}"
        elif stop_reason == "max_steps":
            if wrapup_text is not None:
                is_error = False
                result_stop_reason = "max_steps_summarized"
                body = wrapup_text
            else:
                is_error = True
                result_stop_reason = "max_steps"
                partial = _last_nonempty_assistant_text(sub_store.events)
                body = (
                    f"Subagent reached the step limit ({sub_max_steps}) and failed to produce "
                    "a final wrap-up summary."
                )
                if partial:
                    body += f"\n\nLast partial findings:\n{partial}"
        elif stop_reason == "doom_loop" or turn_error is not None:
            is_error = True
            result_stop_reason = "doom_loop" if stop_reason == "doom_loop" else "error"
            partial = _last_nonempty_assistant_text(sub_store.events)
            body = f"Subagent stopped with error: {turn_error or stop_reason}"
            if partial:
                body += f"\n\nLast partial findings:\n{partial}"
        else:
            final_text = _last_nonempty_assistant_text(sub_store.events)
            body = final_text or "Subagent finished without a closing message."

        usage = sub_loop.session_usage()
        metadata: dict[str, Any] = {
            "subagent_session_id": sub_store.session_id,
            "subagent_steps": steps,
            "subagent_max_steps": sub_max_steps,
            "subagent_stop_reason": result_stop_reason,
            "subagent_usage": usage.model_dump(),
        }
        if label:
            metadata["subagent_label"] = label

        return ToolResult(
            content=_format_subagent_output(
                session_id=sub_store.session_id,
                steps=steps,
                max_steps=sub_max_steps,
                stop_reason=result_stop_reason,
                body=body,
            ),
            is_error=is_error,
            status="error" if is_error else "ok",
            metadata=metadata,
        )

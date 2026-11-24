"""L2 Agent 核心主循环，不依赖任何终端或 UI 代码。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oimate.config import Config
from oimate.core.context import (
    DEFAULT_SYSTEM_PROMPT,
    build_runtime_context,
    compute_prefix_hash,
    project_messages,
    tool_specs_from_registry,
)
from oimate.policy.gatekeeper import Gatekeeper
from oimate.providers.base import (
    ModelAdapter,
    ModelResponse,
    ReasoningDeltaChunk,
    ResponseDoneChunk,
    TextDeltaChunk,
    TokenUsage,
    ToolCall,
)
from oimate.session.events import (
    ApprovalEvent,
    AssistantMessageEvent,
    ErrorEvent,
    SessionStartEvent,
    ToolResultEvent,
    UserMessageEvent,
)
from oimate.session.store import SessionStore
from oimate.tools.base import ToolContext, ToolRegistry


@dataclass(frozen=True)
class TextDeltaEvent:
    """流式输出的正文增量事件，供 UI 实时打印。"""

    text: str


@dataclass(frozen=True)
class ReasoningDeltaEvent:
    """流式输出的思考过程增量事件，供 UI 实时打印。"""

    text: str


@dataclass(frozen=True)
class AssistantDoneEvent:
    """单次模型调用结束事件，包含完整响应与本次 Token 用量。"""

    content: str
    reasoning: str | None
    tool_calls: list[ToolCall]
    usage: TokenUsage


@dataclass(frozen=True)
class ToolStartEvent:
    """工具即将开始执行事件，携带调用 ID、工具名与参数。"""

    call_id: str
    tool_name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolApprovalEvent:
    """Gatekeeper 对当前工具调用的审批结果事件。"""

    call_id: str
    tool_name: str
    decision: str
    reason: str
    scope: str


@dataclass(frozen=True)
class ToolFinishEvent:
    """单次工具调用结束事件，携带输出结果、状态与耗时。"""

    call_id: str
    tool_name: str
    content: str
    is_error: bool
    status: str
    duration_ms: int


@dataclass(frozen=True)
class TurnDoneEvent:
    """本轮用户对话结束事件，汇总总步数与累计 Token 用量。"""

    steps: int
    usage: TokenUsage
    stop_reason: str


@dataclass(frozen=True)
class TurnErrorEvent:
    """本轮对话执行出错事件，携带错误码与说明。"""

    code: str
    message: str


HarnessEvent = (
    TextDeltaEvent
    | ReasoningDeltaEvent
    | AssistantDoneEvent
    | ToolStartEvent
    | ToolApprovalEvent
    | ToolFinishEvent
    | TurnDoneEvent
    | TurnErrorEvent
)


class AgentLoop:
    """Agent 核心执行循环：按“读取上下文 → 调模型/审批执行工具 → 写回会话日志”的顺序单线程推进。"""

    def __init__(
        self,
        *,
        provider: ModelAdapter,
        store: SessionStore,
        registry: ToolRegistry,
        gatekeeper: Gatekeeper,
        workspace: Path,
        config: Config,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    ) -> None:
        self.provider = provider
        self.store = store
        self.registry = registry
        self.gatekeeper = gatekeeper
        self.workspace = workspace.resolve()
        self.config = config
        self._base_system_prompt = system_prompt
        self._tool_specs = tool_specs_from_registry(registry)

    def ensure_started(self) -> SessionStartEvent:
        """如果是新会话，先写入第一条 session_start 事件记录元信息。"""
        existing = self.store.events
        if existing:
            first = existing[0]
            assert isinstance(first, SessionStartEvent)
            return first
        prefix_hash = compute_prefix_hash(self._base_system_prompt, self._tool_specs)
        event = SessionStartEvent(
            sequence=self.store.next_sequence(),
            session_id=self.store.session_id,
            workspace=str(self.workspace),
            model=self.provider.model,
            system_prompt=self._base_system_prompt,
            prefix_hash=prefix_hash,
            tool_names=self.registry.names(),
        )
        self.store.append(event)
        return event

    def session_usage(self) -> TokenUsage:
        """汇总本会话中所有已记录的助手回复所消耗的 Token。"""
        total = TokenUsage()
        for ev in self.store.events:
            if isinstance(ev, AssistantMessageEvent):
                total = total + ev.usage
        return total

    async def run_turn(self, user_text: str) -> AsyncIterator[HarnessEvent]:
        """执行一轮用户对话，直到模型给出最终回复、达到 max_steps 上限或被中断。"""
        self.ensure_started()
        self.store.append(
            UserMessageEvent(
                sequence=self.store.next_sequence(),
                content=user_text,
                runtime_context=build_runtime_context(self.workspace),
            )
        )

        turn_usage = TokenUsage()
        tool_ctx = ToolContext(
            workspace=self.workspace,
            shell_timeout_s=self.config.shell_timeout_s,
        )

        for step in range(1, self.config.max_steps + 1):
            messages = project_messages(self.store.events)
            response: ModelResponse | None = None

            async for chunk in self.provider.stream(messages, self._tool_specs):
                if isinstance(chunk, TextDeltaChunk):
                    yield TextDeltaEvent(text=chunk.text)
                elif isinstance(chunk, ReasoningDeltaChunk):
                    yield ReasoningDeltaEvent(text=chunk.text)
                elif isinstance(chunk, ResponseDoneChunk):
                    response = chunk.response

            if response is None:
                err = ErrorEvent(
                    sequence=self.store.next_sequence(),
                    code="empty_stream",
                    message="Model stream ended without a final response.",
                )
                self.store.append(err)
                yield TurnErrorEvent(code=err.code, message=err.message)
                return

            turn_usage = turn_usage + response.usage
            self.store.append(
                AssistantMessageEvent(
                    sequence=self.store.next_sequence(),
                    content=response.content,
                    reasoning=response.reasoning,
                    tool_calls=list(response.tool_calls),
                    usage=response.usage,
                    stop_reason=response.stop_reason,
                )
            )
            yield AssistantDoneEvent(
                content=response.content,
                reasoning=response.reasoning,
                tool_calls=list(response.tool_calls),
                usage=response.usage,
            )

            if not response.tool_calls:
                yield TurnDoneEvent(
                    steps=step,
                    usage=turn_usage,
                    stop_reason=response.stop_reason or "stop",
                )
                return

            # 保证每个 tool_call 都一定对应一条 tool_result 事件，即使失败或取消也会补写。
            completed_ids: set[str] = set()
            try:
                for call in response.tool_calls:
                    yield ToolStartEvent(
                        call_id=call.id,
                        tool_name=call.name,
                        arguments=call.arguments,
                    )
                    result_ev = await self._execute_single_call(call, tool_ctx)
                    completed_ids.add(call.id)
                    if result_ev.approval is not None:
                        yield result_ev.approval
                    yield result_ev.finish
            except asyncio.CancelledError:
                for pending in response.tool_calls:
                    if pending.id not in completed_ids:
                        self.store.append(
                            ToolResultEvent(
                                sequence=self.store.next_sequence(),
                                call_id=pending.id,
                                tool_name=pending.name,
                                content="Tool execution cancelled by user.",
                                is_error=True,
                                status="cancelled",
                                duration_ms=0,
                            )
                        )
                raise

        err = ErrorEvent(
            sequence=self.store.next_sequence(),
            code="max_steps",
            message=f"Reached maximum step limit ({self.config.max_steps}) for this turn.",
        )
        self.store.append(err)
        yield TurnErrorEvent(code=err.code, message=err.message)
        yield TurnDoneEvent(steps=self.config.max_steps, usage=turn_usage, stop_reason="max_steps")

    async def _execute_single_call(
        self,
        call: ToolCall,
        tool_ctx: ToolContext,
    ) -> _ToolStepOutcome:
        if "__parse_error__" in call.arguments:
            msg = f"Error: invalid tool arguments: {call.arguments['__parse_error__']}"
            ev = self.store.append(
                ToolResultEvent(
                    sequence=self.store.next_sequence(),
                    call_id=call.id,
                    tool_name=call.name,
                    content=msg,
                    is_error=True,
                    status="error",
                    duration_ms=0,
                )
            )
            return _ToolStepOutcome(
                approval=None,
                finish=ToolFinishEvent(
                    call_id=ev.call_id,
                    tool_name=ev.tool_name,
                    content=ev.content,
                    is_error=True,
                    status="error",
                    duration_ms=0,
                ),
            )

        tool = self.registry.get(call.name)
        if tool is None:
            msg = f"Error: unknown tool '{call.name}'."
            ev = self.store.append(
                ToolResultEvent(
                    sequence=self.store.next_sequence(),
                    call_id=call.id,
                    tool_name=call.name,
                    content=msg,
                    is_error=True,
                    status="error",
                    duration_ms=0,
                )
            )
            return _ToolStepOutcome(
                approval=None,
                finish=ToolFinishEvent(
                    call_id=ev.call_id,
                    tool_name=ev.tool_name,
                    content=ev.content,
                    is_error=True,
                    status="error",
                    duration_ms=0,
                ),
            )

        decision = await self.gatekeeper.authorize(
            call_id=call.id,
            tool=tool,
            arguments=call.arguments,
        )
        self.store.append(
            ApprovalEvent(
                sequence=self.store.next_sequence(),
                call_id=call.id,
                tool_name=call.name,
                decision=decision.decision,
                reason=decision.reason,
                scope=decision.scope,
            )
        )
        approval_ev = ToolApprovalEvent(
            call_id=call.id,
            tool_name=call.name,
            decision=decision.decision,
            reason=decision.reason,
            scope=decision.scope,
        )

        if not decision.permitted:
            content = f"Tool call denied ({decision.decision}): {decision.reason}"
            ev = self.store.append(
                ToolResultEvent(
                    sequence=self.store.next_sequence(),
                    call_id=call.id,
                    tool_name=call.name,
                    content=content,
                    is_error=True,
                    status="denied",
                    duration_ms=0,
                )
            )
            return _ToolStepOutcome(
                approval=approval_ev,
                finish=ToolFinishEvent(
                    call_id=ev.call_id,
                    tool_name=ev.tool_name,
                    content=ev.content,
                    is_error=True,
                    status="denied",
                    duration_ms=0,
                ),
            )

        t0 = time.monotonic()
        try:
            res = await tool.execute(call.arguments, tool_ctx)
            content = res.content
            is_error = res.is_error
            status = res.status
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            content = f"Error executing tool '{call.name}': {exc}"
            is_error = True
            status = "error"
        duration_ms = int((time.monotonic() - t0) * 1000)

        ev = self.store.append(
            ToolResultEvent(
                sequence=self.store.next_sequence(),
                call_id=call.id,
                tool_name=call.name,
                content=content,
                is_error=is_error,
                status=status,
                duration_ms=duration_ms,
            )
        )
        return _ToolStepOutcome(
            approval=approval_ev,
            finish=ToolFinishEvent(
                call_id=ev.call_id,
                tool_name=ev.tool_name,
                content=ev.content,
                is_error=ev.is_error,
                status=ev.status,
                duration_ms=ev.duration_ms,
            ),
        )


@dataclass(frozen=True)
class _ToolStepOutcome:
    approval: ToolApprovalEvent | None
    finish: ToolFinishEvent

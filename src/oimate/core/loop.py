"""L2 Agent 核心主循环，不依赖任何终端或 UI 代码"""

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
from oimate.policy.hooks import HookContext, HookPipeline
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
from oimate.tools.base import ToolContext, ToolRegistry, ToolResult


# Harness 事件类
@dataclass(frozen=True)
class TextDeltaEvent:
    """流式输出的正文增量事件，供 UI 实时打印。（模型每吐出一小段正文）"""

    text: str


@dataclass(frozen=True)
class ReasoningDeltaEvent:
    """流式输出的思考过程增量事件，供 UI 实时打印。（模型每吐出一小段思考过程）"""

    text: str


@dataclass(frozen=True)
class AssistantDoneEvent:
    """单次模型调用结束事件，包含完整响应与本次 Token 用量。（一次模型调用结束）"""

    content: str
    reasoning: str | None
    tool_calls: list[ToolCall]
    usage: TokenUsage


@dataclass(frozen=True)
class ToolStartEvent:
    """工具即将开始执行事件，携带调用 ID、工具名与参数。（一个工具开始执行）"""

    call_id: str
    tool_name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolApprovalEvent:
    """Gatekeeper 对当前工具调用的审批结果事件。（审批出结果）"""

    call_id: str
    tool_name: str
    decision: str
    reason: str
    scope: str


@dataclass(frozen=True)
class ToolFinishEvent:
    """单次工具调用结束事件，携带输出结果、状态与耗时。（一个工具执行结束）"""

    call_id: str
    tool_name: str
    content: str
    is_error: bool
    status: str
    duration_ms: int


@dataclass(frozen=True)
class TurnDoneEvent:
    """本轮用户对话结束事件，汇总总步数与累计 Token 用量。（一轮正常结束）"""

    steps: int
    usage: TokenUsage
    stop_reason: str


@dataclass(frozen=True)
class TurnErrorEvent:
    """本轮对话执行出错事件，携带错误码与说明。（一轮出错）"""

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
    """Agent 核心执行循环：按“读取上下文 → 调模型/审批执行工具 → 写回会话日志”的顺序单线程推进"""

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
        hooks: HookPipeline | None = None,
    ) -> None:
        self.provider = provider # 模型适配器，负责与 LLM 交互
        self.store = store  # 会话事件存储器，负责记录所有对话与工具调用的事件
        self.registry = registry # 工具注册表，负责管理所有可用的 L1 工具
        self.gatekeeper = gatekeeper # 审批器，负责对工具调用进行权限检查
        self.hooks = hooks or HookPipeline() # 工具执行前后 Hook 管道
        self.workspace = workspace.resolve() # 工作目录，所有工具调用的相对路径都基于此目录
        self.config = config # 配置对象，包含超时、最大步数等参数
        self._base_system_prompt = system_prompt # 系统提示词，作为 LLM 的初始上下文
        # 生成工具规格列表，用于传递给 LLM，描述可用工具及其参数
        self._tool_specs = tool_specs_from_registry(registry)

    def ensure_started(self) -> SessionStartEvent:
        """如果是新会话，先写入第一条 session_start 事件记录元信息"""
        existing = self.store.events
        # 如果已经有 session_start 事件，直接返回第一条
        if existing:
            first = existing[0]
            assert isinstance(first, SessionStartEvent)
            return first
        
        # 否则创建新的 session_start 事件，写入会话元信息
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
        """汇总本会话中所有已记录的助手回复所消耗的 Token"""
        total = TokenUsage()
        for ev in self.store.events:
            if isinstance(ev, AssistantMessageEvent):
                total = total + ev.usage
        return total

    async def run_turn(self, user_text: str) -> AsyncIterator[HarnessEvent]:
        """执行一轮用户对话，直到模型给出最终回复、达到 max_steps 上限或被中断"""
        
        # 确保会话已经启动
        # 如果是新会话，就先写入第一条 SessionStartEvent，序号是 1
        # 如果是已有会话，它什么也不写
        self.ensure_started()
        
        # 写入用户消息
        self.store.append(
            UserMessageEvent(
                sequence=self.store.next_sequence(),
                content=user_text,
                runtime_context=build_runtime_context(self.workspace),
            )
        )

        # 累计这一轮用掉的 Token
        turn_usage = TokenUsage()
        # 工具执行时需要的环境信息
        tool_ctx = ToolContext(
            workspace=self.workspace,
            shell_timeout_s=self.config.shell_timeout_s,
        )
        # 步数循环
        for step in range(1, self.config.max_steps + 1):
            # 把全部历史事件拼成消息列表
            messages = project_messages(self.store.events)
            # 用来存放模型的完整回复（先设置为None）
            response: ModelResponse | None = None

            # 调用模型，接收流式输出
            async for chunk in self.provider.stream(messages, self._tool_specs):
                if isinstance(chunk, TextDeltaChunk):
                    yield TextDeltaEvent(text=chunk.text)
                elif isinstance(chunk, ReasoningDeltaChunk):
                    yield ReasoningDeltaEvent(text=chunk.text)
                elif isinstance(chunk, ResponseDoneChunk):
                    response = chunk.response

            # 没有收到完整回复
            if response is None:
                err = ErrorEvent(
                    sequence=self.store.next_sequence(),
                    code="empty_stream",
                    message="Model stream ended without a final response.",
                )
                self.store.append(err)
                yield TurnErrorEvent(code=err.code, message=err.message)
                return
            # 累加这一步的 Token 用量
            turn_usage = turn_usage + response.usage
            # 写入模型回复进入会话记录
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
            # 通知终端“这次调用结束了”
            yield AssistantDoneEvent(
                content=response.content,
                reasoning=response.reasoning,
                tool_calls=list(response.tool_calls),
                usage=response.usage,
            )

            # 没有工具调用，这一轮结束
            if not response.tool_calls:
                yield TurnDoneEvent(
                    steps=step,
                    usage=turn_usage,
                    stop_reason=response.stop_reason or "stop",
                )
                return

            # 保证每个 tool_call 都一定对应一条 tool_result 事件，即使失败或取消也会补写
            # 记录当前这批工具调用中已经完成的调用 ID
            completed_ids: set[str] = set()

            try:
                for call in response.tool_calls:
                    yield ToolStartEvent(
                        call_id=call.id,
                        tool_name=call.name,
                        arguments=call.arguments,
                    )
                    # 真正处理这个调用，它返回之前，一定已经写好了这个调用的 tool_result
                    # 它返回一个 _ToolStepOutcome，里面有两个事件：
                    # approval（审批结果，可能是 None）和 finish（执行结果）
                    result_ev = await self._execute_single_call(call, tool_ctx)

                    completed_ids.add(call.id)

                    if result_ev.approval is not None:
                        yield result_ev.approval
                    yield result_ev.finish

            # 用户在工具执行期间按 Ctrl+C 取消时补写结果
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
        # 步数用完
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
        # 第1种情况：参数不合法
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
        # 第2种情况：工具不存在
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
        
        # 到这里，一定可以找到工具了
        hook_ctx = HookContext(
            workspace=self.workspace,
            session_outputs_dir=self.store.outputs_dir,
            oimate_home=self.config.oimate_home,
            events=tuple(self.store.events),
        )

        # 1. PreToolUse Hook 检查，拦截时直接补写配对 ToolResultEvent 并跳过审批与执行
        pre_decision = self.hooks.run_pre(call, hook_ctx)
        if not pre_decision.allowed:
            source = f" ({pre_decision.hook_name})" if pre_decision.hook_name else ""
            content = f"Tool call blocked by hook{source}: {pre_decision.reason}"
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
                approval=None,
                finish=ToolFinishEvent(
                    call_id=ev.call_id,
                    tool_name=ev.tool_name,
                    content=ev.content,
                    is_error=True,
                    status="denied",
                    duration_ms=0,
                ),
            )

        # 2. Gatekeeper 权限审批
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

        # 被拒绝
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

        # 3. 执行工具
        t0 = time.monotonic()
        try:
            exec_result = await tool.execute(call.arguments, tool_ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            exec_result = ToolResult(
                content=f"Error executing tool '{call.name}': {exc}",
                is_error=True,
                status="error",
            )
        duration_ms = int((time.monotonic() - t0) * 1000)

        # 4. PostToolUse Hook 串行加工结果（后续落盘将接在此步之后）
        final_result = self.hooks.run_post(call, exec_result, hook_ctx)

        ev = self.store.append(
            ToolResultEvent(
                sequence=self.store.next_sequence(),
                call_id=call.id,
                tool_name=call.name,
                content=final_result.content,
                is_error=final_result.is_error,
                status=final_result.status,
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
    """单次工具调用的处理结果，打包要交给 UI 的事件，由 run_turn 依次 yield"""

    approval: ToolApprovalEvent | None  
    finish: ToolFinishEvent 

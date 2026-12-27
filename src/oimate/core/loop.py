"""L2 Agent 核心主循环，不依赖任何终端或 UI 代码"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from oimate.config import Config
from oimate.core.compaction import (
    build_summary_messages,
    estimate_request_tokens,
    split_events_for_compaction,
)
from oimate.core.context import (
    DEFAULT_SYSTEM_PROMPT,
    build_runtime_context,
    compose_system_prompt,
    compute_prefix_hash,
    project_messages,
    tool_specs_from_registry,
)
from oimate.core.rules import RulesLoadResult, load_rules
from oimate.policy.doom_loop import DoomLoopDetector
from oimate.policy.gatekeeper import Gatekeeper
from oimate.policy.read_tracking import FileReadTracker, snapshot_written_file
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
    CompactionEvent,
    ErrorEvent,
    SessionKind,
    SessionStartEvent,
    ToolResultEvent,
    UserMessageEvent,
)
from oimate.session.store import SessionStore
from oimate.tools.base import RiskLevel, ToolContext, ToolRegistry, ToolStatus
from oimate.tools.memory import MemorySnapshot, load_memory_snapshot
from oimate.tools.skills import SkillsIndexSnapshot, discover_skills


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
    """Gatekeeper 对当前工具调用的审批结果事件（审批出结果）"""

    call_id: str
    tool_name: str
    decision: str
    reason: str
    scope: str
    reviewer_usage: TokenUsage | None = None


@dataclass(frozen=True)
class ToolFinishEvent:
    """单次工具调用结束事件，携带输出结果、状态、耗时、落盘路径及可选子代理摘要"""

    call_id: str
    tool_name: str
    content: str
    is_error: bool
    status: str
    duration_ms: int
    artifact_path: str | None = None
    subagent_session_id: str | None = None
    subagent_label: str | None = None
    subagent_steps: int | None = None
    subagent_usage: TokenUsage | None = None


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


@dataclass(frozen=True)
class CompactionNoticeEvent:
    """上下文压缩通知事件，用于向 UI 反馈自动压缩成功或因未缩短而跳过"""

    status: Literal["compacted", "skipped"]
    tokens_before: int
    tokens_after: int
    reason: str = ""
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class CompactionOutcome:
    """单次上下文压缩的执行结果，供 run_turn 与 /compact 命令读取"""

    status: Literal["compacted", "skipped", "failed"]
    tokens_before: int = 0
    tokens_after: int = 0
    reason: str = ""
    not_shorter: bool = False
    warnings: tuple[str, ...] = ()


HarnessEvent = (
    TextDeltaEvent
    | ReasoningDeltaEvent
    | AssistantDoneEvent
    | ToolStartEvent
    | ToolApprovalEvent
    | ToolFinishEvent
    | CompactionNoticeEvent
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
        session_kind: SessionKind = "interactive",
        parent_session_id: str | None = None,
        parent_call_id: str | None = None,
        subagent_label: str | None = None,
        scheduled_job: str | None = None,
        channel: str | None = None,
    ) -> None:
        self.provider = provider # 模型适配器，负责与 LLM 交互
        self.store = store  # 会话事件存储器，负责记录所有对话与工具调用的事件
        self.registry = registry # 工具注册表，负责管理所有可用的 L1 工具
        self.gatekeeper = gatekeeper # 审批器，负责对工具调用进行权限检查
        self.workspace = workspace.resolve() # 工作目录，所有工具调用的相对路径都基于此目录
        self.config = config # 配置对象，包含超时、最大步数等参数
        self._base_system_prompt = system_prompt # 系统提示词，作为 LLM 的初始上下文
        self._session_kind: SessionKind = session_kind  # 会话来源类型，写入 session_start 事件
        self._parent_session_id = parent_session_id
        self._parent_call_id = parent_call_id
        self._subagent_label = subagent_label
        self._scheduled_job = scheduled_job
        self._channel = channel
        # 为需要复用主会话运行时的工具（如 subagent）补齐 provider 与父工具集，不引入循环导入
        all_tools = registry.all_sorted()
        for tool in all_tools:
            binder = getattr(tool, "bind_subagent_runtime", None)
            if callable(binder):
                binder(provider, all_tools)
        # 生成工具规格列表，用于传递给 LLM，描述可用工具及其参数
        self._tool_specs = tool_specs_from_registry(registry)
        # 追踪本会话已读/已写文件版本，新建会话为空，resume 时从历史事件重放还原
        self._read_tracker = FileReadTracker.from_events(store.events)
        # 记录最近一次从磁盘加载规则或记忆（新会话启动或压缩重载）产生的告警，供 UI 提示
        self._last_context_warnings: tuple[str, ...] = ()

    @property
    def context_warnings(self) -> tuple[str, ...]:
        """返回最近一次加载规则或记忆产生的截断/读取跳过告警"""
        return self._last_context_warnings

    def active_rule_files(self) -> list[str]:
        """返回当前会话实际生效并冻结的规则文件路径列表（优先取最新压缩点）"""
        for ev in reversed(self.store.events):
            if isinstance(ev, CompactionEvent):
                return list(ev.rule_files)
            if isinstance(ev, SessionStartEvent):
                return list(ev.rule_files)
        return []

    def active_memory_summary(self) -> list[str]:
        """返回当前会话实际生效并冻结的长期记忆摘要列表（优先取最新压缩点）"""
        for ev in reversed(self.store.events):
            if isinstance(ev, CompactionEvent):
                return list(ev.memory_summary)
            if isinstance(ev, SessionStartEvent):
                return list(ev.memory_summary)
        return []

    def active_skill_names(self) -> list[str]:
        """返回当前会话实际生效并冻结的 Skill 名称列表（优先取最新压缩点）"""
        for ev in reversed(self.store.events):
            if isinstance(ev, CompactionEvent):
                return list(ev.skill_names)
            if isinstance(ev, SessionStartEvent):
                return list(ev.skill_names)
        return []

    def active_prefix_hash(self) -> str:
        """返回当前会话实际生效的前缀哈希（优先取最新压缩点）"""
        for ev in reversed(self.store.events):
            if isinstance(ev, CompactionEvent):
                return ev.prefix_hash
            if isinstance(ev, SessionStartEvent):
                return ev.prefix_hash
        return ""

    def _build_system_prompt(
        self,
    ) -> tuple[str, RulesLoadResult, MemorySnapshot, SkillsIndexSnapshot]:
        """从磁盘读取规则、长期记忆与 Skills 索引（仅含 load_skill 时），拼装完整系统提示词"""
        rules_result = load_rules(
            oimate_home=self.config.oimate_home,
            workspace=self.workspace,
        )
        # 子代理专注只读调研，跳过个人长期记忆以保持上下文精简
        memory_snapshot = (
            MemorySnapshot()
            if self._session_kind == "subagent"
            else load_memory_snapshot(self.config.memory_dir)
        )
        skills_snapshot = (
            discover_skills(self.config.skills_dir)
            if self.registry.get("load_skill") is not None
            else SkillsIndexSnapshot()
        )
        system_prompt = compose_system_prompt(
            self._base_system_prompt,
            rules_result,
            memory_snapshot,
            skills_snapshot,
        )
        return system_prompt, rules_result, memory_snapshot, skills_snapshot

    def ensure_started(self) -> SessionStartEvent:
        """如果是新会话，先读取规则、记忆与 Skills 索引并写入首条 session_start 事件冻结"""
        existing = self.store.events
        # 如果已经有 session_start 事件，直接返回第一条（resume 不重新读磁盘）
        if existing:
            first = existing[0]
            assert isinstance(first, SessionStartEvent)
            return first

        system_prompt, rules_result, memory_snapshot, skills_snapshot = (
            self._build_system_prompt()
        )
        self._last_context_warnings = (
            *rules_result.warnings,
            *memory_snapshot.warnings,
            *skills_snapshot.warnings,
        )
        prefix_hash = compute_prefix_hash(system_prompt, self._tool_specs)
        event = SessionStartEvent(
            sequence=self.store.next_sequence(),
            session_id=self.store.session_id,
            workspace=str(self.workspace),
            model=self.provider.model,
            system_prompt=system_prompt,
            prefix_hash=prefix_hash,
            session_kind=self._session_kind,
            parent_session_id=self._parent_session_id,
            parent_call_id=self._parent_call_id,
            subagent_label=self._subagent_label,
            scheduled_job=self._scheduled_job,
            channel=self._channel,
            tool_names=self.registry.names(),
            rule_files=rules_result.rule_files,
            memory_summary=memory_snapshot.summary_items,
            skill_names=skills_snapshot.skill_names,
        )
        self.store.append(event)

        return event

    def session_usage(self) -> TokenUsage:
        """汇总本会话中所有助手回复、自动审查与子代理累计消耗的 Token"""
        total = TokenUsage()
        for ev in self.store.events:
            if isinstance(ev, AssistantMessageEvent):
                total = total + ev.usage
            elif isinstance(ev, ApprovalEvent) and ev.reviewer_usage is not None:
                total = total + ev.reviewer_usage
            elif isinstance(ev, ToolResultEvent) and ev.subagent_usage is not None:
                total = total + ev.subagent_usage
        return total

    def _record_compaction_failure(
        self,
        reason: str,
        tokens_before: int,
    ) -> CompactionOutcome:
        """记录摘要失败的 ErrorEvent 并返回失败结果，不写入 CompactionEvent"""
        self.store.append(
            ErrorEvent(
                sequence=self.store.next_sequence(),
                code="compaction_failed",
                message=reason,
                recoverable=True,
            )
        )
        return CompactionOutcome(
            status="failed",
            tokens_before=tokens_before,
            tokens_after=tokens_before,
            reason=reason,
        )

    async def compact(self, *, manual: bool = False) -> CompactionOutcome:
        """执行一次上下文压缩；manual=False 时保留当前轮，manual=True 时压缩全部已完成轮次"""
        self.ensure_started()
        messages_before = project_messages(self.store.events)
        tokens_before = estimate_request_tokens(messages_before, self._tool_specs)

        plan = split_events_for_compaction(self.store.events, keep_last_turn=not manual)
        if plan is None:
            return CompactionOutcome(
                status="skipped",
                tokens_before=tokens_before,
                tokens_after=tokens_before,
                reason="No conversation history available to compact.",
            )

        summary_messages = build_summary_messages(plan.prev_summary, plan.events_to_compact)
        response: ModelResponse | None = None
        try:
            async for chunk in self.provider.stream(summary_messages, []):
                if isinstance(chunk, ResponseDoneChunk):
                    response = chunk.response
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return self._record_compaction_failure(f"Compaction failed: {exc}", tokens_before)

        if response is None:
            return self._record_compaction_failure(
                "Compaction failed: model stream ended without a final response.",
                tokens_before,
            )
        if response.stop_reason == "length":
            return self._record_compaction_failure(
                "Compaction failed: summary output was truncated (finish_reason=length).",
                tokens_before,
            )
        summary = response.content.strip()
        if not summary:
            return self._record_compaction_failure(
                "Compaction failed: model returned an empty summary.",
                tokens_before,
            )

        # 压缩时重新读取磁盘上的规则、长期记忆与 Skills 索引，冻结为新的压缩点系统提示词
        system_prompt, rules_result, memory_snapshot, skills_snapshot = (
            self._build_system_prompt()
        )
        combined_warnings = (
            *rules_result.warnings,
            *memory_snapshot.warnings,
            *skills_snapshot.warnings,
        )
        prefix_hash = compute_prefix_hash(system_prompt, self._tool_specs)
        candidate = CompactionEvent(
            sequence=self.store.next_sequence(),
            summary=summary,
            compacted_through_sequence=plan.compacted_through_sequence,
            system_prompt=system_prompt,
            prefix_hash=prefix_hash,
            rule_files=rules_result.rule_files,
            memory_summary=memory_snapshot.summary_items,
            skill_names=skills_snapshot.skill_names,
            tokens_before=tokens_before,
            tokens_after=0,
        )
        projected_after = project_messages([*self.store.events, candidate])
        tokens_after = estimate_request_tokens(projected_after, self._tool_specs)
        if tokens_after >= tokens_before:
            return CompactionOutcome(
                status="skipped",
                tokens_before=tokens_before,
                tokens_after=tokens_after,
                reason="Summary is not shorter than existing context; skipped compaction.",
                not_shorter=True,
            )

        self.store.append(candidate.model_copy(update={"tokens_after": tokens_after}))
        self._last_context_warnings = combined_warnings
        return CompactionOutcome(
            status="compacted",
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            warnings=combined_warnings,
        )

    async def run_turn(self, user_text: str) -> AsyncIterator[HarnessEvent]:
        """执行一轮用户对话，直到模型给出最终回复、达到 max_steps 上限或被中断"""
        
        # 确保会话已经启动
        # 如果是新会话，就先写入第一条 SessionStartEvent，序号是 1
        # 如果是已有会话，它什么也不写
        self.ensure_started()
        
        # 仅在带工具的非子代理会话中注入 scratch_dir，子代理只读无需临时写入目录
        scratch_dir = (
            self.store.scratch_dir
            if self.registry.names() and self._session_kind != "subagent"
            else None
        )
        # 写入用户消息
        self.store.append(
            UserMessageEvent(
                sequence=self.store.next_sequence(),
                content=user_text,
                runtime_context=build_runtime_context(
                    self.workspace,
                    scratch_dir=scratch_dir,
                    scheduled_job=self._scheduled_job,
                ),
            )
        )

        # 累计这一轮用掉的 Token
        turn_usage = TokenUsage()
        # 本轮对话的死循环熔断计数器，每次用户新提问重新计数
        doom_loop = DoomLoopDetector()
        # 工具执行时需要的环境信息
        tool_ctx = ToolContext(
            workspace=self.workspace,
            shell_timeout_s=self.config.shell_timeout_s,
            max_output_chars=self.config.max_tool_output_chars,
            session_id=self.store.session_id,
            oimate_home=self.config.oimate_home,
        )
        # 步数循环（每轮最多尝试一次自动压缩，避免摘要失败或未缩短时后续步数重复空烧）
        auto_compact_attempted = False
        for step in range(1, self.config.max_steps + 1):
            # 把全部历史事件拼成消息列表，并在超阈值时自动压缩早期轮次
            messages = project_messages(self.store.events)
            compact_limit = int(self.config.context_window * self.config.compact_threshold)
            if (
                not auto_compact_attempted
                and compact_limit > 0
                and estimate_request_tokens(messages, self._tool_specs) > compact_limit
            ):
                auto_compact_attempted = True
                outcome = await self.compact(manual=False)
                if outcome.status == "compacted":
                    yield CompactionNoticeEvent(
                        status="compacted",
                        tokens_before=outcome.tokens_before,
                        tokens_after=outcome.tokens_after,
                        warnings=outcome.warnings,
                    )
                    messages = project_messages(self.store.events)
                elif outcome.status == "failed":
                    yield TurnErrorEvent(code="compaction_failed", message=outcome.reason)
                elif outcome.status == "skipped" and outcome.not_shorter:
                    yield CompactionNoticeEvent(
                        status="skipped",
                        tokens_before=outcome.tokens_before,
                        tokens_after=outcome.tokens_after,
                        reason=outcome.reason,
                    )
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
                    # 审批落库后立刻产出 ToolApprovalEvent，再执行工具并产出 _ToolStepOutcome
                    result_ev: _ToolStepOutcome | None = None
                    async for step_ev in self._execute_single_call(
                        call, tool_ctx, doom_loop, user_message=user_text
                    ):
                        if isinstance(step_ev, ToolApprovalEvent):
                            if step_ev.reviewer_usage is not None:
                                turn_usage = turn_usage + step_ev.reviewer_usage
                            yield step_ev
                        else:
                            result_ev = step_ev

                    assert result_ev is not None
                    completed_ids.add(call.id)

                    if result_ev.finish.subagent_usage is not None:
                        turn_usage = turn_usage + result_ev.finish.subagent_usage
                    yield result_ev.finish

                    if result_ev.doom_loop_reason is not None:
                        # 补齐同批次尚未执行的工具结果，确保每个 tool_call 严格成对可恢复
                        for tc in response.tool_calls:
                            if tc.id not in completed_ids:
                                skipped = self.store.append(
                                    ToolResultEvent(
                                        sequence=self.store.next_sequence(),
                                        call_id=tc.id,
                                        tool_name=tc.name,
                                        content=(
                                            "Skipped: turn stopped due to repeated identical "
                                            "tool failures (doom loop)."
                                        ),
                                        is_error=True,
                                        status="cancelled",
                                        duration_ms=0,
                                    )
                                )
                                yield ToolFinishEvent(
                                    call_id=skipped.call_id,
                                    tool_name=skipped.tool_name,
                                    content=skipped.content,
                                    is_error=True,
                                    status="cancelled",
                                    duration_ms=0,
                                )
                        err = ErrorEvent(
                            sequence=self.store.next_sequence(),
                            code="doom_loop",
                            message=result_ev.doom_loop_reason,
                        )
                        self.store.append(err)
                        yield TurnErrorEvent(code=err.code, message=err.message)
                        yield TurnDoneEvent(
                            steps=step,
                            usage=turn_usage,
                            stop_reason="doom_loop",
                        )
                        return

            # 用户在工具执行期间按 Ctrl+C 取消时补写结果，若子代理已消耗 Token 则一并落账
            except asyncio.CancelledError:
                for pending in response.tool_calls:
                    if pending.id not in completed_ids:
                        sub_usage: TokenUsage | None = None
                        sub_meta: dict[str, Any] | None = None
                        pending_tool = self.registry.get(pending.name)
                        consumer = (
                            getattr(pending_tool, "consume_cancelled_run", None)
                            if pending_tool is not None
                            else None
                        )
                        if callable(consumer):
                            recovered = consumer(pending.id)
                            if recovered is not None:
                                sub_usage, sub_meta = recovered
                        self.store.append(
                            ToolResultEvent(
                                sequence=self.store.next_sequence(),
                                call_id=pending.id,
                                tool_name=pending.name,
                                content="Tool execution cancelled by user.",
                                is_error=True,
                                status="cancelled",
                                duration_ms=0,
                                subagent_usage=sub_usage,
                                metadata=sub_meta,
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

    def _finalize_tool_result(
        self,
        *,
        call: ToolCall,
        doom_loop: DoomLoopDetector,
        content: str,
        is_error: bool,
        status: ToolStatus,
        duration_ms: int = 0,
        risk_level: RiskLevel | None = None,
        artifact_path: str | None = None,
        subagent_usage: TokenUsage | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> _ToolStepOutcome:
        """更新 Doom-Loop 状态、按需在当前结果末尾追加提示、写库并打包返回事件"""
        verdict = doom_loop.record(
            tool_name=call.name,
            arguments=call.arguments,
            is_error=is_error,
            risk_level=risk_level,
        )
        if verdict.hint is not None:
            content = content + verdict.hint

        ev = self.store.append(
            ToolResultEvent(
                sequence=self.store.next_sequence(),
                call_id=call.id,
                tool_name=call.name,
                content=content,
                is_error=is_error,
                status=status,
                duration_ms=duration_ms,
                artifact_path=artifact_path,
                subagent_usage=subagent_usage,
                metadata=metadata,
            )
        )
        doom_loop_reason: str | None = None
        if verdict.action == "stop":
            doom_loop_reason = (
                f"Stopped turn after {verdict.count} consecutive identical "
                f"failures on tool '{call.name}'."
            )
        sub_sid = (
            metadata.get("subagent_session_id")
            if isinstance(metadata, dict)
            and isinstance(metadata.get("subagent_session_id"), str)
            else None
        )
        sub_label = (
            metadata.get("subagent_label")
            if isinstance(metadata, dict) and isinstance(metadata.get("subagent_label"), str)
            else None
        )
        sub_steps = (
            metadata.get("subagent_steps")
            if isinstance(metadata, dict) and isinstance(metadata.get("subagent_steps"), int)
            else None
        )
        return _ToolStepOutcome(
            finish=ToolFinishEvent(
                call_id=ev.call_id,
                tool_name=ev.tool_name,
                content=ev.content,
                is_error=ev.is_error,
                status=ev.status,
                duration_ms=ev.duration_ms,
                artifact_path=ev.artifact_path,
                subagent_session_id=sub_sid,
                subagent_label=sub_label,
                subagent_steps=sub_steps,
                subagent_usage=ev.subagent_usage,
            ),
            doom_loop_reason=doom_loop_reason,
        )

    async def _execute_single_call(
        self,
        call: ToolCall,
        tool_ctx: ToolContext,
        doom_loop: DoomLoopDetector,
        *,
        user_message: str = "",
    ) -> AsyncIterator[ToolApprovalEvent | _ToolStepOutcome]:
        # 第1种情况：参数不合法
        if "__parse_error__" in call.arguments:
            msg = f"Error: invalid tool arguments: {call.arguments['__parse_error__']}"
            yield self._finalize_tool_result(
                call=call,
                doom_loop=doom_loop,
                content=msg,
                is_error=True,
                status="error",
            )
            return
        # 第2种情况：工具不存在
        tool = self.registry.get(call.name)
        if tool is None:
            msg = f"Error: unknown tool '{call.name}'."
            yield self._finalize_tool_result(
                call=call,
                doom_loop=doom_loop,
                content=msg,
                is_error=True,
                status="error",
            )
            return

        # 到这里，一定可以找到工具了
        # 写前必读与防陈旧检查放在审批之前，避免未读或文件已变时先弹窗打扰用户
        if call.name in ("write_file", "edit_file"):
            raw_path = call.arguments.get("path")
            # 如果是写文件或编辑文件，先检查这个文件是否已经被读过，且自上次读后没有被修改过
            # 如果没有读过，或者读过后文件被修改过，就拒绝执行
            if isinstance(raw_path, str) and raw_path.strip():
                block_reason = self._read_tracker.check_write(
                    call.name, raw_path, self.workspace
                )
                if block_reason is not None:
                    yield self._finalize_tool_result(
                        call=call,
                        doom_loop=doom_loop,
                        content=block_reason,
                        is_error=True,
                        status="error",
                        risk_level=tool.risk_level,
                    )
                    return

        # 审批完成后立刻落库并 yield，避免长耗时工具执行期间客户端状态卡在待确认
        decision = await self.gatekeeper.authorize(
            call_id=call.id,
            tool=tool,
            arguments=call.arguments,
            workspace=str(self.workspace),
            user_message=user_message,
        )
        self.store.append(
            ApprovalEvent(
                sequence=self.store.next_sequence(),
                call_id=call.id,
                tool_name=call.name,
                decision=decision.decision,
                reason=decision.reason,
                scope=decision.scope,
                reviewer_usage=decision.reviewer_usage,
            )
        )
        yield ToolApprovalEvent(
            call_id=call.id,
            tool_name=call.name,
            decision=decision.decision,
            reason=decision.reason,
            scope=decision.scope,
            reviewer_usage=decision.reviewer_usage,
        )

        # 被拒绝
        if not decision.permitted:
            content = f"Tool call denied ({decision.decision}): {decision.reason}"
            yield self._finalize_tool_result(
                call=call,
                doom_loop=doom_loop,
                content=content,
                is_error=True,
                status="denied",
                risk_level=tool.risk_level,
            )
            return

        # 执行工具（注入当前 call_id 供子代理建立父子调用追溯链）
        call_ctx = replace(tool_ctx, call_id=call.id)
        t0 = time.monotonic()
        raw_metadata: dict[str, Any] | None = None
        try:
            res = await tool.execute(call.arguments, call_ctx)
            content = res.content
            is_error = res.is_error
            status = res.status
            raw_metadata = res.metadata
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            content = f"Error executing tool '{call.name}': {exc}"
            is_error = True
            status = "error"
        duration_ms = int((time.monotonic() - t0) * 1000)

        # 子代理的用量与子会话引用无论成功或失败都必须提取落库，避免丢账与断链
        subagent_usage, cleaned_metadata = _extract_subagent_metadata(raw_metadata)

        # 透传成功工具的结构化元信息（如 read_file 快照、todo_write 清单）随事件落库
        result_metadata: dict[str, Any] | None = None
        if not is_error and status == "ok":
            if cleaned_metadata is not None:
                result_metadata = cleaned_metadata
            if call.name == "read_file" and cleaned_metadata is not None:
                self._read_tracker.record_read(cleaned_metadata)
            # 如果是写文件或编辑文件，记录写入的文件快照
            elif call.name in ("write_file", "edit_file"):
                raw_path = call.arguments.get("path")
                if isinstance(raw_path, str) and raw_path.strip():
                    snap = snapshot_written_file(raw_path, self.workspace)
                    if snap is not None:
                        result_metadata = snap
                        self._read_tracker.record_write(
                            snap, full_write=(call.name == "write_file")
                        )
        elif cleaned_metadata is not None and "subagent_session_id" in cleaned_metadata:
            result_metadata = cleaned_metadata

        # 非 read_file 工具的超长输出在写入事件前落盘，上下文仅保留首尾片段与文件路径
        artifact_path: str | None = None
        if call.name != "read_file" and len(content) > self.config.max_tool_output_chars:
            spilled = self.store.write_tool_output(call.id, content)
            artifact_path = str(spilled)
            content = _build_spilled_preview(
                content,
                spilled,
                self.config.max_tool_output_chars,
            )

        yield self._finalize_tool_result(
            call=call,
            doom_loop=doom_loop,
            content=content,
            is_error=is_error,
            status=status,
            duration_ms=duration_ms,
            risk_level=tool.risk_level,
            artifact_path=artifact_path,
            subagent_usage=subagent_usage,
            metadata=result_metadata,
        )


def _extract_subagent_metadata(
    raw_metadata: dict[str, Any] | None,
) -> tuple[TokenUsage | None, dict[str, Any] | None]:
    """从工具返回的 metadata 中拆出强类型 subagent_usage，避免在事件中重复存两份"""
    if raw_metadata is None or "subagent_usage" not in raw_metadata:
        return None, raw_metadata
    raw_usage = raw_metadata.get("subagent_usage")
    subagent_usage: TokenUsage | None = None
    if isinstance(raw_usage, TokenUsage):
        subagent_usage = raw_usage
    elif isinstance(raw_usage, dict):
        subagent_usage = TokenUsage.model_validate(raw_usage)
    cleaned = {k: v for k, v in raw_metadata.items() if k != "subagent_usage"}
    return subagent_usage, (cleaned or None)


def _build_spilled_preview(content: str, artifact_path: Path, max_chars: int) -> str:
    """将可保留的字符配额（max_chars 扣除省略提示后）按 40% 给开头、60% 给结尾截取首尾片段"""
    total = len(content)
    marker_template = (
        "\n\n... [output truncated: {total} chars total, {omitted} chars omitted; "
        "full output saved to {path}. "
        "Use grep or read_file (with start_line/end_line) to inspect.] ...\n\n"
    )
    probe_marker = marker_template.format(total=total, omitted=total, path=artifact_path)
    budget = max(0, max_chars - len(probe_marker))
    head_len = int(budget * 0.4)
    tail_len = budget - head_len
    if head_len == 0 and tail_len == 0:
        return marker_template.format(total=total, omitted=total, path=artifact_path).strip()
    head = content[:head_len] if head_len > 0 else ""
    tail = content[-tail_len:] if tail_len > 0 else ""
    omitted = max(0, total - len(head) - len(tail))
    marker = marker_template.format(total=total, omitted=omitted, path=artifact_path)
    return f"{head}{marker}{tail}"


@dataclass(frozen=True)
class _ToolStepOutcome:
    """单次工具调用执行结束后的结果，交由 run_turn 产出 finish 并检查熔断"""

    finish: ToolFinishEvent
    doom_loop_reason: str | None = None

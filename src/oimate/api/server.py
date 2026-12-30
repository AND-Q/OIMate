"""L3 HTTP+SSE 远程接入网关：向 OI 等客户端暴露会话管理、流式对话、异步审批与取消接口"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import re
import secrets
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import uvicorn
from fastapi import APIRouter, Body, Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator

from oimate.config import Config, PolicyConfig
from oimate.core.compaction import estimate_request_tokens
from oimate.core.context import (
    CHAT_SYSTEM_PROMPT,
    DEFAULT_SYSTEM_PROMPT,
    project_messages,
    tool_specs_from_registry,
)
from oimate.core.loop import (
    AgentLoop,
    CompactionNoticeEvent,
    ReasoningDeltaEvent,
    TextDeltaEvent,
    ToolApprovalEvent,
    ToolFinishEvent,
    ToolStartEvent,
    TurnDoneEvent,
    TurnErrorEvent,
)
from oimate.policy.gatekeeper import (
    ApprovalMode,
    ApprovalRequest,
    ApprovalResponse,
    Gatekeeper,
)
from oimate.policy.reviewer import AutoReviewer
from oimate.providers.base import ModelAdapter, TokenUsage, ToolSpec
from oimate.session.events import (
    AssistantMessageEvent,
    SessionEvent,
    SessionKind,
    SessionStartEvent,
    ToolResultEvent,
    UserMessageEvent,
)
from oimate.session.store import SessionStore, list_sessions
from oimate.storage.lock import SessionLockError
from oimate.tools.base import Tool, ToolRegistry

SessionMode = Literal["agent", "chat"]

_CHANNEL_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_TOOL_PREVIEW_LIMIT = 400
_SESSION_PREVIEW_LIMIT = 120


class CreateSessionRequest(BaseModel):
    """创建新云端会话的请求体"""

    mode: SessionMode = "agent"
    channel: str = Field(default="api", min_length=1, max_length=32)
    approval_mode: ApprovalMode | None = None

    @field_validator("channel")
    @classmethod
    def _validate_channel(cls, value: str) -> str:
        cleaned = value.strip()
        if not _CHANNEL_RE.match(cleaned):
            raise ValueError("channel must match ^[A-Za-z0-9_-]{1,32}$")
        return cleaned


class RunTurnRequest(BaseModel):
    """向指定会话发送一轮消息的请求体"""

    message: str = Field(min_length=1)
    approval_mode: ApprovalMode | None = None

    @field_validator("message")
    @classmethod
    def _validate_message(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("message must not be empty")
        return cleaned


class ApprovalSubmitRequest(BaseModel):
    """提交工具调用人工审批结果的请求体"""

    approved: bool


class ErrorDetail(BaseModel):
    """统一错误响应的错误体详情"""

    code: str
    message: str


class ErrorResponse(BaseModel):
    """所有非 2xx 接口返回的统一错误结构"""

    error: ErrorDetail


class UsagePayload(BaseModel):
    """归一化 Token 用量统计"""

    uncached_input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int
    prompt_tokens: int
    cache_hit_rate: float


class ContextStatusPayload(BaseModel):
    """当前会话活跃上下文窗口的 Token 估算与占用比例"""

    tokens: int
    window: int
    compact_threshold: float
    usage_ratio: float


class HealthResponse(BaseModel):
    """健康检查响应"""

    status: Literal["ok"]
    model: str
    workspace: str
    approval_mode: ApprovalMode
    tools_count: int
    context_window: int
    compact_threshold: float


class SessionSummaryItem(BaseModel):
    """会话列表中的单条摘要"""

    session_id: str
    mode: SessionMode
    channel: str | None
    session_kind: SessionKind
    workspace: str
    model: str
    created_at: str
    updated_at: str
    event_count: int
    preview: str


class SessionListResponse(BaseModel):
    """会话列表响应"""

    sessions: list[SessionSummaryItem]


class SessionCreatedResponse(BaseModel):
    """创建新会话成功后的响应"""

    session_id: str
    mode: SessionMode
    channel: str | None
    workspace: str
    model: str
    created_at: str
    prefix_hash: str
    approval_mode: ApprovalMode
    tool_names: list[str]


class TurnToolSummary(BaseModel):
    """历史轮次中的单次工具调用摘要"""

    call_id: str
    tool_name: str
    status: str
    is_error: bool
    duration_ms: int


class TurnHistoryItem(BaseModel):
    """会话详情中的单轮问答历史"""

    sequence: int
    created_at: str
    user_message: str
    assistant_message: str
    tools: list[TurnToolSummary]


class SessionDetailResponse(BaseModel):
    """单个会话详情与历史轮次响应"""

    session_id: str
    mode: SessionMode
    channel: str | None
    session_kind: SessionKind
    workspace: str
    model: str
    created_at: str
    updated_at: str
    prefix_hash: str
    approval_mode: ApprovalMode
    tool_names: list[str]
    usage: UsagePayload
    context: ContextStatusPayload
    turns: list[TurnHistoryItem]


class ApprovalSubmitResponse(BaseModel):
    """提交审批决定后的响应"""

    status: Literal["accepted"]
    approval_id: str
    approved: bool


class CancelTurnResponse(BaseModel):
    """主动取消当前轮次的响应"""

    status: Literal["cancelling", "idle"]
    session_id: str
    turn_id: str | None = None


class CompactSessionResponse(BaseModel):
    """手动触发上下文压缩的响应"""

    session_id: str
    status: Literal["compacted", "skipped", "failed"]
    tokens_before: int
    tokens_after: int
    reason: str
    not_shorter: bool
    warnings: list[str]
    prefix_hash: str
    context: ContextStatusPayload


@dataclass
class _PendingApproval:
    """记录挂起等待客户端响应的单次工具审批"""

    approval_id: str
    session_id: str
    call_id: str
    future: asyncio.Future[ApprovalResponse]


@dataclass
class _ActiveTurn:
    """记录单个会话当前正在执行中的对话轮次任务"""

    session_id: str
    turn_id: str
    task: asyncio.Task[None]
    cancel_requested: bool = False


def format_sse_event(event: str, data: dict[str, Any]) -> str:
    """将结构化事件编码为标准 Server-Sent Events 文本帧"""
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n"


def _usage_to_dict(usage: TokenUsage) -> dict[str, Any]:
    """将归一化 TokenUsage 序列化为客户端友好的字典"""
    return {
        "uncached_input_tokens": usage.uncached_input_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "output_tokens": usage.output_tokens,
        "prompt_tokens": usage.prompt_tokens,
        "cache_hit_rate": round(usage.cache_hit_rate, 4),
    }


def _truncate_text(text: str, limit: int) -> str:
    """将预览文本裁剪到指定字符上限并保留单行可读性"""
    cleaned = " ".join(text.strip().split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _extract_last_user_preview(events: Sequence[SessionEvent]) -> str:
    """从会话事件中提取最近一条用户消息的短摘要"""
    for ev in reversed(events):
        if isinstance(ev, UserMessageEvent):
            return _truncate_text(ev.content, _SESSION_PREVIEW_LIMIT)
    return ""


def _summarize_session_detail(
    events: Sequence[SessionEvent],
    *,
    default_approval_mode: ApprovalMode,
) -> dict[str, Any]:
    """将事件流汇总为客户端恢复展示所需的会话详情与历史轮次列表"""
    first = events[0]
    assert isinstance(first, SessionStartEvent)
    mode: SessionMode = "agent" if first.tool_names else "chat"
    total_usage = TokenUsage()
    turns: list[dict[str, Any]] = []
    current_turn: dict[str, Any] | None = None
    tool_index: dict[str, dict[str, Any]] = {}

    for ev in events[1:]:
        if isinstance(ev, UserMessageEvent):
            current_turn = {
                "sequence": ev.sequence,
                "created_at": ev.created_at,
                "user_message": ev.content,
                "assistant_message": "",
                "tools": [],
            }
            turns.append(current_turn)
            tool_index = {}
        elif isinstance(ev, AssistantMessageEvent):
            total_usage = total_usage + ev.usage
            if current_turn is None:
                continue
            if ev.content:
                if current_turn["assistant_message"]:
                    current_turn["assistant_message"] += "\n\n" + ev.content
                else:
                    current_turn["assistant_message"] = ev.content
            for tc in ev.tool_calls:
                item = {
                    "call_id": tc.id,
                    "tool_name": tc.name,
                    "status": "pending",
                    "is_error": False,
                    "duration_ms": 0,
                }
                current_turn["tools"].append(item)
                tool_index[tc.id] = item
        elif isinstance(ev, ToolResultEvent):
            if ev.subagent_usage is not None:
                total_usage = total_usage + ev.subagent_usage
            if current_turn is None:
                continue
            existing = tool_index.get(ev.call_id)
            if existing is not None:
                existing["status"] = ev.status
                existing["is_error"] = ev.is_error
                existing["duration_ms"] = ev.duration_ms
            else:
                current_turn["tools"].append(
                    {
                        "call_id": ev.call_id,
                        "tool_name": ev.tool_name,
                        "status": ev.status,
                        "is_error": ev.is_error,
                        "duration_ms": ev.duration_ms,
                    }
                )

    return {
        "session_id": first.session_id,
        "mode": mode,
        "channel": first.channel,
        "session_kind": first.session_kind,
        "workspace": first.workspace,
        "model": first.model,
        "created_at": first.created_at,
        "updated_at": events[-1].created_at,
        "prefix_hash": first.prefix_hash,
        "approval_mode": default_approval_mode,
        "tool_names": list(first.tool_names),
        "usage": _usage_to_dict(total_usage),
        "turns": turns,
    }


def _error_response(status_code: int, code: str, message: str) -> JSONResponse:
    """构造统一的 JSON 错误响应结构"""
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status_code,
    )


class ApiRuntime:
    """管理远程 API 会话执行、并发防重入、审批挂起字典与优雅取消"""

    def __init__(
        self,
        *,
        config: Config,
        workspace: Path,
        bearer_token: str,
        provider_factory: Callable[[Config], ModelAdapter],
        registry_factory: Callable[[Config], ToolRegistry],
        mcp_tools: Sequence[Tool] = (),
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.workspace = workspace.expanduser().resolve()
        self._bearer_token = bearer_token
        self._provider_factory = provider_factory
        self._registry_factory = registry_factory
        self._mcp_tools = tuple(mcp_tools)
        self._on_log = on_log
        self._active_turns: dict[str, _ActiveTurn] = {}
        self._pending_approvals: dict[str, _PendingApproval] = {}
        self._session_approval_modes: dict[str, ApprovalMode] = {}

    def verify_bearer(self, auth_header: str | None) -> bool:
        """常量时间校验 Authorization: Bearer <token> 请求头"""
        if not auth_header:
            return False
        prefix = "Bearer "
        if not auth_header.startswith(prefix):
            return False
        candidate = auth_header[len(prefix) :].strip()
        if not candidate:
            return False
        return hmac.compare_digest(candidate, self._bearer_token)

    def _build_registry(self, mode: SessionMode) -> ToolRegistry:
        """按会话模式构造工具注册表（chat 为空，agent 包含内置工具与共享 MCP 工具）"""
        if mode == "chat":
            return ToolRegistry()
        registry = self._registry_factory(self.config)
        for tool in self._mcp_tools:
            registry.register(tool)
        return registry

    def _context_status_dict(
        self,
        events: Sequence[SessionEvent],
        tool_specs: Sequence[ToolSpec],
    ) -> dict[str, Any]:
        """按与自动压缩一致的口径估算当前投影上下文 Token 数与窗口占用比"""
        tokens = estimate_request_tokens(project_messages(list(events)), tool_specs)
        window = self.config.context_window
        ratio = round(tokens / window, 4) if window > 0 else 0.0
        return {
            "tokens": tokens,
            "window": window,
            "compact_threshold": self.config.compact_threshold,
            "usage_ratio": ratio,
        }

    def health_payload(self) -> dict[str, Any]:
        """返回网关健康检查与运行元信息"""
        registry = self._build_registry("agent")
        return {
            "status": "ok",
            "model": self.config.model,
            "workspace": str(self.workspace),
            "approval_mode": self.config.policy.approval_mode,
            "tools_count": len(registry.all_sorted()),
            "context_window": self.config.context_window,
            "compact_threshold": self.config.compact_threshold,
        }

    def list_sessions_payload(
        self,
        *,
        limit: int = 20,
        channel: str | None = None,
        include_subagents: bool = False,
    ) -> dict[str, Any]:
        """按最近活跃倒序返回云端会话列表及摘要信息"""
        summaries = list_sessions(
            self.config.sessions_dir,
            include_subagents=include_subagents,
        )
        items: list[dict[str, Any]] = []
        for summary in summaries:
            if channel is not None and summary.channel != channel:
                continue
            mode: SessionMode = "agent"
            updated_at = summary.created_at
            preview = ""
            try:
                store = SessionStore.open(
                    self.config.sessions_dir,
                    summary.session_id,
                    lock=False,
                )
                first = store.events[0]
                if isinstance(first, SessionStartEvent):
                    mode = "agent" if first.tool_names else "chat"
                updated_at = store.events[-1].created_at
                preview = _extract_last_user_preview(store.events)
            except (FileNotFoundError, ValueError):
                pass
            items.append(
                {
                    "session_id": summary.session_id,
                    "mode": mode,
                    "channel": summary.channel,
                    "session_kind": summary.session_kind,
                    "workspace": summary.workspace,
                    "model": summary.model,
                    "created_at": summary.created_at,
                    "updated_at": updated_at,
                    "event_count": summary.event_count,
                    "preview": preview,
                }
            )
            if len(items) >= limit:
                break
        return {"sessions": items}

    def get_session_payload(self, session_id: str) -> dict[str, Any]:
        """无锁只读加载指定会话详情、历史轮次与当前上下文占用"""
        store = SessionStore.open(self.config.sessions_dir, session_id, lock=False)
        mode = self._session_approval_modes.get(
            session_id,
            self.config.policy.approval_mode,
        )
        detail = _summarize_session_detail(store.events, default_approval_mode=mode)
        registry = self._build_registry(detail["mode"])
        detail["context"] = self._context_status_dict(
            store.events,
            tool_specs_from_registry(registry),
        )
        return detail

    def create_session(self, req: CreateSessionRequest) -> dict[str, Any]:
        """创建新会话并冻结静态前缀写入 session_start 事件"""
        registry = self._build_registry(req.mode)
        provider = self._provider_factory(self.config)
        approval_mode = req.approval_mode or self.config.policy.approval_mode
        policy_cfg = PolicyConfig(
            approval_mode=approval_mode,
            allow_tools=list(self.config.policy.allow_tools),
            deny_tools=list(self.config.policy.deny_tools),
            deny_shell_patterns=list(self.config.policy.deny_shell_patterns),
        )
        gatekeeper = Gatekeeper(policy_cfg)
        store = SessionStore.create(
            self.config.sessions_dir,
            lock=True,
            lock_timeout=0.0,
            lock_owner="api",
        )
        try:
            system_prompt = (
                CHAT_SYSTEM_PROMPT if req.mode == "chat" else DEFAULT_SYSTEM_PROMPT
            )
            loop = AgentLoop(
                provider=provider,
                store=store,
                registry=registry,
                gatekeeper=gatekeeper,
                workspace=self.workspace,
                config=self.config,
                system_prompt=system_prompt,
                channel=req.channel,
            )
            start_event = loop.ensure_started()
            self._session_approval_modes[start_event.session_id] = approval_mode
            return {
                "session_id": start_event.session_id,
                "mode": req.mode,
                "channel": start_event.channel,
                "workspace": start_event.workspace,
                "model": start_event.model,
                "created_at": start_event.created_at,
                "prefix_hash": start_event.prefix_hash,
                "approval_mode": approval_mode,
                "tool_names": list(start_event.tool_names),
            }
        finally:
            store.close()

    def submit_approval(
        self,
        *,
        session_id: str,
        approval_id: str,
        approved: bool,
    ) -> tuple[int, dict[str, Any]]:
        """将客户端提交的审批决定回传给正在挂起等待的工具调用"""
        pending = self._pending_approvals.get(approval_id)
        if pending is None or pending.session_id != session_id:
            return 404, {
                "error": {
                    "code": "approval_not_found",
                    "message": (
                        f"Pending approval '{approval_id}' not found "
                        f"for session '{session_id}'."
                    ),
                }
            }
        if pending.future.done():
            return 409, {
                "error": {
                    "code": "approval_already_resolved",
                    "message": f"Approval '{approval_id}' has already been resolved.",
                }
            }
        decision: ApprovalResponse = "once" if approved else "deny"
        pending.future.set_result(decision)
        return 200, {
            "status": "accepted",
            "approval_id": approval_id,
            "approved": approved,
        }

    def cancel_session_turn(self, session_id: str) -> dict[str, Any]:
        """取消指定会话当前运行中的轮次任务"""
        active = self._active_turns.get(session_id)
        if active is None or active.task.done():
            return {"status": "idle", "session_id": session_id}
        active.cancel_requested = True
        for pending in list(self._pending_approvals.values()):
            if pending.session_id == session_id and not pending.future.done():
                pending.future.cancel()
        active.task.cancel()
        return {
            "status": "cancelling",
            "session_id": session_id,
            "turn_id": active.turn_id,
        }

    async def compact_session(self, session_id: str) -> dict[str, Any]:
        """手动触发指定会话的上下文压缩并返回压缩前后 Token 估算结果"""
        existing = self._active_turns.get(session_id)
        if existing is not None and not existing.task.done():
            raise _ApiError(
                409,
                "session_busy",
                f"Session '{session_id}' already has an active turn running.",
            )

        try:
            store = SessionStore.open(
                self.config.sessions_dir,
                session_id,
                lock=True,
                lock_timeout=0.0,
                lock_owner="api",
            )
        except FileNotFoundError as exc:
            raise _ApiError(
                404,
                "session_not_found",
                f"Session '{session_id}' was not found.",
            ) from exc
        except SessionLockError as exc:
            raise _ApiError(409, "session_locked", str(exc)) from exc
        except ValueError as exc:
            raise _ApiError(500, "session_corrupted", str(exc)) from exc

        try:
            first = store.events[0]
            assert isinstance(first, SessionStartEvent)
            session_mode: SessionMode = "agent" if first.tool_names else "chat"
            approval_mode = self._session_approval_modes.get(
                session_id,
                self.config.policy.approval_mode,
            )
            saved_ws = Path(first.workspace).expanduser()
            effective_ws = saved_ws.resolve() if saved_ws.is_dir() else self.workspace
            provider = self._provider_factory(self.config)
            registry = self._build_registry(session_mode)
            policy_cfg = PolicyConfig(
                approval_mode=approval_mode,
                allow_tools=list(self.config.policy.allow_tools),
                deny_tools=list(self.config.policy.deny_tools),
                deny_shell_patterns=list(self.config.policy.deny_shell_patterns),
            )
            gatekeeper = Gatekeeper(policy_cfg)
            system_prompt = (
                CHAT_SYSTEM_PROMPT if session_mode == "chat" else DEFAULT_SYSTEM_PROMPT
            )
            loop = AgentLoop(
                provider=provider,
                store=store,
                registry=registry,
                gatekeeper=gatekeeper,
                workspace=effective_ws,
                config=self.config,
                system_prompt=system_prompt,
                session_kind=first.session_kind,
                channel=first.channel,
            )
            outcome = await loop.compact(manual=True)
            return {
                "session_id": session_id,
                "status": outcome.status,
                "tokens_before": outcome.tokens_before,
                "tokens_after": outcome.tokens_after,
                "reason": outcome.reason,
                "not_shorter": outcome.not_shorter,
                "warnings": list(outcome.warnings),
                "prefix_hash": loop.active_prefix_hash(),
                "context": self._context_status_dict(
                    store.events,
                    tool_specs_from_registry(registry),
                ),
            }
        finally:
            store.close()

    async def shutdown(self) -> None:
        """优雅关闭网关时取消所有活跃轮次并等待会话锁释放"""
        tasks = [active.task for active in self._active_turns.values() if not active.task.done()]
        for pending in list(self._pending_approvals.values()):
            if not pending.future.done():
                pending.future.cancel()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def start_turn_stream(
        self,
        *,
        session_id: str,
        req: RunTurnRequest,
        request: Request,
    ) -> StreamingResponse | JSONResponse:
        """加锁打开会话并启动后台对话协程，返回实时推送 HarnessEvent 的 SSE 流"""
        existing = self._active_turns.get(session_id)
        if existing is not None and not existing.task.done():
            return _error_response(
                409,
                "session_busy",
                f"Session '{session_id}' already has an active turn running.",
            )

        try:
            store = SessionStore.open(
                self.config.sessions_dir,
                session_id,
                lock=True,
                lock_timeout=0.0,
                lock_owner="api",
            )
        except FileNotFoundError:
            return _error_response(
                404,
                "session_not_found",
                f"Session '{session_id}' was not found.",
            )
        except SessionLockError as exc:
            return _error_response(409, "session_locked", str(exc))
        except ValueError as exc:
            return _error_response(500, "session_corrupted", str(exc))

        first = store.events[0]
        assert isinstance(first, SessionStartEvent)
        session_mode: SessionMode = "agent" if first.tool_names else "chat"
        approval_mode = (
            req.approval_mode
            or self._session_approval_modes.get(session_id)
            or self.config.policy.approval_mode
        )
        self._session_approval_modes[session_id] = approval_mode

        saved_ws = Path(first.workspace).expanduser()
        effective_ws = saved_ws.resolve() if saved_ws.is_dir() else self.workspace
        provider = self._provider_factory(self.config)
        registry = self._build_registry(session_mode)
        tool_specs = tool_specs_from_registry(registry)
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        turn_id = f"turn_{secrets.token_hex(6)}"

        async def _approval_callback(approval_req: ApprovalRequest) -> ApprovalResponse:
            approval_id = f"apr_{secrets.token_hex(8)}"
            fut: asyncio.Future[ApprovalResponse] = asyncio.get_running_loop().create_future()
            pending = _PendingApproval(
                approval_id=approval_id,
                session_id=session_id,
                call_id=approval_req.call_id,
                future=fut,
            )
            self._pending_approvals[approval_id] = pending
            await queue.put(
                (
                    "approval_required",
                    {
                        "approval_id": approval_id,
                        "call_id": approval_req.call_id,
                        "tool_name": approval_req.tool_name,
                        "reason": approval_req.reason,
                        "reviewer_reason": approval_req.reviewer_reason,
                        "arguments": approval_req.arguments,
                        "timeout_s": self.config.api.approval_timeout_s,
                    },
                )
            )
            try:
                return await asyncio.wait_for(
                    fut,
                    timeout=float(self.config.api.approval_timeout_s),
                )
            except TimeoutError:
                return "deny"
            finally:
                self._pending_approvals.pop(approval_id, None)

        policy_cfg = PolicyConfig(
            approval_mode=approval_mode,
            allow_tools=list(self.config.policy.allow_tools),
            deny_tools=list(self.config.policy.deny_tools),
            deny_shell_patterns=list(self.config.policy.deny_shell_patterns),
        )
        reviewer = AutoReviewer(provider) if session_mode == "agent" else None
        gatekeeper = Gatekeeper(
            policy_cfg,
            approval_callback=_approval_callback,
            reviewer=reviewer,
        )
        system_prompt = (
            CHAT_SYSTEM_PROMPT if session_mode == "chat" else DEFAULT_SYSTEM_PROMPT
        )
        loop = AgentLoop(
            provider=provider,
            store=store,
            registry=registry,
            gatekeeper=gatekeeper,
            workspace=effective_ws,
            config=self.config,
            system_prompt=system_prompt,
            session_kind=first.session_kind,
            channel=first.channel,
        )

        async def _producer() -> None:
            try:
                await queue.put(
                    (
                        "turn_start",
                        {
                            "session_id": session_id,
                            "turn_id": turn_id,
                            "mode": session_mode,
                            "approval_mode": approval_mode,
                        },
                    )
                )
                async for event in loop.run_turn(req.message):
                    if isinstance(event, ReasoningDeltaEvent):
                        await queue.put(("reasoning_delta", {"text": event.text}))
                    elif isinstance(event, TextDeltaEvent):
                        await queue.put(("text_delta", {"text": event.text}))
                    elif isinstance(event, ToolStartEvent):
                        await queue.put(
                            (
                                "tool_start",
                                {
                                    "call_id": event.call_id,
                                    "tool_name": event.tool_name,
                                    "arguments": event.arguments,
                                },
                            )
                        )
                    elif isinstance(event, ToolApprovalEvent):
                        await queue.put(
                            (
                                "tool_approval",
                                {
                                    "call_id": event.call_id,
                                    "tool_name": event.tool_name,
                                    "decision": event.decision,
                                    "reason": event.reason,
                                    "scope": event.scope,
                                },
                            )
                        )
                    elif isinstance(event, ToolFinishEvent):
                        await queue.put(
                            (
                                "tool_finish",
                                {
                                    "call_id": event.call_id,
                                    "tool_name": event.tool_name,
                                    "status": event.status,
                                    "is_error": event.is_error,
                                    "duration_ms": event.duration_ms,
                                    "preview": _truncate_text(
                                        event.content, _TOOL_PREVIEW_LIMIT
                                    ),
                                    "artifact_path": event.artifact_path,
                                    "subagent_session_id": event.subagent_session_id,
                                    "subagent_label": event.subagent_label,
                                    "subagent_steps": event.subagent_steps,
                                },
                            )
                        )
                    elif isinstance(event, CompactionNoticeEvent):
                        await queue.put(
                            (
                                "compaction",
                                {
                                    "status": event.status,
                                    "tokens_before": event.tokens_before,
                                    "tokens_after": event.tokens_after,
                                    "reason": event.reason,
                                },
                            )
                        )
                    elif isinstance(event, TurnDoneEvent):
                        await queue.put(
                            (
                                "turn_done",
                                {
                                    "steps": event.steps,
                                    "stop_reason": event.stop_reason,
                                    "usage": _usage_to_dict(event.usage),
                                    "context": self._context_status_dict(
                                        store.events,
                                        tool_specs,
                                    ),
                                },
                            )
                        )
                    elif isinstance(event, TurnErrorEvent):
                        await queue.put(
                            ("error", {"code": event.code, "message": event.message})
                        )
            except asyncio.CancelledError:
                await queue.put(
                    (
                        "turn_cancelled",
                        {"session_id": session_id, "turn_id": turn_id},
                    )
                )
                raise
            except Exception as exc:
                await queue.put(
                    (
                        "error",
                        {"code": "internal_error", "message": str(exc)},
                    )
                )
            finally:
                for aid, pending in list(self._pending_approvals.items()):
                    if pending.session_id == session_id:
                        if not pending.future.done():
                            pending.future.cancel()
                        self._pending_approvals.pop(aid, None)
                current = self._active_turns.get(session_id)
                if current is not None and current.turn_id == turn_id:
                    self._active_turns.pop(session_id, None)
                store.close()
                await queue.put(None)

        producer_task = asyncio.create_task(_producer(), name=f"oimate-api-turn-{session_id}")
        self._active_turns[session_id] = _ActiveTurn(
            session_id=session_id,
            turn_id=turn_id,
            task=producer_task,
        )

        ping_interval = float(self.config.api.sse_ping_interval_s)

        async def _sse_stream() -> AsyncIterator[str]:
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=ping_interval)
                    except TimeoutError:
                        if await request.is_disconnected():
                            self.cancel_session_turn(session_id)
                            break
                        yield ": ping\n\n"
                        continue
                    if item is None:
                        break
                    event_name, payload = item
                    yield format_sse_event(event_name, payload)
            finally:
                if not producer_task.done():
                    self.cancel_session_turn(session_id)
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await producer_task

        return StreamingResponse(
            _sse_stream(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )


class _ApiError(Exception):
    """网关路由层统一业务错误，由 FastAPI 异常处理器转换为标准错误 JSON"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


_bearer_scheme = HTTPBearer(auto_error=False)


def create_api_app(runtime: ApiRuntime, *, enable_docs: bool = False) -> FastAPI:
    """构建带 Bearer Token 依赖注入鉴权与 8 个核心端点的 FastAPI 应用（默认关闭公网文档）"""
    app = FastAPI(
        title="OIMate API",
        version="0.1.0",
        description="OIMate 远程 Personal Agent HTTP + SSE 网关接口（所有 /v1/* 需 Bearer 鉴权）",
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )

    @app.exception_handler(_ApiError)
    async def _handle_api_error(_request: Request, exc: _ApiError) -> JSONResponse:
        return _error_response(exc.status_code, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return _error_response(422, "validation_error", str(exc))

    def _require_bearer(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> None:
        header = f"{credentials.scheme} {credentials.credentials}" if credentials else None
        if not runtime.verify_bearer(header):
            raise _ApiError(401, "unauthorized", "Missing or invalid Bearer token.")

    common_errors: dict[int | str, dict[str, Any]] = {
        401: {"model": ErrorResponse, "description": "Missing or invalid Bearer token"},
        422: {"model": ErrorResponse, "description": "Request validation error"},
    }
    router = APIRouter(
        prefix="/v1",
        dependencies=[Depends(_require_bearer)],
        responses=common_errors,
    )

    @router.get(
        "/health",
        tags=["system"],
        summary="Health check",
        response_model=HealthResponse,
    )
    async def health() -> JSONResponse:
        return JSONResponse(runtime.health_payload())

    @router.get(
        "/sessions",
        tags=["sessions"],
        summary="List sessions",
        response_model=SessionListResponse,
    )
    async def list_sessions_endpoint(
        limit: int = Query(default=20, ge=1, le=100),
        channel: str | None = Query(default=None),
        include_subagents: bool = Query(default=False),
    ) -> JSONResponse:
        cleaned_channel = channel.strip() or None if channel is not None else None
        return JSONResponse(
            runtime.list_sessions_payload(
                limit=limit,
                channel=cleaned_channel,
                include_subagents=include_subagents,
            )
        )

    @router.post(
        "/sessions",
        status_code=201,
        tags=["sessions"],
        summary="Create a new session",
        response_model=SessionCreatedResponse,
        responses={409: {"model": ErrorResponse, "description": "Session lock conflict"}},
    )
    async def create_session_endpoint(
        req: CreateSessionRequest | None = Body(default=None),
    ) -> JSONResponse:
        effective_req = req or CreateSessionRequest()
        try:
            payload = runtime.create_session(effective_req)
        except SessionLockError as exc:
            raise _ApiError(409, "session_locked", str(exc)) from exc
        return JSONResponse(payload, status_code=201)

    @router.get(
        "/sessions/{session_id}",
        tags=["sessions"],
        summary="Get session detail and turn history",
        response_model=SessionDetailResponse,
        responses={
            404: {"model": ErrorResponse, "description": "Session not found"},
            500: {"model": ErrorResponse, "description": "Corrupted session data"},
        },
    )
    async def get_session_endpoint(session_id: str) -> JSONResponse:
        try:
            payload = runtime.get_session_payload(session_id)
        except FileNotFoundError as exc:
            raise _ApiError(
                404,
                "session_not_found",
                f"Session '{session_id}' was not found.",
            ) from exc
        except ValueError as exc:
            raise _ApiError(500, "session_corrupted", str(exc)) from exc
        return JSONResponse(payload)

    @router.post(
        "/sessions/{session_id}/turns",
        tags=["turns"],
        summary="Send a user message and stream SSE events",
        responses={
            200: {
                "description": (
                    "Server-Sent Events stream (turn_start, reasoning_delta, text_delta, "
                    "tool_start, approval_required, tool_approval, tool_finish, compaction, "
                    "turn_done, turn_cancelled, error; plus ': ping' keepalive comments)"
                ),
                "content": {"text/event-stream": {"schema": {"type": "string"}}},
            },
            404: {"model": ErrorResponse, "description": "Session not found"},
            409: {"model": ErrorResponse, "description": "Session busy or externally locked"},
        },
    )
    async def run_turn_endpoint(
        session_id: str,
        req: RunTurnRequest,
        request: Request,
    ) -> Response:
        return runtime.start_turn_stream(
            session_id=session_id,
            req=req,
            request=request,
        )

    @router.post(
        "/sessions/{session_id}/approvals/{approval_id}",
        tags=["approvals"],
        summary="Approve or deny a pending tool call",
        response_model=ApprovalSubmitResponse,
        responses={
            404: {"model": ErrorResponse, "description": "Pending approval not found"},
            409: {"model": ErrorResponse, "description": "Approval already resolved"},
        },
    )
    async def submit_approval_endpoint(
        session_id: str,
        approval_id: str,
        req: ApprovalSubmitRequest,
    ) -> JSONResponse:
        status_code, payload = runtime.submit_approval(
            session_id=session_id,
            approval_id=approval_id,
            approved=req.approved,
        )
        return JSONResponse(payload, status_code=status_code)

    @router.post(
        "/sessions/{session_id}/cancel",
        tags=["turns"],
        summary="Cancel the active turn for a session",
        response_model=CancelTurnResponse,
    )
    async def cancel_turn_endpoint(session_id: str) -> JSONResponse:
        return JSONResponse(runtime.cancel_session_turn(session_id))

    @router.post(
        "/sessions/{session_id}/compact",
        tags=["sessions"],
        summary="Manually compact session context",
        response_model=CompactSessionResponse,
        responses={
            404: {"model": ErrorResponse, "description": "Session not found"},
            409: {"model": ErrorResponse, "description": "Session busy or externally locked"},
            500: {"model": ErrorResponse, "description": "Corrupted session data"},
        },
    )
    async def compact_session_endpoint(session_id: str) -> JSONResponse:
        return JSONResponse(await runtime.compact_session(session_id))

    app.include_router(router)
    return app


async def serve_api(
    runtime: ApiRuntime,
    *,
    stop_event: asyncio.Event | None = None,
    on_log: Callable[[str], None] | None = None,
) -> None:
    """在当前事件循环中启动 Uvicorn HTTP+SSE 服务，并响应 stop_event 优雅停机"""
    host = runtime.config.api.host or "127.0.0.1"
    port = runtime.config.api.port
    app = create_api_app(runtime)
    uv_config = uvicorn.Config(
        app=app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uv_config)
    # 交由外层 unified daemon 统一处理 SIGINT/SIGTERM，防止 uvicorn 覆盖信号处理器
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    stopper = stop_event or asyncio.Event()

    async def _watch_stop() -> None:
        await stopper.wait()
        server.should_exit = True

    watcher = asyncio.create_task(_watch_stop(), name="oimate-api-stop-watcher")
    if on_log is not None:
        on_log(f"[api] HTTP+SSE gateway listening on http://{host}:{port}")
    try:
        await server.serve()
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
        await runtime.shutdown()

"""L3 IM 通道网关与统一常驻后台服务（融合飞书对话、交互审批与 Cron 定时调度）"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from oimate.config import Config, PolicyConfig
from oimate.core.context import DEFAULT_SYSTEM_PROMPT
from oimate.core.cron import (
    CronJobConfig,
    CronRunner,
    CronRunRecord,
    load_cron_jobs,
)
from oimate.core.loop import (
    AgentLoop,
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
from oimate.providers.base import ModelAdapter, TokenUsage
from oimate.session.events import AssistantMessageEvent, SessionStartEvent, utc_now_iso
from oimate.session.lock import FileLock, SessionLockError, read_lock_holder
from oimate.session.store import SessionStore
from oimate.tools.base import Tool, ToolRegistry

# 配置缺失、凭证无效或双实例抢锁失败时的专用退出码（对应 sysexits EX_CONFIG），避免系统服务无限重启
EXIT_CONFIG_ERROR = 78

IM_STATE_FILENAME = "state.json"
DEFAULT_MAX_CARD_CHARS = 6_000
DEFAULT_DEDUP_LIMIT = 500
DEFAULT_STALE_MESSAGE_AGE_S = 300.0
PROGRESS_PATCH_INTERVAL_S = 1.0
APPROVAL_INLINE_LIMIT = 3_500

_AFFIRMATIVE_REPLIES = frozenset({"y", "yes", "ok", "allow", "允许", "同意", "批准", "通过"})
_NEGATIVE_REPLIES = frozenset({"n", "no", "deny", "reject", "拒绝", "不同意", "取消", "不通过"})
_FENCE_OPEN_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})([^\r\n]*)$")
_BACKTICK_RUN_RE = re.compile(r"`+")


class DaemonConfigError(RuntimeError):
    """常驻服务启动前的配置或独占锁错误，CLI 据此返回退出码 78 阻止重启风暴"""


def format_fenced_code(content: str, lang: str = "") -> str:
    """用比内容中最长连续反引号更长的围栏包裹文本，防止命令内容闭合代码块伪造审批卡片"""
    longest = 0
    for match in _BACKTICK_RUN_RE.finditer(content):
        longest = max(longest, len(match.group(0)))
    fence = "`" * max(3, longest + 1)
    body = content.rstrip("\n")
    return f"{fence}{lang}\n{body}\n{fence}" if body else f"{fence}{lang}\n{fence}"


def split_markdown_chunks(text: str, max_chars: int = DEFAULT_MAX_CARD_CHARS) -> list[str]:
    """按段落与代码块边界安全拆解超长 Markdown，拆在围栏内部时自动闭合并在下段重开"""
    cleaned = text.strip()
    if not cleaned:
        return [""]
    if max_chars <= 0 or len(cleaned) <= max_chars:
        return [cleaned]

    lines = cleaned.splitlines(keepends=True)
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0

    in_fence = False
    fence_char = "`"
    fence_len = 3
    fence_header = "```"

    def _update_fence_state(line: str) -> None:
        nonlocal in_fence, fence_char, fence_len, fence_header
        stripped = line.rstrip("\r\n")
        if not in_fence:
            m = _FENCE_OPEN_RE.match(stripped)
            if m:
                marker = m.group(2)
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                fence_header = f"{marker}{m.group(3)}"
        else:
            s = stripped.strip()
            if len(s) >= fence_len and set(s) == {fence_char}:
                in_fence = False

    def _flush() -> None:
        nonlocal buf, buf_len
        if not buf:
            return
        body = "".join(buf).rstrip()
        if in_fence:
            body = f"{body}\n{fence_char * fence_len}"
        chunks.append(body)
        if in_fence:
            reopen = f"{fence_header}\n"
            buf = [reopen]
            buf_len = len(reopen)
        else:
            buf = []
            buf_len = 0

    # 为代码块闭合围栏预留少量缓冲空间，保证每段长度严格可控
    reserve = 16
    safe_limit = max(64, max_chars - reserve)

    for line in lines:
        if len(line) > safe_limit:
            # 遇到超长单行先刷出已有缓存，再按安全长度硬切
            if buf and not (len(buf) == 1 and in_fence and buf[0] == f"{fence_header}\n"):
                _flush()
            pos = 0
            while pos < len(line):
                step = max(32, safe_limit - buf_len)
                part = line[pos : pos + step]
                buf.append(part)
                buf_len += len(part)
                pos += step
                if pos < len(line):
                    _flush()
            _update_fence_state(line)
            continue

        if (
            buf
            and buf_len + len(line) > safe_limit
            and not (len(buf) == 1 and in_fence and buf[0] == f"{fence_header}\n")
        ):
            _flush()

        buf.append(line)
        buf_len += len(line)
        _update_fence_state(line)

    if buf and not (len(buf) == 1 and in_fence and buf[0] == f"{fence_header}\n"):
        body = "".join(buf).rstrip()
        if in_fence:
            body = f"{body}\n{fence_char * fence_len}"
        if body:
            chunks.append(body)

    return chunks or [cleaned]


@dataclass(frozen=True)
class IncomingMessage:
    """通道层归一化后的入站消息结构，屏蔽不同 IM 平台的字段差异"""

    message_id: str
    chat_id: str
    chat_type: str
    sender_open_id: str
    sender_type: str
    msg_type: str
    text: str
    create_time_s: float | None = None
    channel_name: str = "feishu"


@dataclass(frozen=True)
class CardActionEvent:
    """用户在交互卡片上点击审批按钮后收到的回调事件"""

    approval_id: str
    decision: ApprovalResponse
    operator_open_id: str
    chat_id: str
    message_id: str


@dataclass(frozen=True)
class CardActionFeedback:
    """审批按钮回调的即时同步响应，在 3 秒内返回给 IM 平台更新卡片与 Toast"""

    accepted: bool
    toast_type: Literal["success", "info", "warning", "error"]
    toast_text: str
    updated_title: str | None = None
    updated_markdown: str | None = None
    updated_color: str = "grey"
    updated_footer: str = ""


class IMChannel(Protocol):
    """平台无关的 IM 通道最小协议，便于飞书真实实现与离线 Fake 测试复用"""

    name: str

    async def send_card(
        self,
        chat_id: str,
        *,
        title: str,
        markdown: str,
        color: str = "blue",
        footer: str = "",
    ) -> str:
        """发送一张 Markdown 交互卡片并返回消息 ID"""
        ...

    async def patch_card(
        self,
        message_id: str,
        *,
        title: str,
        markdown: str,
        color: str = "blue",
        footer: str = "",
    ) -> None:
        """原地更新已发送的交互卡片内容"""
        ...

    async def send_approval_card(
        self,
        chat_id: str,
        *,
        approval_id: str,
        title: str,
        markdown: str,
        footer: str = "",
    ) -> str:
        """发送带允许/拒绝按钮的橙色审批卡片并返回消息 ID"""
        ...

    async def update_approval_card(
        self,
        message_id: str,
        *,
        title: str,
        markdown: str,
        color: str = "grey",
        footer: str = "",
    ) -> None:
        """审批结算或超时后将审批卡片更新为终态（移除活动按钮）"""
        ...

    async def run(
        self,
        *,
        on_message: Callable[[IncomingMessage], Awaitable[None]],
        on_card_action: Callable[[CardActionEvent], CardActionFeedback],
        stop_event: asyncio.Event,
    ) -> None:
        """保持通道连接并分发入站消息与卡片回调，直到 stop_event 被触发"""
        ...


class ChatBinding(BaseModel):
    """单个 IM 聊天窗口持久化的会话绑定与审批模式覆盖"""

    session_id: str | None = None
    approval_mode: ApprovalMode | None = None
    updated_at: str = Field(default_factory=utc_now_iso)


class IMState(BaseModel):
    """~/.oimate/im/state.json 的持久化状态：聊天绑定、定时推送目标与已处理消息去重表"""

    default_notify_chat_id: str | None = None
    chats: dict[str, ChatBinding] = Field(default_factory=dict)
    seen_message_ids: list[str] = Field(default_factory=list)


class IMStateStore:
    """带跨进程文件锁与原子写回的 IM 状态账本（~/.oimate/im/state.json）"""

    def __init__(self, im_dir: Path, *, dedup_limit: int = DEFAULT_DEDUP_LIMIT) -> None:
        self.im_dir = im_dir
        self.state_path = im_dir / IM_STATE_FILENAME
        self._dedup_limit = dedup_limit
        self._lock_path = im_dir / ".locks" / "_im_state.lock"

    def _read_unlocked(self) -> IMState:
        if not self.state_path.is_file():
            return IMState()
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            return IMState.model_validate_json(raw)
        except Exception:
            return IMState()

    def _write_unlocked(self, state: IMState) -> None:
        self.im_dir.mkdir(parents=True, exist_ok=True)
        payload = state.model_dump_json(indent=2) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.im_dir,
                prefix=".im-state-",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp_path = Path(tmp.name)
            os.replace(tmp_path, self.state_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def _mutate[T](self, fn: Callable[[IMState], T]) -> T:
        lock = FileLock(self._lock_path, owner="im-state")
        lock.acquire(timeout=5.0)
        try:
            state = self._read_unlocked()
            result = fn(state)
            self._write_unlocked(state)
            return result
        finally:
            lock.release()

    def load(self) -> IMState:
        """读取当前状态快照"""
        return self._read_unlocked()

    def claim_message_id(self, message_id: str) -> bool:
        """登记入站消息 ID；首次见到返回 True 并落盘去重，重复消息返回 False"""
        if not message_id:
            return True

        def _claim(state: IMState) -> bool:
            if message_id in state.seen_message_ids:
                return False
            state.seen_message_ids.append(message_id)
            if len(state.seen_message_ids) > self._dedup_limit:
                state.seen_message_ids = state.seen_message_ids[-self._dedup_limit :]
            return True

        return self._mutate(_claim)

    def get_chat(self, chat_id: str) -> ChatBinding:
        """获取指定聊天窗的绑定记录，不存在时返回空绑定"""
        state = self._read_unlocked()
        return state.chats.get(chat_id, ChatBinding())

    def set_chat_session(self, chat_id: str, session_id: str) -> None:
        """更新聊天窗绑定的会话 ID"""

        def _set(state: IMState) -> None:
            binding = state.chats.get(chat_id, ChatBinding())
            binding.session_id = session_id
            binding.updated_at = utc_now_iso()
            state.chats[chat_id] = binding

        self._mutate(_set)

    def clear_chat_session(self, chat_id: str) -> None:
        """解绑聊天窗当前会话，下次发消息将开启新会话"""

        def _clear(state: IMState) -> None:
            binding = state.chats.get(chat_id, ChatBinding())
            binding.session_id = None
            binding.updated_at = utc_now_iso()
            state.chats[chat_id] = binding

        self._mutate(_clear)

    def set_chat_approval_mode(self, chat_id: str, mode: ApprovalMode) -> None:
        """记录聊天窗的审批模式覆盖（auto 或 manual）"""

        def _set(state: IMState) -> None:
            binding = state.chats.get(chat_id, ChatBinding())
            binding.approval_mode = mode
            binding.updated_at = utc_now_iso()
            state.chats[chat_id] = binding

        self._mutate(_set)

    def record_notify_chat(self, chat_id: str) -> None:
        """自动记住最近私聊的 chat_id 作为定时任务默认推送目标"""

        def _set(state: IMState) -> None:
            if state.default_notify_chat_id != chat_id:
                state.default_notify_chat_id = chat_id

        self._mutate(_set)

    def get_default_notify_chat_id(self) -> str | None:
        """返回已自动记忆的定时推送目标聊天窗 ID"""
        return self._read_unlocked().default_notify_chat_id


@dataclass
class _PendingApproval:
    """内存中的待审批条目，桥接 Gatekeeper 异步等待与飞书同步卡片回调/文字快车道"""

    approval_id: str
    chat_id: str
    requester_open_id: str
    message_id: str
    title: str
    markdown: str
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[ApprovalResponse]
    resolved: bool = False


def _resolve_future_if_pending(
    future: asyncio.Future[ApprovalResponse],
    decision: ApprovalResponse,
) -> None:
    if not future.done():
        future.set_result(decision)


def _format_usage_line(usage: TokenUsage) -> str:
    """格式化紧凑的 Token 与缓存命中率摘要，供卡片页脚与 /usage 展示"""
    prompt = usage.prompt_tokens
    if prompt > 0:
        rate = usage.cache_hit_rate * 100.0
        return (
            f"in={prompt:,} (cache {usage.cache_read_tokens:,}, {rate:.1f}%) · "
            f"out={usage.output_tokens:,}"
        )
    return f"in=0 · out={usage.output_tokens:,}"


def _compact_args_preview(arguments: dict[str, Any], limit: int = 100) -> str:
    """将工具参数压成单行简短摘要，用于进度卡片实时展示"""
    raw = json.dumps(arguments, ensure_ascii=False)
    one_line = " ".join(raw.split())
    return (one_line[:limit] + "...") if len(one_line) > limit else one_line


def _last_assistant_text(events: Sequence[Any]) -> str:
    """提取会话中最后一条非空助手正文，供定时推送与收尾兜底读取"""
    for ev in reversed(events):
        if isinstance(ev, AssistantMessageEvent) and ev.content.strip():
            return ev.content.strip()
    return ""


def _parse_approval_text_reply(text: str) -> ApprovalResponse | None:
    """解析用户在待审批期间发来的文字快捷回复（允许或拒绝）"""
    normalized = text.strip().lower()
    if normalized in _AFFIRMATIVE_REPLIES:
        return "once"
    if normalized in _NEGATIVE_REPLIES:
        return "deny"
    return None


class IMGateway:
    """平台无关的 IM 对话与审批大管家，按轮次加锁驱动 L2 AgentLoop"""

    def __init__(
        self,
        *,
        config: Config,
        channel: IMChannel,
        workspace: Path,
        provider_factory: Callable[[Config], ModelAdapter],
        registry_factory: Callable[[Config], ToolRegistry],
        mcp_tools: Sequence[Tool] = (),
        mcp_server_counts: dict[str, int] | None = None,
        state_store: IMStateStore | None = None,
        on_log: Callable[[str], None] | None = None,
        now_ts_fn: Callable[[], float] | None = None,
        stale_message_age_s: float = DEFAULT_STALE_MESSAGE_AGE_S,
        progress_interval_s: float = PROGRESS_PATCH_INTERVAL_S,
        max_card_chars: int = DEFAULT_MAX_CARD_CHARS,
    ) -> None:
        self.config = config
        self.channel = channel
        self.workspace = workspace.expanduser().resolve()
        self._provider_factory = provider_factory
        self._registry_factory = registry_factory
        self._mcp_tools = list(mcp_tools)
        self._mcp_server_counts = dict(mcp_server_counts or {})
        self.state_store = state_store or IMStateStore(config.im_dir)
        self._on_log = on_log
        self._now_ts = now_ts_fn or time.time
        self._stale_age_s = stale_message_age_s
        self._progress_interval_s = progress_interval_s
        self._max_card_chars = max_card_chars

        self._allowed_open_ids = frozenset(config.im.feishu.allowed_open_ids)
        self._chat_locks: dict[str, asyncio.Lock] = {}
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._approval_lock = threading.Lock()
        self._pending_approvals: dict[str, _PendingApproval] = {}

    def _log(self, msg: str) -> None:
        if self._on_log is not None:
            self._on_log(msg)

    def _chat_lock(self, chat_id: str) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_id] = lock
        return lock

    def _is_sender_allowed(self, open_id: str) -> bool:
        """白名单为空时默认放行私聊用户；配置了白名单时严格校验 open_id"""
        if not self._allowed_open_ids:
            return True
        return bool(open_id and open_id in self._allowed_open_ids)

    def _find_pending_approval_for_chat(
        self,
        chat_id: str,
        sender_open_id: str,
    ) -> _PendingApproval | None:
        with self._approval_lock:
            for entry in self._pending_approvals.values():
                if entry.resolved:
                    continue
                if entry.chat_id != chat_id:
                    continue
                if entry.requester_open_id and sender_open_id != entry.requester_open_id:
                    continue
                return entry
        return None

    def handle_card_action(self, event: CardActionEvent) -> CardActionFeedback:
        """同步处理审批按钮回调（纯内存操作，3 秒内必回），复检白名单、聊天窗与发起人"""
        if not self._is_sender_allowed(event.operator_open_id):
            return CardActionFeedback(
                accepted=False,
                toast_type="error",
                toast_text="无权限操作该审批",
            )

        with self._approval_lock:
            entry = self._pending_approvals.get(event.approval_id)
            if entry is None or entry.resolved:
                return CardActionFeedback(
                    accepted=False,
                    toast_type="info",
                    toast_text="该审批已处理或已过期",
                )
            if entry.chat_id and event.chat_id != entry.chat_id:
                return CardActionFeedback(
                    accepted=False,
                    toast_type="error",
                    toast_text="审批卡片与原对话窗口不匹配",
                )
            if entry.requester_open_id and event.operator_open_id != entry.requester_open_id:
                return CardActionFeedback(
                    accepted=False,
                    toast_type="error",
                    toast_text="仅发起该对话的用户可操作审批",
                )
            entry.resolved = True
            entry.loop.call_soon_threadsafe(
                _resolve_future_if_pending,
                entry.future,
                event.decision,
            )

        if event.decision == "once":
            return CardActionFeedback(
                accepted=True,
                toast_type="success",
                toast_text="已允许本次工具调用",
                updated_title="✅ 已允许本次调用",
                updated_markdown=entry.markdown,
                updated_color="green",
                updated_footer="操作人已确认允许",
            )
        return CardActionFeedback(
            accepted=True,
            toast_type="warning",
            toast_text="已拒绝本次工具调用",
            updated_title="❌ 已拒绝本次调用",
            updated_markdown=entry.markdown,
            updated_color="red",
            updated_footer="操作人已拒绝执行",
        )

    async def handle_message(self, msg: IncomingMessage) -> None:
        """处理单条入站消息：安全门禁、落盘去重、快车道审批/控制命令与 Agent 对话调度"""
        # 1. 忽略机器人自身消息，防自发自收死循环
        if msg.sender_type != "user":
            return
        # 2. 默认仅响应单聊（p2p），忽略群聊消息
        if msg.chat_type != "p2p":
            return
        # 3. 白名单门禁（未配置白名单时放行单聊）
        if not self._is_sender_allowed(msg.sender_open_id):
            self._log(f"[im] Ignored message from unauthorized open_id={msg.sender_open_id}")
            return
        # 4. 丢弃过旧的历史重推消息
        if (
            msg.create_time_s is not None
            and (self._now_ts() - msg.create_time_s) > self._stale_age_s
        ):
            self._log(f"[im] Ignored stale message {msg.message_id}")
            return
        # 5. 落盘去重，防止重连或重启后重复执行
        if not self.state_store.claim_message_id(msg.message_id):
            return

        # 6. 自动记住首次私聊窗口，供定时任务结果主动推送
        self.state_store.record_notify_chat(msg.chat_id)

        # 7. 非文本消息给友好提示
        if msg.msg_type != "text":
            await self.channel.send_card(
                msg.chat_id,
                title="暂不支持的消息类型",
                markdown=(
                    f"当前仅支持文字消息（收到类型：`{msg.msg_type}`）。\n"
                    "请直接发送文字指令，或输入 `/help` 查看可用命令。"
                ),
                color="yellow",
            )
            return

        text = msg.text.strip()
        if not text:
            return

        # 8. 快车道 #1：若该聊天窗存在待审批且用户回复了 y/n，绕过排队锁立刻结算
        pending = self._find_pending_approval_for_chat(msg.chat_id, msg.sender_open_id)
        if pending is not None:
            decision = _parse_approval_text_reply(text)
            if decision is not None:
                await self._resolve_approval_via_text(pending, decision)
                return

        # 9. 快车道 #2：不阻塞的控制与只读查询命令，即使当前正在执行轮次也能立即响应
        cmd_lower = text.split(maxsplit=1)[0].lower()
        if cmd_lower in ("/cancel", "/stop"):
            await self._handle_cancel(msg)
            return
        if cmd_lower == "/help":
            await self._handle_help(msg)
            return
        if cmd_lower == "/status":
            await self._handle_status(msg)
            return

        # 10. 其余命令与普通对话进入该聊天窗的串行队列，避免同窗口并发交错
        async with self._chat_lock(msg.chat_id):
            if cmd_lower == "/new":
                await self._handle_new(msg)
                return
            if cmd_lower == "/mode":
                await self._handle_mode(msg, text)
                return
            if cmd_lower == "/usage":
                await self._handle_usage(msg)
                return
            if cmd_lower == "/compact":
                await self._handle_compact(msg)
                return

            turn_task = asyncio.create_task(self._run_agent_turn(msg, text))
            self._active_tasks[msg.chat_id] = turn_task
            try:
                await turn_task
            except asyncio.CancelledError:
                pass
            finally:
                if self._active_tasks.get(msg.chat_id) is turn_task:
                    self._active_tasks.pop(msg.chat_id, None)

    async def _resolve_approval_via_text(
        self,
        entry: _PendingApproval,
        decision: ApprovalResponse,
    ) -> None:
        with self._approval_lock:
            if entry.resolved:
                return
            entry.resolved = True
            _resolve_future_if_pending(entry.future, decision)

        if decision == "once":
            title = "✅ 已允许本次调用"
            color = "green"
            footer = "已通过文字回复确认允许"
        else:
            title = "❌ 已拒绝本次调用"
            color = "red"
            footer = "已通过文字回复拒绝执行"
        with contextlib.suppress(Exception):
            await self.channel.update_approval_card(
                entry.message_id,
                title=title,
                markdown=entry.markdown,
                color=color,
                footer=footer,
            )

    async def _handle_cancel(self, msg: IncomingMessage) -> None:
        active = self._active_tasks.get(msg.chat_id)
        if active is None or active.done():
            await self.channel.send_card(
                msg.chat_id,
                title="当前没有进行中的任务",
                markdown="当前对话处于空闲状态，无需取消。",
                color="grey",
            )
            return
        # 直接同步取消在途任务，避免先解阻塞给 deny 导致模型在取消前多发起一次调用；
        # 若正挂起在审批等待中，_request_approval_in_chat 的 CancelledError 分支会自动更新审批卡片
        active.cancel()
        await self.channel.send_card(
            msg.chat_id,
            title="已请求取消当前任务",
            markdown="正在安全中止本轮执行并补全会话日志…",
            color="yellow",
        )

    async def _handle_help(self, msg: IncomingMessage) -> None:
        help_md = (
            "直接发消息即可与完整 Agent 模式下的 OIMate 对话"
            "（支持读写文件、命令、联网、记忆与定时任务）。\n\n"
            "**可用快捷命令**：\n"
            "- `/new`：开启全新会话（保留历史记录）\n"
            "- `/mode [auto|manual]`：查看或切换当前聊天窗的审批模式\n"
            "- `/status`：查看会话 ID、工作区、模型、定时任务数与你的 `open_id`\n"
            "- `/usage`：查看当前会话 Token 用量与缓存命中率\n"
            "- `/compact`：手动压缩当前会话上下文\n"
            "- `/cancel`：立即中止正在进行的这一轮任务\n"
            "- `/help`：显示本帮助"
        )
        await self.channel.send_card(
            msg.chat_id,
            title="OIMate 飞书助手帮助",
            markdown=help_md,
            color="blue",
        )

    async def _handle_status(self, msg: IncomingMessage) -> None:
        binding = self.state_store.get_chat(msg.chat_id)
        mode = binding.approval_mode or self.config.policy.approval_mode
        active = self._active_tasks.get(msg.chat_id)
        busy_str = "运行中" if (active is not None and not active.done()) else "空闲"
        try:
            jobs = load_cron_jobs(self.config.cron_dir)
            enabled_jobs = sum(1 for j in jobs if j.enabled)
            cron_desc = f"{enabled_jobs}/{len(jobs)} 个启用"
        except Exception:
            cron_desc = "jobs.toml 解析异常"
        mcp_desc = (
            ", ".join(f"{k}({v})" for k, v in sorted(self._mcp_server_counts.items()))
            if self._mcp_server_counts
            else "none"
        )
        whitelist_desc = (
            f"已开启（{len(self._allowed_open_ids)} 人）"
            if self._allowed_open_ids
            else "未限制（仅单聊 p2p）"
        )
        notify_target = (
            self.config.im.feishu.notify_chat_id
            or self.state_store.get_default_notify_chat_id()
            or "未设置"
        )
        md = (
            f"- **状态**：{busy_str}\n"
            f"- **当前会话**：`{binding.session_id or '尚未创建（下条消息自动新建）'}`\n"
            f"- **模型**：`{self.config.model}`\n"
            f"- **工作区**：`{self.workspace}`\n"
            f"- **审批模式**：`{mode}`\n"
            f"- **MCP 工具**：`{mcp_desc}`\n"
            f"- **定时任务**：{cron_desc}\n"
            f"- **白名单**：{whitelist_desc}\n"
            f"- **你的 `open_id`**：`{msg.sender_open_id}`\n"
            f"- **当前 `chat_id`**：`{msg.chat_id}`（定时推送目标：`{notify_target}`）"
        )
        await self.channel.send_card(
            msg.chat_id,
            title="OIMate 运行状态",
            markdown=md,
            color="blue",
            footer="如需开启白名单，可将上方 open_id 填入 config.toml 的 allowed_open_ids",
        )

    async def _handle_new(self, msg: IncomingMessage) -> None:
        self.state_store.clear_chat_session(msg.chat_id)
        await self.channel.send_card(
            msg.chat_id,
            title="已开启新会话",
            markdown=(
                "下一条消息将创建全新的会话上下文"
                "（旧会话记录仍保留在本地，可用 `oimate sessions` 查看）。"
            ),
            color="green",
        )

    async def _handle_mode(self, msg: IncomingMessage, text: str) -> None:
        parts = text.split()
        binding = self.state_store.get_chat(msg.chat_id)
        current = binding.approval_mode or self.config.policy.approval_mode
        if len(parts) == 1:
            await self.channel.send_card(
                msg.chat_id,
                title="审批模式",
                markdown=(
                    f"当前聊天窗审批模式为 **`{current}`**。\n"
                    "发送 `/mode auto`（低风险自动审查放行）或 "
                    "`/mode manual`（写/执行操作逐条确认）即可切换。"
                ),
                color="blue",
            )
            return
        target = parts[1].strip().lower()
        if target not in ("auto", "manual"):
            await self.channel.send_card(
                msg.chat_id,
                title="参数无效",
                markdown="仅支持 `/mode auto` 或 `/mode manual`。",
                color="yellow",
            )
            return
        self.state_store.set_chat_approval_mode(msg.chat_id, target)  # type: ignore[arg-type]
        await self.channel.send_card(
            msg.chat_id,
            title="审批模式已更新",
            markdown=f"当前聊天窗审批模式已切换为 **`{target}`**。",
            color="green",
        )

    async def _handle_usage(self, msg: IncomingMessage) -> None:
        binding = self.state_store.get_chat(msg.chat_id)
        if not binding.session_id:
            await self.channel.send_card(
                msg.chat_id,
                title="Token 用量",
                markdown="当前还没有活跃会话。",
                color="grey",
            )
            return
        try:
            store = SessionStore.open(self.config.sessions_dir, binding.session_id)
        except FileNotFoundError:
            await self.channel.send_card(
                msg.chat_id,
                title="Token 用量",
                markdown=f"会话 `{binding.session_id}` 在本地不存在，请发送 `/new` 开启新会话。",
                color="yellow",
            )
            return
        total = TokenUsage()
        turns = 0
        for ev in store.events:
            if isinstance(ev, AssistantMessageEvent):
                total = total + ev.usage
            elif ev.type == "approval" and ev.reviewer_usage is not None:
                total = total + ev.reviewer_usage
            elif ev.type == "tool_result" and ev.subagent_usage is not None:
                total = total + ev.subagent_usage
            elif ev.type == "user_message":
                turns += 1
        md = (
            f"- **会话 ID**：`{binding.session_id}`\n"
            f"- **轮次数**：{turns}\n"
            f"- **累计用量**：{_format_usage_line(total)}\n"
            f"- **总计 Token**：{total.total_tokens:,}"
        )
        await self.channel.send_card(
            msg.chat_id,
            title="当前会话 Token 用量",
            markdown=md,
            color="blue",
        )

    async def _handle_compact(self, msg: IncomingMessage) -> None:
        binding = self.state_store.get_chat(msg.chat_id)
        if not binding.session_id:
            await self.channel.send_card(
                msg.chat_id,
                title="上下文压缩",
                markdown="当前还没有活跃会话可压缩。",
                color="grey",
            )
            return
        try:
            with SessionStore.open(
                self.config.sessions_dir,
                binding.session_id,
                lock=True,
                lock_timeout=2.0,
                lock_owner=f"im:{self.channel.name}",
            ) as store:
                loop = self._build_agent_loop(
                    store=store,
                    approval_mode=binding.approval_mode or self.config.policy.approval_mode,
                    approval_callback=None,
                )
                outcome = await loop.compact(manual=True)
        except FileNotFoundError:
            await self.channel.send_card(
                msg.chat_id,
                title="上下文压缩失败",
                markdown=f"找不到会话 `{binding.session_id}`，请发 `/new` 开启新会话。",
                color="yellow",
            )
            return
        except SessionLockError as exc:
            await self.channel.send_card(
                msg.chat_id,
                title="会话正被占用",
                markdown=f"无法执行压缩：{exc}",
                color="yellow",
            )
            return

        if outcome.status == "compacted":
            await self.channel.send_card(
                msg.chat_id,
                title="上下文压缩完成",
                markdown=(
                    f"已将历史上下文从约 **{outcome.tokens_before:,}** tokens "
                    f"压缩至约 **{outcome.tokens_after:,}** tokens。"
                ),
                color="green",
            )
        else:
            await self.channel.send_card(
                msg.chat_id,
                title="上下文未压缩",
                markdown=outcome.reason or f"状态：{outcome.status}",
                color="yellow",
            )

    def _build_agent_loop(
        self,
        *,
        store: SessionStore,
        approval_mode: ApprovalMode,
        approval_callback: Callable[[ApprovalRequest], Awaitable[ApprovalResponse]] | None,
    ) -> AgentLoop:
        provider = self._provider_factory(self.config)
        base_registry = self._registry_factory(self.config)
        builtin_tools = base_registry.all_sorted()
        builtin_names = {tool.name for tool in builtin_tools}
        extra_unique = [tool for tool in self._mcp_tools if tool.name not in builtin_names]
        # 若恢复已有会话，尽量按历史工具集组装以复用 Prefix Cache
        if store.events and isinstance(store.events[0], SessionStartEvent):
            all_tools = [*builtin_tools, *extra_unique]
            all_map = {tool.name: tool for tool in all_tools}
            selected = [all_map[n] for n in store.events[0].tool_names if n in all_map]
            registry = ToolRegistry(selected) if selected else ToolRegistry(all_tools)
        else:
            registry = ToolRegistry([*builtin_tools, *extra_unique])

        policy = PolicyConfig(
            approval_mode=approval_mode,
            allow_tools=list(self.config.policy.allow_tools),
            deny_tools=list(self.config.policy.deny_tools),
            deny_shell_patterns=list(self.config.policy.deny_shell_patterns),
        )
        with_temp = getattr(provider, "with_temperature", None)
        reviewer_provider = with_temp(0.0) if callable(with_temp) else provider
        reviewer = AutoReviewer(reviewer_provider) if approval_mode == "auto" else None
        gatekeeper = Gatekeeper(policy, approval_callback=approval_callback, reviewer=reviewer)
        return AgentLoop(
            provider=provider,
            store=store,
            registry=registry,
            gatekeeper=gatekeeper,
            workspace=self.workspace,
            config=self.config,
            system_prompt=DEFAULT_SYSTEM_PROMPT,
            session_kind="interactive",
            channel=self.channel.name,
        )

    async def _request_approval_in_chat(
        self,
        *,
        chat_id: str,
        requester_open_id: str,
        req: ApprovalRequest,
    ) -> ApprovalResponse:
        """向飞书发送橙色审批卡片并挂起等待（按钮回调 / y-n 文字快车道 / 超时自动拒绝）"""
        approval_id = secrets.token_hex(6)
        raw_args = json.dumps(req.arguments, ensure_ascii=False, indent=2)
        timeout_s = self.config.im.approval_timeout_s

        # 若审批参数过长，先发送完整内容卡片防止截断导致用户盲批
        args_display: str
        if len(raw_args) > APPROVAL_INLINE_LIMIT:
            full_chunks = split_markdown_chunks(
                format_fenced_code(raw_args, "json"),
                max_chars=self._max_card_chars,
            )
            for idx, part in enumerate(full_chunks, start=1):
                await self.channel.send_card(
                    chat_id,
                    title=f"审批参数完整内容 ({idx}/{len(full_chunks)})",
                    markdown=f"工具 `{req.tool_name}` 的完整调用参数：\n\n{part}",
                    color="orange",
                )
            args_display = (
                f"参数较长（共 {len(raw_args):,} 字符），完整内容已在上方卡片发出，请核对后再确认。"
            )
        else:
            args_display = format_fenced_code(raw_args, "json")

        lines = [
            f"**工具**：`{req.tool_name}`",
            f"**原因**：{req.reason}",
        ]
        if req.reviewer_reason:
            lines.append(f"**自动审查意见**：{req.reviewer_reason}")
        lines.append(f"\n{args_display}")
        card_markdown = "\n".join(lines)
        footer = f"可点击下方按钮，或直接回复 y / n（{timeout_s} 秒内未回复将自动拒绝）"

        msg_id = await self.channel.send_approval_card(
            chat_id,
            approval_id=approval_id,
            title="⚠️ 工具执行需要审批",
            markdown=card_markdown,
            footer=footer,
        )

        running_loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalResponse] = running_loop.create_future()
        entry = _PendingApproval(
            approval_id=approval_id,
            chat_id=chat_id,
            requester_open_id=requester_open_id,
            message_id=msg_id,
            title="⚠️ 工具执行需要审批",
            markdown=card_markdown,
            loop=running_loop,
            future=future,
        )
        with self._approval_lock:
            self._pending_approvals[approval_id] = entry

        try:
            return await asyncio.wait_for(future, timeout=float(timeout_s))
        except TimeoutError:
            with self._approval_lock:
                entry.resolved = True
            with contextlib.suppress(Exception):
                await self.channel.update_approval_card(
                    msg_id,
                    title="⏱ 审批已超时（自动拒绝）",
                    markdown=card_markdown,
                    color="grey",
                    footer=f"超过 {timeout_s} 秒未收到回复，已按安全默认拒绝",
                )
            return "deny"
        except asyncio.CancelledError:
            with self._approval_lock:
                entry.resolved = True
            with contextlib.suppress(Exception):
                await self.channel.update_approval_card(
                    msg_id,
                    title="审批已取消",
                    markdown=card_markdown,
                    color="grey",
                    footer="本轮任务已中止",
                )
            raise
        finally:
            with self._approval_lock:
                self._pending_approvals.pop(approval_id, None)

    def _open_or_create_session_for_chat(self, chat_id: str) -> SessionStore:
        """按轮次加锁打开聊天窗绑定的会话；不存在或首次发言时自动创建新会话"""
        binding = self.state_store.get_chat(chat_id)
        owner = f"im:{self.channel.name}"
        if binding.session_id:
            try:
                return SessionStore.open(
                    self.config.sessions_dir,
                    binding.session_id,
                    lock=True,
                    lock_timeout=2.0,
                    lock_owner=owner,
                )
            except FileNotFoundError:
                self._log(
                    f"[im] Bound session '{binding.session_id}' missing on disk; creating new."
                )
        store = SessionStore.create(
            self.config.sessions_dir,
            lock=True,
            lock_owner=owner,
        )
        self.state_store.set_chat_session(chat_id, store.session_id)
        return store

    async def _run_agent_turn(self, msg: IncomingMessage, text: str) -> None:
        """执行单轮完整 Agent 对话：发进度卡片、节流原地刷新、处理审批、回传最终结果并释锁"""
        started_t = time.monotonic()
        card_msg_id = await self.channel.send_card(
            msg.chat_id,
            title="OIMate",
            markdown="⏳ 思考中…",
            color="blue",
        )

        try:
            store_cm = self._open_or_create_session_for_chat(msg.chat_id)
        except SessionLockError as exc:
            await self.channel.patch_card(
                card_msg_id,
                title="会话正被占用",
                markdown=(
                    f"当前会话正被其他入口占用，请稍后再试或发 `/new` 开启新会话。\n\n"
                    f"详情：`{exc}`"
                ),
                color="yellow",
            )
            return

        binding = self.state_store.get_chat(msg.chat_id)
        effective_mode = binding.approval_mode or self.config.policy.approval_mode

        async def _approve(req: ApprovalRequest) -> ApprovalResponse:
            return await self._request_approval_in_chat(
                chat_id=msg.chat_id,
                requester_open_id=msg.sender_open_id,
                req=req,
            )

        streamed_parts: list[str] = []
        tool_trace: list[str] = []
        turn_steps = 0
        turn_usage = TokenUsage()
        turn_error: str | None = None
        last_patch_t = 0.0
        last_patched_body = ""

        async def _maybe_patch(force: bool = False) -> None:
            nonlocal last_patch_t, last_patched_body
            now = time.monotonic()
            if not force and (now - last_patch_t) < self._progress_interval_s:
                return
            sections: list[str] = []
            if tool_trace:
                recent = tool_trace[-6:]
                sections.append("\n".join(recent))
            current_text = "".join(streamed_parts).strip()
            if current_text:
                preview = (
                    current_text[: self._max_card_chars - 400] + "\n\n…"
                    if len(current_text) > self._max_card_chars - 400
                    else current_text
                )
                sections.append(preview)
            body = "\n\n".join(sections) if sections else "⏳ 思考中…"
            if body == last_patched_body:
                return
            last_patch_t = now
            last_patched_body = body
            with contextlib.suppress(Exception):
                await self.channel.patch_card(
                    card_msg_id,
                    title="OIMate · 执行中",
                    markdown=body,
                    color="blue",
                )

        try:
            with store_cm as store:
                session_id = store.session_id
                events_before = len(store.events)
                loop = self._build_agent_loop(
                    store=store,
                    approval_mode=effective_mode,
                    approval_callback=_approve,
                )
                async for ev in loop.run_turn(text):
                    if isinstance(ev, TextDeltaEvent):
                        streamed_parts.append(ev.text)
                        await _maybe_patch(force=False)
                    elif isinstance(ev, ToolStartEvent):
                        # 进入新工具调用步骤时清空上一步预览文本，避免跨步正文粘连
                        streamed_parts.clear()
                        tool_trace.append(
                            f"⚙ `{ev.tool_name}` `{_compact_args_preview(ev.arguments)}`"
                        )
                        await _maybe_patch(force=True)
                    elif isinstance(ev, ToolApprovalEvent):
                        if ev.decision in ("deny", "ask_denied"):
                            tool_trace.append(f"✗ `{ev.tool_name}` ({ev.decision})")
                            await _maybe_patch(force=True)
                    elif isinstance(ev, ToolFinishEvent):
                        mark = "✓" if not ev.is_error else "✗"
                        tool_trace.append(
                            f"{mark} `{ev.tool_name}` ({ev.status}, {ev.duration_ms}ms)"
                        )
                        await _maybe_patch(force=True)
                    elif isinstance(ev, TurnDoneEvent):
                        turn_steps = ev.steps
                        turn_usage = ev.usage
                    elif isinstance(ev, TurnErrorEvent):
                        turn_error = f"{ev.code}: {ev.message}"

                # 仅提取本轮新增事件中的助手正文，避免本轮出错时误捞上一轮旧回答
                final_reply = (
                    _last_assistant_text(store.events[events_before:])
                    or "".join(streamed_parts).strip()
                )
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await self.channel.patch_card(
                    card_msg_id,
                    title="OIMate · 已取消",
                    markdown="本轮对话已中止，会话日志已安全补全。",
                    color="yellow",
                )
            raise
        except Exception as exc:
            self._log(f"[im] Agent turn failed for chat={msg.chat_id}: {exc}")
            with contextlib.suppress(Exception):
                await self.channel.patch_card(
                    card_msg_id,
                    title="OIMate · 执行出错",
                    markdown=f"处理消息时发生异常：\n\n{format_fenced_code(str(exc))}",
                    color="red",
                )
            return

        elapsed_s = time.monotonic() - started_t
        footer = (
            f"{turn_steps} steps · {elapsed_s:.1f}s · {_format_usage_line(turn_usage)} · "
            f"session {session_id}"
        )

        async def _patch_or_send(
            *,
            title: str,
            markdown: str,
            color: str,
            footer_text: str,
        ) -> None:
            try:
                await self.channel.patch_card(
                    card_msg_id,
                    title=title,
                    markdown=markdown,
                    color=color,
                    footer=footer_text,
                )
            except Exception as exc:
                self._log(f"[im] patch_card failed ({exc}); falling back to send_card.")
                await self.channel.send_card(
                    msg.chat_id,
                    title=title,
                    markdown=markdown,
                    color=color,
                    footer=footer_text,
                )

        if turn_error and not final_reply:
            await _patch_or_send(
                title="OIMate · 执行异常",
                markdown=f"执行未完成：`{turn_error}`",
                color="red",
                footer_text=footer,
            )
            return

        if not final_reply:
            final_reply = "（本轮执行已完成，但模型未返回正文内容。）"
        elif turn_error:
            final_reply = f"{final_reply}\n\n> ⚠️ 结束状态：`{turn_error}`"

        chunks = split_markdown_chunks(final_reply, max_chars=self._max_card_chars)
        total_parts = len(chunks)
        first_title = "OIMate" if total_parts == 1 else f"OIMate (1/{total_parts})"
        color = "red" if turn_error else "blue"
        await _patch_or_send(
            title=first_title,
            markdown=chunks[0],
            color=color,
            footer_text=footer if total_parts == 1 else f"续下条 (1/{total_parts})",
        )
        for idx in range(1, total_parts):
            is_last = idx == total_parts - 1
            await self.channel.send_card(
                msg.chat_id,
                title=f"OIMate ({idx + 1}/{total_parts})",
                markdown=chunks[idx],
                color=color,
                footer=footer if is_last else f"续下条 ({idx + 1}/{total_parts})",
            )

    async def notify_cron_result(self, job: CronJobConfig, record: CronRunRecord) -> None:
        """将定时任务执行结果主动推送到飞书聊天窗口（单个任务设 notify=false 时静默跳过）"""
        if not job.notify:
            return
        target_chat_id = (
            self.config.im.feishu.notify_chat_id or self.state_store.get_default_notify_chat_id()
        )
        if not target_chat_id:
            self._log(
                f"[im] Cron job '{job.name}' finished, but no notify_chat_id is set or learned yet "
                "(send a private message to the bot once to bind it automatically)."
            )
            return

        body = ""
        if record.session_id:
            with contextlib.suppress(Exception):
                store = SessionStore.open(self.config.sessions_dir, record.session_id)
                body = _last_assistant_text(store.events)
        if not body:
            body = record.summary or f"定时任务 `{job.name}` 执行结束（状态：`{record.status}`）。"

        if record.status == "ok":
            color = "green"
            icon = "✅"
        elif record.status == "skipped":
            color = "yellow"
            icon = "⏭️"
        else:
            color = "red"
            icon = "❌"

        footer_parts = [
            f"status={record.status}",
            f"{record.steps} steps",
            f"{record.duration_s:.1f}s",
        ]
        if record.session_id:
            footer_parts.append(f"session {record.session_id}")
        footer = " · ".join(footer_parts)

        chunks = split_markdown_chunks(body, max_chars=self._max_card_chars)
        total = len(chunks)
        for idx, part in enumerate(chunks, start=1):
            suffix = "" if total == 1 else f" ({idx}/{total})"
            await self.channel.send_card(
                target_chat_id,
                title=f"{icon} 定时任务：{job.name}{suffix}",
                markdown=part,
                color=color,
                footer=footer if idx == total else f"续下条 ({idx}/{total})",
            )


@contextlib.asynccontextmanager
async def _empty_mcp_tools(
    _config: Config,
    _workspace: Path,
) -> AsyncIterator[tuple[list[Tool], dict[str, int]]]:
    yield [], {}


async def run_unified_daemon(
    *,
    config: Config,
    workspace: Path,
    enable_im: bool,
    enable_cron: bool,
    use_mcp: bool,
    channel_factory: Callable[[Config], IMChannel] | None,
    provider_factory: Callable[[Config], ModelAdapter],
    registry_factory: Callable[[Config], ToolRegistry],
    enable_api: bool = False,
    api_server_factory: Callable[
        [Config, Path, str, Sequence[Tool], asyncio.Event, Callable[[str], None]],
        Awaitable[None],
    ]
    | None = None,
    cron_mcp_tools_factory: Callable[
        [Config, Path],
        contextlib.AbstractAsyncContextManager[list[Tool]],
    ]
    | None = None,
    gateway_mcp_factory: Callable[
        [Config, Path],
        contextlib.AbstractAsyncContextManager[tuple[list[Tool], dict[str, int]]],
    ]
    | None = None,
    on_log: Callable[[str], None] | None = None,
    stop_event: asyncio.Event | None = None,
    cron_now_fn: Callable[[], Any] | None = None,
    cron_max_sleep_s: float = 15.0,
) -> None:
    """运行统一常驻后台服务：单进程并发托管飞书 IM、HTTP+SSE API 与 CronRunner 定时调度"""

    def _log(msg: str) -> None:
        if on_log is not None:
            on_log(msg)

    if not enable_im and not enable_cron and not enable_api:
        raise DaemonConfigError(
            "IM, API, and cron are all disabled. Enable [im.feishu].enabled = true, "
            "[api].enabled = true in config.toml, or remove --no-cron."
        )

    resolved_ws = workspace.expanduser().resolve()
    if not resolved_ws.is_dir():
        raise DaemonConfigError(f"Workspace directory does not exist: {resolved_ws}")

    # 启动前一次性校验必填凭证，缺失时以退出码 78 退出避免系统服务循环重启
    try:
        config.resolve_api_key()
    except RuntimeError as exc:
        raise DaemonConfigError(str(exc)) from exc

    channel: IMChannel | None = None
    if enable_im:
        if channel_factory is None:
            raise DaemonConfigError("IM channel factory is not configured.")
        try:
            channel = channel_factory(config)
        except (RuntimeError, ValueError) as exc:
            raise DaemonConfigError(str(exc)) from exc

    api_token: str | None = None
    if enable_api:
        if api_server_factory is None:
            raise DaemonConfigError("API server factory is not configured.")
        try:
            api_token = config.api.resolve_token()
        except (RuntimeError, ValueError) as exc:
            raise DaemonConfigError(str(exc)) from exc

    stopper = stop_event or asyncio.Event()
    held_locks: list[FileLock] = []

    # 启动 MCP 之前先按启用资源分别独占锁：
    # enable_cron 持 cron/.locks/_daemon.lock（防与 oimate cron start 双开）
    # enable_im 持 im/.locks/_im_daemon.lock（防与 oimate serve --no-cron 双开）
    try:
        if enable_cron:
            cron_lock_path = config.cron_dir / ".locks" / "_daemon.lock"
            cron_lock = FileLock(cron_lock_path, owner="serve:cron")
            try:
                cron_lock.acquire(timeout=0.0)
            except SessionLockError as exc:
                holder = read_lock_holder(cron_lock_path)
                holder_desc = (
                    f" ({holder.format_brief()})" if holder and holder.format_brief() else ""
                )
                raise DaemonConfigError(
                    f"Another OIMate cron daemon is already running{holder_desc}."
                ) from exc
            held_locks.append(cron_lock)

        if enable_im:
            im_lock_path = config.im_dir / ".locks" / "_im_daemon.lock"
            im_lock = FileLock(im_lock_path, owner="serve:im")
            try:
                im_lock.acquire(timeout=0.0)
            except SessionLockError as exc:
                holder = read_lock_holder(im_lock_path)
                holder_desc = (
                    f" ({holder.format_brief()})" if holder and holder.format_brief() else ""
                )
                raise DaemonConfigError(
                    f"Another OIMate IM daemon is already running{holder_desc}."
                ) from exc
            held_locks.append(im_lock)

        if enable_api:
            api_lock_path = config.api_dir / ".locks" / "_api_daemon.lock"
            api_lock = FileLock(api_lock_path, owner="serve:api")
            try:
                api_lock.acquire(timeout=0.0)
            except SessionLockError as exc:
                holder = read_lock_holder(api_lock_path)
                holder_desc = (
                    f" ({holder.format_brief()})" if holder and holder.format_brief() else ""
                )
                raise DaemonConfigError(
                    f"Another OIMate API daemon is already running{holder_desc}."
                ) from exc
            held_locks.append(api_lock)

        mcp_cm = (
            gateway_mcp_factory(config, resolved_ws)
            if ((enable_im or enable_api) and use_mcp and gateway_mcp_factory is not None)
            else _empty_mcp_tools(config, resolved_ws)
        )

        async with mcp_cm as (mcp_tools, mcp_counts):
            gateway: IMGateway | None = None
            if enable_im and channel is not None:
                if not config.im.feishu.allowed_open_ids:
                    _log(
                        "Note: [im.feishu].allowed_open_ids is empty (p2p private chats allowed). "
                        "Verify app visibility in Feishu Admin, or send /status for your open_id."
                    )
                gateway = IMGateway(
                    config=config,
                    channel=channel,
                    workspace=resolved_ws,
                    provider_factory=provider_factory,
                    registry_factory=registry_factory,
                    mcp_tools=mcp_tools,
                    mcp_server_counts=mcp_counts,
                    on_log=_log,
                )

            tasks: list[asyncio.Task[None]] = []
            if gateway is not None and channel is not None:
                tasks.append(
                    asyncio.create_task(
                        channel.run(
                            on_message=gateway.handle_message,
                            on_card_action=gateway.handle_card_action,
                            stop_event=stopper,
                        ),
                        name="oimate-im",
                    )
                )

            if enable_cron:
                cron_runner = CronRunner(
                    config=config,
                    provider_factory=provider_factory,
                    registry_factory=registry_factory,
                    mcp_tools_factory=cron_mcp_tools_factory,
                )

                async def _run_cron() -> None:
                    await cron_runner.serve(
                        on_log=_log,
                        on_job_finish=(
                            gateway.notify_cron_result if gateway is not None else None
                        ),
                        stop_event=stopper,
                        now_fn=cron_now_fn,
                        max_sleep_s=cron_max_sleep_s,
                        acquire_daemon_lock=False,
                    )

                tasks.append(asyncio.create_task(_run_cron(), name="oimate-cron"))

            if enable_api and api_server_factory is not None and api_token is not None:
                tasks.append(
                    asyncio.create_task(
                        api_server_factory(
                            config,
                            resolved_ws,
                            api_token,
                            mcp_tools,
                            stopper,
                            _log,
                        ),
                        name="oimate-api",
                    )
                )

            mode_parts = []
            if enable_im:
                mode_parts.append(f"im={channel.name if channel else 'none'}")
            if enable_api:
                mode_parts.append(f"api={config.api.host or '127.0.0.1'}:{config.api.port}")
            if enable_cron:
                mode_parts.append("cron=on")
            _log(
                f"OIMate unified daemon started ({', '.join(mode_parts)}, "
                f"workspace={resolved_ws}). Press Ctrl+C to stop."
            )

            # 等待任一子任务异常退出或外部触发停止，随后干净收尾其余任务
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            stopper.set()
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exc = task.exception()
                if exc is not None and not isinstance(exc, asyncio.CancelledError):
                    raise exc
    finally:
        for lock in reversed(held_locks):
            lock.release()

"""飞书（Feishu / Lark）官方长连接通道适配器，属于 L3 交互层"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import re
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from oimate.gateway.daemon import (
    CardActionEvent,
    CardActionFeedback,
    DaemonConfigError,
    IncomingMessage,
)

# 飞书文本消息里 @ 提及占位符（如 @_user_1）的清洗正则
_FEISHU_AT_PLACEHOLDER_RE = re.compile(r"@_user_\d+\s*")
_LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(`+)(.+?)\1")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\r\n]+)\)")
_FEISHU_IMG_KEY_RE = re.compile(r"^img_[A-Za-z0-9_-]+$")


def _strip_lone_surrogates(text: str) -> str:
    """将孤立 UTF-16 代理字符替换为 U+FFFD，防止飞书接口 UTF-8 序列化失败"""
    return _LONE_SURROGATE_RE.sub("\ufffd", text)


def _rewrite_images_in_plain_segment(segment: str) -> str:
    """将普通文本段中的非飞书 img_key 图片语法降级为普通链接，防止飞书卡片报 230099/11310"""

    def _replace(match: re.Match[str]) -> str:
        alt = match.group(1)
        inner = match.group(2).strip()
        target = inner.split(None, 1)[0] if inner else ""
        if _FEISHU_IMG_KEY_RE.fullmatch(target):
            return match.group(0)
        label = alt.strip() or "image"
        return f"[{label}]({inner})"

    return _MD_IMAGE_RE.sub(_replace, segment)


def _rewrite_images_outside_inline_code(line: str) -> str:
    """保留单行反引号内代码原样，仅改写普通文本中的外部图片 Markdown"""
    if "![" not in line:
        return line
    parts: list[str] = []
    cursor = 0
    for match in _INLINE_CODE_RE.finditer(line):
        if match.start() > cursor:
            parts.append(_rewrite_images_in_plain_segment(line[cursor : match.start()]))
        parts.append(match.group(0))
        cursor = match.end()
    if cursor < len(line):
        parts.append(_rewrite_images_in_plain_segment(line[cursor:]))
    return "".join(parts)


def sanitize_feishu_markdown(text: str) -> str:
    """清洗飞书卡片 Markdown：跳过代码块（含未闭合围栏），将外链图片转为链接并清理孤立代理字符"""
    cleaned = _strip_lone_surrogates(text)
    if "![" not in cleaned:
        return cleaned

    out_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in cleaned.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if fence_char is None:
            open_match = _FENCE_OPEN_RE.match(stripped)
            if open_match is not None:
                marker = open_match.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                out_lines.append(line)
                continue
            out_lines.append(_rewrite_images_outside_inline_code(line))
        else:
            out_lines.append(line)
            close_candidate = stripped.strip()
            if (
                len(close_candidate) >= fence_len
                and set(close_candidate) == {fence_char}
            ):
                fence_char = None
                fence_len = 0
    return "".join(out_lines)


def build_markdown_card(
    *,
    title: str,
    markdown: str,
    color: str = "blue",
    footer: str = "",
) -> dict[str, Any]:
    """构造飞书 Schema 2.0 Markdown 交互卡片（开启 update_multi 支持原地 PATCH 刷新）"""
    safe_title = _strip_lone_surrogates(title)
    safe_markdown = sanitize_feishu_markdown(markdown)
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": safe_markdown,
        }
    ]
    if footer:
        safe_footer = sanitize_feishu_markdown(footer)
        elements.append(
            {
                "tag": "markdown",
                "content": f"<font color='grey'>{safe_footer}</font>",
            }
        )
    return {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "header": {
            "template": color,
            "title": {
                "tag": "plain_text",
                "content": safe_title,
            },
        },
        "body": {
            "elements": elements,
        },
    }


def build_approval_card(
    *,
    approval_id: str,
    title: str,
    markdown: str,
    footer: str = "",
) -> dict[str, Any]:
    """构造带「允许本次 / 拒绝」交互按钮的飞书 Schema 2.0 橙色审批卡片"""
    safe_title = _strip_lone_surrogates(title)
    safe_markdown = sanitize_feishu_markdown(markdown)
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": safe_markdown,
        },
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "small",
            "columns": [
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "✅ 允许本次"},
                            "type": "primary",
                            "value": {
                                "approval_id": approval_id,
                                "decision": "once",
                            },
                        }
                    ],
                },
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "❌ 拒绝"},
                            "type": "danger",
                            "value": {
                                "approval_id": approval_id,
                                "decision": "deny",
                            },
                        }
                    ],
                },
            ],
        },
    ]
    if footer:
        safe_footer = sanitize_feishu_markdown(footer)
        elements.append(
            {
                "tag": "markdown",
                "content": f"<font color='grey'>{safe_footer}</font>",
            }
        )
    return {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "header": {
            "template": "orange",
            "title": {
                "tag": "plain_text",
                "content": safe_title,
            },
        },
        "body": {
            "elements": elements,
        },
    }


def parse_feishu_message_event(data: Any) -> IncomingMessage | None:
    """将 lark-oapi 的 P2ImMessageReceiveV1 事件解析为平台无关的 IncomingMessage"""
    event = getattr(data, "event", None)
    if event is None:
        return None
    message = getattr(event, "message", None)
    sender = getattr(event, "sender", None)
    if message is None:
        return None

    message_id = str(getattr(message, "message_id", "") or "").strip()
    chat_id = str(getattr(message, "chat_id", "") or "").strip()
    if not chat_id:
        return None
    chat_type = str(getattr(message, "chat_type", "") or "").strip().lower()
    msg_type = str(getattr(message, "message_type", "") or "").strip().lower()

    sender_type = str(getattr(sender, "sender_type", "") or "user").strip().lower()
    sender_id_obj = getattr(sender, "sender_id", None)
    sender_open_id = str(getattr(sender_id_obj, "open_id", "") or "").strip()

    raw_content = str(getattr(message, "content", "") or "")
    text = ""
    if msg_type == "text":
        try:
            parsed = json.loads(raw_content) if raw_content else {}
            raw_text = parsed.get("text", "") if isinstance(parsed, dict) else ""
        except json.JSONDecodeError:
            raw_text = raw_content
        text = _FEISHU_AT_PLACEHOLDER_RE.sub("", str(raw_text)).strip()

    create_time_s: float | None = None
    raw_ts = getattr(message, "create_time", None)
    if raw_ts is not None:
        with contextlib.suppress(TypeError, ValueError):
            ts_val = float(raw_ts)
            # 飞书 create_time 通常为毫秒时间戳，兼容秒级时间戳
            create_time_s = ts_val / 1000.0 if ts_val > 1e11 else ts_val

    return IncomingMessage(
        message_id=message_id,
        chat_id=chat_id,
        chat_type=chat_type,
        sender_open_id=sender_open_id,
        sender_type=sender_type,
        msg_type=msg_type,
        text=text,
        create_time_s=create_time_s,
        channel_name="feishu",
    )


def parse_feishu_card_action(data: Any) -> CardActionEvent | None:
    """将 lark-oapi 的 P2CardActionTrigger 回调解析为 CardActionEvent"""
    event = getattr(data, "event", None)
    if event is None:
        return None
    action = getattr(event, "action", None)
    value = getattr(action, "value", None) if action is not None else None
    if not isinstance(value, dict):
        return None
    approval_id = str(value.get("approval_id", "") or "").strip()
    decision = str(value.get("decision", "") or "").strip()
    if not approval_id or decision not in ("once", "deny"):
        return None

    operator = getattr(event, "operator", None)
    operator_open_id = str(getattr(operator, "open_id", "") or "").strip()
    context = getattr(event, "context", None)
    chat_id = str(getattr(context, "open_chat_id", "") or "").strip()
    message_id = str(getattr(context, "open_message_id", "") or "").strip()

    return CardActionEvent(
        approval_id=approval_id,
        decision=decision,  # type: ignore[arg-type]
        operator_open_id=operator_open_id,
        chat_id=chat_id,
        message_id=message_id,
    )


def build_card_action_response_dict(feedback: CardActionFeedback) -> dict[str, Any]:
    """构造飞书 card.action.trigger 响应字典，支持 Toast 与原地替换卡片"""
    resp: dict[str, Any] = {
        "toast": {
            "type": feedback.toast_type,
            "content": feedback.toast_text,
        }
    }
    if (
        feedback.accepted
        and feedback.updated_title is not None
        and feedback.updated_markdown is not None
    ):
        resp["card"] = {
            "type": "raw",
            "data": build_markdown_card(
                title=feedback.updated_title,
                markdown=feedback.updated_markdown,
                color=feedback.updated_color,
                footer=feedback.updated_footer,
            ),
        }
    return resp


def _stop_ws_worker(
    ws_loop: asyncio.AbstractEventLoop,
    ws_client: Any,
    *,
    disconnect_timeout_s: float = 1.5,
) -> None:
    """停机时先禁用 SDK 自动重连，限时主动断开连接并排空私有事件循环残留任务"""
    if ws_client is not None:
        with contextlib.suppress(Exception):
            ws_client._auto_reconnect = False
    if ws_loop.is_closed():
        return

    async def _graceful_stop() -> None:
        try:
            disconnect = getattr(ws_client, "_disconnect", None)
            if callable(disconnect):
                try:
                    result = disconnect()
                    if asyncio.iscoroutine(result):
                        await asyncio.wait_for(result, timeout=disconnect_timeout_s)
                except Exception:
                    conn = getattr(ws_client, "_conn", None)
                    transport = getattr(conn, "transport", None)
                    abort = getattr(transport, "abort", None)
                    if callable(abort):
                        with contextlib.suppress(Exception):
                            abort()
            current = asyncio.current_task()
            pending = [
                t for t in asyncio.all_tasks(ws_loop) if t is not current and not t.done()
            ]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            ws_loop.stop()

    def _schedule() -> None:
        if ws_loop.is_closed():
            return
        ws_loop.create_task(_graceful_stop())

    with contextlib.suppress(RuntimeError):
        ws_loop.call_soon_threadsafe(_schedule)


def _drain_and_close_ws_loop(ws_loop: asyncio.AbstractEventLoop) -> None:
    """关闭私有事件循环前取消并排空残留协程，避免 Python 报未销毁任务警告"""
    try:
        if not ws_loop.is_closed():
            pending = [t for t in asyncio.all_tasks(ws_loop) if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                with contextlib.suppress(Exception):
                    ws_loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
    finally:
        with contextlib.suppress(Exception):
            ws_loop.close()


def _import_lark() -> Any:
    """延迟导入飞书官方 SDK，未安装时给出清晰的安装指引"""
    try:
        import lark_oapi as lark  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            "Feishu SDK 'lark-oapi' is not installed. Run `uv sync` to install dependencies."
        ) from exc
    return lark


class FeishuChannel:
    """基于官方 lark-oapi 长连接的飞书通道实现（线程隔离 + 接收循环自愈 + 卡片 2.0 PATCH）"""

    name = "feishu"

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        domain: Literal["feishu", "lark"] = "feishu",
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._domain = domain
        self._on_log = on_log
        self._api_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="oimate-feishu-api",
        )
        self._client: Any | None = None

    def _log(self, msg: str) -> None:
        if self._on_log is not None:
            self._on_log(msg)

    def _resolve_domain(self, lark: Any) -> str:
        if self._domain == "lark":
            return str(lark.LARK_DOMAIN)
        return str(lark.FEISHU_DOMAIN)

    def _get_api_client(self) -> Any:
        if self._client is None:
            lark = _import_lark()
            self._client = (
                lark.Client.builder()
                .app_id(self._app_id)
                .app_secret(self._app_secret)
                .domain(self._resolve_domain(lark))
                .log_level(lark.LogLevel.WARNING)
                .build()
            )
        return self._client

    def _send_interactive_sync(self, chat_id: str, card: dict[str, Any]) -> str:
        from lark_oapi.api.im.v1 import (  # type: ignore[import-untyped]
            CreateMessageRequest,
            CreateMessageRequestBody,
        )

        client = self._get_api_client()
        req = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("interactive")
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = client.im.v1.message.create(req)
        if not resp.success():
            raise RuntimeError(f"Feishu send_card failed (code={resp.code}): {resp.msg}")
        return str(getattr(resp.data, "message_id", "") or "")

    def _patch_interactive_sync(self, message_id: str, card: dict[str, Any]) -> None:
        from lark_oapi.api.im.v1 import (  # type: ignore[import-untyped]
            PatchMessageRequest,
            PatchMessageRequestBody,
        )

        client = self._get_api_client()
        req = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                PatchMessageRequestBody.builder()
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = client.im.v1.message.patch(req)
        if not resp.success():
            raise RuntimeError(f"Feishu patch_card failed (code={resp.code}): {resp.msg}")

    async def send_card(
        self,
        chat_id: str,
        *,
        title: str,
        markdown: str,
        color: str = "blue",
        footer: str = "",
    ) -> str:
        """异步发送 Markdown 交互卡片（在专用线程池调用 SDK，不阻塞主事件循环）"""
        card = build_markdown_card(title=title, markdown=markdown, color=color, footer=footer)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._api_executor,
            self._send_interactive_sync,
            chat_id,
            card,
        )

    async def patch_card(
        self,
        message_id: str,
        *,
        title: str,
        markdown: str,
        color: str = "blue",
        footer: str = "",
    ) -> None:
        """原地 PATCH 更新已发送的交互卡片内容"""
        card = build_markdown_card(title=title, markdown=markdown, color=color, footer=footer)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            self._api_executor,
            self._patch_interactive_sync,
            message_id,
            card,
        )

    async def send_approval_card(
        self,
        chat_id: str,
        *,
        approval_id: str,
        title: str,
        markdown: str,
        footer: str = "",
    ) -> str:
        """发送带允许/拒绝按钮的橙色审批卡片"""
        card = build_approval_card(
            approval_id=approval_id,
            title=title,
            markdown=markdown,
            footer=footer,
        )
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._api_executor,
            self._send_interactive_sync,
            chat_id,
            card,
        )

    async def update_approval_card(
        self,
        message_id: str,
        *,
        title: str,
        markdown: str,
        color: str = "grey",
        footer: str = "",
    ) -> None:
        """将审批卡片更新为终态卡片（移除按钮）"""
        card = build_markdown_card(title=title, markdown=markdown, color=color, footer=footer)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            self._api_executor,
            self._patch_interactive_sync,
            message_id,
            card,
        )

    async def run(
        self,
        *,
        on_message: Callable[[IncomingMessage], Awaitable[None]],
        on_card_action: Callable[[CardActionEvent], CardActionFeedback],
        stop_event: asyncio.Event,
    ) -> None:
        """在独立守护线程中运行飞书长连接，带接收循环异常监控与指数退避自愈重连"""
        lark = _import_lark()
        import lark_oapi.ws.client as ws_client_mod  # type: ignore[import-untyped]
        from lark_oapi.event.callback.model.p2_card_action_trigger import (  # type: ignore[import-untyped]
            P2CardActionTriggerResponse,
        )

        # 启动前先初始化 API 客户端并校验 lark-oapi 长连接所需内部接口兼容性
        if not hasattr(ws_client_mod, "loop") or not hasattr(lark.ws, "Client"):
            raise DaemonConfigError(
                "Installed 'lark-oapi' is incompatible with OIMate Feishu long-connection "
                "(requires lark-oapi>=1.9.0,<2)."
            )
        self._get_api_client()
        main_loop = asyncio.get_running_loop()
        inbound_tasks: set[asyncio.Task[None]] = set()
        domain_url = self._resolve_domain(lark)

        def _dispatch_message(data: Any) -> None:
            parsed = parse_feishu_message_event(data)
            if parsed is None:
                return

            def _schedule() -> None:
                async def _runner() -> None:
                    try:
                        await on_message(parsed)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self._log(f"[feishu] Unhandled error processing message: {exc}")

                task = asyncio.create_task(_runner())
                inbound_tasks.add(task)
                task.add_done_callback(inbound_tasks.discard)

            main_loop.call_soon_threadsafe(_schedule)

        def _dispatch_card_action(data: Any) -> Any:
            parsed = parse_feishu_card_action(data)
            if parsed is None:
                return P2CardActionTriggerResponse({})
            feedback = on_card_action(parsed)
            return P2CardActionTriggerResponse(build_card_action_response_dict(feedback))

        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(_dispatch_message)
            .register_p2_card_action_trigger(_dispatch_card_action)
            .build()
        )

        backoff_s = 2.0
        try:
            while not stop_event.is_set():
                attempt_started = time.monotonic()
                worker_done = asyncio.Event()
                worker_error: list[BaseException] = []
                worker_loop_holder: list[asyncio.AbstractEventLoop] = []
                worker_client_holder: list[Any] = []

                def _ws_thread_main(
                    _done: asyncio.Event = worker_done,
                    _err: list[BaseException] = worker_error,
                    _holder: list[asyncio.AbstractEventLoop] = worker_loop_holder,
                    _client_holder: list[Any] = worker_client_holder,
                ) -> None:
                    ws_loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(ws_loop)
                    _holder.append(ws_loop)
                    try:
                        # 替换 lark-oapi 模块级事件循环，避免与主 asyncio.run() 冲突
                        ws_client_mod.loop = ws_loop
                        ws_client = lark.ws.Client(
                            app_id=self._app_id,
                            app_secret=self._app_secret,
                            event_handler=event_handler,
                            log_level=lark.LogLevel.WARNING,
                            domain=domain_url,
                        )
                        _client_holder.append(ws_client)
                        if hasattr(ws_client, "on_reconnecting"):
                            ws_client.on_reconnecting = lambda: self._log(
                                "[feishu] WebSocket lost; SDK auto-reconnecting…"
                            )
                        if hasattr(ws_client, "on_reconnected"):
                            ws_client.on_reconnected = lambda: self._log(
                                "[feishu] WebSocket reconnected."
                            )
                        # 包裹接收循环：仅当内部重连彻底放弃或异常退出（_conn 为空）时才停循环重建，
                        # 避免 SDK 内部自动重连成功后旧协程退出误杀新连接
                        orig_recv = getattr(ws_client, "_receive_message_loop", None)
                        if callable(orig_recv):

                            async def _guarded_recv(*args: Any, **kwargs: Any) -> Any:
                                failed = False
                                try:
                                    return await orig_recv(*args, **kwargs)
                                except Exception as exc:
                                    failed = True
                                    _err.append(exc)
                                    raise
                                finally:
                                    if not stop_event.is_set() and (
                                        failed or getattr(ws_client, "_conn", None) is None
                                    ):
                                        ws_loop.stop()

                            ws_client._receive_message_loop = _guarded_recv  # type: ignore[method-assign]
                        ws_client.start()
                    except BaseException as exc:
                        _err.append(exc)
                    finally:
                        _drain_and_close_ws_loop(ws_loop)
                        main_loop.call_soon_threadsafe(_done.set)

                thread = threading.Thread(
                    target=_ws_thread_main,
                    name="oimate-feishu-ws",
                    daemon=True,
                )
                thread.start()
                self._log(
                    f"[feishu] Long-connection WebSocket started (domain={self._domain}, "
                    f"app_id={self._app_id})."
                )

                stop_wait = asyncio.create_task(stop_event.wait())
                done_wait = asyncio.create_task(worker_done.wait())
                try:
                    await asyncio.wait(
                        {stop_wait, done_wait},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    stop_wait.cancel()
                    done_wait.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stop_wait
                    with contextlib.suppress(asyncio.CancelledError):
                        await done_wait

                if stop_event.is_set():
                    if worker_loop_holder:
                        _stop_ws_worker(
                            worker_loop_holder[0],
                            worker_client_holder[0] if worker_client_holder else None,
                        )
                    await asyncio.to_thread(thread.join, 3.0)
                    break

                # 若连接健康存活超过 60 秒后才偶发断线，重置退避时间避免后续永远慢重连
                if (time.monotonic() - attempt_started) >= 60.0:
                    backoff_s = 2.0
                err_desc = str(worker_error[0]) if worker_error else "connection closed"
                self._log(
                    f"[feishu] WebSocket disconnected ({err_desc}); "
                    f"reconnecting in {backoff_s:.0f}s…"
                )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff_s)
                backoff_s = min(backoff_s * 2.0, 30.0)
        finally:
            if inbound_tasks:
                for task in list(inbound_tasks):
                    task.cancel()
                await asyncio.gather(*inbound_tasks, return_exceptions=True)
            self._api_executor.shutdown(wait=False, cancel_futures=True)

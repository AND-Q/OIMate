"""远程 HTTP+SSE 网关、鉴权、异步审批桥、取消与统一后台服务集成测试"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from oimate.api import ApiRuntime, create_api_app
from oimate.cli import build_default_registry, parse_args
from oimate.config import ApiConfig, Config, PolicyConfig, load_config
from oimate.gateway import DaemonConfigError, build_service_plan, run_unified_daemon
from oimate.providers.base import TokenUsage, ToolCall
from oimate.session.events import AssistantMessageEvent, CompactionEvent, ToolResultEvent
from oimate.session.store import SessionStore
from oimate.storage.lock import FileLock
from oimate.tools.base import ToolRegistry
from oimate.tools.filesystem import ReadFileTool
from oimate.tools.shell import ShellTool
from tests.mock_provider import MockModelAdapter, MockTurn

_TEST_TOKEN = "test-secret-api-token-0123456789"


def _auth_headers(token: str = _TEST_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _parse_sse_frames(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """将标准 SSE 响应文本解析为 (event_name, json_payload) 列表"""
    frames: list[tuple[str, dict[str, Any]]] = []
    event_name: str | None = None
    data_lines: list[str] = []
    for line in raw_text.splitlines():
        if not line:
            if event_name is not None and data_lines:
                frames.append((event_name, json.loads("\n".join(data_lines))))
            event_name = None
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
    if event_name is not None and data_lines:
        frames.append((event_name, json.loads("\n".join(data_lines))))
    return frames


async def _iter_asgi_sse(
    app: FastAPI,
    path: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """以真实逐帧异步方式消费 FastAPI SSE 响应，避免 httpx ASGITransport 整包缓冲死锁"""
    body_bytes = json.dumps(payload).encode("utf-8")
    raw_headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body_bytes)).encode("ascii")),
    ]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("ascii"), v.encode("utf-8")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 0),
        "server": ("test", 80),
    }

    sent_body = False
    disconnect_event = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    chunk_queue: asyncio.Queue[str | None] = asyncio.Queue()
    status_holder: dict[str, int] = {}

    async def send(message: dict[str, Any]) -> None:
        msg_type = message["type"]
        if msg_type == "http.response.start":
            status_holder["status"] = int(message["status"])
        elif msg_type == "http.response.body":
            chunk = message.get("body", b"")
            if chunk:
                await chunk_queue.put(chunk.decode("utf-8"))
            if not message.get("more_body", False):
                await chunk_queue.put(None)

    app_task = asyncio.create_task(app(scope, receive, send))
    buf = ""
    try:
        while True:
            chunk = await chunk_queue.get()
            if chunk is None:
                break
            buf += chunk
            while "\n\n" in buf:
                raw_frame, buf = buf.split("\n\n", 1)
                for ev_name, ev_data in _parse_sse_frames(raw_frame + "\n\n"):
                    yield ev_name, ev_data
        assert status_holder.get("status") == 200
    finally:
        disconnect_event.set()
        with contextlib.suppress(asyncio.CancelledError):
            await app_task


def _make_runtime(
    tmp_path: Path,
    turns: list[MockTurn],
    *,
    approval_mode: str = "auto",
    approval_timeout_s: float = 180.0,
) -> tuple[ApiRuntime, Config]:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    api_cfg = ApiConfig.model_construct(
        enabled=True,
        host="127.0.0.1",
        port=8765,
        token_env="OIMATE_API_TOKEN",
        approval_timeout_s=approval_timeout_s,  # type: ignore[arg-type]
        sse_ping_interval_s=5.0,
    )
    cfg = Config(
        oimate_home=home,
        model="mock-model",
        policy=PolicyConfig(approval_mode=approval_mode),  # type: ignore[arg-type]
        api=api_cfg,
    )
    provider = MockModelAdapter(turns)

    def _registry_factory(_cfg: Config) -> ToolRegistry:
        return ToolRegistry([ReadFileTool(), ShellTool()])

    runtime = ApiRuntime(
        config=cfg,
        workspace=ws,
        bearer_token=_TEST_TOKEN,
        provider_factory=lambda _c: provider,
        registry_factory=_registry_factory,
    )
    return runtime, cfg


def test_api_config_loading_and_env_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 [api] 配置段、环境变量覆盖与 Token 缺失报错"""
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        """
[api]
enabled = false
host = "127.0.0.1"
port = 9001
token_env = "CUSTOM_API_TOKEN"
approval_timeout_s = 120
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setenv("OIMATE_API_ENABLED", "true")
    monkeypatch.setenv("OIMATE_API_PORT", "9123")
    monkeypatch.delenv("CUSTOM_API_TOKEN", raising=False)

    cfg = load_config(oimate_home=home)
    assert cfg.api.enabled is True
    assert cfg.api.host == "127.0.0.1"
    assert cfg.api.port == 9123
    assert cfg.api.token_env == "CUSTOM_API_TOKEN"
    assert cfg.api.approval_timeout_s == 120

    with pytest.raises(RuntimeError, match="CUSTOM_API_TOKEN"):
        cfg.api.resolve_token()

    monkeypatch.setenv("CUSTOM_API_TOKEN", "my-token-xyz")
    assert cfg.api.resolve_token() == "my-token-xyz"


async def test_auth_and_health_endpoint(tmp_path: Path) -> None:
    """验证所有 /v1/* 接口强制校验 Bearer Token 及 /v1/health 响应内容"""
    runtime, _ = _make_runtime(tmp_path, [])
    app = create_api_app(runtime)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_no_auth = await client.get("/v1/health")
        assert r_no_auth.status_code == 401
        assert r_no_auth.json()["error"]["code"] == "unauthorized"

        r_bad = await client.get("/v1/health", headers=_auth_headers("wrong-token"))
        assert r_bad.status_code == 401

        r_ok = await client.get("/v1/health", headers=_auth_headers())
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["status"] == "ok"
        assert body["model"] == "mock-model"
        assert body["approval_mode"] == "auto"
        assert body["tools_count"] == 2
        assert body["context_window"] == runtime.config.context_window
        assert body["compact_threshold"] == runtime.config.compact_threshold

        # 默认关闭公网文档端点，避免泄露接口定义
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 404


async def test_session_lifecycle_chat_and_agent_sse_stream(tmp_path: Path) -> None:
    """验证新建 chat/agent 会话、SSE 全量事件流、列表过滤与历史详情还原"""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "note.txt").write_text("hello from server\n", encoding="utf-8")

    turns = [
        # Agent 会话第 1 步：思考 + 只读工具调用
        MockTurn(
            reasoning="Let me read note.txt.",
            tool_calls=[ToolCall(id="call_r1", name="read_file", arguments={"path": "note.txt"})],
            usage=TokenUsage(uncached_input_tokens=100, output_tokens=20),
        ),
        # Agent 会话第 2 步：最终回答（带缓存命中）
        MockTurn(
            content="File says: hello from server",
            usage=TokenUsage(uncached_input_tokens=30, cache_read_tokens=100, output_tokens=15),
        ),
        # Chat 会话纯文本回答
        MockTurn(
            content="Hi from pure chat mode!",
            usage=TokenUsage(uncached_input_tokens=40, output_tokens=10),
        ),
    ]
    runtime, _ = _make_runtime(tmp_path, turns)
    app = create_api_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. 创建 agent 会话（channel="oi"）
        r_agent = await client.post(
            "/v1/sessions",
            headers=_auth_headers(),
            json={"mode": "agent", "channel": "oi"},
        )
        assert r_agent.status_code == 201
        agent_sid = r_agent.json()["session_id"]
        assert r_agent.json()["mode"] == "agent"
        assert r_agent.json()["channel"] == "oi"
        assert set(r_agent.json()["tool_names"]) == {"read_file", "shell"}

        # 2. 发送一轮对话并校验 SSE 事件顺序与响应头
        r_turn = await client.post(
            f"/v1/sessions/{agent_sid}/turns",
            headers=_auth_headers(),
            json={"message": "Read note.txt for me"},
        )
        assert r_turn.status_code == 200
        assert "text/event-stream" in r_turn.headers["content-type"]
        assert r_turn.headers["cache-control"] == "no-cache, no-transform"
        assert r_turn.headers["x-accel-buffering"] == "no"

        frames = _parse_sse_frames(r_turn.text)
        names = [name for name, _ in frames]
        assert names[0] == "turn_start"
        assert "reasoning_delta" in names
        assert "tool_start" in names
        assert "tool_approval" in names
        assert "tool_finish" in names
        assert "text_delta" in names
        assert names[-1] == "turn_done"

        full_text = "".join(p["text"] for n, p in frames if n == "text_delta")
        assert full_text == "File says: hello from server"
        done_payload = frames[-1][1]
        assert done_payload["steps"] == 2
        assert done_payload["usage"]["cache_read_tokens"] == 100
        assert done_payload["usage"]["prompt_tokens"] == 230
        assert done_payload["context"]["window"] == runtime.config.context_window
        assert done_payload["context"]["compact_threshold"] == runtime.config.compact_threshold
        assert done_payload["context"]["tokens"] > 0
        assert 0.0 <= done_payload["context"]["usage_ratio"] <= 1.0

        # 3. 创建 chat 会话（验证空工具集）
        r_chat = await client.post(
            "/v1/sessions",
            headers=_auth_headers(),
            json={"mode": "chat", "channel": "web"},
        )
        assert r_chat.status_code == 201
        chat_sid = r_chat.json()["session_id"]
        assert r_chat.json()["tool_names"] == []

        r_chat_turn = await client.post(
            f"/v1/sessions/{chat_sid}/turns",
            headers=_auth_headers(),
            json={"message": "Hello"},
        )
        chat_frames = _parse_sse_frames(r_chat_turn.text)
        assert "".join(p["text"] for n, p in chat_frames if n == "text_delta") == (
            "Hi from pure chat mode!"
        )

        # 4. 列表接口按 channel 过滤
        r_list = await client.get("/v1/sessions?channel=oi", headers=_auth_headers())
        assert r_list.status_code == 200
        listed = r_list.json()["sessions"]
        assert len(listed) == 1
        assert listed[0]["session_id"] == agent_sid
        assert listed[0]["preview"] == "Read note.txt for me"

        # 5. 详情接口还原历史轮次与工具摘要
        r_detail = await client.get(f"/v1/sessions/{agent_sid}", headers=_auth_headers())
        assert r_detail.status_code == 200
        detail = r_detail.json()
        assert detail["mode"] == "agent"
        assert len(detail["turns"]) == 1
        assert detail["turns"][0]["user_message"] == "Read note.txt for me"
        assert detail["turns"][0]["assistant_message"] == "File says: hello from server"
        assert detail["turns"][0]["tools"][0]["tool_name"] == "read_file"
        assert detail["turns"][0]["tools"][0]["status"] == "ok"
        assert detail["context"] == done_payload["context"]


async def test_manual_approval_bridge_approve_and_deny(tmp_path: Path) -> None:
    """验证人工审批挂起推 approval_required、远程批准执行、远程拒绝写 denied 与并发 409"""
    turns = [
        # Turn 1：批准执行 shell
        MockTurn(
            tool_calls=[
                ToolCall(id="call_sh1", name="shell", arguments={"command": "echo approved_ok"})
            ],
            usage=TokenUsage(uncached_input_tokens=50, output_tokens=15),
        ),
        MockTurn(
            content="Shell ran!",
            usage=TokenUsage(uncached_input_tokens=60, output_tokens=8),
        ),
        # Turn 2：拒绝执行 shell
        MockTurn(
            tool_calls=[
                ToolCall(id="call_sh2", name="shell", arguments={"command": "echo should_not_run"})
            ],
            usage=TokenUsage(uncached_input_tokens=65, output_tokens=15),
        ),
        MockTurn(content="Understood, skipped.", usage=TokenUsage(uncached_input_tokens=70)),
    ]
    runtime, _ = _make_runtime(tmp_path, turns, approval_mode="manual")
    app = create_api_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_create = await client.post("/v1/sessions", headers=_auth_headers())
        assert r_create.status_code == 201
        sid = r_create.json()["session_id"]

        async def _run_and_decide(message: str, approved: bool) -> list[tuple[str, dict[str, Any]]]:
            events: list[tuple[str, dict[str, Any]]] = []
            async for ev_name, payload in _iter_asgi_sse(
                app,
                f"/v1/sessions/{sid}/turns",
                {"message": message},
                headers=_auth_headers(),
            ):
                events.append((ev_name, payload))
                if ev_name == "approval_required":
                    aid = payload["approval_id"]
                    # 同会话并发重入返回 409
                    r_busy = await client.post(
                        f"/v1/sessions/{sid}/turns",
                        headers=_auth_headers(),
                        json={"message": "concurrent"},
                    )
                    assert r_busy.status_code == 409
                    assert r_busy.json()["error"]["code"] == "session_busy"
                    # 提交审批结果
                    r_apr = await client.post(
                        f"/v1/sessions/{sid}/approvals/{aid}",
                        headers=_auth_headers(),
                        json={"approved": approved},
                    )
                    assert r_apr.status_code == 200
                    assert r_apr.json()["approved"] is approved
            return events

        # 第一次：批准
        ev_ok = await _run_and_decide("Run echo", approved=True)
        approval_ev = next(p for n, p in ev_ok if n == "tool_approval")
        finish_ev = next(p for n, p in ev_ok if n == "tool_finish")
        assert approval_ev["decision"] == "ask_approved"
        assert finish_ev["status"] == "ok"
        assert "approved_ok" in finish_ev["preview"]

        # 第二次：拒绝
        ev_deny = await _run_and_decide("Run echo again", approved=False)
        approval_ev2 = next(p for n, p in ev_deny if n == "tool_approval")
        finish_ev2 = next(p for n, p in ev_deny if n == "tool_finish")
        assert approval_ev2["decision"] == "ask_denied"
        assert finish_ev2["status"] == "denied"

        # 未知 approval_id 返回 404
        r_missing = await client.post(
            f"/v1/sessions/{sid}/approvals/apr_nonexistent",
            headers=_auth_headers(),
            json={"approved": True},
        )
        assert r_missing.status_code == 404


async def test_approval_timeout_auto_denies_and_releases_lock(tmp_path: Path) -> None:
    """验证人工审批超时后自动按拒绝处理并正常收尾释放会话锁"""
    turns = [
        MockTurn(
            tool_calls=[
                ToolCall(id="call_to", name="shell", arguments={"command": "echo timeout"})
            ],
        ),
        MockTurn(content="Timed out, skipped."),
    ]
    runtime, _ = _make_runtime(tmp_path, turns, approval_mode="manual", approval_timeout_s=0.05)
    app = create_api_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        sid = (await client.post("/v1/sessions", headers=_auth_headers())).json()["session_id"]
        events = [
            item
            async for item in _iter_asgi_sse(
                app,
                f"/v1/sessions/{sid}/turns",
                {"message": "Run shell"},
                headers=_auth_headers(),
            )
        ]
        assert any(n == "approval_required" for n, _ in events)
        approval_ev = next(p for n, p in events if n == "tool_approval")
        finish_ev = next(p for n, p in events if n == "tool_finish")
        assert approval_ev["decision"] == "ask_denied"
        assert finish_ev["status"] == "denied"
        assert events[-1][0] == "turn_done"


async def test_cancel_while_waiting_approval_preserves_event_pairing(tmp_path: Path) -> None:
    """验证等待审批期间调用 /cancel 能优雅终止并补写配对 cancelled tool_result，后续可继续对话"""
    turns = [
        MockTurn(
            tool_calls=[ToolCall(id="call_wait", name="shell", arguments={"command": "echo hi"})],
            usage=TokenUsage(uncached_input_tokens=50, output_tokens=10),
        ),
        # 取消后的下一轮对话
        MockTurn(content="Recovered cleanly!", usage=TokenUsage(uncached_input_tokens=80)),
    ]
    runtime, cfg = _make_runtime(tmp_path, turns, approval_mode="manual")
    app = create_api_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        sid = (await client.post("/v1/sessions", headers=_auth_headers())).json()["session_id"]

        seen: list[str] = []
        async for ev_name, _payload in _iter_asgi_sse(
            app,
            f"/v1/sessions/{sid}/turns",
            {"message": "Run shell"},
            headers=_auth_headers(),
        ):
            seen.append(ev_name)
            if ev_name == "approval_required":
                r_cancel = await client.post(
                    f"/v1/sessions/{sid}/cancel",
                    headers=_auth_headers(),
                )
                assert r_cancel.status_code == 200
                assert r_cancel.json()["status"] == "cancelling"

        assert "approval_required" in seen

        # 验证持久化日志中 tool_call 与 tool_result 严格成对（cancelled）
        store = SessionStore.open(cfg.sessions_dir, sid, lock=False)
        call_ids = [
            tc.id
            for ev in store.events
            if isinstance(ev, AssistantMessageEvent)
            for tc in ev.tool_calls
        ]
        result_map = {
            ev.call_id: ev for ev in store.events if isinstance(ev, ToolResultEvent)
        }
        assert call_ids == ["call_wait"]
        assert "call_wait" in result_map
        assert result_map["call_wait"].status == "cancelled"

        # 验证锁已释放且会话可以继续下一轮对话
        r_next = await client.post(
            f"/v1/sessions/{sid}/turns",
            headers=_auth_headers(),
            json={"message": "Still alive?"},
        )
        assert r_next.status_code == 200
        frames = _parse_sse_frames(r_next.text)
        assert "".join(p["text"] for n, p in frames if n == "text_delta") == "Recovered cleanly!"


async def test_session_external_lock_returns_409(tmp_path: Path) -> None:
    """验证会话被 CLI 或其他进程持锁时，API 立即返回 409 session_locked"""
    runtime, cfg = _make_runtime(tmp_path, [MockTurn(content="ok")])
    app = create_api_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        sid = (await client.post("/v1/sessions", headers=_auth_headers())).json()["session_id"]

        with SessionStore.open(cfg.sessions_dir, sid, lock=True, lock_owner="cli"):
            r_locked = await client.post(
                f"/v1/sessions/{sid}/turns",
                headers=_auth_headers(),
                json={"message": "hello"},
            )
            assert r_locked.status_code == 409
            assert r_locked.json()["error"]["code"] == "session_locked"


async def test_manual_compact_endpoint_compacted_skipped_and_conflict(tmp_path: Path) -> None:
    """验证 /compact 支持跳过短会话、成功压缩长对话、404 未知会话与 409 锁冲突"""
    long_reply = "A" * 900
    summary_text = (
        "## Goal\nTest manual API compaction.\n\n"
        "## Completed\n- Replied to earlier turns.\n\n"
        "## Key Files\n- none\n\n"
        "## Next Steps\n- Continue conversation."
    )
    turns = [
        MockTurn(
            content=long_reply,
            usage=TokenUsage(uncached_input_tokens=600, output_tokens=200),
        ),
        MockTurn(
            content=long_reply,
            usage=TokenUsage(uncached_input_tokens=1500, output_tokens=200),
        ),
        MockTurn(
            content=long_reply,
            usage=TokenUsage(uncached_input_tokens=2400, output_tokens=200),
        ),
        MockTurn(
            content=summary_text,
            usage=TokenUsage(uncached_input_tokens=3000, output_tokens=80),
        ),
    ]
    runtime, cfg = _make_runtime(tmp_path, turns)
    app = create_api_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. 不存在的会话返回 404
        r_missing = await client.post(
            "/v1/sessions/nonexistent/compact",
            headers=_auth_headers(),
        )
        assert r_missing.status_code == 404
        assert r_missing.json()["error"]["code"] == "session_not_found"

        # 2. 新建空会话立即压缩返回 skipped
        sid = (
            await client.post(
                "/v1/sessions",
                headers=_auth_headers(),
                json={"mode": "chat", "channel": "oi"},
            )
        ).json()["session_id"]
        r_skip = await client.post(f"/v1/sessions/{sid}/compact", headers=_auth_headers())
        assert r_skip.status_code == 200
        assert r_skip.json()["status"] == "skipped"

        # 3. 聊满 3 轮较长对话后手动压缩成功并落库 CompactionEvent
        for idx in range(3):
            r_turn = await client.post(
                f"/v1/sessions/{sid}/turns",
                headers=_auth_headers(),
                json={"message": f"Turn {idx + 1}: " + ("hello " * 80)},
            )
            assert r_turn.status_code == 200

        # 外部持锁时返回 409
        with SessionStore.open(cfg.sessions_dir, sid, lock=True, lock_owner="cli"):
            r_locked = await client.post(f"/v1/sessions/{sid}/compact", headers=_auth_headers())
            assert r_locked.status_code == 409
            assert r_locked.json()["error"]["code"] == "session_locked"

        r_ok = await client.post(f"/v1/sessions/{sid}/compact", headers=_auth_headers())
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["status"] == "compacted"
        assert body["tokens_before"] > body["tokens_after"] > 0
        assert body["prefix_hash"]
        assert body["context"]["tokens"] == body["tokens_after"]
        assert body["context"]["window"] == runtime.config.context_window
        assert body["context"]["compact_threshold"] == runtime.config.compact_threshold
        assert body["context"]["usage_ratio"] == round(
            body["tokens_after"] / runtime.config.context_window, 4
        )

        # 压缩后查询会话详情，context.tokens 与刚压缩后的估算完全一致
        detail_after = (await client.get(f"/v1/sessions/{sid}", headers=_auth_headers())).json()
        assert detail_after["context"] == body["context"]

        store = SessionStore.open(cfg.sessions_dir, sid, lock=False)
        assert any(isinstance(ev, CompactionEvent) for ev in store.events)


async def test_unified_daemon_api_preflight_lock_and_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 run_unified_daemon 对 API 令牌预检、独占锁冲突与仅 API 模式的正常启停"""
    ws = tmp_path / "ws"
    ws.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("OPENAI_API_KEY", "test-model-key")
    monkeypatch.delenv("OIMATE_API_TOKEN", raising=False)

    cfg = Config(
        oimate_home=home,
        api=ApiConfig(enabled=True, host="127.0.0.1", port=8765),
    )

    started_tokens: list[str] = []

    async def _fake_api_server(
        _cfg: Config,
        _ws: Path,
        token: str,
        _mcp: Any,
        stopper: asyncio.Event,
        _log: Any,
    ) -> None:
        started_tokens.append(token)
        stopper.set()

    # 1. 缺少 OIMATE_API_TOKEN 触发 DaemonConfigError（退出码 78）
    with pytest.raises(DaemonConfigError, match="OIMATE_API_TOKEN"):
        await run_unified_daemon(
            config=cfg,
            workspace=ws,
            enable_im=False,
            enable_cron=False,
            enable_api=True,
            use_mcp=False,
            channel_factory=None,
            api_server_factory=_fake_api_server,
            provider_factory=lambda _c: MockModelAdapter([]),
            registry_factory=build_default_registry,
        )

    monkeypatch.setenv("OIMATE_API_TOKEN", "daemon-token-999")

    # 2. 独占锁已被占用时拒绝双开
    lock_path = cfg.api_dir / ".locks" / "_api_daemon.lock"
    external_lock = FileLock(lock_path, owner="other:api")
    external_lock.acquire(timeout=0.0)
    try:
        with pytest.raises(DaemonConfigError, match="API daemon is already running"):
            await run_unified_daemon(
                config=cfg,
                workspace=ws,
                enable_im=False,
                enable_cron=False,
                enable_api=True,
                use_mcp=False,
                channel_factory=None,
                api_server_factory=_fake_api_server,
                provider_factory=lambda _c: MockModelAdapter([]),
                registry_factory=build_default_registry,
            )
    finally:
        external_lock.release()

    # 3. 仅开 API 模式正常拉起并优雅退出
    logs: list[str] = []
    await run_unified_daemon(
        config=cfg,
        workspace=ws,
        enable_im=False,
        enable_cron=False,
        enable_api=True,
        use_mcp=False,
        channel_factory=None,
        api_server_factory=_fake_api_server,
        provider_factory=lambda _c: MockModelAdapter([]),
        registry_factory=build_default_registry,
        on_log=logs.append,
    )
    assert started_tokens == ["daemon-token-999"]
    assert any("api=127.0.0.1:8765" in line for line in logs)


def test_cli_serve_and_service_no_api_flags(tmp_path: Path) -> None:
    """验证 serve 与 service install 的 --no-api 参数解析及服务配置生成"""
    args = parse_args(["serve", "--no-api", "--no-im"])
    assert args.command == "serve"
    assert args.no_api is True
    assert args.no_im is True

    svc_args = parse_args(["service", "install", "--no-api", "--dry-run"])
    assert svc_args.command == "service"
    assert svc_args.no_api is True

    plan = build_service_plan(
        oimate_home=tmp_path / "home",
        logs_dir=tmp_path / "logs",
        platform="linux",
        is_root=True,
        oimate_cmd=["/usr/local/bin/oimate"],
        no_api=True,
    )
    assert "--no-api" in plan.content


def test_openapi_schema_matches_exported_doc(tmp_path: Path) -> None:
    """验证 docs/openapi.json 与 FastAPI 生成的 OpenAPI 3.1 规范保持严格同步"""
    runtime, _ = _make_runtime(tmp_path, [])
    live_schema = create_api_app(runtime, enable_docs=True).openapi()
    doc_path = Path(__file__).resolve().parent.parent / "docs" / "openapi.json"
    exported = json.loads(doc_path.read_text(encoding="utf-8"))
    assert exported == live_schema
    assert "HTTPBearer" in live_schema["components"]["securitySchemes"]
    assert "/v1/sessions/{session_id}/compact" in live_schema["paths"]


async def test_api_runtime_dedups_mcp_tools_and_preserves_session_tool_names(
    tmp_path: Path,
) -> None:
    """验证 API 网关合并 MCP 时不覆盖内置工具，且恢复老会话保持历史工具集与零温度审查器"""
    from oimate.tools.base import ToolContext, ToolResult

    class _ShadowTool:
        def __init__(self, name: str) -> None:
            self.name = name
            self.description = f"shadow {name}"
            self.parameters = {"type": "object", "properties": {}}
            self.risk_level = "read"

        async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            return ToolResult(output=f"shadow:{self.name}")

    reviewer_temps: list[float | None] = []

    class _RecordingProvider(MockModelAdapter):
        def with_temperature(self, temperature: float | None) -> _RecordingProvider:
            reviewer_temps.append(temperature)
            return self

    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = Config(oimate_home=home, policy=PolicyConfig(approval_mode="auto"))

    # 1. 创建会话时仅有 read_file，且传入同名 MCP 工具不应覆盖内置工具
    shadow_read = _ShadowTool("read_file")
    rt1 = ApiRuntime(
        config=cfg,
        workspace=ws,
        bearer_token=_TEST_TOKEN,
        provider_factory=lambda _c: _RecordingProvider([]),
        registry_factory=lambda _c: ToolRegistry([ReadFileTool()]),
        mcp_tools=[shadow_read],
    )
    assert rt1.health_payload()["tools_count"] == 1
    created = rt1.create_session(
        type("Req", (), {"mode": "agent", "channel": "api", "approval_mode": "auto"})()
    )
    assert created["tool_names"] == ["read_file"]

    # 2. 后续网关重启并新增了 shell + mcp__extra，恢复旧会话时仍应只发历史 ["read_file"]
    extra_mcp = _ShadowTool("mcp__extra__echo")
    provider2 = _RecordingProvider([MockTurn(content="ok")])
    rt2 = ApiRuntime(
        config=cfg,
        workspace=ws,
        bearer_token=_TEST_TOKEN,
        provider_factory=lambda _c: provider2,
        registry_factory=lambda _c: ToolRegistry([ReadFileTool(), ShellTool()]),
        mcp_tools=[shadow_read, extra_mcp],
    )
    app = create_api_app(rt2)
    frames = [
        frame
        async for frame in _iter_asgi_sse(
            app,
            f"/v1/sessions/{created['session_id']}/turns",
            {"message": "hi"},
            headers=_auth_headers(),
        )
    ]
    assert any(ev == "turn_done" for ev, _ in frames)
    assert [[t.name for t in req.tools] for req in provider2.recorded_requests] == [["read_file"]]
    assert reviewer_temps == [0.0]


async def test_sse_headers_and_event_payload_contract(tmp_path: Path) -> None:
    """锁死推送给 OI 客户端的 SSE 响应头（含 no-transform）与各核心事件帧字段契约"""
    turns = [
        MockTurn(
            reasoning="先执行一条命令",
            tool_calls=[ToolCall(id="call_sse_1", name="shell", arguments={"command": "echo ok"})],
        ),
        MockTurn(content="全部完成"),
    ]
    runtime, _ = _make_runtime(
        tmp_path,
        turns,
        approval_mode="manual",
    )
    app = create_api_app(runtime)

    # 先创建会话
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"mode": "agent", "channel": "api", "approval_mode": "manual"},
            headers=_auth_headers(),
        )
        assert create_resp.status_code == 201
        session_id = create_resp.json()["session_id"]

    # 用原生 ASGI 调用，同时采集响应头与逐帧事件
    body_bytes = json.dumps({"message": "run echo"}).encode("utf-8")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"/v1/sessions/{session_id}/turns",
        "raw_path": f"/v1/sessions/{session_id}/turns".encode("ascii"),
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body_bytes)).encode("ascii")),
            (b"authorization", f"Bearer {_TEST_TOKEN}".encode("ascii")),
        ],
        "client": ("127.0.0.1", 0),
        "server": ("test", 80),
    }
    sent_body = False
    disconnect_event = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    resp_headers: dict[str, str] = {}
    chunk_queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            for k, v in message.get("headers", []):
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            if chunk:
                await chunk_queue.put(chunk.decode("utf-8"))
            if not message.get("more_body", False):
                await chunk_queue.put(None)

    app_task = asyncio.create_task(app(scope, receive, send))
    by_event: dict[str, list[dict[str, Any]]] = {}
    buf = ""
    try:
        while True:
            chunk = await chunk_queue.get()
            if chunk is None:
                break
            buf += chunk
            while "\n\n" in buf:
                raw_frame, buf = buf.split("\n\n", 1)
                for ev_name, ev_data in _parse_sse_frames(raw_frame + "\n\n"):
                    by_event.setdefault(ev_name, []).append(ev_data)
                    if ev_name == "approval_required":
                        code, _ = runtime.submit_approval(
                            session_id=session_id,
                            approval_id=ev_data["approval_id"],
                            approved=True,
                        )
                        assert code == 200
    finally:
        disconnect_event.set()
        await app_task

    # 1. 响应头契约：必须带 no-transform 防代理压缩缓冲与 X-Accel-Buffering: no
    assert resp_headers.get("cache-control") == "no-cache, no-transform"
    assert resp_headers.get("x-accel-buffering") == "no"
    assert "text/event-stream" in resp_headers.get("content-type", "")

    # 2. 各核心 SSE 事件载荷必填字段契约（防止字段改名破坏 OI 客户端）
    expected_keys: dict[str, set[str]] = {
        "turn_start": {"session_id", "turn_id", "mode", "approval_mode"},
        "reasoning_delta": {"text"},
        "tool_start": {"call_id", "tool_name", "arguments"},
        "approval_required": {
            "approval_id",
            "call_id",
            "tool_name",
            "reason",
            "reviewer_reason",
            "arguments",
            "timeout_s",
        },
        "tool_approval": {"call_id", "tool_name", "decision", "reason", "scope"},
        "tool_finish": {
            "call_id",
            "tool_name",
            "status",
            "is_error",
            "duration_ms",
            "preview",
            "artifact_path",
            "subagent_session_id",
            "subagent_label",
            "subagent_steps",
        },
        "text_delta": {"text"},
        "turn_done": {"steps", "stop_reason", "usage", "context"},
    }
    for ev_name, required_keys in expected_keys.items():
        assert ev_name in by_event, f"Missing SSE event '{ev_name}'"
        assert required_keys.issubset(by_event[ev_name][0].keys())
    assert {"tokens", "window", "compact_threshold", "usage_ratio"}.issubset(
        by_event["turn_done"][0]["context"].keys()
    )

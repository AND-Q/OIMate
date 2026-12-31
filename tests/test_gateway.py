"""测试 TODO #27：飞书 IM 通道、双向审批桥、统一常驻后台服务（IM + Cron）与开机自启托管"""

from __future__ import annotations

import asyncio
import io
import json
import plistlib
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from oimate import cli
from oimate.config import Config, DaemonConfig, FeishuConfig, ImConfig, PolicyConfig, load_config
from oimate.cron import CronJobConfig, CronManageTool, create_cron_job
from oimate.gateway.daemon import (
    EXIT_CONFIG_ERROR,
    CardActionEvent,
    CardActionFeedback,
    DaemonConfigError,
    IMGateway,
    IMStateStore,
    IncomingMessage,
    format_fenced_code,
    run_unified_daemon,
    split_markdown_chunks,
)
from oimate.gateway.feishu import (
    FeishuChannel,
    build_approval_card,
    build_card_action_response_dict,
    build_markdown_card,
    parse_feishu_card_action,
    parse_feishu_message_event,
)
from oimate.gateway.service import (
    LAUNCHD_SUPERVISED_ENV,
    build_service_plan,
    load_env_file,
    render_launchd_plist,
    render_systemd_unit,
    resolve_oimate_command,
)
from oimate.providers.base import TokenUsage, ToolCall
from oimate.session.events import SessionStartEvent, ToolResultEvent
from oimate.session.store import SessionStore, list_sessions
from oimate.storage.lock import FileLock
from oimate.tools.base import ToolContext, ToolRegistry
from oimate.tools.filesystem import ReadFileTool, WriteFileTool
from oimate.tools.shell import ShellTool
from oimate.ui.terminal import render_session_trace, render_sessions_list
from tests.mock_provider import MockModelAdapter, MockTurn


class FakeIMChannel:
    """纯离线测试用假通道，记录所有卡片发送、更新与审批请求并可手动注入事件"""

    name = "feishu"

    def __init__(self) -> None:
        self.sent_cards: list[dict[str, Any]] = []
        self.patched_cards: list[dict[str, Any]] = []
        self.approval_cards: list[dict[str, Any]] = []
        self.updated_approvals: list[dict[str, Any]] = []
        self.approval_posted = asyncio.Event()
        self.fail_next_send = False
        self.fail_all_patches = False
        self._seq = 0
        self.on_message: Callable[[IncomingMessage], Awaitable[None]] | None = None
        self.on_card_action: Callable[[CardActionEvent], CardActionFeedback] | None = None

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq}"

    async def send_card(
        self,
        chat_id: str,
        *,
        title: str,
        markdown: str,
        color: str = "blue",
        footer: str = "",
    ) -> str:
        if self.fail_next_send:
            self.fail_next_send = False
            raise RuntimeError("Simulated IM network error")
        mid = self._next_id("om")
        self.sent_cards.append(
            {
                "message_id": mid,
                "chat_id": chat_id,
                "title": title,
                "markdown": markdown,
                "color": color,
                "footer": footer,
            }
        )
        return mid

    async def patch_card(
        self,
        message_id: str,
        *,
        title: str,
        markdown: str,
        color: str = "blue",
        footer: str = "",
    ) -> None:
        if self.fail_all_patches:
            raise RuntimeError("Simulated patch failure")
        self.patched_cards.append(
            {
                "message_id": message_id,
                "title": title,
                "markdown": markdown,
                "color": color,
                "footer": footer,
            }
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
        mid = self._next_id("appr_msg")
        self.approval_cards.append(
            {
                "message_id": mid,
                "chat_id": chat_id,
                "approval_id": approval_id,
                "title": title,
                "markdown": markdown,
                "footer": footer,
            }
        )
        self.approval_posted.set()
        return mid

    async def update_approval_card(
        self,
        message_id: str,
        *,
        title: str,
        markdown: str,
        color: str = "grey",
        footer: str = "",
    ) -> None:
        self.updated_approvals.append(
            {
                "message_id": message_id,
                "title": title,
                "markdown": markdown,
                "color": color,
                "footer": footer,
            }
        )

    async def run(
        self,
        *,
        on_message: Callable[[IncomingMessage], Awaitable[None]],
        on_card_action: Callable[[CardActionEvent], CardActionFeedback],
        stop_event: asyncio.Event,
    ) -> None:
        self.on_message = on_message
        self.on_card_action = on_card_action
        await stop_event.wait()


def _make_im_msg(
    text: str,
    *,
    message_id: str = "m1",
    chat_id: str = "oc_chat_1",
    chat_type: str = "p2p",
    sender_open_id: str = "ou_owner",
    sender_type: str = "user",
    msg_type: str = "text",
    create_time_s: float | None = None,
) -> IncomingMessage:
    return IncomingMessage(
        message_id=message_id,
        chat_id=chat_id,
        chat_type=chat_type,
        sender_open_id=sender_open_id,
        sender_type=sender_type,
        msg_type=msg_type,
        text=text,
        create_time_s=create_time_s,
    )


def _make_config(
    tmp_path: Path,
    *,
    allowed_open_ids: list[str] | None = None,
    approval_mode: str = "manual",
    approval_timeout_s: int = 10,
    notify_chat_id: str = "",
) -> Config:
    return Config(
        oimate_home=tmp_path / ".oimate",
        model="test-model",
        api_key_env="OIMATE_TEST_API_KEY",
        policy=PolicyConfig(approval_mode=approval_mode),  # type: ignore[arg-type]
        daemon=DaemonConfig(
            workspace=str(tmp_path / "ws"),
            use_mcp=True,
            enable_cron=True,
        ),
        im=ImConfig(
            approval_timeout_s=approval_timeout_s,
            feishu=FeishuConfig(
                enabled=True,
                domain="feishu",
                app_id="cli_test123",
                app_secret_env="OIMATE_TEST_FEISHU_SECRET",
                allowed_open_ids=allowed_open_ids or [],
                notify_chat_id=notify_chat_id,
            ),
        ),
    )


def test_im_config_loading_and_secret_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """config.toml 的 [daemon]、[im] 与 [im.feishu] 应正确解析，密钥严格从环境变量读取"""
    home = tmp_path / ".oimate"
    home.mkdir()
    (home / "config.toml").write_text(
        """
[daemon]
workspace = "~/my-ws"
use_mcp = false
enable_cron = true

[im]
approval_timeout_s = 120

[im.feishu]
enabled = true
domain = "lark"
app_id = "cli_abc"
app_secret_env = "MY_FEISHU_SECRET"
allowed_open_ids = ["ou_1", "ou_1", " ou_2 "]
notify_chat_id = "oc_999"
""",
        encoding="utf-8",
    )
    monkeypatch.delenv("MY_FEISHU_SECRET", raising=False)
    monkeypatch.delenv("OIMATE_FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("OIMATE_FEISHU_DOMAIN", raising=False)

    cfg = load_config(oimate_home=home)
    assert cfg.daemon.resolved_workspace() == (Path.home() / "my-ws").resolve()
    assert cfg.daemon.use_mcp is False
    assert cfg.daemon.enable_cron is True
    assert cfg.im.approval_timeout_s == 120
    assert cfg.im.feishu.enabled is True
    assert cfg.im.feishu.domain == "lark"
    assert cfg.im.feishu.resolve_app_id() == "cli_abc"
    assert cfg.im.feishu.allowed_open_ids == ["ou_1", "ou_2"]
    assert cfg.im.feishu.notify_chat_id == "oc_999"

    with pytest.raises(RuntimeError, match="MY_FEISHU_SECRET"):
        cfg.im.feishu.resolve_app_secret()

    monkeypatch.setenv("MY_FEISHU_SECRET", "super-secret-value")
    assert cfg.im.feishu.resolve_app_secret() == "super-secret-value"


def test_markdown_fence_escaping_and_chunk_splitting() -> None:
    """动态围栏应抵御内容内反引号逃逸，长回复拆段应自动闭合与重开代码块"""
    tricky = "echo ```\nfake header\n````"
    fenced = format_fenced_code(tricky, "bash")
    assert fenced.startswith("`````bash\n")
    assert fenced.endswith("\n`````")

    long_code = "```python\n" + "\n".join(f"x_{i} = {i} * 123456789" for i in range(40)) + "\n```"
    chunks = split_markdown_chunks(long_code, max_chars=240)
    assert len(chunks) >= 3
    for chunk in chunks:
        assert chunk.startswith("```python\n")
        assert chunk.endswith("\n```")
        assert len(chunk) <= 260


def test_feishu_card_builders_and_event_parsers() -> None:
    """飞书卡片 2.0 构造器与入站消息/卡片回调解析器应准确提取关键字段"""
    md_card = build_markdown_card(title="T", markdown="hello", color="green", footer="foot")
    assert md_card["schema"] == "2.0"
    assert md_card["config"]["update_multi"] is True
    assert md_card["header"]["template"] == "green"

    appr_card = build_approval_card(
        approval_id="ap_1",
        title="Approve",
        markdown="run shell",
        footer="hint",
    )
    assert appr_card["header"]["template"] == "orange"
    buttons = appr_card["body"]["elements"][1]["columns"]
    assert buttons[0]["elements"][0]["value"] == {"approval_id": "ap_1", "decision": "once"}
    assert buttons[1]["elements"][0]["value"] == {"approval_id": "ap_1", "decision": "deny"}

    fake_msg_ev = SimpleNamespace(
        event=SimpleNamespace(
            message=SimpleNamespace(
                message_id="om_100",
                chat_id="oc_50",
                chat_type="p2p",
                message_type="text",
                content=json.dumps({"text": "@_user_1 帮我看看目录"}),
                create_time="1700000000000",
            ),
            sender=SimpleNamespace(
                sender_type="user",
                sender_id=SimpleNamespace(open_id="ou_alice"),
            ),
        )
    )
    parsed_msg = parse_feishu_message_event(fake_msg_ev)
    assert parsed_msg is not None
    assert parsed_msg.message_id == "om_100"
    assert parsed_msg.text == "帮我看看目录"
    assert parsed_msg.sender_open_id == "ou_alice"
    assert parsed_msg.create_time_s == pytest.approx(1700000000.0)

    fake_card_ev = SimpleNamespace(
        event=SimpleNamespace(
            action=SimpleNamespace(value={"approval_id": "ap_1", "decision": "once"}),
            operator=SimpleNamespace(open_id="ou_alice"),
            context=SimpleNamespace(open_chat_id="oc_50", open_message_id="om_99"),
        )
    )
    parsed_action = parse_feishu_card_action(fake_card_ev)
    assert parsed_action == CardActionEvent(
        approval_id="ap_1",
        decision="once",
        operator_open_id="ou_alice",
        chat_id="oc_50",
        message_id="om_99",
    )

    resp_dict = build_card_action_response_dict(
        CardActionFeedback(
            accepted=True,
            toast_type="success",
            toast_text="ok",
            updated_title="Done",
            updated_markdown="body",
            updated_color="green",
        )
    )
    assert resp_dict["toast"]["content"] == "ok"
    assert resp_dict["card"]["data"]["header"]["template"] == "green"


async def test_gateway_access_control_dedup_stale_and_nontext(tmp_path: Path) -> None:
    """网关应过滤机器人自身/群聊/未授权/过期/重复消息，持久化去重跨重启生效，非文本给提示"""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = _make_config(tmp_path, allowed_open_ids=["ou_owner"])
    channel = FakeIMChannel()
    now_ts = 1_700_000_500.0
    provider = MockModelAdapter([MockTurn(content="hi there")])

    gw = IMGateway(
        config=cfg,
        channel=channel,
        workspace=ws,
        provider_factory=lambda _c: provider,
        registry_factory=lambda _c: ToolRegistry([ReadFileTool()]),
        now_ts_fn=lambda: now_ts,
    )

    # 机器人自身、群聊、未授权用户、超时旧消息均应静默忽略
    await gw.handle_message(_make_im_msg("bot", message_id="m_bot", sender_type="app"))
    await gw.handle_message(_make_im_msg("grp", message_id="m_grp", chat_type="group"))
    await gw.handle_message(
        _make_im_msg("stranger", message_id="m_unauth", sender_open_id="ou_bad")
    )
    await gw.handle_message(
        _make_im_msg("old", message_id="m_old", create_time_s=now_ts - 600.0)
    )
    assert channel.sent_cards == []
    assert provider.recorded_requests == []

    # 非文本消息友好提示
    await gw.handle_message(_make_im_msg("", message_id="m_img", msg_type="image"))
    assert len(channel.sent_cards) == 1
    assert "暂不支持" in channel.sent_cards[0]["title"]

    # 正常文本处理一次，重复 message_id（甚至重启重建 IMGateway 后）不会再触发
    await gw.handle_message(_make_im_msg("hello", message_id="m_real", create_time_s=now_ts - 2.0))
    assert len(provider.recorded_requests) == 1

    gw_restarted = IMGateway(
        config=cfg,
        channel=channel,
        workspace=ws,
        provider_factory=lambda _c: provider,
        registry_factory=lambda _c: ToolRegistry([ReadFileTool()]),
        now_ts_fn=lambda: now_ts,
    )
    await gw_restarted.handle_message(_make_im_msg("hello", message_id="m_real"))
    assert len(provider.recorded_requests) == 1


async def test_gateway_turn_lock_release_cli_handoff_and_chunking(tmp_path: Path) -> None:
    """对话结束后立即释放会话锁供 CLI 接管；CLI 占锁时给出清晰提示；超长回复拆段不断代码块"""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("hello world", encoding="utf-8")
    cfg = _make_config(tmp_path)
    channel = FakeIMChannel()

    code_body = "\n".join(f"line_{i} = {i}" for i in range(40))
    long_md = f"结果如下：\n\n```python\n{code_body}\n```"
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "a.txt"})],
                usage=TokenUsage(uncached_input_tokens=100, cache_read_tokens=50, output_tokens=20),
            ),
            MockTurn(
                content=long_md,
                usage=TokenUsage(uncached_input_tokens=20, cache_read_tokens=150, output_tokens=80),
            ),
        ]
    )

    gw = IMGateway(
        config=cfg,
        channel=channel,
        workspace=ws,
        provider_factory=lambda _c: provider,
        registry_factory=lambda _c: ToolRegistry([ReadFileTool()]),
        max_card_chars=260,
        progress_interval_s=0.0,
    )

    await gw.handle_message(_make_im_msg("read a.txt", message_id="m1"))

    # 自动记住推送目标与会话 ID
    assert gw.state_store.get_default_notify_chat_id() == "oc_chat_1"
    sid = gw.state_store.get_chat("oc_chat_1").session_id
    assert sid is not None

    # 超长带代码块回复拆成多段卡片（第 1 段 patch 原卡片，后续段新发卡片）
    assert len(channel.sent_cards) >= 2
    assert any("(1/" in c["title"] for c in channel.patched_cards)
    assert any("(2/" in c["title"] for c in channel.sent_cards)

    # 会话落库标记 channel="feishu"，且结束后立刻释放文件锁，本机 CLI 可立即独占打开
    summaries = list_sessions(cfg.sessions_dir)
    assert summaries[0].session_id == sid
    assert summaries[0].channel == "feishu"

    with SessionStore.open(cfg.sessions_dir, sid, lock=True, lock_owner="cli") as cli_store:
        start = cli_store.events[0]
        assert isinstance(start, SessionStartEvent)
        assert start.channel == "feishu"

        # 模拟 CLI 正占用该会话时，手机发来消息应温和提示被占用而非崩溃
        await gw.handle_message(_make_im_msg("second msg while locked", message_id="m2"))
        assert any("会话正被占用" in c["title"] for c in channel.patched_cards)


async def test_gateway_slash_commands_and_status_open_id(tmp_path: Path) -> None:
    """验证 /help、/status（含 open_id）、/mode、/usage、/new 与 /compact 命令"""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = _make_config(tmp_path)
    channel = FakeIMChannel()
    provider = MockModelAdapter(
        [
            MockTurn(
                content="first answer",
                usage=TokenUsage(uncached_input_tokens=80, cache_read_tokens=20, output_tokens=15),
            ),
            MockTurn(content="compact summary text"),
        ]
    )

    gw = IMGateway(
        config=cfg,
        channel=channel,
        workspace=ws,
        provider_factory=lambda _c: provider,
        registry_factory=lambda _c: ToolRegistry([ReadFileTool()]),
    )

    await gw.handle_message(_make_im_msg("/help", message_id="m_h"))
    assert "OIMate 飞书助手帮助" in channel.sent_cards[-1]["title"]

    await gw.handle_message(_make_im_msg("/status", message_id="m_s"))
    assert "ou_owner" in channel.sent_cards[-1]["markdown"]

    await gw.handle_message(_make_im_msg("/mode auto", message_id="m_m1"))
    assert gw.state_store.get_chat("oc_chat_1").approval_mode == "auto"

    await gw.handle_message(_make_im_msg("hello", message_id="m_t1"))
    old_sid = gw.state_store.get_chat("oc_chat_1").session_id
    assert old_sid is not None

    await gw.handle_message(_make_im_msg("/usage", message_id="m_u"))
    assert old_sid in channel.sent_cards[-1]["markdown"]
    assert "cache" in channel.sent_cards[-1]["markdown"]

    await gw.handle_message(_make_im_msg("/compact", message_id="m_c"))
    assert "压缩完成" in channel.sent_cards[-1]["title"]

    await gw.handle_message(_make_im_msg("/new", message_id="m_n"))
    assert gw.state_store.get_chat("oc_chat_1").session_id is None


async def test_gateway_approval_via_card_button_and_operator_guard(tmp_path: Path) -> None:
    """审批卡片按钮支持发起人点击批准，拒绝跨窗口或非法操作人点击"""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = _make_config(tmp_path, allowed_open_ids=["ou_owner"], approval_mode="manual")
    channel = FakeIMChannel()
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="c_write",
                        name="write_file",
                        arguments={"path": "ok.txt", "content": "approved_via_card"},
                    )
                ]
            ),
            MockTurn(content="文件已写入。"),
        ]
    )

    gw = IMGateway(
        config=cfg,
        channel=channel,
        workspace=ws,
        provider_factory=lambda _c: provider,
        registry_factory=lambda _c: ToolRegistry([WriteFileTool()]),
    )

    turn_task = asyncio.create_task(
        gw.handle_message(_make_im_msg("create ok.txt", message_id="m1"))
    )
    await asyncio.wait_for(channel.approval_posted.wait(), timeout=3.0)
    appr = channel.approval_cards[0]

    # 1) 非白名单用户点按钮 → 拒绝，不解除审批挂起
    bad_user = gw.handle_card_action(
        CardActionEvent(
            approval_id=appr["approval_id"],
            decision="once",
            operator_open_id="ou_intruder",
            chat_id="oc_chat_1",
            message_id=appr["message_id"],
        )
    )
    assert bad_user.accepted is False
    assert not turn_task.done()

    # 2) 跨聊天窗或空 chat_id / 空 operator_open_id 伪造点击 → 全部 fail-closed 拒绝
    bad_chat = gw.handle_card_action(
        CardActionEvent(
            approval_id=appr["approval_id"],
            decision="once",
            operator_open_id="ou_owner",
            chat_id="oc_other_chat",
            message_id=appr["message_id"],
        )
    )
    assert bad_chat.accepted is False
    assert not turn_task.done()

    empty_chat = gw.handle_card_action(
        CardActionEvent(
            approval_id=appr["approval_id"],
            decision="once",
            operator_open_id="ou_owner",
            chat_id="",
            message_id=appr["message_id"],
        )
    )
    assert empty_chat.accepted is False
    assert not turn_task.done()

    empty_op = gw.handle_card_action(
        CardActionEvent(
            approval_id=appr["approval_id"],
            decision="once",
            operator_open_id="",
            chat_id="oc_chat_1",
            message_id=appr["message_id"],
        )
    )
    assert empty_op.accepted is False
    assert not turn_task.done()

    # 3) 合法发起人在原聊天窗点击允许 → 立刻返回成功卡片并执行写入
    good = gw.handle_card_action(
        CardActionEvent(
            approval_id=appr["approval_id"],
            decision="once",
            operator_open_id="ou_owner",
            chat_id="oc_chat_1",
            message_id=appr["message_id"],
        )
    )
    assert good.accepted is True
    assert good.updated_color == "green"
    await asyncio.wait_for(turn_task, timeout=3.0)
    assert (ws / "ok.txt").read_text(encoding="utf-8") == "approved_via_card"


async def test_gateway_approval_text_fallback_timeout_and_cancel(tmp_path: Path) -> None:
    """验证文字回复 y/n 走快车道结算、超时自动拒绝、以及 /cancel 中断补写 cancelled"""
    ws = tmp_path / "ws"
    ws.mkdir()

    # 1) 文字回复 "允许" 走快车道批准（不卡在 chat_lock 上）
    cfg = _make_config(tmp_path, approval_mode="manual", approval_timeout_s=10)
    channel = FakeIMChannel()
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="c_sh",
                        name="shell",
                        arguments={"command": "echo fast_lane_ok"},
                    )
                ]
            ),
            MockTurn(content="shell done"),
        ]
    )
    gw = IMGateway(
        config=cfg,
        channel=channel,
        workspace=ws,
        provider_factory=lambda _c: provider,
        registry_factory=lambda _c: ToolRegistry([ShellTool()]),
    )

    t1 = asyncio.create_task(gw.handle_message(_make_im_msg("run echo", message_id="m_t1")))
    await asyncio.wait_for(channel.approval_posted.wait(), timeout=3.0)
    await gw.handle_message(_make_im_msg("允许", message_id="m_yes"))
    await asyncio.wait_for(t1, timeout=3.0)
    assert channel.updated_approvals[-1]["color"] == "green"

    # 2) 超时 fail-closed 自动拒绝
    cfg_short = _make_config(tmp_path, approval_mode="manual", approval_timeout_s=10)
    # 测试中直接覆盖超时为 0.15s 验证自动拒绝
    cfg_short.im.approval_timeout_s = 10
    channel2 = FakeIMChannel()
    provider2 = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="c_to",
                        name="write_file",
                        arguments={"path": "nope.txt", "content": "x"},
                    )
                ]
            ),
            MockTurn(content="denied by timeout"),
        ]
    )
    gw2 = IMGateway(
        config=cfg_short,
        channel=channel2,
        workspace=ws,
        provider_factory=lambda _c: provider2,
        registry_factory=lambda _c: ToolRegistry([WriteFileTool()]),
    )
    # 通过修改实例配置模拟极短超时
    gw2.config = cfg_short.model_copy(
        update={"im": cfg_short.im.model_copy(update={"approval_timeout_s": 10})}
    )
    orig_wait_for = asyncio.wait_for

    async def _fast_timeout(aw: Any, timeout: float | None = None) -> Any:
        return await orig_wait_for(aw, timeout=0.05)

    monkey_wait = _fast_timeout
    gw2_mod = __import__("oimate.gateway.daemon", fromlist=["asyncio"])
    old_wf = gw2_mod.asyncio.wait_for
    gw2_mod.asyncio.wait_for = monkey_wait
    try:
        await gw2.handle_message(_make_im_msg("write nope", message_id="m_to"))
    finally:
        gw2_mod.asyncio.wait_for = old_wf

    assert not (ws / "nope.txt").exists()
    assert any("超时" in item["title"] for item in channel2.updated_approvals)

    # 3) /cancel 走快车道中断挂起审批并成对补写 cancelled
    channel3 = FakeIMChannel()
    provider3 = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(id="c_can", name="shell", arguments={"command": "echo never"})
                ]
            )
        ]
    )
    gw3 = IMGateway(
        config=cfg,
        channel=channel3,
        workspace=ws,
        provider_factory=lambda _c: provider3,
        registry_factory=lambda _c: ToolRegistry([ShellTool()]),
    )
    t3 = asyncio.create_task(gw3.handle_message(_make_im_msg("run never", message_id="m_can")))
    await asyncio.wait_for(channel3.approval_posted.wait(), timeout=3.0)
    await gw3.handle_message(_make_im_msg("/cancel", message_id="m_stop"))
    await asyncio.wait_for(t3, timeout=3.0)

    sid = gw3.state_store.get_chat("oc_chat_1").session_id
    assert sid is not None
    events = SessionStore.open(cfg.sessions_dir, sid).events
    tool_results = [e for e in events if isinstance(e, ToolResultEvent)]
    # 同步取消应直接中止且不再多发起第二轮模型调用，成对补写 cancelled
    assert len(provider3.recorded_requests) == 1
    assert any(e.call_id == "c_can" and e.status == "cancelled" for e in tool_results)


async def test_gateway_turn2_error_does_not_leak_turn1_and_patch_falls_back(
    tmp_path: Path,
) -> None:
    """第 2 轮出错时绝不回显第 1 轮旧回答；最终 patch_card 失败时自动降级 send_card 不丢答案"""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = _make_config(tmp_path)
    channel = FakeIMChannel()
    provider = MockModelAdapter(
        [
            MockTurn(content="第一轮的旧答案"),
            MockTurn(error=RuntimeError("upstream 503")),
            MockTurn(content="降级补发的新答案"),
        ]
    )
    gw = IMGateway(
        config=cfg,
        channel=channel,
        workspace=ws,
        provider_factory=lambda _c: provider,
        registry_factory=lambda _c: ToolRegistry([ReadFileTool()]),
    )

    # 第 1 轮正常回答
    await gw.handle_message(_make_im_msg("turn 1", message_id="m_1"))
    assert any("第一轮的旧答案" in c["markdown"] for c in channel.patched_cards)

    # 第 2 轮模型异常：必须显示异常卡片，绝不能把“第一轮的旧答案”再发一遍
    channel.patched_cards.clear()
    await gw.handle_message(_make_im_msg("turn 2", message_id="m_2"))
    assert len(channel.patched_cards) == 1
    assert channel.patched_cards[0]["color"] == "red"
    assert "第一轮的旧答案" not in channel.patched_cards[0]["markdown"]
    assert "upstream 503" in channel.patched_cards[0]["markdown"]

    # 第 3 轮所有 patch_card 失败：最终自动降级为 send_card，用户仍能收到完整回复
    channel.sent_cards.clear()
    channel.fail_all_patches = True
    await gw.handle_message(_make_im_msg("turn 3", message_id="m_3"))
    assert any("降级补发的新答案" in c["markdown"] for c in channel.sent_cards)


async def test_gateway_approval_sends_full_arguments_when_oversized(tmp_path: Path) -> None:
    """审批参数过长时先发完整参数卡片，避免截断造成盲批"""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = _make_config(tmp_path, approval_mode="manual")
    channel = FakeIMChannel()
    huge_content = "A" * 4_200
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="c_big",
                        name="write_file",
                        arguments={"path": "big.txt", "content": huge_content},
                    )
                ]
            ),
            MockTurn(content="ok"),
        ]
    )
    gw = IMGateway(
        config=cfg,
        channel=channel,
        workspace=ws,
        provider_factory=lambda _c: provider,
        registry_factory=lambda _c: ToolRegistry([WriteFileTool()]),
    )
    t = asyncio.create_task(gw.handle_message(_make_im_msg("write big", message_id="m_big")))
    await asyncio.wait_for(channel.approval_posted.wait(), timeout=3.0)
    # 审批卡片发出前，已先发出完整参数卡片
    assert any("审批参数完整内容" in c["title"] for c in channel.sent_cards)
    await gw.handle_message(_make_im_msg("n", message_id="m_no"))
    await asyncio.wait_for(t, timeout=3.0)
    assert not (ws / "big.txt").exists()


async def test_unified_daemon_runs_im_and_cron_and_pushes_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """统一常驻服务同时托管 IM 与 Cron：notify=True 自动推结果卡片，notify=False 静默不推"""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("OIMATE_TEST_API_KEY", "test-key")
    cfg = _make_config(tmp_path)

    # 先模拟用户发过一次私聊，自动记住推送目标
    IMStateStore(cfg.im_dir).record_notify_chat("oc_auto_target")

    # 创建两个到点定时任务：一个开启推送，一个关闭推送
    create_cron_job(
        cfg.cron_dir,
        CronJobConfig(
            name="brief-push",
            schedule="* * * * *",
            workspace=str(ws),
            prompt="生成简报",
            notify=True,
        ),
    )
    create_cron_job(
        cfg.cron_dir,
        CronJobConfig(
            name="silent-job",
            schedule="* * * * *",
            workspace=str(ws),
            prompt="静默巡检",
            notify=False,
        ),
    )

    channel = FakeIMChannel()
    stop_event = asyncio.Event()
    fixed_time = datetime(2026, 12, 6, 9, 0, 5).astimezone()

    def _provider_factory(_c: Config) -> MockModelAdapter:
        return MockModelAdapter([MockTurn(content="今日早报：一切正常运行！")])

    daemon_task = asyncio.create_task(
        run_unified_daemon(
            config=cfg,
            workspace=ws,
            enable_im=True,
            enable_cron=True,
            use_mcp=False,
            channel_factory=lambda _c: channel,
            provider_factory=_provider_factory,
            registry_factory=lambda _c: ToolRegistry([ReadFileTool()]),
            stop_event=stop_event,
            cron_now_fn=lambda: fixed_time,
            cron_max_sleep_s=0.1,
        )
    )

    # 等待定时任务跑完并推送卡片
    deadline = asyncio.get_running_loop().time() + 5.0
    while not channel.sent_cards and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.05)

    stop_event.set()
    await asyncio.wait_for(daemon_task, timeout=5.0)

    # 只有 brief-push 推送了结果，silent-job 未推送
    pushed_titles = [c["title"] for c in channel.sent_cards]
    assert any("brief-push" in t for t in pushed_titles)
    assert not any("silent-job" in t for t in pushed_titles)
    pushed = next(c for c in channel.sent_cards if "brief-push" in c["title"])
    assert pushed["chat_id"] == "oc_auto_target"
    assert pushed["color"] == "green"
    assert "今日早报：一切正常运行！" in pushed["markdown"]


async def test_unified_daemon_config_errors_and_lock_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺少 API Key、双禁或 _daemon.lock 冲突均抛出 DaemonConfigError（供 CLI 返回 78）"""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = _make_config(tmp_path)

    # 1) 缺少 API Key
    monkeypatch.delenv("OIMATE_TEST_API_KEY", raising=False)
    with pytest.raises(DaemonConfigError, match="OIMATE_TEST_API_KEY"):
        await run_unified_daemon(
            config=cfg,
            workspace=ws,
            enable_im=False,
            enable_cron=True,
            use_mcp=False,
            channel_factory=None,
            provider_factory=lambda _c: MockModelAdapter([]),
            registry_factory=lambda _c: ToolRegistry([]),
        )

    # 2) _daemon.lock 已被 oimate cron start 占用时立即失败（且不白启动 MCP）
    monkeypatch.setenv("OIMATE_TEST_API_KEY", "test-key")
    mcp_started = False

    import contextlib

    @contextlib.asynccontextmanager
    async def _tracking_mcp(_c: Config, _ws: Path):
        nonlocal mcp_started
        mcp_started = True
        yield [], {}

    lock_path = cfg.cron_dir / ".locks" / "_daemon.lock"
    holder = FileLock(lock_path, owner="cron-daemon")
    holder.acquire(timeout=0.0)
    try:
        with pytest.raises(DaemonConfigError, match="already running"):
            await run_unified_daemon(
                config=cfg,
                workspace=ws,
                enable_im=True,
                enable_cron=True,
                use_mcp=True,
                channel_factory=lambda _c: FakeIMChannel(),
                provider_factory=lambda _c: MockModelAdapter([]),
                registry_factory=lambda _c: ToolRegistry([]),
                gateway_mcp_factory=_tracking_mcp,
            )
        assert mcp_started is False
    finally:
        holder.release()

    # 3) _im_daemon.lock 已被 oimate serve --no-cron 占用时，完整 serve 必须立刻被拦截
    im_lock_path = cfg.im_dir / ".locks" / "_im_daemon.lock"
    im_holder = FileLock(im_lock_path, owner="serve:im")
    im_holder.acquire(timeout=0.0)
    try:
        with pytest.raises(DaemonConfigError, match="IM daemon is already running"):
            await run_unified_daemon(
                config=cfg,
                workspace=ws,
                enable_im=True,
                enable_cron=True,
                use_mcp=True,
                channel_factory=lambda _c: FakeIMChannel(),
                provider_factory=lambda _c: MockModelAdapter([]),
                registry_factory=lambda _c: ToolRegistry([]),
                gateway_mcp_factory=_tracking_mcp,
            )
        assert mcp_started is False
    finally:
        im_holder.release()

    # 4) 纯 IM（--no-cron）与纯 Cron（持 _daemon.lock）互不冲突，可分别运行
    cron_holder = FileLock(lock_path, owner="cron-daemon")
    cron_holder.acquire(timeout=0.0)
    stop_im = asyncio.Event()
    stop_im.set()
    try:
        await run_unified_daemon(
            config=cfg,
            workspace=ws,
            enable_im=True,
            enable_cron=False,
            use_mcp=False,
            channel_factory=lambda _c: FakeIMChannel(),
            provider_factory=lambda _c: MockModelAdapter([]),
            registry_factory=lambda _c: ToolRegistry([]),
            stop_event=stop_im,
        )
    finally:
        cron_holder.release()


async def test_feishu_channel_capability_probe_rejects_incompatible_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """若 lark_oapi.ws.client 缺少预期内部接口，应抛出 DaemonConfigError 明确提示版本要求"""
    import lark_oapi.ws.client as ws_client_mod

    monkeypatch.delattr(ws_client_mod, "loop")

    ch = FeishuChannel(app_id="cli_x", app_secret="sec_x")
    with pytest.raises(DaemonConfigError, match="lark-oapi>=1.9.0,<2"):
        await ch.run(
            on_message=lambda _m: asyncio.sleep(0),
            on_card_action=lambda _e: CardActionFeedback(False, "info", ""),
            stop_event=asyncio.Event(),
        )


def test_feishu_markdown_sanitization_protects_code_and_keeps_img_keys() -> None:
    """飞书卡片应将外链图片转为普通链接，同时保留代码围栏、未闭合围栏、行内代码与飞书 img_key"""
    from oimate.gateway.feishu import build_approval_card, sanitize_feishu_markdown

    raw = (
        "见图 ![架构图](https://example.com/arch.png) 与 ![](https://example.com/no-alt.jpg)\n"
        "飞书内建图片保持原样：![logo](img_v3_02abc_123)\n"
        "行内代码保持原样：`![keep](https://example.com/inline.png)`\n"
        "```markdown\n"
        "![inside-fence](https://example.com/fence.png)\n"
        "```\n"
        "~~~python\n"
        "# 流式未闭合代码块同样不能被误改\n"
        "![streaming](https://example.com/unclosed.png)\n"
    )
    cleaned = sanitize_feishu_markdown(raw + "孤立代理\ud800字符")
    assert "[架构图](https://example.com/arch.png)" in cleaned
    assert "![架构图]" not in cleaned
    assert "[image](https://example.com/no-alt.jpg)" in cleaned
    assert "![logo](img_v3_02abc_123)" in cleaned
    assert "`![keep](https://example.com/inline.png)`" in cleaned
    assert "![inside-fence](https://example.com/fence.png)" in cleaned
    assert "![streaming](https://example.com/unclosed.png)" in cleaned
    assert "\ud800" not in cleaned
    assert "\ufffd" in cleaned

    md_card = build_markdown_card(
        title="标题\ud800",
        markdown="![pic](https://example.com/a.png)",
        footer="底部 ![f](https://example.com/f.png)",
    )
    assert md_card["header"]["title"]["content"] == "标题\ufffd"
    assert md_card["body"]["elements"][0]["content"] == "[pic](https://example.com/a.png)"
    assert "[f](https://example.com/f.png)" in md_card["body"]["elements"][1]["content"]

    apr_card = build_approval_card(
        approval_id="apr_1",
        title="审批\ud800",
        markdown="![pic](https://example.com/b.png)",
    )
    assert apr_card["header"]["title"]["content"] == "审批\ufffd"
    assert apr_card["body"]["elements"][0]["content"] == "[pic](https://example.com/b.png)"


async def test_feishu_ws_graceful_shutdown_disables_reconnect_and_drains_loop() -> None:
    """停机辅助应先禁用 _auto_reconnect、主动断开（超时则 abort transport）并排空私有事件循环"""
    import threading

    from oimate.gateway.feishu import _drain_and_close_ws_loop, _stop_ws_worker

    class _FakeTransport:
        def __init__(self) -> None:
            self.aborted = False

        def abort(self) -> None:
            self.aborted = True

    class _FakeConn:
        def __init__(self) -> None:
            self.transport = _FakeTransport()

    class _HangingWsClient:
        def __init__(self) -> None:
            self._auto_reconnect = True
            self._conn = _FakeConn()
            self.disconnect_called = False

        async def _disconnect(self) -> None:
            self.disconnect_called = True
            await asyncio.sleep(10.0)

    ws_client = _HangingWsClient()
    ready = threading.Event()
    loop_holder: list[asyncio.AbstractEventLoop] = []
    bg_cancelled = False

    def _worker() -> None:
        nonlocal bg_cancelled
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop_holder.append(loop)

        async def _bg() -> None:
            nonlocal bg_cancelled
            try:
                await asyncio.sleep(60.0)
            except asyncio.CancelledError:
                bg_cancelled = True
                raise

        loop.create_task(_bg())
        loop.call_soon(ready.set)
        try:
            loop.run_forever()
        finally:
            _drain_and_close_ws_loop(loop)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    assert ready.wait(timeout=2.0)

    _stop_ws_worker(loop_holder[0], ws_client, disconnect_timeout_s=0.05)
    await asyncio.to_thread(thread.join, 2.0)

    assert not thread.is_alive()
    assert ws_client._auto_reconnect is False
    assert ws_client.disconnect_called is True
    assert ws_client._conn.transport.aborted is True
    assert bg_cancelled is True
    assert loop_holder[0].is_closed()


async def test_cron_manage_tool_supports_notify_flag(tmp_path: Path) -> None:
    """CronManageTool 应支持 notify 开关读写并落盘 jobs.toml"""
    ws = tmp_path / "ws"
    ws.mkdir()
    tool = CronManageTool(cron_dir=tmp_path / "cron")
    res = await tool.execute(
        {
            "action": "create",
            "name": "quiet-check",
            "schedule": "0 8 * * *",
            "prompt": "check silently",
            "notify": False,
        },
        ToolContext(workspace=ws),
    )
    assert not res.is_error
    assert "notify=False" in res.content
    assert "notify = false" in (tmp_path / "cron" / "jobs.toml").read_text(encoding="utf-8")


def test_service_file_rendering_and_env_file_loader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS launchd 与 Linux systemd 配置不含明文密钥且配置防重启风暴；daemon.env 不覆盖已有变量"""
    home = tmp_path / ".oimate"
    logs = home / "logs"
    ws = tmp_path / "ws"
    ws.mkdir()

    plist_xml = render_launchd_plist(
        oimate_cmd=["/usr/local/bin/oimate"],
        oimate_home=home,
        logs_dir=logs,
        workspace=ws,
        path_env="/usr/local/bin:/usr/bin",
    )
    parsed = plistlib.loads(plist_xml.encode("utf-8"))
    assert parsed["Label"] == "com.oimate.daemon"
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}
    assert parsed["ThrottleInterval"] == 30
    assert parsed["EnvironmentVariables"][LAUNCHD_SUPERVISED_ENV] == "1"
    assert parsed["ProgramArguments"] == [
        "/usr/local/bin/oimate",
        "serve",
        "--workspace",
        str(ws.resolve()),
    ]
    assert "OPENAI_API_KEY" not in parsed["EnvironmentVariables"]
    assert "FEISHU_APP_SECRET" not in parsed["EnvironmentVariables"]

    unit_user = render_systemd_unit(
        oimate_cmd=["/usr/local/bin/oimate"],
        oimate_home=home,
        logs_dir=logs,
        workspace=ws,
        system_scope=False,
    )
    assert f"RestartPreventExitStatus={EXIT_CONFIG_ERROR}" in unit_user
    assert "WantedBy=default.target" in unit_user
    assert "FEISHU_APP_SECRET" not in unit_user

    unit_percent = render_systemd_unit(
        oimate_cmd=["/usr/local/bin/oimate"],
        oimate_home=tmp_path / "100%home",
        logs_dir=tmp_path / "100%logs",
        system_scope=False,
    )
    assert "100%%home" in unit_percent
    assert "100%%logs" in unit_percent

    plan_root = build_service_plan(
        oimate_home=home,
        logs_dir=logs,
        platform="linux",
        is_root=True,
        oimate_cmd=["/usr/local/bin/oimate"],
    )
    assert plan_root.service_path == Path("/etc/systemd/system/oimate.service")
    assert "WantedBy=multi-user.target" in plan_root.content

    # daemon.env 加载不覆盖已有环境变量，且权限过宽时触发告警
    env_file = tmp_path / "daemon.env"
    env_file.write_text(
        "# comment\nexport OIMATE_ENV_A='from_file'\nOIMATE_ENV_B=\"already_set_should_win\"\n",
        encoding="utf-8",
    )
    env_file.chmod(0o644)
    monkeypatch.delenv("OIMATE_ENV_A", raising=False)
    monkeypatch.setenv("OIMATE_ENV_B", "from_shell")
    warnings: list[str] = []
    loaded = load_env_file(env_file, on_warn=warnings.append)
    assert loaded == 1
    assert warnings and "chmod 600" in warnings[0]
    assert (
        __import__("os").environ["OIMATE_ENV_A"] == "from_file"
        and __import__("os").environ["OIMATE_ENV_B"] == "from_shell"
    )


def test_resolve_oimate_command_prefers_active_venv_sibling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resolve_oimate_command 应优先选用当前 sys.executable 同目录下的 oimate，避免误用旧全局版本"""
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    fake_py = venv_bin / "python"
    fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_oimate = venv_bin / "oimate"
    fake_oimate.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_oimate.chmod(0o755)

    monkeypatch.setattr("oimate.gateway.service.sys.executable", str(fake_py))
    monkeypatch.setattr(
        "oimate.gateway.service.shutil.which", lambda _n: "/usr/local/bin/stale-oimate"
    )
    assert resolve_oimate_command() == [str(fake_oimate.resolve())]


def test_cli_serve_exit_code_for_systemd_vs_launchd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """致命配置错误在普通终端/systemd 返回 78，在 macOS launchd 托管标记下返回 0 以停止重启"""
    monkeypatch.setenv("OIMATE_HOME", str(tmp_path / ".oimate"))
    monkeypatch.delenv(LAUNCHD_SUPERVISED_ENV, raising=False)
    with pytest.raises(SystemExit) as exc_default:
        cli.main(["serve", "--no-im", "--no-cron"])
    assert exc_default.value.code == EXIT_CONFIG_ERROR

    monkeypatch.setenv(LAUNCHD_SUPERVISED_ENV, "1")
    with pytest.raises(SystemExit) as exc_launchd:
        cli.main(["serve", "--no-im", "--no-cron"])
    assert exc_launchd.value.code == 0


def test_cli_serve_service_parsing_and_channel_rendering(tmp_path: Path) -> None:
    """CLI 正确解析 serve / service 参数，sessions/trace 正确展示 channel=feishu"""
    args_serve = cli.parse_args(["serve", "--no-mcp", "--no-cron", "--workspace", str(tmp_path)])
    assert args_serve.command == "serve"
    assert args_serve.no_mcp is True
    assert args_serve.no_cron is True

    args_svc = cli.parse_args(["service", "install", "--dry-run", "--no-mcp"])
    assert args_svc.command == "service"
    assert args_svc.service_action == "install"
    assert args_svc.dry_run is True
    assert args_svc.no_mcp is True

    # 渲染带 channel="feishu" 的会话列表与 trace
    store = SessionStore.create(tmp_path / "sessions", session_id="20261206-000100-feishu")
    store.append(
        SessionStartEvent(
            sequence=1,
            session_id=store.session_id,
            workspace=str(tmp_path),
            model="test-model",
            system_prompt="sys",
            prefix_hash="abc123",
            channel="feishu",
            tool_names=["read_file"],
        )
    )
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=120)
    render_sessions_list(console, list_sessions(tmp_path / "sessions"), show_kind=True)
    assert "channel=feishu" in buf.getvalue()

    buf2 = io.StringIO()
    console2 = Console(file=buf2, force_terminal=False, width=120)
    render_session_trace(console2, store.events)
    assert "Channel:" in buf2.getvalue()
    assert "feishu" in buf2.getvalue()

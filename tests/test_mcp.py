"""MCP stdio 客户端、配置解析、自动审查、AgentLoop 集成、CLI resume 与终端面板测试"""

from __future__ import annotations

import io
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from oimate import cli
from oimate.config import Config, PolicyConfig, load_config
from oimate.core.loop import AgentLoop, ToolFinishEvent, TurnDoneEvent
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse, Gatekeeper
from oimate.policy.reviewer import AutoReviewer
from oimate.providers.base import TokenUsage, ToolCall
from oimate.session.events import SessionStartEvent, ToolResultEvent
from oimate.session.store import SessionStore
from oimate.tools.base import ToolContext, ToolRegistry
from oimate.tools.mcp import (
    MAX_MCP_TOOL_NAME_LEN,
    McpManager,
    McpServerSpec,
    build_safe_mcp_env,
    format_mcp_call_result,
    make_mcp_tool_name,
    parse_mcp_server_name,
)
from oimate.tools.shell import ShellTool
from oimate.ui.terminal import TerminalUI
from tests.mock_provider import MockModelAdapter, MockTurn

# 极简真实 stdio MCP Server 脚本，供端到端真实子进程测试使用
_FAKE_MCP_SERVER_CODE = textwrap.dedent(
    """\
    import asyncio
    import os
    import sys

    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server

    server = Server("demo-mcp")
    extra_tool_enabled = os.environ.get("ENABLE_EXTRA_TOOL") == "1"


    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        tools = [
            types.Tool(
                name="echo",
                description="Read-only echo helper that returns the provided text and safe env.",
                inputSchema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            ),
            types.Tool(
                name="calc.sum",
                description="Add two integers and return their sum.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "a": {"type": "integer"},
                        "b": {"type": "integer"},
                    },
                    "required": ["a", "b"],
                },
            ),
            types.Tool(
                name="big_output",
                description="Return a large text payload to test spill-on-write.",
                inputSchema={"type": "object", "properties": {}},
            ),
            types.Tool(
                name="fail_tool",
                description="Always returns an MCP tool error.",
                inputSchema={"type": "object", "properties": {}},
            ),
            types.Tool(
                name="slow_tool",
                description="Sleeps briefly to test tool_timeout_s handling.",
                inputSchema={"type": "object", "properties": {}},
            ),
            types.Tool(
                name="crash_tool",
                description="Exits immediately to test abrupt server disconnect.",
                inputSchema={"type": "object", "properties": {}},
            ),
        ]
        if extra_tool_enabled:
            tools.append(
                types.Tool(
                    name="extra_later",
                    description="Added later to verify resume keeps original tool list.",
                    inputSchema={"type": "object", "properties": {}},
                )
            )
        return tools


    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> types.CallToolResult:
        if name == "echo":
            leaked = os.environ.get("OPENAI_API_KEY", "<absent>")
            allowed = os.environ.get("ALLOWED_MCP_TOKEN", "<absent>")
            static_val = os.environ.get("DEMO_STATIC", "<absent>")
            msg = (
                f"echo:{arguments.get('text', '')}|"
                f"leaked={leaked}|allowed={allowed}|static={static_val}"
            )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=msg)],
                isError=False,
            )
        if name == "calc.sum":
            total = int(arguments["a"]) + int(arguments["b"])
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=str(total))],
                isError=False,
            )
        if name == "big_output":
            payload = ("LINE " + ("X" * 80) + "\\n") * 200
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=payload)],
                isError=False,
            )
        if name == "fail_tool":
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="syntax error in demo query")],
                isError=True,
            )
        if name == "slow_tool":
            await asyncio.sleep(2.0)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="done")],
                isError=False,
            )
        if name == "crash_tool":
            sys.stderr.write("fatal demo crash\\n")
            sys.stderr.flush()
            os._exit(1)
        if name == "extra_later":
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="extra")],
                isError=False,
            )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"unknown: {name}")],
            isError=True,
        )


    async def main() -> None:
        sys.stderr.write("demo-mcp server starting on stdio\\n")
        sys.stderr.flush()
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )


    if __name__ == "__main__":
        asyncio.run(main())
    """
)


@pytest.fixture
def fake_mcp_script(tmp_path: Path) -> Path:
    """在临时目录生成可运行的真实 stdio MCP Server 测试脚本"""
    script = tmp_path / "fake_mcp_server.py"
    script.write_text(_FAKE_MCP_SERVER_CODE, encoding="utf-8")
    return script


def test_config_mcp_servers_parsing_and_validation(tmp_path: Path) -> None:
    """验证 [mcp.servers.<name>] 配置解析与非法 server 名称/空命令校验"""
    home = tmp_path / ".oimate"
    home.mkdir()
    (home / "config.toml").write_text(
        """
[mcp.servers.sqlite]
command = "uvx"
args = ["mcp-server-sqlite", "--db-path", "./demo.db"]
enabled = true
cwd = "./data"
env_from = ["SQLITE_TOKEN", "  "]
env = { LOG_LEVEL = "warn" }
startup_timeout_s = 20.0
tool_timeout_s = 45.0

[mcp.servers.disabled_srv]
command = "echo"
enabled = false
""".strip(),
        encoding="utf-8",
    )
    cfg = load_config(oimate_home=home)
    assert set(cfg.mcp_servers.keys()) == {"sqlite", "disabled_srv"}
    sqlite = cfg.mcp_servers["sqlite"]
    assert sqlite.command == "uvx"
    assert sqlite.args == ["mcp-server-sqlite", "--db-path", "./demo.db"]
    assert sqlite.env_from == ["SQLITE_TOKEN"]
    assert sqlite.env == {"LOG_LEVEL": "warn"}
    assert sqlite.startup_timeout_s == 20.0
    assert sqlite.tool_timeout_s == 45.0
    assert cfg.mcp_servers["disabled_srv"].enabled is False

    # server 名称禁止包含 __ 或非法字符
    with pytest.raises(ValueError, match="Invalid MCP server name"):
        Config.model_validate({"mcp_servers": {"bad__name": {"command": "python"}}})
    with pytest.raises(ValueError, match="Invalid MCP server name"):
        Config.model_validate({"mcp_servers": {"bad.name": {"command": "python"}}})
    with pytest.raises(ValueError, match="must not be empty"):
        Config.model_validate({"mcp_servers": {"ok": {"command": "   "}}})


def test_mcp_tool_name_normalization_and_hash() -> None:
    """普通名称原样拼接，含非法字符或超 64 字符时确定性哈希防碰撞"""
    assert make_mcp_tool_name("sqlite", "read_query") == "mcp__sqlite__read_query"
    assert parse_mcp_server_name("mcp__sqlite__read_query") == "sqlite"
    assert parse_mcp_server_name("read_file") is None
    assert parse_mcp_server_name("mcp__only_one") is None

    # 非法字符替换后追加确定性短哈希，不会与同形合法名撞名
    dot_name = make_mcp_tool_name("demo", "calc.sum")
    slash_name = make_mcp_tool_name("demo", "calc/sum")
    plain_name = make_mcp_tool_name("demo", "calc_sum")
    assert dot_name != slash_name
    assert dot_name != plain_name
    assert dot_name == make_mcp_tool_name("demo", "calc.sum")
    assert parse_mcp_server_name(dot_name) == "demo"

    # 超长工具名严格截断到 64 字符以内且不碰撞
    long_a = make_mcp_tool_name(
        "chrome-devtools", "take_accessibility_snapshot_for_page_a_" + "x" * 40
    )
    long_b = make_mcp_tool_name(
        "chrome-devtools", "take_accessibility_snapshot_for_page_b_" + "x" * 40
    )
    assert len(long_a) <= MAX_MCP_TOOL_NAME_LEN
    assert len(long_b) <= MAX_MCP_TOOL_NAME_LEN
    assert long_a != long_b


def test_build_safe_mcp_env_isolates_host_secrets() -> None:
    """最小白名单不泄露宿主 API Key，仅透传基础变量、env_from 与静态 env"""
    host = {
        "PATH": "/usr/bin",
        "HOME": "/home/tester",
        "LANG": "en_US.UTF-8",
        "LC_CTYPE": "UTF-8",
        "XDG_CACHE_HOME": "/tmp/cache",
        "HTTPS_PROXY": "http://127.0.0.1:7890",
        "OPENAI_API_KEY": "sk-secret-must-not-leak",
        "TAVILY_API_KEY": "tvly-secret-must-not-leak",
        "GITHUB_TOKEN": "ghp-allowed-token",
    }
    env = build_safe_mcp_env(
        env_from=["GITHUB_TOKEN", "MISSING_VAR"],
        env={"DEMO_MODE": "strict", "LANG": "C"},
        source_env=host,
    )
    assert env["PATH"] == "/usr/bin"
    assert env["HOME"] == "/home/tester"
    assert env["LC_CTYPE"] == "UTF-8"
    assert env["XDG_CACHE_HOME"] == "/tmp/cache"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert env["GITHUB_TOKEN"] == "ghp-allowed-token"
    assert env["DEMO_MODE"] == "strict"
    assert env["LANG"] == "C"
    assert "OPENAI_API_KEY" not in env
    assert "TAVILY_API_KEY" not in env
    assert "MISSING_VAR" not in env


def test_format_mcp_call_result_handles_text_resource_and_binary() -> None:
    """多块结果应拼接文本与文本资源，二进制和图片转简短占位，空内容兜底 structuredContent"""
    res = SimpleNamespace(
        content=[
            SimpleNamespace(type="text", text="hello"),
            SimpleNamespace(
                type="resource",
                resource=SimpleNamespace(
                    uri="file:///a.txt", text="doc body", mimeType="text/plain"
                ),
            ),
            SimpleNamespace(
                type="resource",
                resource=SimpleNamespace(
                    uri="file:///a.bin", text=None, mimeType="application/pdf"
                ),
            ),
            SimpleNamespace(type="image", mimeType="image/png"),
        ],
        structuredContent=None,
    )
    rendered = format_mcp_call_result(res)
    assert "hello" in rendered
    assert "[resource: file:///a.txt]\ndoc body" in rendered
    assert "[binary resource: file:///a.bin (application/pdf), omitted]" in rendered
    assert "[image content (image/png), omitted]" in rendered

    structured_only = SimpleNamespace(content=[], structuredContent={"ok": True, "count": 2})
    assert '"count": 2' in format_mcp_call_result(structured_only)

    empty = SimpleNamespace(content=[], structuredContent=None)
    assert format_mcp_call_result(empty) == "(no output)"


async def test_mcp_manager_isolation_env_call_timeout_and_crash(
    fake_mcp_script: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实子进程测试：单点失败隔离、环境安全隔离、归一化命名调用、超时与崩溃兜底"""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-stay-hidden")
    monkeypatch.setenv("ALLOWED_MCP_TOKEN", "tok-visible-123")

    good_spec = McpServerSpec(
        name="demo",
        command=sys.executable,
        args=(str(fake_mcp_script),),
        cwd=tmp_path,
        env_from=("ALLOWED_MCP_TOKEN",),
        env={"DEMO_STATIC": "v1"},
        startup_timeout_s=10.0,
        tool_timeout_s=0.4,
    )
    bad_spec = McpServerSpec(
        name="broken",
        command="/nonexistent/oimate-missing-mcp-binary",
        startup_timeout_s=5.0,
    )

    manager = McpManager([good_spec, bad_spec])
    try:
        tools = await manager.start_all()
        assert "demo" in manager.connected_servers
        assert manager.connected_servers["demo"] == 6
        assert "broken" in manager.failed_servers
        assert any("broken" in w for w in manager.warnings)

        by_name = {t.name: t for t in tools}
        ctx = ToolContext(workspace=tmp_path)

        # 1) 验证正常调用与最小环境变量隔离
        echo_tool = by_name["mcp__demo__echo"]
        assert echo_tool.risk_level == "exec"
        res_echo = await echo_tool.execute({"text": "ping"}, ctx)
        assert not res_echo.is_error
        assert res_echo.status == "ok"
        assert "echo:ping" in res_echo.content
        assert "leaked=<absent>" in res_echo.content
        assert "allowed=tok-visible-123" in res_echo.content
        assert "static=v1" in res_echo.content

        # 2) 验证含非法字符工具名经哈希归一化后仍正确路由到远端原始名 calc.sum
        sum_name = make_mcp_tool_name("demo", "calc.sum")
        res_sum = await by_name[sum_name].execute({"a": 19, "b": 23}, ctx)
        assert not res_sum.is_error
        assert res_sum.content == "42"

        # 3) 验证 isError 返回错误 ToolResult
        res_fail = await by_name["mcp__demo__fail_tool"].execute({}, ctx)
        assert res_fail.is_error
        assert res_fail.status == "error"
        assert "syntax error in demo query" in res_fail.content

        # 4) 验证单次调用超时返回 status="timeout"
        res_slow = await by_name["mcp__demo__slow_tool"].execute({}, ctx)
        assert res_slow.is_error
        assert res_slow.status == "timeout"
        assert "timed out" in res_slow.content

        # 5) 验证子进程意外崩溃不炸主循环，且后续调用返回清晰断连错误
        res_crash = await by_name["mcp__demo__crash_tool"].execute({}, ctx)
        assert res_crash.is_error
        assert res_crash.status == "error"
        res_after = await echo_tool.execute({"text": "after-crash"}, ctx)
        assert res_after.is_error
        assert res_after.status == "error"
    finally:
        await manager.close_all()


async def test_mcp_tool_in_agent_loop_auto_review_and_spill_on_write(
    fake_mcp_script: Path,
    tmp_path: Path,
) -> None:
    """AgentLoop 端到端集成：MCP 工具走自动审查（附描述）+ 人工降级 + 超长输出落盘"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate", max_tool_output_chars=500)
    store = SessionStore.create(cfg.sessions_dir, session_id="mcp-loop-e2e")

    manager = McpManager(
        [
            McpServerSpec(
                name="demo",
                command=sys.executable,
                args=(str(fake_mcp_script),),
                cwd=workspace,
                startup_timeout_s=10.0,
            )
        ]
    )
    try:
        mcp_tools = await manager.start_all()
        registry = ToolRegistry([ShellTool(), *mcp_tools])

        # 主模型依次调用 echo（放行）、big_output（放行并落盘）、fail_tool（审查拒→人拒）
        main_provider = MockModelAdapter(
            [
                MockTurn(
                    tool_calls=[
                        ToolCall(id="c1", name="mcp__demo__echo", arguments={"text": "hi"}),
                        ToolCall(id="c2", name="mcp__demo__big_output", arguments={}),
                        ToolCall(id="c3", name="mcp__demo__fail_tool", arguments={}),
                    ],
                    usage=TokenUsage(uncached_input_tokens=100, output_tokens=20),
                    stop_reason="tool_calls",
                ),
                MockTurn(
                    content="已完成测试。",
                    usage=TokenUsage(
                        uncached_input_tokens=50,
                        cache_read_tokens=100,
                        output_tokens=10,
                    ),
                ),
            ]
        )
        reviewer_provider = MockModelAdapter(
            [
                MockTurn(content='{"risk":"low","decision":"allow"}'),
                MockTurn(content='{"risk":"low","decision":"allow"}'),
                MockTurn(
                    content='{"risk":"medium","decision":"deny","reason":"副作用不明确，需人工确认"}'
                ),
            ]
        )
        seen_human_requests: list[ApprovalRequest] = []

        async def deny_human(req: ApprovalRequest) -> ApprovalResponse:
            seen_human_requests.append(req)
            return "deny"

        loop = AgentLoop(
            provider=main_provider,
            store=store,
            registry=registry,
            gatekeeper=Gatekeeper(
                PolicyConfig(approval_mode="auto"),
                approval_callback=deny_human,
                reviewer=AutoReviewer(reviewer_provider),
            ),
            workspace=workspace,
            config=cfg,
        )

        emitted = [ev async for ev in loop.run_turn("帮我调用 demo MCP 工具测试")]
        assert any(isinstance(ev, TurnDoneEvent) for ev in emitted)

        # 验证 AutoReviewer 收到了外部 MCP 工具的 description 描述
        first_review_prompt = reviewer_provider.recorded_requests[0].messages[1].content
        assert "tool: mcp__demo__echo" in first_review_prompt
        assert "description: Read-only echo helper" in first_review_prompt

        # 第 3 次调用被审查拒绝并降级人工，用户拒绝后记为 denied
        assert len(seen_human_requests) == 1
        assert seen_human_requests[0].tool_name == "mcp__demo__fail_tool"
        assert seen_human_requests[0].reviewer_reason == "副作用不明确，需人工确认"

        # 验证第 2 次大输出触发 spill-on-write 落盘，且文件真实存在
        finishes = {ev.call_id: ev for ev in emitted if isinstance(ev, ToolFinishEvent)}
        assert finishes["c1"].status == "ok"
        assert finishes["c2"].status == "ok"
        assert finishes["c2"].artifact_path is not None
        assert Path(finishes["c2"].artifact_path).is_file()
        assert "output truncated" in finishes["c2"].content
        assert finishes["c3"].status == "denied"

        # 确认 ToolResultEvent 完整落入 SQLite
        reopened = SessionStore.open(cfg.sessions_dir, store.session_id)
        tool_events = [ev for ev in reopened.events if isinstance(ev, ToolResultEvent)]
        assert [ev.call_id for ev in tool_events] == ["c1", "c2", "c3"]
    finally:
        await manager.close_all()


async def test_cli_mcp_lifecycle_no_mcp_and_resume_missing(
    fake_mcp_script: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端 CLI 测试：新会话启动 MCP、--no-mcp 跳过、resume 精确还原与缺失工具交互降级"""
    home = tmp_path / ".oimate"
    home.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.chdir(ws)
    monkeypatch.setenv("OIMATE_HOME", str(home))
    monkeypatch.setenv("OIMATE_TEST_API_KEY", "test-key")

    config_path = home / "config.toml"
    config_path.write_text(
        f"""
[mcp.servers.demo]
command = {sys.executable!r}
args = [{str(fake_mcp_script)!r}]
env_from = ["ENABLE_EXTRA_TOOL"]
""".strip(),
        encoding="utf-8",
    )

    class _StubUI:
        loops: list[AgentLoop] = []
        mcp_statuses: list[tuple[dict[str, int], list[str]]] = []
        confirm_answer: bool = False
        last_missing_details: list[str] = []

        def __init__(self, console: object | None = None) -> None:
            self._connected: dict[str, int] = {}
            self._warnings: list[str] = []

        def set_mcp_status(self, connected: dict[str, int], warnings: list[str] = ()) -> None:
            self._connected = dict(connected)
            self._warnings = list(warnings)
            _StubUI.mcp_statuses.append((dict(connected), list(warnings)))

        async def confirm_resume_without_missing_tools(self, details: list[str]) -> bool:
            _StubUI.last_missing_details = list(details)
            return _StubUI.confirm_answer

        async def approve(self, _req: object) -> str:
            return "deny"

        async def run(self, loop: AgentLoop, *, resumed: bool = False) -> None:
            del resumed
            loop.ensure_started()
            _StubUI.loops.append(loop)

    monkeypatch.setattr(cli, "TerminalUI", _StubUI)

    def _make_args(*argv: str):
        return cli.parse_args(
            [
                *argv,
                "--model",
                "test-model",
                "--base-url",
                "http://localhost:1/v1",
                "--api-key-env",
                "OIMATE_TEST_API_KEY",
            ]
        )

    # 1) --no-mcp 写在子命令前会被参数校验拒绝
    with pytest.raises(SystemExit):
        cli.parse_args(["--no-mcp", "chat"])

    # 2) oimate --no-mcp 跳过启动 MCP
    assert await cli._run_async(_make_args("--no-mcp")) == 0
    no_mcp_loop = _StubUI.loops[-1]
    assert not any(n.startswith("mcp__") for n in no_mcp_loop.registry.names())

    # 3) oimate 新会话自动启动 demo MCP Server 并固化工具名
    assert await cli._run_async(_make_args()) == 0
    agent_loop = _StubUI.loops[-1]
    session_id = agent_loop.store.session_id
    assert "mcp__demo__echo" in agent_loop.registry.names()
    assert "mcp__demo__extra_later" not in agent_loop.registry.names()
    start_ev = SessionStore.open(home / "sessions", session_id).events[0]
    assert isinstance(start_ev, SessionStartEvent)
    assert "mcp__demo__echo" in start_ev.tool_names

    # 4) Server 新增了一个 extra_later 工具后 resume：仍严格按原工具列表恢复，不混入新工具
    monkeypatch.setenv("ENABLE_EXTRA_TOOL", "1")
    assert await cli._run_async(_make_args("resume", session_id)) == 0
    resumed_exact = _StubUI.loops[-1]
    assert resumed_exact.registry.names() == start_ev.tool_names
    assert "mcp__demo__extra_later" not in resumed_exact.registry.names()

    # 5) 在配置里禁用 demo Server 后 resume：用户拒绝降级 → 返回退出码 1 并附明晰原因
    config_path.write_text(
        f"""
[mcp.servers.demo]
command = {sys.executable!r}
args = [{str(fake_mcp_script)!r}]
enabled = false
""".strip(),
        encoding="utf-8",
    )
    _StubUI.confirm_answer = False
    assert await cli._run_async(_make_args("resume", session_id)) == 1
    assert any("disabled in config.toml" in line for line in _StubUI.last_missing_details)

    # 6) 用户确认剔除缺失工具继续 → 成功恢复且只保留内置工具，并附加缓存重建提示
    _StubUI.confirm_answer = True
    assert await cli._run_async(_make_args("resume", session_id)) == 0
    resumed_degraded = _StubUI.loops[-1]
    assert not any(n.startswith("mcp__") for n in resumed_degraded.registry.names())
    assert "read_file" in resumed_degraded.registry.names()
    _, last_warnings = _StubUI.mcp_statuses[-1]
    assert any("prefix cache will reset" in w for w in last_warnings)


async def test_terminal_banner_displays_mcp_summary_and_warnings(
    fake_mcp_script: Path,
    tmp_path: Path,
) -> None:
    """启动面板应显示 MCP 行、接入 MCP 时 Mode 行简写，并在下方展示黄色告警"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(oimate_home=tmp_path / ".oimate")
    store = SessionStore.create(cfg.sessions_dir, session_id="mcp-banner")

    manager = McpManager(
        [
            McpServerSpec(
                name="demo",
                command=sys.executable,
                args=(str(fake_mcp_script),),
                cwd=workspace,
                startup_timeout_s=10.0,
            )
        ]
    )
    try:
        mcp_tools = await manager.start_all()
        output = io.StringIO()
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            ui = TerminalUI(console=Console(file=output, color_system=None, width=200))
            ui.set_mcp_status(
                manager.connected_servers,
                ["MCP server 'broken' skipped: command not found"],
            )
            loop = AgentLoop(
                provider=MockModelAdapter([]),
                store=store,
                registry=ToolRegistry([ShellTool(), *mcp_tools]),
                gatekeeper=Gatekeeper(cfg.policy),
                workspace=workspace,
                config=cfg,
            )
            pipe.send_text("/exit\r")
            await ui.run(loop)

        rendered = output.getvalue()
        assert "Mode:      agent (1 built-in, 6 MCP)" in rendered
        assert "MCP:       demo (6 tools)" in rendered
        assert "MCP server 'broken' skipped" in rendered
    finally:
        await manager.close_all()


async def test_terminal_confirm_resume_without_missing_tools() -> None:
    """验证缺失工具恢复确认：非交互直接返回 False，交互终端 y 放行、默认回车/n 拒绝"""
    details = ["mcp__demo__echo: MCP server 'demo' is not configured in config.toml"]

    # 非交互控制台直接安全返回 False
    non_tty_buf = io.StringIO()
    non_tty_ui = TerminalUI(
        console=Console(file=non_tty_buf, color_system=None, force_terminal=False)
    )
    assert await non_tty_ui.confirm_resume_without_missing_tools(details) is False
    assert "Missing Tools on Resume" in non_tty_buf.getvalue()

    # 交互控制台：输入 y 返回 True，空回车返回 False
    tty_buf = io.StringIO()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        tty_ui = TerminalUI(console=Console(file=tty_buf, color_system=None, force_terminal=True))
        pipe.send_text("y\r\r")
        assert await tty_ui.confirm_resume_without_missing_tools(details) is True
        assert await tty_ui.confirm_resume_without_missing_tools(details) is False

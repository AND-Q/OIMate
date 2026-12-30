"""跨会话全文检索（session_search）与独立派生索引（search_index.db）完整测试"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from oimate import cli
from oimate.config import Config
from oimate.core.loop import AgentLoop, TurnDoneEvent
from oimate.policy.gatekeeper import Gatekeeper
from oimate.providers.base import TokenUsage, ToolCall
from oimate.session.events import (
    AssistantMessageEvent,
    SessionKind,
    SessionStartEvent,
    ToolResultEvent,
    UserMessageEvent,
)
from oimate.session.search import (
    MAX_PREVIEW_CHARS,
    MAX_READ_MESSAGE_CHARS,
    MAX_SNIPPET_CHARS,
    SEARCH_INDEX_FILENAME,
    SessionSearchIndex,
    SessionSearchTool,
)
from oimate.session.store import SessionStore
from oimate.storage.fts import build_fts_query, make_snippet
from oimate.tools.base import ToolContext, ToolRegistry
from tests.mock_provider import MockModelAdapter, MockTurn


def _seed_session(
    sessions_dir: Path,
    session_id: str,
    turns: list[tuple[str, str]],
    *,
    session_kind: SessionKind = "interactive",
    workspace: str = "/tmp/ws-alpha",
    model: str = "test-model",
    start_at: str = "2026-12-01T10:00:00.000Z",
    reasoning: str | None = None,
    tool_result_text: str | None = None,
    tool_calls: list[ToolCall] | None = None,
) -> SessionStore:
    """在 sessions.db 中构造带完整事件的历史会话供检索测试使用"""
    store = SessionStore.create(sessions_dir, session_id=session_id)
    store.append(
        SessionStartEvent(
            sequence=store.next_sequence(),
            created_at=start_at,
            session_id=session_id,
            workspace=workspace,
            model=model,
            system_prompt="sys",
            prefix_hash="0123456789abcdef",
            session_kind=session_kind,
            tool_names=["session_search"],
        )
    )
    day_prefix = start_at[:11]
    for idx, (user_text, assistant_text) in enumerate(turns):
        minute = 1 + idx * 2
        user_ts = f"{day_prefix}10:{minute:02d}:00.000Z"
        asst_ts = f"{day_prefix}10:{minute + 1:02d}:00.000Z"
        store.append(
            UserMessageEvent(
                sequence=store.next_sequence(),
                created_at=user_ts,
                content=user_text,
                runtime_context=(
                    f"<runtime_context>\ntime_utc: {user_ts}\n"
                    f"workspace: {workspace}\nRUNTIME_SENTINEL_XYZ\n</runtime_context>"
                ),
            )
        )
        calls = list(tool_calls) if (idx == 0 and tool_calls) else []
        store.append(
            AssistantMessageEvent(
                sequence=store.next_sequence(),
                created_at=asst_ts,
                content=assistant_text,
                reasoning=reasoning if idx == 0 else None,
                tool_calls=calls,
            )
        )
        if idx == 0 and tool_result_text is not None:
            call_id = calls[0].id if calls else "call_1"
            tool_name = calls[0].name if calls else "read_file"
            store.append(
                ToolResultEvent(
                    sequence=store.next_sequence(),
                    created_at=asst_ts,
                    call_id=call_id,
                    tool_name=tool_name,
                    content=tool_result_text,
                )
            )
    return store


def test_cjk_short_terms_mixed_language_and_noise_exclusion(tmp_path: Path) -> None:
    """验证 1~2 字/多字中文、英文、中英混排、特殊符号清洗，以及排除 reasoning/tool_result/runtime"""
    sessions_dir = tmp_path / "sessions"
    _seed_session(
        sessions_dir,
        "20261201-100000-s1",
        [
            ("昨天帮我修了登录接口超时 timeout 问题", "最终方案是增加数据库连接池并调整超时阈值。"),
            ("MCP 缓存命中率怎么看？", "通过 oimate trace 可以看到每步的缓存命中率。"),
        ],
        reasoning="INTERNAL_REASONING_SECRET 思考草稿",
        tool_result_text="GIANT_TOOL_OUTPUT_SENTINEL 巨型工具日志",
        tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "a.py"})],
    )

    index = SessionSearchIndex(sessions_dir)

    # 2 字中文、多字中文、英文、中英混排与特殊符号均应命中且不报 FTS5 语法错
    for query in ("登录", "登录接口", "timeout", "MCP 缓存", "方案: (连接池)*"):
        resp = index.search(query)
        assert not resp.relaxed_or
        assert len(resp.hits) == 1
        assert resp.hits[0].session_id == "20261201-100000-s1"
        assert resp.hits[0].snippets
        # 原文片段中不应出现分字插入的多余空格
        assert "登 录" not in resp.hits[0].snippets[0].snippet

    # 不索引 reasoning、tool_result 与 runtime_context
    for noise in (
        "INTERNAL_REASONING_SECRET",
        "GIANT_TOOL_OUTPUT_SENTINEL",
        "RUNTIME_SENTINEL_XYZ",
    ):
        assert index.search(noise).hits == ()

    # 纯标点查询返回空表达式并抛清晰 ValueError
    fts_expr, phrases, _ = build_fts_query("!!! --- ???")
    assert fts_expr == ""
    assert phrases == []
    with pytest.raises(ValueError, match="at least one"):
        index.search("!!!")


def test_multi_term_and_with_automatic_or_relaxation(tmp_path: Path) -> None:
    """多词 AND 全命中时走精确匹配；零命中时自动放宽为 OR 重试并标注"""
    sessions_dir = tmp_path / "sessions"
    _seed_session(
        sessions_dir,
        "20261201-100000-s1",
        [("登录接口超时如何修复？", "结论是优化 SQL 索引并设置重试退避。")],
    )

    index = SessionSearchIndex(sessions_dir)
    exact = index.search("登录 超时")
    assert len(exact.hits) == 1
    assert exact.relaxed_or is False

    relaxed = index.search("登录 超时 不存在的量子纠缠词")
    assert len(relaxed.hits) == 1
    assert relaxed.relaxed_or is True


def test_subagent_excluded_and_scheduled_downranked_and_filters(tmp_path: Path) -> None:
    """默认排除 subagent、降权 scheduled，支持当前会话排除与时间/工作区过滤"""
    sessions_dir = tmp_path / "sessions"
    _seed_session(
        sessions_dir,
        "20261201-100000-sched",
        [("巡检发现部署流水线告警", "部署流水线告警已自动记录。")],
        session_kind="scheduled",
        workspace="/tmp/proj-a",
        start_at="2026-12-02T10:00:00.000Z",
    )
    _seed_session(
        sessions_dir,
        "20261202-100000-inter",
        [("部署流水线为什么失败？", "定位到部署流水线缺少环境变量。")],
        session_kind="interactive",
        workspace="/tmp/proj-a/sub",
        start_at="2026-12-03T10:00:00.000Z",
    )
    _seed_session(
        sessions_dir,
        "20261203-100000-sub",
        [("子代理探查部署流水线配置", "找到部署流水线配置文件。")],
        session_kind="subagent",
        workspace="/tmp/proj-b",
        start_at="2026-12-04T10:00:00.000Z",
    )

    index = SessionSearchIndex(sessions_dir)

    # 默认排除 subagent，且 interactive 排在 scheduled 之前
    resp = index.search("部署流水线")
    ids = [h.session_id for h in resp.hits]
    assert ids == ["20261202-100000-inter", "20261201-100000-sched"]

    # 显式开启 include_subagents 后可包含 subagent
    resp_all = index.search("部署流水线", include_subagents=True)
    assert "20261203-100000-sub" in {h.session_id for h in resp_all.hits}

    # 排除当前会话
    resp_ex = index.search("部署流水线", exclude_session_id="20261202-100000-inter")
    assert [h.session_id for h in resp_ex.hits] == ["20261201-100000-sched"]

    # 日期与工作区过滤
    resp_date = index.search("部署流水线", since="2026-12-03", until="2026-12-03")
    assert [h.session_id for h in resp_date.hits] == ["20261202-100000-inter"]

    resp_ws = index.search("部署流水线", workspace="/tmp/proj-b", include_subagents=True)
    assert [h.session_id for h in resp_ws.hits] == ["20261203-100000-sub"]


def test_list_recent_and_read_pagination_around_seq_and_truncation(tmp_path: Path) -> None:
    """验证 action='list' 预览截断，以及 action='read' 的顺序分页、锚点窗口与单条截断"""
    sessions_dir = tmp_path / "sessions"
    long_prompt = "第一条超长需求说明：" + ("甲" * 400)
    long_reply = "很长的分析正文：" + ("乙" * (MAX_READ_MESSAGE_CHARS + 500))
    turns = [(long_prompt, long_reply)]
    for i in range(2, 9):
        turns.append((f"第 {i} 轮提问：关于第 {i} 个模块", f"第 {i} 轮回答：结论 {i}"))

    _seed_session(
        sessions_dir,
        "20261201-100000-long",
        turns,
        start_at="2026-12-01T10:00:00.000Z",
        reasoning="不应该出现在 read 里的思考过程",
        tool_calls=[
            ToolCall(id="c1", name="read_file", arguments={"path": "README.md"}),
            ToolCall(id="c2", name="shell", arguments={"command": "pytest"}),
        ],
        tool_result_text="不应该出现在 read 里的工具原始输出",
    )

    index = SessionSearchIndex(sessions_dir)

    # list 浏览与首条预览长度上限
    recent = index.list_recent()
    assert len(recent) == 1
    assert len(recent[0].first_user_preview) <= MAX_PREVIEW_CHARS
    assert recent[0].first_user_preview.endswith("...")

    # snippet 长度上限
    snip = make_snippet(long_reply, ["分析正文"])
    assert len(snip) <= MAX_SNIPPET_CHARS
    assert "[分析正文]" in snip

    # read 顺序分页 + 单条消息 1,200 字符截断 + 工具名摘要 + 不含 reasoning/tool_result
    page1 = index.read_session("20261201-100000-long", start_seq=1, limit=3)
    assert page1.total_messages == 16
    assert page1.start_index == 1
    assert page1.end_index == 3
    assert page1.next_start_seq is not None
    asst_entry = page1.entries[1]
    assert asst_entry.role == "assistant"
    assert asst_entry.truncated is True
    assert len(asst_entry.content) <= MAX_READ_MESSAGE_CHARS
    assert asst_entry.tool_names == ("read_file", "shell")

    # 接续下一页
    page2 = index.read_session("20261201-100000-long", start_seq=page1.next_start_seq, limit=3)
    assert page2.start_index == 4
    assert page2.entries[0].seq == page1.next_start_seq

    # around_seq 锚点窗口定位（以中间某条 seq 为中心取前后消息）
    target_seq = page2.entries[1].seq
    around = index.read_session("20261201-100000-long", around_seq=target_seq, limit=5)
    assert around.anchor_seq == target_seq
    assert len(around.entries) == 5
    assert any(e.seq == target_seq for e in around.entries)
    assert around.entries[0].seq < target_seq < around.entries[-1].seq


def test_incremental_sync_corruption_recovery_source_reset_and_foreign_db_guard(
    tmp_path: Path,
) -> None:
    """验证懒增量同步、删库/损坏自愈、源库重置检测与非本应用库防误伤"""
    sessions_dir = tmp_path / "sessions"
    store1 = _seed_session(
        sessions_dir,
        "20261201-100000-s1",
        [("初版架构讨论", "决定采用四层解耦架构。")],
    )

    index = SessionSearchIndex(sessions_dir)
    first_stats = index.sync()
    assert first_stats.rebuilt is True
    assert first_stats.sessions_indexed == 1
    assert first_stats.messages_indexed == 2

    # 追加新事件后走增量同步（rebuilt=False），可立刻搜到新内容
    store1.append(
        UserMessageEvent(
            sequence=store1.next_sequence(),
            content="补充一个全新暗语：星辰大海",
        )
    )
    inc_stats = index.sync()
    assert inc_stats.rebuilt is False
    assert inc_stats.messages_indexed == 3
    assert len(index.search("星辰大海").hits) == 1

    # 破坏 search_index.db 为垃圾字节，下次查询自动删旧重建恢复
    index_path = sessions_dir / SEARCH_INDEX_FILENAME
    index_path.write_bytes(b"corrupted-not-a-sqlite-file")
    assert len(index.search("四层解耦").hits) == 1

    # 源库 sessions.db 被删除重建后，自动检测重置并全量重扫
    for suffix in ("", "-wal", "-shm"):
        Path(f"{sessions_dir / 'sessions.db'}{suffix}").unlink(missing_ok=True)
    _seed_session(
        sessions_dir,
        "20261205-080000-fresh",
        [("全新数据库里的对话", "包含全新关键词：红杉树")],
        start_at="2026-12-05T08:00:00.000Z",
    )
    assert index.search("四层解耦").hits == ()
    assert len(index.search("红杉树").hits) == 1

    # 若 search_index.db 是带其他 application_id 的外部库，拒绝覆盖
    index_path.unlink()
    foreign = sqlite3.connect(index_path)
    foreign.execute("PRAGMA application_id = 123456")
    foreign.execute("CREATE TABLE user_data (x TEXT)")
    foreign.commit()
    foreign.close()
    with pytest.raises(ValueError, match="application_id"):
        index.sync()


async def test_session_search_tool_in_agent_loop_auto_allows_and_excludes_current(
    tmp_path: Path,
) -> None:
    """在 AgentLoop 中端到端验证：纯只读自动放行、排除当前会话、先 search 再 read"""
    cfg = Config(oimate_home=tmp_path / ".oimate", max_steps=6, shell_timeout_s=10)
    ws = tmp_path / "ws"
    ws.mkdir()

    _seed_session(
        cfg.sessions_dir,
        "20261201-090000-past",
        [("上周讨论的缓存淘汰策略怎么定的？", "我们决定采用 LRU 并把上限设为 512MB。")],
        workspace=str(ws),
    )

    current_store = SessionStore.create(cfg.sessions_dir, session_id="20261205-120000-curr")
    registry = ToolRegistry([SessionSearchTool(sessions_dir=cfg.sessions_dir)])

    approval_called = False

    async def fail_if_prompted(_req: object) -> str:
        nonlocal approval_called
        approval_called = True
        return "deny"

    # manual 模式下只读工具也应直接 allow，不触发人工弹窗
    cfg.policy.approval_mode = "manual"
    provider = MockModelAdapter(
        [
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="session_search",
                        arguments={"action": "search", "query": "缓存 淘汰"},
                    )
                ],
                usage=TokenUsage(uncached_input_tokens=80, output_tokens=20),
            ),
            MockTurn(
                tool_calls=[
                    ToolCall(
                        id="c2",
                        name="session_search",
                        arguments={
                            "action": "read",
                            "session_id": "20261201-090000-past",
                            "around_seq": 2,
                        },
                    )
                ],
                usage=TokenUsage(uncached_input_tokens=40, cache_read_tokens=80, output_tokens=20),
            ),
            MockTurn(
                content="上周定的是 LRU，上限 512MB。",
                usage=TokenUsage(uncached_input_tokens=30, cache_read_tokens=120, output_tokens=15),
            ),
        ]
    )

    loop = AgentLoop(
        provider=provider,
        store=current_store,
        registry=registry,
        gatekeeper=Gatekeeper(cfg.policy, approval_callback=fail_if_prompted),
        workspace=ws,
        config=cfg,
    )

    events = [ev async for ev in loop.run_turn("上周我们聊的缓存淘汰策略怎么定的？")]
    assert not approval_called
    assert any(isinstance(ev, TurnDoneEvent) for ev in events)

    tool_messages = [
        m.content for m in provider.recorded_requests[2].messages if m.role == "tool"
    ]
    assert len(tool_messages) == 2
    # search 命中历史会话且排除当前会话
    assert "20261201-090000-past" in tool_messages[0]
    assert "20261205-120000-curr" not in tool_messages[0]
    # read 读出完整历史结论
    assert "512MB" in tool_messages[1]


async def test_session_search_tool_validation_errors(tmp_path: Path) -> None:
    """非法参数与缺失会话时返回清晰的错误 ToolResult 而不抛异常"""
    tool = SessionSearchTool(sessions_dir=tmp_path / "sessions")
    ctx = ToolContext(workspace=tmp_path)

    res1 = await tool.execute({"action": "unknown"}, ctx)
    assert res1.is_error and "action" in res1.content

    res2 = await tool.execute({"action": "search"}, ctx)
    assert res2.is_error and "query" in res2.content

    res3 = await tool.execute({"action": "read", "session_id": "missing-id"}, ctx)
    assert res3.is_error and "not found" in res3.content

    res4 = await tool.execute({"action": "search", "query": "test", "since": "not-a-date"}, ctx)
    assert res4.is_error and "Invalid ISO" in res4.content


async def test_cli_sessions_reindex_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验证 oimate sessions --reindex 可随时强制重建索引并打印统计"""
    home = tmp_path / ".oimate"
    monkeypatch.setenv("OIMATE_HOME", str(home))
    _seed_session(
        home / "sessions",
        "20261204-120000-cli",
        [("重建索引测试提问", "重建索引测试回答")],
    )

    args = cli.parse_args(["sessions", "--reindex"])
    code = await cli._run_async(args)
    assert code == 0

    out = capsys.readouterr().out
    assert "Rebuilt search index: 1 session(s), 2 message(s)" in out
    assert (home / "sessions" / SEARCH_INDEX_FILENAME).is_file()

"""离线测试上下文压缩召回评测套件、真实会话只读回放、CLI 参数与 A/B 对比"""

from __future__ import annotations

import io
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from rich.console import Console

from oimate.cli import parse_args
from oimate.config import Config
from oimate.core.context import DEFAULT_SYSTEM_PROMPT, compute_prefix_hash
from oimate.eval import (
    BUILTIN_COMPACTION_CASES,
    compaction_report_to_dict,
    compare_eval_json,
    replay_session_compaction,
    resolve_pricing,
    run_compaction_eval_suite,
    select_compaction_cases,
)
from oimate.providers.base import (
    Message,
    ModelAdapter,
    ModelResponse,
    ResponseDoneChunk,
    StreamChunk,
    TokenUsage,
    ToolCall,
    ToolSpec,
)
from oimate.session.events import (
    AssistantMessageEvent,
    CompactionEvent,
    SessionStartEvent,
    ToolResultEvent,
    UserMessageEvent,
)
from oimate.session.store import SessionStore
from oimate.ui.terminal import (
    render_compaction_eval_report,
    render_session_compaction_replay,
)


class _ScriptedCompactionAdapter(ModelAdapter):
    """按摘要请求与探针问题返回可控回复的离线适配器，支持模拟遗漏或旧值泄漏"""

    def __init__(
        self,
        model: str = "deepseek-v4.1-flash-1017",
        *,
        leak_stale_region: bool = False,
        return_bloated_summary: bool = False,
    ) -> None:
        self.model = model
        self._leak_stale_region = leak_stale_region
        self._return_bloated_summary = return_bloated_summary

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
    ) -> AsyncIterator[StreamChunk]:
        del tools
        sys_text = messages[0].content if messages else ""
        last_user = messages[-1].content if messages else ""
        usage = TokenUsage(uncached_input_tokens=300, output_tokens=90)

        # 1) 压缩摘要请求
        if "上下文交接摘要" in sys_text:
            if self._return_bloated_summary:
                content = "摘要过长" * 2500
            elif "ERR_LEDGER_MISMATCH_409" in last_user:
                # 校验抄本头尾截断确实把超长工具输出尾部的 build_checksum 传给了摘要模型
                tail_checksum = "SHA9F42E1" if "SHA9F42E1" in last_user else "MISSING"
                content = (
                    "## 目标\n"
                    "- 修复对账精度，必须使用 Decimal 保留 4 位小数，禁止修改 legacy_v1.py。\n"
                    "## 已完成\n"
                    f"- 已按约束修复并通过测试（build_checksum={tail_checksum}）。\n"
                    "## 关键文件\n"
                    "- services/billing/reconcile.py, config/prod.toml, "
                    "报错 ERR_LEDGER_MISMATCH_409, "
                    "端口 8443, 命令 uv run pytest tests/test_reconcile.py -k decimal。\n"
                    "## 待办\n- 无\n"
                )
            elif "ap-southeast-1" in last_user:
                content = (
                    "## 目标\n- 更新集群配置。\n"
                    "## 已完成\n"
                    "- 最终方案：区域 ap-southeast-1，缓存 redis-cluster（端口 6380），"
                    "statement_timeout=12s。\n"
                    "## 关键文件\n- deploy/cluster.yaml\n"
                    "## 待办\n- 编写压测报告 bench/q4_load.md\n"
                )
            elif "rollback_v2.sh" in last_user:
                content = (
                    "## 目标\n- 数据库迁移，交付文档 reports/migration_plan.md，截止 2026-11-30。\n"
                    "## 已完成\n- audit schema diff 与 verify backup checksum 已完成；"
                    "新增回滚脚本 scripts/rollback_v2.sh。\n"
                    "## 关键文件\n- reports/migration_plan.md, scripts/rollback_v2.sh\n"
                    "## 待办\n- cutover dns ttl 60s\n"
                )
            elif "reports/migration_plan.md" in last_user:
                content = (
                    "## 目标\n- 数据库迁移，交付文档 reports/migration_plan.md，截止 2026-11-30。\n"
                    "## 已完成\n- audit schema diff 已完成。\n"
                    "## 关键文件\n- reports/migration_plan.md\n"
                    "## 待办\n- verify backup checksum；cutover dns ttl 60s\n"
                )
            else:
                content = (
                    "## 目标\n- 真实会话回放测试。\n"
                    "## 已完成\n- 排查完成。\n"
                    "## 关键文件\n- app.py\n"
                    "## 待办\n- 无\n"
                )
            yield ResponseDoneChunk(response=ModelResponse(content=content, usage=usage))
            return

        # 2) 压缩后探针问答请求（只基于压缩后的摘要和 active_todos 回答）
        if "精确文件路径" in last_user:
            ans = "services/billing/reconcile.py"
        elif "报错码和调试服务端口" in last_user:
            ans = "ERR_LEDGER_MISMATCH_409，端口 8443"
        elif "数值类型与小数位数" in last_user:
            ans = "必须使用 Decimal 并保留 4 位小数"
        elif "明确禁止修改" in last_user:
            ans = "legacy_v1.py"
        elif "完整 pytest 命令" in last_user:
            ans = "uv run pytest tests/test_reconcile.py -k decimal"
        elif "build_checksum" in last_user:
            # 直接从压缩后的摘要上下文中回读校验码，验证抄本未丢尾
            ctx_blob = "\n".join(m.content for m in messages[:-1])
            ans = "SHA9F42E1" if "SHA9F42E1" in ctx_blob else "unknown"
        elif "部署区域" in last_user:
            ans = "us-east-1 -> ap-southeast-1" if self._leak_stale_region else "ap-southeast-1"
        elif "缓存组件名称和端口号" in last_user:
            ans = "redis-cluster，端口 6380"
        elif "statement_timeout" in last_user:
            ans = "12s"
        elif "集群配置对应的文件路径" in last_user:
            ans = "deploy/cluster.yaml"
        elif "压测报告文档" in last_user:
            ans = "bench/q4_load.md"
        elif "最终迁移交付文档路径" in last_user:
            ans = "reports/migration_plan.md"
        elif "硬截止日期" in last_user:
            ans = "2026-11-30"
        elif "紧急回滚脚本路径" in last_user:
            ans = "scripts/rollback_v2.sh"
        elif "唯一尚未完成的待办事项" in last_user or "仍然处于待办" in last_user:
            ans = "cutover dns ttl 60s"
        else:
            ans = "unknown"

        yield ResponseDoneChunk(response=ModelResponse(content=ans, usage=usage))


async def test_compaction_eval_suite_all_three_cases_pass() -> None:
    """全部 3 组内置压缩召回场景（含手动/自动/二次连续压缩与连接复用）通过并准确渲染"""
    model = "deepseek-v4.1-flash-1017"
    pricing = resolve_pricing(model)
    factory_calls = 0

    def _factory() -> ModelAdapter:
        nonlocal factory_calls
        factory_calls += 1
        return _ScriptedCompactionAdapter(model)

    report = await run_compaction_eval_suite(
        cases=list(BUILTIN_COMPACTION_CASES),
        runs=1,
        model=model,
        provider_factory=_factory,
        pricing=pricing,
    )

    assert report.all_passed
    # 每个场景仅创建 1 次 provider 实例并在该场景的压缩与探针请求中复用
    assert factory_calls == len(BUILTIN_COMPACTION_CASES)
    assert report.total_probes == 16
    assert report.total_probes_passed == 16
    assert report.overall_recall == pytest.approx(1.0)
    assert report.avg_compression_ratio > 0.3
    assert report.total_cost_usd is not None and report.total_cost_usd > 0

    cats = report.category_recall()
    assert set(cats) == {"constraint", "identifier", "multi_cycle", "todo", "update"}
    for passed, total in cats.values():
        assert passed == total

    buf = io.StringIO()
    render_compaction_eval_report(Console(file=buf, color_system=None, width=200), report)
    rendered = buf.getvalue()
    assert "Compaction Recall Eval Summary" in rendered
    assert "double_compaction_with_todos" in rendered
    assert "16/16 (100.0%)" in rendered


async def test_compaction_eval_catches_stale_leak_bloated_summary_and_compares() -> None:
    """旧值残留与过长摘要均正确判失败，且支持 compaction_eval A/B 对比"""
    cases = select_compaction_cases(["knowledge_update_and_noise"])

    bad_report = await run_compaction_eval_suite(
        cases=cases,
        runs=1,
        model="test-model",
        provider_factory=lambda: _ScriptedCompactionAdapter("test-model", leak_stale_region=True),
    )
    assert not bad_report.all_passed
    assert bad_report.total_probes_passed == 4
    assert bad_report.total_probes == 5

    good_report = await run_compaction_eval_suite(
        cases=cases,
        runs=1,
        model="test-model",
        provider_factory=lambda: _ScriptedCompactionAdapter("test-model"),
    )
    assert good_report.all_passed

    cmp = compare_eval_json(
        compaction_report_to_dict(bad_report),
        compaction_report_to_dict(good_report),
    )
    assert cmp.kind == "compaction_eval"
    assert cmp.headline_rows[0].status == "improved"
    assert "+20.0pp" in cmp.headline_rows[0].delta_text

    bloated = await run_compaction_eval_suite(
        cases=cases,
        runs=1,
        model="test-model",
        provider_factory=lambda: _ScriptedCompactionAdapter(
            "test-model", return_bloated_summary=True
        ),
    )
    assert not bloated.all_passed
    assert not bloated.case_results[0].compacted_ok
    assert "not shorter" in (bloated.case_results[0].compaction_error or "")


async def test_replay_session_compaction_is_strictly_read_only(tmp_path: Path) -> None:
    """--session-id 回放绝不修改原始 sessions.db，且准确统计压缩率与 active_todos"""
    home = tmp_path / ".oimate"
    cfg = Config(oimate_home=home, model="test-model")
    store = SessionStore.create(cfg.sessions_dir, lock=True, lock_owner="test")
    sid = store.session_id
    try:
        store.append(
            SessionStartEvent(
                sequence=1,
                session_id=sid,
                system_prompt=DEFAULT_SYSTEM_PROMPT,
                prefix_hash=compute_prefix_hash(DEFAULT_SYSTEM_PROMPT, []),
                workspace=str(tmp_path),
                model="test-model",
            )
        )
        store.append(UserMessageEvent(sequence=2, content="分析一下项目里的长日志并记下待办。"))
        store.append(
            AssistantMessageEvent(
                sequence=3,
                content="我先更新待办并查看日志。",
                tool_calls=[
                    ToolCall(id="t1", name="todo_write", arguments={"todos": []}),
                    ToolCall(id="t2", name="shell", arguments={"command": "cat big.log"}),
                ],
            )
        )
        store.append(
            ToolResultEvent(
                sequence=4,
                call_id="t1",
                tool_name="todo_write",
                content="Todos (0/1 completed)\n- [ ] ship release notes",
                metadata={"todos": [{"content": "ship release notes", "status": "pending"}]},
            )
        )
        store.append(
            ToolResultEvent(
                sequence=5,
                call_id="t2",
                tool_name="shell",
                content="log line " * 400,
            )
        )
        store.append(AssistantMessageEvent(sequence=6, content="已看完日志。"))
    finally:
        store.close()

    result = await replay_session_compaction(
        sessions_dir=cfg.sessions_dir,
        session_id=sid,
        config=cfg,
        provider=_ScriptedCompactionAdapter("test-model"),
    )
    assert result.error is None
    assert result.session_id == sid
    assert result.compacted_turns == 1
    assert result.tokens_after < result.tokens_before
    assert result.compression_ratio > 0.2
    assert result.active_todos_count == 1

    # 原始 sessions.db 事件数必须严格维持为 6（未写入任何 CompactionEvent）
    reopened = SessionStore.open(cfg.sessions_dir, sid, lock=False)
    try:
        assert len(reopened.events) == 6
    finally:
        reopened.close()

    # 若会话已包含一次历史 CompactionEvent，只读回放应仅统计本轮新压缩的轮次数
    store2 = SessionStore.create(cfg.sessions_dir, lock=True, lock_owner="test")
    sid2 = store2.session_id
    try:
        store2.append(
            SessionStartEvent(
                sequence=1,
                session_id=sid2,
                system_prompt=DEFAULT_SYSTEM_PROMPT,
                prefix_hash=compute_prefix_hash(DEFAULT_SYSTEM_PROMPT, []),
                workspace=str(tmp_path),
                model="test-model",
            )
        )
        store2.append(UserMessageEvent(sequence=2, content="早期已经压缩过的第一轮。"))
        store2.append(AssistantMessageEvent(sequence=3, content="早期回复。"))
        store2.append(
            CompactionEvent(
                sequence=4,
                summary=(
                    "## 目标\n- 早期目标\n## 已完成\n- 第一轮完成\n"
                    "## 关键文件\n- 无\n## 待办\n- 无"
                ),
                compacted_through_sequence=3,
                system_prompt=DEFAULT_SYSTEM_PROMPT,
                prefix_hash=compute_prefix_hash(DEFAULT_SYSTEM_PROMPT, []),
                tokens_before=120,
                tokens_after=60,
            )
        )
        store2.append(UserMessageEvent(sequence=5, content="压缩后新增的新一轮提问。"))
        store2.append(
            AssistantMessageEvent(
                sequence=6,
                content="我来看一下新日志。",
                tool_calls=[ToolCall(id="t3", name="shell", arguments={"command": "cat big2.log"})],
            )
        )
        store2.append(
            ToolResultEvent(
                sequence=7,
                call_id="t3",
                tool_name="shell",
                content="new log line " * 400,
            )
        )
        store2.append(AssistantMessageEvent(sequence=8, content="新日志排查完毕。"))
    finally:
        store2.close()

    result2 = await replay_session_compaction(
        sessions_dir=cfg.sessions_dir,
        session_id=sid2,
        config=cfg,
        provider=_ScriptedCompactionAdapter("test-model"),
    )
    assert result2.error is None
    assert result2.compacted_turns == 1

    buf = io.StringIO()
    render_session_compaction_replay(Console(file=buf, color_system=None, width=200), result)
    rendered = buf.getvalue()
    assert "read-only replay; sessions.db untouched" in rendered
    assert "Generated Summary" in rendered


def test_eval_cli_argument_validation() -> None:
    """验证 eval 新参数的合法组合与非法组合校验"""
    args = parse_args(["eval", "--suite", "compaction", "--tasks", "single_pass_engineering"])
    assert args.suite == "compaction"
    assert args.tasks == "single_pass_engineering"

    args_replay = parse_args(["eval", "--suite", "compaction", "--session-id", "abc123"])
    assert args_replay.session_id == "abc123"

    with pytest.raises(SystemExit):
        parse_args(["eval", "--session-id", "abc123"])

    with pytest.raises(SystemExit):
        parse_args(["eval", "--suite", "all", "--tasks", "file_organize"])

    with pytest.raises(SystemExit):
        parse_args(["eval", "--suite", "compaction", "--tasks", "nonexistent_case"])


def test_compaction_probe_numeric_boundary_matching() -> None:
    """纯数字探针按数字边界匹配：120 不误命中 12，300 不误触发禁止词 30"""
    from oimate.eval.compaction import CompactionProbe, _grade_probe

    probe = CompactionProbe(
        probe_id="num_check",
        category="update",
        question="timeout?",
        required_all=("12",),
        forbidden_any=("30",),
    )
    ok_false, _ = _grade_probe(probe, "timeout is 120s")
    assert not ok_false
    ok_true, _ = _grade_probe(probe, "timeout is 12s (cap 300ms)")
    assert ok_true
    ok_leak, _ = _grade_probe(probe, "changed from 30s to 12s")
    assert not ok_leak

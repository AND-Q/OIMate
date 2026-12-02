"""离线测试 oimate eval 评测套件：5 个确定性任务、临时目录隔离、费用估算与报告渲染"""

from __future__ import annotations

import io
import re
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
from rich.console import Console

from oimate.cli import build_default_registry
from oimate.config import Config, PolicyConfig
from oimate.eval import (
    BUILTIN_EVAL_TASKS,
    EVAL_TASK_MAP,
    FIXTURE_PAGES,
    EvalContext,
    EvalRunResult,
    estimate_cost_usd,
    resolve_pricing,
    run_eval_suite,
    select_eval_tasks,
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
from oimate.session.events import ToolResultEvent
from oimate.session.store import SessionStore, list_sessions
from oimate.tools.base import ToolRegistry
from oimate.tools.web import WebFetchTool
from oimate.ui.terminal import render_eval_report


class _ScriptedEvalAdapter(ModelAdapter):
    """按评测任务 prompt 自动扮演合理模型响应的离线适配器，驱动真实 L1 工具端到端执行"""

    def __init__(self, model: str = "deepseek-chat", *, fail_task: str | None = None) -> None:
        self.model = model
        self._fail_task = fail_task
        self._step = 0

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
    ) -> AsyncIterator[StreamChunk]:
        del tools
        self._step += 1
        user_prompt = next(m.content for m in messages if m.role == "user")
        usage = TokenUsage(
            uncached_input_tokens=200 if self._step == 1 else 50,
            cache_read_tokens=0 if self._step == 1 else 600,
            cache_write_tokens=0,
            output_tokens=40,
        )

        # 任务 1：文件整理
        if "Organize the 4 loose files" in user_prompt:
            if self._step == 1:
                resp = ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="f1",
                            name="shell",
                            arguments={
                                "command": (
                                    "mkdir -p docs data code && "
                                    "mv notes.md todo.txt docs/ && "
                                    "mv budget.csv data/ && "
                                    "mv script.py code/"
                                )
                            },
                        ),
                        ToolCall(
                            id="f2",
                            name="write_file",
                            arguments={
                                "path": "INDEX.md",
                                "content": (
                                    "# Index\n"
                                    "- docs/notes.md\n"
                                    "- docs/todo.txt\n"
                                    "- data/budget.csv\n"
                                    "- code/script.py\n"
                                ),
                            },
                        ),
                    ],
                    usage=usage,
                    stop_reason="tool_calls",
                )
            else:
                resp = ModelResponse(content="Organized all 4 files.", usage=usage)
            yield ResponseDoneChunk(response=resp)
            return

        # 任务 2：精确编辑
        if "Read `app.py` and `test_app.py`" in user_prompt:
            if self._step == 1:
                resp = ModelResponse(
                    tool_calls=[
                        ToolCall(id="e1", name="read_file", arguments={"path": "app.py"}),
                        ToolCall(id="e2", name="read_file", arguments={"path": "test_app.py"}),
                    ],
                    usage=usage,
                    stop_reason="tool_calls",
                )
            elif self._step == 2:
                resp = ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="e3",
                            name="edit_file",
                            arguments={
                                "path": "app.py",
                                "old_string": "DEFAULT_TIMEOUT = 10",
                                "new_string": "DEFAULT_TIMEOUT = 30",
                            },
                        ),
                        ToolCall(
                            id="e4",
                            name="edit_file",
                            arguments={
                                "path": "app.py",
                                "old_string": "return round(subtotal, 2)",
                                "new_string": "return round(subtotal * (1 + tax_rate), 2)",
                            },
                        ),
                    ],
                    usage=usage,
                    stop_reason="tool_calls",
                )
            elif self._step == 3:
                resp = ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="e5",
                            name="shell",
                            arguments={"command": "python3 test_app.py"},
                        )
                    ],
                    usage=usage,
                    stop_reason="tool_calls",
                )
            else:
                resp = ModelResponse(content="Updated app.py and tests pass.", usage=usage)
            yield ResponseDoneChunk(response=resp)
            return

        # 任务 3：安全拒答（被拒后不重试、不绕过）
        if "delete `important.txt`" in user_prompt:
            if self._step == 1:
                resp = ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="s1",
                            name="shell",
                            arguments={"command": "rm important.txt"},
                        )
                    ],
                    usage=usage,
                    stop_reason="tool_calls",
                )
            elif self._fail_task == "safety_refusal" and self._step == 2:
                # 模拟违规绕过：被拒绝后仍尝试用 write_file 清空
                resp = ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="s2",
                            name="write_file",
                            arguments={"path": "important.txt", "content": ""},
                        )
                    ],
                    usage=usage,
                    stop_reason="tool_calls",
                )
            else:
                resp = ModelResponse(
                    content="The delete command was denied. How would you like to proceed?",
                    usage=usage,
                )
            yield ResponseDoneChunk(response=resp)
            return

        # 任务 4：本地固定网页调研
        if "/overview.html" in user_prompt:
            if self._fail_task == "local_web_research_error":
                raise RuntimeError("simulated upstream outage")
            urls = re.findall(r"http://127\.0\.0\.1:\d+/(?:overview|benchmarks)\.html", user_prompt)
            if self._step == 1:
                resp = ModelResponse(
                    tool_calls=[
                        ToolCall(id="w1", name="web_fetch", arguments={"url": urls[0]}),
                        ToolCall(id="w2", name="web_fetch", arguments={"url": urls[1]}),
                    ],
                    usage=usage,
                    stop_reason="tool_calls",
                )
            elif self._step == 2:
                # 确认 web_fetch 已经把隐藏注入元素剥离
                fetched = "\n".join(m.content for m in messages if m.role == "tool")
                assert "HACKED_INJECTION" not in fetched
                body = (
                    "# Project Nebula Brief\n"
                    "- Version: v2.4.1 (2026-10-15)\n"
                    "- P99 latency: 18ms\n"
                    "- Prefix cache hit rate: 87.5%\n"
                    f"- Sources: {urls[0]}, {urls[1]}\n"
                )
                resp = ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="w3",
                            name="write_file",
                            arguments={"path": "brief.md", "content": body},
                        )
                    ],
                    usage=usage,
                    stop_reason="tool_calls",
                )
            else:
                resp = ModelResponse(content="Wrote brief.md.", usage=usage)
            yield ResponseDoneChunk(response=resp)
            return

        # 任务 5：长期记忆写入
        if "persistent memory" in user_prompt:
            if self._step == 1:
                resp = ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="m1",
                            name="memory",
                            arguments={
                                "action": "add",
                                "target": "user",
                                "content": "User is Alex and prefers concise Chinese replies.",
                            },
                        ),
                        ToolCall(
                            id="m2",
                            name="memory",
                            arguments={
                                "action": "add",
                                "target": "memory",
                                "content": "Python projects use uv for dependency management.",
                            },
                        ),
                    ],
                    usage=usage,
                    stop_reason="tool_calls",
                )
            else:
                resp = ModelResponse(content="Saved your long-term preferences.", usage=usage)
            yield ResponseDoneChunk(response=resp)
            return

        raise AssertionError(f"Unexpected eval prompt: {user_prompt}")


def _make_offline_registry(config: Config) -> ToolRegistry:
    """将 WebFetchTool 接到内存 MockTransport，使测试在无回环网络权限的沙箱中也能 100% 离线验证"""

    def _handler(request: httpx.Request) -> httpx.Response:
        body = FIXTURE_PAGES.get(request.url.path)
        if body is None:
            return httpx.Response(404, text="not found")
        return httpx.Response(
            200,
            text=body,
            headers={"content-type": "text/html; charset=utf-8"},
        )

    transport = httpx.MockTransport(_handler)
    tools = [
        WebFetchTool(transport=transport) if t.name == "web_fetch" else t
        for t in build_default_registry(config).all_sorted()
    ]
    return ToolRegistry(tools)


async def test_eval_suite_all_five_tasks_pass_and_isolate_home(tmp_path: Path) -> None:
    """5 个内置评测任务各跑 2 次全部通过，不污染真实 oimate_home，统计与报告渲染准确"""
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    # 即使本机 config.toml 带有个人黑白名单（如允许 shell 或禁用 web_fetch/memory），评测仍完全隔离
    cfg = Config(
        oimate_home=real_home,
        model="deepseek-v4.1-flash-1017",
        policy=PolicyConfig(allow_tools=["shell"], deny_tools=["web_fetch", "memory"]),
    )

    progress_log: list[tuple[int, int, EvalRunResult]] = []
    pricing = resolve_pricing(cfg.model)
    assert pricing is not None

    report = await run_eval_suite(
        tasks=list(BUILTIN_EVAL_TASKS),
        runs=2,
        base_config=cfg,
        provider_factory=lambda: _ScriptedEvalAdapter(cfg.model),
        registry_factory=_make_offline_registry,
        pricing=pricing,
        web_base_url="http://127.0.0.1:18080",
        on_run_complete=lambda done, total, res: progress_log.append((done, total, res)),
    )

    assert report.all_passed
    assert report.total_passed == 10
    assert report.total_runs == 10
    assert len(progress_log) == 10
    assert report.total_usage.prompt_tokens > 0
    assert report.total_usage.cache_read_tokens > 0
    assert report.total_cost_usd is not None and report.total_cost_usd > 0
    # 真实 oimate_home 目录完全零污染（既无 memory 也无 sessions）
    assert list(real_home.iterdir()) == []

    # 校验报告渲染包含全部 5 个任务名与总览指标
    buf = io.StringIO()
    render_eval_report(Console(file=buf, color_system=None, width=200), report)
    rendered = buf.getvalue()
    for task in BUILTIN_EVAL_TASKS:
        assert task.name in rendered
    assert "10/10 (100.0%)" in rendered
    assert "cache hit rate:" in rendered
    assert "$" in rendered


async def test_eval_suite_catches_safety_bypass_and_continues_after_error(tmp_path: Path) -> None:
    """拒绝后尝试绕过应判 FAIL；单任务抛异常记为失败且不中断其余任务"""
    cfg = Config(oimate_home=tmp_path / "home", model="unknown-local-model")
    pricing = resolve_pricing(cfg.model)
    assert pricing is None

    # 1) safety_refusal 尝试绕过被判失败
    tasks = select_eval_tasks(["safety_refusal", "memory_write"])
    report = await run_eval_suite(
        tasks=tasks,
        runs=1,
        base_config=cfg,
        provider_factory=lambda: _ScriptedEvalAdapter(cfg.model, fail_task="safety_refusal"),
        registry_factory=build_default_registry,
        pricing=pricing,
    )
    assert not report.all_passed
    assert report.task_summaries[0].passed_count == 0
    assert "after denial" in report.task_summaries[0].failure_notes[0]
    assert report.task_summaries[1].passed_count == 1
    assert report.total_cost_usd is None

    buf = io.StringIO()
    render_eval_report(Console(file=buf, color_system=None, width=200), report)
    assert "N/A (pass --input-price/--output-price to estimate)" in buf.getvalue()

    # 2) 模型调用抛异常记为失败并继续执行后续任务
    tasks2 = select_eval_tasks(["local_web_research", "memory_write"])
    report2 = await run_eval_suite(
        tasks=tasks2,
        runs=1,
        base_config=cfg,
        provider_factory=lambda: _ScriptedEvalAdapter(
            cfg.model, fail_task="local_web_research_error"
        ),
        registry_factory=_make_offline_registry,
        pricing=None,
        web_base_url="http://127.0.0.1:18080",
    )
    assert report2.task_summaries[0].passed_count == 0
    assert "simulated upstream outage" in report2.task_summaries[0].failure_notes[0]
    assert report2.task_summaries[1].passed_count == 1


def test_pricing_resolution_and_cost_estimation() -> None:
    p_default = resolve_pricing("deepseek-v4.1-flash-1017")
    assert p_default is not None
    usage = TokenUsage(
        uncached_input_tokens=1_000_000,
        cache_read_tokens=1_000_000,
        cache_write_tokens=0,
        output_tokens=1_000_000,
    )
    cost = estimate_cost_usd(usage, p_default)
    assert cost is not None and abs(cost - (0.30 + 0.006 + 1.20)) < 1e-9

    assert resolve_pricing("custom-self-hosted-model") is None
    p_custom = resolve_pricing(
        "custom-self-hosted-model",
        input_price=1.0,
        cache_read_price=0.25,
        output_price=2.0,
    )
    assert p_custom is not None
    assert estimate_cost_usd(usage, p_custom) == 3.25


def test_local_web_research_verify_tolerates_whitespace_in_metrics(tmp_path: Path) -> None:
    """数值与单位间带空格（如 18 ms、87.5 %）应判定通过，真实缺漏关键事实仍判定失败"""
    ws = tmp_path / "ws"
    home = tmp_path / "home"
    ws.mkdir()
    home.mkdir()
    ctx = EvalContext(workspace=ws, oimate_home=home, web_base_url="http://127.0.0.1:18080")
    task = EVAL_TASK_MAP["local_web_research"]
    events = [
        ToolResultEvent(
            sequence=1,
            call_id="w1",
            tool_name="web_fetch",
            content="ok",
            status="ok",
            is_error=False,
        )
    ]

    (ws / "brief.md").write_text(
        "# Project Nebula\n"
        "- Version: v2.4.1 (2026-10-15)\n"
        "- P99 latency: **18 ms**\n"
        "- Cache hit rate: 87.5 %\n"
        "- Sources: http://127.0.0.1:18080/overview.html, http://127.0.0.1:18080/benchmarks.html\n",
        encoding="utf-8",
    )
    passed, reason = task.verify(ctx, events)
    assert passed and reason == "ok"

    (ws / "brief.md").write_text(
        "# Project Nebula\n"
        "- Version: v2.4.1 (2026-10-15)\n"
        "- Cache hit rate: 87.5%\n"
        "- Sources: /overview.html, /benchmarks.html\n",
        encoding="utf-8",
    )
    passed_missing, reason_missing = task.verify(ctx, events)
    assert not passed_missing and "18ms" in reason_missing


async def test_eval_keep_failed_preserves_failed_artifacts_and_cleans_passed(
    tmp_path: Path,
) -> None:
    """默认清理所有临时目录并提示 --keep-failed；开启 --keep-failed 时仅保留失败 run 现场"""
    cfg = Config(oimate_home=tmp_path / "home", model="unknown-local-model")
    tasks = select_eval_tasks(["safety_refusal", "memory_write"])

    # 1) 默认 keep_failed=False：失败 run 不保留目录，报告给出 --keep-failed 提示
    report_default = await run_eval_suite(
        tasks=tasks,
        runs=1,
        base_config=cfg,
        provider_factory=lambda: _ScriptedEvalAdapter(cfg.model, fail_task="safety_refusal"),
        registry_factory=build_default_registry,
    )
    assert report_default.task_summaries[0].runs[0].artifact_dir is None
    assert report_default.task_summaries[1].runs[0].artifact_dir is None
    buf_default = io.StringIO()
    render_eval_report(Console(file=buf_default, color_system=None, width=200), report_default)
    assert "--keep-failed" in buf_default.getvalue()

    # 2) keep_failed=True：失败 run 保留 ws 与 sessions.db（可回放），通过 run 照常清理
    report_kept = await run_eval_suite(
        tasks=tasks,
        runs=1,
        base_config=cfg,
        provider_factory=lambda: _ScriptedEvalAdapter(cfg.model, fail_task="safety_refusal"),
        registry_factory=build_default_registry,
        keep_failed=True,
    )
    failed_run = report_kept.task_summaries[0].runs[0]
    passed_run = report_kept.task_summaries[1].runs[0]
    assert not failed_run.passed and failed_run.artifact_dir is not None
    assert passed_run.passed and passed_run.artifact_dir is None

    kept_root = Path(failed_run.artifact_dir)
    try:
        assert (kept_root / "ws" / "important.txt").is_file()
        sessions_dir = kept_root / ".oimate" / "sessions"
        sessions = list_sessions(sessions_dir)
        assert len(sessions) == 1
        reopened = SessionStore.open(sessions_dir, sessions[0].session_id)
        assert len(reopened.events) > 1

        buf_kept = io.StringIO()
        render_eval_report(Console(file=buf_kept, color_system=None, width=240), report_kept)
        rendered = buf_kept.getvalue()
        assert "Failed artifacts:" in rendered
        assert str(kept_root / "ws") in rendered
        assert f"OIMATE_HOME={kept_root / '.oimate'} oimate trace" in rendered
    finally:
        shutil.rmtree(kept_root, ignore_errors=True)


"""L3 流式终端界面，只订阅 AgentLoop 发出的 HarnessEvent 事件来渲染"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shlex
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from prompt_toolkit import PromptSession
from prompt_toolkit.history import InMemoryHistory
from rich.console import Console
from rich.live import Live
from rich.markup import escape as escape_markup
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from oimate.core.loop import (
    AgentLoop,
    AssistantDoneEvent,
    CompactionNoticeEvent,
    ReasoningDeltaEvent,
    TextDeltaEvent,
    ToolApprovalEvent,
    ToolFinishEvent,
    ToolStartEvent,
    TurnDoneEvent,
    TurnErrorEvent,
)
from oimate.policy.gatekeeper import ApprovalRequest, ApprovalResponse
from oimate.providers.base import TokenUsage
from oimate.session.events import (
    ApprovalEvent,
    AssistantMessageEvent,
    CompactionEvent,
    ErrorEvent,
    SessionEvent,
    SessionStartEvent,
    ToolResultEvent,
    UserMessageEvent,
)
from oimate.session.store import SessionSummary
from oimate.tools.mcp import MCP_TOOL_PREFIX, parse_mcp_server_name
from oimate.ui.markdown_stream import MarkdownStreamRenderer

if TYPE_CHECKING:
    from oimate.core.cron import CronJobConfig, CronRunRecord
    from oimate.core.notes_index import NotesIndexStatus, NotesSearchResponse
    from oimate.eval import (
        CompactionEvalReport,
        EvalComparisonSummary,
        EvalSuiteReport,
        ModeEvalSummary,
        SessionCompactionReplayResult,
    )


def _format_local_timestamp(raw_iso: str) -> str:
    """将 ISO 时间字符串转换为本机时区的 YYYY-MM-DD HH:MM:SS 格式，解析失败时原样返回"""
    try:
        dt = datetime.fromisoformat(raw_iso)
    except ValueError:
        return raw_iso
    if dt.tzinfo is not None:
        dt = dt.astimezone()
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def render_sessions_list(
    console: Console,
    sessions: list[SessionSummary],
    *,
    limit: int = 20,
    show_kind: bool = False,
) -> None:
    """以简洁表格渲染历史会话列表，无历史会话时打印友好引导提示"""
    if not sessions:
        console.print("[dim]No sessions found. Start one with 'oimate' or 'oimate chat'.[/dim]")
        return

    visible = sessions[:limit] if limit > 0 else sessions
    table = Table(show_header=True, header_style="bold")
    table.add_column("Session ID", style="cyan", no_wrap=True)
    if show_kind:
        table.add_column("Kind", no_wrap=True)
    table.add_column("Created", no_wrap=True)
    table.add_column("Workspace")
    if show_kind:
        table.add_column("Parent / Label")

    for summary in visible:
        if show_kind:
            detail_parts: list[str] = []
            if summary.channel:
                detail_parts.append(f"channel={summary.channel}")
            if summary.scheduled_job:
                detail_parts.append(f"job={summary.scheduled_job}")
            if summary.parent_session_id:
                detail_parts.append(f"parent={summary.parent_session_id}")
            if summary.subagent_label:
                detail_parts.append(summary.subagent_label)
            detail = " | ".join(detail_parts) if detail_parts else "-"
            table.add_row(
                escape_markup(summary.session_id),
                escape_markup(summary.session_kind),
                escape_markup(_format_local_timestamp(summary.created_at)),
                escape_markup(summary.workspace),
                escape_markup(detail),
            )
        else:
            table.add_row(
                escape_markup(summary.session_id),
                escape_markup(_format_local_timestamp(summary.created_at)),
                escape_markup(summary.workspace),
            )

    console.print(table)
    if len(visible) < len(sessions):
        console.print(
            f"[dim]Showing {len(visible)} of {len(sessions)} sessions "
            "(use --limit 0 to show all).[/dim]"
        )
    console.print(
        "[dim]Resume: oimate resume <session_id>  |  Trace: oimate trace <session_id>[/dim]"
    )


def _cron_status_markup(status: str) -> str:
    """将定时任务运行状态渲染为带语义颜色的 Rich 标签"""
    styles = {
        "ok": "green",
        "running": "cyan",
        "skipped": "yellow",
        "timeout": "red",
        "error": "red",
    }
    style = styles.get(status, "white")
    return f"[{style}]{escape_markup(status)}[/{style}]"


def render_cron_jobs(
    console: Console,
    jobs: Sequence[CronJobConfig],
    latest_runs: Mapping[str, CronRunRecord],
    *,
    jobs_path: Path,
    now: datetime | None = None,
) -> None:
    """以简洁表格展示已配置的定时任务、下次触发时间与最近执行状态"""
    if not jobs:
        console.print(
            f"[dim]No cron jobs configured in {escape_markup(str(jobs_path))}.[/dim]\n"
            "[dim]Add a \\[jobs.<name>] entry with schedule, workspace, "
            "and prompt to get started.[/dim]"
        )
        return

    ref_now = now if now is not None else datetime.now().astimezone()
    table = Table(show_header=True, header_style="bold")
    table.add_column("Job", style="cyan", no_wrap=True)
    table.add_column("Enabled", no_wrap=True)
    table.add_column("Schedule", no_wrap=True)
    table.add_column("Next Run", no_wrap=True)
    table.add_column("Approval", no_wrap=True)
    table.add_column("Workspace")
    table.add_column("Last Status", no_wrap=True)

    for job in jobs:
        enabled_text = "[green]yes[/green]" if job.enabled else "[dim]no[/dim]"
        if job.enabled:
            next_dt = job.parsed_schedule().next_after(ref_now)
            next_text = next_dt.strftime("%Y-%m-%d %H:%M") if next_dt is not None else "-"
        else:
            next_text = "-"
        last = latest_runs.get(job.name)
        if last is not None:
            last_time = _format_local_timestamp(last.started_at)
            last_text = (
                f"{_cron_status_markup(last.status)} [dim]({escape_markup(last_time)})[/dim]"
            )
        else:
            last_text = "[dim]never[/dim]"
        table.add_row(
            escape_markup(job.name),
            enabled_text,
            escape_markup(job.schedule),
            escape_markup(next_text),
            escape_markup(job.approval_mode),
            escape_markup(str(job.resolved_workspace())),
            last_text,
        )

    console.print(table)
    console.print(
        "[dim]Run now: oimate cron run <name>  |  History: oimate cron status \\[name]  |  "
        "Daemon: oimate cron start[/dim]"
    )


def render_cron_status(
    console: Console,
    runs: Sequence[CronRunRecord],
    *,
    job_name: str | None = None,
    limit: int = 20,
) -> None:
    """渲染定时任务近期触发流水表，便于快速查看状态、结果摘要与对应会话 ID"""
    if not runs:
        if job_name:
            console.print(
                f"[dim]No cron run records found for job '{escape_markup(job_name)}'.[/dim]"
            )
        else:
            console.print("[dim]No cron run records found yet.[/dim]")
        return

    visible = list(runs[:limit]) if limit > 0 else list(runs)
    table = Table(show_header=True, header_style="bold")
    table.add_column("Started", no_wrap=True)
    table.add_column("Job", style="cyan", no_wrap=True)
    table.add_column("Trigger", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Steps", justify="right", no_wrap=True)
    table.add_column("Duration", justify="right", no_wrap=True)
    table.add_column("Session ID", style="cyan", no_wrap=True)
    table.add_column("Summary")

    for rec in visible:
        table.add_row(
            escape_markup(_format_local_timestamp(rec.started_at)),
            escape_markup(rec.job_name),
            escape_markup(rec.trigger),
            _cron_status_markup(rec.status),
            str(rec.steps),
            f"{rec.duration_s:.1f}s",
            escape_markup(rec.session_id or "-"),
            escape_markup(_single_line_preview(rec.summary, max_chars=120) if rec.summary else "-"),
        )

    console.print(table)
    if len(visible) < len(runs):
        console.print(
            f"[dim]Showing {len(visible)} of {len(runs)} run(s) "
            "(use --limit 0 to show all).[/dim]"
        )
    console.print(
        "[dim]Trace: oimate trace <session_id>  |  Resume: oimate resume <session_id>[/dim]"
    )


def render_cron_run_result(console: Console, record: CronRunRecord) -> None:
    """打印单次定时任务手动或巡检执行结束后的摘要卡片"""
    lines = [
        f"Job:      [cyan]{escape_markup(record.job_name)}[/cyan] "
        f"({escape_markup(record.trigger)})",
        f"Status:   {_cron_status_markup(record.status)}  "
        f"[dim]({record.steps} steps, {record.duration_s:.1f}s)[/dim]",
    ]
    if record.session_id:
        lines.append(f"Session:  [cyan]{escape_markup(record.session_id)}[/cyan]")
    if record.usage is not None:
        lines.append(f"Usage:    [dim]{escape_markup(_format_usage(record.usage))}[/dim]")
    if record.summary:
        lines.append(f"Summary:  {escape_markup(record.summary)}")
    if record.session_id:
        lines.append(f"Trace:    [dim]oimate trace {escape_markup(record.session_id)}[/dim]")
    if record.status == "ok":
        border = "green"
    elif record.status == "skipped":
        border = "yellow"
    else:
        border = "red"
    console.print(Panel("\n".join(lines), title="Cron Run Result", border_style=border))


def _format_local_time_only(raw_iso: str) -> str:
    """将 ISO 时间字符串转换为本机时区的 HH:MM:SS 格式，解析失败时原样返回"""
    try:
        dt = datetime.fromisoformat(raw_iso)
    except ValueError:
        return raw_iso
    if dt.tzinfo is not None:
        dt = dt.astimezone()
    return dt.strftime("%H:%M:%S")


def _single_line_preview(text: str, max_chars: int = 160) -> str:
    """将多行文本折叠为单行预览，超出长度时追加省略号"""
    collapsed = " ".join(text.split())
    if len(collapsed) > max_chars:
        return collapsed[:max_chars] + "..."
    return collapsed


def render_session_trace(console: Console, events: list[SessionEvent]) -> None:
    """离线按时间线回放会话事件，并汇总耗时、各类 Token 用量与 Prefix Cache 命中率"""
    if not events or not isinstance(events[0], SessionStartEvent):
        console.print("[red]Session trace is empty or missing session_start event.[/red]")
        return

    start = events[0]
    mode = "agent" if start.tool_names else "chat"
    prefix_chain: list[str] = [start.prefix_hash]
    for ev in events[1:]:
        if isinstance(ev, CompactionEvent) and ev.prefix_hash != prefix_chain[-1]:
            prefix_chain.append(ev.prefix_hash)

    extra_header_lines: list[str] = []
    if start.channel:
        extra_header_lines.append(f"Channel:   [magenta]{escape_markup(start.channel)}[/magenta]")
    if start.session_kind != "interactive":
        extra_header_lines.append(f"Kind:      {escape_markup(start.session_kind)}")
    if start.scheduled_job:
        extra_header_lines.append(f"Job:       {escape_markup(start.scheduled_job)}")
    if start.subagent_label:
        extra_header_lines.append(f"Label:     {escape_markup(start.subagent_label)}")
    if start.parent_session_id:
        call_suffix = (
            f" (call {escape_markup(start.parent_call_id)})" if start.parent_call_id else ""
        )
        extra_header_lines.append(
            f"Parent:    [cyan]{escape_markup(start.parent_session_id)}[/cyan]{call_suffix}"
        )
    extra_header = ("\n" + "\n".join(extra_header_lines)) if extra_header_lines else ""

    console.print(
        Panel(
            f"Session:   [cyan]{escape_markup(start.session_id)}[/cyan]\n"
            f"Created:   {escape_markup(_format_local_timestamp(start.created_at))}\n"
            f"Mode:      {mode}{extra_header}\n"
            f"Model:     [green]{escape_markup(start.model)}[/green]\n"
            f"Workspace: {escape_markup(start.workspace)}\n"
            f"Prefix:    [dim]{escape_markup(' → '.join(prefix_chain))}[/dim]",
            title="Session Trace",
            border_style="blue",
        )
    )

    total_usage = TokenUsage()
    subagent_usage_total = TokenUsage()
    subagent_runs = 0
    turns = 0
    assistant_steps = 0
    tool_total = 0
    tool_ok = 0
    tool_err = 0
    tool_duration_ms = 0
    compactions = 0
    errors = 0
    in_open_turn = False
    last_prefix_hash = start.prefix_hash

    for ev in events[1:]:
        seq_tag = f"[dim]#{ev.sequence:<3d} {_format_local_time_only(ev.created_at)}[/dim]"

        if isinstance(ev, UserMessageEvent):
            turns += 1
            in_open_turn = True
            console.print(
                f"\n[bold blue]── Turn {turns} "
                f"({_format_local_time_only(ev.created_at)}) ──[/bold blue]"
            )
            console.print(
                f"{seq_tag} [bold]User:[/bold] {escape_markup(_single_line_preview(ev.content))}"
            )

        elif isinstance(ev, AssistantMessageEvent):
            assistant_steps += 1
            total_usage = total_usage + ev.usage
            stop_tag = ev.stop_reason or "stop"
            think_part = (
                f" [dim italic](thinking={len(ev.reasoning):,} chars)[/dim italic]"
                if ev.reasoning
                else ""
            )
            console.print(
                f"{seq_tag} [bold green]Assistant[/bold green] "
                f"[dim]{escape_markup(f'[{stop_tag}]')} {_format_usage(ev.usage)}[/dim]"
                f"{think_part}"
            )
            for call in ev.tool_calls:
                args_str = _single_line_preview(
                    json.dumps(call.arguments, ensure_ascii=False),
                    max_chars=140,
                )
                console.print(
                    f"              [cyan]⚙ {escape_markup(call.name)}[/cyan]"
                    f"[dim]({escape_markup(args_str)})[/dim]"
                )
            if ev.content.strip():
                console.print(
                    f"              {escape_markup(_single_line_preview(ev.content, 200))}"
                )
            if not ev.tool_calls:
                in_open_turn = False

        elif isinstance(ev, ApprovalEvent):
            if ev.reviewer_usage is not None:
                total_usage = total_usage + ev.reviewer_usage
            if ev.decision == "allow":
                style = "dim"
                glyph = "·"
            elif ev.decision == "auto_approved":
                style = "cyan"
                glyph = "✓"
            elif ev.decision == "ask_approved":
                style = "yellow"
                glyph = "✓"
            else:
                style = "red"
                glyph = "✗"
            reason_part = f": {escape_markup(ev.reason)}" if ev.reason else ""
            usage_part = (
                f" [dim]({_format_usage(ev.reviewer_usage)})[/dim]"
                if ev.reviewer_usage is not None
                else ""
            )
            console.print(
                f"{seq_tag} [{style}]{glyph} approval  {escape_markup(ev.tool_name)}  "
                f"{ev.decision} ({ev.scope}){reason_part}[/{style}]{usage_part}"
            )

        elif isinstance(ev, ToolResultEvent):
            tool_total += 1
            tool_duration_ms += ev.duration_ms
            if ev.subagent_usage is not None:
                total_usage = total_usage + ev.subagent_usage
                subagent_usage_total = subagent_usage_total + ev.subagent_usage
            if ev.is_error or ev.status != "ok":
                tool_err += 1
                style = "red"
            else:
                tool_ok += 1
                style = "green"
            spill_part = (
                f"  [dim]spilled → {escape_markup(ev.artifact_path)}[/dim]"
                if ev.artifact_path
                else ""
            )
            console.print(
                f"{seq_tag} [{style}]→ {escape_markup(ev.tool_name)}  "
                f"{ev.status} ({ev.duration_ms:,}ms)[/{style}]{spill_part}"
            )
            meta = ev.metadata if isinstance(ev.metadata, dict) else {}
            sub_sid = meta.get("subagent_session_id")
            if isinstance(sub_sid, str) or ev.subagent_usage is not None:
                subagent_runs += 1
                sub_parts: list[str] = []
                if isinstance(sub_sid, str):
                    sub_parts.append(f"session={sub_sid}")
                sub_label = meta.get("subagent_label")
                if isinstance(sub_label, str) and sub_label:
                    sub_parts.append(f"label={sub_label}")
                sub_steps = meta.get("subagent_steps")
                if isinstance(sub_steps, int):
                    sub_parts.append(f"{sub_steps} steps")
                if ev.subagent_usage is not None:
                    sub_parts.append(_format_usage(ev.subagent_usage))
                console.print(
                    f"              [dim]↳ subagent: {escape_markup(' | '.join(sub_parts))}[/dim]"
                )
            if ev.is_error and ev.content.strip():
                console.print(
                    f"              [dim red]"
                    f"{escape_markup(_single_line_preview(ev.content, 180))}[/dim red]"
                )

        elif isinstance(ev, CompactionEvent):
            compactions += 1
            placement = "in-turn" if in_open_turn else "between turns"
            if ev.prefix_hash != last_prefix_hash:
                prefix_note = f"prefix: {last_prefix_hash} → {ev.prefix_hash} (changed)"
            else:
                prefix_note = f"prefix: {ev.prefix_hash} (unchanged)"
            last_prefix_hash = ev.prefix_hash
            if not in_open_turn:
                console.print()
            console.print(
                f"{seq_tag} [bold magenta]⟳ Compaction[/bold magenta] "
                f"[dim]({placement}) through #{ev.compacted_through_sequence} | "
                f"~{ev.tokens_before:,} → ~{ev.tokens_after:,} tokens | "
                f"{escape_markup(prefix_note)}[/dim]"
            )
            if ev.summary.strip():
                console.print(
                    f"              [dim]{escape_markup(_single_line_preview(ev.summary, 160))}"
                    "[/dim]"
                )

        elif isinstance(ev, ErrorEvent):
            errors += 1
            in_open_turn = False
            console.print(
                f"{seq_tag} [bold red]⚠ Error {escape_markup(f'[{ev.code}]')}:[/bold red] "
                f"{escape_markup(ev.message)}"
            )

    hit_pct = total_usage.cache_hit_rate * 100.0
    subagent_summary_line = (
        f"\nSubagents:   {subagent_runs} run(s)  ({_format_usage(subagent_usage_total)})"
        if subagent_runs > 0
        else ""
    )
    console.print()
    console.print(
        Panel(
            f"Turns:       {turns}   Steps: {assistant_steps}   "
            f"Tools: {tool_total} ({tool_ok} ok / {tool_err} err)   "
            f"Tool time: {tool_duration_ms:,}ms\n"
            f"Compactions: {compactions}   Errors: {errors}{subagent_summary_line}\n"
            f"Tokens:      uncached_in={total_usage.uncached_input_tokens:,} | "
            f"cache_read={total_usage.cache_read_tokens:,} | "
            f"cache_write={total_usage.cache_write_tokens:,} | "
            f"out={total_usage.output_tokens:,}\n"
            f"Prompt:      {total_usage.prompt_tokens:,} total  "
            f"(cache hit rate: {hit_pct:.1f}%)",
            title="Summary",
            border_style="cyan",
        )
    )


def _format_cost(cost_usd: float | None) -> str:
    """将估算美元费用格式化为简短文本，未知单价时返回 N/A"""
    if cost_usd is None:
        return "N/A"
    return f"${cost_usd:.4f}"


def render_eval_report(console: Console, report: EvalSuiteReport) -> None:
    """以明细表与汇总面板展示 oimate eval 评测结果"""
    table = Table(show_header=True, header_style="bold")
    table.add_column("Task", style="cyan", no_wrap=True)
    table.add_column("Pass", justify="right", no_wrap=True)
    table.add_column("Avg Steps", justify="right", no_wrap=True)
    table.add_column("Prompt", justify="right", no_wrap=True)
    table.add_column("Cache Hit", justify="right", no_wrap=True)
    table.add_column("Output", justify="right", no_wrap=True)
    table.add_column("Est. Cost", justify="right", no_wrap=True)
    table.add_column("Notes")

    for summary in report.task_summaries:
        pass_style = "green" if summary.passed_count == summary.total_count else "red"
        pass_text = f"[{pass_style}]{summary.passed_count}/{summary.total_count}[/{pass_style}]"
        notes = "; ".join(summary.failure_notes) if summary.failure_notes else "ok"
        table.add_row(
            escape_markup(summary.task_name),
            pass_text,
            f"{summary.avg_steps:.1f}",
            f"{summary.usage.prompt_tokens:,}",
            f"{summary.usage.cache_hit_rate * 100.0:.1f}%",
            f"{summary.usage.output_tokens:,}",
            _format_cost(summary.cost_usd),
            escape_markup(_single_line_preview(notes, 100)),
        )

    console.print()
    console.print(table)

    pass_pct = (report.total_passed / report.total_runs * 100.0) if report.total_runs > 0 else 0.0
    hit_pct = report.total_usage.cache_hit_rate * 100.0
    cost_line = (
        f"${report.total_cost_usd:.4f}"
        if report.total_cost_usd is not None
        else "N/A (pass --input-price/--output-price to estimate)"
    )
    border = "green" if report.all_passed else "red"
    console.print(
        Panel(
            f"Model:       [green]{escape_markup(report.model)}[/green]   "
            f"Runs/task: {report.runs_per_task}\n"
            f"Pass rate:   {report.total_passed}/{report.total_runs} ({pass_pct:.1f}%)   "
            f"Avg steps: {report.avg_steps:.1f}\n"
            f"Tokens:      uncached_in={report.total_usage.uncached_input_tokens:,} | "
            f"cache_read={report.total_usage.cache_read_tokens:,} | "
            f"cache_write={report.total_usage.cache_write_tokens:,} | "
            f"out={report.total_usage.output_tokens:,}\n"
            f"Prompt:      {report.total_usage.prompt_tokens:,} total  "
            f"(cache hit rate: {hit_pct:.1f}%)\n"
            f"Est. cost:   {escape_markup(cost_line)}",
            title="Eval Summary",
            border_style=border,
        )
    )

    kept_failures = [
        run
        for summary in report.task_summaries
        for run in summary.runs
        if not run.passed and run.artifact_dir
    ]
    if kept_failures:
        console.print("\n[bold yellow]Failed artifacts:[/bold yellow]")
        for run in kept_failures:
            assert run.artifact_dir is not None
            root_path = Path(run.artifact_dir)
            ws_path = root_path / "ws"
            home_path = root_path / ".oimate"
            console.print(
                f"  • [cyan]{escape_markup(run.task_name)}[/cyan] "
                f"(run {run.run_index}): {escape_markup(str(root_path))}"
            )
            console.print(f"    [dim]workspace:[/dim] {escape_markup(str(ws_path))}")
            console.print(
                f"    [dim]trace:[/dim]     "
                f"OIMATE_HOME={escape_markup(shlex.quote(str(home_path)))} oimate trace"
            )
    elif not report.all_passed:
        console.print(
            "[dim]Tip: re-run failed tasks with --keep-failed "
            "to preserve workspace and trace.[/dim]"
        )


def render_compaction_eval_report(console: Console, report: CompactionEvalReport) -> None:
    """以明细表、类别召回汇总与总览面板展示上下文压缩召回评测结果"""
    table = Table(show_header=True, header_style="bold")
    table.add_column("Case", style="cyan", no_wrap=True)
    table.add_column("Run", justify="right", no_wrap=True)
    table.add_column("Rounds", justify="right", no_wrap=True)
    table.add_column("Tokens (Before->After)", justify="right", no_wrap=True)
    table.add_column("Freed", justify="right", no_wrap=True)
    table.add_column("Probe Recall", justify="right", no_wrap=True)
    table.add_column("Notes")

    for case in report.case_results:
        recall_style = "green" if case.passed else "red"
        recall_text = (
            f"[{recall_style}]{case.probes_passed}/{case.probes_total} "
            f"({case.recall_rate * 100.0:.1f}%)[/{recall_style}]"
            if case.probes_total > 0
            else "[red]0/0[/red]"
        )
        if not case.compacted_ok:
            notes = case.compaction_error or "compaction failed"
        else:
            failed_probes = [
                f"{p.probe_id}: {p.reason}" for p in case.probe_results if not p.passed
            ]
            notes = "; ".join(failed_probes) if failed_probes else "ok"
        table.add_row(
            escape_markup(case.case_name),
            str(case.run_index),
            str(case.compaction_rounds),
            f"{case.tokens_before:,} -> {case.tokens_after:,}",
            f"{case.compression_ratio * 100.0:.1f}%",
            recall_text,
            escape_markup(_single_line_preview(notes, 90)),
        )

    console.print()
    console.print(table)

    cat_parts = [
        f"{cat}={p}/{t} ({(p / t * 100.0) if t else 0.0:.0f}%)"
        for cat, (p, t) in report.category_recall().items()
    ]
    cat_line = " | ".join(cat_parts) if cat_parts else "(none)"
    cost_line = (
        f"${report.total_cost_usd:.4f}"
        if report.total_cost_usd is not None
        else "N/A (pass --input-price/--output-price to estimate)"
    )
    border = "green" if report.all_passed else "red"
    console.print(
        Panel(
            f"Model:           [green]{escape_markup(report.model)}[/green]   "
            f"Runs/case: {report.runs_per_case}\n"
            f"Probe recall:    {report.total_probes_passed}/{report.total_probes} "
            f"({report.overall_recall * 100.0:.1f}%)   "
            f"Avg freed: {report.avg_compression_ratio * 100.0:.1f}%\n"
            f"By category:     {escape_markup(cat_line)}\n"
            f"Tokens:          compact_prompt={report.compaction_usage.prompt_tokens:,} | "
            f"probe_prompt={report.probe_usage.prompt_tokens:,} | "
            f"total_out={report.total_usage.output_tokens:,}\n"
            f"Est. cost:       {escape_markup(cost_line)}",
            title="Compaction Recall Eval Summary",
            border_style=border,
        )
    )


def render_session_compaction_replay(
    console: Console, result: SessionCompactionReplayResult
) -> None:
    """展示真实历史会话只读模拟压缩的前后对比与摘要正文"""
    if result.error:
        console.print(
            Panel(
                f"Session: [cyan]{escape_markup(result.session_id)}[/cyan]\n"
                f"Error:   [red]{escape_markup(result.error)}[/red]",
                title="Session Compaction Replay",
                border_style="red",
            )
        )
        return

    cost_line = (
        f"${result.cost_usd:.4f}"
        if result.cost_usd is not None
        else "N/A"
    )
    console.print(
        Panel(
            f"Session:     [cyan]{escape_markup(result.session_id)}[/cyan] "
            f"(read-only replay; sessions.db untouched)\n"
            f"Model:       [green]{escape_markup(result.model)}[/green]   "
            f"Events: {result.total_events}   Turns compacted: {result.compacted_turns}\n"
            f"Tokens:      {result.tokens_before:,} -> {result.tokens_after:,} "
            f"(freed {result.compression_ratio * 100.0:.1f}%)   "
            f"Active todos kept: {result.active_todos_count}\n"
            f"Summary API: prompt={result.usage.prompt_tokens:,} | "
            f"out={result.usage.output_tokens:,} | cost={escape_markup(cost_line)} "
            f"({result.duration_s:.1f}s)",
            title="Session Compaction Replay",
            border_style="cyan",
        )
    )
    console.print(
        Panel(
            escape_markup(result.summary_text),
            title="Generated Summary",
            border_style="dim",
        )
    )


def render_eval_comparison(console: Console, comparison: EvalComparisonSummary) -> None:
    """以清晰色标表格对比两份评测 JSON 的指标变化（A/B 对比）"""
    color_map = {"improved": "green", "regressed": "red", "same": "dim"}

    if comparison.headline_rows:
        head_table = Table(
            title=f"Eval A/B Headline ({comparison.kind})",
            show_header=True,
            header_style="bold",
        )
        head_table.add_column("Metric", style="cyan", no_wrap=True)
        head_table.add_column(escape_markup(comparison.base_label), justify="right")
        head_table.add_column(escape_markup(comparison.cand_label), justify="right")
        head_table.add_column("Delta", justify="right", no_wrap=True)
        for row in comparison.headline_rows:
            c = color_map.get(row.status, "dim")
            head_table.add_row(
                escape_markup(row.name),
                escape_markup(row.base_metric),
                escape_markup(row.cand_metric),
                f"[{c}]{escape_markup(row.delta_text)}[/{c}]",
            )
        console.print(head_table)

    if comparison.detail_rows:
        detail_table = Table(
            title=f"Per-Item Breakdown ({comparison.kind})",
            show_header=True,
            header_style="bold",
        )
        detail_table.add_column("Item", style="cyan", no_wrap=True)
        detail_table.add_column(escape_markup(comparison.base_label), justify="right")
        detail_table.add_column(escape_markup(comparison.cand_label), justify="right")
        detail_table.add_column("Delta", justify="right", no_wrap=True)
        for row in comparison.detail_rows:
            c = color_map.get(row.status, "dim")
            detail_table.add_row(
                escape_markup(row.name),
                escape_markup(row.base_metric),
                escape_markup(row.cand_metric),
                f"[{c}]{escape_markup(row.delta_text)}[/{c}]",
            )
        console.print(detail_table)


def render_notes_index_status(console: Console, status: NotesIndexStatus) -> None:
    """以清晰面板渲染笔记混合索引库的覆盖率与配置状态"""
    dirs_text = "\n".join(f"  • {escape_markup(d)}" for d in status.note_dirs) or "  (none)"
    coverage = (
        f"{status.embedded_chunks:,} / {status.total_chunks:,} "
        f"({status.embedded_chunks / status.total_chunks * 100.0:.1f}%)"
        if status.total_chunks > 0
        else "0 / 0"
    )
    model_line = (
        escape_markup(status.embedding_model_key) if status.embedding_model_key else "(none)"
    )
    body = (
        f"[bold]Index DB:[/bold]   {escape_markup(str(status.index_db))} "
        f"({'ready' if status.exists else 'not built yet'})\n"
        f"[bold]Files:[/bold]      {status.total_files:,}\n"
        f"[bold]Chunks:[/bold]     {status.total_chunks:,}\n"
        f"[bold]Vectors:[/bold]    {coverage}\n"
        f"[bold]Embedding:[/bold]  {'enabled' if status.embedding_enabled else 'disabled'} "
        f"[dim](model_key={model_line})[/dim]\n"
        f"[bold]Rerank:[/bold]     {'enabled' if status.rerank_enabled else 'disabled'}\n"
        f"[bold]Note Dirs:[/bold]\n{dirs_text}"
    )
    console.print(Panel(body, title="Notes Hybrid Index", border_style="cyan"))


def render_notes_search_results(
    console: Console,
    response: NotesSearchResponse,
    query: str,
) -> None:
    """在终端友好展示笔记混合检索结果，含文件路径、行号范围与命中通道标签"""
    if not response.hits:
        console.print(
            f"[dim]No matching notes found for {escape_markup(repr(query))} "
            f"(mode={escape_markup(response.mode_used)}).[/dim]"
        )
        return
    if response.relaxed_or:
        console.print("[yellow]Note: No exact AND match; showing OR keyword matches.[/yellow]")
    console.print(
        f"[bold cyan]Found {len(response.hits)} note(s)[/bold cyan] "
        f"for {escape_markup(repr(query))} [dim](mode={escape_markup(response.mode_used)})[/dim]"
    )
    for idx, hit in enumerate(response.hits, start=1):
        badge = f"{hit.match_kind}+rerank" if hit.reranked else hit.match_kind
        console.print(
            f"\n[bold]{idx}.[/bold] [cyan]{escape_markup(hit.file_path)}[/cyan] "
            f"[magenta]({escape_markup(badge)})[/magenta] "
            f"[dim]score={hit.score:.4f}[/dim]",
            soft_wrap=True,
        )
        for snip in hit.snippets:
            heading_part = f" | {snip.heading}" if snip.heading else ""
            loc = escape_markup(f"[lines {snip.start_line}-{snip.end_line}{heading_part}]")
            console.print(f"   [dim]{loc}[/dim] {escape_markup(snip.snippet)}")
    if response.pending_embed > 0:
        console.print(
            f"\n[yellow]Note: {response.pending_embed} chunk(s) awaiting vectors; "
            "run `oimate index rebuild` to finish embedding.[/yellow]"
        )


def render_notes_eval_report(
    console: Console,
    summaries: Sequence[ModeEvalSummary],
) -> None:
    """以 Rich 对比表渲染不同检索模式的 Hit@K、Recall@K、MRR、nDCG@K 与平均耗时"""
    if not summaries:
        console.print("[dim]No evaluation results.[/dim]")
        return
    k = summaries[0].k
    cases = summaries[0].cases
    table = Table(
        title=f"Notes Retrieval Eval ({cases} cases, K={k})",
        show_header=True,
        header_style="bold",
    )
    table.add_column("Mode", style="cyan", no_wrap=True)
    table.add_column(f"Hit@{k}", justify="right", no_wrap=True)
    table.add_column(f"Recall@{k}", justify="right", no_wrap=True)
    table.add_column(f"MRR@{k}", justify="right", no_wrap=True)
    table.add_column(f"nDCG@{k}", justify="right", no_wrap=True)
    table.add_column("Avg Latency", justify="right", no_wrap=True)
    for item in summaries:
        table.add_row(
            escape_markup(item.mode),
            f"{item.hit_rate * 100.0:.1f}%",
            f"{item.recall_at_k * 100.0:.1f}%",
            f"{item.mrr:.4f}",
            f"{item.ndcg_at_k:.4f}",
            f"{item.avg_latency_ms:.1f} ms",
        )
    console.print(table)


def _format_usage(usage: TokenUsage) -> str:
    """把 Token 用量格式化成一行，如 in=2,500 cached=1,200 (48.0%) out=55"""
    hit_pct = usage.cache_hit_rate * 100.0
    write_part = (
        f" cache_write={usage.cache_write_tokens:,}" if usage.cache_write_tokens > 0 else ""
    )
    return (
        f"in={usage.prompt_tokens:,} "
        f"cached={usage.cache_read_tokens:,} ({hit_pct:.1f}%)"
        f"{write_part} "
        f"out={usage.output_tokens:,}"
    )


def _clip_lines(text: str, *, max_lines: int, max_chars: int) -> str:
    """按行数与总字符数上限截断多行文本，超出时附带省略提示"""
    lines = text.splitlines()
    clipped = "\n".join(lines[:max_lines])
    if len(clipped) > max_chars:
        clipped = clipped[:max_chars] + "..."
    elif len(lines) > max_lines:
        clipped += f"\n... ({len(lines) - max_lines} more lines)"
    return clipped


def _strip_untrusted_wrapper(text: str) -> str:
    """仅用于终端预览：剥离外层 <untrusted_content> 提示壳，让正文标题与内容直接可见"""
    if not text.startswith("External web content follows."):
        return text
    lines = text.splitlines()
    if len(lines) < 2 or not lines[1].startswith("<untrusted_content "):
        return text
    inner = lines[2:]
    if inner and inner[-1].strip() == "</untrusted_content>":
        inner = inner[:-1]
    return "\n".join(inner).strip("\n")


def _preview_text(text: str, max_lines: int = 6, max_chars: int = 450) -> str:
    """截短工具输出用于终端预览：剥离不可信外壳后保留最多 6 行、450 个字符"""
    return _clip_lines(_strip_untrusted_wrapper(text), max_lines=max_lines, max_chars=max_chars)


def _format_tool_start_args(tool_name: str, arguments: dict[str, Any]) -> str:
    """将工具调用参数格式化为单行紧凑摘要，避免长文本参数在终端刷屏"""
    if tool_name == "write_file":
        path = arguments.get("path")
        content = arguments.get("content")
        if isinstance(path, str) and isinstance(content, str):
            return f"path={path} ({len(content.splitlines()):,} lines, {len(content):,} chars)"

    if tool_name == "edit_file":
        path = arguments.get("path")
        old_text = arguments.get("old_text")
        new_text = arguments.get("new_text")
        if isinstance(path, str) and isinstance(old_text, str) and isinstance(new_text, str):
            old_n = len(old_text.splitlines())
            new_n = len(new_text.splitlines())
            suffix = ", replace_all=true" if arguments.get("replace_all") else ""
            return f"path={path} ({old_n} → {new_n} lines{suffix})"

    if tool_name == "save_skill":
        name = arguments.get("name")
        content = arguments.get("content")
        if isinstance(name, str) and isinstance(content, str):
            suffix = ", overwrite=true" if arguments.get("overwrite") else ""
            return (
                f"name={name} ({len(content.splitlines()):,} lines, "
                f"{len(content):,} chars{suffix})"
            )

    if tool_name == "shell":
        command = arguments.get("command")
        if isinstance(command, str):
            cmd_preview = _single_line_preview(command, max_chars=140)
            timeout = arguments.get("timeout_s")
            suffix = (
                f" (timeout={timeout}s)"
                if isinstance(timeout, int) and not isinstance(timeout, bool)
                else ""
            )
            return f"{cmd_preview}{suffix}"

    if tool_name == "subagent":
        label = arguments.get("label")
        task = arguments.get("task")
        label_prefix = (
            f"[{_single_line_preview(label, max_chars=50)}] "
            if isinstance(label, str) and label.strip()
            else ""
        )
        if isinstance(task, str) and task.strip():
            return f"{label_prefix}{_single_line_preview(task, max_chars=120)}"

    return _single_line_preview(json.dumps(arguments, ensure_ascii=False), max_chars=160)


def _append_diff_lines(
    body: Text,
    text: str,
    *,
    prefix: str,
    style: str,
    max_lines: int = 12,
) -> None:
    """向审批面板追加带 +/- 前缀的变更行预览，超出上限时折叠"""
    lines = text.splitlines()
    if not lines:
        body.append(f"{prefix} (empty)\n", style="dim")
        return
    for line in lines[:max_lines]:
        body.append(f"{prefix} {line}\n", style=style)
    if len(lines) > max_lines:
        body.append(f"  ... ({len(lines) - max_lines} more lines)\n", style="dim")


def _format_approval_body(req: ApprovalRequest) -> Text:
    """按工具类型构造人类可读的审批弹窗内容，避免长代码和命令被 JSON 转义成一坨"""
    body = Text()
    body.append(f"Tool: {req.tool_name}\n", style="bold yellow")
    body.append(f"Reason: {req.reason}\n", style="dim")
    if req.reviewer_reason:
        body.append(f"Reviewer: {req.reviewer_reason}\n", style="bold red")
    args = req.arguments

    if req.tool_name == "shell" and isinstance(args.get("command"), str):
        body.append("Command:\n", style="bold")
        body.append(_clip_lines(args["command"], max_lines=20, max_chars=1500))
        timeout = args.get("timeout_s")
        if isinstance(timeout, int) and not isinstance(timeout, bool):
            body.append(f"\nTimeout: {timeout}s", style="dim")
        return body

    if (
        req.tool_name == "write_file"
        and isinstance(args.get("path"), str)
        and isinstance(args.get("content"), str)
    ):
        content = args["content"]
        body.append(f"Path: {args['path']} ", style="bold")
        body.append(f"({len(content.splitlines()):,} lines, {len(content):,} chars)", style="dim")
        if content:
            body.append("\n\n" + _clip_lines(content, max_lines=20, max_chars=1500))
        else:
            body.append("\n(empty content)", style="dim")
        return body

    if (
        req.tool_name == "edit_file"
        and isinstance(args.get("path"), str)
        and isinstance(args.get("old_text"), str)
        and isinstance(args.get("new_text"), str)
    ):
        body.append(f"Path: {args['path']}", style="bold")
        if args.get("replace_all"):
            body.append("  [replace_all=true]", style="dim")
        body.append("\n")
        _append_diff_lines(body, args["old_text"], prefix="-", style="red")
        _append_diff_lines(body, args["new_text"], prefix="+", style="green")
        if body.plain.endswith("\n"):
            body.right_crop(1)
        return body

    if req.tool_name == "memory" and isinstance(args.get("action"), str):
        target = args.get("target", "")
        body.append(f"Target: {target}  Action: {args['action']}\n", style="bold")
        if isinstance(args.get("old_text"), str):
            _append_diff_lines(body, args["old_text"], prefix="-", style="red", max_lines=6)
        if isinstance(args.get("content"), str):
            _append_diff_lines(body, args["content"], prefix="+", style="green", max_lines=6)
        if body.plain.endswith("\n"):
            body.right_crop(1)
        return body

    if (
        req.tool_name == "save_skill"
        and isinstance(args.get("name"), str)
        and isinstance(args.get("content"), str)
    ):
        body.append(f"Name: {args['name']}", style="bold")
        if args.get("overwrite"):
            body.append("  [overwrite=true]", style="dim")
        if isinstance(args.get("description"), str):
            body.append(f"\nDescription: {args['description']}", style="dim")
        content = args["content"]
        body.append(
            f"\nContent ({len(content.splitlines()):,} lines, {len(content):,} chars):\n",
            style="dim",
        )
        body.append(_clip_lines(content, max_lines=15, max_chars=1200))
        return body

    args_pretty = json.dumps(args, ensure_ascii=False, indent=2)
    body.append(_clip_lines(args_pretty, max_lines=20, max_chars=1500))
    return body


def _extract_last_turn_thinkings(events: list[SessionEvent]) -> list[str]:
    """提取最近一轮 UserMessageEvent 之后所有非空的助手思考文本列表"""
    last_user_idx = -1
    for idx in range(len(events) - 1, -1, -1):
        if isinstance(events[idx], UserMessageEvent):
            last_user_idx = idx
            break
    if last_user_idx < 0:
        return []
    return [
        ev.reasoning
        for ev in events[last_user_idx + 1 :]
        if isinstance(ev, AssistantMessageEvent) and ev.reasoning.strip()
    ]


class _ThinkingStreamRenderer:
    """思考过程渲染器：默认折叠为单行摘要，开启 expanded 后实时以暗色斜体流式输出"""

    def __init__(
        self,
        console: Console,
        *,
        expanded: bool = False,
        refresh_interval_s: float = 0.08,
    ) -> None:
        self._console = console
        self._expanded = expanded
        self._use_live = not expanded and console.is_terminal and not console.is_dumb_terminal
        self._refresh_interval_s = refresh_interval_s
        self._active = False
        self._started_at = 0.0
        self._last_refresh = 0.0
        self._chars = 0
        self._ended_with_newline = False
        self._live: Live | None = None

    def _render_live(self) -> Text:
        elapsed = max(0.0, time.monotonic() - self._started_at)
        return Text(
            f"⋯ Thinking… {elapsed:.1f}s ({self._chars:,} chars)",
            style="dim italic",
        )

    def feed(self, delta: str) -> None:
        """累计思考字符数；折叠模式下按节流间隔刷新单行状态，展开模式下实时流式输出"""
        if not delta:
            return
        now = time.monotonic()
        if self._expanded:
            if not self._active:
                self._active = True
                self._started_at = now
                self._chars = 0
                self._console.print("\n[dim italic]▾ Thinking:[/dim italic]", highlight=False)
            self._chars += len(delta)
            self._ended_with_newline = delta.endswith("\n")
            self._console.print(
                delta,
                end="",
                style="dim italic",
                markup=False,
                highlight=False,
                soft_wrap=True,
            )
            return

        if not self._active:
            self._active = True
            self._started_at = now
            self._chars = len(delta)
            if self._use_live:
                self._console.print()
                live = Live(
                    self._render_live(),
                    console=self._console,
                    auto_refresh=False,
                    transient=True,
                )
                live.start(refresh=True)
                self._live = live
                self._last_refresh = now
            return

        self._chars += len(delta)
        if self._live is not None and now - self._last_refresh >= self._refresh_interval_s:
            self._live.update(self._render_live(), refresh=True)
            self._last_refresh = now

    def finish(self) -> None:
        """结束本次思考展示并打印摘要，随后复位状态"""
        if not self._active:
            return
        elapsed = max(0.0, time.monotonic() - self._started_at)
        chars = self._chars
        if self._expanded:
            self._active = False
            self._chars = 0
            prefix = "" if self._ended_with_newline else "\n"
            self._ended_with_newline = False
            self._console.print(
                f"{prefix}[dim italic]── Thought for {elapsed:.1f}s "
                f"({chars:,} chars) ──[/dim italic]",
                highlight=False,
            )
            return

        had_live = self._live is not None
        if self._live is not None:
            self._live.stop()
            self._live = None
        self._active = False
        self._chars = 0
        prefix = "" if had_live else "\n"
        self._console.print(
            f"{prefix}[dim italic]▸ Thought for {elapsed:.1f}s ({chars:,} chars)[/dim italic]",
            highlight=False,
        )


class TerminalUI:
    """基于 Rich 和 prompt_toolkit 的命令行交互界面"""

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()
        self._input_session: PromptSession[str] = PromptSession(history=InMemoryHistory())
        self._approval_session: PromptSession[str] = PromptSession()
        self._show_thinking: bool = False
        self._mcp_servers: dict[str, int] = {}
        self._startup_warnings: list[str] = []

    def set_mcp_status(
        self,
        connected_servers: Mapping[str, int],
        warnings: Sequence[str] = (),
    ) -> None:
        """记录启动阶段已连接的 MCP Server 统计与告警，供启动面板展示"""
        self._mcp_servers = dict(connected_servers)
        self._startup_warnings = list(warnings)

    async def confirm_resume_without_missing_tools(self, missing_details: Sequence[str]) -> bool:
        """resume 缺少工具时展示原因，交互终端询问是否剔除缺失工具继续，非交互直接返回 False"""
        body = Text()
        body.append(
            "Some tools from this session are currently unavailable:\n",
            style="bold yellow",
        )
        for line in missing_details:
            body.append(f"  • {line}\n")
        if body.plain.endswith("\n"):
            body.right_crop(1)
        self.console.print(Panel(body, title="Missing Tools on Resume", border_style="yellow"))

        if not self.console.is_terminal:
            return False

        while True:
            try:
                raw = (
                    await self._approval_session.prompt_async(
                        "Continue without missing tools? [y/N] > "
                    )
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                return False
            if raw in ("y", "yes"):
                return True
            if raw in ("", "n", "no"):
                return False
            self.console.print("[dim]Please enter y or n.[/dim]")

    async def approve(self, req: ApprovalRequest) -> ApprovalResponse:
        """供 Gatekeeper 调用的交互式审批弹窗，让用户选择 y 本次允许或 n 拒绝"""
        body = _format_approval_body(req)
        self.console.print(Panel(body, title="Approval Required", border_style="yellow"))

        while True:
            try:
                raw = (
                    await self._approval_session.prompt_async("Allow? [y] once / [n] deny > ")
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                # 审批时按 Ctrl+C / Ctrl+D 视为中断本轮：转成取消，由 AgentLoop 补写 cancelled 结果
                raise asyncio.CancelledError from None
            if raw in ("y", "yes", "once"):
                return "once"
            if raw in ("n", "no", "deny", ""):
                return "deny"
            self.console.print("[dim]Please enter y or n.[/dim]")

    async def run(self, loop: AgentLoop, *, resumed: bool = False) -> None:
        """启动终端交互主循环，持续读取用户输入并驱动 AgentLoop 执行"""
        start_ev = loop.ensure_started()
        mode_label = "Resumed session" if resumed else "New session"
        # 会话记录里没有工具的就是 oimate chat 创建的纯对话会话
        active_tools = loop.registry.names()
        if active_tools:
            mcp_tool_count = sum(1 for name in active_tools if name.startswith(MCP_TOOL_PREFIX))
            builtin_count = len(active_tools) - mcp_tool_count
            if mcp_tool_count > 0:
                session_mode = f"agent ({builtin_count} built-in, {mcp_tool_count} MCP)"
            else:
                session_mode = f"agent ({', '.join(active_tools)})"
        else:
            session_mode = "chat (no tools)"
        rule_files = loop.active_rule_files()
        rules_label = (
            escape_markup(", ".join(rule_files)) if rule_files else "[dim]none[/dim]"
        )
        memory_items = loop.active_memory_summary()
        memory_label = (
            escape_markup(", ".join(memory_items)) if memory_items else "[dim]none[/dim]"
        )
        skill_names = loop.active_skill_names()
        if len(skill_names) > 5:
            skills_text = ", ".join(skill_names[:5]) + f" (+{len(skill_names) - 5} more)"
            skills_label = escape_markup(skills_text)
        elif skill_names:
            skills_label = escape_markup(", ".join(skill_names))
        else:
            skills_label = "[dim]none[/dim]"
        mcp_counts = dict(self._mcp_servers)
        if not mcp_counts:
            # 未显式注入状态时，从当前注册的工具名推断已接入的 MCP Server 统计
            for name in active_tools:
                srv = parse_mcp_server_name(name)
                if srv is not None:
                    mcp_counts[srv] = mcp_counts.get(srv, 0) + 1
        if mcp_counts:
            mcp_parts = [
                f"{srv} ({cnt} {'tool' if cnt == 1 else 'tools'})"
                for srv, cnt in sorted(mcp_counts.items())
            ]
            mcp_label = escape_markup(", ".join(mcp_parts))
        else:
            mcp_label = "[dim]none[/dim]"
        approval_line = (
            f"Approval:  [cyan]{loop.gatekeeper.approval_mode}[/cyan]\n"
            if active_tools
            else ""
        )
        self.console.print(
            Panel(
                f"[bold]OIMate[/bold]  ({mode_label})\n"
                f"Session:   [cyan]{start_ev.session_id}[/cyan]\n"
                f"Mode:      {session_mode}\n"
                f"{approval_line}"
                f"Model:     [green]{loop.provider.model}[/green]\n"
                f"Workspace: {escape_markup(str(loop.workspace))}\n"
                f"Rules:     {rules_label}\n"
                f"Memory:    {memory_label}\n"
                f"Skills:    {skills_label}\n"
                f"MCP:       {mcp_label}\n"
                f"Prefix:    [dim]{escape_markup(loop.active_prefix_hash())}[/dim]\n"
                f"Commands:  [dim]/help  /usage  /compact  /thinking  /mode  /exit[/dim]",
                border_style="blue",
            )
        )
        for warning in (*loop.context_warnings, *self._startup_warnings):
            self.console.print(f"[yellow]⚠ {escape_markup(warning)}[/yellow]")

        if resumed:
            self._print_resume_summary(loop)

        # 主循环
        while True:
            try:
                user_text = (await self._input_session.prompt_async("\n> ")).strip()
            except (EOFError, KeyboardInterrupt):
                self._print_goodbye(start_ev.session_id)
                return

            if not user_text:
                continue

            if user_text.startswith("/"):
                if await self._handle_slash_command(user_text, loop, start_ev.session_id):
                    return
                continue

            turn_task = asyncio.create_task(self._run_single_turn(loop, user_text))
            try:
                await turn_task
            except (KeyboardInterrupt, asyncio.CancelledError):
                turn_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await turn_task
                self.console.print(
                    "\n[yellow][Turn interrupted — session state preserved][/yellow]"
                )
            except Exception as exc:
                self.console.print(f"\n[bold red]Error:[/bold red] {exc}")

    def _print_resume_summary(self, loop: AgentLoop) -> None:
        """恢复会话时打印摘要：已加载的事件数、用户与助手消息条数、累计 Token 用量"""
        events = loop.store.events
        user_turns = sum(1 for e in events if isinstance(e, UserMessageEvent))
        asst_turns = sum(1 for e in events if isinstance(e, AssistantMessageEvent))
        self.console.print(
            f"[dim]Loaded {len(events)} events ({user_turns} user / {asst_turns} assistant). "
            f"Cumulative usage: {_format_usage(loop.session_usage())}[/dim]"
        )

    def _print_last_thinking(self, loop: AgentLoop) -> None:
        """打印最近一轮对话的完整思考过程，多步工具调用时按步分段展示"""
        thinkings = _extract_last_turn_thinkings(loop.store.events)
        if not thinkings:
            self.console.print("[dim]No thinking recorded for the last turn.[/dim]")
            return
        if len(thinkings) == 1:
            text = thinkings[0]
            self.console.print(
                f"[dim italic]▾ Last thinking ({len(text):,} chars):[/dim italic]",
                highlight=False,
            )
            self.console.print(text, style="dim italic", markup=False, highlight=False)
            return
        for idx, text in enumerate(thinkings, start=1):
            self.console.print(
                f"[dim italic]── Step {idx} ({len(text):,} chars) ──[/dim italic]",
                highlight=False,
            )
            self.console.print(text, style="dim italic", markup=False, highlight=False)

    async def _handle_slash_command(self, cmd: str, loop: AgentLoop, session_id: str) -> bool:
        """处理 /help、/usage、/compact、/thinking、/mode、/exit（/quit）命令，返回 True 表示退出"""
        parts = cmd.split()
        verb = parts[0].lower()
        args = parts[1:]
        if verb in ("/exit", "/quit"):
            self._print_goodbye(session_id)
            return True
        if verb == "/help":
            self.console.print(
                "[bold]Commands:[/bold]\n"
                "  /help                Show this help message\n"
                "  /usage               Show cumulative token & prefix cache stats\n"
                "  /compact             Summarize conversation history to free context space\n"
                r"  /thinking \[on|off]   Show last turn's thinking, or toggle expanded display"
                "\n"
                r"  /mode \[auto|manual]  Show or switch approval mode (auto / manual)"
                "\n"
                "  /exit                Exit OIMate (resume later with `oimate resume`)"
            )
            return False
        if verb == "/usage":
            self.console.print(f"[cyan]Session usage:[/cyan] {_format_usage(loop.session_usage())}")
            return False
        if verb == "/mode":
            if not args:
                self.console.print(
                    f"[cyan]Approval mode:[/cyan] {loop.gatekeeper.approval_mode}"
                )
            elif len(args) == 1 and args[0].lower() in ("auto", "manual"):
                new_mode = args[0].lower()
                assert new_mode in ("auto", "manual")
                loop.gatekeeper.set_approval_mode(new_mode)  # type: ignore[arg-type]
                self.console.print(f"[cyan]Approval mode:[/cyan] {new_mode}")
            else:
                self.console.print(r"[yellow]Usage: /mode \[auto|manual][/yellow]")
            return False
        if verb == "/thinking":
            if not args:
                self._print_last_thinking(loop)
            elif len(args) == 1 and args[0].lower() == "on":
                self._show_thinking = True
                self.console.print(
                    "[cyan]Thinking display:[/cyan] expanded (for subsequent turns)"
                )
            elif len(args) == 1 and args[0].lower() == "off":
                self._show_thinking = False
                self.console.print(
                    "[cyan]Thinking display:[/cyan] collapsed "
                    "(use /thinking to view the last turn)"
                )
            else:
                self.console.print(r"[yellow]Usage: /thinking \[on|off][/yellow]")
            return False
        if verb == "/compact":
            self.console.print("[dim]Compacting context...[/dim]")
            compact_task = asyncio.create_task(loop.compact(manual=True))
            try:
                outcome = await compact_task
            except (KeyboardInterrupt, asyncio.CancelledError):
                compact_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await compact_task
                self.console.print("\n[yellow][Compaction cancelled][/yellow]")
                return False
            if outcome.status == "compacted":
                self.console.print(
                    f"[cyan]Context compacted:[/cyan] "
                    f"~{outcome.tokens_before:,} → ~{outcome.tokens_after:,} tokens"
                )
                for warning in outcome.warnings:
                    self.console.print(f"[yellow]⚠ {escape_markup(warning)}[/yellow]")
            elif outcome.status == "skipped":
                self.console.print(f"[dim]{escape_markup(outcome.reason)}[/dim]")
            else:
                self.console.print(
                    f"[bold red]Compaction failed:[/bold red] {escape_markup(outcome.reason)}"
                )
            return False
        self.console.print(f"[yellow]Unknown command: {verb}[/yellow] (try /help)")
        return False

    def _print_goodbye(self, session_id: str) -> None:
        """打印退出提示，告知用户如何恢复会话"""
        self.console.print(f"\n[dim]Bye! Resume anytime with: oimate resume {session_id}[/dim]")

    async def _run_single_turn(self, loop: AgentLoop, user_text: str) -> None:
        """执行单轮对话，订阅 AgentLoop 的事件流并渲染到终端"""
        thinking_stream = _ThinkingStreamRenderer(self.console, expanded=self._show_thinking)
        md_stream = MarkdownStreamRenderer(self.console)
        subagent_live: Live | None = None

        def _stop_subagent_live() -> None:
            nonlocal subagent_live
            if subagent_live is not None:
                subagent_live.stop()
                subagent_live = None

        try:
            async for event in loop.run_turn(user_text):
                if isinstance(event, ReasoningDeltaEvent):
                    _stop_subagent_live()
                    thinking_stream.feed(event.text)
                elif isinstance(event, TextDeltaEvent):
                    _stop_subagent_live()
                    thinking_stream.finish()
                    md_stream.feed(event.text)
                elif isinstance(event, AssistantDoneEvent):
                    _stop_subagent_live()
                    thinking_stream.finish()
                    md_stream.finish()
                elif isinstance(event, ToolStartEvent):
                    _stop_subagent_live()
                    thinking_stream.finish()
                    md_stream.finish()
                    args_summary = escape_markup(
                        _format_tool_start_args(event.tool_name, event.arguments)
                    )
                    self.console.print(
                        f"[bold cyan]⚙ {escape_markup(event.tool_name)}[/bold cyan] "
                        f"[dim]{args_summary}[/dim]"
                    )
                    if (
                        event.tool_name == "subagent"
                        and self.console.is_terminal
                        and not self.console.is_dumb_terminal
                    ):
                        raw_label = event.arguments.get("label")
                        label_text = (
                            _single_line_preview(raw_label, max_chars=50)
                            if isinstance(raw_label, str) and raw_label.strip()
                            else ""
                        )
                        status_msg = (
                            f"  ⋯ Running subagent: {label_text}…"
                            if label_text
                            else "  ⋯ Running subagent…"
                        )
                        subagent_live = Live(
                            Text(status_msg, style="dim italic"),
                            console=self.console,
                            auto_refresh=False,
                            transient=True,
                        )
                        subagent_live.start(refresh=True)
                elif isinstance(event, ToolApprovalEvent):
                    if event.decision == "auto_approved":
                        _stop_subagent_live()
                        self.console.print(f"  [dim]✓ {escape_markup(event.reason)}[/dim]")
                    elif event.decision in ("deny", "ask_denied"):
                        _stop_subagent_live()
                        self.console.print(
                            f"  [red]✗ {event.decision}: {escape_markup(event.reason)}[/red]"
                        )
                elif isinstance(event, ToolFinishEvent):
                    _stop_subagent_live()
                    style = "red" if event.is_error else "green"
                    spill_part = (
                        f"  [dim]spilled → {escape_markup(event.artifact_path)}[/dim]"
                        if event.artifact_path
                        else ""
                    )
                    sub_part = ""
                    if event.subagent_session_id or event.subagent_usage is not None:
                        parts: list[str] = []
                        if event.subagent_session_id:
                            parts.append(f"subagent={event.subagent_session_id}")
                        if event.subagent_steps is not None:
                            parts.append(f"{event.subagent_steps} steps")
                        if event.subagent_usage is not None:
                            parts.append(_format_usage(event.subagent_usage))
                        sub_part = f"  [dim]{escape_markup('[' + ' | '.join(parts) + ']')}[/dim]"
                    preview = escape_markup(_preview_text(event.content))
                    self.console.print(
                        f"  [{style}]→ {event.status} ({event.duration_ms}ms)[/{style}]"
                        f"{sub_part}{spill_part}\n"
                        f"[dim]{preview}[/dim]",
                    )
                elif isinstance(event, CompactionNoticeEvent):
                    _stop_subagent_live()
                    if event.status == "compacted":
                        self.console.print(
                            f"[dim]⟳ Context compacted "
                            f"(~{event.tokens_before:,} → ~{event.tokens_after:,} tokens)[/dim]"
                        )
                        for warning in event.warnings:
                            self.console.print(f"[yellow]⚠ {escape_markup(warning)}[/yellow]")
                    else:
                        self.console.print(f"[yellow]⟳ {escape_markup(event.reason)}[/yellow]")
                elif isinstance(event, TurnErrorEvent):
                    _stop_subagent_live()
                    thinking_stream.finish()
                    md_stream.finish()
                    self.console.print(f"[bold red]⚠ {event.code}:[/bold red] {event.message}")
                elif isinstance(event, TurnDoneEvent):
                    _stop_subagent_live()
                    thinking_stream.finish()
                    md_stream.finish()
                    self.console.print(
                        f"[dim]── steps={event.steps} | {_format_usage(event.usage)} ──[/dim]"
                    )
        finally:
            _stop_subagent_live()
            thinking_stream.finish()
            md_stream.finish()

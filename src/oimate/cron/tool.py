"""定时任务管理工具（cron_manage）：封装 jobs.toml 的查询与人工确认写操作"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from oimate.cron.store import (
    DEFAULT_CRON_TIMEOUT_S,
    JOBS_FILENAME,
    CronJobConfig,
    CronStateStore,
    create_cron_job,
    load_cron_jobs,
    remove_cron_job,
    set_cron_job_enabled,
    single_line_preview,
    update_cron_job,
)
from oimate.tools.base import RiskLevel, ToolContext, ToolResult


def _format_next_run(job: CronJobConfig, now: datetime) -> str:
    """格式化任务在给定参考时间之后的下一次本机触发时间"""
    if not job.enabled:
        return "paused"
    nxt = job.parsed_schedule().next_after(now)
    return nxt.strftime("%Y-%m-%d %H:%M") if nxt is not None else "none"


def _format_job_detail(job: CronJobConfig, now: datetime) -> str:
    """将单个定时任务格式化为清晰紧凑的摘要文本，供工具返回给模型与用户核对"""
    parts = [
        f"name={job.name}",
        f"enabled={job.enabled}",
        f"schedule='{job.schedule}'",
        f"next_run={_format_next_run(job, now)}",
        f"approval_mode={job.approval_mode}",
        f"workspace={job.resolved_workspace()}",
    ]
    if job.allow_tools:
        parts.append(f"allow_tools={job.allow_tools}")
    if job.deny_tools:
        parts.append(f"deny_tools={job.deny_tools}")
    if job.max_steps is not None:
        parts.append(f"max_steps={job.max_steps}")
    if job.timeout_s != DEFAULT_CRON_TIMEOUT_S:
        parts.append(f"timeout_s={job.timeout_s}")
    if job.use_mcp:
        parts.append("use_mcp=True")
    if not job.notify:
        parts.append("notify=False")
    return " | ".join(parts)


class CronManageTool:
    """管理 ~/.oimate/cron/jobs.toml 中定时任务的内置工具（list 只读放行，写操作强制人工确认）"""

    name = "cron_manage"
    risk_level: RiskLevel = "write"
    description = (
        "List, create, update, pause, resume, or remove scheduled recurring jobs stored in "
        "~/.oimate/cron/jobs.toml. Translate the user's natural-language schedule into a "
        "standard 5-field local-timezone Cron expression (minute hour day month weekday, e.g. "
        "'0 9 * * 1-5' for weekdays at 09:00, '*/30 * * * *' for every 30 minutes) or an alias "
        "(@hourly, @daily, @weekly, @monthly).\n"
        "Defaults on create: workspace=current workspace, approval_mode='manual' (read-only + "
        "network tools only; set approval_mode='auto' or allow_tools only if the task genuinely "
        "needs to write files or run shell commands), use_mcp=false.\n"
        "All mutating actions (create/update/pause/resume/remove) always require explicit user "
        "confirmation and are disabled during unattended scheduled runs."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "create", "update", "pause", "resume", "remove"],
                "description": "Operation to perform on scheduled jobs.",
            },
            "name": {
                "type": "string",
                "description": (
                    "Job name (1-64 chars, letters/digits/._-, e.g. 'daily-brief'). "
                    "Required for all actions except 'list'."
                ),
            },
            "schedule": {
                "type": "string",
                "description": (
                    "5-field local-timezone Cron expression (e.g. '0 9 * * 1-5') or alias "
                    "(@hourly/@daily/@weekly/@monthly). Required for 'create'."
                ),
            },
            "prompt": {
                "type": "string",
                "description": (
                    "Self-contained instruction sent to the agent when the job fires. "
                    "Required for 'create'."
                ),
            },
            "workspace": {
                "type": "string",
                "description": (
                    "Workspace directory path for the job. Optional on 'create' (defaults to "
                    "the current workspace)."
                ),
            },
            "enabled": {
                "type": "boolean",
                "description": "Whether the job is enabled for scheduled triggers (default: true).",
            },
            "approval_mode": {
                "type": "string",
                "enum": ["manual", "auto"],
                "description": (
                    "Unattended permission mode: 'manual' (default, read-only/network + "
                    "allow_tools) or 'auto' (AutoReviewer approves low-risk writes/commands)."
                ),
            },
            "allow_tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional tool allowlist for this job (memory/save_skill excluded).",
            },
            "deny_tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional additional denied tools for this job.",
            },
            "max_steps": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200,
                "description": "Optional step cap per run (default: min(15, config.max_steps)).",
            },
            "timeout_s": {
                "type": "integer",
                "minimum": 5,
                "maximum": 86400,
                "description": "Optional run timeout in seconds (default: 300).",
            },
            "use_mcp": {
                "type": "boolean",
                "description": (
                    "Whether to start configured MCP servers for this job (default: false)."
                ),
            },
            "notify": {
                "type": "boolean",
                "description": (
                    "Whether to push execution results to IM when running under `oimate serve` "
                    "(default: true)."
                ),
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    }

    def __init__(self, *, cron_dir: Path) -> None:
        self._cron_dir = cron_dir

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = arguments.get("action")
        if action not in ("list", "create", "update", "pause", "resume", "remove"):
            return ToolResult(
                content=(
                    f"Error: invalid action '{action}'. "
                    "Must be one of: list, create, update, pause, resume, remove."
                ),
                is_error=True,
                status="error",
            )

        now = datetime.now().astimezone()
        try:
            if action == "list":
                jobs = load_cron_jobs(self._cron_dir)
                if not jobs:
                    return ToolResult(
                        content=(
                            f"No scheduled jobs configured in {self._cron_dir / JOBS_FILENAME}."
                        )
                    )
                latest = CronStateStore(self._cron_dir).latest_run_by_job()
                lines: list[str] = [f"Configured scheduled jobs ({len(jobs)}):"]
                for job in jobs:
                    last = latest.get(job.name)
                    last_part = (
                        f" | last={last.status} ({last.started_at})"
                        if last is not None
                        else " | last=never"
                    )
                    lines.append(f"- {_format_job_detail(job, now)}{last_part}")
                    lines.append(f"  prompt: {single_line_preview(job.prompt, 160)}")
                return ToolResult(content="\n".join(lines))

            raw_name = arguments.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                return ToolResult(
                    content=f"Error: 'name' is required for action='{action}'.",
                    is_error=True,
                    status="error",
                )
            name = raw_name.strip()

            if action == "pause":
                job = set_cron_job_enabled(self._cron_dir, name, enabled=False)
                return ToolResult(content=f"Paused cron job '{job.name}'.")

            if action == "resume":
                job = set_cron_job_enabled(self._cron_dir, name, enabled=True)
                return ToolResult(
                    content=(
                        f"Resumed cron job '{job.name}' "
                        f"(next_run={_format_next_run(job, now)})."
                    )
                )

            if action == "remove":
                removed = remove_cron_job(self._cron_dir, name)
                return ToolResult(content=f"Removed cron job '{removed.name}'.")

            if action == "create":
                workspace_raw = arguments.get("workspace")
                workspace_str = (
                    workspace_raw.strip()
                    if isinstance(workspace_raw, str) and workspace_raw.strip()
                    else str(ctx.workspace)
                )
                payload: dict[str, Any] = {
                    "name": name,
                    "schedule": arguments.get("schedule"),
                    "workspace": workspace_str,
                    "prompt": arguments.get("prompt"),
                }
                for key in (
                    "enabled",
                    "approval_mode",
                    "allow_tools",
                    "deny_tools",
                    "max_steps",
                    "timeout_s",
                    "use_mcp",
                    "notify",
                ):
                    if key in arguments and arguments[key] is not None:
                        payload[key] = arguments[key]
                candidate = CronJobConfig.model_validate(payload)
                if not candidate.resolved_workspace().is_dir():
                    return ToolResult(
                        content=(
                            "Error: workspace directory does not exist: "
                            f"{candidate.resolved_workspace()}"
                        ),
                        is_error=True,
                        status="error",
                    )
                created = create_cron_job(self._cron_dir, candidate)
                return ToolResult(
                    content=(
                        f"Created cron job in {self._cron_dir / JOBS_FILENAME}:\n"
                        f"{_format_job_detail(created, now)}\n"
                        f"It will be picked up automatically by `oimate serve` / "
                        f"`oimate cron start`, or test immediately with "
                        f"`oimate cron run {created.name}`."
                    )
                )

            # action == "update"
            updates: dict[str, Any] = {}
            for key in (
                "schedule",
                "workspace",
                "prompt",
                "enabled",
                "approval_mode",
                "allow_tools",
                "deny_tools",
                "max_steps",
                "timeout_s",
                "use_mcp",
                "notify",
            ):
                if key in arguments and arguments[key] is not None:
                    updates[key] = arguments[key]
            if not updates:
                return ToolResult(
                    content="Error: action='update' requires at least one field to update.",
                    is_error=True,
                    status="error",
                )
            if "workspace" in updates and isinstance(updates["workspace"], str):
                ws_path = Path(updates["workspace"]).expanduser().resolve()
                if not ws_path.is_dir():
                    return ToolResult(
                        content=f"Error: workspace directory does not exist: {ws_path}",
                        is_error=True,
                        status="error",
                    )
            updated = update_cron_job(self._cron_dir, name, updates)
            return ToolResult(
                content=(
                    f"Updated cron job in {self._cron_dir / JOBS_FILENAME}:\n"
                    f"{_format_job_detail(updated, now)}"
                )
            )
        except Exception as exc:
            return ToolResult(
                content=f"Error: {exc}",
                is_error=True,
                status="error",
            )

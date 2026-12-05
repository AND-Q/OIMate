"""L2 定时任务核心模块：纯标准库 Cron 解析、任务配置加载、原子状态账本与无人值守调度执行器"""

from __future__ import annotations

import asyncio
import calendar
import contextlib
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from oimate.config import Config, PolicyConfig
from oimate.core.context import DEFAULT_SYSTEM_PROMPT
from oimate.core.loop import AgentLoop, TurnDoneEvent, TurnErrorEvent
from oimate.policy.gatekeeper import ApprovalMode, Gatekeeper
from oimate.policy.reviewer import AutoReviewer
from oimate.providers.base import ModelAdapter, TokenUsage
from oimate.session.events import AssistantMessageEvent, SessionEvent, utc_now_iso
from oimate.session.lock import FileLock, SessionLockError, read_lock_holder
from oimate.session.store import SessionStore
from oimate.tools.base import RiskLevel, Tool, ToolContext, ToolRegistry, ToolResult

# 定时任务状态目录内文件与锁目录名称
JOBS_FILENAME = "jobs.toml"
STATE_FILENAME = "state.json"
CRON_LOCKS_DIRNAME = ".locks"

# 状态账本最多保留的近期触发记录数
MAX_HISTORY_RECORDS = 200

# 定时任务默认单次最大步数与超时（秒）
DEFAULT_CRON_MAX_STEPS = 15
DEFAULT_CRON_TIMEOUT_S = 300

# 守护进程分段睡眠单段上限（秒），防电脑休眠醒来时钟跳变且便于及时响应 Ctrl+C
_DAEMON_MAX_SLEEP_S = 15.0

# 账本写锁等待超时（秒）
_STATE_LOCK_TIMEOUT_S = 5.0

# 合法任务名规则：首字符为字母或数字，长度 1~64，仅含字母数字点号下划线短横线
_JOB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# 支持的 Cron 简写别名
_CRON_ALIASES: dict[str, str] = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}

_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

_DOW_NAMES: dict[str, int] = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}

CronRunStatus = Literal["running", "ok", "error", "timeout", "skipped"]
CronTriggerKind = Literal["schedule", "manual"]


def _parse_field_atom(
    token: str,
    *,
    min_val: int,
    max_val: int,
    names: dict[str, int] | None,
    field_label: str,
) -> int:
    """解析 Cron 单个数值或英文缩写（如 mon / jan），越界时抛出 ValueError"""
    cleaned = token.strip().lower()
    if names and cleaned in names:
        val = names[cleaned]
    else:
        if not cleaned.isdigit():
            raise ValueError(f"Invalid {field_label} value '{token}' in cron expression.")
        val = int(cleaned)
    if val < min_val or val > max_val:
        raise ValueError(
            f"{field_label} value {val} out of range [{min_val}, {max_val}] in cron expression."
        )
    return val


def _parse_cron_field(
    raw: str,
    *,
    min_val: int,
    max_val: int,
    names: dict[str, int] | None = None,
    fold_seven_to_zero: bool = False,
    field_label: str,
) -> frozenset[int]:
    """解析单个 5 段 Cron 字段，支持 *、列表、区间与步长"""
    text = raw.strip()
    if not text:
        raise ValueError(f"Empty {field_label} field in cron expression.")

    values: set[int] = set()
    for part in text.split(","):
        piece = part.strip()
        if not piece:
            raise ValueError(f"Empty item in {field_label} field '{raw}'.")

        step = 1
        if "/" in piece:
            base, step_str, *rest = piece.split("/")
            if rest or not step_str.strip().isdigit():
                raise ValueError(f"Invalid step syntax '{piece}' in {field_label} field.")
            step = int(step_str.strip())
            if step <= 0:
                raise ValueError(f"Step must be >= 1 in {field_label} field '{piece}'.")
        else:
            base = piece

        base = base.strip()
        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            start_s, end_s, *rest = base.split("-")
            if rest:
                raise ValueError(f"Invalid range syntax '{piece}' in {field_label} field.")
            start = _parse_field_atom(
                start_s,
                min_val=min_val,
                max_val=max_val,
                names=names,
                field_label=field_label,
            )
            end = _parse_field_atom(
                end_s,
                min_val=min_val,
                max_val=max_val,
                names=names,
                field_label=field_label,
            )
            if start > end:
                raise ValueError(
                    f"Range start {start} > end {end} in {field_label} field '{piece}'."
                )
        else:
            start = _parse_field_atom(
                base,
                min_val=min_val,
                max_val=max_val,
                names=names,
                field_label=field_label,
            )
            # 带步长的单值（如 5/15）按标准 Vixie Cron 展开到字段上限，否则仅取该单值
            end = max_val if "/" in piece else start

        for v in range(start, end + 1, step):
            values.add(0 if (fold_seven_to_zero and v == 7) else v)

    if not values:
        raise ValueError(f"No matching values for {field_label} field '{raw}'.")
    return frozenset(values)


@dataclass(frozen=True)
class CronSchedule:
    """已解析的标准 5 段 Cron 表达式（按本机时区匹配与计算下次触发时间）"""

    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_restricted: bool
    dow_restricted: bool

    def matches_day(self, year: int, month: int, day: int) -> bool:
        """按标准 Vixie Cron 语义判断某一天是否匹配（日与周同时受限时取并集）"""
        if month not in self.months:
            return False
        dom_ok = day in self.days_of_month
        # Python weekday(): 周一=0..周日=6；标准 Cron: 周日=0, 周一=1..周六=6
        cron_dow = (datetime(year, month, day).weekday() + 1) % 7
        dow_ok = cron_dow in self.days_of_week
        if self.dom_restricted and self.dow_restricted:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def matches(self, dt: datetime) -> bool:
        """判断给定本机时间所属分钟是否命中本 Cron 规则"""
        return (
            dt.minute in self.minutes
            and dt.hour in self.hours
            and self.matches_day(dt.year, dt.month, dt.day)
        )

    def next_after(self, dt: datetime) -> datetime | None:
        """计算严格晚于 dt 的下一次本机触发时间（最多向后检索 4 年以覆盖闰年）"""
        base = dt if dt.tzinfo is not None else dt.astimezone()
        tz = base.tzinfo
        assert tz is not None

        start = base.replace(second=0, microsecond=0) + timedelta(minutes=1)
        year = start.year
        month = start.month
        day = start.day
        hour = start.hour
        minute = start.minute
        max_year = base.year + 4

        sorted_months = sorted(self.months)
        sorted_hours = sorted(self.hours)
        sorted_minutes = sorted(self.minutes)

        while year <= max_year:
            next_months = [m for m in sorted_months if m >= month]
            if not next_months:
                year += 1
                month = sorted_months[0]
                day = 1
                hour = sorted_hours[0]
                minute = sorted_minutes[0]
                continue
            if next_months[0] != month:
                month = next_months[0]
                day = 1
                hour = sorted_hours[0]
                minute = sorted_minutes[0]

            days_in_month = calendar.monthrange(year, month)[1]
            matched_day: int | None = None
            for d in range(day, days_in_month + 1):
                if self.matches_day(year, month, d):
                    matched_day = d
                    break
            if matched_day is None:
                month += 1
                if month > 12:
                    year += 1
                    month = 1
                day = 1
                hour = sorted_hours[0]
                minute = sorted_minutes[0]
                continue
            if matched_day != day:
                day = matched_day
                hour = sorted_hours[0]
                minute = sorted_minutes[0]

            next_hours = [h for h in sorted_hours if h >= hour]
            if not next_hours:
                day += 1
                if day > days_in_month:
                    month += 1
                    if month > 12:
                        year += 1
                        month = 1
                    day = 1
                hour = sorted_hours[0]
                minute = sorted_minutes[0]
                continue
            if next_hours[0] != hour:
                hour = next_hours[0]
                minute = sorted_minutes[0]

            next_minutes = [m for m in sorted_minutes if m >= minute]
            if not next_minutes:
                hour += 1
                minute = sorted_minutes[0]
                if hour > 23:
                    day += 1
                    if day > days_in_month:
                        month += 1
                        if month > 12:
                            year += 1
                            month = 1
                        day = 1
                    hour = sorted_hours[0]
                continue

            minute = next_minutes[0]
            # 校验该墙钟时间在目标时区中真实存在（夏令时春跳跳过不存在的分钟）
            candidate = datetime(year, month, day, hour, minute, tzinfo=tz)
            roundtrip = candidate.astimezone(UTC).astimezone(tz)
            if (
                roundtrip.year == year
                and roundtrip.month == month
                and roundtrip.day == day
                and roundtrip.hour == hour
                and roundtrip.minute == minute
                and candidate > base
            ):
                return candidate

            # 跳过夏令时不存在的分钟并继续下一分钟
            minute += 1
            if minute > 59:
                hour += 1
                minute = 0
                if hour > 23:
                    day += 1
                    if day > days_in_month:
                        month += 1
                        if month > 12:
                            year += 1
                            month = 1
                        day = 1
                    hour = 0

        return None


def parse_cron_expression(expression: str) -> CronSchedule:
    """解析标准 5 段 Cron 表达式或 @hourly / @daily / @weekly / @monthly 简写"""
    raw = expression.strip()
    if not raw:
        raise ValueError("Cron schedule expression must not be empty.")
    expanded = _CRON_ALIASES.get(raw.lower(), raw)
    parts = expanded.split()
    if len(parts) != 5:
        raise ValueError(
            f"Invalid cron expression '{expression}': expected 5 fields "
            "(minute hour day month weekday) or an alias (@hourly/@daily/@weekly/@monthly)."
        )
    min_raw, hour_raw, dom_raw, mon_raw, dow_raw = parts
    minutes = _parse_cron_field(min_raw, min_val=0, max_val=59, field_label="minute")
    hours = _parse_cron_field(hour_raw, min_val=0, max_val=23, field_label="hour")
    days_of_month = _parse_cron_field(dom_raw, min_val=1, max_val=31, field_label="day-of-month")
    months = _parse_cron_field(
        mon_raw,
        min_val=1,
        max_val=12,
        names=_MONTH_NAMES,
        field_label="month",
    )
    days_of_week = _parse_cron_field(
        dow_raw,
        min_val=0,
        max_val=7,
        names=_DOW_NAMES,
        fold_seven_to_zero=True,
        field_label="day-of-week",
    )
    return CronSchedule(
        expression=raw,
        minutes=minutes,
        hours=hours,
        days_of_month=days_of_month,
        months=months,
        days_of_week=days_of_week,
        dom_restricted=not dom_raw.startswith("*"),
        dow_restricted=not dow_raw.startswith("*"),
    )


class CronJobConfig(BaseModel):
    """单个定时任务的配置定义，来自 ~/.oimate/cron/jobs.toml 的 [jobs.<name>]"""

    name: str
    schedule: str
    workspace: str
    prompt: str
    enabled: bool = True
    # 无人值守默认采用最小权限 manual（仅只读/联网 + 显式 allow_tools），需自动写操作时显式改为 auto
    approval_mode: ApprovalMode = "manual"
    allow_tools: list[str] = Field(default_factory=list)
    deny_tools: list[str] = Field(default_factory=list)
    max_steps: int | None = Field(default=None, ge=1, le=200)
    timeout_s: int = Field(default=DEFAULT_CRON_TIMEOUT_S, ge=5, le=86_400)
    use_mcp: bool = False
    notify: bool = True
    model: str | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not _JOB_NAME_RE.match(value):
            raise ValueError(
                f"Invalid cron job name '{value}': must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$."
            )
        return value

    @field_validator("schedule")
    @classmethod
    def _validate_schedule(cls, value: str) -> str:
        parse_cron_expression(value)
        return value.strip()

    @field_validator("workspace")
    @classmethod
    def _validate_workspace(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Cron job 'workspace' must not be empty.")
        return cleaned

    @field_validator("prompt")
    @classmethod
    def _validate_prompt(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Cron job 'prompt' must not be empty.")
        return cleaned

    @field_validator("model")
    @classmethod
    def _validate_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    def parsed_schedule(self) -> CronSchedule:
        """返回本任务已解析的 CronSchedule 对象"""
        return parse_cron_expression(self.schedule)

    def resolved_workspace(self) -> Path:
        """返回展开用户主目录并规范化后的工作区路径"""
        return Path(self.workspace).expanduser().resolve()


def load_cron_jobs(cron_dir: Path) -> list[CronJobConfig]:
    """读取并校验 <cron_dir>/jobs.toml；文件不存在时返回空列表"""
    jobs_path = cron_dir / JOBS_FILENAME
    if not jobs_path.is_file():
        return []
    try:
        with jobs_path.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Failed to parse {jobs_path}: {exc}") from exc

    jobs_table = raw.get("jobs", {})
    if jobs_table is None:
        return []
    if not isinstance(jobs_table, dict):
        raise ValueError(f"Invalid {jobs_path}: [jobs] must be a TOML table.")

    jobs: list[CronJobConfig] = []
    for name in sorted(jobs_table):
        entry = jobs_table[name]
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid cron job '{name}' in {jobs_path}: must be a TOML table.")
        try:
            jobs.append(CronJobConfig.model_validate({"name": name, **entry}))
        except Exception as exc:
            raise ValueError(f"Invalid cron job '{name}' in {jobs_path}: {exc}") from exc
    return jobs


def _toml_key(name: str) -> str:
    """将任务名编码为合法的 TOML 表头键名"""
    if re.match(r"^[A-Za-z0-9_-]+$", name):
        return name
    return json.dumps(name, ensure_ascii=False)


def _toml_string(value: str) -> str:
    """将字符串编码为合法 TOML 字符串；多行文本优先采用可读的三引号形式"""
    if "\n" in value and "\r" not in value:
        # 仅在转义后不含悬尾引号冲突时使用三引号，其余回退为标准双引号基础串
        escaped = value.replace("\\", "\\\\").replace('"""', '""\\"')
        if not escaped.endswith('"'):
            return f'"""\n{escaped}\n"""'
    return json.dumps(value, ensure_ascii=False)


def _toml_string_list(values: list[str]) -> str:
    """将字符串列表编码为单行 TOML 数组"""
    return "[" + ", ".join(json.dumps(item, ensure_ascii=False) for item in values) + "]"


def _render_jobs_toml(jobs: list[CronJobConfig]) -> str:
    """将任务列表序列化为干净可读的 TOML 文本，并先经 tomllib 回读校验防止写坏配置"""
    if not jobs:
        return "# OIMate scheduled jobs\n"

    blocks: list[str] = []
    for job in sorted(jobs, key=lambda item: item.name):
        lines = [
            f"[jobs.{_toml_key(job.name)}]",
            f"schedule = {_toml_string(job.schedule)}",
            f"workspace = {_toml_string(job.workspace)}",
            f"prompt = {_toml_string(job.prompt)}",
            f"enabled = {'true' if job.enabled else 'false'}",
            f"approval_mode = {_toml_string(job.approval_mode)}",
        ]
        if job.allow_tools:
            lines.append(f"allow_tools = {_toml_string_list(job.allow_tools)}")
        if job.deny_tools:
            lines.append(f"deny_tools = {_toml_string_list(job.deny_tools)}")
        if job.max_steps is not None:
            lines.append(f"max_steps = {job.max_steps}")
        if job.timeout_s != DEFAULT_CRON_TIMEOUT_S:
            lines.append(f"timeout_s = {job.timeout_s}")
        if job.use_mcp:
            lines.append("use_mcp = true")
        if not job.notify:
            lines.append("notify = false")
        if job.model:
            lines.append(f"model = {_toml_string(job.model)}")
        blocks.append("\n".join(lines))

    rendered = "\n\n".join(blocks) + "\n"
    # 落盘前用标准库 tomllib 回读自检，确保任何特殊字符都不会写出非法 TOML
    reparsed = tomllib.loads(rendered)
    jobs_tbl = reparsed.get("jobs", {})
    if not isinstance(jobs_tbl, dict) or len(jobs_tbl) != len(jobs):
        raise ValueError("Internal error: rendered jobs.toml failed round-trip verification.")
    return rendered


def _write_jobs_atomic(cron_dir: Path, jobs: list[CronJobConfig]) -> Path:
    """通过同目录临时文件 + fsync + os.replace 原子写入 jobs.toml"""
    cron_dir.mkdir(parents=True, exist_ok=True)
    jobs_path = cron_dir / JOBS_FILENAME
    rendered = _render_jobs_toml(jobs)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=cron_dir,
            prefix=".jobs-",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp.write(rendered)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = Path(tmp.name)
        os.replace(tmp_path, jobs_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return jobs_path


def _mutate_cron_jobs[T](
    cron_dir: Path,
    updater: Callable[[list[CronJobConfig]], tuple[list[CronJobConfig], T]],
) -> T:
    """在跨进程 _jobs.lock 保护下读取、修改并原子写回 jobs.toml"""
    lock = FileLock(_cron_lock_path(cron_dir, "_jobs.lock"), owner="cron-jobs")
    lock.acquire(timeout=_STATE_LOCK_TIMEOUT_S)
    try:
        current = load_cron_jobs(cron_dir)
        updated_list, result = updater(current)
        _write_jobs_atomic(cron_dir, updated_list)
        return result
    finally:
        lock.release()


def create_cron_job(cron_dir: Path, job: CronJobConfig) -> CronJobConfig:
    """新增定时任务并原子写回 jobs.toml；若同名任务已存在则报错"""

    def _add(existing: list[CronJobConfig]) -> tuple[list[CronJobConfig], CronJobConfig]:
        if any(item.name == job.name for item in existing):
            raise ValueError(
                f"Cron job '{job.name}' already exists. Use action='update' to modify it."
            )
        return [*existing, job], job

    return _mutate_cron_jobs(cron_dir, _add)


def update_cron_job(
    cron_dir: Path,
    name: str,
    updates: dict[str, Any],
) -> CronJobConfig:
    """按名称局部更新定时任务配置并重新校验后原子写回 jobs.toml"""

    def _update(existing: list[CronJobConfig]) -> tuple[list[CronJobConfig], CronJobConfig]:
        for idx, item in enumerate(existing):
            if item.name == name:
                merged = item.model_dump()
                merged.update(updates)
                merged["name"] = name
                validated = CronJobConfig.model_validate(merged)
                new_list = list(existing)
                new_list[idx] = validated
                return new_list, validated
        available = ", ".join(j.name for j in existing) or "none"
        raise ValueError(f"Cron job '{name}' not found (configured: {available}).")

    return _mutate_cron_jobs(cron_dir, _update)


def set_cron_job_enabled(
    cron_dir: Path,
    name: str,
    *,
    enabled: bool,
) -> CronJobConfig:
    """启用或暂停指定定时任务并原子写回 jobs.toml"""
    return update_cron_job(cron_dir, name, {"enabled": enabled})


def remove_cron_job(cron_dir: Path, name: str) -> CronJobConfig:
    """从 jobs.toml 中删除指定定时任务并原子写回"""

    def _remove(existing: list[CronJobConfig]) -> tuple[list[CronJobConfig], CronJobConfig]:
        for idx, item in enumerate(existing):
            if item.name == name:
                new_list = [*existing[:idx], *existing[idx + 1 :]]
                return new_list, item
        available = ", ".join(j.name for j in existing) or "none"
        raise ValueError(f"Cron job '{name}' not found (configured: {available}).")

    return _mutate_cron_jobs(cron_dir, _remove)


class CronRunRecord(BaseModel):
    """单次定时或手动触发的执行记录，保存在 ~/.oimate/cron/state.json 中"""

    run_id: str
    job_name: str
    trigger: CronTriggerKind
    scheduled_slot: str | None = None
    started_at: str
    finished_at: str | None = None
    duration_s: float = 0.0
    status: CronRunStatus = "running"
    session_id: str | None = None
    steps: int = 0
    summary: str = ""
    usage: TokenUsage | None = None


class CronState(BaseModel):
    """定时任务持久化状态：每任务最近触发分钟槽（去重）与近期触发历史"""

    last_scheduled_slots: dict[str, str] = Field(default_factory=dict)
    runs: list[CronRunRecord] = Field(default_factory=list)


def _cron_lock_path(cron_dir: Path, filename: str) -> Path:
    """返回 cron 锁目录下的指定锁文件路径"""
    return cron_dir / CRON_LOCKS_DIRNAME / filename


def lock_path_for_job(cron_dir: Path, job_name: str) -> Path:
    """返回单个定时任务的跨进程防重入锁文件路径"""
    if _JOB_NAME_RE.match(job_name):
        return _cron_lock_path(cron_dir, f"job-{job_name}.lock")
    digest = hashlib.sha256(job_name.encode("utf-8")).hexdigest()[:16]
    return _cron_lock_path(cron_dir, f"job-{digest}.lock")


def _generate_run_id() -> str:
    """生成带 UTC 时间戳与随机后缀的执行记录 ID"""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{secrets.token_hex(3)}"


def format_minute_slot(dt: datetime) -> str:
    """将时间归一化为本机时区精确到分钟的槽位字符串（如 2026-12-05T09:00+08:00）"""
    local_dt = dt if dt.tzinfo is not None else dt.astimezone()
    return local_dt.replace(second=0, microsecond=0).isoformat(timespec="minutes")


def _single_line_preview(text: str, max_chars: int = 240) -> str:
    """将多行正文折叠为紧凑单行摘要，超长截断"""
    collapsed = " ".join(text.split())
    if len(collapsed) > max_chars:
        return collapsed[: max_chars - 1].rstrip() + "…"
    return collapsed


def _last_nonempty_assistant_text(events: list[SessionEvent]) -> str:
    """从会话事件中提取最后一条非空助手正文，用于生成执行摘要或部分进展"""
    for ev in reversed(events):
        if isinstance(ev, AssistantMessageEvent) and ev.content.strip():
            return ev.content.strip()
    return ""


class CronStateStore:
    """管理 ~/.oimate/cron/state.json 的跨进程安全读写与原子落盘"""

    def __init__(self, cron_dir: Path) -> None:
        self.cron_dir = cron_dir
        self.state_path = cron_dir / STATE_FILENAME
        self._lock_path = _cron_lock_path(cron_dir, "_state.lock")

    def read_state(self) -> CronState:
        """无锁读取当前状态账本（因写入采用原子 os.replace，读方始终看到完整快照）"""
        if not self.state_path.is_file():
            return CronState()
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(f"Failed to read cron state {self.state_path}: {exc}") from exc
        if not raw.strip():
            return CronState()
        try:
            return CronState.model_validate_json(raw)
        except Exception as exc:
            raise ValueError(f"Corrupted cron state file {self.state_path}: {exc}") from exc

    def _write_state_atomic(self, state: CronState) -> None:
        """通过同目录临时文件 + fsync + os.replace 原子覆盖 state.json"""
        self.cron_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.cron_dir,
                prefix=".state-",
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

    def _mutate(self, updater: Callable[[CronState], bool]) -> bool:
        """在跨进程 _state.lock 保护下读取、修改并原子落盘 state.json"""
        lock = FileLock(self._lock_path, owner="cron-state")
        lock.acquire(timeout=_STATE_LOCK_TIMEOUT_S)
        try:
            state = self.read_state()
            changed = updater(state)
            if changed:
                if len(state.runs) > MAX_HISTORY_RECORDS:
                    state.runs = state.runs[-MAX_HISTORY_RECORDS:]
                self._write_state_atomic(state)
            return changed
        finally:
            lock.release()

    def claim_scheduled_slot(self, job_name: str, slot_iso: str) -> bool:
        """为指定任务的分钟槽打卡；若本分钟已触发过则返回 False 跳过，避免重复执行"""

        def _claim(state: CronState) -> bool:
            if state.last_scheduled_slots.get(job_name) == slot_iso:
                return False
            state.last_scheduled_slots[job_name] = slot_iso
            return True

        return self._mutate(_claim)

    def record_start(self, record: CronRunRecord) -> None:
        """在真正执行前先写入 running 记录，避免中途崩溃或强杀时留下空白黑箱"""

        def _append(state: CronState) -> bool:
            state.runs.append(record)
            return True

        self._mutate(_append)

    def record_finish(self, record: CronRunRecord) -> None:
        """将对应 run_id 的记录更新为终态（ok / error / timeout / skipped）；不存在时追加"""

        def _upsert(state: CronState) -> bool:
            for idx in range(len(state.runs) - 1, -1, -1):
                if state.runs[idx].run_id == record.run_id:
                    state.runs[idx] = record
                    return True
            state.runs.append(record)
            return True

        self._mutate(_upsert)

    def list_runs(
        self,
        *,
        job_name: str | None = None,
        limit: int = 20,
    ) -> list[CronRunRecord]:
        """按最近触发倒序返回执行记录，可按任务名过滤与限制条数（limit=0 返回全部）"""
        runs = self.read_state().runs
        if job_name is not None:
            runs = [r for r in runs if r.job_name == job_name]
        ordered = list(reversed(runs))
        return ordered[:limit] if limit > 0 else ordered

    def latest_run_by_job(self) -> dict[str, CronRunRecord]:
        """返回每个任务最近一次触发记录映射，供 cron list 展示最近状态"""
        latest: dict[str, CronRunRecord] = {}
        for rec in self.read_state().runs:
            latest[rec.job_name] = rec
        return latest


ProviderFactory = Callable[[Config], ModelAdapter]
RegistryFactory = Callable[[Config], ToolRegistry]
McpToolsContextFactory = Callable[[Config, Path], AbstractAsyncContextManager[list[Tool]]]


@contextlib.asynccontextmanager
async def _empty_mcp_tools(_config: Config, _workspace: Path) -> AsyncIterator[list[Tool]]:
    """未开启 MCP 或未注入 MCP 工厂时返回空工具列表"""
    yield []


class CronRunner:
    """L2 定时任务执行与调度器：支持单任务立即执行、单次巡检 tick 与前台常驻守护 start"""

    def __init__(
        self,
        *,
        config: Config,
        provider_factory: ProviderFactory,
        registry_factory: RegistryFactory,
        mcp_tools_factory: McpToolsContextFactory | None = None,
    ) -> None:
        self.config = config
        self.cron_dir = config.cron_dir
        self.state_store = CronStateStore(self.cron_dir)
        self._provider_factory = provider_factory
        self._registry_factory = registry_factory
        self._mcp_tools_factory = mcp_tools_factory or _empty_mcp_tools

    def _build_job_policy(self, job: CronJobConfig) -> PolicyConfig:
        """为定时任务组装最小权限策略：叠加全局黑名单与危险命令规则，绝不继承全局白名单"""
        merged_deny = sorted(set(self.config.policy.deny_tools) | set(job.deny_tools))
        return PolicyConfig(
            approval_mode=job.approval_mode,
            allow_tools=list(job.allow_tools),
            deny_tools=merged_deny,
            deny_shell_patterns=list(self.config.policy.deny_shell_patterns),
        )

    async def run_job(
        self,
        job: CronJobConfig,
        *,
        trigger: CronTriggerKind = "manual",
        scheduled_slot: str | None = None,
    ) -> CronRunRecord:
        """无人值守执行单个定时任务，保证防重入加锁、独立会话落库、超时刹车与状态写回"""
        run_id = _generate_run_id()
        started_at = utc_now_iso()
        t0 = time.monotonic()

        # 1. 单任务防重入锁（timeout=0）：同名任务上次尚未结束时立即跳过，绝不重叠踩同一工作区
        job_lock_path = lock_path_for_job(self.cron_dir, job.name)
        job_lock = FileLock(job_lock_path, owner=f"cron:{job.name}")
        try:
            job_lock.acquire(timeout=0.0)
        except SessionLockError:
            holder = read_lock_holder(job_lock_path)
            holder_desc = f" ({holder.format_brief()})" if holder and holder.format_brief() else ""
            skipped = CronRunRecord(
                run_id=run_id,
                job_name=job.name,
                trigger=trigger,
                scheduled_slot=scheduled_slot,
                started_at=started_at,
                finished_at=utc_now_iso(),
                duration_s=round(time.monotonic() - t0, 2),
                status="skipped",
                summary=f"Skipped: job '{job.name}' is already running{holder_desc}.",
            )
            self.state_store.record_finish(skipped)
            return skipped

        try:
            workspace = job.resolved_workspace()
            if not workspace.is_dir():
                failed = CronRunRecord(
                    run_id=run_id,
                    job_name=job.name,
                    trigger=trigger,
                    scheduled_slot=scheduled_slot,
                    started_at=started_at,
                    finished_at=utc_now_iso(),
                    duration_s=round(time.monotonic() - t0, 2),
                    status="error",
                    summary=f"Workspace directory does not exist: {workspace}",
                )
                self.state_store.record_finish(failed)
                return failed

            effective_max_steps = (
                min(job.max_steps, self.config.max_steps)
                if job.max_steps is not None
                else min(DEFAULT_CRON_MAX_STEPS, self.config.max_steps)
            )
            job_policy = self._build_job_policy(job)
            config_updates: dict[str, object] = {
                "max_steps": effective_max_steps,
                "policy": job_policy,
            }
            if job.model:
                config_updates["model"] = job.model
            job_config = self.config.model_copy(update=config_updates)

            # 2. 创建独立可追溯会话并持有独占写锁；在真正调用模型前先记录 running 状态
            with SessionStore.create(
                job_config.sessions_dir,
                lock=True,
                lock_owner=f"cron:{job.name}",
            ) as store:
                running_rec = CronRunRecord(
                    run_id=run_id,
                    job_name=job.name,
                    trigger=trigger,
                    scheduled_slot=scheduled_slot,
                    started_at=started_at,
                    status="running",
                    session_id=store.session_id,
                )
                self.state_store.record_start(running_rec)

                steps = 0
                stop_reason = "completed"
                turn_error: str | None = None
                run_exception: Exception | None = None
                timed_out = False
                cancelled_by_shutdown = False
                loop: AgentLoop | None = None
                usage = TokenUsage()

                mcp_cm = (
                    self._mcp_tools_factory(job_config, workspace)
                    if job.use_mcp
                    else _empty_mcp_tools(job_config, workspace)
                )

                try:
                    async with mcp_cm as mcp_tools:
                        provider = self._provider_factory(job_config)
                        base_registry = self._registry_factory(job_config)
                        builtin_tools = base_registry.all_sorted()
                        builtin_names = {tool.name for tool in builtin_tools}
                        extra_unique = [t for t in mcp_tools if t.name not in builtin_names]
                        registry = ToolRegistry([*builtin_tools, *extra_unique])

                        # 无人值守绝不传人工回调；仅在显式配置 approval_mode="auto" 时挂载审查模型
                        reviewer = (
                            AutoReviewer(provider.with_temperature(0.0))
                            if job_policy.approval_mode == "auto"
                            else None
                        )
                        gatekeeper = Gatekeeper(
                            job_policy,
                            approval_callback=None,
                            reviewer=reviewer,
                        )
                        loop = AgentLoop(
                            provider=provider,
                            store=store,
                            registry=registry,
                            gatekeeper=gatekeeper,
                            workspace=workspace,
                            config=job_config,
                            system_prompt=DEFAULT_SYSTEM_PROMPT,
                            session_kind="scheduled",
                            scheduled_job=job.name,
                        )

                        async with asyncio.timeout(job.timeout_s):
                            async for ev in loop.run_turn(job.prompt):
                                if isinstance(ev, TurnDoneEvent):
                                    steps = ev.steps
                                    stop_reason = ev.stop_reason
                                elif isinstance(ev, TurnErrorEvent):
                                    turn_error = f"{ev.code}: {ev.message}"

                        usage = loop.session_usage()
                except TimeoutError:
                    timed_out = True
                except asyncio.CancelledError:
                    cancelled_by_shutdown = True
                    # 守护进程关闭中断时仍写回终态，避免账本永久滞留在 running
                    if loop is not None:
                        usage = loop.session_usage()
                    partial = _last_nonempty_assistant_text(store.events)
                    cancel_summary = "Cancelled by scheduler shutdown."
                    if partial:
                        cancel_summary = f"{cancel_summary} {_single_line_preview(partial, 160)}"
                    final_cancel = CronRunRecord(
                        run_id=run_id,
                        job_name=job.name,
                        trigger=trigger,
                        scheduled_slot=scheduled_slot,
                        started_at=started_at,
                        finished_at=utc_now_iso(),
                        duration_s=round(time.monotonic() - t0, 2),
                        status="error",
                        session_id=store.session_id,
                        steps=sum(
                            1 for e in store.events if isinstance(e, AssistantMessageEvent)
                        ),
                        summary=cancel_summary,
                        usage=usage if usage.total_tokens > 0 else None,
                    )
                    self.state_store.record_finish(final_cancel)
                    raise
                except Exception as exc:
                    run_exception = exc

                if not cancelled_by_shutdown:
                    if steps == 0:
                        steps = sum(
                            1 for e in store.events if isinstance(e, AssistantMessageEvent)
                        )
                    if loop is not None:
                        usage = loop.session_usage()
                    elif usage.total_tokens == 0:
                        for ev in store.events:
                            if isinstance(ev, AssistantMessageEvent):
                                usage = usage + ev.usage

                    final_text = _last_nonempty_assistant_text(store.events)
                    status: CronRunStatus
                    summary: str
                    if timed_out:
                        status = "timeout"
                        summary = f"Timed out after {job.timeout_s}s."
                        if final_text:
                            summary = f"{summary} {_single_line_preview(final_text, 160)}"
                    elif run_exception is not None:
                        status = "error"
                        summary = _single_line_preview(f"Error: {run_exception}", 240)
                    elif stop_reason in ("max_steps", "doom_loop") or turn_error is not None:
                        status = "error"
                        reason = turn_error or f"Stopped with reason: {stop_reason}"
                        summary = _single_line_preview(reason, 240)
                        if final_text:
                            summary = _single_line_preview(f"{reason} | {final_text}", 240)
                    else:
                        status = "ok"
                        summary = (
                            _single_line_preview(final_text, 240)
                            if final_text
                            else "Completed without a closing message."
                        )

                    final_rec = CronRunRecord(
                        run_id=run_id,
                        job_name=job.name,
                        trigger=trigger,
                        scheduled_slot=scheduled_slot,
                        started_at=started_at,
                        finished_at=utc_now_iso(),
                        duration_s=round(time.monotonic() - t0, 2),
                        status=status,
                        session_id=store.session_id,
                        steps=steps,
                        summary=summary,
                        usage=usage if usage.total_tokens > 0 else None,
                    )
                    self.state_store.record_finish(final_rec)
                    return final_rec
        finally:
            job_lock.release()

        raise AssertionError("Unreachable cron run state")

    async def run_job_by_name(self, name: str) -> CronRunRecord:
        """按名称查找 jobs.toml 中的任务并立即执行一次（忽略 enabled 开关与分钟槽去重）"""
        jobs = load_cron_jobs(self.cron_dir)
        for job in jobs:
            if job.name == name:
                return await self.run_job(job, trigger="manual")
        available = ", ".join(j.name for j in jobs) or "none"
        raise ValueError(f"Cron job '{name}' not found (configured: {available}).")

    async def tick(
        self,
        *,
        now: datetime | None = None,
        on_start: Callable[[CronJobConfig, str], None] | None = None,
        on_finish: Callable[[CronRunRecord], None] | None = None,
    ) -> list[CronRunRecord]:
        """单次巡检当前本地分钟内到点的已启用任务，顺序执行完毕后返回全部结果"""
        local_now = now if now is not None else datetime.now().astimezone()
        if local_now.tzinfo is None:
            local_now = local_now.astimezone()
        slot_dt = local_now.replace(second=0, microsecond=0)
        slot_iso = format_minute_slot(slot_dt)

        jobs = load_cron_jobs(self.cron_dir)
        results: list[CronRunRecord] = []
        for job in jobs:
            if not job.enabled:
                continue
            if not job.parsed_schedule().matches(slot_dt):
                continue
            if not self.state_store.claim_scheduled_slot(job.name, slot_iso):
                continue
            if on_start is not None:
                on_start(job, slot_iso)
            rec = await self.run_job(job, trigger="schedule", scheduled_slot=slot_iso)
            if on_finish is not None:
                on_finish(rec)
            results.append(rec)
        return results

    async def serve(
        self,
        *,
        on_log: Callable[[str], None] | None = None,
        on_job_finish: Callable[[CronJobConfig, CronRunRecord], Awaitable[None] | None]
        | None = None,
        stop_event: asyncio.Event | None = None,
        now_fn: Callable[[], datetime] | None = None,
        max_sleep_s: float = _DAEMON_MAX_SLEEP_S,
        acquire_daemon_lock: bool = True,
    ) -> None:
        """运行前台常驻调度循环：可选持有 _daemon.lock 防双实例，每分钟热加载配置并异步派发任务"""
        daemon_lock: FileLock | None = None
        if acquire_daemon_lock:
            daemon_lock_path = _cron_lock_path(self.cron_dir, "_daemon.lock")
            daemon_lock = FileLock(daemon_lock_path, owner="cron-daemon")
            try:
                daemon_lock.acquire(timeout=0.0)
            except SessionLockError as exc:
                holder = read_lock_holder(daemon_lock_path)
                holder_desc = (
                    f" ({holder.format_brief()})" if holder and holder.format_brief() else ""
                )
                raise SessionLockError(
                    f"Another OIMate cron daemon is already running{holder_desc}.",
                    lock_path=daemon_lock_path,
                    holder=holder,
                ) from exc

        def _log(msg: str) -> None:
            if on_log is not None:
                on_log(msg)

        clock = now_fn or (lambda: datetime.now().astimezone())
        stopper = stop_event or asyncio.Event()
        active_tasks: set[asyncio.Task[CronRunRecord]] = set()
        last_config_error: str | None = None

        async def _dispatch(job: CronJobConfig, slot_iso: str) -> CronRunRecord:
            _log(f"[{slot_iso}] Triggered job '{job.name}' (workspace={job.resolved_workspace()})")
            rec = await self.run_job(job, trigger="schedule", scheduled_slot=slot_iso)
            sid_part = f" session={rec.session_id}" if rec.session_id else ""
            _log(
                f"[{slot_iso}] Finished job '{job.name}': status={rec.status} "
                f"({rec.duration_s:.1f}s, {rec.steps} steps{sid_part})"
            )
            if on_job_finish is not None:
                try:
                    maybe_awaitable = on_job_finish(job, rec)
                    if maybe_awaitable is not None:
                        await maybe_awaitable
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _log(f"[{slot_iso}] Warning: on_job_finish failed for '{job.name}': {exc}")
            return rec

        try:
            _log(f"OIMate cron scheduler started (dir={self.cron_dir}). Press Ctrl+C to stop.")
            while not stopper.is_set():
                current = clock()
                if current.tzinfo is None:
                    current = current.astimezone()
                slot_dt = current.replace(second=0, microsecond=0)
                slot_iso = format_minute_slot(slot_dt)

                try:
                    jobs = load_cron_jobs(self.cron_dir)
                    last_config_error = None
                except (ValueError, OSError) as exc:
                    err_text = str(exc)
                    if err_text != last_config_error:
                        _log(f"Warning: skipping tick due to jobs.toml error: {err_text}")
                        last_config_error = err_text
                    jobs = []

                for job in jobs:
                    if not job.enabled:
                        continue
                    if not job.parsed_schedule().matches(slot_dt):
                        continue
                    if not self.state_store.claim_scheduled_slot(job.name, slot_iso):
                        continue
                    task = asyncio.create_task(_dispatch(job, slot_iso))
                    active_tasks.add(task)
                    task.add_done_callback(active_tasks.discard)

                # 分段精准睡眠到下一分钟整点，既几乎零 CPU 占用又防系统休眠时钟跳变
                next_minute = slot_dt + timedelta(minutes=1)
                now_after = clock()
                if now_after.tzinfo is None:
                    now_after = now_after.astimezone()
                remaining = (next_minute - now_after.astimezone(slot_dt.tzinfo)).total_seconds()
                sleep_s = min(max(remaining, 0.2), max_sleep_s)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stopper.wait(), timeout=sleep_s)
        finally:
            if active_tasks:
                for task in list(active_tasks):
                    task.cancel()
                await asyncio.gather(*active_tasks, return_exceptions=True)
            if daemon_lock is not None:
                daemon_lock.release()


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
                    lines.append(f"  prompt: {_single_line_preview(job.prompt, 160)}")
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

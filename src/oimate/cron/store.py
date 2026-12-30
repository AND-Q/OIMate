"""定时任务配置（jobs.toml）与执行状态账本（state.json）的原子持久化存储"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import tomllib
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from oimate.cron.schedule import CronSchedule, parse_cron_expression
from oimate.policy.gatekeeper import ApprovalMode
from oimate.providers.base import TokenUsage
from oimate.storage.lock import FileLock

# 定时任务状态目录内文件与锁目录名称
JOBS_FILENAME = "jobs.toml"
STATE_FILENAME = "state.json"
CRON_LOCKS_DIRNAME = ".locks"

# 状态账本最多保留的近期触发记录数
MAX_HISTORY_RECORDS = 200

# 定时任务默认单次最大步数与超时（秒）
DEFAULT_CRON_MAX_STEPS = 15
DEFAULT_CRON_TIMEOUT_S = 300

# 账本与配置写锁等待超时（秒）
_STATE_LOCK_TIMEOUT_S = 5.0

# 合法任务名规则：首字符为字母或数字，长度 1~64，仅含字母数字点号下划线短横线
_JOB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

CronRunStatus = Literal["running", "ok", "error", "timeout", "skipped"]
CronTriggerKind = Literal["schedule", "manual"]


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


def cron_lock_path(cron_dir: Path, filename: str) -> Path:
    """返回 cron 锁目录下的指定锁文件路径"""
    return cron_dir / CRON_LOCKS_DIRNAME / filename


def lock_path_for_job(cron_dir: Path, job_name: str) -> Path:
    """返回单个定时任务的跨进程防重入锁文件路径"""
    if _JOB_NAME_RE.match(job_name):
        return cron_lock_path(cron_dir, f"job-{job_name}.lock")
    digest = hashlib.sha256(job_name.encode("utf-8")).hexdigest()[:16]
    return cron_lock_path(cron_dir, f"job-{digest}.lock")


def format_minute_slot(dt: datetime) -> str:
    """将时间归一化为本机时区精确到分钟的槽位字符串（如 2026-12-05T09:00+08:00）"""
    local_dt = dt if dt.tzinfo is not None else dt.astimezone()
    return local_dt.replace(second=0, microsecond=0).isoformat(timespec="minutes")


def single_line_preview(text: str, max_chars: int = 240) -> str:
    """将多行正文折叠为紧凑单行摘要，超长截断"""
    collapsed = " ".join(text.split())
    if len(collapsed) > max_chars:
        return collapsed[: max_chars - 1].rstrip() + "…"
    return collapsed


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
    lock = FileLock(cron_lock_path(cron_dir, "_jobs.lock"), owner="cron-jobs")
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


class CronStateStore:
    """管理 ~/.oimate/cron/state.json 的跨进程安全读写与原子落盘"""

    def __init__(self, cron_dir: Path) -> None:
        self.cron_dir = cron_dir
        self.state_path = cron_dir / STATE_FILENAME
        self._lock_path = cron_lock_path(cron_dir, "_state.lock")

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

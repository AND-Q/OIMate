"""无人值守定时任务调度与执行器：单任务防重入执行、单次巡检 tick 与常驻调度循环 serve"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from oimate.config import Config, PolicyConfig
from oimate.core.context import DEFAULT_SYSTEM_PROMPT
from oimate.core.loop import AgentLoop, TurnDoneEvent, TurnErrorEvent
from oimate.cron.store import (
    DEFAULT_CRON_MAX_STEPS,
    CronJobConfig,
    CronRunRecord,
    CronRunStatus,
    CronStateStore,
    CronTriggerKind,
    cron_lock_path,
    format_minute_slot,
    load_cron_jobs,
    lock_path_for_job,
    single_line_preview,
)
from oimate.policy.gatekeeper import Gatekeeper
from oimate.policy.reviewer import AutoReviewer
from oimate.providers.base import ModelAdapter, TokenUsage
from oimate.session.events import AssistantMessageEvent, SessionEvent, utc_now_iso
from oimate.session.store import SessionStore
from oimate.storage.lock import FileLock, SessionLockError, read_lock_holder
from oimate.tools.base import Tool, ToolRegistry

# 守护进程分段睡眠单段上限（秒），防电脑休眠醒来时钟跳变且便于及时响应 Ctrl+C
_DAEMON_MAX_SLEEP_S = 15.0

ProviderFactory = Callable[[Config], ModelAdapter]
RegistryFactory = Callable[[Config], ToolRegistry]
McpToolsContextFactory = Callable[[Config, Path], AbstractAsyncContextManager[list[Tool]]]


def _generate_run_id() -> str:
    """生成带 UTC 时间戳与随机后缀的执行记录 ID"""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{secrets.token_hex(3)}"


def _last_nonempty_assistant_text(events: list[SessionEvent]) -> str:
    """从会话事件中提取最后一条非空助手正文，用于生成执行摘要或部分进展"""
    for ev in reversed(events):
        if isinstance(ev, AssistantMessageEvent) and ev.content.strip():
            return ev.content.strip()
    return ""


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
                        cancel_summary = f"{cancel_summary} {single_line_preview(partial, 160)}"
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
                            summary = f"{summary} {single_line_preview(final_text, 160)}"
                    elif run_exception is not None:
                        status = "error"
                        summary = single_line_preview(f"Error: {run_exception}", 240)
                    elif stop_reason in ("max_steps", "doom_loop") or turn_error is not None:
                        status = "error"
                        reason = turn_error or f"Stopped with reason: {stop_reason}"
                        summary = single_line_preview(reason, 240)
                        if final_text:
                            summary = single_line_preview(f"{reason} | {final_text}", 240)
                    else:
                        status = "ok"
                        summary = (
                            single_line_preview(final_text, 240)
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
            daemon_lock_path = cron_lock_path(self.cron_dir, "_daemon.lock")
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

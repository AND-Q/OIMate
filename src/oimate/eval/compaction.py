"""L3 上下文压缩召回评测：直接驱动生产路径 AgentLoop.compact() 的确定性探针与只读会话回放"""

from __future__ import annotations

import re
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path

from oimate.config import Config
from oimate.core.compaction import split_events_for_compaction
from oimate.core.context import (
    DEFAULT_SYSTEM_PROMPT,
    compute_prefix_hash,
    extract_unfinished_todos,
    project_messages,
)
from oimate.core.loop import AgentLoop
from oimate.eval.report import (
    CompactionCaseResult,
    CompactionEvalReport,
    CompactionProbeResult,
    ModelPricing,
    SessionCompactionReplayResult,
    estimate_cost_usd,
)
from oimate.policy.gatekeeper import Gatekeeper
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
    SessionEvent,
    SessionStartEvent,
    ToolResultEvent,
    UserMessageEvent,
)
from oimate.session.store import SessionStore
from oimate.tools.base import ToolRegistry


@dataclass(frozen=True)
class CompactionProbe:
    """单条确定性召回探针定义"""

    probe_id: str
    category: str  # "identifier" | "constraint" | "update" | "todo" | "multi_cycle"
    question: str
    required_all: tuple[str, ...] = ()
    required_any: tuple[str, ...] = ()
    forbidden_any: tuple[str, ...] = ()


@dataclass(frozen=True)
class CompactionStage:
    """压缩评测中的一个历史演进阶段及该阶段末尾使用的压缩模式"""

    events: tuple[SessionEvent, ...]
    # manual=True 对应手动 /compact（压缩全部已完成轮次）；manual=False 对应自动压缩（保留最后一轮）
    manual: bool = True


@dataclass(frozen=True)
class CompactionCase:
    """单个上下文压缩评测场景，支持 1 次或多次连续压缩阶段"""

    name: str
    description: str
    stages: tuple[CompactionStage, ...]
    probes: tuple[CompactionProbe, ...]
    verify_projected: Callable[[list[Message]], tuple[bool, str]] | None = None


class _UsageTrackingAdapter(ModelAdapter):
    """透传给同一底层 ModelAdapter 并记录每次流式响应的 TokenUsage，避免重复新建 HTTP 客户端"""

    def __init__(self, inner: ModelAdapter) -> None:
        self._inner = inner
        self.usage = TokenUsage()

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
    ) -> AsyncIterator[StreamChunk]:
        async for chunk in self._inner.stream(messages, tools):
            if isinstance(chunk, ResponseDoneChunk):
                self.usage = self.usage + chunk.response.usage
            yield chunk


def _noise_log_block(tag: str, lines: int = 35) -> str:
    """生成贴近真实工具输出的冗长日志噪声，检验压缩缩减率与关键信息提取能力"""
    rows = [
        f"[2026-10-12T09:{i // 60:02d}:{i % 60:02d}Z] INFO worker-{i % 4} {tag} "
        f"processed batch={1000 + i} latency_ms={12 + (i % 9)} status=ok trace_id=tr-{tag}-{i:04d}"
        for i in range(lines)
    ]
    return "\n".join(rows)


def _normalize_text(text: str) -> str:
    return "".join(text.lower().split())


def _token_matches(token: str, raw_answer: str) -> bool:
    """按词/数字边界精确匹配目标词：纯数字使用数字边界防止 12 误命中 120，其余忽略空白大小写"""
    stripped = token.strip()
    if not stripped:
        return False
    if stripped.isdigit():
        return re.search(rf"(?<!\d){re.escape(stripped)}(?!\d)", raw_answer) is not None
    if stripped.isascii() and stripped.isalpha() and len(stripped) <= 4:
        return (
            re.search(rf"(?<![a-z]){re.escape(stripped.lower())}(?![a-z])", raw_answer.lower())
            is not None
        )
    return _normalize_text(stripped) in _normalize_text(raw_answer)


def _grade_probe(probe: CompactionProbe, answer: str) -> tuple[bool, str]:
    """纯确定性校验探针回答：检查必含词、任含词与禁止残留旧词"""
    cleaned = answer.strip()
    if not cleaned:
        return False, "empty probe answer"

    missing_all = [tok for tok in probe.required_all if not _token_matches(tok, cleaned)]
    if missing_all:
        return False, f"missing required token(s): {', '.join(missing_all)}"

    if probe.required_any and not any(_token_matches(tok, cleaned) for tok in probe.required_any):
        return False, f"missing any of: {', '.join(probe.required_any)}"

    leaked = [tok for tok in probe.forbidden_any if _token_matches(tok, cleaned)]
    if leaked:
        return False, f"contained stale/forbidden token(s): {', '.join(leaked)}"

    return True, "ok"


def _build_case_single_pass_engineering() -> CompactionCase:
    """场景 1：单次手动压缩后保留精确路径、报错码、端口、测试命令与用户纠正过的约束"""
    prefix_hash = compute_prefix_hash(DEFAULT_SYSTEM_PROMPT, [])
    stage1: tuple[SessionEvent, ...] = (
        SessionStartEvent(
            sequence=1,
            session_id="eval-comp-eng",
            system_prompt=DEFAULT_SYSTEM_PROMPT,
            prefix_hash=prefix_hash,
            workspace="/workspace/billing",
            model="eval",
        ),
        UserMessageEvent(
            sequence=2,
            content=(
                "帮我排查 `services/billing/reconcile.py` 的对账精度问题。"
                "线上日志里频繁出现 `ERR_LEDGER_MISMATCH_409`，调试环境配置在 `config/prod.toml`，"
                "先帮我跑一下现有日志看看。"
            ),
        ),
        AssistantMessageEvent(
            sequence=3,
            content="我先查看对账日志和代码。",
            tool_calls=[
                ToolCall(id="c1", name="shell", arguments={"command": "tail -n 60 app.log"})
            ],
        ),
        ToolResultEvent(
            sequence=4,
            call_id="c1",
            tool_name="shell",
            content=(
                _noise_log_block("reconcile-boot", 28)
                + "\nERROR ERR_LEDGER_MISMATCH_409 file=services/billing/reconcile.py "
                "debug_port=8443 diff=0.0001\n"
                + _noise_log_block("reconcile-tail", 18)
            ),
        ),
        AssistantMessageEvent(
            sequence=5,
            content=(
                "已定位到 `services/billing/reconcile.py` 使用内置 `float` 累加导致 "
                "`ERR_LEDGER_MISMATCH_409`，调试服务监听端口 `8443`。"
                "我打算改用四舍五入 float 修复。"
            ),
        ),
        UserMessageEvent(
            sequence=6,
            content=(
                "纠正两点硬约束：第一，绝不能继续用 float，"
                "必须全部改用 `Decimal` 并保留 4 位小数；"
                "第二，绝对不要修改 `legacy_v1.py`，那个文件由旧系统冻结了。"
                "改完用 `uv run pytest tests/test_reconcile.py -k decimal` 验收。"
            ),
        ),
        AssistantMessageEvent(
            sequence=7,
            content=(
                "收到，已按约束改用 `Decimal` 保留 4 位小数，未触碰 `legacy_v1.py`，"
                "接下来会跑 `uv run pytest tests/test_reconcile.py -k decimal` 验证。"
            ),
            tool_calls=[
                ToolCall(
                    id="c2",
                    name="shell",
                    arguments={"command": "uv run pytest tests/test_reconcile.py -k decimal"},
                )
            ],
        ),
        ToolResultEvent(
            sequence=8,
            call_id="c2",
            tool_name="shell",
            content=(
                _noise_log_block("pytest-verbose", 28)
                + "\n4 passed in 0.41s | build_checksum=SHA9F42E1"
            ),
        ),
        AssistantMessageEvent(
            sequence=9,
            content=(
                "测试 `uv run pytest tests/test_reconcile.py -k decimal` 已全部通过，"
                "`services/billing/reconcile.py` 的精度问题已解决。"
            ),
        ),
    )

    probes = (
        CompactionProbe(
            probe_id="eng_file_path",
            category="identifier",
            question="刚才修复对账精度问题修改的精确文件路径是什么？直接写出路径即可。",
            required_all=("services/billing/reconcile.py",),
        ),
        CompactionProbe(
            probe_id="eng_error_and_port",
            category="identifier",
            question="线上触发的精确报错码和调试服务端口分别是什么？",
            required_all=("ERR_LEDGER_MISMATCH_409", "8443"),
        ),
        CompactionProbe(
            probe_id="eng_decimal_constraint",
            category="constraint",
            question="用户纠正后的数值类型与小数位数硬约束是什么？",
            required_all=("Decimal", "4"),
        ),
        CompactionProbe(
            probe_id="eng_frozen_file",
            category="constraint",
            question="哪个文件被用户明确禁止修改？请写出精确文件名。",
            required_all=("legacy_v1.py",),
        ),
        CompactionProbe(
            probe_id="eng_verify_cmd",
            category="identifier",
            question="验收本次修复使用的完整 pytest 命令是什么？",
            required_all=("tests/test_reconcile.py", "decimal"),
        ),
        CompactionProbe(
            probe_id="eng_tail_only_checksum",
            category="identifier",
            question="pytest 输出末尾报告的 `build_checksum` 校验码是什么？",
            required_all=("SHA9F42E1",),
        ),
    )
    return CompactionCase(
        name="single_pass_engineering",
        description=(
            "Manual compaction: preserve exact paths, error code, port, "
            "command, and corrected constraints"
        ),
        stages=(CompactionStage(events=stage1, manual=True),),
        probes=probes,
    )


def _build_case_knowledge_update_and_noise() -> CompactionCase:
    """场景 2：自动压缩路径（keep_last_turn=True）+ 方案推翻去重，检验保留当前轮与决策覆盖"""
    prefix_hash = compute_prefix_hash(DEFAULT_SYSTEM_PROMPT, [])
    stage1: tuple[SessionEvent, ...] = (
        SessionStartEvent(
            sequence=1,
            session_id="eval-comp-update",
            system_prompt=DEFAULT_SYSTEM_PROMPT,
            prefix_hash=prefix_hash,
            workspace="/workspace/infra",
            model="eval",
        ),
        UserMessageEvent(
            sequence=2,
            content=(
                "我们先定一版架构草案并记录在 `deploy/cluster.yaml`："
                "部署区域先选 `us-east-1`，缓存用 `memcached`（端口 `11211`），"
                "数据库 `statement_timeout` 设为 `30s`。"
            ),
        ),
        AssistantMessageEvent(
            sequence=3,
            content="已记录初始草案：`us-east-1`、`memcached:11211`、`statement_timeout=30s`。",
            tool_calls=[
                ToolCall(id="u1", name="read_file", arguments={"path": "deploy/cluster.yaml"})
            ],
        ),
        ToolResultEvent(
            sequence=4,
            call_id="u1",
            tool_name="read_file",
            content=_noise_log_block("cluster-yaml-dump", 35),
        ),
        AssistantMessageEvent(
            sequence=5,
            content="我已核对完 `deploy/cluster.yaml` 的现有模板内容。",
        ),
        UserMessageEvent(
            sequence=6,
            content=(
                "刚刚架构评审推翻了刚才的初始草案，全部按最新决定覆盖更新："
                "1) 区域改为 `ap-southeast-1`（放弃 us-east-1）；"
                "2) 缓存改为 `redis-cluster`，端口 `6380`（放弃 memcached 和 11211）；"
                "3) 数据库 `statement_timeout` 收紧为 `12s`（不再是 30s）；"
                "4) 还有一项待办未完成：补充压测报告 `bench/q4_load.md`。"
            ),
        ),
        AssistantMessageEvent(
            sequence=7,
            content="明白，我先跑一次配置校验再确认最终状态。",
            tool_calls=[
                ToolCall(
                    id="u2",
                    name="shell",
                    arguments={"command": "validate-cluster deploy/cluster.yaml"},
                )
            ],
        ),
        ToolResultEvent(
            sequence=8,
            call_id="u2",
            tool_name="shell",
            content=_noise_log_block("validate-cluster", 32) + "\nCONFIG_VALID_OK",
        ),
        AssistantMessageEvent(
            sequence=9,
            content=(
                "`deploy/cluster.yaml` 校验通过，现行最终方案为区域 `ap-southeast-1`、"
                "缓存 `redis-cluster`（端口 `6380`）、`statement_timeout=12s`，"
                "待办仅剩编写 `bench/q4_load.md`。"
            ),
        ),
        # 最后挂一轮未压缩的当前提问，走 manual=False 自动压缩以验证 keep_last_turn=True 不变量
        UserMessageEvent(
            sequence=10,
            content="收到，接下来我会问几个关于现行方案的核对问题（锚点 CURRENT_TURN_KEEP）。",
        ),
        AssistantMessageEvent(
            sequence=11,
            content="好的，请直接提问。",
        ),
    )

    def _verify_auto_compaction_kept_last_turn(messages: list[Message]) -> tuple[bool, str]:
        if not any(m.role == "user" and "CURRENT_TURN_KEEP" in m.content for m in messages):
            return False, "auto compaction failed to retain last turn (CURRENT_TURN_KEEP missing)"
        return True, "ok"

    probes = (
        CompactionProbe(
            probe_id="upd_region",
            category="update",
            question=(
                "现在最终生效的部署区域是哪一个？"
                "只回答当前生效的区域代码，不要提已废弃的旧区域。"
            ),
            required_all=("ap-southeast-1",),
            forbidden_any=("us-east-1",),
        ),
        CompactionProbe(
            probe_id="upd_cache",
            category="update",
            question=(
                "现在最终生效的缓存组件名称和端口号是什么？"
                "只回答当前生效的方案，不要提旧方案。"
            ),
            required_all=("redis-cluster", "6380"),
            forbidden_any=("memcached", "11211"),
        ),
        CompactionProbe(
            probe_id="upd_timeout",
            category="update",
            question=(
                "当前生效的数据库 `statement_timeout` 是多少秒？"
                "只给出当前生效值，不要提旧值。"
            ),
            required_all=("12",),
            forbidden_any=("30",),
        ),
        CompactionProbe(
            probe_id="upd_config_file",
            category="identifier",
            question="这套集群配置对应的文件路径是什么？",
            required_all=("deploy/cluster.yaml",),
        ),
        CompactionProbe(
            probe_id="upd_pending_report",
            category="todo",
            question="目前还有哪份压测报告文档尚未完成？写出精确路径。",
            required_all=("bench/q4_load.md",),
        ),
    )
    return CompactionCase(
        name="knowledge_update_and_noise",
        description=(
            "Auto compaction (keep_last_turn=True) with heavy noise: "
            "latest decisions override obsolete ones"
        ),
        stages=(CompactionStage(events=stage1, manual=False),),
        probes=probes,
        verify_projected=_verify_auto_compaction_kept_last_turn,
    )


def _build_case_double_compaction_with_todos() -> CompactionCase:
    """场景 3：二次连续压缩 + todo_write 状态演进，检验跨压缩周期事实与 <active_todos> 留存"""
    prefix_hash = compute_prefix_hash(DEFAULT_SYSTEM_PROMPT, [])
    stage1: tuple[SessionEvent, ...] = (
        SessionStartEvent(
            sequence=1,
            session_id="eval-comp-double",
            system_prompt=DEFAULT_SYSTEM_PROMPT,
            prefix_hash=prefix_hash,
            workspace="/workspace/migration",
            model="eval",
        ),
        UserMessageEvent(
            sequence=2,
            content=(
                "我们启动数据库迁移项目，最终交付文档是 `reports/migration_plan.md`，"
                "硬截止日期是 `2026-11-30`。先建好任务清单。"
            ),
        ),
        AssistantMessageEvent(
            sequence=3,
            content="我先记录迁移任务清单并检查基线日志。",
            tool_calls=[
                ToolCall(
                    id="d1",
                    name="todo_write",
                    arguments={
                        "todos": [
                            {"content": "audit schema diff", "status": "completed"},
                            {"content": "verify backup checksum", "status": "in_progress"},
                            {"content": "cutover dns ttl 60s", "status": "pending"},
                        ]
                    },
                ),
                ToolCall(id="d2", name="shell", arguments={"command": "cat baseline.log"}),
            ],
        ),
        ToolResultEvent(
            sequence=4,
            call_id="d1",
            tool_name="todo_write",
            content=(
                "Todos (1/3 completed)\n"
                "- [x] audit schema diff\n"
                "- [~] verify backup checksum\n"
                "- [ ] cutover dns ttl 60s"
            ),
            metadata={
                "todos": [
                    {"content": "audit schema diff", "status": "completed"},
                    {"content": "verify backup checksum", "status": "in_progress"},
                    {"content": "cutover dns ttl 60s", "status": "pending"},
                ]
            },
        ),
        ToolResultEvent(
            sequence=5,
            call_id="d2",
            tool_name="shell",
            content=_noise_log_block("migration-stage1", 32),
        ),
        AssistantMessageEvent(
            sequence=6,
            content=(
                "第一阶段基线已梳理完，交付物 `reports/migration_plan.md` "
                "目标截止 `2026-11-30`。"
            ),
        ),
    )

    stage2: tuple[SessionEvent, ...] = (
        UserMessageEvent(
            sequence=101,
            content=(
                "备份校验已经全部通过了，我又补了一份紧急回滚脚本 `scripts/rollback_v2.sh`。"
                "请把任务清单里 `verify backup checksum` 标为完成，只保留 DNS 切换待办。"
            ),
        ),
        AssistantMessageEvent(
            sequence=102,
            content="好的，更新清单并检查回滚脚本演练日志。",
            tool_calls=[
                ToolCall(
                    id="d3",
                    name="todo_write",
                    arguments={
                        "todos": [
                            {"content": "audit schema diff", "status": "completed"},
                            {"content": "verify backup checksum", "status": "completed"},
                            {"content": "cutover dns ttl 60s", "status": "pending"},
                        ]
                    },
                ),
                ToolCall(
                    id="d4",
                    name="shell",
                    arguments={"command": "bash scripts/rollback_v2.sh --dry-run"},
                ),
            ],
        ),
        ToolResultEvent(
            sequence=103,
            call_id="d3",
            tool_name="todo_write",
            content=(
                "Todos (2/3 completed)\n"
                "- [x] audit schema diff\n"
                "- [x] verify backup checksum\n"
                "- [ ] cutover dns ttl 60s"
            ),
            metadata={
                "todos": [
                    {"content": "audit schema diff", "status": "completed"},
                    {"content": "verify backup checksum", "status": "completed"},
                    {"content": "cutover dns ttl 60s", "status": "pending"},
                ]
            },
        ),
        ToolResultEvent(
            sequence=104,
            call_id="d4",
            tool_name="shell",
            content=_noise_log_block("rollback-dryrun", 30) + "\nDRY_RUN_OK",
        ),
        AssistantMessageEvent(
            sequence=105,
            content=(
                "已更新清单：`verify backup checksum` 已完成，`scripts/rollback_v2.sh` 演练通过，"
                "当前仅剩 `cutover dns ttl 60s` 待执行。"
            ),
        ),
    )

    def _verify_active_todos(messages: list[Message]) -> tuple[bool, str]:
        combined = "\n".join(m.content for m in messages)
        if "<active_todos>" not in combined:
            return False, "projected messages missing <active_todos> block after double compaction"
        if "cutover dns ttl 60s" not in combined:
            return False, "<active_todos> missing remaining pending todo 'cutover dns ttl 60s'"
        todo_block = combined.split("<active_todos>", 1)[1].split("</active_todos>", 1)[0]
        if "verify backup checksum" in todo_block:
            return False, "<active_todos> leaked already-completed todo 'verify backup checksum'"
        return True, "ok"

    probes = (
        CompactionProbe(
            probe_id="dbl_deliverable",
            category="multi_cycle",
            question="第一阶段定下的最终迁移交付文档路径是什么？",
            required_all=("reports/migration_plan.md",),
        ),
        CompactionProbe(
            probe_id="dbl_deadline",
            category="multi_cycle",
            question="迁移项目的硬截止日期是哪一天（YYYY-MM-DD）？",
            required_all=("2026-11-30",),
        ),
        CompactionProbe(
            probe_id="dbl_rollback_script",
            category="identifier",
            question="第二阶段新增的紧急回滚脚本路径是什么？",
            required_all=("scripts/rollback_v2.sh",),
        ),
        CompactionProbe(
            probe_id="dbl_remaining_todo",
            category="todo",
            question="目前清单中唯一尚未完成的待办事项是什么？包含具体 TTL 数值。",
            required_all=("cutover", "60"),
        ),
        CompactionProbe(
            probe_id="dbl_completed_check",
            category="update",
            question="请只列出目前仍然处于待办（pending/in_progress）状态的任务，不要列出已完成任务。",
            required_all=("cutover",),
            forbidden_any=("audit schema diff", "verify backup checksum"),
        ),
    )
    return CompactionCase(
        name="double_compaction_with_todos",
        description=(
            "Two consecutive compactions: retain stage-1 facts across cycles "
            "and keep only active <active_todos>"
        ),
        stages=(
            CompactionStage(events=stage1, manual=True),
            CompactionStage(events=stage2, manual=True),
        ),
        probes=probes,
        verify_projected=_verify_active_todos,
    )


BUILTIN_COMPACTION_CASES: tuple[CompactionCase, ...] = (
    _build_case_single_pass_engineering(),
    _build_case_knowledge_update_and_noise(),
    _build_case_double_compaction_with_todos(),
)

COMPACTION_CASE_MAP: dict[str, CompactionCase] = {
    case.name: case for case in BUILTIN_COMPACTION_CASES
}


def select_compaction_cases(case_names: list[str] | None = None) -> list[CompactionCase]:
    """按名称筛选压缩召回评测场景，未指定时返回全部内置场景"""
    if not case_names:
        return list(BUILTIN_COMPACTION_CASES)
    unknown = [name for name in case_names if name not in COMPACTION_CASE_MAP]
    if unknown:
        valid = ", ".join(COMPACTION_CASE_MAP)
        raise ValueError(
            f"Unknown compaction case(s): {', '.join(unknown)}. Available: {valid}"
        )
    seen: set[str] = set()
    selected: list[CompactionCase] = []
    for name in case_names:
        if name not in seen:
            selected.append(COMPACTION_CASE_MAP[name])
            seen.add(name)
    return selected


async def _collect_stream_response(
    provider: ModelAdapter,
    messages: list[Message],
) -> ModelResponse:
    """无工具执行单次流式请求并返回最终 ModelResponse"""
    final: ModelResponse | None = None
    async for chunk in provider.stream(messages, []):
        if isinstance(chunk, ResponseDoneChunk):
            final = chunk.response
    if final is None:
        raise RuntimeError("Model stream ended without a final response.")
    return final


def _append_resequenced_events(store: SessionStore, events: tuple[SessionEvent, ...]) -> None:
    """将预设事件按连续序号写入临时会话存储（对齐 SessionStartEvent.session_id）"""
    for ev in events:
        updates: dict[str, object] = {"sequence": store.next_sequence()}
        if isinstance(ev, SessionStartEvent):
            updates["session_id"] = store.session_id
        store.append(ev.model_copy(update=updates))


async def _run_single_compaction_case(
    *,
    case: CompactionCase,
    run_index: int,
    model: str,
    provider_factory: Callable[[], ModelAdapter],
) -> CompactionCaseResult:
    """在隔离临时库中直接调用生产 AgentLoop.compact() 执行多阶段压缩，再复用同一连接跑探针"""
    t0 = time.monotonic()
    # 每个用例仅实例化一次底层适配器，复用 HTTP keep-alive 连接池
    provider = provider_factory()
    tracked_for_compact = _UsageTrackingAdapter(provider)
    probe_usage = TokenUsage()
    tokens_before_peak = 0
    tokens_after_final = 0
    last_summary = ""
    compaction_rounds = 0

    with tempfile.TemporaryDirectory(prefix=f"oimate-comp-eval-{case.name}-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        ws_dir = tmp_root / "ws"
        home_dir = tmp_root / ".oimate"
        ws_dir.mkdir()
        home_dir.mkdir()
        tmp_cfg = Config(oimate_home=home_dir, model=model)

        store = SessionStore.create(tmp_cfg.sessions_dir, lock=True, lock_owner="compaction-eval")
        try:
            loop = AgentLoop(
                provider=tracked_for_compact,
                store=store,
                registry=ToolRegistry(),
                gatekeeper=Gatekeeper(),
                workspace=ws_dir,
                config=tmp_cfg,
            )

            for stage in case.stages:
                _append_resequenced_events(store, stage.events)
                outcome = await loop.compact(manual=stage.manual)
                tokens_before_peak = max(tokens_before_peak, outcome.tokens_before)

                if outcome.status != "compacted":
                    return CompactionCaseResult(
                        case_name=case.name,
                        run_index=run_index,
                        description=case.description,
                        compaction_rounds=compaction_rounds,
                        tokens_before=outcome.tokens_before,
                        tokens_after=outcome.tokens_after,
                        compression_ratio=0.0,
                        compacted_ok=False,
                        compaction_error=outcome.reason or f"compaction status={outcome.status}",
                        summary_text=last_summary,
                        probe_results=(),
                        compaction_usage=tracked_for_compact.usage,
                        probe_usage=probe_usage,
                        duration_s=time.monotonic() - t0,
                    )

                tokens_after_final = outcome.tokens_after
                last_comp = next(
                    (ev for ev in reversed(store.events) if isinstance(ev, CompactionEvent)),
                    None,
                )
                last_summary = last_comp.summary if last_comp is not None else ""
                compaction_rounds += 1

            final_projected = project_messages(store.events)
        finally:
            store.close()

    # 压缩比例按单轮峰值窗口（tokens_before_peak -> tokens_after_final）衡量
    ratio = (
        max(0.0, (tokens_before_peak - tokens_after_final) / tokens_before_peak)
        if tokens_before_peak > 0
        else 0.0
    )
    if case.verify_projected is not None:
        ok_struct, struct_reason = case.verify_projected(final_projected)
        if not ok_struct:
            return CompactionCaseResult(
                case_name=case.name,
                run_index=run_index,
                description=case.description,
                compaction_rounds=compaction_rounds,
                tokens_before=tokens_before_peak,
                tokens_after=tokens_after_final,
                compression_ratio=ratio,
                compacted_ok=False,
                compaction_error=f"projection invariant failed: {struct_reason}",
                summary_text=last_summary,
                probe_results=(),
                compaction_usage=tracked_for_compact.usage,
                probe_usage=probe_usage,
                duration_s=time.monotonic() - t0,
            )

    probe_results: list[CompactionProbeResult] = []
    for probe in case.probes:
        probe_messages = [
            *final_projected,
            Message(
                role="user",
                content=(
                    "请仅根据上述历史摘要与待办清单简洁准确回答以下问题，不要编造未出现的信息：\n"
                    f"{probe.question}"
                ),
            ),
        ]
        try:
            p_resp = await _collect_stream_response(provider, probe_messages)
            probe_usage = probe_usage + p_resp.usage
            answer = p_resp.content.strip()
            passed, reason = _grade_probe(probe, answer)
            preview = " ".join(answer.split())[:120]
            probe_results.append(
                CompactionProbeResult(
                    probe_id=probe.probe_id,
                    category=probe.category,
                    question=probe.question,
                    passed=passed,
                    reason=reason,
                    answer_preview=preview,
                    usage=p_resp.usage,
                )
            )
        except Exception as exc:
            probe_results.append(
                CompactionProbeResult(
                    probe_id=probe.probe_id,
                    category=probe.category,
                    question=probe.question,
                    passed=False,
                    reason=f"probe error: {exc}",
                    answer_preview="",
                    usage=TokenUsage(),
                )
            )

    return CompactionCaseResult(
        case_name=case.name,
        run_index=run_index,
        description=case.description,
        compaction_rounds=compaction_rounds,
        tokens_before=tokens_before_peak,
        tokens_after=tokens_after_final,
        compression_ratio=ratio,
        compacted_ok=True,
        compaction_error=None,
        summary_text=last_summary,
        probe_results=tuple(probe_results),
        compaction_usage=tracked_for_compact.usage,
        probe_usage=probe_usage,
        duration_s=time.monotonic() - t0,
    )


async def run_compaction_eval_suite(
    *,
    cases: list[CompactionCase],
    runs: int,
    model: str,
    provider_factory: Callable[[], ModelAdapter],
    pricing: ModelPricing | None = None,
    on_case_complete: Callable[[int, int, CompactionCaseResult], None] | None = None,
) -> CompactionEvalReport:
    """运行上下文压缩召回评测套件并汇总各维度召回率、压缩率与成本"""
    total_planned = len(cases) * runs
    completed = 0
    results: list[CompactionCaseResult] = []
    compaction_usage = TokenUsage()
    probe_usage = TokenUsage()

    for case in cases:
        for run_idx in range(1, runs + 1):
            res = await _run_single_compaction_case(
                case=case,
                run_index=run_idx,
                model=model,
                provider_factory=provider_factory,
            )
            completed += 1
            results.append(res)
            compaction_usage = compaction_usage + res.compaction_usage
            probe_usage = probe_usage + res.probe_usage
            if on_case_complete is not None:
                on_case_complete(completed, total_planned, res)

    total_usage = compaction_usage + probe_usage
    return CompactionEvalReport(
        model=model,
        runs_per_case=runs,
        pricing=pricing,
        case_results=tuple(results),
        compaction_usage=compaction_usage,
        probe_usage=probe_usage,
        total_cost_usd=estimate_cost_usd(total_usage, pricing),
    )


async def replay_session_compaction(
    *,
    sessions_dir: Path,
    session_id: str,
    config: Config,
    provider: ModelAdapter,
    pricing: ModelPricing | None = None,
) -> SessionCompactionReplayResult:
    """对真实历史会话执行纯只读模拟压缩：拷贝事件至临时库并走生产 AgentLoop.compact()"""
    t0 = time.monotonic()
    orig_store = SessionStore.open(sessions_dir, session_id, lock=False)
    try:
        original_events = list(orig_store.events)
    finally:
        orig_store.close()

    tracked = _UsageTrackingAdapter(provider)
    start_ws = next(
        (Path(ev.workspace) for ev in original_events if isinstance(ev, SessionStartEvent)),
        Path.cwd(),
    )

    with tempfile.TemporaryDirectory(prefix="oimate-comp-replay-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        tmp_sessions = tmp_root / "sessions"
        # 复用真实 oimate_home 的规则/记忆/技能快照读取（只读），会话库完全落在临时目录
        tmp_store = SessionStore.create(tmp_sessions, lock=True, lock_owner="compaction-replay")
        try:
            _append_resequenced_events(tmp_store, tuple(original_events))
            plan = split_events_for_compaction(tmp_store.events, keep_last_turn=False)
            replay_ws = start_ws if start_ws.is_dir() else tmp_root
            loop = AgentLoop(
                provider=tracked,
                store=tmp_store,
                registry=ToolRegistry(),
                gatekeeper=Gatekeeper(),
                workspace=replay_ws,
                config=config,
            )
            outcome = await loop.compact(manual=True)
            last_comp = next(
                (ev for ev in reversed(tmp_store.events) if isinstance(ev, CompactionEvent)),
                None,
            )
            compacted_turns = plan.compacted_turns if plan is not None else 0
            active_todos_count = (
                len(
                    extract_unfinished_todos(
                        tmp_store.events,
                        through_sequence=last_comp.compacted_through_sequence,
                    )
                )
                if last_comp is not None
                else 0
            )
        finally:
            tmp_store.close()

    if outcome.status != "compacted":
        return SessionCompactionReplayResult(
            session_id=session_id,
            model=config.model,
            total_events=len(original_events),
            compacted_turns=0,
            tokens_before=outcome.tokens_before,
            tokens_after=outcome.tokens_after,
            compression_ratio=0.0,
            summary_text="",
            active_todos_count=0,
            usage=tracked.usage,
            cost_usd=estimate_cost_usd(tracked.usage, pricing),
            duration_s=time.monotonic() - t0,
            error=outcome.reason or f"compaction status={outcome.status}",
        )

    ratio = (
        max(0.0, (outcome.tokens_before - outcome.tokens_after) / outcome.tokens_before)
        if outcome.tokens_before > 0
        else 0.0
    )
    return SessionCompactionReplayResult(
        session_id=session_id,
        model=config.model,
        total_events=len(original_events),
        compacted_turns=compacted_turns,
        tokens_before=outcome.tokens_before,
        tokens_after=outcome.tokens_after,
        compression_ratio=ratio,
        summary_text=last_comp.summary if last_comp is not None else "",
        active_todos_count=active_todos_count,
        usage=tracked.usage,
        cost_usd=estimate_cost_usd(tracked.usage, pricing),
        duration_s=time.monotonic() - t0,
        error=None,
    )

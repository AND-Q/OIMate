"""L3 评测数据模型、参考定价、JSON 导出与双臂 A/B 差异对比"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from oimate.providers.base import TokenUsage


@dataclass(frozen=True)
class ModelPricing:
    """每百万 Token 的参考单价（美元），区分未命中输入、缓存读取、缓存写入与输出"""

    input_per_m: float
    cache_read_per_m: float
    output_per_m: float
    cache_write_per_m: float | None = None


# 模型参考单价（USD / 1M tokens），未知模型默认返回 None（报告中显示 N/A）
DEFAULT_MODEL_PRICING: dict[str, ModelPricing] = {
    # DeepSeek-V4.1-Flash 官方标准时段（Peak）单价，非高峰时段为 5 折（0.15 / 0.003 / 0.60）
    "deepseek-v4.1-flash-1017": ModelPricing(
        input_per_m=0.30, cache_read_per_m=0.006, output_per_m=1.20
    ),
}


def resolve_pricing(
    model: str,
    *,
    input_price: float | None = None,
    cache_read_price: float | None = None,
    output_price: float | None = None,
) -> ModelPricing | None:
    """根据模型名查参考单价，并允许通过 CLI 参数覆盖；未知且未提供单价时返回 None"""
    lowered = model.strip().lower()
    base = DEFAULT_MODEL_PRICING.get(lowered)
    if base is None:
        for key, candidate in DEFAULT_MODEL_PRICING.items():
            if lowered.startswith(key):
                base = candidate
                break

    if base is not None:
        return ModelPricing(
            input_per_m=base.input_per_m if input_price is None else input_price,
            cache_read_per_m=(
                base.cache_read_per_m if cache_read_price is None else cache_read_price
            ),
            output_per_m=base.output_per_m if output_price is None else output_price,
            cache_write_per_m=base.cache_write_per_m,
        )

    if input_price is not None and output_price is not None:
        return ModelPricing(
            input_per_m=input_price,
            cache_read_per_m=input_price if cache_read_price is None else cache_read_price,
            output_per_m=output_price,
        )
    return None


def estimate_cost_usd(usage: TokenUsage, pricing: ModelPricing | None) -> float | None:
    """按 4 类互斥 Token 分桶估算美元费用，无单价信息时返回 None"""
    if pricing is None:
        return None
    write_rate = (
        pricing.cache_write_per_m if pricing.cache_write_per_m is not None else pricing.input_per_m
    )
    return (
        usage.uncached_input_tokens * pricing.input_per_m
        + usage.cache_read_tokens * pricing.cache_read_per_m
        + usage.cache_write_tokens * write_rate
        + usage.output_tokens * pricing.output_per_m
    ) / 1_000_000.0


def usage_to_dict(usage: TokenUsage) -> dict[str, Any]:
    """将 TokenUsage 序列化为结构化字典（含汇总 prompt_tokens 与 cache_hit_rate）"""
    return {
        "uncached_input_tokens": usage.uncached_input_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "output_tokens": usage.output_tokens,
        "prompt_tokens": usage.prompt_tokens,
        "cache_hit_rate": round(usage.cache_hit_rate, 6),
    }


@dataclass(frozen=True)
class EvalRunResult:
    """单个端到端评测任务单次运行的结果"""

    task_name: str
    run_index: int
    passed: bool
    reason: str
    steps: int
    duration_s: float
    usage: TokenUsage
    artifact_dir: str | None = None
    tool_errors: int = 0


@dataclass(frozen=True)
class EvalTaskSummary:
    """单个端到端任务多次运行的聚合统计"""

    task_name: str
    runs: tuple[EvalRunResult, ...]
    passed_count: int
    total_count: int
    avg_steps: float
    usage: TokenUsage
    cost_usd: float | None
    failure_notes: tuple[str, ...]

    @property
    def total_tool_errors(self) -> int:
        return sum(r.tool_errors for r in self.runs)


@dataclass(frozen=True)
class EvalSuiteReport:
    """端到端 Agent 评测整套汇总报告"""

    model: str
    runs_per_task: int
    pricing: ModelPricing | None
    task_summaries: tuple[EvalTaskSummary, ...]
    total_usage: TokenUsage
    total_cost_usd: float | None
    total_passed: int
    total_runs: int

    @property
    def all_passed(self) -> bool:
        return self.total_runs > 0 and self.total_passed == self.total_runs

    @property
    def avg_steps(self) -> float:
        total_steps = sum(r.steps for s in self.task_summaries for r in s.runs)
        return (total_steps / self.total_runs) if self.total_runs > 0 else 0.0

    @property
    def total_tool_errors(self) -> int:
        return sum(s.total_tool_errors for s in self.task_summaries)


@dataclass(frozen=True)
class CompactionProbeResult:
    """单条上下文压缩召回探针的确定性判分结果"""

    probe_id: str
    category: str
    question: str
    passed: bool
    reason: str
    answer_preview: str
    usage: TokenUsage


@dataclass(frozen=True)
class CompactionCaseResult:
    """单个压缩场景单次运行的压缩率与探针召回汇总"""

    case_name: str
    run_index: int
    description: str
    compaction_rounds: int
    tokens_before: int
    tokens_after: int
    compression_ratio: float
    compacted_ok: bool
    compaction_error: str | None
    summary_text: str
    probe_results: tuple[CompactionProbeResult, ...]
    compaction_usage: TokenUsage
    probe_usage: TokenUsage
    duration_s: float

    @property
    def probes_passed(self) -> int:
        return sum(1 for p in self.probe_results if p.passed)

    @property
    def probes_total(self) -> int:
        return len(self.probe_results)

    @property
    def recall_rate(self) -> float:
        return (self.probes_passed / self.probes_total) if self.probes_total > 0 else 0.0

    @property
    def passed(self) -> bool:
        return (
            self.compacted_ok
            and self.probes_total > 0
            and self.probes_passed == self.probes_total
        )

    @property
    def total_usage(self) -> TokenUsage:
        return self.compaction_usage + self.probe_usage


@dataclass(frozen=True)
class CompactionEvalReport:
    """上下文压缩召回评测整套汇总报告"""

    model: str
    runs_per_case: int
    pricing: ModelPricing | None
    case_results: tuple[CompactionCaseResult, ...]
    compaction_usage: TokenUsage
    probe_usage: TokenUsage
    total_cost_usd: float | None

    @property
    def total_probes_passed(self) -> int:
        return sum(c.probes_passed for c in self.case_results)

    @property
    def total_probes(self) -> int:
        return sum(c.probes_total for c in self.case_results)

    @property
    def overall_recall(self) -> float:
        return (self.total_probes_passed / self.total_probes) if self.total_probes > 0 else 0.0

    @property
    def avg_compression_ratio(self) -> float:
        valid = [c.compression_ratio for c in self.case_results if c.compacted_ok]
        return (sum(valid) / len(valid)) if valid else 0.0

    @property
    def total_usage(self) -> TokenUsage:
        return self.compaction_usage + self.probe_usage

    @property
    def all_passed(self) -> bool:
        return bool(self.case_results) and all(c.passed for c in self.case_results)

    def category_recall(self) -> dict[str, tuple[int, int]]:
        """按探针类别汇总 (passed, total)"""
        stats: dict[str, list[int]] = {}
        for case in self.case_results:
            for probe in case.probe_results:
                bucket = stats.setdefault(probe.category, [0, 0])
                bucket[1] += 1
                if probe.passed:
                    bucket[0] += 1
        return {cat: (vals[0], vals[1]) for cat, vals in sorted(stats.items())}


@dataclass(frozen=True)
class SessionCompactionReplayResult:
    """对真实历史会话执行只读模拟压缩的结果"""

    session_id: str
    model: str
    total_events: int
    compacted_turns: int
    tokens_before: int
    tokens_after: int
    compression_ratio: float
    summary_text: str
    active_todos_count: int
    usage: TokenUsage
    cost_usd: float | None
    duration_s: float
    error: str | None = None


def agent_report_to_dict(report: EvalSuiteReport) -> dict[str, Any]:
    """将端到端评测报告转为可落盘 JSON 字典"""
    return {
        "kind": "agent_eval",
        "generated_at": datetime.now(UTC).isoformat(),
        "model": report.model,
        "runs_per_task": report.runs_per_task,
        "total_passed": report.total_passed,
        "total_runs": report.total_runs,
        "pass_rate": round(
            (report.total_passed / report.total_runs) if report.total_runs > 0 else 0.0, 6
        ),
        "avg_steps": round(report.avg_steps, 4),
        "total_tool_errors": report.total_tool_errors,
        "total_usage": usage_to_dict(report.total_usage),
        "total_cost_usd": (
            round(report.total_cost_usd, 6) if report.total_cost_usd is not None else None
        ),
        "tasks": [
            {
                "task_name": s.task_name,
                "passed_count": s.passed_count,
                "total_count": s.total_count,
                "pass_rate": round(
                    (s.passed_count / s.total_count) if s.total_count > 0 else 0.0, 6
                ),
                "avg_steps": round(s.avg_steps, 4),
                "tool_errors": s.total_tool_errors,
                "usage": usage_to_dict(s.usage),
                "cost_usd": round(s.cost_usd, 6) if s.cost_usd is not None else None,
                "failure_notes": list(s.failure_notes),
                "runs": [
                    {
                        "run_index": r.run_index,
                        "passed": r.passed,
                        "reason": r.reason,
                        "steps": r.steps,
                        "tool_errors": r.tool_errors,
                        "duration_s": round(r.duration_s, 4),
                        "usage": usage_to_dict(r.usage),
                        "artifact_dir": r.artifact_dir,
                    }
                    for r in s.runs
                ],
            }
            for s in report.task_summaries
        ],
    }


def compaction_report_to_dict(report: CompactionEvalReport) -> dict[str, Any]:
    """将上下文压缩召回评测报告转为可落盘 JSON 字典"""
    return {
        "kind": "compaction_eval",
        "generated_at": datetime.now(UTC).isoformat(),
        "model": report.model,
        "runs_per_case": report.runs_per_case,
        "total_probes_passed": report.total_probes_passed,
        "total_probes": report.total_probes,
        "overall_recall": round(report.overall_recall, 6),
        "avg_compression_ratio": round(report.avg_compression_ratio, 6),
        "category_recall": {
            cat: {
                "passed": passed,
                "total": total,
                "rate": round((passed / total) if total > 0 else 0.0, 6),
            }
            for cat, (passed, total) in report.category_recall().items()
        },
        "compaction_usage": usage_to_dict(report.compaction_usage),
        "probe_usage": usage_to_dict(report.probe_usage),
        "total_usage": usage_to_dict(report.total_usage),
        "total_cost_usd": (
            round(report.total_cost_usd, 6) if report.total_cost_usd is not None else None
        ),
        "cases": [
            {
                "case_name": c.case_name,
                "run_index": c.run_index,
                "description": c.description,
                "compaction_rounds": c.compaction_rounds,
                "tokens_before": c.tokens_before,
                "tokens_after": c.tokens_after,
                "compression_ratio": round(c.compression_ratio, 6),
                "compacted_ok": c.compacted_ok,
                "compaction_error": c.compaction_error,
                "probes_passed": c.probes_passed,
                "probes_total": c.probes_total,
                "recall_rate": round(c.recall_rate, 6),
                "duration_s": round(c.duration_s, 4),
                "compaction_usage": usage_to_dict(c.compaction_usage),
                "probe_usage": usage_to_dict(c.probe_usage),
                "probes": [
                    {
                        "probe_id": p.probe_id,
                        "category": p.category,
                        "passed": p.passed,
                        "reason": p.reason,
                        "answer_preview": p.answer_preview,
                    }
                    for p in c.probe_results
                ],
            }
            for c in report.case_results
        ],
    }


def write_eval_json(path: Path, payload: dict[str, Any]) -> Path:
    """将评测报告字典通过同目录临时文件 + os.replace 原子写入目标 JSON 文件"""
    out = path.expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=out.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, out)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return out


@dataclass(frozen=True)
class EvalComparisonRow:
    """A/B 对比表中的单行指标差异"""

    name: str
    base_metric: str
    cand_metric: str
    delta_text: str
    status: str  # "improved" | "regressed" | "same"


@dataclass(frozen=True)
class EvalComparisonSummary:
    """两份评测 JSON 的结构化 A/B 对比结果"""

    kind: str
    base_label: str
    cand_label: str
    headline_rows: tuple[EvalComparisonRow, ...]
    detail_rows: tuple[EvalComparisonRow, ...]


def _fmt_pct_delta(base: float, cand: float) -> tuple[str, str]:
    diff = (cand - base) * 100.0
    if abs(diff) < 1e-6:
        return "0.0pp", "same"
    sign = "+" if diff > 0 else ""
    return f"{sign}{diff:.1f}pp", ("improved" if diff > 0 else "regressed")


def _fmt_lower_better_delta(base: float, cand: float, unit: str = "") -> tuple[str, str]:
    diff = cand - base
    if abs(diff) < 1e-6:
        return f"0{unit}", "same"
    sign = "+" if diff > 0 else ""
    return f"{sign}{diff:.2f}{unit}", ("improved" if diff < 0 else "regressed")


def _fmt_int_lower_better(base: int, cand: int) -> tuple[str, str]:
    diff = cand - base
    if diff == 0:
        return "0", "same"
    sign = "+" if diff > 0 else ""
    return f"{sign}{diff:,}", ("improved" if diff < 0 else "regressed")


def _fmt_cost_delta(base: float | None, cand: float | None) -> tuple[str, str, str, str] | None:
    if base is None or cand is None:
        return None
    diff = cand - base
    if abs(diff) < 1e-9:
        delta, status = "$0.0000", "same"
    else:
        sign = "+" if diff > 0 else "-"
        delta = f"{sign}${abs(diff):.4f}"
        status = "improved" if diff < 0 else "regressed"
    return f"${base:.4f}", f"${cand:.4f}", delta, status


def compare_eval_json(
    base_data: dict[str, Any],
    cand_data: dict[str, Any],
    *,
    base_label: str = "baseline",
    cand_label: str = "candidate",
) -> EvalComparisonSummary:
    """对比两份同类型的评测 JSON 报告（agent / compaction / combined / retrieval）"""
    base_kind = str(base_data.get("kind", ""))
    cand_kind = str(cand_data.get("kind", ""))
    if not base_kind or base_kind != cand_kind:
        raise ValueError(
            f"Cannot compare reports of different kinds: base={base_kind!r}, cand={cand_kind!r}"
        )

    if base_kind == "combined_eval":
        agent_cmp = compare_eval_json(
            base_data["agent"],
            cand_data["agent"],
            base_label=base_label,
            cand_label=cand_label,
        )
        comp_cmp = compare_eval_json(
            base_data["compaction"],
            cand_data["compaction"],
            base_label=base_label,
            cand_label=cand_label,
        )
        headline = [
            EvalComparisonRow(
                f"[agent] {r.name}", r.base_metric, r.cand_metric, r.delta_text, r.status
            )
            for r in agent_cmp.headline_rows
        ] + [
            EvalComparisonRow(
                f"[compaction] {r.name}", r.base_metric, r.cand_metric, r.delta_text, r.status
            )
            for r in comp_cmp.headline_rows
        ]
        details = [
            EvalComparisonRow(
                f"[agent] {r.name}", r.base_metric, r.cand_metric, r.delta_text, r.status
            )
            for r in agent_cmp.detail_rows
        ] + [
            EvalComparisonRow(
                f"[compaction] {r.name}", r.base_metric, r.cand_metric, r.delta_text, r.status
            )
            for r in comp_cmp.detail_rows
        ]
        return EvalComparisonSummary(
            kind=base_kind,
            base_label=base_label,
            cand_label=cand_label,
            headline_rows=tuple(headline),
            detail_rows=tuple(details),
        )

    if base_kind == "agent_eval":
        b_rate = float(base_data.get("pass_rate", 0.0))
        c_rate = float(cand_data.get("pass_rate", 0.0))
        d_rate, s_rate = _fmt_pct_delta(b_rate, c_rate)

        b_steps = float(base_data.get("avg_steps", 0.0))
        c_steps = float(cand_data.get("avg_steps", 0.0))
        d_steps, s_steps = _fmt_lower_better_delta(b_steps, c_steps)

        b_usage = base_data.get("total_usage") or {}
        c_usage = cand_data.get("total_usage") or {}
        b_hit = float(b_usage.get("cache_hit_rate", 0.0))
        c_hit = float(c_usage.get("cache_hit_rate", 0.0))
        d_hit, s_hit = _fmt_pct_delta(b_hit, c_hit)

        b_err = int(base_data.get("total_tool_errors", 0))
        c_err = int(cand_data.get("total_tool_errors", 0))
        d_err, s_err = _fmt_int_lower_better(b_err, c_err)

        b_ptok = int(b_usage.get("prompt_tokens", 0))
        c_ptok = int(c_usage.get("prompt_tokens", 0))
        d_ptok, s_ptok = _fmt_int_lower_better(b_ptok, c_ptok)

        b_pass = f"{base_data.get('total_passed', 0)}/{base_data.get('total_runs', 0)}"
        c_pass = f"{cand_data.get('total_passed', 0)}/{cand_data.get('total_runs', 0)}"
        headline = [
            EvalComparisonRow(
                "Pass rate",
                f"{b_pass} ({b_rate * 100:.1f}%)",
                f"{c_pass} ({c_rate * 100:.1f}%)",
                d_rate,
                s_rate,
            ),
            EvalComparisonRow("Avg steps", f"{b_steps:.2f}", f"{c_steps:.2f}", d_steps, s_steps),
            EvalComparisonRow("Tool errors", str(b_err), str(c_err), d_err, s_err),
            EvalComparisonRow(
                "Prefix cache hit",
                f"{b_hit * 100:.1f}%",
                f"{c_hit * 100:.1f}%",
                d_hit,
                s_hit,
            ),
            EvalComparisonRow("Prompt tokens", f"{b_ptok:,}", f"{c_ptok:,}", d_ptok, s_ptok),
        ]
        cost_row = _fmt_cost_delta(base_data.get("total_cost_usd"), cand_data.get("total_cost_usd"))
        if cost_row is not None:
            headline.append(EvalComparisonRow("Est. cost", *cost_row))

        base_tasks = {t["task_name"]: t for t in base_data.get("tasks", [])}
        cand_tasks = {t["task_name"]: t for t in cand_data.get("tasks", [])}
        details: list[EvalComparisonRow] = []
        for name in sorted(set(base_tasks) | set(cand_tasks)):
            bt = base_tasks.get(name)
            ct = cand_tasks.get(name)
            if bt is None:
                details.append(
                    EvalComparisonRow(
                        name,
                        "-",
                        f"{ct['passed_count']}/{ct['total_count']} ({ct['avg_steps']:.1f} steps)",
                        "new",
                        "same",
                    )
                )
            elif ct is None:
                details.append(
                    EvalComparisonRow(
                        name,
                        f"{bt['passed_count']}/{bt['total_count']} ({bt['avg_steps']:.1f} steps)",
                        "-",
                        "removed",
                        "same",
                    )
                )
            else:
                br = float(bt.get("pass_rate", 0.0))
                cr = float(ct.get("pass_rate", 0.0))
                dr, sr = _fmt_pct_delta(br, cr)
                if sr == "same":
                    ds, ss = _fmt_lower_better_delta(
                        float(bt.get("avg_steps", 0.0)), float(ct.get("avg_steps", 0.0)), " steps"
                    )
                    dr, sr = ds, ss
                details.append(
                    EvalComparisonRow(
                        name,
                        f"{bt['passed_count']}/{bt['total_count']} ({bt['avg_steps']:.1f} steps)",
                        f"{ct['passed_count']}/{ct['total_count']} ({ct['avg_steps']:.1f} steps)",
                        dr,
                        sr,
                    )
                )
        return EvalComparisonSummary(
            kind=base_kind,
            base_label=base_label,
            cand_label=cand_label,
            headline_rows=tuple(headline),
            detail_rows=tuple(details),
        )

    if base_kind == "compaction_eval":
        b_rec = float(base_data.get("overall_recall", 0.0))
        c_rec = float(cand_data.get("overall_recall", 0.0))
        d_rec, s_rec = _fmt_pct_delta(b_rec, c_rec)

        b_comp = float(base_data.get("avg_compression_ratio", 0.0))
        c_comp = float(cand_data.get("avg_compression_ratio", 0.0))
        d_comp, s_comp = _fmt_pct_delta(b_comp, c_comp)

        b_pr = f"{base_data.get('total_probes_passed', 0)}/{base_data.get('total_probes', 0)}"
        c_pr = f"{cand_data.get('total_probes_passed', 0)}/{cand_data.get('total_probes', 0)}"
        b_ptok = int((base_data.get("total_usage") or {}).get("prompt_tokens", 0))
        c_ptok = int((cand_data.get("total_usage") or {}).get("prompt_tokens", 0))
        d_ptok, s_ptok = _fmt_int_lower_better(b_ptok, c_ptok)
        headline = [
            EvalComparisonRow(
                "Probe recall",
                f"{b_pr} ({b_rec * 100:.1f}%)",
                f"{c_pr} ({c_rec * 100:.1f}%)",
                d_rec,
                s_rec,
            ),
            EvalComparisonRow(
                "Avg token freed",
                f"{b_comp * 100:.1f}%",
                f"{c_comp * 100:.1f}%",
                d_comp,
                s_comp,
            ),
            EvalComparisonRow("Prompt tokens", f"{b_ptok:,}", f"{c_ptok:,}", d_ptok, s_ptok),
        ]
        cost_row = _fmt_cost_delta(base_data.get("total_cost_usd"), cand_data.get("total_cost_usd"))
        if cost_row is not None:
            headline.append(EvalComparisonRow("Est. cost", *cost_row))

        b_cats = base_data.get("category_recall", {})
        c_cats = cand_data.get("category_recall", {})
        details = []
        for cat in sorted(set(b_cats) | set(c_cats)):
            bc = b_cats.get(cat)
            cc = c_cats.get(cat)
            if bc is None:
                details.append(
                    EvalComparisonRow(cat, "-", f"{cc['passed']}/{cc['total']}", "new", "same")
                )
            elif cc is None:
                details.append(
                    EvalComparisonRow(cat, f"{bc['passed']}/{bc['total']}", "-", "removed", "same")
                )
            else:
                dr, sr = _fmt_pct_delta(float(bc["rate"]), float(cc["rate"]))
                details.append(
                    EvalComparisonRow(
                        cat,
                        f"{bc['passed']}/{bc['total']} ({bc['rate'] * 100:.1f}%)",
                        f"{cc['passed']}/{cc['total']} ({cc['rate'] * 100:.1f}%)",
                        dr,
                        sr,
                    )
                )
        return EvalComparisonSummary(
            kind=base_kind,
            base_label=base_label,
            cand_label=cand_label,
            headline_rows=tuple(headline),
            detail_rows=tuple(details),
        )

    if base_kind == "retrieval_eval":
        base_k = base_data.get("k")
        cand_k = cand_data.get("k")
        if base_k is not None and cand_k is not None and base_k != cand_k:
            raise ValueError(
                f"Cannot compare retrieval reports with different K cutoffs: "
                f"base k={base_k}, cand k={cand_k}"
            )
        b_modes = {m["mode"]: m for m in base_data.get("summaries", [])}
        c_modes = {m["mode"]: m for m in cand_data.get("summaries", [])}
        details = []
        for mode in sorted(set(b_modes) | set(c_modes)):
            bm = b_modes.get(mode)
            cm = c_modes.get(mode)
            if bm is None:
                details.append(
                    EvalComparisonRow(
                        mode,
                        "-",
                        f"R@K={cm['recall_at_k'] * 100:.1f}% MRR={cm['mrr']:.4f}",
                        "new",
                        "same",
                    )
                )
            elif cm is None:
                details.append(
                    EvalComparisonRow(
                        mode,
                        f"R@K={bm['recall_at_k'] * 100:.1f}% MRR={bm['mrr']:.4f}",
                        "-",
                        "removed",
                        "same",
                    )
                )
            else:
                dr, sr = _fmt_pct_delta(float(bm["recall_at_k"]), float(cm["recall_at_k"]))
                mrr_diff = float(cm["mrr"]) - float(bm["mrr"])
                mrr_text = f"MRR {'+' if mrr_diff > 0 else ''}{mrr_diff:.4f}"
                if sr == "same" and abs(mrr_diff) >= 1e-6:
                    sr = "improved" if mrr_diff > 0 else "regressed"
                bm_str = (
                    f"R@K={bm['recall_at_k'] * 100:.1f}% "
                    f"MRR={bm['mrr']:.4f} nDCG={bm['ndcg_at_k']:.4f}"
                )
                cm_str = (
                    f"R@K={cm['recall_at_k'] * 100:.1f}% "
                    f"MRR={cm['mrr']:.4f} nDCG={cm['ndcg_at_k']:.4f}"
                )
                details.append(
                    EvalComparisonRow(
                        mode,
                        bm_str,
                        cm_str,
                        f"{dr}, {mrr_text}",
                        sr,
                    )
                )
        return EvalComparisonSummary(
            kind=base_kind,
            base_label=base_label,
            cand_label=cand_label,
            headline_rows=(),
            detail_rows=tuple(details),
        )

    raise ValueError(f"Unsupported report kind for comparison: {base_kind!r}")


def compare_eval_files(base_path: Path, cand_path: Path) -> EvalComparisonSummary:
    """从两个 JSON 文件读取并对比评测结果"""
    base_data = json.loads(base_path.read_text(encoding="utf-8"))
    cand_data = json.loads(cand_path.read_text(encoding="utf-8"))
    return compare_eval_json(
        base_data,
        cand_data,
        base_label=base_path.name,
        cand_label=cand_path.name,
    )

"""L3 检索评测模块：纯文本笔记混合检索的指标计算、用例加载与多模式离线对比"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oimate.core.notes_index import MAX_SEARCH_LIMIT, NotesHybridIndex, RetrievalMode
from oimate.providers.embedding import EmbeddingAdapter
from oimate.providers.rerank import RerankAdapter


@dataclass(frozen=True)
class RetrievalEvalCase:
    """单条离线检索评测用例，包含查询词与期望命中的笔记文件标识"""

    query: str
    expected: tuple[str, ...]
    path_prefix: str | None = None


@dataclass(frozen=True)
class ModeEvalSummary:
    """单个检索模式在一组评测用例上的量化指标汇总"""

    mode: str
    cases: int
    k: int
    hit_rate: float
    recall_at_k: float
    mrr: float
    ndcg_at_k: float
    avg_latency_ms: float


def _match_expected_target(file_path: str, expected_pattern: str) -> bool:
    """判断命中的笔记路径是否匹配评测集中的期望目标（支持精确路径、文件名或相对后缀）"""
    norm_file = Path(file_path).as_posix().lower()
    norm_exp = expected_pattern.strip().replace("\\", "/").lstrip("./").lower()
    if not norm_exp:
        return False
    if norm_file == norm_exp:
        return True
    if norm_file.endswith("/" + norm_exp):
        return True
    return Path(file_path).name.lower() == norm_exp


def compute_recall_at_k(
    retrieved_paths: Sequence[str],
    expected_targets: Sequence[str],
    k: int,
) -> float:
    """计算单条查询的 Recall@K（命中的不同期望目标数 / 期望目标总数）"""
    if not expected_targets:
        return 0.0
    top = retrieved_paths[:k]
    matched = sum(
        1 for exp in expected_targets if any(_match_expected_target(fp, exp) for fp in top)
    )
    return matched / len(expected_targets)


def compute_mrr(
    retrieved_paths: Sequence[str],
    expected_targets: Sequence[str],
    k: int,
) -> float:
    """计算单条查询的倒数排名 MRR@K（首个命中期望目标的排名倒数）"""
    for rank, fp in enumerate(retrieved_paths[:k], start=1):
        if any(_match_expected_target(fp, exp) for exp in expected_targets):
            return 1.0 / rank
    return 0.0


def compute_ndcg_at_k(
    retrieved_paths: Sequence[str],
    expected_targets: Sequence[str],
    k: int,
) -> float:
    """计算单条查询的二元相关性 nDCG@K，同一期望目标只计一次收益"""
    if not expected_targets:
        return 0.0
    seen_expected: set[int] = set()
    dcg = 0.0
    for rank, fp in enumerate(retrieved_paths[:k], start=1):
        hit_idx = next(
            (
                i
                for i, exp in enumerate(expected_targets)
                if i not in seen_expected and _match_expected_target(fp, exp)
            ),
            None,
        )
        if hit_idx is not None:
            seen_expected.add(hit_idx)
            dcg += 1.0 / math.log2(rank + 1)

    ideal_hits = min(k, len(expected_targets))
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_hits + 1))
    return (dcg / idcg) if idcg > 0 else 0.0


def load_eval_cases(path: Path) -> list[RetrievalEvalCase]:
    """从 JSON 数组或 JSONL 文件加载离线检索评测集（每项含 query 与 expected 列表）"""
    raw_text = path.read_text(encoding="utf-8")
    stripped = raw_text.strip()
    if not stripped:
        raise ValueError("Evaluation file must not be empty.")
    if path.suffix.lower() == ".jsonl" or (not stripped.startswith("[")):
        data: Any = [
            json.loads(line)
            for line in stripped.splitlines()
            if line.strip()
        ]
    else:
        data = json.loads(stripped)
    if not isinstance(data, list) or not data:
        raise ValueError("Evaluation file must be a non-empty JSON array of cases.")
    cases: list[RetrievalEvalCase] = []
    for idx, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Evaluation case #{idx} must be a JSON object.")
        query = item.get("query")
        expected = item.get("expected")
        if not isinstance(query, str) or not query.strip():
            raise ValueError(f"Evaluation case #{idx} requires a non-empty string 'query'.")
        if not isinstance(expected, list) or not expected or not all(
            isinstance(x, str) and x.strip() for x in expected
        ):
            raise ValueError(
                f"Evaluation case #{idx} requires a non-empty string list 'expected'."
            )
        raw_prefix = item.get("path_prefix")
        if raw_prefix is not None and not isinstance(raw_prefix, str):
            raise ValueError(f"Evaluation case #{idx} 'path_prefix' must be a string.")
        prefix_clean = (
            raw_prefix.strip() if isinstance(raw_prefix, str) and raw_prefix.strip() else None
        )
        cases.append(
            RetrievalEvalCase(
                query=query.strip(),
                expected=tuple(x.strip() for x in expected),
                path_prefix=prefix_clean,
            )
        )
    return cases


async def evaluate_notes_index(
    index: NotesHybridIndex,
    cases: Sequence[RetrievalEvalCase],
    *,
    modes: Sequence[RetrievalMode],
    k: int = 5,
    embedder: EmbeddingAdapter | None = None,
    reranker: RerankAdapter | None = None,
) -> list[ModeEvalSummary]:
    """在同一索引上对比多种检索模式，计算 Hit@K、Recall@K、MRR、nDCG@K 与平均耗时"""
    if not cases:
        raise ValueError("Evaluation cases must not be empty.")
    clamped_k = max(1, min(k, MAX_SEARCH_LIMIT))

    # 评测前一次性同步完 FTS 与向量，避免首次同步耗时污染各模式平均延迟
    await asyncio.to_thread(index.sync_fts)
    needs_vec = any(m in ("vector", "hybrid", "hybrid+rerank", "auto") for m in modes)
    if embedder is not None and needs_vec:
        await index.sync_vectors(embedder, max_chunks=None)

    summaries: list[ModeEvalSummary] = []
    for mode in modes:
        hits_count = 0
        recall_sum = 0.0
        mrr_sum = 0.0
        ndcg_sum = 0.0
        elapsed_ms_total = 0.0

        for case in cases:
            t0 = time.monotonic()
            resp = await index.search(
                case.query,
                limit=clamped_k,
                path_prefix=case.path_prefix,
                mode=mode,
                embedder=embedder if mode != "fts" else None,
                reranker=reranker if mode in ("hybrid+rerank", "auto") else None,
                sync=False,
                allow_lazy_embed=False,
            )
            elapsed_ms_total += (time.monotonic() - t0) * 1000.0
            retrieved = [hit.file_path for hit in resp.hits]
            rec = compute_recall_at_k(retrieved, case.expected, clamped_k)
            mrr = compute_mrr(retrieved, case.expected, clamped_k)
            ndcg = compute_ndcg_at_k(retrieved, case.expected, clamped_k)
            if mrr > 0.0:
                hits_count += 1
            recall_sum += rec
            mrr_sum += mrr
            ndcg_sum += ndcg

        n = len(cases)
        summaries.append(
            ModeEvalSummary(
                mode=mode,
                cases=n,
                k=clamped_k,
                hit_rate=hits_count / n,
                recall_at_k=recall_sum / n,
                mrr=mrr_sum / n,
                ndcg_at_k=ndcg_sum / n,
                avg_latency_ms=elapsed_ms_total / n,
            )
        )
    return summaries

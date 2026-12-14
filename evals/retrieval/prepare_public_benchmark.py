#!/usr/bin/env python3
"""将公开检索与个人记忆基准转换为 `oimate index eval --notes-dir` 可用的 Markdown 与 JSON 数据集

支持两类公开基准（零第三方依赖，仅使用 Python 3.12 标准库）：
1. LongMemEval（longmemeval_s.json / longmemeval_m.json）：
   将多轮历史会话展开为 `notes/<session_id>.md`，提取非拒答题的证据会话列表
   `answer_session_ids` 作为 `expected` 生成 `cases.json`
2. BEIR / C-MTEB / Multi-CPR 标准目录（corpus.jsonl + queries.jsonl + qrels/*.tsv）：
   按固定随机种子抽样指定数量的评测查询与文档池（保证所有选中查询的正例文档均在池中，
   再补充随机干扰文档至 `--max-docs`），导出 `notes/<doc_id>.md` + `cases.json`
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import re
import shutil
import sys
import urllib.request
from pathlib import Path
from typing import Any

# HuggingFace 官方 LongMemEval-s 清理版直链（仅在用户显式传 --download 时请求）
LONGMEMEVAL_S_URL = (
    "https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/"
    "longmemeval_s_cleaned.json"
)

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_filename(raw_id: str) -> str:
    """将任意文档或会话 ID 清洗为安全文件名主体；发生截断或字符替换时附确定性短哈希防撞名覆盖"""
    raw = raw_id.strip()
    cleaned = _SAFE_NAME_RE.sub("_", raw).strip("._")
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    if not cleaned:
        return f"doc_{digest}"
    if cleaned != raw or len(cleaned) > 100:
        return f"{cleaned[:100]}_{digest}"
    return cleaned


def _render_longmemeval_session_md(
    session_id: str,
    session_date: str,
    turns: list[dict[str, Any]],
) -> str:
    """将一条 LongMemEval 会话历史渲染为带日期与角色小节的 Markdown 笔记"""
    lines = [
        f"# Session {session_id}",
        "",
        f"Date: {session_date or 'unknown'}",
        "",
    ]
    for idx, turn in enumerate(turns, start=1):
        role = str(turn.get("role", "user")).strip() or "user"
        content = str(turn.get("content", "")).strip()
        if not content:
            continue
        lines.append(f"## Turn {idx} ({role})")
        lines.append("")
        lines.append(content)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def convert_longmemeval(
    input_path: Path,
    output_dir: Path,
    *,
    max_queries: int = 50,
    seed: int = 42,
) -> dict[str, int]:
    """转换 LongMemEval JSON 文件为 notes/*.md 与 cases.json（自动跳过无答案拒答题）"""
    raw = json.loads(input_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("LongMemEval input must be a JSON array.")

    candidates: list[dict[str, Any]] = []
    skipped_abstention = 0
    for item in raw:
        if not isinstance(item, dict):
            continue
        qid = str(item.get("question_id", ""))
        answer_ids = item.get("answer_session_ids") or []
        if qid.endswith("_abs") or not answer_ids:
            skipped_abstention += 1
            continue
        if item.get("question"):
            candidates.append(item)

    rng = random.Random(seed)
    if max_queries > 0 and len(candidates) > max_queries:
        selected = rng.sample(candidates, max_queries)
    else:
        selected = candidates

    notes_dir = output_dir / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)

    written_sessions: dict[str, str] = {}
    cases: list[dict[str, Any]] = []

    for item in selected:
        question = str(item["question"]).strip()
        answer_ids = [str(x).strip() for x in item.get("answer_session_ids", []) if str(x).strip()]
        haystack_ids = [str(x).strip() for x in item.get("haystack_session_ids", [])]
        haystack_dates = item.get("haystack_dates") or []
        haystack_sessions = item.get("haystack_sessions") or []

        # 兼容部分变体将 sessions 嵌套在 `sessions: [{session_id, date, dialogue}]` 中
        if not haystack_sessions and isinstance(item.get("sessions"), list):
            for s in item["sessions"]:
                if not isinstance(s, dict):
                    continue
                sid = str(s.get("session_id", "")).strip()
                if not sid:
                    continue
                sdate = str(s.get("date", "")).strip()
                turns = s.get("dialogue") or s.get("messages") or []
                if sid not in written_sessions:
                    fname = f"{_safe_filename(sid)}.md"
                    (notes_dir / fname).write_text(
                        _render_longmemeval_session_md(sid, sdate, turns),
                        encoding="utf-8",
                    )
                    written_sessions[sid] = fname
        else:
            for idx, turns in enumerate(haystack_sessions):
                sid = haystack_ids[idx] if idx < len(haystack_ids) else f"session_{idx}"
                sdate = str(haystack_dates[idx]) if idx < len(haystack_dates) else ""
                if sid not in written_sessions and isinstance(turns, list):
                    fname = f"{_safe_filename(sid)}.md"
                    (notes_dir / fname).write_text(
                        _render_longmemeval_session_md(sid, sdate, turns),
                        encoding="utf-8",
                    )
                    written_sessions[sid] = fname

        expected_files = [
            written_sessions[sid] for sid in answer_ids if sid in written_sessions
        ]
        if not expected_files:
            continue
        cases.append(
            {
                "query": question,
                "expected": expected_files,
                "question_id": str(item.get("question_id", "")),
                "question_type": str(item.get("question_type", "")),
            }
        )

    cases_path = output_dir / "cases.json"
    cases_path.write_text(
        json.dumps(cases, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {
        "queries": len(cases),
        "notes": len(written_sessions),
        "skipped_abstention": skipped_abstention,
    }


def _iter_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            text = line.strip()
            if not text:
                continue
            obj = json.loads(text)
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def convert_beir_format(
    input_dir: Path,
    output_dir: Path,
    *,
    qrels_file: Path | None = None,
    max_queries: int = 100,
    max_docs: int = 1000,
    seed: int = 42,
) -> dict[str, int]:
    """转换 BEIR / C-MTEB / Multi-CPR 标准目录（corpus.jsonl + queries.jsonl + qrels.tsv）"""
    corpus_path = input_dir / "corpus.jsonl"
    queries_path = input_dir / "queries.jsonl"
    if not corpus_path.is_file() or not queries_path.is_file():
        raise FileNotFoundError(
            f"Expected corpus.jsonl and queries.jsonl under {input_dir}"
        )

    if qrels_file is None:
        for candidate in (
            input_dir / "qrels" / "test.tsv",
            input_dir / "qrels" / "dev.tsv",
            input_dir / "qrels.tsv",
        ):
            if candidate.is_file():
                qrels_file = candidate
                break
    if qrels_file is None or not qrels_file.is_file():
        raise FileNotFoundError(
            f"Could not locate qrels TSV under {input_dir}; pass --qrels explicitly."
        )

    # 读取正例相关性标注（score > 0）
    qrels: dict[str, list[str]] = {}
    with qrels_file.open("r", encoding="utf-8") as fh:
        reader = csv.reader(fh, delimiter="\t")
        for row in reader:
            if len(row) < 3:
                continue
            qid, doc_id, score_raw = row[0].strip(), row[1].strip(), row[2].strip()
            if qid.lower() in ("query-id", "query_id", "qid"):
                continue
            try:
                score = float(score_raw)
            except ValueError:
                continue
            if score > 0:
                qrels.setdefault(qid, []).append(doc_id)

    # 读取查询
    query_map: dict[str, str] = {}
    for row in _iter_jsonl(queries_path):
        qid = str(row.get("_id") or row.get("id") or "").strip()
        text = str(row.get("text") or row.get("query") or "").strip()
        if qid and text and qid in qrels:
            query_map[qid] = text

    # 读取文档库
    corpus_map: dict[str, tuple[str, str]] = {}
    for row in _iter_jsonl(corpus_path):
        doc_id = str(row.get("_id") or row.get("id") or "").strip()
        title = str(row.get("title") or "").strip()
        text = str(row.get("text") or row.get("contents") or "").strip()
        if doc_id and (title or text):
            corpus_map[doc_id] = (title, text)

    valid_qids = [
        qid
        for qid in query_map
        if any(doc_id in corpus_map for doc_id in qrels[qid])
    ]
    rng = random.Random(seed)
    if max_queries > 0 and len(valid_qids) > max_queries:
        selected_qids = rng.sample(valid_qids, max_queries)
    else:
        selected_qids = valid_qids

    # 必选文档：所有被选中查询的相关文档；再补充随机干扰文档至 max_docs
    selected_doc_ids: set[str] = set()
    for qid in selected_qids:
        for doc_id in qrels[qid]:
            if doc_id in corpus_map:
                selected_doc_ids.add(doc_id)

    remaining_pool = [doc_id for doc_id in corpus_map if doc_id not in selected_doc_ids]
    need_distractors = max(0, max_docs - len(selected_doc_ids))
    if need_distractors > 0 and remaining_pool:
        if len(remaining_pool) > need_distractors:
            selected_doc_ids.update(rng.sample(remaining_pool, need_distractors))
        else:
            selected_doc_ids.update(remaining_pool)

    notes_dir = output_dir / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)

    id_to_filename: dict[str, str] = {}
    for doc_id in sorted(selected_doc_ids):
        title, text = corpus_map[doc_id]
        fname = f"{_safe_filename(doc_id)}.md"
        heading = title or f"Document {doc_id}"
        content = f"# {heading}\n\n{text}\n"
        (notes_dir / fname).write_text(content, encoding="utf-8")
        id_to_filename[doc_id] = fname

    cases: list[dict[str, Any]] = []
    for qid in selected_qids:
        expected = [id_to_filename[d] for d in qrels[qid] if d in id_to_filename]
        if expected:
            cases.append({"query": query_map[qid], "expected": expected, "query_id": qid})

    cases_path = output_dir / "cases.json"
    cases_path.write_text(
        json.dumps(cases, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {"queries": len(cases), "notes": len(id_to_filename)}


def _download_file(url: str, dest: Path, *, timeout_s: float = 60.0) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {url} -> {dest} ...")
    with urllib.request.urlopen(url, timeout=timeout_s) as resp, dest.open("wb") as fh:
        shutil.copyfileobj(resp, fh)
    return dest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert public retrieval benchmarks into `oimate index eval` format."
    )
    sub = parser.add_subparsers(dest="benchmark", required=True)

    lm = sub.add_parser("longmemeval", help="Convert LongMemEval JSON into notes/ + cases.json.")
    lm.add_argument("--input", type=Path, default=None, help="Path to local longmemeval_*.json.")
    lm.add_argument(
        "--download",
        action="store_true",
        help="Download longmemeval_s_cleaned.json from HuggingFace into --out.",
    )
    lm.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output directory for notes/ & cases.json.",
    )
    lm.add_argument(
        "--max-queries",
        type=int,
        default=50,
        help="Max sampled queries (default: 50).",
    )
    lm.add_argument("--seed", type=int, default=42, help="Random seed (default: 42).")

    beir = sub.add_parser(
        "beir",
        help="Convert BEIR/C-MTEB/Multi-CPR dir (corpus.jsonl + queries.jsonl + qrels.tsv).",
    )
    beir.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Directory with corpus/queries/qrels.",
    )
    beir.add_argument("--qrels", type=Path, default=None, help="Optional explicit qrels TSV path.")
    beir.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output directory for notes/ & cases.json.",
    )
    beir.add_argument(
        "--max-queries",
        type=int,
        default=100,
        help="Max sampled queries (default: 100).",
    )
    beir.add_argument(
        "--max-docs",
        type=int,
        default=1000,
        help="Target corpus size (default: 1000).",
    )
    beir.add_argument("--seed", type=int, default=42, help="Random seed (default: 42).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.benchmark == "longmemeval":
        input_path: Path | None = args.input
        if input_path is None:
            if not args.download:
                print("Error: specify --input <file.json> or --download.", file=sys.stderr)
                return 2
            input_path = _download_file(
                LONGMEMEVAL_S_URL,
                args.out / "raw" / "longmemeval_s_cleaned.json",
            )
        stats = convert_longmemeval(
            input_path,
            args.out,
            max_queries=args.max_queries,
            seed=args.seed,
        )
        print(
            f"Prepared LongMemEval subset in {args.out}: "
            f"{stats['queries']} queries, {stats['notes']} notes "
            f"(skipped {stats['skipped_abstention']} abstention items)."
        )
        print(
            f"Run: uv run oimate index eval {args.out / 'cases.json'} "
            f"--notes-dir {args.out / 'notes'}"
        )
        return 0

    if args.benchmark == "beir":
        stats = convert_beir_format(
            args.input,
            args.out,
            qrels_file=args.qrels,
            max_queries=args.max_queries,
            max_docs=args.max_docs,
            seed=args.seed,
        )
        print(
            f"Prepared BEIR/C-MTEB subset in {args.out}: "
            f"{stats['queries']} queries, {stats['notes']} notes."
        )
        print(
            f"Run: uv run oimate index eval {args.out / 'cases.json'} "
            f"--notes-dir {args.out / 'notes'}"
        )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

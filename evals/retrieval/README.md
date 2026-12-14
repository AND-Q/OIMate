# 离线检索评测套件（`oimate index eval`）

本目录包含两类离线检索评测资产，均通过 `--notes-dir` 在隔离临时索引中运行，**绝不修改** `~/.oimate/index/notes_index.db`。

## 1. 仓库内置长 Markdown Golden Set（立即可复现）

- 笔记语料：`evals/retrieval/golden_notes/`（20 篇中英混合个人技术、项目、会议与生活 Markdown 笔记，包含多级标题、同名小节消歧与方案演进）
- 查询集：`evals/retrieval/golden_cases.json`（40 条查询，覆盖精确术语、口语改写、父标题消歧、`path_prefix` 过滤与多文档召回）

一键运行（纯 FTS5 或按你的 `~/.oimate/config.toml` 自动对比 `fts / vector / hybrid / hybrid+rerank`）：

```bash
uv run oimate index eval evals/retrieval/golden_cases.json \
  --notes-dir evals/retrieval/golden_notes \
  --k 5 \
  --json-out /tmp/oimate-retrieval-golden.json
```

仅测纯 FTS5（零 API Key、零网络请求）：

```bash
uv run oimate index eval evals/retrieval/golden_cases.json \
  --notes-dir evals/retrieval/golden_notes \
  --modes fts \
  --k 5
```

## 2. 公开基准转换脚本（按需下载抽样，大语料不进 Git）

### LongMemEval-s（个人多会话记忆检索）

> 注意：为适配 `oimate index eval` 单笔记库评测模型，转换脚本会将所抽样题目的历史会话合并进同一个 `notes/` 目录（50 题通常展开为千篇级笔记）。该配置适用于**本机横向对比 FTS5 / Vector / Hybrid / Rerank 相对增益**，干扰池规模大于原论文的逐题独立 40 会话检索，因此绝对数值不直接对标论文榜单。开启向量模式时建议先用 `--max-queries 20` 控制嵌入量。

```bash
python3 evals/retrieval/prepare_public_benchmark.py longmemeval \
  --download \
  --out /tmp/oimate-eval-longmemeval \
  --max-queries 50

uv run oimate index eval /tmp/oimate-eval-longmemeval/cases.json \
  --notes-dir /tmp/oimate-eval-longmemeval/notes \
  --k 5 \
  --json-out /tmp/oimate-eval-longmemeval/report.json
```

### BEIR / C-MTEB / Multi-CPR（标准 `corpus.jsonl` + `queries.jsonl` + `qrels.tsv` 目录）

```bash
python3 evals/retrieval/prepare_public_benchmark.py beir \
  --input /path/to/t2retrieval_or_scifact \
  --out /tmp/oimate-eval-cmteb \
  --max-queries 100 \
  --max-docs 1000

uv run oimate index eval /tmp/oimate-eval-cmteb/cases.json \
  --notes-dir /tmp/oimate-eval-cmteb/notes \
  --k 5 \
  --json-out /tmp/oimate-eval-cmteb/report.json
```

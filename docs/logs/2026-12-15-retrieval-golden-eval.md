# OIMate 服务器实测日志 — 离线检索 Golden Set 四路对比评测（2026-12-15）

- **主机**：`<HOST>`（新加坡节点，Ubuntu 24.04 LTS）
- **代码版本**：`8603ef6`（`feat: 支持显式 /reranks 精排端点以兼容阿里云百炼`）
- **测试数据集**：`evals/retrieval/golden_cases.json`（40 条中英混合查询）+ `evals/retrieval/golden_notes/`（20 篇个人长 Markdown 笔记）
- **评测隔离方式**：`uv run oimate index eval ... --notes-dir evals/retrieval/golden_notes --k 5 --json-out /tmp/eval-retrieval-qwen37-all.json`（一次性临时 SQLite 索引，零污染生产 `~/.oimate/index/notes_index.db`）
- **检索配置**：
  - Embedding：`qwen3.7-text-embedding`（阿里云 MaaS `/compatible-mode/v1/embeddings`，`batch_size = 10`）
  - Rerank：`qwen3.7-text-rerank`（阿里云 MaaS `/compatible-api/v1/reranks`）
  - 融合参数：`fts_weight = 0.5`、`vector_weight = 0.5`、`rrf_k = 10`
- **归档原始 JSON**：[2026-12-15-retrieval-golden-eval.json](2026-12-15-retrieval-golden-eval.json)（可直接作为 `--compare` 基线）
- **脱敏说明**：主机名、专属工作空间域名与 API Key 均已省略或占位

---

## 一、四路检索实测结果总览（40 cases，K=5）

| Mode | Hit@5 | Recall@5 | MRR@5 | nDCG@5 | Avg Latency | 相对 `fts` 召回增益 |
|---|---:|---:|---:|---:|---:|---:|
| **`fts`** | 87.5% | 87.5% | 0.8562 | 0.8608 | **1.0 ms** | 基线 |
| **`vector`** | **100.0%** | **100.0%** | **1.0000** | **1.0000** | 888.0 ms | **+12.5 pp** |
| **`hybrid`** | **100.0%** | **100.0%** | 0.9875 | 0.9908 | 848.3 ms | **+12.5 pp** |
| **`hybrid+rerank`** | **100.0%** | **100.0%** | **1.0000** | **1.0000** | 1899.1 ms | **+12.5 pp** |

---

## 二、逐项深度分析

### 1. 纯 FTS5 漏召回的 5 道题与排序退化的 1 道题（精确拆解）

对 40 条查询逐条核查 `fts` 召回结果，恰好完整解释了 `Hit@5 = 87.5%`（35/40）和 `MRR@5 = 0.85625`（`(34 × 1.0 + 1 × 0.25) / 40`）：

| 编号 | 查询文本 | 期望文档 | `fts` 表现 | 根因 |
|---|---|---|---|---|
| `#02` | `为什么工具列表要在会话启动时按字典序冻结` | `engineering/kv-prefix-cache.md` | 0 命中 | 纯连续中文长句，无空格与英文锚点，SQLite FTS5 `unicode61` 未做中文分词导致整句无法命中子词 |
| `#07` | `手机弱网点不了审批卡片按钮怎么快速确认` | `engineering/feishu-bot-gateway.md` | 0 命中 | 同上，口语化中文问法与正文表述存在词面差异 |
| `#26` | `容器镜像瘦身多阶段构建和清理构建缓存` | `engineering/docker-troubleshooting.md` | 0 命中 | 同上，无空格中文短语未切词 |
| `#31` | `应用日志本地保留几天对象存储冷备多久` | `meetings/q3-platform-retro.md` | 0 命中 | 同上 |
| `#40` | `在防注入与安全方面有哪些防御措施与审批底线` | `engineering/prompt-injection-defense.md` + `meetings/adr-004-approval-policy.md` | 0 命中 | 双文档跨主题语义召回 + 连续中文未切词 |
| `#12` | `不用 FAISS 怎么在 Python 里快速算向量余弦相似度` | `engineering/hybrid-retrieval-design.md` | **Rank 4**（MRR 仅 0.25） | 仅靠英文词 `Python` 触发 FTS5，被 `python-uv-tooling.md` 等 3 篇干扰文档压到第 4 位 |

**结论**：在引入 `qwen3.7-text-embedding` 后，上述 5 道纯中文语义问句和 1 道多词干扰题全部在 Top-1 精准召回，`Recall@5` 从 `87.5%` 跃升至 `100.0%`（**+12.5pp**），`MRR@5` 从 `0.8562` 提升至 `1.0000`（**+0.1438**）。

### 2. RRF 等权融合（`hybrid`）与精排（`hybrid+rerank`）的典型协同现象

- 在 `fts_weight = 0.5 / vector_weight = 0.5 / rrf_k = 10` 下，`hybrid` 的 `Recall@5` 保持 **100.0%**，但 `MRR@5` 为 `0.9875`（恰好 1 题排第 2：`(39 × 1.0 + 0.5) / 40 = 0.9875`）。
- 原因非常典型：当 FTS5 因单个高频英文词（如 `#12` 中的 `Python`）把一篇干扰文档排到第 1 时，等权 RRF 会在局部把干扰文档的融合分轻微顶到正确答案之前；而引入 **`qwen3.7-text-rerank`** 对候选集做交叉注意力重排后，立即把正确文档拉回第 1（`MRR@5: 0.9875 → 1.0000`，`nDCG@5: 0.9908 → 1.0000`）。

### 3. 延迟与工程权衡

- **`fts`（1.0 ms）**：全本地 SQLite，近零延迟，但对无空格纯中文自然语言问句存在明显召回盲区。
- **`vector` / `hybrid`（848–888 ms）**：本次为新加坡服务器跨境请求北京阿里云节点，单次查询约 0.85s，属于可接受的按需工具调用延迟。
- **`hybrid+rerank`（1899 ms）**：增加一次跨区 Rerank HTTP 往返约 +1.0s；对于对精度要求高、单轮只调 1–2 次的个人笔记检索完全可接受，若追求更低延迟可将日常 Embedding 切换为 `qwen3.7-text-embedding-flash` 或按需调小 `rerank.top_n`。

### 4. 小语料天花板与后续压测建议

- 20 篇 Golden 笔记上 `vector` 与 `hybrid+rerank` 均已达到 `100.0%` 上限，出现轻微天花板效应；
- 后续若需进一步拉开 `vector` vs `hybrid`（精确编号/报错码优势）与 `hybrid` vs `hybrid+rerank`（强干扰池精排优势）的真实梯度，可基于 `evals/retrieval/prepare_public_benchmark.py` 抽样 **LongMemEval-s**（千篇级多会话干扰池）复跑并与本次基线留档对照。

---

## 三、配套代码与运维改动记录

1. **阿里云精排端点适配（`8603ef6`）**：实测阿里云 MaaS 的 `qwen3.7-text-rerank` 暴露在 `/compatible-api/v1/reranks`（标准 `results: [{index, relevance_score}]` 协议，仅后缀为复数 `/reranks`），已在 `src/oimate/providers/embeddings.py` 的 `OpenAICompatRerankAdapter` 中兼容以 `/rerank` 或 `/reranks` 结尾的显式地址并补充单测。
2. **阿里云批量嵌入限制**：在云端 `~/.oimate/config.toml` 配置 `batch_size = 10` 以适配阿里云 `/compatible-mode/v1/embeddings` 单批上限。

---

## 四、原始评测 JSON 快照

```json
{
  "kind": "retrieval_eval",
  "dataset": "evals/retrieval/golden_cases.json",
  "k": 5,
  "cases": 40,
  "notes_dirs": [
    "evals/retrieval/golden_notes"
  ],
  "modes": [
    "fts",
    "vector",
    "hybrid",
    "hybrid+rerank"
  ],
  "retrieval_config": {
    "fts_weight": 0.5,
    "vector_weight": 0.5,
    "rrf_k": 10,
    "embedding_model": "qwen3.7-text-embedding",
    "rerank_model": "qwen3.7-text-rerank"
  },
  "summaries": [
    {
      "mode": "fts",
      "cases": 40,
      "k": 5,
      "hit_rate": 0.875,
      "recall_at_k": 0.875,
      "mrr": 0.85625,
      "ndcg_at_k": 0.8607669139518348,
      "avg_latency_ms": 1.0331374884117395
    },
    {
      "mode": "vector",
      "cases": 40,
      "k": 5,
      "hit_rate": 1.0,
      "recall_at_k": 1.0,
      "mrr": 1.0,
      "ndcg_at_k": 1.0,
      "avg_latency_ms": 888.0357351154089
    },
    {
      "mode": "hybrid",
      "cases": 40,
      "k": 5,
      "hit_rate": 1.0,
      "recall_at_k": 1.0,
      "mrr": 0.9875,
      "ndcg_at_k": 0.9907732438392864,
      "avg_latency_ms": 848.3485378674231
    },
    {
      "mode": "hybrid+rerank",
      "cases": 40,
      "k": 5,
      "hit_rate": 1.0,
      "recall_at_k": 1.0,
      "mrr": 1.0,
      "ndcg_at_k": 1.0,
      "avg_latency_ms": 1899.1366986592766
    }
  ]
}
```

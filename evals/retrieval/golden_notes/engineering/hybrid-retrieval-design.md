# 个人知识库混合检索设计（Hybrid Search）

最后更新：2026-10-22

## 三阶段检索漏斗

### 阶段一：双路召回

- 稀疏通道：SQLite FTS5 `unicode61`，中文先按 CJK 字符插入空格分词，多词查询先走 `AND`，零命中时自动降级为 `OR`。
- 稠密通道：通过 `/v1/embeddings`（默认 `BAAI/bge-m3`）计算 L2 归一化向量，以 `float32` BLOB 存库，利用 Python 3.12 C 级 `math.sumprod` 在内存做精确余弦计算。

### 阶段二：加权 RRF 粗融合

倒数排名融合公式为 `score = w_fts / (k + rank_fts) + w_vec / (k + rank_vec)`，默认 `rrf_k = 10`、`fts_weight = 0.5`、`vector_weight = 0.5`。RRF 不受 BM25 与余弦分数量纲差异影响。

### 阶段三：交叉编码器精排

取 Top-20 候选送入 `/v1/rerank`（如 `BAAI/bge-reranker-v2-m3`），按 `blend_weight = 0.6` 与粗排排名混合，显著提升多义词和长尾问句的 MRR 与 nDCG@5。

## 切块策略

Markdown 笔记按标题层级切块，每块约 900 字符、超长段落保留 150 字符重叠，并注入 `Title: 文件名 | Section: 标题` 面包屑前缀。

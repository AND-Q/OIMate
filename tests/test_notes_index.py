"""#28 纯文本笔记混合检索（notes_search）全面单元测试与集成测试"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest

from oimate.cli import _run_async, build_default_registry, parse_args
from oimate.config import Config, EmbeddingConfig, RerankConfig, RetrievalConfig, load_config
from oimate.core.notes_index import (
    NotesHybridIndex,
    NotesSearchTool,
    chunk_note_text,
)
from oimate.core.subagent import SUBAGENT_ALLOWED_TOOLS
from oimate.eval.retrieval import (
    compute_mrr,
    compute_ndcg_at_k,
    compute_recall_at_k,
    evaluate_notes_index,
    load_eval_cases,
)
from oimate.providers.embedding import (
    OpenAICompatEmbeddingAdapter,
    decode_vector,
    dot_product,
    encode_vector,
    normalize_vector,
)
from oimate.providers.rerank import (
    OpenAICompatRerankAdapter,
    RerankItem,
)
from oimate.tools.base import ToolContext


class FakeEmbeddingAdapter:
    """确定性关键词主题向量适配器，用于在零网络环境下稳定测试语义召回与 RRF 融合"""

    def __init__(
        self,
        *,
        model_key: str = "fake|embed-v1|4",
        fail_message: str | None = None,
    ) -> None:
        self._model_key = model_key
        self._fail_message = fail_message
        self.calls: list[list[str]] = []

    @property
    def model_key(self) -> str:
        return self._model_key

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self._fail_message is not None:
            raise RuntimeError(self._fail_message)
        batch = list(texts)
        self.calls.append(batch)
        vectors: list[list[float]] = []
        for text in batch:
            low = text.lower()
            # 4 维手工语义空间：[鉴权/登录, 缓存/性能, 定时/飞书, 通用基准]
            auth_keys = ("登录", "过期", "鉴权", "token", "刷新", "auth")
            v0 = 1.0 if any(k in low for k in auth_keys) else 0.0
            v1 = 1.0 if any(k in low for k in ("缓存", "cache", "prefix", "命中率")) else 0.0
            v2 = 1.0 if any(k in low for k in ("飞书", "定时", "cron", "feishu")) else 0.0
            v3 = 0.05
            vectors.append(normalize_vector([v0, v1, v2, v3]))
        return vectors


class FakeRerankAdapter:
    """确定性精排适配器，将包含指定偏好词的候选文档排至首位"""

    def __init__(
        self,
        *,
        preferred_substring: str = "",
        fail_message: str | None = None,
    ) -> None:
        self.preferred_substring = preferred_substring.lower()
        self.fail_message = fail_message
        self.calls: list[tuple[str, list[str]]] = []

    async def rerank(
        self,
        query: str,
        documents: Sequence[str],
        *,
        top_n: int | None = None,
    ) -> list[RerankItem]:
        if self.fail_message is not None:
            raise RuntimeError(self.fail_message)
        docs = list(documents)
        self.calls.append((query, docs))
        scored: list[RerankItem] = []
        for idx, doc in enumerate(docs):
            matched_pref = bool(
                self.preferred_substring and self.preferred_substring in doc.lower()
            )
            score = 0.99 if matched_pref else 0.2 - idx * 0.01
            scored.append(RerankItem(index=idx, score=score))
        scored.sort(key=lambda item: (-item.score, item.index))
        return scored[: len(docs) if top_n is None else top_n]


def _make_config(
    tmp_path: Path,
    *,
    note_dirs: Sequence[Path] = (),
    embedding_enabled: bool = False,
    rerank_enabled: bool = False,
    lazy_embed_limit: int = 64,
    min_vector_score: float = 0.25,
) -> Config:
    return Config(
        oimate_home=tmp_path / ".oimate",
        retrieval=RetrievalConfig(
            note_dirs=[str(p) for p in note_dirs],
            include_default_notes_dir=True,
            lazy_embed_limit=lazy_embed_limit,
            min_vector_score=min_vector_score,
            embedding=EmbeddingConfig(enabled=embedding_enabled),
            rerank=RerankConfig(enabled=rerank_enabled),
        ),
    )


def test_vector_math_and_blob_roundtrip() -> None:
    """验证 L2 归一化、float32 BLOB 编解码与 Python 3.12 sumprod 点积"""
    normed = normalize_vector([3.0, 4.0])
    assert normed == pytest.approx([0.6, 0.8], rel=1e-6)
    blob = encode_vector(normed)
    decoded = decode_vector(blob)
    assert len(decoded) == 2
    assert dot_product(decoded, decoded) == pytest.approx(1.0, rel=1e-5)

    with pytest.raises(ValueError):
        normalize_vector([])
    with pytest.raises(ValueError):
        normalize_vector([0.0, 0.0])
    with pytest.raises(ValueError):
        normalize_vector([float("nan"), 1.0])
    with pytest.raises(ValueError):
        dot_product([1.0], [1.0, 2.0])


async def test_openai_compat_embedding_and_rerank_adapters() -> None:
    """验证 L0 /v1/embeddings 与 /v1/rerank 协议适配、乱序 index 还原与错误透传"""
    captured_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/embeddings"):
            assert body["model"] == "bge-m3"
            assert body["dimensions"] == 2
            # 故意打乱返回顺序验证按 index 还原
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": 1, "embedding": [0.0, 5.0]},
                        {"index": 0, "embedding": [3.0, 4.0]},
                    ]
                },
            )
        if request.url.path.endswith("/rerank"):
            assert body["model"] == "bge-reranker"
            return httpx.Response(
                200,
                json={
                    "output": {
                        "results": [
                            {"index": 1, "relevance_score": 0.92},
                            {"index": 0, "relevance_score": 0.31},
                        ]
                    }
                },
            )
        return httpx.Response(500, text="boom")

    transport = httpx.MockTransport(handler)
    emb = OpenAICompatEmbeddingAdapter(
        base_url="http://localhost:11434/v1/",
        model="bge-m3",
        api_key="",
        dimensions=2,
        transport=transport,
    )
    assert emb.model_key == "http://localhost:11434/v1|bge-m3|2"
    vecs = await emb.embed(["first", "second"])
    assert vecs[0] == pytest.approx([0.6, 0.8], rel=1e-6)
    assert vecs[1] == pytest.approx([0.0, 1.0], rel=1e-6)
    assert "authorization" not in {k.lower() for k in captured_headers[0]}

    rr = OpenAICompatRerankAdapter(
        base_url="https://api.example.com/v1",
        model="bge-reranker",
        api_key="sk-rr",
        transport=transport,
    )
    items = await rr.rerank("query", ["doc0", "doc1"], top_n=2)
    assert [i.index for i in items] == [1, 0]
    assert captured_headers[1].get("authorization") == "Bearer sk-rr"

    # 当 base_url 显式以 /reranks 结尾（如阿里云 DashScope 兼容端点）时，不再重复拼接 /rerank
    captured_urls: list[str] = []

    def _reranks_handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={"results": [{"index": 1, "relevance_score": 0.9}]},
        )

    rr_plural = OpenAICompatRerankAdapter(
        base_url="https://example.maas.aliyuncs.com/compatible-api/v1/reranks",
        model="qwen3.7-text-rerank",
        api_key="sk-ali",
        transport=httpx.MockTransport(_reranks_handler),
    )
    plural_items = await rr_plural.rerank("query", ["doc0", "doc1"], top_n=1)
    assert [i.index for i in plural_items] == [1]
    assert captured_urls == ["https://example.maas.aliyuncs.com/compatible-api/v1/reranks"]

    err_transport = httpx.MockTransport(lambda _: httpx.Response(502, text="bad gateway"))
    bad_emb = OpenAICompatEmbeddingAdapter(
        base_url="https://api.example.com/v1",
        model="m",
        transport=err_transport,
    )
    with pytest.raises(RuntimeError, match="HTTP 502"):
        await bad_emb.embed(["hello"])


def test_retrieval_config_parsing_and_env_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 [retrieval] 配置加载、默认 ~/.oimate/notes 自动纳入与免 Key 本地向量配置"""
    home = tmp_path / ".oimate"
    home.mkdir()
    default_notes = home / "notes"
    default_notes.mkdir()
    extra_notes = tmp_path / "vault"
    extra_notes.mkdir()

    (home / "config.toml").write_text(
        f"""
[model]
base_url = "https://main.example/v1"
api_key_env = "MAIN_KEY"

[retrieval]
note_dirs = ["{extra_notes}", "{default_notes}"]
rrf_k = 10

[retrieval.embedding]
enabled = true
base_url = "http://localhost:11434/v1"
model = "nomic-embed-text"
api_key_env = ""

[retrieval.rerank]
enabled = false
model = "bge-reranker-v2-m3"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("OIMATE_RERANK_ENABLED", "true")
    monkeypatch.setenv("OIMATE_RERANK_API_KEY_ENV", "RERANK_KEY")
    monkeypatch.setenv("RERANK_KEY", "rr-secret")

    cfg = load_config(oimate_home=home)
    dirs = cfg.retrieval.resolved_note_dirs(home)
    assert dirs == [default_notes.resolve(), extra_notes.resolve()]
    assert cfg.resolve_embedding_endpoint() == (
        "http://localhost:11434/v1",
        "nomic-embed-text",
        "",
    )
    assert cfg.retrieval.rerank.enabled is True
    assert cfg.resolve_rerank_endpoint() == (
        "http://localhost:11434/v1",
        "bge-reranker-v2-m3",
        "rr-secret",
    )


def test_markdown_chunker_headings_code_fences_and_line_numbers() -> None:
    """验证 Markdown 标题层级跟踪、代码块内假标题忽略、精确起止行号与长段重叠切分"""
    md = (
        "# 架构笔记\n"
        "\n"
        "总览说明第一段。\n"
        "\n"
        "## 缓存策略\n"
        "```python\n"
        "# 这是代码注释，不应被识别为标题\n"
        "x = 1\n"
        "```\n"
        "静态前缀必须保持稳定。\n"
        "\n"
        "## 检索优化\n"
        + "\n".join(f"第 {i} 行详细记录混合检索与 RRF 参数对比实验数据。" for i in range(1, 35))
        + "\n"
    )
    chunks = chunk_note_text(md, max_chars=260, overlap_chars=60)
    assert len(chunks) >= 4
    assert chunks[0].heading == "架构笔记"
    assert chunks[0].start_line == 1

    cache_chunks = [c for c in chunks if c.heading == "架构笔记 > 缓存策略"]
    assert len(cache_chunks) == 1
    assert "# 这是代码注释" in cache_chunks[0].content
    assert cache_chunks[0].start_line == 5
    assert cache_chunks[0].end_line == 10

    retrieval_chunks = [c for c in chunks if c.heading == "架构笔记 > 检索优化"]
    assert len(retrieval_chunks) >= 2
    # 验证相邻滑窗块存在行号重叠
    assert retrieval_chunks[1].start_line <= retrieval_chunks[0].end_line

    # 紧接子标题的孤立父标题行（# H1\n## H2\n正文）不单独生成空壳块，且保留完整标题路径
    nested_chunks = chunk_note_text("# 飞书接入\n## 常见报错\n出现 21001 错误。\n")
    assert len(nested_chunks) == 1
    assert nested_chunks[0].heading == "飞书接入 > 常见报错"
    assert nested_chunks[0].start_line == 2
    assert nested_chunks[0].end_line == 3


async def test_incremental_sync_skip_rules_and_rebuild(tmp_path: Path) -> None:
    """验证增量扫描、改删同步、隐藏目录/二进制/越界软链过滤与全量重建"""
    notes = tmp_path / "notes"
    notes.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("# Secret\nshould not be indexed\n", encoding="utf-8")

    (notes / "a.md").write_text("# 认证\n登录接口超时排查记录。\n", encoding="utf-8")
    (notes / ".hidden.md").write_text("# 隐藏\n不可见。\n", encoding="utf-8")
    hidden_dir = notes / ".git"
    hidden_dir.mkdir()
    (hidden_dir / "ignored.md").write_text("# Git\nignored\n", encoding="utf-8")
    (notes / "binary.txt").write_bytes(b"abc\x00def")
    (notes / "escape.md").symlink_to(outside)

    cfg = _make_config(tmp_path, note_dirs=[notes])
    index = NotesHybridIndex(cfg)
    stats1 = index.sync_fts()
    assert stats1.total_files == 1
    assert stats1.files_updated == 1

    # 无改动二次同步跳过重写
    stats2 = index.sync_fts()
    assert stats2.files_updated == 0
    assert stats2.files_removed == 0

    # 修改并新增文件、再删除旧文件
    (notes / "b.md").write_text("# 缓存\nPrefix Cache 命中率高达 95%。\n", encoding="utf-8")
    (notes / "a.md").unlink()
    stats3 = index.sync_fts()
    assert stats3.total_files == 1
    assert stats3.files_updated == 1
    assert stats3.files_removed == 1

    resp = await index.search("命中率", mode="fts")
    assert len(resp.hits) == 1
    assert resp.hits[0].file_path.endswith("b.md")

    # 索引库损坏时自动全量重建恢复；外源 application_id 拒绝覆盖
    index.index_db.write_bytes(b"corrupted-not-sqlite")
    stats4 = index.sync_fts()
    assert stats4.total_files == 1

    foreign_db = tmp_path / ".oimate" / "index" / "notes_index.db"
    conn = sqlite3.connect(foreign_db)
    conn.execute("PRAGMA application_id = 0x12345678")
    conn.execute("CREATE TABLE t(x INT)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        index.sync_fts()


async def test_three_stage_hybrid_rrf_rerank_and_model_switch(tmp_path: Path) -> None:
    """验证 FTS5 + 向量 RRF 融合、API Rerank 精排、模型指纹切换重算与聊天限额补算"""
    notes = tmp_path / "notes"
    notes.mkdir()
    # auth.md 写「鉴权 token 刷新」，不含「登录过期」，用于验证纯向量/混合语义召回
    (notes / "auth.md").write_text(
        "# 鉴权设计\n客户端鉴权 token 刷新机制与自动续期说明。\n",
        encoding="utf-8",
    )
    # cache.md 写「缓存」，用于干扰与验证 Rerank
    (notes / "cache.md").write_text(
        "# 性能优化\n系统提示词静态冻结保障 Prefix Cache 命中率。\n",
        encoding="utf-8",
    )
    # login_faq.md 同时含「登录」与「过期」，验证双路共命中排最前
    (notes / "login_faq.md").write_text(
        "# 常见问题\n用户登录状态过期后的处理流程与重试策略。\n",
        encoding="utf-8",
    )

    cfg = _make_config(
        tmp_path,
        note_dirs=[notes],
        embedding_enabled=True,
        rerank_enabled=True,
        lazy_embed_limit=1,
    )
    index = NotesHybridIndex(cfg)
    embedder_v1 = FakeEmbeddingAdapter(model_key="fake|v1|4")

    # 1) 聊天内单次限额 lazy_embed_limit=1：只补 1 块，剩余 2 块提示 pending_embed
    partial_resp = await index.search("登录过期", mode="hybrid", embedder=embedder_v1)
    assert partial_resp.pending_embed == 2

    # 2) 全量 rebuild 补齐全部 3 块向量
    rebuild_stats = await index.rebuild(embedder=embedder_v1)
    assert rebuild_stats.total_chunks == 3
    assert rebuild_stats.embedded_total == 3
    assert rebuild_stats.pending_embed == 0

    # 3) 仅 FTS5 搜不到 auth.md；混合检索同时召回 login_faq.md（hybrid 首位）与 auth.md（semantic）
    fts_resp = await index.search("登录 过期", mode="fts")
    fts_names = [Path(h.file_path).name for h in fts_resp.hits]
    assert "login_faq.md" in fts_names
    assert "auth.md" not in fts_names

    hybrid_resp = await index.search("登录 过期", mode="hybrid", embedder=embedder_v1)
    hybrid_names = [Path(h.file_path).name for h in hybrid_resp.hits]
    assert hybrid_names[0] == "login_faq.md"
    assert hybrid_resp.hits[0].match_kind == "hybrid"
    assert "auth.md" in hybrid_names

    # 4) 开启阶段 3 Rerank 精排：把 auth.md 提升到第 1 名并标记 reranked=True
    reranker = FakeRerankAdapter(preferred_substring="鉴权设计")
    rr_resp = await index.search(
        "登录 过期",
        mode="hybrid+rerank",
        embedder=embedder_v1,
        reranker=reranker,
    )
    assert Path(rr_resp.hits[0].file_path).name == "auth.md"
    assert rr_resp.hits[0].reranked is True

    # 5) 切换向量模型指纹后自动清空旧向量并重新补算，FTS5 分块数不变
    embedder_v2 = FakeEmbeddingAdapter(model_key="fake|v2|4")
    added, pending = await index.sync_vectors(embedder_v2, max_chunks=None)
    assert added == 3
    assert pending == 0
    assert index.status().embedding_model_key == "fake|v2|4"

    # 6) 无向量全量 rebuild 会清空残留的 embedding_model_key，避免 status 展示陈旧指纹
    await index.rebuild(embedder=None)
    st_after = index.status()
    assert st_after.embedded_chunks == 0
    assert st_after.embedding_model_key == ""


async def test_sql_path_prefix_prefilter_and_punctuation_query(tmp_path: Path) -> None:
    """验证路径前缀在 SQL 层预过滤（不被大量其他目录命中挤掉）与纯标点 FTS 查询校验"""
    notes = tmp_path / "notes"
    dir_a = notes / "noise"
    dir_b = notes / "target"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    # 在 noise 目录制造 120 篇高词频干扰文档（超过单路候选上限），验证 target 目录不被挤掉
    for idx in range(120):
        (dir_a / f"n{idx:03d}.md").write_text(
            "# 噪音\n缓存 缓存 缓存 缓存 命中率\n",
            encoding="utf-8",
        )
    (dir_b / "real.md").write_text("# 目标\n这里只提了一次缓存。\n", encoding="utf-8")

    cfg = _make_config(tmp_path, note_dirs=[notes])
    index = NotesHybridIndex(cfg)
    resp = await index.search("缓存", mode="fts", path_prefix="target")
    assert len(resp.hits) == 1
    assert resp.hits[0].file_path.endswith("real.md")

    with pytest.raises(ValueError, match="at least one letter"):
        await index.search("!!!", mode="fts")


async def test_notes_search_tool_fail_fast_and_registry(tmp_path: Path) -> None:
    """验证 notes_search 工具输出格式、fail-fast 显式报错、子代理白名单与默认注册"""
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "feishu.md").write_text("# 飞书接入\n长连接 WebSocket 保活策略。\n", encoding="utf-8")

    cfg = _make_config(tmp_path, note_dirs=[notes])
    tool = NotesSearchTool(cfg)
    ctx = ToolContext(workspace=tmp_path)
    res = await tool.execute({"query": "WebSocket 保活"}, ctx)
    assert not res.is_error
    assert "feishu.md" in res.content
    assert "[lines 1-2 | 飞书接入]" in res.content
    assert "read_file(" in res.content

    # 启用向量但接口异常时必须显式报错，不做静默降级
    cfg_emb = _make_config(tmp_path, note_dirs=[notes], embedding_enabled=True)
    failing_tool = NotesSearchTool(
        cfg_emb,
        embedder=FakeEmbeddingAdapter(fail_message="embedding service down"),
    )
    err_res = await failing_tool.execute({"query": "WebSocket"}, ctx)
    assert err_res.is_error is True
    assert "embedding service down" in err_res.content

    # 验证默认注册表与子代理只读白名单均包含 notes_search
    registry = build_default_registry(cfg)
    assert registry.get("notes_search") is not None
    assert registry.get("notes_search").risk_level == "read"  # type: ignore[union-attr]
    assert "notes_search" in SUBAGENT_ALLOWED_TOOLS


async def test_offline_retrieval_eval_metrics_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验证 Recall@K / MRR / nDCG@K 计算、多模式评测对比与 oimate index CLI 命令"""
    assert compute_recall_at_k(["/a/one.md", "/a/two.md"], ["one.md", "three.md"], 2) == 0.5
    assert compute_mrr(["/a/x.md", "/a/one.md"], ["one.md"], 2) == 0.5
    assert compute_ndcg_at_k(["/a/one.md"], ["one.md"], 5) == pytest.approx(1.0)

    home = tmp_path / ".oimate"
    notes = home / "notes"
    notes.mkdir(parents=True)
    (notes / "auth.md").write_text("# 鉴权\n客户端 token 自动刷新机制。\n", encoding="utf-8")
    (notes / "cache.md").write_text(
        "# 缓存\n系统前缀冻结提升 Prefix Cache 命中率。\n",
        encoding="utf-8",
    )

    dataset = tmp_path / "eval_cases.json"
    dataset.write_text(
        json.dumps(
            [
                {"query": "登录过期怎么处理", "expected": ["auth.md"]},
                {"query": "Prefix Cache 命中率", "expected": ["cache.md"]},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    cfg = _make_config(tmp_path, embedding_enabled=True, rerank_enabled=True)
    index = NotesHybridIndex(cfg)
    cases = load_eval_cases(dataset)
    summaries = await evaluate_notes_index(
        index,
        cases,
        modes=["fts", "vector", "hybrid", "hybrid+rerank"],
        k=5,
        embedder=FakeEmbeddingAdapter(),
        reranker=FakeRerankAdapter(),
    )
    by_mode = {s.mode: s for s in summaries}
    # 第一条语义查询纯 FTS 漏召回（Recall=0.5），混合检索全部召回（Recall=1.0）
    assert by_mode["fts"].recall_at_k == pytest.approx(0.5)
    assert by_mode["hybrid"].recall_at_k == pytest.approx(1.0)
    assert by_mode["hybrid+rerank"].recall_at_k == pytest.approx(1.0)

    # 验证 CLI `oimate index status / rebuild / search / eval` 全链路运行
    monkeypatch.setenv("OIMATE_HOME", str(home))
    assert await _run_async(parse_args(["index", "rebuild", "--no-embed"])) == 0
    assert await _run_async(parse_args(["index", "status"])) == 0
    assert await _run_async(parse_args(["index", "search", "命中率"])) == 0
    assert await _run_async(parse_args(["index", "eval", str(dataset), "--modes", "fts"])) == 0
    out = capsys.readouterr().out
    assert "Rebuilt notes index:" in out
    assert "Notes Hybrid Index" in out
    assert "cache.md" in out
    assert "[lines 1-2 | 缓存]" in out
    assert "Notes Retrieval Eval" in out


async def test_index_eval_isolated_notes_dir_jsonl_json_out_and_public_converters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 --notes-dir 隔离评测不污染真实索引、JSONL 支持、--json-out 及公开基准转换脚本"""
    import importlib.util

    # 1) --notes-dir 隔离评测 + JSONL 数据集 + --json-out
    home = tmp_path / ".oimate"
    home.mkdir()
    isolated_notes = tmp_path / "external_notes"
    isolated_notes.mkdir()
    (isolated_notes / "alpha.md").write_text("# Alpha\nPort 5173 dev server.\n", encoding="utf-8")
    (isolated_notes / "beta.md").write_text("# Beta\nPort 9091 gRPC service.\n", encoding="utf-8")

    jsonl_dataset = tmp_path / "cases.jsonl"
    jsonl_dataset.write_text(
        '{"query": "Alpha 5173", "expected": ["alpha.md"]}\n'
        '{"query": "Beta gRPC 9091", "expected": ["beta.md"]}\n',
        encoding="utf-8",
    )
    json_out = tmp_path / "reports" / "retrieval.json"

    monkeypatch.setenv("OIMATE_HOME", str(home))
    exit_code = await _run_async(
        parse_args(
            [
                "index",
                "eval",
                str(jsonl_dataset),
                "--notes-dir",
                str(isolated_notes),
                "--modes",
                "fts",
                "--json-out",
                str(json_out),
            ]
        )
    )
    assert exit_code == 0
    # 真实 ~/.oimate/index 不应被创建或修改
    assert not (home / "index" / "notes_index.db").exists()
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["kind"] == "retrieval_eval"
    assert payload["cases"] == 2
    assert payload["summaries"][0]["recall_at_k"] == pytest.approx(1.0)

    # 2) 验证仓库内置 Golden Set 完整可加载
    repo_root = Path(__file__).resolve().parent.parent
    golden_cases = repo_root / "evals" / "retrieval" / "golden_cases.json"
    golden_notes = repo_root / "evals" / "retrieval" / "golden_notes"
    assert len(load_eval_cases(golden_cases)) == 40
    assert len(list(golden_notes.rglob("*.md"))) == 20

    # 3) 验证公开基准转换脚本（LongMemEval 与 BEIR/C-MTEB 格式）
    script_path = repo_root / "evals" / "retrieval" / "prepare_public_benchmark.py"
    spec = importlib.util.spec_from_file_location("prepare_public_benchmark", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # LongMemEval 样本（含 1 条正常题 + 1 条 _abs 拒答题）
    lm_raw = tmp_path / "longmemeval_sample.json"
    lm_raw.write_text(
        json.dumps(
            [
                {
                    "question_id": "q1",
                    "question_type": "knowledge-update",
                    "question": "Where did I move?",
                    "answer_session_ids": ["sess_2"],
                    "haystack_session_ids": ["sess_1", "sess_2"],
                    "haystack_dates": ["2026-01-01", "2026-05-01"],
                    "haystack_sessions": [
                        [{"role": "user", "content": "I live in Chicago."}],
                        [{"role": "user", "content": "I moved to Austin last month."}],
                    ],
                },
                {
                    "question_id": "q2_abs",
                    "question_type": "single-session-user",
                    "question": "What is my cat's name?",
                    "answer_session_ids": [],
                    "haystack_session_ids": ["sess_1"],
                    "haystack_sessions": [[{"role": "user", "content": "Hello."}]],
                },
            ]
        ),
        encoding="utf-8",
    )
    lm_out = tmp_path / "lm_out"
    lm_stats = mod.convert_longmemeval(lm_raw, lm_out, max_queries=10, seed=42)
    assert lm_stats == {"queries": 1, "notes": 2, "skipped_abstention": 1}
    assert (lm_out / "notes" / "sess_2.md").is_file()
    lm_cases = load_eval_cases(lm_out / "cases.json")
    assert lm_cases[0].expected == ("sess_2.md",)

    # BEIR / C-MTEB 样本
    beir_in = tmp_path / "beir_in"
    (beir_in / "qrels").mkdir(parents=True)
    (beir_in / "corpus.jsonl").write_text(
        '{"_id": "d1", "title": "缓存优化", "text": "Prefix Cache 字节级稳定"}\n'
        '{"_id": "d2", "title": "无关文档", "text": "今日天气晴朗"}\n',
        encoding="utf-8",
    )
    (beir_in / "queries.jsonl").write_text(
        '{"_id": "q1", "text": "如何保持前缀缓存稳定"}\n',
        encoding="utf-8",
    )
    (beir_in / "qrels" / "test.tsv").write_text(
        "query-id\tcorpus-id\tscore\nq1\td1\t1\n",
        encoding="utf-8",
    )
    beir_out = tmp_path / "beir_out"
    beir_stats = mod.convert_beir_format(beir_in, beir_out, max_queries=5, max_docs=10, seed=42)
    assert beir_stats == {"queries": 1, "notes": 2}
    assert load_eval_cases(beir_out / "cases.json")[0].expected == ("d1.md",)

    # 验证超长同名截断防冲突：两个前 120 字符相同的 ID 必须生成不同文件名
    prefix = "session_" + ("a" * 120)
    assert mod._safe_filename(prefix + "_1") != mod._safe_filename(prefix + "_2")

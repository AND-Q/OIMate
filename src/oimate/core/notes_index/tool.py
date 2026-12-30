"""笔记混合检索工具封装（notes_search）、适配器工厂与纯文本结果格式化"""

from __future__ import annotations

import sqlite3
from typing import Any

from oimate.config import Config
from oimate.core.notes_index.index import (
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_LIMIT,
    NotesHybridIndex,
    NotesSearchResponse,
)
from oimate.providers.embedding import EmbeddingAdapter, OpenAICompatEmbeddingAdapter
from oimate.providers.rerank import OpenAICompatRerankAdapter, RerankAdapter
from oimate.storage.lock import SessionStorageError
from oimate.tools.base import RiskLevel, ToolContext, ToolResult


def _format_short_time(iso_ts: str) -> str:
    """将 ISO UTC 时间格式化为 YYYY-MM-DD HH:MMZ"""
    if not iso_ts:
        return "unknown"
    return iso_ts[:16].replace("T", " ") + "Z"


def build_embedding_adapter(config: Config) -> OpenAICompatEmbeddingAdapter | None:
    """按配置构造 L0 向量适配器；未启用时返回 None，启用但缺配置/密钥直接抛错"""
    emb = config.retrieval.embedding
    if not emb.enabled:
        return None
    base_url, model, api_key = config.resolve_embedding_endpoint()
    return OpenAICompatEmbeddingAdapter(
        base_url=base_url,
        model=model,
        api_key=api_key,
        dimensions=emb.dimensions,
        timeout_s=emb.timeout_s,
    )


def build_rerank_adapter(config: Config) -> OpenAICompatRerankAdapter | None:
    """按配置构造 L0 精排适配器；未启用时返回 None，启用但缺配置/密钥直接抛错"""
    rr = config.retrieval.rerank
    if not rr.enabled:
        return None
    base_url, model, api_key = config.resolve_rerank_endpoint()
    return OpenAICompatRerankAdapter(
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout_s=rr.timeout_s,
    )


def format_notes_search_response(response: NotesSearchResponse, query: str) -> str:
    """将笔记混合检索结果格式化为紧凑纯文本，引导模型按需用 read_file 精读"""
    if not response.hits:
        return (
            f"No matching notes found for query: {query!r} "
            f"(mode={response.mode_used})."
        )

    lines: list[str] = []
    if response.relaxed_or:
        lines.append("Note: No exact match for all terms; showing partial (OR) keyword matches.")
    lines.append(
        f"Found {len(response.hits)} matching note(s) for {query!r} "
        f"(mode={response.mode_used}):"
    )
    for idx, hit in enumerate(response.hits, start=1):
        badge = f"{hit.match_kind}+rerank" if hit.reranked else hit.match_kind
        lines.append(
            f"\n{idx}. Note {hit.file_path} ({badge}) "
            f"| updated {_format_short_time(hit.updated_at)}"
        )
        for snip in hit.snippets:
            heading_part = f" | {snip.heading}" if snip.heading else ""
            lines.append(
                f"   - [lines {snip.start_line}-{snip.end_line}{heading_part}] {snip.snippet}"
            )
    lines.append(
        "\nTip: Use read_file(path='...', offset=<start_line>, limit=80) to read the full section."
    )
    if response.pending_embed > 0:
        lines.append(
            f"Note: {response.pending_embed} note chunk(s) still awaiting vectors; "
            "run `oimate index rebuild` to finish full embedding."
        )
    return "\n".join(lines)


class NotesSearchTool:
    """纯文本笔记混合检索工具（L2 实现 L1 Tool 协议，纯只读自动放行，不污染系统前缀）"""

    name: str = "notes_search"
    risk_level: RiskLevel = "read"
    description: str = (
        "Search local plain-text/Markdown notes in ~/.oimate/notes/ and configured note_dirs "
        "using SQLite FTS5 full-text search plus optional vector embeddings (RRF fusion) and "
        "optional API reranking. Returns matching file paths, exact line ranges, headings, and "
        "concise snippets; use read_file for full sections. "
        "For past conversation history, use session_search instead."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "Search query or keywords to look up in local Markdown/text notes "
                    "(e.g. 'prefix cache 策略' or '登录刷新')."
                ),
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_SEARCH_LIMIT,
                "description": (
                    f"Maximum number of matching note files to return "
                    f"(default {DEFAULT_SEARCH_LIMIT}, max {MAX_SEARCH_LIMIT})."
                ),
            },
            "path_prefix": {
                "type": "string",
                "description": (
                    "Optional directory prefix or filename substring to narrow note search scope."
                ),
            },
        },
        "required": ["query"],
    }

    def __init__(
        self,
        config: Config | None = None,
        *,
        embedder: EmbeddingAdapter | None = None,
        reranker: RerankAdapter | None = None,
    ) -> None:
        self._config = config or Config()
        self._index = NotesHybridIndex(self._config)
        self._embedder_override = embedder
        self._reranker_override = reranker

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del ctx
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            return ToolResult(
                content="Error: 'query' must be a non-empty string.",
                is_error=True,
                status="error",
            )
        raw_limit = arguments.get("limit")
        if raw_limit is not None and (
            isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1
        ):
            return ToolResult(
                content="Error: 'limit' must be a positive integer.",
                is_error=True,
                status="error",
            )
        raw_prefix = arguments.get("path_prefix")
        if raw_prefix is not None and not isinstance(raw_prefix, str):
            return ToolResult(
                content="Error: 'path_prefix' must be a string.",
                is_error=True,
                status="error",
            )
        path_prefix = (
            raw_prefix.strip() if isinstance(raw_prefix, str) and raw_prefix.strip() else None
        )

        try:
            embedder = (
                self._embedder_override
                if self._embedder_override is not None
                else build_embedding_adapter(self._config)
            )
            reranker = (
                self._reranker_override
                if self._reranker_override is not None
                else build_rerank_adapter(self._config)
            )
            response = await self._index.search(
                query.strip(),
                limit=raw_limit if raw_limit is not None else DEFAULT_SEARCH_LIMIT,
                path_prefix=path_prefix,
                embedder=embedder,
                reranker=reranker,
            )
        except (ValueError, RuntimeError, SessionStorageError, sqlite3.DatabaseError) as exc:
            return ToolResult(content=f"Error: {exc}", is_error=True, status="error")

        return ToolResult(content=format_notes_search_response(response, query.strip()))

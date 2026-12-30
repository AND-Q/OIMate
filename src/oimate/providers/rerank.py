"""L0 精排适配层：兼容主流 /v1/rerank（含显式 /reranks 后缀）协议"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import httpx


@dataclass(frozen=True)
class RerankItem:
    """单条精排结果，保存原始候选下标与相关性得分"""

    index: int
    score: float


@runtime_checkable
class RerankAdapter(Protocol):
    """L0 精排适配器协议，供 L2 检索漏斗第三阶段调用"""

    async def rerank(
        self,
        query: str,
        documents: Sequence[str],
        *,
        top_n: int | None = None,
    ) -> list[RerankItem]:
        """对候选文档按相关性重新打分排序并返回降序列表"""
        ...


def _format_http_error(response: httpx.Response) -> str:
    """提取简短 HTTP 错误摘要，避免把大段 HTML 塞进报错消息"""
    snippet = " ".join(response.text.split())[:240]
    return f"Rerank API returned HTTP {response.status_code}: {snippet or 'empty response'}"


class OpenAICompatRerankAdapter:
    """兼容主流 /v1/rerank 协议的异步精排客户端（支持硅基流动、Jina、Cohere、百炼等）"""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout_s: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cleaned_url = base_url.strip().rstrip("/")
        cleaned_model = model.strip()
        if not cleaned_url:
            raise ValueError("Rerank base_url must not be empty.")
        if not cleaned_model:
            raise ValueError("Rerank model must not be empty.")
        self._base_url = cleaned_url
        self._model = cleaned_model
        self._api_key = api_key.strip()
        self._timeout_s = timeout_s
        self._transport = transport

    async def rerank(
        self,
        query: str,
        documents: Sequence[str],
        *,
        top_n: int | None = None,
    ) -> list[RerankItem]:
        """调用 /rerank 对候选文本列表按相关性重排，返回降序下标与得分"""
        docs = list(documents)
        if not docs:
            return []

        effective_top_n = len(docs) if top_n is None else max(1, min(top_n, len(docs)))
        payload: dict[str, Any] = {
            "model": self._model,
            "query": query,
            "documents": docs,
            "top_n": effective_top_n,
            "return_documents": False,
        }
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        url = (
            self._base_url
            if self._base_url.endswith(("/rerank", "/reranks"))
            else f"{self._base_url}/rerank"
        )
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_s,
                transport=self._transport,
            ) as client:
                response = await client.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Rerank API request failed ({url}): {exc}") from exc

        if response.status_code >= 400:
            raise RuntimeError(_format_http_error(response))

        try:
            body = response.json()
        except ValueError as exc:
            raise RuntimeError(f"Rerank API returned invalid JSON: {exc}") from exc

        raw_results: Any = None
        if isinstance(body, dict):
            raw_results = body.get("results")
            if raw_results is None and isinstance(body.get("output"), dict):
                raw_results = body["output"].get("results")
        if not isinstance(raw_results, list):
            raise RuntimeError("Rerank API response missing 'results' list.")

        seen: set[int] = set()
        items: list[RerankItem] = []
        for entry in raw_results:
            if not isinstance(entry, dict):
                raise RuntimeError("Rerank API result item must be a JSON object.")
            idx = entry.get("index")
            if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < len(docs)):
                raise RuntimeError(f"Rerank API returned out-of-range index: {idx!r}")
            if idx in seen:
                continue
            raw_score = entry.get("relevance_score", entry.get("score"))
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                raise RuntimeError(f"Rerank API item {idx} missing numeric relevance score.")
            score = float(raw_score)
            if not math.isfinite(score):
                raise RuntimeError(f"Rerank API item {idx} returned non-finite score.")
            seen.add(idx)
            items.append(RerankItem(index=idx, score=score))

        items.sort(key=lambda item: (-item.score, item.index))
        return items[:effective_top_n]

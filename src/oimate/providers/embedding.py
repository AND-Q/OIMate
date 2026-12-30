"""L0 向量适配层：兼容 OpenAI /v1/embeddings 协议及本地向量计算"""

from __future__ import annotations

import math
import sys
from array import array
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

import httpx


def normalize_vector(values: Sequence[float]) -> list[float]:
    """将浮点向量做 L2 归一化，拒绝空向量、非有限值或零向量"""
    if not values:
        raise ValueError("Embedding vector must not be empty.")
    floats = [float(v) for v in values]
    if not all(math.isfinite(v) for v in floats):
        raise ValueError("Embedding vector contains NaN or infinite values.")
    norm_sq = math.sumprod(floats, floats)
    if norm_sq <= 0.0:
        raise ValueError("Embedding vector norm must be positive.")
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return [v * inv_norm for v in floats]


def encode_vector(values: Sequence[float]) -> bytes:
    """将浮点向量编码为小端 float32 字节串存入 SQLite BLOB"""
    arr = array("f", values)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def decode_vector(blob: bytes) -> array[float]:
    """将 SQLite BLOB 解码为 float32 数组，供余弦点积计算"""
    if not blob or len(blob) % 4 != 0:
        raise ValueError("Invalid float32 vector blob length.")
    arr = array("f")
    arr.frombytes(blob)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr


def dot_product(a: Sequence[float] | array[float], b: Sequence[float] | array[float]) -> float:
    """使用 Python 3.12 内置 C 实现计算两个同维向量的点积（归一化后即余弦相似度）"""
    if len(a) != len(b):
        raise ValueError(f"Vector dimension mismatch: {len(a)} != {len(b)}.")
    return float(math.sumprod(a, b))


@runtime_checkable
class EmbeddingAdapter(Protocol):
    """L0 向量化适配器协议，供 L2 检索引擎统一调用"""

    @property
    def model_key(self) -> str:
        """返回唯一模型指纹，用于检测切换模型并自动失效旧向量"""
        ...

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """将一批文本编码为 L2 归一化后的浮点向量列表"""
        ...


def _format_http_error(response: httpx.Response) -> str:
    """提取简短 HTTP 错误摘要，避免把大段 HTML 塞进报错消息"""
    snippet = " ".join(response.text.split())[:240]
    return f"Embedding API returned HTTP {response.status_code}: {snippet or 'empty response'}"


class OpenAICompatEmbeddingAdapter:
    """兼容 OpenAI /v1/embeddings 协议的异步客户端，支持云端服务与本地 Ollama"""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        dimensions: int = 0,
        timeout_s: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cleaned_url = base_url.strip().rstrip("/")
        cleaned_model = model.strip()
        if not cleaned_url:
            raise ValueError("Embedding base_url must not be empty.")
        if not cleaned_model:
            raise ValueError("Embedding model must not be empty.")
        self._base_url = cleaned_url
        self._model = cleaned_model
        self._api_key = api_key.strip()
        self._dimensions = max(0, int(dimensions))
        self._timeout_s = timeout_s
        self._transport = transport

    @property
    def model_key(self) -> str:
        """返回确定性模型指纹（地址|模型|维度），用于校验向量兼容性"""
        return f"{self._base_url}|{self._model}|{self._dimensions}"

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """批量调用 /embeddings 接口并对每个返回向量执行 L2 归一化"""
        items = list(texts)
        if not items:
            return []

        payload: dict[str, Any] = {"model": self._model, "input": items}
        if self._dimensions > 0:
            payload["dimensions"] = self._dimensions

        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        url = f"{self._base_url}/embeddings"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_s,
                transport=self._transport,
            ) as client:
                response = await client.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Embedding API request failed ({url}): {exc}") from exc

        if response.status_code >= 400:
            raise RuntimeError(_format_http_error(response))

        try:
            body = response.json()
        except ValueError as exc:
            raise RuntimeError(f"Embedding API returned invalid JSON: {exc}") from exc

        raw_data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(raw_data, list) or len(raw_data) != len(items):
            got_desc = len(raw_data) if isinstance(raw_data, list) else "invalid"
            raise RuntimeError(
                f"Embedding API returned unexpected item count "
                f"(expected {len(items)}, got {got_desc})."
            )

        ordered: list[list[float] | None] = [None] * len(items)
        for fallback_idx, entry in enumerate(raw_data):
            if not isinstance(entry, dict):
                raise RuntimeError("Embedding API item must be a JSON object.")
            idx = entry.get("index", fallback_idx)
            if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < len(items)):
                raise RuntimeError(f"Embedding API returned out-of-range index: {idx!r}")
            raw_vec = entry.get("embedding")
            if not isinstance(raw_vec, list):
                raise RuntimeError(f"Embedding API item {idx} missing numeric embedding list.")
            ordered[idx] = normalize_vector(raw_vec)

        if any(vec is None for vec in ordered):
            raise RuntimeError("Embedding API returned duplicate or missing indices.")
        return [vec for vec in ordered if vec is not None]

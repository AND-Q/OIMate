"""联网搜索工具（web_search），默认对接 Tavily 接口并包裹不可信外部内容"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx

from oimate.tools.base import RiskLevel, ToolContext, ToolResult
from oimate.tools.web.fetch import DEFAULT_FETCH_TIMEOUT_S, DEFAULT_USER_AGENT
from oimate.tools.web.safety import validate_fetch_url, wrap_untrusted_content

# 联网搜索默认配置与限制（默认使用 Tavily）
DEFAULT_TAVILY_BASE_URL = "https://api.tavily.com"
DEFAULT_TAVILY_API_KEY_ENV = "TAVILY_API_KEY"
MAX_SEARCH_QUERY_CHARS = 500
DEFAULT_SEARCH_MAX_RESULTS = 5
MAX_SEARCH_RESULTS_LIMIT = 10
MAX_SEARCH_RESPONSE_BYTES = 1 * 1024 * 1024
MAX_SEARCH_SNIPPET_CHARS = 500

_WHITESPACE_RUN_RE = re.compile(r"[ \t\r\n]+")


def _extract_error_detail(raw: bytes) -> str:
    """从错误响应体中提取简短错误描述，避免返回大段 HTML 或原始堆栈"""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return _WHITESPACE_RUN_RE.sub(" ", text)[:200]
    if isinstance(payload, dict):
        for key in ("detail", "error", "message"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return _WHITESPACE_RUN_RE.sub(" ", val.strip())[:200]
            if isinstance(val, dict):
                nested = val.get("error") or val.get("message")
                if isinstance(nested, str) and nested.strip():
                    return _WHITESPACE_RUN_RE.sub(" ", nested.strip())[:200]
    return ""


async def _read_bounded_bytes(
    resp: httpx.Response, max_bytes: int
) -> tuple[bytes | None, str | None]:
    """流式读取响应体，超过上限时直接报错拒绝"""
    declared_len = resp.headers.get("content-length")
    if declared_len is not None:
        try:
            length_int = int(declared_len.strip())
        except ValueError:
            length_int = -1
        if length_int > max_bytes:
            return None, f"Error: search response exceeds the {max_bytes} byte limit."

    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            return None, f"Error: search response exceeds the {max_bytes} byte limit."
        chunks.append(chunk)
    return b"".join(chunks), None


class WebSearchTool:
    """调用搜索服务（默认 Tavily）执行联网检索，返回带不可信标记的标题、链接与摘要"""

    name: str = "web_search"
    description: str = (
        "Search the web for up-to-date information and return ranked titles, URLs, and snippets. "
        "Returned results are wrapped as untrusted external data."
    )
    risk_level: RiskLevel = "network"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search query string (non-empty, max 500 characters).",
            },
            "max_results": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_SEARCH_RESULTS_LIMIT,
                "description": (
                    f"Optional maximum number of results to return "
                    f"(1-{MAX_SEARCH_RESULTS_LIMIT}, default: {DEFAULT_SEARCH_MAX_RESULTS})."
                ),
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        provider: str = "tavily",
        base_url: str = DEFAULT_TAVILY_BASE_URL,
        api_key_env: str = DEFAULT_TAVILY_API_KEY_ENV,
        timeout_s: float = DEFAULT_FETCH_TIMEOUT_S,
        max_bytes: int = MAX_SEARCH_RESPONSE_BYTES,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._provider = provider
        self._base_url = base_url
        self._api_key_env = api_key_env
        self._timeout_s = timeout_s
        self._max_bytes = max_bytes
        self._transport = transport

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del ctx  # web_search 不依赖本地工作区上下文
        raw_query = arguments.get("query")
        if not isinstance(raw_query, str) or not raw_query.strip():
            return ToolResult(
                content="Error: 'query' must be a non-empty string.",
                is_error=True,
                status="error",
            )
        query = raw_query.strip()
        if len(query) > MAX_SEARCH_QUERY_CHARS:
            return ToolResult(
                content=f"Error: 'query' exceeds maximum length of {MAX_SEARCH_QUERY_CHARS} chars.",
                is_error=True,
                status="error",
            )

        max_results = arguments.get("max_results", DEFAULT_SEARCH_MAX_RESULTS)
        if (
            isinstance(max_results, bool)
            or not isinstance(max_results, int)
            or not (1 <= max_results <= MAX_SEARCH_RESULTS_LIMIT)
        ):
            return ToolResult(
                content=(
                    f"Error: 'max_results' must be an integer between 1 and "
                    f"{MAX_SEARCH_RESULTS_LIMIT}."
                ),
                is_error=True,
                status="error",
            )

        if self._provider != "tavily":
            return ToolResult(
                content=f"Error: unsupported web_search provider '{self._provider}'.",
                is_error=True,
                status="error",
            )

        api_key = os.environ.get(self._api_key_env, "").strip()
        if not api_key:
            return ToolResult(
                content=(
                    f"Error: web_search is not configured: environment variable "
                    f"'{self._api_key_env}' is not set. Export {self._api_key_env}=<your-key> "
                    "or configure [web_search] in ~/.oimate/config.toml."
                ),
                is_error=True,
                status="error",
            )

        validated_base, url_err = validate_fetch_url(self._base_url)
        if url_err is not None or validated_base is None:
            return ToolResult(
                content=f"Error: invalid web_search base_url: {url_err}",
                is_error=True,
                status="error",
            )

        endpoint = f"{validated_base.rstrip('/')}/search"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        }
        request_body = {
            "query": query,
            "max_results": max_results,
            "search_depth": "basic",
            "include_answer": False,
            "include_raw_content": False,
        }

        try:
            async with (
                httpx.AsyncClient(
                    timeout=httpx.Timeout(self._timeout_s),
                    follow_redirects=False,
                    transport=self._transport,
                ) as client,
                client.stream("POST", endpoint, headers=headers, json=request_body) as resp,
            ):
                raw_bytes, read_err = await _read_bounded_bytes(resp, self._max_bytes)
                if read_err is not None or raw_bytes is None:
                    return ToolResult(
                        content=read_err or "Error: search response too large.",
                        is_error=True,
                        status="error",
                    )

                if resp.status_code in (401, 403):
                    return ToolResult(
                        content=(
                            f"Error: web_search authentication failed (HTTP {resp.status_code}). "
                            f"Check environment variable '{self._api_key_env}'."
                        ),
                        is_error=True,
                        status="error",
                    )
                if resp.status_code == 429:
                    return ToolResult(
                        content=(
                            "Error: web_search rate limit exceeded (HTTP 429). Try again later."
                        ),
                        is_error=True,
                        status="error",
                    )
                if resp.status_code >= 400:
                    detail = _extract_error_detail(raw_bytes)
                    suffix = f": {detail}" if detail else ""
                    return ToolResult(
                        content=f"Error: web_search failed with HTTP {resp.status_code}{suffix}",
                        is_error=True,
                        status="error",
                    )
        except httpx.TimeoutException:
            return ToolResult(
                content=f"Error: web_search timed out after {self._timeout_s:g}s.",
                is_error=True,
                status="timeout",
            )
        except httpx.HTTPError as exc:
            return ToolResult(
                content=f"Error: network error during web_search: {exc}",
                is_error=True,
                status="error",
            )

        try:
            payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            return ToolResult(
                content=f"Error: invalid JSON response from web_search: {exc}",
                is_error=True,
                status="error",
            )

        raw_results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(raw_results, list):
            return ToolResult(
                content="Error: unexpected web_search response format (missing 'results' list).",
                is_error=True,
                status="error",
            )

        entries: list[str] = []
        for item in raw_results[:max_results]:
            if not isinstance(item, dict):
                continue
            title_raw = item.get("title")
            url_raw = item.get("url")
            snippet_raw = item.get("content")
            title = (
                _WHITESPACE_RUN_RE.sub(" ", title_raw).strip()
                if isinstance(title_raw, str) and title_raw.strip()
                else "(untitled)"
            )
            url_str = url_raw.strip() if isinstance(url_raw, str) else ""
            snippet = (
                _WHITESPACE_RUN_RE.sub(" ", snippet_raw).strip()
                if isinstance(snippet_raw, str)
                else ""
            )
            if len(snippet) > MAX_SEARCH_SNIPPET_CHARS:
                snippet = f"{snippet[:MAX_SEARCH_SNIPPET_CHARS]}..."

            idx = len(entries) + 1
            block = [f"{idx}. {title}"]
            if url_str:
                block.append(f"   URL: {url_str}")
            if snippet:
                block.append(f"   Snippet: {snippet}")
            entries.append("\n".join(block))

        if not entries:
            return ToolResult(content=f"No search results found for '{query}'.")

        unit = "result" if len(entries) == 1 else "results"
        body = (
            f"Search query: {query}\n"
            f"Provider: {self._provider} ({len(entries)} {unit})\n\n"
            + "\n\n".join(entries)
        )
        return ToolResult(content=wrap_untrusted_content(f"web_search:{self._provider}", body))

"""网页正文抓取工具（web_fetch），含流式 HTML 清洗、重定向复检与防 DNS 重绑定"""

from __future__ import annotations

import re
import urllib.parse
from html.parser import HTMLParser
from typing import Any, Literal

import httpx

from oimate.tools.base import RiskLevel, ToolContext, ToolResult
from oimate.tools.web.safety import (
    DnsResolver,
    build_pinned_request,
    check_host_static,
    check_ip_safety,
    default_dns_resolver,
    detect_url_secret,
    has_env_proxy,
    validate_fetch_url,
    wrap_untrusted_content,
)

# 单次抓取允许读取的最大响应体字节数（2 MB）
MAX_FETCH_BYTES = 2 * 1024 * 1024
# 允许跟随的最大重定向跳数
MAX_REDIRECTS = 5
# 默认单次请求超时时间（秒）
DEFAULT_FETCH_TIMEOUT_S = 20.0
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; OIMate/0.1)"

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_IMPORTANT_SUFFIX_RE = re.compile(r"\s*!important\s*$", re.IGNORECASE)
_WHITESPACE_RUN_RE = re.compile(r"[ \t\r\n]+")
_MULTI_BLANK_LINES_RE = re.compile(r"\n{3,}")

# HTML 空元素（无闭合标签，不能压入跳过栈）
_VOID_ELEMENTS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
# 始终跳过其内部文本的非正文标签
_SKIP_ELEMENTS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "svg",
        "template",
        "iframe",
        "object",
        "embed",
    }
)
# 需要插入换行的块级标签
_BLOCK_ELEMENTS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tr",
        "ul",
    }
)


def classify_content_type(content_type: str | None) -> Literal["html", "text"] | None:
    """按白名单将 Content-Type 分类为 html、text 或不支持（None）"""
    if not content_type or not content_type.strip():
        return "text"
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in ("text/html", "application/xhtml+xml"):
        return "html"
    if (
        mime.startswith("text/")
        or mime in ("application/json", "application/xml")
        or mime.endswith(("+json", "+xml"))
    ):
        return "text"
    return None


def _is_hidden_style(style_value: str) -> bool:
    """检查内联 style 属性是否包含 display:none 或 visibility:hidden/collapse"""
    for decl in style_value.split(";"):
        if ":" not in decl:
            continue
        prop, val = decl.split(":", 1)
        prop_norm = prop.strip().lower()
        val_norm = _IMPORTANT_SUFFIX_RE.sub("", val.strip().lower())
        if prop_norm == "display" and val_norm == "none":
            return True
        if prop_norm == "visibility" and val_norm in ("hidden", "collapse"):
            return True
    return False


def _should_skip_element(tag: str, attrs: list[tuple[str, str | None]]) -> bool:
    """判断 HTML 元素是否为非正文标签或视觉隐藏元素（防止隐藏提示词注入）"""
    if tag in _SKIP_ELEMENTS:
        return True
    for key, val in attrs:
        attr_name = key.lower()
        attr_val = (val or "").strip().lower()
        if attr_name == "hidden":
            return True
        if attr_name == "aria-hidden" and attr_val == "true":
            return True
        if attr_name == "style" and val and _is_hidden_style(val):
            return True
    return False


class _HTMLTextExtractor(HTMLParser):
    """基于标准库流式 HTMLParser 的纯文本提取器，不建 DOM 树且过滤隐藏内容"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_tags: list[str] = []
        self._in_title = False
        self._pre_depth = 0
        self._title_parts: list[str] = []
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name in _VOID_ELEMENTS:
            if not self._skip_tags and name in ("br", "hr"):
                self._parts.append("\n")
            return

        if self._skip_tags:
            # 遇到同名嵌套标签时入栈配平，避免内层闭合标签提前结束外层跳过区间
            if name == self._skip_tags[-1]:
                self._skip_tags.append(name)
            return

        if _should_skip_element(name, attrs):
            self._skip_tags.append(name)
            return

        if name == "title":
            self._in_title = True
            return
        if name == "pre":
            self._pre_depth += 1
        if name == "li":
            self._parts.append("\n- ")
        elif name in _BLOCK_ELEMENTS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if self._skip_tags:
            if self._skip_tags[-1] == name:
                self._skip_tags.pop()
            return

        if name == "title":
            self._in_title = False
            return
        if name == "pre" and self._pre_depth > 0:
            self._pre_depth -= 1
        if name in _BLOCK_ELEMENTS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_tags or not data:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._pre_depth > 0:
            self._parts.append(data)
        else:
            collapsed = _WHITESPACE_RUN_RE.sub(" ", data)
            if not self._parts or self._parts[-1].endswith("\n"):
                collapsed = collapsed.lstrip(" ")
            if not collapsed:
                return
            if collapsed == " " and self._parts[-1].endswith(" "):
                return
            self._parts.append(collapsed)

    @property
    def title(self) -> str:
        return _WHITESPACE_RUN_RE.sub(" ", "".join(self._title_parts)).strip()

    @property
    def text(self) -> str:
        raw = "".join(self._parts)
        lines = [line.rstrip() for line in raw.splitlines()]
        joined = "\n".join(lines).strip()
        return _MULTI_BLANK_LINES_RE.sub("\n\n", joined)


def extract_html_text(html_source: str) -> tuple[str, str]:
    """从 HTML 源码中提取 (标题, 纯文本正文)"""
    parser = _HTMLTextExtractor()
    parser.feed(html_source)
    parser.close()
    return parser.title, parser.text


def _decode_bytes(raw: bytes, declared_encoding: str | None) -> str:
    """按响应声明编码解码字节，编码无效时回退 UTF-8"""
    encoding = declared_encoding or "utf-8"
    try:
        return raw.decode(encoding, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


class WebFetchTool:
    """抓取指定 http/https 网页并提取纯文本正文，结果附带不可信内容边界标记"""

    name: str = "web_fetch"
    description: str = (
        "Fetch a web page over HTTP/HTTPS and extract its plain-text content. "
        "Supports HTML, plain text, Markdown, JSON, and XML. "
        "Returned content is wrapped as untrusted external data."
    )
    risk_level: RiskLevel = "network"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "HTTP or HTTPS URL to fetch.",
            },
        },
        "required": ["url"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        timeout_s: float = DEFAULT_FETCH_TIMEOUT_S,
        max_bytes: int = MAX_FETCH_BYTES,
        max_redirects: int = MAX_REDIRECTS,
        allow_fake_ip: bool = False,
        allow_private_hosts: bool = False,
        dns_resolver: DnsResolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout_s = timeout_s
        self._max_bytes = max_bytes
        self._max_redirects = max_redirects
        self._allow_fake_ip = allow_fake_ip
        self._allow_private_hosts = allow_private_hosts
        self._dns_resolver = dns_resolver
        self._transport = transport

    def with_private_hosts_allowed(self) -> WebFetchTool:
        """返回允许访问本机/私网地址的副本，仅供本地固定页评测或测试显式使用"""
        return WebFetchTool(
            timeout_s=self._timeout_s,
            max_bytes=self._max_bytes,
            max_redirects=self._max_redirects,
            allow_fake_ip=self._allow_fake_ip,
            allow_private_hosts=True,
            dns_resolver=self._dns_resolver,
            transport=self._transport,
        )

    async def _validate_and_resolve_target(self, url: str) -> tuple[str | None, str | None]:
        """校验目标主机与全部解析 IP，直连场景返回应绑定的安全 IP 以防 DNS 重绑定"""
        if self._allow_private_hosts:
            return None, None

        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname or ""
        literal_ip, static_err = check_host_static(hostname, allow_fake_ip=self._allow_fake_ip)
        if static_err is not None:
            return None, static_err

        # 字面量 IP 已通过校验；若原始写法为八进制/整数等非标准形式，绑定标准 IPv4
        if literal_ip is not None:
            canonical = str(literal_ip)
            return (canonical if canonical != hostname else None), None

        # 自定义 MockTransport 且未注入 dns_resolver 时，跳过真实系统 DNS（静态校验已执行）
        if self._transport is not None and self._dns_resolver is None:
            return None, None

        resolver = self._dns_resolver or default_dns_resolver
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        try:
            ips = list(await resolver(hostname, port))
        except OSError as exc:
            return None, f"Error: DNS resolution failed for '{hostname}': {exc}"
        if not ips:
            return None, f"Error: DNS resolution returned no IP addresses for '{hostname}'."

        for ip_str in ips:
            reason = check_ip_safety(ip_str, allow_fake_ip=self._allow_fake_ip)
            if reason is not None:
                return (
                    None,
                    f"Error: access to '{hostname}' is blocked (SSRF protection: {reason}).",
                )

        # 直连（非显式 HTTP 代理）时固定到已校验的第一个 IP，避免二次解析导致 DNS 重绑定
        if self._transport is None and has_env_proxy(parsed.scheme.lower()):
            return None, None
        return ips[0], None

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del ctx  # web_fetch 不依赖本地工作区上下文
        url, err = validate_fetch_url(arguments.get("url"))
        if err is not None or url is None:
            return ToolResult(content=err or "Error: invalid URL.", is_error=True, status="error")

        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": (
                "text/html,application/xhtml+xml,text/plain,text/markdown,"
                "application/json;q=0.9,*/*;q=0.1"
            ),
        }
        timeout = httpx.Timeout(self._timeout_s)

        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                transport=self._transport,
            ) as client:
                return await self._fetch_with_redirects(client, url, headers)
        except httpx.TimeoutException:
            return ToolResult(
                content=f"Error: web_fetch timed out after {self._timeout_s:g}s fetching {url}.",
                is_error=True,
                status="timeout",
            )
        except httpx.HTTPError as exc:
            return ToolResult(
                content=f"Error: network error fetching {url}: {exc}",
                is_error=True,
                status="error",
            )

    async def _fetch_with_redirects(
        self,
        client: httpx.AsyncClient,
        initial_url: str,
        headers: dict[str, str],
    ) -> ToolResult:
        """手动跟随重定向并对每一跳重新做 URL、密钥与 SSRF/DNS 校验，再流式读取并提取正文"""
        current_url = initial_url
        redirects = 0

        while True:
            pinned_ip, ssrf_err = await self._validate_and_resolve_target(current_url)
            if ssrf_err is not None:
                prefix = "Error: blocked redirect target: " if redirects > 0 else ""
                msg = (
                    f"{prefix}{ssrf_err.removeprefix('Error: ')}"
                    if prefix and ssrf_err.startswith("Error: ")
                    else f"{prefix}{ssrf_err}"
                )
                return ToolResult(content=msg, is_error=True, status="error")

            if pinned_ip is not None:
                req_url, req_headers, req_extensions = build_pinned_request(
                    current_url,
                    pinned_ip,
                    headers,
                )
            else:
                req_url, req_headers, req_extensions = current_url, headers, {}

            async with client.stream(
                "GET",
                req_url,
                headers=req_headers,
                extensions=req_extensions,
            ) as resp:
                if resp.status_code in _REDIRECT_STATUSES:
                    if redirects >= self._max_redirects:
                        return ToolResult(
                            content=f"Error: exceeded maximum of {self._max_redirects} redirects.",
                            is_error=True,
                            status="error",
                        )
                    location = resp.headers.get("location")
                    if not location:
                        return ToolResult(
                            content=(
                                f"Error: redirect response (HTTP {resp.status_code}) "
                                "missing Location header."
                            ),
                            is_error=True,
                            status="error",
                        )
                    next_raw = urllib.parse.urljoin(current_url, location)
                    validated, url_err = validate_fetch_url(next_raw)
                    if url_err is not None or validated is None:
                        # 命中密钥特征时避免在报错中回显敏感重定向 URL
                        if detect_url_secret(next_raw) is not None:
                            return ToolResult(
                                content=f"Error: blocked redirect target: {url_err}",
                                is_error=True,
                                status="error",
                            )
                        return ToolResult(
                            content=f"Error: blocked redirect target '{next_raw}': {url_err}",
                            is_error=True,
                            status="error",
                        )
                    current_url = validated
                    redirects += 1
                    continue

                if resp.status_code >= 400:
                    reason = f" {resp.reason_phrase}" if resp.reason_phrase else ""
                    return ToolResult(
                        content=f"Error: HTTP {resp.status_code}{reason} fetching {current_url}.",
                        is_error=True,
                        status="error",
                    )

                content_type = resp.headers.get("content-type")
                kind = classify_content_type(content_type)
                if kind is None:
                    return ToolResult(
                        content=(
                            f"Error: unsupported Content-Type '{content_type or 'unknown'}' "
                            f"at {current_url}."
                        ),
                        is_error=True,
                        status="error",
                    )

                # 响应头明确声明超过上限时提前拒绝，避免无效下载
                declared_len = resp.headers.get("content-length")
                if declared_len is not None:
                    try:
                        length_int = int(declared_len.strip())
                    except ValueError:
                        length_int = -1
                    if length_int > self._max_bytes:
                        return ToolResult(
                            content=(
                                f"Error: response exceeds the {self._max_bytes} byte limit "
                                f"({length_int} bytes) at {current_url}."
                            ),
                            is_error=True,
                            status="error",
                        )

                chunks: list[bytes] = []
                total = 0
                body_truncated = False
                async for chunk in resp.aiter_bytes():
                    remaining = self._max_bytes - total
                    # 只有实际丢弃了字节才标记截断，刚好等于上限时不误报
                    if len(chunk) > remaining:
                        if remaining > 0:
                            chunks.append(chunk[:remaining])
                            total += remaining
                        body_truncated = True
                        break
                    chunks.append(chunk)
                    total += len(chunk)

                raw = b"".join(chunks)
                if b"\x00" in raw[:4096]:
                    return ToolResult(
                        content=f"Error: response from {current_url} appears to be binary data.",
                        is_error=True,
                        status="error",
                    )

                decoded = _decode_bytes(raw, resp.encoding)

            if kind == "html":
                title, text = extract_html_text(decoded)
            else:
                title, text = "", decoded.strip()

            body_lines: list[str] = []
            if title:
                body_lines.append(f"Title: {title}")
            body_lines.append(f"URL: {current_url}")
            body_lines.append("")
            body_lines.append(text if text else "(empty page)")
            if body_truncated:
                body_lines.append("")
                body_lines.append(f"[Response truncated at {self._max_bytes} byte download limit]")

            return ToolResult(content=wrap_untrusted_content(current_url, "\n".join(body_lines)))

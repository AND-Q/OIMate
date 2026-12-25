"""L1 联网工具子包：提供 web_fetch 网页抓取、web_search 联网搜索及网络安全校验"""

from oimate.tools.web.fetch import (
    DEFAULT_FETCH_TIMEOUT_S,
    DEFAULT_USER_AGENT,
    MAX_FETCH_BYTES,
    MAX_REDIRECTS,
    WebFetchTool,
    classify_content_type,
    extract_html_text,
)
from oimate.tools.web.safety import (
    MAX_URL_LENGTH,
    DnsResolver,
    check_host_static,
    check_ip_safety,
    detect_url_secret,
    validate_fetch_url,
    wrap_untrusted_content,
)
from oimate.tools.web.search import (
    DEFAULT_SEARCH_MAX_RESULTS,
    DEFAULT_TAVILY_API_KEY_ENV,
    DEFAULT_TAVILY_BASE_URL,
    MAX_SEARCH_QUERY_CHARS,
    MAX_SEARCH_RESPONSE_BYTES,
    MAX_SEARCH_RESULTS_LIMIT,
    MAX_SEARCH_SNIPPET_CHARS,
    WebSearchTool,
)

__all__ = [
    "DEFAULT_FETCH_TIMEOUT_S",
    "DEFAULT_SEARCH_MAX_RESULTS",
    "DEFAULT_TAVILY_API_KEY_ENV",
    "DEFAULT_TAVILY_BASE_URL",
    "DEFAULT_USER_AGENT",
    "DnsResolver",
    "MAX_FETCH_BYTES",
    "MAX_REDIRECTS",
    "MAX_SEARCH_QUERY_CHARS",
    "MAX_SEARCH_RESPONSE_BYTES",
    "MAX_SEARCH_RESULTS_LIMIT",
    "MAX_SEARCH_SNIPPET_CHARS",
    "MAX_URL_LENGTH",
    "WebFetchTool",
    "WebSearchTool",
    "check_host_static",
    "check_ip_safety",
    "classify_content_type",
    "detect_url_secret",
    "extract_html_text",
    "validate_fetch_url",
    "wrap_untrusted_content",
]

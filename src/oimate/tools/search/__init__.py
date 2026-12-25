"""L1 文件搜索工具子包：提供 glob 文件名搜索、grep 文件内容搜索与公共目录遍历能力"""

from oimate.tools.search.common import DEFAULT_IGNORED_DIRS, resolve_search_dir
from oimate.tools.search.glob import MAX_GLOB_RESULTS, MAX_SCANNED_ENTRIES, GlobTool
from oimate.tools.search.grep import (
    MAX_GREP_FILE_BYTES,
    MAX_GREP_LINE_CHARS,
    MAX_GREP_MATCHES,
    MAX_GREP_SCANNED_FILES,
    GrepTool,
)

__all__ = [
    "DEFAULT_IGNORED_DIRS",
    "GlobTool",
    "GrepTool",
    "MAX_GLOB_RESULTS",
    "MAX_GREP_FILE_BYTES",
    "MAX_GREP_LINE_CHARS",
    "MAX_GREP_MATCHES",
    "MAX_GREP_SCANNED_FILES",
    "MAX_SCANNED_ENTRIES",
    "resolve_search_dir",
]

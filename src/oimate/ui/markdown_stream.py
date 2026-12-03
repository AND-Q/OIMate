"""L3 终端 Markdown 流式渲染器：块级永久提交 + 尾部 Live 节流预览"""

from __future__ import annotations

import re
import time

from rich import box
from rich.console import Console, ConsoleOptions, JustifyMethod, RenderableType, RenderResult
from rich.live import Live
from rich.markdown import Heading, Markdown, TableElement
from rich.segment import Segment
from rich.table import Table
from rich.text import Text

# 围栏代码块起止行正则（遵循 CommonMark 最多 3 空格缩进与 ≥3 个反引号/波浪号）
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})[ \t]*\r?\n$")


class _WrappingTableElement(TableElement):
    """窄终端下自动折行的 Markdown 表格元素，避免中文与长字段被省略号截断"""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        del console, options
        table = Table(
            box=box.SIMPLE,
            pad_edge=False,
            style="markdown.table.border",
            show_edge=True,
            collapse_padding=True,
        )
        if self.header is not None and self.header.row is not None:
            for column in self.header.row.cells:
                heading = column.content.copy()
                heading.stylize("markdown.table.header")
                table.add_column(heading, overflow="fold")
        if self.body is not None:
            for row in self.body.rows:
                table.add_row(*(element.content for element in row.cells))
        yield table


class _LeftHeading(Heading):
    """全部左对齐的 Markdown 标题元素，避免默认一级标题居中与对话流风格割裂"""

    LEVEL_ALIGN: dict[str, JustifyMethod] = {}


def _is_outer_blank_line(line: list[Segment]) -> bool:
    """判断单行渲染片段是否仅为无背景色的空白行（保留代码块等带底色的边距）"""
    return all(
        not seg.text.strip() and (seg.style is None or seg.style.bgcolor is None)
        for seg in line
    )


class OIMateMarkdown(Markdown):
    """面向终端对话的 Markdown 渲染器：表格自动折行、标题左对齐、默认保留链接 URL"""

    elements = {
        **Markdown.elements,
        "table_open": _WrappingTableElement,
        "heading_open": _LeftHeading,
    }

    def __init__(
        self,
        markup: str,
        *,
        code_theme: str = "monokai",
        hyperlinks: bool = False,
    ) -> None:
        super().__init__(markup, code_theme=code_theme, hyperlinks=hyperlinks)

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """裁剪单个 Markdown 块首尾多余的无底色空行，由外层流式渲染器统一控制单空行间距"""
        lines = list(Segment.split_lines(super().__rich_console__(console, options)))
        while lines and _is_outer_blank_line(lines[0]):
            lines.pop(0)
        while lines and _is_outer_blank_line(lines[-1]):
            lines.pop()
        new_line = Segment.line()
        for line in lines:
            yield from line
            yield new_line


def split_committed_markdown_blocks(buffer: str) -> tuple[list[str], str]:
    """从流式缓冲中切出已完结的 Markdown 块，并保留仍在生成的尾部片段

    切分规则：
    - 围栏代码块（``` 或 ~~~）内忽略空行，直到收到带换行的合法闭合围栏行才整体提交
    - 围栏外遇到完整空行时，将上方非空内容作为一个独立块提交
    - 未收到换行符的末行始终留在尾部，等待后续增量
    """
    committed: list[str] = []
    current_lines: list[str] = []
    in_fence: tuple[str, int] | None = None

    for line in buffer.splitlines(keepends=True):
        has_newline = line.endswith("\n")

        if in_fence is not None:
            current_lines.append(line)
            if has_newline:
                close_match = _FENCE_CLOSE_RE.match(line)
                if close_match:
                    close_fence = close_match.group(1)
                    if close_fence[0] == in_fence[0] and len(close_fence) >= in_fence[1]:
                        in_fence = None
                        block = "".join(current_lines).strip("\n")
                        if block.strip():
                            committed.append(block)
                        current_lines = []
            continue

        if has_newline:
            open_match = _FENCE_OPEN_RE.match(line.rstrip("\r\n"))
            if open_match:
                fence_str, info_str = open_match.group(1), open_match.group(2)
                # CommonMark：反引号围栏的 info 字符串中不能再包含反引号
                if fence_str[0] == "~" or "`" not in info_str:
                    in_fence = (fence_str[0], len(fence_str))
                    current_lines.append(line)
                    continue

            if line.strip() == "":
                if any(item.strip() for item in current_lines):
                    block = "".join(current_lines).strip("\n")
                    committed.append(block)
                    current_lines = []
                continue

        current_lines.append(line)

    return committed, "".join(current_lines)


class MarkdownStreamRenderer:
    """流式 Markdown 渲染器：交互式终端走块级提交 + 尾部 Live，非交互式输出直通原始文本"""

    def __init__(
        self,
        console: Console,
        *,
        refresh_interval_s: float = 0.08,
    ) -> None:
        self._console = console
        self._use_markdown = console.is_terminal
        # 哑终端（TERM=dumb）无法回退光标擦除旧帧，仅按块提交 Markdown，不启用 Live 重绘
        self._use_live = console.is_terminal and not console.is_dumb_terminal
        self._refresh_interval_s = refresh_interval_s
        self._started = False
        self._printed_leading_blank = False
        self._committed_count = 0
        self._buffer = ""
        self._live: Live | None = None
        self._last_refresh = 0.0

    def _ensure_leading_blank(self) -> None:
        """首次真正输出可见内容前打印前导空行，避免纯空白增量留下幽灵空行"""
        if not self._printed_leading_blank:
            self._console.print()
            self._printed_leading_blank = True

    def _build_live_renderable(self, tail: str) -> RenderableType:
        """构造尾部 Live 预览对象；超大单块超出视口高度时仅预览末尾窗口，防光标错位"""
        if not tail.strip():
            return Text("")
        max_lines = max(6, self._console.height - 6)
        lines = tail.splitlines()
        if len(lines) > max_lines:
            earlier = len(lines) - max_lines
            preview = Text()
            preview.append(f"... ({earlier} earlier lines)\n", style="dim")
            preview.append("\n".join(lines[-max_lines:]))
            return preview
        return OIMateMarkdown(tail)

    def _start_live(self, renderable: RenderableType) -> None:
        self._ensure_leading_blank()
        live = Live(
            renderable,
            console=self._console,
            auto_refresh=False,
            transient=True,
            vertical_overflow="ellipsis",
        )
        live.start(refresh=True)
        self._live = live

    def _stop_live(self) -> None:
        if self._live is not None:
            self._live.stop()
            self._live = None

    def _commit_block(self, block: str) -> None:
        """将单个已完结的 Markdown 块永久打印到终端滚动历史，块之间保留一行间距"""
        self._ensure_leading_blank()
        if self._committed_count > 0:
            self._console.print()
        self._console.print(OIMateMarkdown(block))
        self._committed_count += 1

    def feed(self, delta: str) -> None:
        """接收流式正文增量并更新终端显示"""
        if not delta:
            return
        if not self._use_markdown:
            if not self._started:
                self._console.print()
                self._started = True
            self._console.print(delta, end="", markup=False)
            return

        self._started = True
        self._buffer += delta
        committed, self._buffer = split_committed_markdown_blocks(self._buffer)

        if committed:
            # 提交块前先彻底停止并擦除临时预览，避免重复打印或重影
            self._stop_live()
            for block in committed:
                self._commit_block(block)
            if self._use_live and self._buffer.strip():
                self._start_live(self._build_live_renderable(self._buffer))
                self._last_refresh = time.monotonic()
            return

        if not self._use_live or not self._buffer.strip():
            return

        now = time.monotonic()
        if self._live is None:
            self._start_live(self._build_live_renderable(self._buffer))
            self._last_refresh = now
        elif now - self._last_refresh >= self._refresh_interval_s:
            self._live.update(self._build_live_renderable(self._buffer), refresh=True)
            self._last_refresh = now

    def finish(self) -> None:
        """结束当前回复的流式渲染：擦除临时预览并将剩余尾部永久提交，然后复位状态"""
        if not self._started:
            return
        if not self._use_markdown:
            self._console.print()
            self._started = False
            return

        self._stop_live()
        remaining = self._buffer.strip("\n")
        self._buffer = ""
        self._started = False
        if remaining.strip():
            self._commit_block(remaining)
        self._printed_leading_blank = False
        self._committed_count = 0

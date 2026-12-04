"""L1 stdio MCP 客户端与工具适配器，按需延迟导入官方 mcp SDK 并以独立 Task 隔离各 Server"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult

MCP_TOOL_PREFIX = "mcp__"
MAX_MCP_TOOL_NAME_LEN = 64
_MAX_LIST_TOOLS_PAGES = 50
_STDERR_TAIL_BYTES = 4096
_CLOSE_TIMEOUT_S = 5.0
_INVALID_TOOL_CHARS_RE = re.compile(r"[^A-Za-z0-9_-]")

# stdio 子进程默认透传的最小安全环境变量白名单，避免泄露主模型 API Key 等敏感凭据
_SAFE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "TERM",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
    }
)
_SAFE_ENV_PREFIXES: tuple[str, ...] = ("LC_", "XDG_")


@dataclass(frozen=True)
class McpServerSpec:
    """L1 层接收的单个 stdio MCP Server 启动规格，与配置文件结构解耦"""

    name: str
    command: str
    args: tuple[str, ...] = ()
    cwd: Path | None = None
    env_from: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    startup_timeout_s: float = 15.0
    tool_timeout_s: float = 60.0


def make_mcp_tool_name(server_name: str, raw_tool_name: str) -> str:
    """将远端 MCP 工具名规范化为 mcp__<server>__<tool>，超 64 字符或含非法字符时追加确定性短哈希"""
    sanitized = _INVALID_TOOL_CHARS_RE.sub("_", raw_tool_name)
    candidate = f"{MCP_TOOL_PREFIX}{server_name}__{sanitized}"
    needs_hash = (
        not sanitized
        or sanitized != raw_tool_name
        or len(candidate) > MAX_MCP_TOOL_NAME_LEN
    )
    if not needs_hash:
        return candidate
    digest = hashlib.sha256(f"{server_name}\0{raw_tool_name}".encode()).hexdigest()[:12]
    prefix_budget = MAX_MCP_TOOL_NAME_LEN - 1 - len(digest)
    return f"{candidate[:prefix_budget]}_{digest}"


def parse_mcp_server_name(tool_name: str) -> str | None:
    """从 mcp__<server>__<tool> 工具名中提取所属 Server 名，非 MCP 工具返回 None"""
    if not tool_name.startswith(MCP_TOOL_PREFIX):
        return None
    rest = tool_name[len(MCP_TOOL_PREFIX) :]
    server, sep, tail = rest.partition("__")
    if not sep or not server or not tail:
        return None
    return server


def build_safe_mcp_env(
    env_from: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    *,
    source_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """构造最小安全环境变量字典，仅透传基础系统变量、显式 env_from 与静态 env"""
    host = os.environ if source_env is None else source_env
    result: dict[str, str] = {}
    for key, val in host.items():
        if key in _SAFE_ENV_KEYS or key.startswith(_SAFE_ENV_PREFIXES):
            result[key] = val
    for key in env_from:
        if key in host:
            result[key] = host[key]
    if env:
        for key, val in env.items():
            result[key] = str(val)
    return result


def _normalize_input_schema(raw: Any) -> dict[str, Any]:
    """将远端工具的 inputSchema 归一化为合法的 JSON Schema object 定义"""
    if not isinstance(raw, dict):
        return {"type": "object", "properties": {}}
    schema = copy.deepcopy(raw)
    if "type" not in schema:
        schema["type"] = "object"
    if schema.get("type") == "object" and "properties" not in schema:
        schema["properties"] = {}
    return schema


def format_mcp_call_result(result: Any) -> str:
    """将 MCP CallToolResult 的多块内容渲染为适合模型阅读的文本，多媒体给简短占位"""
    parts: list[str] = []
    content_blocks = getattr(result, "content", None) or []
    for block in content_blocks:
        btype = getattr(block, "type", None)
        if btype == "text":
            text = getattr(block, "text", "")
            if isinstance(text, str) and text:
                parts.append(text)
        elif btype == "resource":
            resource = getattr(block, "resource", None)
            uri = getattr(resource, "uri", None)
            uri_str = str(uri) if uri is not None else ""
            res_text = getattr(resource, "text", None)
            mime = getattr(resource, "mimeType", None) or "application/octet-stream"
            if isinstance(res_text, str) and res_text:
                header = f"[resource: {uri_str}]\n" if uri_str else ""
                parts.append(f"{header}{res_text}")
            else:
                label = uri_str or "embedded"
                parts.append(f"[binary resource: {label} ({mime}), omitted]")
        elif btype == "resource_link":
            uri = str(getattr(block, "uri", "") or "")
            name = str(getattr(block, "name", "") or uri or "link")
            mime = getattr(block, "mimeType", None)
            mime_part = f" ({mime})" if mime else ""
            target = f": {uri}" if uri and uri != name else ""
            parts.append(f"[resource_link: {name}{target}{mime_part}]")
        else:
            mime = getattr(block, "mimeType", None)
            mime_part = f" ({mime})" if mime else ""
            kind = str(btype or "unknown")
            parts.append(f"[{kind} content{mime_part}, omitted]")

    if not parts:
        structured = getattr(result, "structuredContent", None)
        if structured is not None:
            parts.append(json.dumps(structured, ensure_ascii=False, indent=2))

    return "\n".join(parts) if parts else "(no output)"


def _unwrap_exception(exc: BaseException) -> BaseException:
    """递归解包 anyio/TaskGroup 产生的 BaseExceptionGroup，提取首条真实根因异常"""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def _read_errlog_tail(errlog: IO[str] | None, max_bytes: int = _STDERR_TAIL_BYTES) -> str:
    """读取子进程 stderr 临时文件末尾几行用于报错诊断，不污染正常终端输出"""
    if errlog is None or errlog.closed:
        return ""
    try:
        errlog.flush()
        errlog.seek(0, os.SEEK_END)
        size = errlog.tell()
        errlog.seek(max(0, size - max_bytes))
        raw = errlog.read().strip()
    except OSError:
        return ""
    if not raw:
        return ""
    lines = [line.rstrip() for line in raw.splitlines() if line.strip()]
    return "\n".join(lines[-8:])


async def _list_all_tools(session: Any) -> list[Any]:
    """拉取单个 MCP Server 的全部工具定义，支持 nextCursor 分页并设页数上限"""
    tools: list[Any] = []
    cursor: str | None = None
    for _ in range(_MAX_LIST_TOOLS_PAGES):
        page = await session.list_tools(cursor=cursor)
        tools.extend(getattr(page, "tools", None) or [])
        cursor = getattr(page, "nextCursor", None)
        if not cursor:
            break
    return tools


class McpServerConnection:
    """单个 stdio MCP Server 的独立连接管家：专属 asyncio.Task 启停，避免 anyio 跨 Task 异常"""

    def __init__(self, spec: McpServerSpec) -> None:
        self.spec = spec
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._session: Any = None
        self._rpc_lock = asyncio.Lock()
        self._errlog: IO[str] | None = None
        self._disconnect_reason: str | None = None
        self._closed = False

    @property
    def is_connected(self) -> bool:
        return (
            self._session is not None
            and self._task is not None
            and not self._task.done()
            and not self._closed
        )

    async def start(self) -> list[Any]:
        """在独立 Task 中启动子进程、完成握手并返回发现的原始 MCP 工具列表"""
        if self._task is not None:
            raise RuntimeError(f"MCP server '{self.spec.name}' is already started.")

        # 句柄跨 start()/close() 生命周期，统一在 close() 中可靠关闭
        self._errlog = tempfile.TemporaryFile(  # noqa: SIM115
            mode="w+", encoding="utf-8", errors="replace"
        )
        self._stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        ready_future: asyncio.Future[list[Any]] = loop.create_future()
        self._task = asyncio.create_task(
            self._run(ready_future),
            name=f"oimate-mcp-{self.spec.name}",
        )

        try:
            return await asyncio.wait_for(
                asyncio.shield(ready_future),
                timeout=self.spec.startup_timeout_s,
            )
        except TimeoutError as exc:
            stderr_tail = _read_errlog_tail(self._errlog)
            await self.close()
            detail = f" (stderr: {stderr_tail})" if stderr_tail else ""
            raise RuntimeError(
                f"MCP server '{self.spec.name}' timed out during startup "
                f"after {self.spec.startup_timeout_s:g}s{detail}."
            ) from exc
        except asyncio.CancelledError:
            await self.close()
            raise
        except Exception as exc:
            root = _unwrap_exception(exc)
            stderr_tail = _read_errlog_tail(self._errlog)
            await self.close()
            detail = f"\nstderr:\n{stderr_tail}" if stderr_tail else ""
            raise RuntimeError(
                f"MCP server '{self.spec.name}' failed to start: "
                f"{type(root).__name__}: {root}{detail}"
            ) from root

    async def _run(self, ready_future: asyncio.Future[list[Any]]) -> None:
        """在单一 Task 内进入并退出 stdio_client 与 ClientSession 上下文"""
        # 延迟导入官方 mcp SDK，未配置 MCP 时保持零导入开销
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        assert self._stop_event is not None
        assert self._errlog is not None

        params = StdioServerParameters(
            command=self.spec.command,
            args=list(self.spec.args),
            env=build_safe_mcp_env(self.spec.env_from, self.spec.env),
            cwd=str(self.spec.cwd) if self.spec.cwd is not None else None,
        )

        try:
            async with (
                stdio_client(params, errlog=self._errlog) as (read_stream, write_stream),
                ClientSession(read_stream, write_stream) as session,
            ):
                await session.initialize()
                raw_tools = await _list_all_tools(session)
                self._session = session
                if not ready_future.done():
                    ready_future.set_result(raw_tools)
                await self._stop_event.wait()
        except asyncio.CancelledError:
            if not ready_future.done():
                ready_future.set_exception(
                    RuntimeError(f"MCP server '{self.spec.name}' startup cancelled.")
                )
            raise
        except BaseException as exc:
            root = _unwrap_exception(exc)
            if not ready_future.done():
                ready_future.set_exception(root)
            else:
                self._disconnect_reason = f"{type(root).__name__}: {root}"
        finally:
            self._session = None

    async def call_tool(
        self,
        remote_name: str,
        arguments: dict[str, Any],
    ) -> ToolResult:
        """串行调用远端 MCP 工具并受 tool_timeout_s 保护，任何异常均转为安全错误结果"""
        async with self._rpc_lock:
            if not self.is_connected or self._session is None:
                stderr_tail = _read_errlog_tail(self._errlog)
                reason = self._disconnect_reason or "process exited"
                detail = f"\nstderr:\n{stderr_tail}" if stderr_tail else ""
                return ToolResult(
                    content=(
                        f"Error: MCP server '{self.spec.name}' is disconnected ({reason})."
                        f"{detail}"
                    ),
                    is_error=True,
                    status="error",
                )

            try:
                res = await asyncio.wait_for(
                    self._session.call_tool(remote_name, arguments=arguments),
                    timeout=self.spec.tool_timeout_s,
                )
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                return ToolResult(
                    content=(
                        f"Error: MCP tool '{remote_name}' on server '{self.spec.name}' "
                        f"timed out after {self.spec.tool_timeout_s:g}s."
                    ),
                    is_error=True,
                    status="timeout",
                )
            except Exception as exc:
                root = _unwrap_exception(exc)
                stderr_tail = _read_errlog_tail(self._errlog)
                detail = f"\nstderr:\n{stderr_tail}" if stderr_tail else ""
                return ToolResult(
                    content=(
                        f"Error calling MCP tool '{remote_name}' on server "
                        f"'{self.spec.name}': {type(root).__name__}: {root}{detail}"
                    ),
                    is_error=True,
                    status="error",
                )

            rendered = format_mcp_call_result(res)
            is_err = bool(getattr(res, "isError", False))
            return ToolResult(
                content=rendered,
                is_error=is_err,
                status="error" if is_err else "ok",
            )

    async def close(self) -> None:
        """通知专属 Task 优雅关闭子进程，超时则 cancel 兜底并清理 errlog 临时文件"""
        if self._closed:
            return
        self._closed = True
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None and not self._task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=_CLOSE_TIMEOUT_S)
            except TimeoutError:
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError, BaseException):
                    await self._task
            except BaseException:
                pass
        if self._errlog is not None and not self._errlog.closed:
            with contextlib.suppress(OSError):
                self._errlog.close()
        self._errlog = None
        self._session = None


class McpToolAdapter:
    """将单个远端 MCP 工具适配为 OIMate L1 Tool 协议，统一按高风险 exec 走审批"""

    risk_level: RiskLevel = "exec"

    def __init__(
        self,
        *,
        server_name: str,
        remote_name: str,
        public_name: str,
        description: str,
        parameters: dict[str, Any],
        connection: McpServerConnection,
    ) -> None:
        self.server_name = server_name
        self.remote_name = remote_name
        self.name = public_name
        self.description = (
            description.strip()
            if description.strip()
            else f"MCP tool '{remote_name}' from server '{server_name}'."
        )
        self.parameters = parameters
        self._connection = connection

    async def execute(
        self,
        arguments: dict[str, Any],
        ctx: ToolContext,
    ) -> ToolResult:
        del ctx
        return await self._connection.call_tool(self.remote_name, arguments)


class McpManager:
    """管理多个 stdio MCP Server 的并发启停，保证各 Server 隔离且互不影响"""

    def __init__(self, specs: Sequence[McpServerSpec]) -> None:
        self._specs = list(specs)
        self._connections: dict[str, McpServerConnection] = {}
        self.connected_servers: dict[str, int] = {}
        self.failed_servers: dict[str, str] = {}
        self.warnings: list[str] = []
        self._tools: list[McpToolAdapter] = []

    @property
    def tools(self) -> list[McpToolAdapter]:
        return list(self._tools)

    async def start_all(self) -> list[McpToolAdapter]:
        """并发启动所有配置的 MCP Server，单个失败只记告警，不影响其余 Server"""
        if not self._specs:
            return []

        async def _start_one(
            spec: McpServerSpec,
        ) -> tuple[McpServerSpec, McpServerConnection, list[Any]]:
            conn = McpServerConnection(spec)
            raw_tools = await conn.start()
            return spec, conn, raw_tools

        results = await asyncio.gather(
            *(_start_one(spec) for spec in self._specs),
            return_exceptions=True,
        )

        discovered: list[McpToolAdapter] = []
        seen_names: set[str] = set()

        for spec, outcome in zip(self._specs, results, strict=True):
            if isinstance(outcome, BaseException):
                reason = str(outcome)
                self.failed_servers[spec.name] = reason
                self.warnings.append(f"MCP server '{spec.name}' skipped: {reason}")
                continue

            _, conn, raw_tools = outcome
            self._connections[spec.name] = conn
            count = 0
            for item in raw_tools:
                raw_name = getattr(item, "name", "")
                if not isinstance(raw_name, str) or not raw_name.strip():
                    continue
                public_name = make_mcp_tool_name(spec.name, raw_name)
                if public_name in seen_names:
                    self.warnings.append(
                        f"MCP server '{spec.name}' duplicate tool name '{public_name}' skipped."
                    )
                    continue
                seen_names.add(public_name)
                desc = getattr(item, "description", None) or ""
                schema = _normalize_input_schema(getattr(item, "inputSchema", None))
                discovered.append(
                    McpToolAdapter(
                        server_name=spec.name,
                        remote_name=raw_name,
                        public_name=public_name,
                        description=desc,
                        parameters=schema,
                        connection=conn,
                    )
                )
                count += 1
            self.connected_servers[spec.name] = count

        discovered.sort(key=lambda t: t.name)
        self._tools = discovered
        return list(self._tools)

    async def close_all(self) -> None:
        """并发关闭全部已启动的 MCP Server，单个关闭出错不影响其余 Server 回收"""
        if not self._connections:
            return
        conns = list(self._connections.values())
        self._connections.clear()
        await asyncio.gather(*(conn.close() for conn in conns), return_exceptions=True)

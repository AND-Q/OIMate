"""L1 异步 Shell 命令执行工具"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult

MAX_TIMEOUT_S = 300
# 单个输出流（stdout / stderr）的内存采集上限（1 MB），防止大输出撑爆内存
MAX_SHELL_CAPTURE_BYTES = 1 * 1024 * 1024
_READ_CHUNK_SIZE = 65_536


class ShellTool:
    """在工作区目录内执行 Shell 命令，超时后自动清理整个进程组"""

    name: str = "shell"
    description: str = (
        "Run a shell command in the workspace working directory and return stdout, stderr, "
        "and exit code. Use this for running commands, builds, tests, git, or system "
        "inspection; prefer read_file, glob, grep, edit_file, and write_file for file "
        "operations."
    )
    risk_level: RiskLevel = "exec"
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Shell command to execute.",
            },
            "timeout_s": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_TIMEOUT_S,
                "description": "Optional timeout in seconds (defaults to runtime config).",
            },
        },
        "required": ["command"],
        "additionalProperties": False,
    }

    async def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            return ToolResult(
                content="Error: 'command' must be a non-empty string.",
                is_error=True,
                status="error",
            )

        timeout_raw = arguments.get("timeout_s")
        timeout = ctx.shell_timeout_s
        if timeout_raw is not None:
            if not isinstance(timeout_raw, int) or timeout_raw < 1:
                return ToolResult(
                    content="Error: 'timeout_s' must be a positive integer.",
                    is_error=True,
                    status="error",
                )
            timeout = min(timeout_raw, MAX_TIMEOUT_S)

        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(ctx.workspace),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )

        async def _collect() -> tuple[tuple[bytes, int], tuple[bytes, int]]:
            stdout_res, stderr_res, _ = await asyncio.gather(
                _read_stream_capped(proc.stdout, MAX_SHELL_CAPTURE_BYTES),
                _read_stream_capped(proc.stderr, MAX_SHELL_CAPTURE_BYTES),
                proc.wait(),
            )
            return stdout_res, stderr_res

        try:
            (stdout_b, stdout_dropped), (stderr_b, stderr_dropped) = await asyncio.wait_for(
                _collect(), timeout=timeout
            )
        except TimeoutError:
            await _terminate_process_group(proc)
            return ToolResult(
                content=f"Error: command timed out after {timeout}s: {command}",
                is_error=True,
                status="timeout",
            )
        except asyncio.CancelledError:
            await _terminate_process_group(proc)
            raise

        stdout = stdout_b.decode("utf-8", errors="replace").rstrip("\n")
        stderr = stderr_b.decode("utf-8", errors="replace").rstrip("\n")
        exit_code = proc.returncode if proc.returncode is not None else -1

        parts: list[str] = [f"exit_code: {exit_code}"]
        if stdout or stdout_dropped:
            section = f"stdout:\n{stdout}" if stdout else "stdout:"
            if stdout_dropped:
                section += (
                    f"\n[stdout truncated at capture limit: "
                    f"{len(stdout_b)} bytes kept, {stdout_dropped} bytes dropped]"
                )
            parts.append(section)
        if stderr or stderr_dropped:
            section = f"stderr:\n{stderr}" if stderr else "stderr:"
            if stderr_dropped:
                section += (
                    f"\n[stderr truncated at capture limit: "
                    f"{len(stderr_b)} bytes kept, {stderr_dropped} bytes dropped]"
                )
            parts.append(section)
        if not stdout and not stdout_dropped and not stderr and not stderr_dropped:
            parts.append("(no output)")

        return ToolResult(
            content="\n".join(parts),
            is_error=(exit_code != 0),
            status="ok" if exit_code == 0 else "error",
        )


async def _read_stream_capped(
    stream: asyncio.StreamReader | None,
    max_bytes: int,
) -> tuple[bytes, int]:
    """分块读取子进程输出流，超上限后继续排空管道并统计丢弃字节数，避免内存膨胀或管道死锁"""
    if stream is None:
        return b"", 0
    buf = bytearray()
    dropped = 0
    while True:
        chunk = await stream.read(_READ_CHUNK_SIZE)
        if not chunk:
            break
        remaining = max_bytes - len(buf)
        if remaining > 0:
            if len(chunk) <= remaining:
                buf.extend(chunk)
            else:
                buf.extend(chunk[:remaining])
                dropped += len(chunk) - remaining
        else:
            dropped += len(chunk)
    return bytes(buf), dropped


async def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    """先礼后兵清理整个子进程组：先发 SIGTERM 等待 2 秒，未退出再发 SIGKILL 强杀"""
    if proc.returncode is not None:
        return
    # 先对整个进程组发送温和退出信号，忽略进程已提前退出的情况
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except TimeoutError:
        # 2 秒内未退出则强杀整个进程组，并等待回收状态避免僵尸进程
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await proc.wait()

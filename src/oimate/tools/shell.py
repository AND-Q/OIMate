"""L1 异步 Shell 命令执行工具。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from typing import Any

from oimate.tools.base import RiskLevel, ToolContext, ToolResult

MAX_TIMEOUT_S = 300


class ShellTool:
    """在工作区目录内执行 Shell 命令，超时后自动清理整个进程组。"""

    name: str = "shell"
    description: str = (
        "Run a shell command in the workspace working directory and return stdout, stderr, "
        "and exit code."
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

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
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
        if stdout:
            parts.append(f"stdout:\n{stdout}")
        if stderr:
            parts.append(f"stderr:\n{stderr}")
        if not stdout and not stderr:
            parts.append("(no output)")

        return ToolResult(
            content="\n".join(parts),
            is_error=(exit_code != 0),
            status="ok" if exit_code == 0 else "error",
        )


async def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    """先礼后兵清理整个子进程组：先发 SIGTERM 等待 2 秒，未退出再发 SIGKILL 强杀。"""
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

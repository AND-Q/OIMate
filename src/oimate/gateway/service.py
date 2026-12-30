"""系统开机自启后台服务管理（macOS launchd 与 Linux systemd）及 daemon.env 安全加载"""

from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from oimate.gateway.daemon import EXIT_CONFIG_ERROR

LAUNCHD_LABEL = "com.oimate.daemon"
LAUNCHD_SUPERVISED_ENV = "OIMATE_LAUNCHD_SUPERVISED"
SYSTEMD_SERVICE_NAME = "oimate.service"
DAEMON_ENV_FILENAME = "daemon.env"


def default_daemon_env_path(oimate_home: Path) -> Path:
    """返回后台服务默认环境变量文件路径（~/.oimate/daemon.env）"""
    return oimate_home / DAEMON_ENV_FILENAME


def load_env_file(
    env_path: Path,
    *,
    on_warn: Callable[[str], None] | None = None,
) -> int:
    """安全加载 KEY=VALUE 格式的 daemon.env；仅填充当前进程未设置的变量，绝不覆盖显式环境变量"""
    if not env_path.is_file():
        return 0

    if os.name == "posix":
        mode = stat.S_IMODE(env_path.stat().st_mode)
        if (mode & 0o077) != 0 and on_warn is not None:
            on_warn(
                f"Warning: {env_path} has permissive permissions ({oct(mode)}). "
                f"Run `chmod 600 {env_path}` to protect secrets."
            )

    loaded = 0
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key not in os.environ:
            os.environ[key] = val
            loaded += 1
    return loaded


def resolve_oimate_command() -> list[str]:
    """解析后台服务拉起的 oimate 命令（优先当前环境同目录可执行文件，其次 PATH，最后 python -m）"""
    sibling = Path(sys.executable).parent / "oimate"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return [str(sibling.resolve())]
    found = shutil.which("oimate")
    if found:
        return [str(Path(found).resolve())]
    return [sys.executable, "-m", "oimate.cli"]


def _build_serve_argv(
    *,
    oimate_cmd: list[str],
    workspace: Path | None,
    env_file: Path | None,
    no_cron: bool = False,
    no_im: bool = False,
    no_api: bool = False,
    no_mcp: bool = False,
) -> list[str]:
    argv = [*oimate_cmd, "serve"]
    if workspace is not None:
        argv.extend(["--workspace", str(workspace.expanduser().resolve())])
    if env_file is not None:
        argv.extend(["--env-file", str(env_file.expanduser().resolve())])
    if no_cron:
        argv.append("--no-cron")
    if no_im:
        argv.append("--no-im")
    if no_api:
        argv.append("--no-api")
    if no_mcp:
        argv.append("--no-mcp")
    return argv


def render_launchd_plist(
    *,
    oimate_cmd: list[str],
    oimate_home: Path,
    logs_dir: Path,
    workspace: Path | None = None,
    env_file: Path | None = None,
    path_env: str | None = None,
    no_cron: bool = False,
    no_im: bool = False,
    no_api: bool = False,
    no_mcp: bool = False,
) -> str:
    """生成 macOS LaunchAgent plist 配置（不含明文密钥，配置防崩溃重启节流）"""
    argv = _build_serve_argv(
        oimate_cmd=oimate_cmd,
        workspace=workspace,
        env_file=env_file,
        no_cron=no_cron,
        no_im=no_im,
        no_api=no_api,
        no_mcp=no_mcp,
    )
    log_file = str((logs_dir / "daemon.log").resolve())
    effective_path = path_env or os.environ.get(
        "PATH", "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"
    )
    plist_data: dict[str, object] = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": argv,
        "EnvironmentVariables": {
            "OIMATE_HOME": str(oimate_home.resolve()),
            "PATH": effective_path,
            LAUNCHD_SUPERVISED_ENV: "1",
        },
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "StandardOutPath": log_file,
        "StandardErrorPath": log_file,
    }
    return plistlib.dumps(plist_data, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")


def _systemd_escape_value(raw: str) -> str:
    """转义 systemd unit 中的 % 占位符、反斜杠与双引号"""
    return raw.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def _systemd_escape_specifier(raw: str) -> str:
    """转义 systemd unit 非引号字段中的 % 占位符"""
    return raw.replace("%", "%%")


def render_systemd_unit(
    *,
    oimate_cmd: list[str],
    oimate_home: Path,
    logs_dir: Path,
    workspace: Path | None = None,
    env_file: Path | None = None,
    path_env: str | None = None,
    system_scope: bool = False,
    no_cron: bool = False,
    no_im: bool = False,
    no_api: bool = False,
    no_mcp: bool = False,
) -> str:
    """生成 Linux systemd unit 配置（不含明文密钥，退出码 78 停止无限重启）"""
    argv = _build_serve_argv(
        oimate_cmd=oimate_cmd,
        workspace=workspace,
        env_file=env_file,
        no_cron=no_cron,
        no_im=no_im,
        no_api=no_api,
        no_mcp=no_mcp,
    )
    exec_start = _systemd_escape_specifier(" ".join(shlex.quote(arg) for arg in argv))
    effective_path = path_env or os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    wanted_by = "multi-user.target" if system_scope else "default.target"
    log_file = _systemd_escape_specifier(str((logs_dir / "daemon.log").resolve()))
    escaped_home = _systemd_escape_value(str(oimate_home.resolve()))
    escaped_path = _systemd_escape_value(effective_path)

    lines = [
        "[Unit]",
        "Description=OIMate Unified IM & Cron Daemon",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={exec_start}",
        f'Environment="OIMATE_HOME={escaped_home}"',
        f'Environment="PATH={escaped_path}"',
        "Restart=on-failure",
        "RestartSec=5",
        f"RestartPreventExitStatus={EXIT_CONFIG_ERROR}",
        "KillMode=mixed",
        "TimeoutStopSec=30",
        f"StandardOutput=append:{log_file}",
        f"StandardError=append:{log_file}",
        "",
        "[Install]",
        f"WantedBy={wanted_by}",
        "",
    ]
    return "\n".join(lines)


@dataclass(frozen=True)
class ServicePlan:
    """跨平台服务文件部署描述，供 install / uninstall / status 与 dry-run 共用"""

    backend: str
    service_path: Path
    content: str
    system_scope: bool


def build_service_plan(
    *,
    oimate_home: Path,
    logs_dir: Path,
    workspace: Path | None = None,
    env_file: Path | None = None,
    platform: str | None = None,
    is_root: bool | None = None,
    oimate_cmd: list[str] | None = None,
    no_cron: bool = False,
    no_im: bool = False,
    no_api: bool = False,
    no_mcp: bool = False,
) -> ServicePlan:
    """按当前操作系统生成开机自启服务配置路径与文件内容"""
    plat = platform or sys.platform
    cmd = oimate_cmd or resolve_oimate_command()
    if plat == "darwin":
        service_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        content = render_launchd_plist(
            oimate_cmd=cmd,
            oimate_home=oimate_home,
            logs_dir=logs_dir,
            workspace=workspace,
            env_file=env_file,
            no_cron=no_cron,
            no_im=no_im,
            no_api=no_api,
            no_mcp=no_mcp,
        )
        return ServicePlan(
            backend="launchd",
            service_path=service_path,
            content=content,
            system_scope=False,
        )

    if plat.startswith("linux"):
        root = is_root if is_root is not None else (hasattr(os, "geteuid") and os.geteuid() == 0)
        if root:
            service_path = Path("/etc/systemd/system") / SYSTEMD_SERVICE_NAME
        else:
            service_path = Path.home() / ".config" / "systemd" / "user" / SYSTEMD_SERVICE_NAME
        content = render_systemd_unit(
            oimate_cmd=cmd,
            oimate_home=oimate_home,
            logs_dir=logs_dir,
            workspace=workspace,
            env_file=env_file,
            system_scope=root,
            no_cron=no_cron,
            no_im=no_im,
            no_api=no_api,
            no_mcp=no_mcp,
        )
        return ServicePlan(
            backend="systemd",
            service_path=service_path,
            content=content,
            system_scope=root,
        )

    raise RuntimeError(
        f"Unsupported platform '{plat}' for automatic service management. "
        "Run `oimate serve` directly under your process supervisor."
    )


def _run_ctl(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def install_service(
    plan: ServicePlan,
    *,
    logs_dir: Path,
    dry_run: bool = False,
) -> list[str]:
    """写入服务定义文件并注册启动，返回人类可读的执行摘要行列表"""
    if dry_run:
        return [
            f"[dry-run] Backend: {plan.backend}",
            f"[dry-run] Target file: {plan.service_path}",
            plan.content,
        ]

    logs_dir.mkdir(parents=True, exist_ok=True)
    plan.service_path.parent.mkdir(parents=True, exist_ok=True)
    plan.service_path.write_text(plan.content, encoding="utf-8")
    messages = [f"Wrote {plan.backend} service file: {plan.service_path}"]

    if plan.backend == "launchd":
        uid = os.getuid()
        domain = f"gui/{uid}"
        # 先卸载旧注册再重新 bootstrap，避免重复安装报 EIO
        _run_ctl(["launchctl", "bootout", domain, str(plan.service_path)])
        res = _run_ctl(["launchctl", "bootstrap", domain, str(plan.service_path)])
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise RuntimeError(f"launchctl bootstrap failed: {detail}")
        messages.append(f"Loaded LaunchAgent '{LAUNCHD_LABEL}' in {domain}.")
        messages.append(f"Logs: {logs_dir / 'daemon.log'}")
        return messages

    # systemd
    base_cmd = ["systemctl"] if plan.system_scope else ["systemctl", "--user"]
    reload_res = _run_ctl([*base_cmd, "daemon-reload"])
    if reload_res.returncode != 0:
        detail = (reload_res.stderr or reload_res.stdout).strip()
        raise RuntimeError(f"{' '.join(base_cmd)} daemon-reload failed: {detail}")
    enable_res = _run_ctl([*base_cmd, "enable", "--now", SYSTEMD_SERVICE_NAME])
    if enable_res.returncode != 0:
        detail = (enable_res.stderr or enable_res.stdout).strip()
        raise RuntimeError(f"{' '.join(base_cmd)} enable --now failed: {detail}")
    scope_label = "system" if plan.system_scope else "user"
    messages.append(f"Enabled and started {SYSTEMD_SERVICE_NAME} ({scope_label}).")
    if not plan.system_scope:
        messages.append(
            "Tip: run `sudo loginctl enable-linger $USER` so the user service "
            "stays alive after SSH logout."
        )
    messages.append(f"Logs: {logs_dir / 'daemon.log'}")
    return messages


def uninstall_service(plan: ServicePlan) -> list[str]:
    """停用并卸载系统开机自启服务，删除对应配置文件"""
    messages: list[str] = []
    if plan.backend == "launchd":
        uid = os.getuid()
        domain = f"gui/{uid}"
        _run_ctl(["launchctl", "bootout", domain, str(plan.service_path)])
        if plan.service_path.exists():
            plan.service_path.unlink()
            messages.append(f"Removed {plan.service_path}")
        else:
            messages.append(f"Service file not found: {plan.service_path}")
        messages.append(f"Unloaded LaunchAgent '{LAUNCHD_LABEL}'.")
        return messages

    base_cmd = ["systemctl"] if plan.system_scope else ["systemctl", "--user"]
    _run_ctl([*base_cmd, "disable", "--now", SYSTEMD_SERVICE_NAME])
    if plan.service_path.exists():
        plan.service_path.unlink()
        messages.append(f"Removed {plan.service_path}")
    else:
        messages.append(f"Service file not found: {plan.service_path}")
    _run_ctl([*base_cmd, "daemon-reload"])
    messages.append(f"Disabled {SYSTEMD_SERVICE_NAME}.")
    return messages


def service_status(plan: ServicePlan) -> tuple[bool, str]:
    """查询系统服务是否已安装且正在运行，返回 (是否运行中, 详情文本)"""
    installed = plan.service_path.is_file()
    if not installed:
        return False, f"Not installed ({plan.service_path} does not exist)."

    if plan.backend == "launchd":
        uid = os.getuid()
        res = _run_ctl(["launchctl", "print", f"gui/{uid}/{LAUNCHD_LABEL}"])
        if res.returncode == 0:
            lines = [
                line.strip()
                for line in res.stdout.splitlines()
                if "state =" in line or "pid =" in line
            ]
            brief = "; ".join(lines[:4]) if lines else "loaded"
            return True, f"Installed ({plan.service_path}) — {brief}"
        return False, f"Installed ({plan.service_path}), but not currently loaded."

    base_cmd = ["systemctl"] if plan.system_scope else ["systemctl", "--user"]
    res = _run_ctl([*base_cmd, "is-active", SYSTEMD_SERVICE_NAME])
    state_text = (res.stdout or res.stderr).strip() or "unknown"
    return res.returncode == 0, f"Installed ({plan.service_path}) — systemd state: {state_text}"

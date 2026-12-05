"""加载 OIMate 配置，读取 ~/.oimate/config.toml 并支持环境变量与 CLI 参数覆盖"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class PolicyConfig(BaseModel):
    """工具权限策略配置，包含审批模式、默认白名单、黑名单与危险命令拦截规则"""

    approval_mode: Literal["auto", "manual"] = "auto"
    allow_tools: list[str] = Field(default_factory=list)
    deny_tools: list[str] = Field(default_factory=list)
    deny_shell_patterns: list[str] = Field(default_factory=list)


class WebSearchConfig(BaseModel):
    """联网搜索服务配置，API Key 仅从环境变量读取，不落盘保存"""

    provider: Literal["tavily"] = "tavily"
    base_url: str = "https://api.tavily.com"
    api_key_env: str = "TAVILY_API_KEY"
    timeout_s: float = Field(default=20.0, gt=0.0, le=60.0)


_MCP_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class McpServerConfig(BaseModel):
    """单个 stdio MCP Server 的配置，敏感密钥通过 env_from 按变量名从环境透传"""

    command: str
    args: list[str] = Field(default_factory=list)
    enabled: bool = True
    cwd: str | None = None
    env_from: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    startup_timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)
    tool_timeout_s: float = Field(default=60.0, gt=0.0, le=600.0)

    @field_validator("command")
    @classmethod
    def _validate_command(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("MCP server command must not be empty.")
        return cleaned

    @field_validator("env_from")
    @classmethod
    def _validate_env_from(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in values:
            name = item.strip()
            if name:
                cleaned.append(name)
        return cleaned


class Config(BaseModel):
    """OIMate 运行时配置，API Key 只从环境变量读取，不落盘保存"""

    oimate_home: Path = Field(default_factory=lambda: Path.home() / ".oimate")
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    api_key_env: str = "OPENAI_API_KEY"
    context_window: int = 128_000
    compact_threshold: float = Field(default=0.8, gt=0.0, le=1.0)
    max_steps: int = 25
    subagent_max_steps: int = Field(default=15, ge=1)
    shell_timeout_s: int = 60
    max_tool_output_chars: int = 12_000
    temperature: float | None = None
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    web_search: WebSearchConfig = Field(default_factory=WebSearchConfig)
    mcp_servers: dict[str, McpServerConfig] = Field(default_factory=dict)

    @field_validator("mcp_servers")
    @classmethod
    def _validate_mcp_server_names(
        cls,
        servers: dict[str, McpServerConfig],
    ) -> dict[str, McpServerConfig]:
        for name in servers:
            if "__" in name or not _MCP_SERVER_NAME_RE.match(name):
                raise ValueError(
                    f"Invalid MCP server name '{name}': "
                    "must match ^[A-Za-z0-9_-]{1,32}$ and must not contain '__'."
                )
        return servers

    @property
    def sessions_dir(self) -> Path:
        return self.oimate_home / "sessions"

    @property
    def memory_dir(self) -> Path:
        return self.oimate_home / "memory"

    @property
    def skills_dir(self) -> Path:
        return self.oimate_home / "skills"

    @property
    def cron_dir(self) -> Path:
        return self.oimate_home / "cron"

    def resolve_api_key(self) -> str:
        """按配置中的变量名从环境变量读取 API Key"""
        key = os.environ.get(self.api_key_env, "").strip()
        if not key:
            raise RuntimeError(
                f"API key not found in environment variable '{self.api_key_env}'. "
                f"Please export {self.api_key_env}=<your-key> before running OIMate."
            )
        return key


def resolve_oimate_home() -> Path:
    """解析 OIMate 数据根目录，优先使用 OIMATE_HOME 环境变量，否则回退到 ~/.oimate"""
    raw = os.environ.get("OIMATE_HOME", "").strip()
    return Path(raw).expanduser().resolve() if raw else (Path.home() / ".oimate")


def load_config(
    *,
    oimate_home: Path | None = None,
    model_override: str | None = None,
    base_url_override: str | None = None,
    api_key_env_override: str | None = None,
) -> Config:
    """读取 <oimate_home>/config.toml，并按“环境变量 → CLI 参数”顺序覆盖"""
    home = oimate_home.expanduser().resolve() if oimate_home else resolve_oimate_home()
    config_path = home / "config.toml"

    data: dict[str, object] = {}
    web_search_data: dict[str, object] = {}
    base_url_env_name: str | None = None
    model_env_name: str | None = None

    if config_path.is_file():
        with config_path.open("rb") as f:
            raw_toml = tomllib.load(f)
        # 兼容扁平顶层键与嵌套的 [model] / [runtime] / [policy] / [web_search] 分组写法
        model_tbl = raw_toml.get("model")
        if isinstance(model_tbl, dict):
            for k in ("base_url", "model", "api_key_env", "context_window", "temperature"):
                if k in model_tbl:
                    data[k] = model_tbl[k]
            if isinstance(model_tbl.get("base_url_env"), str):
                base_url_env_name = model_tbl["base_url_env"].strip()
            if isinstance(model_tbl.get("model_env"), str):
                model_env_name = model_tbl["model_env"].strip()
        runtime_tbl = raw_toml.get("runtime")
        if isinstance(runtime_tbl, dict):
            for k in (
                "compact_threshold",
                "max_steps",
                "subagent_max_steps",
                "shell_timeout_s",
                "max_tool_output_chars",
            ):
                if k in runtime_tbl:
                    data[k] = runtime_tbl[k]
        search_tbl = raw_toml.get("web_search")
        if isinstance(search_tbl, dict):
            for k in ("provider", "base_url", "api_key_env", "timeout_s"):
                if k in search_tbl:
                    web_search_data[k] = search_tbl[k]
        mcp_tbl = raw_toml.get("mcp")
        if isinstance(mcp_tbl, dict) and "servers" in mcp_tbl:
            data["mcp_servers"] = mcp_tbl["servers"]
        for k in (
            "base_url",
            "model",
            "api_key_env",
            "context_window",
            "compact_threshold",
            "max_steps",
            "subagent_max_steps",
            "shell_timeout_s",
            "max_tool_output_chars",
            "temperature",
            "policy",
            "mcp_servers",
        ):
            # [model] 分组和扁平的 model 键同名，分组已在上面处理过，这里跳过，避免整张表写进 model
            if k == "model" and isinstance(raw_toml.get(k), dict):
                continue
            if k in raw_toml:
                data[k] = raw_toml[k]
        if isinstance(raw_toml.get("base_url_env"), str):
            base_url_env_name = raw_toml["base_url_env"].strip()
        if isinstance(raw_toml.get("model_env"), str):
            model_env_name = raw_toml["model_env"].strip()

    # 解析配置中指定的 *_env 间接环境变量，若已被 OIMATE_* 或 CLI 参数覆盖则跳过
    if base_url_env_name and not base_url_override and not os.environ.get("OIMATE_BASE_URL"):
        val = os.environ.get(base_url_env_name, "").strip()
        if not val:
            raise RuntimeError(
                f"Base URL not found in environment variable '{base_url_env_name}'."
            )
        data["base_url"] = val
    if model_env_name and not model_override and not os.environ.get("OIMATE_MODEL"):
        val = os.environ.get(model_env_name, "").strip()
        if not val:
            raise RuntimeError(f"Model not found in environment variable '{model_env_name}'.")
        data["model"] = val

    # 环境变量覆盖，方便临时切换模型或地址而无需改 config.toml
    if env_base_url := os.environ.get("OIMATE_BASE_URL", "").strip():
        data["base_url"] = env_base_url
    if env_model := os.environ.get("OIMATE_MODEL", "").strip():
        data["model"] = env_model
    if env_key_name := os.environ.get("OIMATE_API_KEY_ENV", "").strip():
        data["api_key_env"] = env_key_name
    if env_search_url := os.environ.get("OIMATE_SEARCH_BASE_URL", "").strip():
        web_search_data["base_url"] = env_search_url
    if env_search_key_env := os.environ.get("OIMATE_SEARCH_API_KEY_ENV", "").strip():
        web_search_data["api_key_env"] = env_search_key_env
    if web_search_data:
        data["web_search"] = web_search_data

    # CLI 命令行参数优先级最高
    if base_url_override:
        data["base_url"] = base_url_override
    if model_override:
        data["model"] = model_override
    if api_key_env_override:
        data["api_key_env"] = api_key_env_override

    data["oimate_home"] = home
    return Config.model_validate(data)

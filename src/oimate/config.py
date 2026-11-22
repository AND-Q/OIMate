"""OIMate 配置加载模块（~/.oimate/config.toml + 环境变量 + CLI 覆盖）。"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from pydantic import BaseModel, Field


class PolicyConfig(BaseModel):
    """工具权限的默认策略与覆盖规则。"""

    allow_tools: list[str] = Field(default_factory=list)
    deny_tools: list[str] = Field(default_factory=list)
    deny_shell_patterns: list[str] = Field(default_factory=list)


class Config(BaseModel):
    """OIMate 运行时配置（API Key 仅从环境变量读取）。"""

    oimate_home: Path = Field(default_factory=lambda: Path.home() / ".oimate")
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    api_key_env: str = "OPENAI_API_KEY"
    context_window: int = 128_000
    max_steps: int = 25
    shell_timeout_s: int = 60
    max_tool_output_chars: int = 12_000
    temperature: float | None = None
    policy: PolicyConfig = Field(default_factory=PolicyConfig)

    @property
    def sessions_dir(self) -> Path:
        return self.oimate_home / "sessions"

    @property
    def memory_dir(self) -> Path:
        return self.oimate_home / "memory"

    @property
    def skills_dir(self) -> Path:
        return self.oimate_home / "skills"

    def resolve_api_key(self) -> str:
        """从已配置的环境变量中读取 API Key。"""
        key = os.environ.get(self.api_key_env, "").strip()
        if not key:
            raise RuntimeError(
                f"API key not found in environment variable '{self.api_key_env}'. "
                f"Please export {self.api_key_env}=<your-key> before running OIMate."
            )
        return key


def resolve_oimate_home() -> Path:
    raw = os.environ.get("OIMATE_HOME", "").strip()
    return Path(raw).expanduser().resolve() if raw else (Path.home() / ".oimate")


def load_config(
    *,
    oimate_home: Path | None = None,
    model_override: str | None = None,
    base_url_override: str | None = None,
    api_key_env_override: str | None = None,
) -> Config:
    """从 <oimate_home>/config.toml 加载配置，并依次应用环境变量与 CLI 覆盖。"""
    home = oimate_home.expanduser().resolve() if oimate_home else resolve_oimate_home()
    config_path = home / "config.toml"

    data: dict[str, object] = {}
    base_url_env_name: str | None = None
    model_env_name: str | None = None

    if config_path.is_file():
        with config_path.open("rb") as f:
            raw_toml = tomllib.load(f)
        # 同时支持扁平顶层键与嵌套的 [model] / [runtime] / [policy] 表。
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
            for k in ("max_steps", "shell_timeout_s", "max_tool_output_chars"):
                if k in runtime_tbl:
                    data[k] = runtime_tbl[k]
        for k in (
            "base_url",
            "model",
            "api_key_env",
            "context_window",
            "max_steps",
            "shell_timeout_s",
            "max_tool_output_chars",
            "temperature",
            "policy",
        ):
            if k in raw_toml:
                data[k] = raw_toml[k]
        if isinstance(raw_toml.get("base_url_env"), str):
            base_url_env_name = raw_toml["base_url_env"].strip()
        if isinstance(raw_toml.get("model_env"), str):
            model_env_name = raw_toml["model_env"].strip()

    # 若未被 OIMATE_* 环境变量或 CLI 参数覆盖，则解析配置中声明的 *_env 指针。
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

    # 环境变量覆盖（便于在不修改 config.toml 的情况下快速切换）。
    if env_base_url := os.environ.get("OIMATE_BASE_URL", "").strip():
        data["base_url"] = env_base_url
    if env_model := os.environ.get("OIMATE_MODEL", "").strip():
        data["model"] = env_model
    if env_key_name := os.environ.get("OIMATE_API_KEY_ENV", "").strip():
        data["api_key_env"] = env_key_name

    # CLI 参数覆盖拥有最高优先级。
    if base_url_override:
        data["base_url"] = base_url_override
    if model_override:
        data["model"] = model_override
    if api_key_env_override:
        data["api_key_env"] = api_key_env_override

    data["oimate_home"] = home
    return Config.model_validate(data)

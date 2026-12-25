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


class WebFetchConfig(BaseModel):
    """网页抓取工具安全与网络配置"""

    timeout_s: float = Field(default=20.0, gt=0.0, le=120.0)
    allow_fake_ip: bool = False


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


class FeishuConfig(BaseModel):
    """飞书通道配置，App Secret 仅从环境变量读取，不落盘保存"""

    enabled: bool = False
    domain: Literal["feishu", "lark"] = "feishu"
    app_id: str = ""
    app_id_env: str | None = None
    app_secret_env: str = "FEISHU_APP_SECRET"
    allowed_open_ids: list[str] = Field(default_factory=list)
    notify_chat_id: str = ""

    @field_validator("app_id", "app_secret_env", "notify_chat_id")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("app_id_env")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("allowed_open_ids")
    @classmethod
    def _clean_allowed_open_ids(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in values:
            uid = item.strip()
            if uid and uid not in seen:
                seen.add(uid)
                cleaned.append(uid)
        return cleaned

    def resolve_app_id(self) -> str:
        """按配置解析飞书 App ID，支持 OIMATE_FEISHU_APP_ID 与 app_id_env 间接读取"""
        if env_override := os.environ.get("OIMATE_FEISHU_APP_ID", "").strip():
            return env_override
        if self.app_id_env:
            val = os.environ.get(self.app_id_env, "").strip()
            if not val:
                raise RuntimeError(
                    f"Feishu App ID not found in environment variable '{self.app_id_env}'."
                )
            return val
        if self.app_id:
            return self.app_id
        raise RuntimeError(
            "Feishu app_id is not configured. Set [im.feishu].app_id in config.toml "
            "or export OIMATE_FEISHU_APP_ID."
        )

    def resolve_app_secret(self) -> str:
        """按环境变量名读取飞书 App Secret，缺失时给出明确提示"""
        env_name = self.app_secret_env or "FEISHU_APP_SECRET"
        secret = os.environ.get(env_name, "").strip()
        if not secret:
            raise RuntimeError(
                f"Feishu App Secret not found in environment variable '{env_name}'. "
                f"Please export {env_name}=<your-secret> before running `oimate serve`."
            )
        return secret


class DaemonConfig(BaseModel):
    """统一常驻后台服务（oimate serve / oimate.service）的公共运行配置"""

    workspace: str = "~"
    enable_cron: bool = True
    use_mcp: bool = True

    @field_validator("workspace")
    @classmethod
    def _validate_workspace(cls, value: str) -> str:
        cleaned = value.strip()
        return cleaned or "~"

    def resolved_workspace(self) -> Path:
        """返回展开用户主目录并规范化后的后台默认工作区路径"""
        return Path(self.workspace).expanduser().resolve()


class ImConfig(BaseModel):
    """IM 通道配置（飞书等即时通讯接入参数）"""

    approval_timeout_s: int = Field(default=180, ge=10, le=3600)
    feishu: FeishuConfig = Field(default_factory=FeishuConfig)


class ApiConfig(BaseModel):
    """HTTP+SSE 远程网关配置，Bearer Token 仅从环境变量读取，不落盘保存"""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    token_env: str = "OIMATE_API_TOKEN"
    approval_timeout_s: int = Field(default=180, ge=10, le=3600)
    sse_ping_interval_s: float = Field(default=15.0, ge=1.0, le=300.0)

    @field_validator("host", "token_env")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    def resolve_token(self) -> str:
        """按环境变量名读取网关 Bearer Token，缺失时抛出明确错误"""
        env_name = self.token_env or "OIMATE_API_TOKEN"
        token = os.environ.get(env_name, "").strip()
        if not token:
            raise RuntimeError(
                f"API bearer token not found in environment variable '{env_name}'. "
                f"Please export {env_name}=<your-secret-token> before enabling [api]."
            )
        return token


class EmbeddingConfig(BaseModel):
    """可选向量检索模型配置，API Key 仅通过环境变量读取，设为空串表示本地免 Key 服务"""

    enabled: bool = False
    base_url: str = ""
    model: str = "text-embedding-3-small"
    api_key_env: str | None = None
    dimensions: int = Field(default=0, ge=0, le=8192)
    timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)
    batch_size: int = Field(default=32, ge=1, le=256)

    @field_validator("base_url", "model")
    @classmethod
    def _strip_str(cls, value: str) -> str:
        return value.strip()

    @field_validator("api_key_env")
    @classmethod
    def _strip_optional_env(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip()


class RerankConfig(BaseModel):
    """可选 API 精排模型配置，对接通用 /v1/rerank 协议，API Key 仅通过环境变量读取"""

    enabled: bool = False
    base_url: str = ""
    model: str = "BAAI/bge-reranker-v2-m3"
    api_key_env: str | None = None
    top_n: int = Field(default=20, ge=1, le=100)
    blend_weight: float = Field(default=0.6, ge=0.0, le=1.0)
    timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)

    @field_validator("base_url", "model")
    @classmethod
    def _strip_str(cls, value: str) -> str:
        return value.strip()

    @field_validator("api_key_env")
    @classmethod
    def _strip_optional_env(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip()


class RetrievalConfig(BaseModel):
    """纯文本笔记混合检索配置，包含笔记目录、RRF 融合权重及可选向量与精排子配置"""

    note_dirs: list[str] = Field(default_factory=list)
    include_default_notes_dir: bool = True
    fts_weight: float = Field(default=0.5, ge=0.0, le=1.0)
    vector_weight: float = Field(default=0.5, ge=0.0, le=1.0)
    rrf_k: int = Field(default=10, ge=1, le=200)
    min_vector_score: float = Field(default=0.25, ge=-1.0, le=1.0)
    lazy_embed_limit: int = Field(default=64, ge=0, le=1000)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    rerank: RerankConfig = Field(default_factory=RerankConfig)

    @field_validator("note_dirs")
    @classmethod
    def _clean_note_dirs(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in values:
            text = item.strip()
            if text and text not in seen:
                seen.add(text)
                cleaned.append(text)
        return cleaned

    def resolved_note_dirs(self, oimate_home: Path) -> list[Path]:
        """解析并去重实际存在的笔记目录列表，默认包含存在时的 <oimate_home>/notes"""
        candidates: list[Path] = []
        if self.include_default_notes_dir:
            default_dir = (oimate_home / "notes").expanduser().resolve()
            if default_dir.is_dir():
                candidates.append(default_dir)
        for raw in self.note_dirs:
            path = Path(raw).expanduser().resolve()
            if path.is_dir():
                candidates.append(path)
        unique: list[Path] = []
        seen: set[Path] = set()
        for path in candidates:
            if path not in seen:
                seen.add(path)
                unique.append(path)
        return unique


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
    web_fetch: WebFetchConfig = Field(default_factory=WebFetchConfig)
    web_search: WebSearchConfig = Field(default_factory=WebSearchConfig)
    mcp_servers: dict[str, McpServerConfig] = Field(default_factory=dict)
    daemon: DaemonConfig = Field(default_factory=DaemonConfig)
    im: ImConfig = Field(default_factory=ImConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)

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

    @property
    def im_dir(self) -> Path:
        return self.oimate_home / "im"

    @property
    def api_dir(self) -> Path:
        return self.oimate_home / "api"

    @property
    def logs_dir(self) -> Path:
        return self.oimate_home / "logs"

    @property
    def notes_dir(self) -> Path:
        return self.oimate_home / "notes"

    @property
    def index_dir(self) -> Path:
        return self.oimate_home / "index"

    def resolve_api_key(self) -> str:
        """按配置中的变量名从环境变量读取 API Key"""
        key = os.environ.get(self.api_key_env, "").strip()
        if not key:
            raise RuntimeError(
                f"API key not found in environment variable '{self.api_key_env}'. "
                f"Please export {self.api_key_env}=<your-key> before running OIMate."
            )
        return key

    def resolve_embedding_endpoint(self) -> tuple[str, str, str]:
        """解析向量服务接入点，返回 (base_url, model, api_key)；api_key_env='' 允许免 Key"""
        emb = self.retrieval.embedding
        base_url = emb.base_url or self.base_url
        model = emb.model
        if not model:
            raise RuntimeError("Embedding model is not configured in [retrieval.embedding].model.")
        env_name = self.api_key_env if emb.api_key_env is None else emb.api_key_env
        if not env_name:
            return base_url, model, ""
        key = os.environ.get(env_name, "").strip()
        if not key:
            raise RuntimeError(
                f"Embedding API key not found in environment variable '{env_name}'. "
                f"Please export {env_name}=<your-key> or set api_key_env = \"\" for local servers."
            )
        return base_url, model, key

    def resolve_rerank_endpoint(self) -> tuple[str, str, str]:
        """解析精排服务接入点，返回 (base_url, model, api_key)；api_key_env='' 允许免 Key"""
        rr = self.retrieval.rerank
        emb = self.retrieval.embedding
        base_url = rr.base_url or emb.base_url or self.base_url
        model = rr.model
        if not model:
            raise RuntimeError("Rerank model is not configured in [retrieval.rerank].model.")
        if rr.api_key_env is not None:
            env_name = rr.api_key_env
        elif emb.api_key_env is not None:
            env_name = emb.api_key_env
        else:
            env_name = self.api_key_env
        if not env_name:
            return base_url, model, ""
        key = os.environ.get(env_name, "").strip()
        if not key:
            raise RuntimeError(
                f"Rerank API key not found in environment variable '{env_name}'. "
                f"Please export {env_name}=<your-key> or set api_key_env = \"\" for local servers."
            )
        return base_url, model, key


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
    web_fetch_data: dict[str, object] = {}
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
        fetch_tbl = raw_toml.get("web_fetch")
        if isinstance(fetch_tbl, dict):
            for k in ("timeout_s", "allow_fake_ip"):
                if k in fetch_tbl:
                    web_fetch_data[k] = fetch_tbl[k]
        search_tbl = raw_toml.get("web_search")
        if isinstance(search_tbl, dict):
            for k in ("provider", "base_url", "api_key_env", "timeout_s"):
                if k in search_tbl:
                    web_search_data[k] = search_tbl[k]
        mcp_tbl = raw_toml.get("mcp")
        if isinstance(mcp_tbl, dict) and "servers" in mcp_tbl:
            data["mcp_servers"] = mcp_tbl["servers"]
        daemon_tbl = raw_toml.get("daemon")
        if isinstance(daemon_tbl, dict):
            data["daemon"] = daemon_tbl
        im_tbl = raw_toml.get("im")
        if isinstance(im_tbl, dict):
            data["im"] = im_tbl
        api_tbl = raw_toml.get("api")
        if isinstance(api_tbl, dict):
            data["api"] = api_tbl
        retrieval_tbl = raw_toml.get("retrieval")
        if isinstance(retrieval_tbl, dict):
            data["retrieval"] = retrieval_tbl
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
    if (raw_fake_ip := os.environ.get("OIMATE_FETCH_ALLOW_FAKE_IP", "").strip().lower()) in (
        "1",
        "true",
        "yes",
        "on",
    ):
        web_fetch_data["allow_fake_ip"] = True
    elif raw_fake_ip in ("0", "false", "no", "off"):
        web_fetch_data["allow_fake_ip"] = False
    if web_fetch_data:
        data["web_fetch"] = web_fetch_data
    if env_search_url := os.environ.get("OIMATE_SEARCH_BASE_URL", "").strip():
        web_search_data["base_url"] = env_search_url
    if env_search_key_env := os.environ.get("OIMATE_SEARCH_API_KEY_ENV", "").strip():
        web_search_data["api_key_env"] = env_search_key_env
    if web_search_data:
        data["web_search"] = web_search_data

    # 允许通过环境变量覆盖飞书域名与密钥变量名
    im_raw = data.get("im")
    im_dict = dict(im_raw) if isinstance(im_raw, dict) else {}
    feishu_raw = im_dict.get("feishu")
    feishu_dict = dict(feishu_raw) if isinstance(feishu_raw, dict) else {}
    im_changed = False
    if env_feishu_domain := os.environ.get("OIMATE_FEISHU_DOMAIN", "").strip():
        feishu_dict["domain"] = env_feishu_domain
        im_changed = True
    if env_feishu_secret_env := os.environ.get("OIMATE_FEISHU_APP_SECRET_ENV", "").strip():
        feishu_dict["app_secret_env"] = env_feishu_secret_env
        im_changed = True
    if im_changed:
        im_dict["feishu"] = feishu_dict
        data["im"] = im_dict

    # 允许通过环境变量覆盖 HTTP+SSE 网关配置，便于快速调试与部署
    api_raw = data.get("api")
    api_dict = dict(api_raw) if isinstance(api_raw, dict) else {}
    api_changed = False
    if (raw_api_flag := os.environ.get("OIMATE_API_ENABLED", "").strip().lower()) in (
        "1",
        "true",
        "yes",
        "on",
    ):
        api_dict["enabled"] = True
        api_changed = True
    elif raw_api_flag in ("0", "false", "no", "off"):
        api_dict["enabled"] = False
        api_changed = True
    if env_api_host := os.environ.get("OIMATE_API_HOST", "").strip():
        api_dict["host"] = env_api_host
        api_changed = True
    if env_api_port := os.environ.get("OIMATE_API_PORT", "").strip():
        try:
            api_dict["port"] = int(env_api_port)
        except ValueError as exc:
            raise ValueError(f"Invalid OIMATE_API_PORT: '{env_api_port}'") from exc
        api_changed = True
    if env_api_token_env := os.environ.get("OIMATE_API_TOKEN_ENV", "").strip():
        api_dict["token_env"] = env_api_token_env
        api_changed = True
    if api_changed:
        data["api"] = api_dict

    # 允许通过环境变量覆盖向量与精排配置，便于离线测试与临时切换服务商
    ret_raw = data.get("retrieval")
    ret_dict = dict(ret_raw) if isinstance(ret_raw, dict) else {}
    emb_raw = ret_dict.get("embedding")
    emb_dict = dict(emb_raw) if isinstance(emb_raw, dict) else {}
    rr_raw = ret_dict.get("rerank")
    rr_dict = dict(rr_raw) if isinstance(rr_raw, dict) else {}
    ret_changed = False
    if (raw_flag := os.environ.get("OIMATE_EMBEDDING_ENABLED", "").strip().lower()) in (
        "1",
        "true",
        "yes",
        "on",
    ):
        emb_dict["enabled"] = True
        ret_changed = True
    elif raw_flag in ("0", "false", "no", "off"):
        emb_dict["enabled"] = False
        ret_changed = True
    if env_emb_url := os.environ.get("OIMATE_EMBEDDING_BASE_URL", "").strip():
        emb_dict["base_url"] = env_emb_url
        ret_changed = True
    if env_emb_model := os.environ.get("OIMATE_EMBEDDING_MODEL", "").strip():
        emb_dict["model"] = env_emb_model
        ret_changed = True
    if "OIMATE_EMBEDDING_API_KEY_ENV" in os.environ:
        emb_dict["api_key_env"] = os.environ["OIMATE_EMBEDDING_API_KEY_ENV"].strip()
        ret_changed = True
    if (raw_rr_flag := os.environ.get("OIMATE_RERANK_ENABLED", "").strip().lower()) in (
        "1",
        "true",
        "yes",
        "on",
    ):
        rr_dict["enabled"] = True
        ret_changed = True
    elif raw_rr_flag in ("0", "false", "no", "off"):
        rr_dict["enabled"] = False
        ret_changed = True
    if env_rr_url := os.environ.get("OIMATE_RERANK_BASE_URL", "").strip():
        rr_dict["base_url"] = env_rr_url
        ret_changed = True
    if env_rr_model := os.environ.get("OIMATE_RERANK_MODEL", "").strip():
        rr_dict["model"] = env_rr_model
        ret_changed = True
    if "OIMATE_RERANK_API_KEY_ENV" in os.environ:
        rr_dict["api_key_env"] = os.environ["OIMATE_RERANK_API_KEY_ENV"].strip()
        ret_changed = True
    if ret_changed:
        ret_dict["embedding"] = emb_dict
        ret_dict["rerank"] = rr_dict
        data["retrieval"] = ret_dict

    # CLI 命令行参数优先级最高
    if base_url_override:
        data["base_url"] = base_url_override
    if model_override:
        data["model"] = model_override
    if api_key_env_override:
        data["api_key_env"] = api_key_env_override

    data["oimate_home"] = home
    return Config.model_validate(data)

"""Tests for TOML + env + CLI config loading."""

from __future__ import annotations

from pathlib import Path

import pytest

from oimate.config import load_config


def test_load_config_precedence_and_api_key_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.toml").write_text(
        """
[model]
base_url = "https://api.deepseek.com"
model = "deepseek-chat"
api_key_env = "DEEPSEEK_API_KEY"
context_window = 64000

[runtime]
max_steps = 15

[policy]
deny_tools = ["shell"]
""".strip()
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("OIMATE_MODEL", "env-model")
    monkeypatch.delenv("OIMATE_BASE_URL", raising=False)
    monkeypatch.delenv("OIMATE_API_KEY_ENV", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-123")

    cfg = load_config(oimate_home=tmp_path, model_override="cli-model")
    assert cfg.base_url == "https://api.deepseek.com"
    assert cfg.model == "cli-model"
    assert cfg.context_window == 64000
    assert cfg.max_steps == 15
    assert cfg.policy.deny_tools == ["shell"]
    assert cfg.resolve_api_key() == "sk-test-123"

    cfg_env = load_config(oimate_home=tmp_path)
    assert cfg_env.model == "env-model"

    monkeypatch.delenv("DEEPSEEK_API_KEY")
    with pytest.raises(RuntimeError, match="DEEPSEEK_API_KEY"):
        cfg.resolve_api_key()


def test_load_config_all_three_from_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.toml").write_text(
        """
[model]
base_url_env = "MY_BASE_URL"
model_env = "MY_MODEL"
api_key_env = "MY_API_KEY"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("OIMATE_BASE_URL", raising=False)
    monkeypatch.delenv("OIMATE_MODEL", raising=False)
    monkeypatch.delenv("OIMATE_API_KEY_ENV", raising=False)
    monkeypatch.setenv("MY_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("MY_MODEL", "demo-model")
    monkeypatch.setenv("MY_API_KEY", "sk-demo")

    cfg = load_config(oimate_home=tmp_path)
    assert cfg.base_url == "https://example.invalid/v1"
    assert cfg.model == "demo-model"
    assert cfg.resolve_api_key() == "sk-demo"

    monkeypatch.delenv("MY_MODEL")
    with pytest.raises(RuntimeError, match="MY_MODEL"):
        load_config(oimate_home=tmp_path)

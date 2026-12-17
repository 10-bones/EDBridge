"""Tests for YAML + .env configuration loading and validation."""

from pathlib import Path

import pytest

from edbridge.core.config import ConfigError, expand_env_vars, load_config


def test_expand_env_vars_with_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDB_TEST_A", "hello")
    monkeypatch.delenv("EDB_TEST_MISSING", raising=False)

    assert expand_env_vars("${EDB_TEST_A}-${EDB_TEST_MISSING:-world}") == "hello-world"
    assert expand_env_vars("${EDB_TEST_MISSING:-}") == ""


def test_expand_env_vars_missing_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EDB_REQUIRED_MISSING", raising=False)
    with pytest.raises(ConfigError, match="EDB_REQUIRED_MISSING"):
        expand_env_vars("token=${EDB_REQUIRED_MISSING}")


def test_load_config_validates_timed_route(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        """
routes:
  broken:
    mode: timed
    formatter: mock.fmt
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="cron"):
        load_config(bad)


def test_load_example_config() -> None:
    cfg = load_config(Path("config.example.yaml"))
    assert cfg.app.name == "ed-bridge"
    assert "live_deliveries" in cfg.routes
    assert "my_edmc" in cfg.targets

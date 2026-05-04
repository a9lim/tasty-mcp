"""Tests for ``tasty.config`` — loading, validation, env overrides."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tasty.config import (
    ConfigError,
    default_config_path,
    default_ops_log_path,
    load_dict,
)
from tasty.safety import SafetyConfigError


def _minimal_raw(**broker_overrides: Any) -> dict[str, Any]:
    base = {
        "broker": {
            "env": "sandbox",
            "client_secret": "secret",
            "refresh_token": "token",
            "account_number": "12345",
            "label": "test",
        },
        "safety": {
            "allow": False,
            "max_loss": 100,
            "i_understand_and_consent": False,
            "market_order_buffer": 0.01,
            "stop_order_buffer": 0.02,
            "bucket_capacity": 20,
            "refill_seconds": 60,
            "warn_threshold_max_loss_used": 75,
        },
    }
    base["broker"].update(broker_overrides)  # type: ignore[union-attr]
    return base


class TestLoadDict:
    def test_minimal_valid_config(self, tmp_path: Path) -> None:
        cfg = load_dict(_minimal_raw(), config_path=tmp_path / "c.toml")
        assert cfg.broker.env == "sandbox"
        assert cfg.broker.is_sandbox is True
        assert cfg.broker.client_secret == "secret"
        assert cfg.safety.max_loss == Decimal("100")
        assert cfg.notify is None  # not configured = None

    def test_missing_broker_section(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="broker"):
            load_dict({"safety": {"allow": False, "max_loss": 100}}, config_path=tmp_path / "c.toml")

    def test_missing_safety_section(self, tmp_path: Path) -> None:
        raw = _minimal_raw()
        del raw["safety"]
        with pytest.raises(ConfigError, match="safety"):
            load_dict(raw, config_path=tmp_path / "c.toml")

    def test_invalid_env(self, tmp_path: Path) -> None:
        raw = _minimal_raw()
        raw["broker"]["env"] = "production"  # type: ignore[index]
        with pytest.raises(ConfigError, match="broker.env"):
            load_dict(raw, config_path=tmp_path / "c.toml")

    def test_missing_credentials(self, tmp_path: Path) -> None:
        raw = _minimal_raw()
        raw["broker"]["client_secret"] = ""  # type: ignore[index]
        with pytest.raises(ConfigError, match="client_secret"):
            load_dict(raw, config_path=tmp_path / "c.toml")

    def test_consent_violation_propagates(self, tmp_path: Path) -> None:
        raw = _minimal_raw()
        raw["safety"]["max_loss"] = 1000
        raw["safety"]["i_understand_and_consent"] = False
        with pytest.raises(SafetyConfigError, match="i_understand_and_consent"):
            load_dict(raw, config_path=tmp_path / "c.toml")


class TestEnvOverrides:
    def test_env_var_overrides_client_secret(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TASTY_CLIENT_SECRET", "from-env")
        cfg = load_dict(_minimal_raw(client_secret="from-toml"), config_path=tmp_path / "c.toml")
        assert cfg.broker.client_secret == "from-env"

    def test_env_var_overrides_refresh_token(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TASTY_REFRESH_TOKEN", "env-token")
        cfg = load_dict(_minimal_raw(refresh_token="toml-token"), config_path=tmp_path / "c.toml")
        assert cfg.broker.refresh_token == "env-token"

    def test_env_var_overrides_account_number(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TASTY_ACCOUNT_NUMBER", "ENV001")
        cfg = load_dict(_minimal_raw(account_number="TOML001"), config_path=tmp_path / "c.toml")
        assert cfg.broker.account_number == "ENV001"

    def test_env_overrides_env_field(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TASTY_ENV", "live")
        cfg = load_dict(_minimal_raw(), config_path=tmp_path / "c.toml")
        assert cfg.broker.env == "live"

    def test_falls_back_to_toml_when_env_unset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("TASTY_CLIENT_SECRET", raising=False)
        cfg = load_dict(_minimal_raw(client_secret="from-toml"), config_path=tmp_path / "c.toml")
        assert cfg.broker.client_secret == "from-toml"


class TestNotify:
    def test_notify_omitted_yields_none(self, tmp_path: Path) -> None:
        cfg = load_dict(_minimal_raw(), config_path=tmp_path / "c.toml")
        assert cfg.notify is None

    def test_notify_imessage(self, tmp_path: Path) -> None:
        raw = _minimal_raw()
        raw["notify"] = {
            "kind": "imessage",
            "chat_id": "+15555550100",
            "on": ["filled", "rejected"],
        }
        cfg = load_dict(raw, config_path=tmp_path / "c.toml")
        assert cfg.notify is not None
        assert cfg.notify.kind == "imessage"
        assert cfg.notify.chat_id == "+15555550100"
        assert cfg.notify.on == ("filled", "rejected")

    def test_notify_discord(self, tmp_path: Path) -> None:
        raw = _minimal_raw()
        raw["notify"] = {
            "kind": "discord",
            "chat_id": "1234567890",
            "on": ["cap_refused"],
        }
        cfg = load_dict(raw, config_path=tmp_path / "c.toml")
        assert cfg.notify is not None
        assert cfg.notify.kind == "discord"

    def test_invalid_notify_kind(self, tmp_path: Path) -> None:
        raw = _minimal_raw()
        raw["notify"] = {"kind": "slack", "chat_id": "x"}
        with pytest.raises(ConfigError, match="notify.kind"):
            load_dict(raw, config_path=tmp_path / "c.toml")

    def test_invalid_event_name(self, tmp_path: Path) -> None:
        raw = _minimal_raw()
        raw["notify"] = {
            "kind": "imessage",
            "chat_id": "x",
            "on": ["filled", "made_money"],
        }
        with pytest.raises(ConfigError, match="invalid event"):
            load_dict(raw, config_path=tmp_path / "c.toml")


class TestPaths:
    def test_default_config_path_uses_xdg_config(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        path = default_config_path()
        assert "xdg" in str(path)
        assert path.name == "config.toml"
        assert "tasty-mcp" in path.parts

    def test_default_ops_log_path_uses_xdg_state(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdgs"))
        path = default_ops_log_path()
        assert "xdgs" in str(path)
        assert path.name == "ops.jsonl"

"""TOML config loader for tasty-mcp.

Schema:
  ``[broker]``  : env, client_secret, refresh_token, account_number, label
  ``[safety]``  : allow, max_loss, i_understand_and_consent, buffers, bucket
  ``[tool]``    : purpose (optional preamble for tool descriptions)
  ``[notify]``  : kind, chat_id, on (optional notification bridge)

Env-var overrides take precedence over TOML:
  ``TASTY_CLIENT_SECRET``, ``TASTY_REFRESH_TOKEN``, ``TASTY_ACCOUNT_NUMBER``,
  ``TASTY_ENV``.

XDG paths:
  config:    ``$XDG_CONFIG_HOME/tasty-mcp/config.toml``  (default ``~/.config``)
  ops log:   ``$XDG_STATE_HOME/tasty-mcp/ops.jsonl``     (default ``~/.local/state``)

Loader returns a ``Config`` dataclass with structured sub-configs. The
safety section delegates to ``SafetyConfig.from_raw`` so the consent
gate is enforced at load time.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tasty.safety import SafetyConfig


class ConfigError(Exception):
    """Raised at config load when the TOML is malformed or required keys
    are missing. The error message names the offending key.
    """


_VALID_ENVS: frozenset[str] = frozenset({"sandbox", "live"})
_VALID_NOTIFY_KINDS: frozenset[str] = frozenset({"imessage", "discord"})
_VALID_NOTIFY_EVENTS: frozenset[str] = frozenset(
    {"filled", "placed", "rejected", "cap_refused", "modified", "cancelled"}
)


@dataclass(frozen=True)
class BrokerConfig:
    env: str  # "sandbox" | "live"
    client_secret: str
    refresh_token: str
    account_number: str
    label: str

    @property
    def is_sandbox(self) -> bool:
        return self.env == "sandbox"


@dataclass(frozen=True)
class ToolConfig:
    purpose: str = ""


@dataclass(frozen=True)
class NotifyConfig:
    kind: str  # "imessage" | "discord"
    chat_id: str
    on: tuple[str, ...]


@dataclass(frozen=True)
class Config:
    broker: BrokerConfig
    safety: SafetyConfig
    tool: ToolConfig
    notify: NotifyConfig | None
    config_path: Path
    ops_log_path: Path


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def default_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "tasty-mcp" / "config.toml"


def default_ops_log_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local" / "state"
    return root / "tasty-mcp" / "ops.jsonl"


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def load(path: Path | None = None) -> Config:
    """Load + validate. Raises ``ConfigError`` or ``SafetyConfigError``.

    Env-var overrides apply AFTER the TOML is parsed so an operator can
    keep credentials out of TOML and inject them via systemd or `.env`.
    """
    cfg_path = path or default_config_path()
    if not cfg_path.exists():
        raise ConfigError(
            f"config not found at {cfg_path}. Run `tasty init` to create it."
        )
    try:
        raw = tomllib.loads(cfg_path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{cfg_path}: invalid TOML: {e}") from e

    return load_dict(raw, config_path=cfg_path)


def load_dict(raw: dict[str, Any], *, config_path: Path) -> Config:
    """Construct a ``Config`` from an in-memory dict (testable without disk)."""
    broker = _load_broker(raw)
    safety = _load_safety(raw)
    tool = _load_tool(raw)
    notify = _load_notify(raw)
    return Config(
        broker=broker,
        safety=safety,
        tool=tool,
        notify=notify,
        config_path=config_path,
        ops_log_path=default_ops_log_path(),
    )


def _load_broker(raw: dict[str, Any]) -> BrokerConfig:
    if "broker" not in raw:
        raise ConfigError("[broker] section missing")
    section_raw = raw["broker"]
    if not isinstance(section_raw, dict):
        raise ConfigError("[broker] must be a TOML table")
    section: dict[str, Any] = section_raw  # type: ignore[assignment]

    env = os.environ.get("TASTY_ENV") or section.get("env", "sandbox")
    if env not in _VALID_ENVS:
        raise ConfigError(
            f"broker.env must be one of {sorted(_VALID_ENVS)} (got {env!r})"
        )

    client_secret = (
        os.environ.get("TASTY_CLIENT_SECRET")
        or section.get("client_secret", "")
    )
    refresh_token = (
        os.environ.get("TASTY_REFRESH_TOKEN")
        or section.get("refresh_token", "")
    )
    account_number = (
        os.environ.get("TASTY_ACCOUNT_NUMBER")
        or section.get("account_number", "")
    )

    if not client_secret:
        raise ConfigError(
            "broker.client_secret missing (or TASTY_CLIENT_SECRET env var). "
            "Mint at developer.tastytrade.com (sandbox) or "
            "my.tastytrade.com/app.html#/manage/api-access/oauth-applications (live)."
        )
    if not refresh_token:
        raise ConfigError(
            "broker.refresh_token missing (or TASTY_REFRESH_TOKEN env var). "
            "Use the 'Create Grant' button on your OAuth app to mint one."
        )
    if not account_number:
        raise ConfigError(
            "broker.account_number missing (or TASTY_ACCOUNT_NUMBER env var)."
        )

    label = str(section.get("label", "default"))

    return BrokerConfig(
        env=env,
        client_secret=str(client_secret),
        refresh_token=str(refresh_token),
        account_number=str(account_number),
        label=label,
    )


def _load_safety(raw: dict[str, Any]) -> SafetyConfig:
    if "safety" not in raw:
        raise ConfigError("[safety] section missing")
    section_raw = raw["safety"]
    if not isinstance(section_raw, dict):
        raise ConfigError("[safety] must be a TOML table")
    section: dict[str, Any] = section_raw  # type: ignore[assignment]
    return SafetyConfig.from_raw(section)


def _load_tool(raw: dict[str, Any]) -> ToolConfig:
    section_raw = raw.get("tool", {})
    if not isinstance(section_raw, dict):
        raise ConfigError("[tool] must be a TOML table")
    section: dict[str, Any] = section_raw  # type: ignore[assignment]
    purpose = str(section.get("purpose", ""))
    return ToolConfig(purpose=purpose)


def _load_notify(raw: dict[str, Any]) -> NotifyConfig | None:
    section_raw = raw.get("notify")
    if section_raw is None:
        return None
    if not isinstance(section_raw, dict):
        raise ConfigError("[notify] must be a TOML table")
    section: dict[str, Any] = section_raw  # type: ignore[assignment]
    kind = section.get("kind", "")
    if kind not in _VALID_NOTIFY_KINDS:
        raise ConfigError(
            f"notify.kind must be one of {sorted(_VALID_NOTIFY_KINDS)} "
            f"(got {kind!r})"
        )
    chat_id = section.get("chat_id", "")
    if not chat_id:
        raise ConfigError("notify.chat_id missing")
    on_raw = section.get("on", ["filled", "rejected", "cap_refused"])
    if not isinstance(on_raw, list):
        raise ConfigError("notify.on must be a list of event names")
    on_list: list[str] = []
    on_typed: list[Any] = list(on_raw)  # type: ignore[arg-type]
    for ev in on_typed:
        ev_str = str(ev)
        if ev_str not in _VALID_NOTIFY_EVENTS:
            raise ConfigError(
                f"notify.on contains invalid event {ev_str!r}; "
                f"valid: {sorted(_VALID_NOTIFY_EVENTS)}"
            )
        on_list.append(ev_str)
    return NotifyConfig(
        kind=str(kind),
        chat_id=str(chat_id),
        on=tuple(on_list),
    )


__all__ = [
    "BrokerConfig",
    "Config",
    "ConfigError",
    "NotifyConfig",
    "ToolConfig",
    "default_config_path",
    "default_ops_log_path",
    "load",
    "load_dict",
]

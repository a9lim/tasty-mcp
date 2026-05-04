"""Optional notification bridge.

When the ``[notify]`` section is configured, ``maybe_send`` emits a one-line
summary on configured events. Two integration paths:

1. **Discord webhook** (``kind = "discord"``): POST to a webhook URL stored
   in ``chat_id``. Simplest, no plugin dependency.
2. **iMessage** (``kind = "imessage"``): shells to ``osascript`` to send
   via macOS Messages. ``chat_id`` should be the target's phone or
   handle. macOS-only; falls open silently elsewhere.

A notification failure must NEVER block an order or alter the ops log
record. All failures are logged at warn-level only.

Future work: adapter to the rich imessage/discord MCP plugin channels
that already manage allowlists and pairing — see plan's "Known
unknowns" #1.
"""

from __future__ import annotations

import json
import logging
import platform
import subprocess
from decimal import Decimal
from typing import Any

import httpx

from tasty.config import NotifyConfig

log = logging.getLogger(__name__)


_EVENT_BY_RECORD: dict[tuple[bool, bool, bool], str] = {
    # (has_error, rate_limited, broker_response_present) → event tag
    (False, False, True): "filled",
    (True, False, False): "rejected",
    (True, True, False): "rate_limited",
}


def classify_event(rec: dict[str, Any]) -> str:
    """Pick the event name for a record so callers can match against
    ``NotifyConfig.on``.
    """
    error = rec.get("error")
    if error:
        if "max-loss" in str(error).lower() or "cap" in str(error).lower():
            return "cap_refused"
        if rec.get("rate_limited"):
            return "rate_limited"
        return "rejected"
    broker_response = rec.get("broker_response")
    if broker_response:
        # Pickup: cancel/modify don't have a "filled" event per se but we
        # still want to notify.
        tool = rec.get("tool", "")
        if tool == "tasty_cancel":
            return "cancelled"
        if tool == "tasty_modify":
            return "modified"
        return "filled"
    return "placed"


def maybe_send(config: NotifyConfig | None, rec: dict[str, Any]) -> None:
    """Dispatch a notification for ``rec`` if the configured events match.

    No-op when ``config`` is None. Failures fall open (log only).
    """
    if config is None:
        return
    event = classify_event(rec)
    if event not in config.on:
        return

    summary = _format_summary(rec, event)

    try:
        if config.kind == "discord":
            _send_discord_webhook(config.chat_id, summary)
        elif config.kind == "imessage":
            _send_imessage(config.chat_id, summary)
        else:
            log.warning("notify: unknown kind %r — dropping notification", config.kind)
    except Exception as exc:
        # Fall open. The caller should never see notification errors.
        log.warning("notify: dispatch failed (%s): %s", config.kind, exc)


def _format_summary(rec: dict[str, Any], event: str) -> str:
    tool = rec.get("tool", "?")
    requested_raw = rec.get("requested")
    requested: dict[str, Any]
    if isinstance(requested_raw, dict):
        requested = requested_raw  # type: ignore[assignment]
    else:
        requested = {}
    candidate_loss = rec.get("candidate_max_loss", "0")
    used_after = rec.get("max_loss_used_after", "0")
    cap = rec.get("max_loss_cap", "?")
    error = rec.get("error")

    base = f"[tasty-mcp] {event}: {tool}({_compact_args(requested)})"
    if error:
        return f"{base}\n  error: {error}"
    return (
        f"{base}\n"
        f"  candidate_max_loss=${candidate_loss}, "
        f"used_after=${used_after}/${cap}"
    )


def _compact_args(requested: dict[str, Any]) -> str:
    items: list[str] = []
    for k, v in requested.items():
        if v is None:
            continue
        items.append(f"{k}={v}")
    return ", ".join(items)


def _send_discord_webhook(webhook_url: str, content: str) -> None:
    """POST to a Discord webhook. Short timeout so a slow webhook doesn't
    delay an order callback.
    """
    if not webhook_url.startswith(("https://", "http://")):
        raise ValueError(
            "discord notify chat_id must be a webhook URL (starts with https://)"
        )
    with httpx.Client(timeout=5.0) as client:
        resp = client.post(webhook_url, json={"content": content})
        resp.raise_for_status()


def _send_imessage(handle: str, content: str) -> None:
    """Send via macOS Messages by shelling to ``osascript``."""
    if platform.system() != "Darwin":
        log.info("notify: iMessage requested on non-macOS — skipping")
        return
    # Escape the message body for AppleScript: backslashes and double-quotes.
    escaped = content.replace("\\", "\\\\").replace('"', '\\"')
    handle_escaped = handle.replace('"', '\\"')
    script = (
        'tell application "Messages"\n'
        f'  set targetService to 1st service whose service type = iMessage\n'
        f'  set targetBuddy to buddy "{handle_escaped}" of targetService\n'
        f'  send "{escaped}" to targetBuddy\n'
        "end tell"
    )
    try:
        subprocess.run(
            ["osascript", "-e", script],
            check=True,
            capture_output=True,
            timeout=10.0,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"osascript failed (rc={exc.returncode}): {exc.stderr.decode(errors='replace').strip()}"
        ) from exc


__all__ = ["classify_event", "maybe_send"]


# Keep json/Decimal in scope so future formatters can reach for them
# without re-importing — placeholder for v1.5 webhook embed support.
_unused = (json, Decimal)

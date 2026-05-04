"""Interactive setup wizard: ``tasty init``.

Prompts for env (sandbox/live), OAuth credentials, account number,
max-loss cap, and the consent flag if cap > $100. Writes a TOML config
to the XDG path with mode 0600. Then runs ``tasty doctor`` to verify
the credentials reach the configured account.

Skips MCP-client auto-install — that's a separate ``tasty install`` step
the operator can run after setup. Keeping init focused on credentials
+ safety setup.
"""

from __future__ import annotations

import getpass
import os
from decimal import Decimal

from tasty.config import (
    default_config_path,
    default_ops_log_path,
)
from tasty.safety import MAX_LOSS_CONSENT_THRESHOLD


def _prompt(message: str, default: str | None = None) -> str:
    if default is not None:
        full = f"{message} [{default}]: "
    else:
        full = f"{message}: "
    response = input(full).strip()
    if not response and default is not None:
        return default
    return response


def _prompt_secret(message: str) -> str:
    return getpass.getpass(f"{message}: ").strip()


def _prompt_yes_no(message: str, default: bool = False) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    while True:
        response = input(f"{message} {suffix}: ").strip().lower()
        if not response:
            return default
        if response in ("y", "yes"):
            return True
        if response in ("n", "no"):
            return False
        print("  please answer y or n.")


def run() -> int:
    """Entry point — returns exit code."""
    print()
    print("tasty-mcp init wizard")
    print("─" * 40)
    print("This writes config to:")
    print(f"  {default_config_path()}")
    print("Ops log will live at:")
    print(f"  {default_ops_log_path()}")
    print()

    cfg_path = default_config_path()
    if cfg_path.exists():
        if not _prompt_yes_no(
            f"config already exists at {cfg_path}. Overwrite?", default=False
        ):
            print("aborted (existing config preserved).")
            return 1

    # 1. Environment
    print()
    print("Environment — sandbox is free with 15-min-delayed quotes;")
    print("live trades real money. This is BAKED IN — switching requires")
    print("re-running tasty init.")
    while True:
        env = _prompt("  env (sandbox/live)", default="sandbox").lower()
        if env in ("sandbox", "live"):
            break
        print("  must be 'sandbox' or 'live'.")

    # 2. Credentials
    print()
    if env == "sandbox":
        print("Sandbox credentials — mint at developer.tastytrade.com")
    else:
        print("Live credentials — mint at my.tastytrade.com → Manage → API Access → OAuth Applications")
    print("(secrets are not echoed)")
    client_secret = _prompt_secret("  client_secret")
    if not client_secret:
        print("error: client_secret is required.")
        return 2
    refresh_token = _prompt_secret("  refresh_token")
    if not refresh_token:
        print("error: refresh_token is required.")
        return 2
    account_number = _prompt("  account_number")
    if not account_number:
        print("error: account_number is required.")
        return 2
    label = _prompt("  label (free-form, appears in logs)", default="default")

    # 3. Safety
    print()
    print("Safety cap — total potential max-loss across the account.")
    print(f"Default ${MAX_LOSS_CONSENT_THRESHOLD}. Setting higher requires")
    print("explicit consent flag.")
    while True:
        cap_str = _prompt("  max_loss (USD)", default="100")
        try:
            cap = Decimal(cap_str)
            if cap < 0:
                print("  must be >= 0.")
                continue
            break
        except Exception:
            print("  must be a number.")

    consent = False
    if cap > MAX_LOSS_CONSENT_THRESHOLD:
        print()
        print(f"WARNING: max_loss ${cap} > ${MAX_LOSS_CONSENT_THRESHOLD}.")
        print("This requires explicit consent. The agent will be able")
        print(f"to deploy up to ${cap} of your account at risk.")
        consent = _prompt_yes_no("  i_understand_and_consent?", default=False)
        if not consent:
            print("error: cap > 100 without consent — refusing to write config.")
            return 2

    # 4. Write config
    print()
    print(f"Writing config to {cfg_path}...")
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    content = _render_config(
        env=env,
        client_secret=client_secret,
        refresh_token=refresh_token,
        account_number=account_number,
        label=label,
        max_loss=cap,
        consent=consent,
    )
    cfg_path.write_text(content)
    os.chmod(cfg_path, 0o600)

    # Ops log dir
    default_ops_log_path().parent.mkdir(parents=True, exist_ok=True)

    print("  written, mode 0600")

    # 5. Verify with doctor
    print()
    print("Running doctor probe to verify credentials...")
    from tasty.doctor import run as doctor_run

    rc = doctor_run()
    if rc != 0:
        print()
        print("doctor probe failed — config written but the credentials")
        print("don't yet reach the configured account. Edit the config and")
        print("re-run `tasty doctor` once it works.")
        return 3

    print()
    print("─" * 40)
    print("init complete!")
    print()
    print("Next steps:")
    print("  1. tasty install  # auto-install into your MCP client")
    print("  2. Review the [safety] block in:")
    print(f"     {cfg_path}")
    print("  3. Set safety.allow=true when you're ready to enable writes.")
    print("  4. tasty live-smoke  # places + cancels a tiny test order")
    print()
    return 0


def _render_config(
    *,
    env: str,
    client_secret: str,
    refresh_token: str,
    account_number: str,
    label: str,
    max_loss: Decimal,
    consent: bool,
) -> str:
    return f"""# tasty-mcp configuration. Mode 0600. Do not commit.

[broker]
env = {env!r}                 # 'sandbox' or 'live' — baked at init time
client_secret = {client_secret!r}
refresh_token = {refresh_token!r}
account_number = {account_number!r}
label = {label!r}

[safety]
# Master switch — write tools refuse until this is true.
# Edit this AFTER you've confirmed `tasty doctor` reports OK.
allow = false

# Total potential max-loss cap across the account, in USD.
# Setting this > {MAX_LOSS_CONSENT_THRESHOLD} requires i_understand_and_consent = true.
max_loss = {max_loss}
i_understand_and_consent = {str(consent).lower()}

# Conservative buffers for market/stop max-loss math.
market_order_buffer = 0.01
stop_order_buffer = 0.02

# Rate limit for write tools (buy / sell / cancel / modify).
# Default: burst of 20 calls then 1 per minute.
bucket_capacity = 20
refill_seconds = 60

# Warn (log only) when used max-loss exceeds this percent of the cap.
warn_threshold_max_loss_used = 75

[tool]
# Optional operator-authored preamble prepended to all tool descriptions.
# Useful for telling the agent what the account is for.
purpose = ""

# [notify]
# Optional notification bridge — enable by uncommenting + filling in.
# kind = "imessage"  # or "discord"
# chat_id = "..."
# on = ["filled", "rejected", "cap_refused"]
"""


__all__ = ["run"]

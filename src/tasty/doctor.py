"""``tasty doctor`` — connectivity + account-visibility probe.

Read-only. Confirms:
  1. Config loads cleanly.
  2. OAuth session opens with the configured credentials.
  3. The configured account is visible on the session.
  4. Account state can be fetched (balances, positions, working orders).

Exit codes:
  0 = healthy, all checks passed
  1 = config error (missing / malformed)
  2 = auth / network error opening session
  3 = account not visible (most common — sandbox/live mixup)
  4 = account fetch failed (rare — usually transient)
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from tasty.api.base import (
    AccountNotVisibleError,
    BrokerAuthError,
    BrokerError,
    BrokerNetworkError,
)
from tasty.config import Config, ConfigError, load


def run(config_path: Path | None = None) -> int:
    """Entry point — returns exit code."""
    print()
    print("tasty-mcp doctor")
    print("─" * 40)

    # 1. Config
    try:
        cfg = load(config_path) if config_path else load()
    except ConfigError as e:
        print(f"❌ config: {e}")
        return 1

    print(f"✅ config loaded: {cfg.config_path}")
    print(f"   env = {cfg.broker.env}")
    print(f"   account_number = {cfg.broker.account_number}")
    print(f"   safety.max_loss = ${cfg.safety.max_loss}")
    print(f"   safety.allow = {cfg.safety.allow}")
    print()

    # 2-4. Open session, resolve account, fetch state
    try:
        return asyncio.run(_probe_async(cfg))
    except KeyboardInterrupt:
        print("aborted.")
        return 1


async def _probe_async(cfg: Config) -> int:
    # Lazy import — keeps doctor importable in environments where the
    # SDK isn't installed (won't happen with our deps, but defensive).
    from tasty.api.tastytrade import TastytradeBroker

    print(f"opening {cfg.broker.env} session...")
    broker = TastytradeBroker(
        client_secret=cfg.broker.client_secret,
        refresh_token=cfg.broker.refresh_token,
        account_number=cfg.broker.account_number,
        is_sandbox=cfg.broker.is_sandbox,
    )

    try:
        await broker.__aenter__()
    except AccountNotVisibleError as e:
        print()
        print("❌ account not visible:")
        print()
        for line in str(e).splitlines():
            print(f"   {line}")
        return 3
    except BrokerAuthError as e:
        print(f"❌ auth: {e}")
        print()
        print("Common fixes:")
        print("  • Refresh token expired → re-mint at developer.tastytrade.com")
        print("    (sandbox) or my.tastytrade.com → API Access (live).")
        print("  • OAuth grant scopes — need read + trade + openid.")
        return 2
    except BrokerNetworkError as e:
        print(f"❌ network: {e}")
        return 2
    except BrokerError as e:
        print(f"❌ broker: {e}")
        return 2

    print(f"✅ session opened, account {cfg.broker.account_number} visible")

    try:
        try:
            state = await broker.get_state()
        except BrokerError as e:
            print(f"❌ state fetch: {e}")
            print()
            print("This usually means the account exists but the OAuth grant")
            print("doesn't have `read` scope, or (for sandbox) the account")
            print("hasn't been funded yet (developer.tastytrade.com → My")
            print("Account → Reset Account).")
            return 4
    finally:
        await broker.__aexit__(None, None, None)

    print("✅ state fetched")
    print(f"   cash_balance = ${state.cash_balance}")
    print(f"   net_liquidating_value = ${state.net_liquidating_value}")
    print(f"   positions = {len(state.positions)}")
    print(f"   working_orders = {len(state.working_orders)}")
    print()
    print("─" * 40)
    print("all checks passed.")
    print()

    return 0


__all__ = ["run"]

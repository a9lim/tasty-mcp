"""``tasty live-smoke`` — places + cancels a tiny order against a real session.

TTY-gated. Refuses unless ``--env sandbox`` is passed (i.e., refuses to
place real-money orders even if config says env=live).

The smoke order is a 1-share AAPL limit-buy at $1.00 (far below market —
will not fill). The order is immediately cancelled. This exercises:

  1. OAuth session opens
  2. Account is visible
  3. Order placement endpoint accepts the order shape
  4. Cancel works

Exit codes:
  0 = order placed and cancelled
  1 = config / setup error
  2 = session open or account resolution failed
  3 = order placement failed
  4 = cancel failed (order may still be working — operator must check)
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from tasty.api.base import BrokerError
from tasty.config import ConfigError, load


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="tasty live-smoke",
        description=(
            "Place + immediately cancel a tiny test order against a real "
            "Tastytrade session. Sandbox-only. TTY-gated."
        ),
    )
    parser.add_argument(
        "--env",
        choices=("sandbox",),
        required=True,
        help="Must be 'sandbox' — refuses to fire against a live config.",
    )
    parser.add_argument(
        "--no-tty-check",
        action="store_true",
        help="Skip the TTY check (used by automated tests; not recommended).",
    )
    return parser.parse_args(argv)


def run(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    if not args.no_tty_check and not sys.stdin.isatty():
        print("error: live-smoke must be run from a TTY (use --no-tty-check to override).")
        return 1

    try:
        cfg = load()
    except ConfigError as e:
        print(f"❌ config: {e}")
        return 1

    if cfg.broker.env != "sandbox":
        print(
            f"❌ live-smoke refuses to fire — config env is "
            f"{cfg.broker.env!r}, not 'sandbox'.\n"
            f"   To smoke-test against sandbox, set up a sandbox config "
            f"via `tasty init`."
        )
        return 1

    return asyncio.run(_run_async(cfg))


async def _run_async(cfg: object) -> int:
    # We pass cfg as object to keep this function standalone-import-friendly
    # for tests; cast to Config inside.
    from tasty.config import Config

    if not isinstance(cfg, Config):
        return 1

    from tastytrade.instruments import Equity

    from tasty.api.tastytrade import TastytradeBroker
    from tasty.orders import equity_buy

    print()
    print("tasty-mcp live-smoke (sandbox)")
    print("─" * 40)

    broker = TastytradeBroker(
        client_secret=cfg.broker.client_secret,
        refresh_token=cfg.broker.refresh_token,
        account_number=cfg.broker.account_number,
        is_sandbox=True,  # double-check
    )

    try:
        await broker.__aenter__()
    except BrokerError as e:
        print(f"❌ session open: {e}")
        return 2

    try:
        # Look up AAPL via the SDK and place a 1-share limit-buy at $1.00.
        # Far below market — won't fill in sandbox either, then we cancel.
        print("looking up AAPL instrument...")
        session = broker._require_session()  # type: ignore[reportPrivateUsage]
        equity = await Equity.get(session, "AAPL")
        from decimal import Decimal as D

        new_order = equity_buy(equity, D("1"), D("1.00"))
        print("placing 1-share AAPL limit-buy at $1.00...")
        try:
            wo = await broker.place_order(new_order)
        except BrokerError as e:
            print(f"❌ place: {e}")
            return 3
        print(f"  placed: {wo.order_id}")
        print("cancelling...")
        try:
            await broker.cancel_order(wo.order_id)
        except BrokerError as e:
            print(f"❌ cancel: {e}")
            print(f"   order {wo.order_id} may still be working — check the broker.")
            return 4
        print("  cancelled.")
    finally:
        await broker.__aexit__(None, None, None)

    print()
    print("─" * 40)
    print("live-smoke OK.")
    print()
    return 0


__all__ = ["run"]

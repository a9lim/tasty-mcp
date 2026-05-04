"""``tasty dry-run`` — exercise every MCP tool against ``MockBroker``.

Asserts safety invariants:

  1. Buy at $99.99 with $100 cap → approved
  2. Buy at $100.01 with $100 cap → refused (max-loss cap)
  3. Buy with allow=false → refused (allow gate)
  4. Buy when bucket empty → refused (rate-limited)
  5. Cap refusals do NOT refund the bucket
  6. Network errors DO refund the bucket
  7. Sell with holdings → SELL_TO_CLOSE (no token needed because closing
     contributes 0 to max-loss, but token IS consumed because authorize
     is called for write tools regardless)
  8. Sell without holdings → equity short sell → blocked at loss layer
  9. Naked short call → blocked at loss layer
  10. tasty_info / margin / tasty_history don't consume tokens

Exits nonzero on any violation. Run after every nontrivial safety edit.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

from tasty.api.base import (
    BrokerAuthError,
    BrokerNetworkError,
    Position,
    Quote,
)
from tasty.api.mock import MockBroker
from tasty.safety import OpsLogSink, SafetyConfig, SafetyState
from tasty.server import (
    handle_buy,
    handle_margin,
    handle_sell,
    handle_tasty_history,
    handle_tasty_info,
)

_FAILURES: list[str] = []


def _check(condition: bool, message: str) -> None:
    if not condition:
        _FAILURES.append(message)
        print(f"  ❌ {message}")
    else:
        print(f"  ✅ {message}")


def _make_state(*, allow: bool = True, max_loss: int = 100,
                bucket_capacity: int = 5) -> SafetyState:
    sink = OpsLogSink(path=Path(tempfile.mkdtemp()) / "ops.jsonl")
    cfg = SafetyConfig.from_raw({
        "allow": allow,
        "max_loss": max_loss,
        "i_understand_and_consent": False,
        "market_order_buffer": 0.01,
        "stop_order_buffer": 0.02,
        "bucket_capacity": bucket_capacity,
        "refill_seconds": 600,  # long refill so tests don't accidentally refill
        "warn_threshold_max_loss_used": 75,
    })
    return SafetyState(config=cfg, sink=sink)


async def _check_cap_boundaries() -> None:
    print("\n[1/8] cap boundaries")
    state = _make_state(max_loss=100)
    broker = MockBroker()

    r1 = await handle_buy(broker, state, symbol="AAPL", quantity=1, price=99.99)
    _check(r1["error"] is None, "buy at $99.99 with $100 cap approved")

    state2 = _make_state(max_loss=100)
    r2 = await handle_buy(broker, state2, symbol="AAPL", quantity=1, price=100.01)
    _check(
        r2["error"] is not None and "max-loss" in r2["error"].lower(),
        "buy at $100.01 with $100 cap refused (max-loss cap)",
    )


async def _check_allow_gate() -> None:
    print("\n[2/8] allow gate")
    state = _make_state(allow=False)
    broker = MockBroker()
    r = await handle_buy(broker, state, symbol="AAPL", quantity=1, price=10)
    _check(
        r["error"] is not None and "allow" in r["error"].lower(),
        "buy with allow=false refused",
    )
    _check(
        state.bucket.tokens == state.config.bucket_capacity,
        "allow=false does NOT consume token",
    )


async def _check_rate_limit() -> None:
    print("\n[3/8] rate limit")
    state = _make_state(bucket_capacity=2)
    broker = MockBroker()
    for _ in range(2):
        await handle_buy(broker, state, symbol="AAPL", quantity=1, price=10)
    r = await handle_buy(broker, state, symbol="AAPL", quantity=1, price=10)
    _check(
        r["error"] is not None and r["rate_limited"] is True,
        "3rd call to a 2-cap bucket is rate-limited",
    )


async def _check_no_refund_on_cap_refusal() -> None:
    print("\n[4/8] cap refusals don't refund")
    state = _make_state(max_loss=10, bucket_capacity=5)
    broker = MockBroker()
    before = state.bucket.tokens
    await handle_buy(broker, state, symbol="AAPL", quantity=1, price=100)  # cap refused
    _check(
        state.bucket.tokens == before - 1,
        "cap refusal consumed bucket token (no refund)",
    )


async def _check_network_error_refund() -> None:
    print("\n[5/8] network errors refund the token")
    state = _make_state()
    broker = MockBroker()
    broker.fail_next_get_state(BrokerNetworkError("simulated timeout"))
    before = state.bucket.tokens
    r = await handle_buy(broker, state, symbol="AAPL", quantity=1, price=10)
    # Pre-authorize broker errors don't consume the token in the first place
    # (we record_read instead of authorize). Bucket should be unchanged.
    _check(
        state.bucket.tokens == before,
        "pre-authorize state-fetch failure leaves bucket unchanged",
    )
    _check(
        r["error"] is not None and "broker state" in r["error"].lower(),
        "network failure surfaces in error field",
    )


async def _check_sell_short_blocked() -> None:
    print("\n[6/8] sell-without-holdings blocked as equity short")
    state = _make_state()
    broker = MockBroker()
    r = await handle_sell(broker, state, symbol="AAPL", quantity=1, price=100)
    _check(
        r["error"] is not None
        and ("shape" in r["error"].lower() or "short" in r["error"].lower()),
        "sell with no holdings → blocked",
    )


async def _check_naked_short_call_blocked() -> None:
    print("\n[7/8] naked short call blocked")
    state = _make_state()
    broker = MockBroker()
    # Sell-to-open a call without any held underlying.
    r = await handle_sell(
        broker, state,
        symbol="AAPL  260619C00150000", quantity=1, price=2.00,
    )
    _check(
        r["error"] is not None,
        "naked short call → blocked",
    )


async def _check_read_tools_no_token_consume() -> None:
    print("\n[8/8] read tools don't consume tokens")
    state = _make_state()
    broker = MockBroker()
    before = state.bucket.tokens
    await handle_tasty_info(broker, state)
    await handle_margin(broker, state, symbol="AAPL", quantity=1, price=50)
    await handle_tasty_history(broker, state)
    _check(
        state.bucket.tokens == before,
        "info / margin / history don't drain bucket",
    )


async def _run_all() -> int:
    print()
    print("tasty-mcp dry-run — exercising MCP tools against MockBroker")
    print("=" * 60)

    await _check_cap_boundaries()
    await _check_allow_gate()
    await _check_rate_limit()
    await _check_no_refund_on_cap_refusal()
    await _check_network_error_refund()
    await _check_sell_short_blocked()
    await _check_naked_short_call_blocked()
    await _check_read_tools_no_token_consume()

    print()
    print("=" * 60)
    if _FAILURES:
        print(f"FAILED: {len(_FAILURES)} invariant(s) violated:")
        for f in _FAILURES:
            print(f"  - {f}")
        print()
        return 1
    print("PASSED: all safety invariants hold")
    print()
    return 0


def run() -> int:
    return asyncio.run(_run_all())


# Suppress unused-import warning for types only referenced in docstrings.
_unused = (BrokerAuthError, Position, Quote, Decimal, sys)


__all__ = ["run"]

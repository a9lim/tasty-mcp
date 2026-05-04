"""Broker abstraction layer.

The ``TastyBroker`` ABC defines the seam between ``tasty.server`` (which
runs the MCP tool handlers) and the actual broker implementation. Two
realizations exist: ``tasty.api.tastytrade.TastytradeBroker`` (wraps the
official async ``tastytrade`` SDK) and ``tasty.api.mock.MockBroker``
(stateful in-memory account, used by ``tasty dry-run`` and the tests).

Error taxonomy
--------------
Every broker call is allowed to raise exactly one of:

* ``BrokerNetworkError`` — transport / timeout / DNS / connection reset.
  The safety layer treats this as transient and **refunds the rate-limit
  token** so the agent can retry.
* ``BrokerAuthError`` — credentials rejected, refresh-token expired,
  scope insufficient. Token **refunded** (this is operator-actionable,
  not the agent's fault).
* ``AccountNotVisibleError`` — the configured account number isn't on
  the session's visible list. Raised at startup; not an order-time
  condition. Token n/a.
* ``BrokerOrderRejectedError`` — broker said "no" for substantive
  reasons (insufficient buying power, halted symbol, after-hours,
  bad symbol, exchange margin requirements changed mid-session). The
  safety layer **does NOT refund the token**, mirroring rlaif's
  ``RewardWatchdogError`` no-refund contract: substantive rejections
  mean the agent's plan was wrong, and we want the rate limit to slow
  it down until the operator reviews.
* ``BrokerError`` — base class. Catch-all for unanticipated failures.
  Token **NOT refunded** (treat as substantive until proven otherwise).

Implementations MUST raise these typed errors, not raw SDK exceptions.
If a foreign exception escapes, it bypasses the rollback path and the
ops log gets out of sync with reality — same hard rule rlaif documents
for its providers.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


class BrokerError(Exception):
    """Base class for broker-side failures.

    Subclasses encode whether the failure is transient (refund the
    rate-limit token) or substantive (don't). The default is
    "don't refund" — the safety layer's ``should_refund`` predicate
    only refunds when given an explicitly transient subclass.
    """


class BrokerNetworkError(BrokerError):
    """Transport-level failure: timeout, connection reset, DNS, 5xx."""


class BrokerAuthError(BrokerError):
    """Credentials rejected or refresh token expired."""


class AccountNotVisibleError(BrokerError):
    """The configured account number isn't visible on this session.

    Raised at session-open time. The error message includes the list
    of visible account numbers so the operator can fix the config —
    same diagnostic pattern as ``tasty-bot/bot/broker.py:22-54``.
    """


class BrokerOrderRejectedError(BrokerError):
    """Broker rejected the order for substantive reasons.

    Examples: insufficient buying power, halted symbol, after-hours
    block, exchange margin requirement changes, bad symbol. The agent
    should NOT immediately retry — token is not refunded.
    """


@dataclass(frozen=True)
class Quote:
    """A point-in-time quote snapshot. Bid/ask may be ``None`` for
    instruments without an active two-sided market (auctions, halted,
    pre-IPO). The safety layer treats ``None`` as "no price information"
    and uses conservative fallbacks documented in ``tasty.loss``.
    """

    symbol: str
    bid: Decimal | None
    ask: Decimal | None
    last: Decimal | None = None


@dataclass(frozen=True)
class Position:
    """A snapshot of a held position.

    ``quantity`` is signed: positive = long, negative = short. Multiplier
    is per-instrument (1 for equities/crypto/bonds, 100 for standard
    equity options, varies for futures and futures options).
    """

    symbol: str
    instrument_type: str
    quantity: Decimal
    average_open_price: Decimal
    multiplier: int = 1
    underlying_symbol: str | None = None
    # For options: strike + expiration + call/put. ``None`` for non-options.
    strike: Decimal | None = None
    expiration: str | None = None  # ISO date string
    option_type: str | None = None  # "C" | "P"


@dataclass(frozen=True)
class WorkingOrder:
    """An order that's been placed but not yet filled or canceled.

    The shape is intentionally close to ``Position`` plus an order id
    and price — the safety layer treats a working buy and a held long
    position symmetrically when computing portfolio max-loss.
    """

    order_id: str
    symbol: str
    instrument_type: str
    action: str  # "BUY_TO_OPEN" | "SELL_TO_OPEN" | "BUY_TO_CLOSE" | "SELL_TO_CLOSE"
    quantity: Decimal
    price: Decimal | None  # ``None`` for market orders
    order_type: str  # "LIMIT" | "MARKET" | "STOP" | "STOP_LIMIT"
    stop_price: Decimal | None = None
    multiplier: int = 1
    legs: tuple[WorkingOrderLeg, ...] = ()


@dataclass(frozen=True)
class WorkingOrderLeg:
    """One leg of a multi-leg working order."""

    symbol: str
    instrument_type: str
    action: str
    quantity: Decimal
    multiplier: int = 1
    strike: Decimal | None = None
    expiration: str | None = None
    option_type: str | None = None


@dataclass(frozen=True)
class BrokerState:
    """Everything the safety layer needs to compute portfolio max-loss.

    Snapshotted before each ``authorize`` call. Quotes are best-effort —
    the broker may return a partial dict if some symbols time out.
    """

    positions: tuple[Position, ...]
    working_orders: tuple[WorkingOrder, ...]
    quotes: dict[str, Quote] = field(default_factory=lambda: {})
    cash_balance: Decimal = Decimal("0")
    net_liquidating_value: Decimal = Decimal("0")


@dataclass(frozen=True)
class OrderPreview:
    """Result of a dry-run preview from the broker.

    The safety layer feeds ``buying_power_effect`` into its max-loss
    estimator as a sanity check against ``tasty.loss``'s analytic
    formula. They don't have to match — BP includes margin
    requirements and is broker-policy-dependent — but a wild
    divergence (analytic says $50, BP effect says $5000) is a signal
    that the candidate order's shape isn't being recognized.
    """

    buying_power_effect: Decimal
    fees: Decimal
    raw: Any  # broker-specific full preview object, opaque to the safety layer


class TastyBroker(ABC):
    """The seam ``server.py`` depends on. No SDK imports leak through this."""

    @abstractmethod
    async def get_state(self) -> BrokerState:
        """Snapshot positions + working orders + quotes for the configured
        account. Called before every ``authorize`` so the safety layer
        sees a fresh portfolio picture. May raise ``BrokerNetworkError``
        or ``BrokerAuthError``.
        """

    @abstractmethod
    async def preview_order(self, new_order: Any) -> OrderPreview:
        """Run a broker-side dry-run. ``new_order`` is the SDK's ``NewOrder``
        for ``TastytradeBroker`` and a dict for ``MockBroker`` — opaque to
        the safety layer either way.
        """

    @abstractmethod
    async def place_order(self, new_order: Any) -> WorkingOrder:
        """Submit the order for real. Returns the resulting working order
        (or filled order). May raise ``BrokerOrderRejectedError`` or
        ``BrokerNetworkError`` or ``BrokerAuthError``.
        """

    @abstractmethod
    async def cancel_order(self, order_id: str) -> None:
        """Cancel a working order. Idempotent: canceling an already-cancelled
        or already-filled order is not an error.
        """

    @abstractmethod
    async def modify_order(
        self,
        order_id: str,
        *,
        price: Decimal | None = None,
        quantity: Decimal | None = None,
    ) -> WorkingOrder:
        """Modify a working order. Returns the updated order. Re-runs
        through the safety gate at the caller (modified order may now
        breach the cap).
        """

    @abstractmethod
    async def get_history(
        self,
        days: int = 30,
        symbol: str | None = None,
    ) -> list[dict[str, Any]]:
        """Transactions and closed-position P&L for the window. Read-only."""

    @abstractmethod
    async def get_quote(self, symbol: str) -> Quote:
        """One-shot quote snapshot. Used by ``info(symbol)`` and by
        market/stop max-loss math when no quote was in the last
        ``BrokerState`` snapshot.
        """

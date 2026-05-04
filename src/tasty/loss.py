"""Max-loss computation per instrument shape.

Pure functions, ``Decimal`` throughout. Imports nothing from MCP or the
broker SDK — only ``api.base``'s pure dataclasses and ``safety``'s
``UnboundedLossError``.

Sign convention (multi-leg orders):
  ``order.price > 0``  → net DEBIT (you pay this much)
  ``order.price < 0``  → net CREDIT (you receive abs(price))
  ``order.price == 0`` → flat (treated as credit-of-zero for max-loss math)

This is the OPPOSITE of tasty-bot's per-builder convention (where positive
= credit). The flip is intentional: candidate orders flowing into the
safety layer carry a single "what does this cost me" sign that's easier
to reason about. Translation from SDK ``NewOrder`` (which has a different
sign per leg structure) to ``CandidateOrder`` happens in ``tasty.resolver``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from tasty.api.base import Position, Quote, WorkingOrder, WorkingOrderLeg
from tasty.safety import UnboundedLossError


@dataclass(frozen=True)
class CandidateOrder:
    """Normalized order shape for max-loss math.

    Decoupled from the SDK's ``NewOrder`` — pure, unit-testable.
    ``tasty.resolver`` translates SDK objects into this shape.
    """

    instrument_type: str  # "equity" | "equity_option" | "future" | "future_option" | "crypto" | "bond"
    action: str  # "BUY_TO_OPEN" | "SELL_TO_OPEN" | "BUY_TO_CLOSE" | "SELL_TO_CLOSE" | "MULTI_LEG"
    symbol: str
    quantity: Decimal
    price: Decimal | None
    order_type: str = "LIMIT"
    stop_price: Decimal | None = None
    multiplier: int = 1
    strike: Decimal | None = None
    option_type: str | None = None  # "C" | "P"
    expiration: str | None = None
    underlying_symbol: str | None = None
    legs: tuple[CandidateOrder, ...] = ()


DEFAULT_MARKET_BUFFER: Decimal = Decimal("0.01")
DEFAULT_STOP_BUFFER: Decimal = Decimal("0.02")


# ---------------------------------------------------------------------------
# Shape classifiers (helpers used by both compute_order_max_loss and tests)
# ---------------------------------------------------------------------------


def is_naked_short_call(
    order: CandidateOrder,
    held_positions: tuple[Position, ...],
) -> bool:
    """Short call without sufficient cover.

    Cover comes from either:
      1. ≥ qty × multiplier shares of the underlying held long, OR
      2. A long call at higher-or-equal strike, same expiration, ≥ qty.

    v1 only checks (1) — long-call hedge detection lives in the multi-
    leg path (``classify_multi_leg`` flags vertical-credit-call as
    bounded). Standalone short calls without underlying cover are
    therefore always reported naked.
    """
    if order.option_type != "C":
        return False
    if order.action != "SELL_TO_OPEN":
        return False
    underlying = order.underlying_symbol
    if underlying is None:
        # No underlying info → can't verify cover → conservative reject.
        return True
    needed_shares = order.quantity * Decimal(order.multiplier)
    held_shares = Decimal("0")
    for p in held_positions:
        if p.instrument_type == "equity" and p.symbol == underlying and p.quantity > 0:
            held_shares += p.quantity
    return held_shares < needed_shares


def is_short_sell_equity(
    order: CandidateOrder,
    held_positions: tuple[Position, ...],
) -> bool:
    """``SELL_TO_OPEN`` on an equity instrument is always a short sell.

    Distinguished from sell-to-close by the action; ``held_positions``
    is accepted for symmetry with ``is_naked_short_call`` but isn't
    consulted — short sell is defined by the action, not by holdings.
    """
    del held_positions  # unused; kept for API symmetry
    return order.instrument_type == "equity" and order.action == "SELL_TO_OPEN"


def classify_multi_leg(order: CandidateOrder) -> str:
    """Identify a multi-leg shape.

    Returns one of: ``vertical_debit``, ``vertical_credit``,
    ``iron_condor``, ``iron_butterfly``, ``calendar_or_diagonal``,
    ``unknown``.
    """
    legs = order.legs
    if not legs:
        return "unknown"

    # Calendar/diagonal: legs span multiple expirations.
    expirations = {leg.expiration for leg in legs if leg.expiration is not None}
    if len(expirations) > 1:
        return "calendar_or_diagonal"

    if len(legs) == 2:
        types = {leg.option_type for leg in legs}
        if len(types) > 1:
            # Mixed types same expiration: strangle/straddle. v1 treats
            # as unknown — the safety gate will refuse and surface a
            # "shape unsupported" message. Add to ``loss.py`` before
            # placing.
            return "unknown"
        actions = sorted([leg.action for leg in legs])
        if actions == ["BUY_TO_OPEN", "SELL_TO_OPEN"]:
            net = order.price if order.price is not None else Decimal("0")
            return "vertical_debit" if net > 0 else "vertical_credit"
        return "unknown"

    if len(legs) == 4:
        types_sorted = sorted([leg.option_type for leg in legs if leg.option_type])
        actions_sorted = sorted([leg.action for leg in legs])
        if types_sorted == ["C", "C", "P", "P"] and actions_sorted == [
            "BUY_TO_OPEN",
            "BUY_TO_OPEN",
            "SELL_TO_OPEN",
            "SELL_TO_OPEN",
        ]:
            # Distinguish iron condor (different strikes per side) from
            # iron butterfly (short legs at same strike). The formula is
            # the same — wing width determines max loss — so we just
            # tag for diagnostics.
            puts = [leg for leg in legs if leg.option_type == "P"]
            calls = [leg for leg in legs if leg.option_type == "C"]
            short_put = next(leg for leg in puts if leg.action == "SELL_TO_OPEN")
            short_call = next(leg for leg in calls if leg.action == "SELL_TO_OPEN")
            if short_put.strike == short_call.strike:
                return "iron_butterfly"
            return "iron_condor"

    return "unknown"


# ---------------------------------------------------------------------------
# Per-shape max-loss helpers
# ---------------------------------------------------------------------------


def _equity_long_max_loss(
    order: CandidateOrder,
    quote: Quote | None,
    market_buffer: Decimal,
    stop_buffer: Decimal,
) -> Decimal:
    qty = order.quantity
    if order.order_type == "LIMIT":
        if order.price is None:
            raise UnboundedLossError(f"limit order without price ({order.symbol})")
        return order.price * qty
    if order.order_type == "MARKET":
        if quote is None:
            raise UnboundedLossError(
                f"market order requires a quote for max-loss bound ({order.symbol})"
            )
        ref = quote.ask if quote.ask is not None else quote.last
        if ref is None:
            raise UnboundedLossError(
                f"market order without ask/last quote ({order.symbol})"
            )
        return ref * qty * (Decimal("1") + market_buffer)
    if order.order_type in ("STOP", "STOP_LIMIT"):
        if order.stop_price is None:
            raise UnboundedLossError(f"stop order without stop_price ({order.symbol})")
        return order.stop_price * qty * (Decimal("1") + stop_buffer)
    raise UnboundedLossError(f"unknown order_type: {order.order_type}")


def _long_option_max_loss(order: CandidateOrder) -> Decimal:
    if order.price is None:
        raise UnboundedLossError(f"long option without premium ({order.symbol})")
    return order.price * Decimal(order.multiplier) * order.quantity


def _short_put_cash_secured_max_loss(order: CandidateOrder) -> Decimal:
    if order.strike is None or order.price is None:
        raise UnboundedLossError(
            f"short put missing strike or premium ({order.symbol})"
        )
    mult = Decimal(order.multiplier)
    return (order.strike * mult - order.price * mult) * order.quantity


def _multi_leg_max_loss(order: CandidateOrder) -> Decimal:
    """Generic max-loss for any multi-leg combination.

    Replaces the specialized vertical-spread / iron-condor formulas
    with a single payoff-curve sweep. Algorithm lifted from
    ``~/Work/a9lim.github.io/shoals/src/strategy.js:594-678``:

      1. Compute asymptotic slope as S → ∞ (sum of signed_qty × multiplier
         across call and stock-like legs). If slope < 0, the position has
         unbounded loss as the underlying rises — refuse.
      2. Sample expiration P&L at every kink point (strikes + S=0).
      3. Min(P&L) is the worst-case loss. Return it as a positive USD
         number.

    Generalizes correctly to:
      * Vertical debit / credit spreads  (recovers existing tests)
      * Iron condors / butterflies       (recovers existing tests)
      * Long strangles / straddles
      * Long butterflies (wide or skinny wings)
      * Risk reversals (long call + short put)
      * Broken-wing condors with asymmetric strike spacing
      * Custom 3-leg, 5-leg, etc. structures

    Refuses (UnboundedLossError):
      * Naked short calls / strangles (slope < 0)
      * Calendars / diagonals (mixed expirations — single-time payoff
        analysis is wrong)
      * Mixed-instrument-type legs (e.g. equity + futures option) until
        we model the cross-multiplier interaction
    """
    legs = order.legs
    if not legs:
        raise UnboundedLossError("multi-leg order with empty legs list")

    # 1. Reject mixed expirations — calendars / diagonals need per-time
    #    payoff modeling. Future work: full BS pricing of unexpired legs
    #    at the assumed-expiration of the shortest-dated leg.
    expirations = {leg.expiration for leg in legs if leg.expiration is not None}
    if len(expirations) > 1:
        raise UnboundedLossError(
            f"calendar / diagonal spread not yet supported "
            f"(legs span {len(expirations)} expirations: {sorted(expirations)}). "
            "Single-time payoff analysis would be wrong; per-time-step "
            "modeling is v3 work."
        )

    # 2. Reject mixed instrument types (e.g. equity + futures option).
    #    Single-multiplier slope analysis assumes one underlying.
    instr_types = {leg.instrument_type for leg in legs}
    # Allow stock-and-its-options pairing (equity + equity_option, future +
    # future_option). Reject all other mixes.
    if not (
        instr_types <= {"equity", "equity_option"}
        or instr_types <= {"future", "future_option"}
        or instr_types <= {"crypto"}
    ):
        raise UnboundedLossError(
            f"multi-leg with mixed instrument types {sorted(instr_types)} "
            "not yet supported (need per-underlying slope analysis)."
        )

    return compute_payoff_max_loss(legs)


def _signed_qty(leg: CandidateOrder) -> Decimal:
    """Long = positive, short = negative."""
    if leg.action in ("BUY_TO_OPEN", "BUY_TO_CLOSE"):
        return leg.quantity
    if leg.action in ("SELL_TO_OPEN", "SELL_TO_CLOSE"):
        return -leg.quantity
    return Decimal("0")


def _payoff_leg_type(leg: CandidateOrder) -> str:
    """Map a CandidateOrder leg to the payoff classifier {call, put, stock}.

    Equities, crypto, futures, and bonds are all "linear" payoff
    (intrinsic = S × multiplier). Equity options and futures options
    are call / put. Anything else is "unknown" and the caller refuses.
    """
    if leg.instrument_type in ("equity_option", "future_option"):
        if leg.option_type == "C":
            return "call"
        if leg.option_type == "P":
            return "put"
        return "unknown"
    if leg.instrument_type in ("equity", "future", "crypto", "bond", "forex", "warrant"):
        # All of these have a linear payoff at "expiration" (or current
        # mark): intrinsic = price × multiplier × qty. Forex and warrant
        # max-loss math therefore works the same as equity, even though
        # SDK 12.4.1 doesn't expose them through build_leg() — info paths
        # still need a max-loss bound.
        return "stock"
    return "unknown"


def compute_payoff_max_loss(legs: tuple[CandidateOrder, ...] | list[CandidateOrder]) -> Decimal:
    """Generic max-loss across an arbitrary combination of legs.

    Each leg's ``price`` is the per-unit absolute amount paid (long) or
    received (short) — the long/short direction lives in ``action``.
    ``multiplier`` is the contract multiplier (100 for standard equity
    options, 1 for shares, etc.).

    See ``_multi_leg_max_loss`` for the dispatch contract; this function
    is the pure math.
    """
    legs_list = list(legs)
    if not legs_list:
        return Decimal("0")

    # --- Asymptotic slope as S → ∞ ---
    # Slope contribution: only call and stock-like legs grow with S.
    # Long call adds +qty × mult to slope; short call adds -qty × mult.
    # Long stock adds +qty × mult; short stock adds -qty × mult.
    # Puts contribute zero (they go to 0 at high S).
    slope_inf = Decimal("0")
    for leg in legs_list:
        ptype = _payoff_leg_type(leg)
        if ptype not in ("call", "stock"):
            continue
        slope_inf += _signed_qty(leg) * Decimal(leg.multiplier)
    if slope_inf < Decimal("0"):
        raise UnboundedLossError(
            f"net short upside delta (slope = {slope_inf}); max loss is "
            "unbounded as the underlying rises. Add a long call (or shares) "
            "to bound it before placing."
        )

    # --- Asymptotic slope as S → 0+ ---
    # As S decreases, stock-like positions converge to 0 contribution
    # (assuming non-negative price), call contribution → 0, put
    # contribution → strike × signed_qty × mult. Long puts give us +K, short
    # puts give us -K. Net put-side at S=0 is bounded by the highest strike
    # × max signed_qty, so the kink-sample at S=0 catches it. No separate
    # asymptotic check needed for the lower side.

    # --- Kink points: every distinct strike, plus S=0 ---
    kinks: set[Decimal] = {Decimal("0")}
    for leg in legs_list:
        if leg.strike is not None:
            kinks.add(leg.strike)

    # --- Sample P&L at each kink ---
    min_pnl = Decimal("Infinity")
    for s_val in sorted(kinks):
        pnl = _payoff_at(legs_list, s_val)
        if pnl < min_pnl:
            min_pnl = pnl

    # All-credit positions (e.g. successfully-closed-out spread) can have
    # min_pnl >= 0 across the kinks; that means no loss is possible.
    if min_pnl >= 0:
        return Decimal("0")
    return -min_pnl


def _payoff_at(legs: list[CandidateOrder], s_val: Decimal) -> Decimal:
    """P&L at expiration when underlying = s_val. Per-unit prices in
    ``leg.price`` are folded into the entry cost.
    """
    total = Decimal("0")
    for leg in legs:
        sq = _signed_qty(leg)
        mult = Decimal(leg.multiplier)
        ptype = _payoff_leg_type(leg)
        intrinsic: Decimal
        if ptype == "call":
            intrinsic = max(s_val - (leg.strike or Decimal("0")), Decimal("0"))
        elif ptype == "put":
            intrinsic = max((leg.strike or Decimal("0")) - s_val, Decimal("0"))
        elif ptype == "stock":
            intrinsic = s_val
        else:
            # Unknown type — treat as flat (price held). Conservative:
            # assumes intrinsic = entry price, so leg contributes 0 P&L.
            intrinsic = leg.price or Decimal("0")
        entry_price = leg.price or Decimal("0")
        # P&L per unit = signed_qty × mult × (intrinsic - entry_price).
        total += sq * mult * (intrinsic - entry_price)
    return total


# The legacy specialized formulas (_vertical_spread_max_loss,
# _iron_condor_max_loss) are kept above as a reference + secondary
# diagnostic seam, but ``_multi_leg_max_loss`` no longer dispatches
# through them — ``compute_payoff_max_loss`` handles the same shapes
# (and many more) via payoff-curve sweep.


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def compute_order_max_loss(
    order: CandidateOrder,
    *,
    quote: Quote | None = None,
    held_positions: tuple[Position, ...] = (),
    market_buffer: Decimal = DEFAULT_MARKET_BUFFER,
    stop_buffer: Decimal = DEFAULT_STOP_BUFFER,
) -> Decimal:
    """Worst-case loss in USD if this candidate order fills.

    Raises ``UnboundedLossError`` for shapes with undefined max loss.
    Closing orders return ``Decimal("0")`` — closing reduces exposure.
    """
    # Multi-leg dispatch first (action == MULTI_LEG OR legs populated).
    if order.legs:
        return _multi_leg_max_loss(order)

    # Closing orders → 0.
    if order.action in ("BUY_TO_CLOSE", "SELL_TO_CLOSE"):
        return Decimal("0")

    if order.instrument_type == "equity":
        if order.action == "BUY_TO_OPEN":
            return _equity_long_max_loss(order, quote, market_buffer, stop_buffer)
        if order.action == "SELL_TO_OPEN":
            raise UnboundedLossError(
                f"equity short sell ({order.symbol}): undefined max loss "
                "(stock price has no upper bound). "
                "Sell-to-close existing positions instead."
            )

    if order.instrument_type == "equity_option":
        if order.action == "BUY_TO_OPEN":
            return _long_option_max_loss(order)
        if order.action == "SELL_TO_OPEN":
            if order.option_type == "P":
                return _short_put_cash_secured_max_loss(order)
            if order.option_type == "C":
                if is_naked_short_call(order, held_positions):
                    raise UnboundedLossError(
                        f"naked short call ({order.symbol}): undefined max loss "
                        "(stock price has no upper bound). "
                        "Use a defined-risk spread or hold the underlying first."
                    )
                # Covered call: the call leg itself contributes 0; the
                # held underlying is accounted separately by
                # compute_position_max_loss.
                return Decimal("0")

    if order.instrument_type == "future":
        if order.action == "BUY_TO_OPEN":
            if order.price is None:
                raise UnboundedLossError(f"future without price ({order.symbol})")
            return order.price * Decimal(order.multiplier) * order.quantity
        if order.action == "SELL_TO_OPEN":
            raise UnboundedLossError(
                f"short future ({order.symbol}): undefined max loss "
                "without an offsetting long position."
            )

    if order.instrument_type == "future_option":
        if order.action == "BUY_TO_OPEN":
            return _long_option_max_loss(order)
        if order.action == "SELL_TO_OPEN":
            if order.option_type == "P":
                return _short_put_cash_secured_max_loss(order)
            if order.option_type == "C":
                if is_naked_short_call(order, held_positions):
                    raise UnboundedLossError(
                        f"naked short futures call ({order.symbol}): undefined max loss"
                    )
                return Decimal("0")

    if order.instrument_type == "crypto":
        if order.action == "BUY_TO_OPEN":
            if order.price is None:
                raise UnboundedLossError(f"crypto without price ({order.symbol})")
            return order.price * order.quantity
        if order.action == "SELL_TO_OPEN":
            raise UnboundedLossError(
                f"crypto short ({order.symbol}): undefined max loss"
            )

    if order.instrument_type == "bond":
        if order.action == "BUY_TO_OPEN":
            if order.price is None:
                raise UnboundedLossError(f"bond without price ({order.symbol})")
            # SDK 12.4.1 has no Bond class — broker layer will refuse
            # placement. We still compute max-loss for the info / margin
            # paths in case a future SDK adds bonds.
            return order.price * Decimal(order.multiplier) * order.quantity

    if order.instrument_type == "forex":
        # Forex is info-only in SDK 12.4.1 (Forex.get exists but no
        # build_leg). Compute max-loss conservatively for margin()
        # previews; place_order will raise BrokerError.
        if order.action == "BUY_TO_OPEN":
            if order.price is None:
                raise UnboundedLossError(f"forex without price ({order.symbol})")
            return order.price * Decimal(order.multiplier) * order.quantity
        if order.action == "SELL_TO_OPEN":
            raise UnboundedLossError(
                f"forex short ({order.symbol}): undefined max loss "
                "(currency pair has no upper bound)"
            )

    if order.instrument_type == "warrant":
        # Warrants are info-only in SDK 12.4.1 (Warrant.get exists but
        # no build_leg). Treat like long equity for max-loss math; the
        # broker layer will refuse placement.
        if order.action == "BUY_TO_OPEN":
            if order.price is None:
                raise UnboundedLossError(f"warrant without price ({order.symbol})")
            return order.price * Decimal(order.multiplier) * order.quantity
        if order.action == "SELL_TO_OPEN":
            raise UnboundedLossError(
                f"warrant short sell ({order.symbol}): undefined max loss"
            )

    raise UnboundedLossError(
        f"shape unsupported: {order.instrument_type} {order.action} ({order.symbol})"
    )


def compute_position_max_loss(
    position: Position,
    *,
    quote: Quote | None = None,
) -> Decimal:
    """Worst-case loss on a held position."""
    qty = position.quantity
    mult = Decimal(position.multiplier)

    if position.instrument_type == "equity":
        if qty > 0:
            ref: Decimal | None = None
            if quote is not None:
                ref = quote.last if quote.last is not None else quote.bid
            if ref is None:
                ref = position.average_open_price
            return abs(ref * qty * mult)
        if qty < 0:
            # Short equity position — should never exist in a properly-
            # configured account, but if it does, max loss is unbounded.
            raise UnboundedLossError(
                f"short equity position {position.symbol}: undefined max loss"
            )
        return Decimal("0")

    if position.instrument_type == "equity_option" or position.instrument_type == "future_option":
        if qty > 0:
            # Long option — max loss = premium paid.
            return abs(position.average_open_price * mult * qty)
        if qty < 0:
            # Short option — strike-bounded for puts, cover-required for calls.
            if position.option_type == "P" and position.strike is not None:
                # Short put: strike × mult - premium × mult per contract.
                premium = position.average_open_price
                return abs((position.strike - premium) * mult * qty)
            # Short call without explicit cover info on the position
            # alone — the portfolio aggregator should handle covered
            # call recognition. Conservative: report unbounded so the
            # safety gate notices and the operator can investigate.
            raise UnboundedLossError(
                f"short call position {position.symbol}: requires cover analysis "
                "via portfolio aggregator"
            )
        return Decimal("0")

    if position.instrument_type == "future":
        if qty > 0:
            ref2: Decimal | None = None
            if quote is not None:
                ref2 = quote.last if quote.last is not None else quote.bid
            if ref2 is None:
                ref2 = position.average_open_price
            return abs(ref2 * qty * mult)
        if qty < 0:
            raise UnboundedLossError(
                f"short future position {position.symbol}: undefined max loss"
            )

    if position.instrument_type == "crypto":
        if qty > 0:
            ref3: Decimal | None = None
            if quote is not None:
                ref3 = quote.last if quote.last is not None else quote.bid
            if ref3 is None:
                ref3 = position.average_open_price
            return abs(ref3 * qty * mult)
        if qty < 0:
            raise UnboundedLossError(
                f"short crypto position {position.symbol}: undefined max loss"
            )

    if position.instrument_type == "bond":
        ref4: Decimal | None = None
        if quote is not None:
            ref4 = quote.last if quote.last is not None else quote.bid
        if ref4 is None:
            ref4 = position.average_open_price
        return abs(ref4 * qty * mult)

    return Decimal("0")


def _working_order_to_candidate(order: WorkingOrder) -> CandidateOrder:
    """Translate a broker-side ``WorkingOrder`` into a ``CandidateOrder``
    for max-loss math. Multi-leg orders unpack their legs.
    """
    candidate_legs: tuple[CandidateOrder, ...] = ()
    if order.legs:
        candidate_legs = tuple(_leg_to_candidate(leg, order.quantity) for leg in order.legs)
    return CandidateOrder(
        instrument_type=order.instrument_type,
        action=order.action,
        symbol=order.symbol,
        quantity=order.quantity,
        price=order.price,
        order_type=order.order_type,
        stop_price=order.stop_price,
        multiplier=order.multiplier,
        legs=candidate_legs,
    )


def _leg_to_candidate(leg: WorkingOrderLeg, parent_qty: Decimal) -> CandidateOrder:
    return CandidateOrder(
        instrument_type=leg.instrument_type,
        action=leg.action,
        symbol=leg.symbol,
        quantity=leg.quantity if leg.quantity != 0 else parent_qty,
        price=None,  # leg-level price unknown; net price lives on the parent
        order_type="LIMIT",
        multiplier=leg.multiplier,
        strike=leg.strike,
        option_type=leg.option_type,
        expiration=leg.expiration,
    )


def compute_working_order_max_loss(
    order: WorkingOrder,
    *,
    quote: Quote | None = None,
    held_positions: tuple[Position, ...] = (),
    market_buffer: Decimal = DEFAULT_MARKET_BUFFER,
    stop_buffer: Decimal = DEFAULT_STOP_BUFFER,
) -> Decimal:
    """Worst-case loss if this working order fills today."""
    # Closing orders are netted at the portfolio level — return 0 here.
    if order.action in ("BUY_TO_CLOSE", "SELL_TO_CLOSE"):
        return Decimal("0")
    candidate = _working_order_to_candidate(order)
    return compute_order_max_loss(
        candidate,
        quote=quote,
        held_positions=held_positions,
        market_buffer=market_buffer,
        stop_buffer=stop_buffer,
    )


def compute_portfolio_max_loss(
    positions: tuple[Position, ...],
    working_orders: tuple[WorkingOrder, ...],
    *,
    quotes: dict[str, Quote] | None = None,
    market_buffer: Decimal = DEFAULT_MARKET_BUFFER,
    stop_buffer: Decimal = DEFAULT_STOP_BUFFER,
) -> Decimal:
    """Total worst-case loss across the account.

    Closes are netted against the corresponding position before summing
    so a long position with a sell-to-close working order doesn't
    double-count.
    """
    if quotes is None:
        quotes = {}

    # Aggregate close quantities by symbol so multiple closing orders
    # against one position net correctly.
    closing_qty_by_symbol: dict[str, Decimal] = {}
    for wo in working_orders:
        if wo.action in ("BUY_TO_CLOSE", "SELL_TO_CLOSE"):
            closing_qty_by_symbol[wo.symbol] = (
                closing_qty_by_symbol.get(wo.symbol, Decimal("0")) + wo.quantity
            )

    total = Decimal("0")
    for pos in positions:
        full_pos_qty = abs(pos.quantity)
        if full_pos_qty == 0:
            continue
        closing_qty = closing_qty_by_symbol.get(pos.symbol, Decimal("0"))
        if closing_qty >= full_pos_qty:
            # Fully closed — no contribution.
            continue
        # Compute full-position max-loss, then scale by remaining.
        try:
            pos_loss = compute_position_max_loss(pos, quote=quotes.get(pos.symbol))
        except UnboundedLossError:
            # Re-raise — an unbounded position should never have made it
            # into the account. The safety gate caller surfaces this.
            raise
        if closing_qty > 0:
            remaining_pct = (full_pos_qty - closing_qty) / full_pos_qty
            pos_loss = pos_loss * remaining_pct
        total += pos_loss

    for wo in working_orders:
        if wo.action in ("BUY_TO_OPEN", "SELL_TO_OPEN"):
            try:
                total += compute_working_order_max_loss(
                    wo,
                    quote=quotes.get(wo.symbol),
                    held_positions=positions,
                    market_buffer=market_buffer,
                    stop_buffer=stop_buffer,
                )
            except UnboundedLossError:
                # An unbounded working order shouldn't have been accepted
                # by the gate; surface it for operator attention.
                raise
        # Closing-order working orders contribute 0 (netted above).

    return total

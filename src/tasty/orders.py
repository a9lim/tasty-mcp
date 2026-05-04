"""SDK ``NewOrder`` builders + tick-rounding utilities.

Lifted (with adaptation) from ``~/Work/tasty-bot/bot/orders.py``. The
tick-rounding helpers are pure ``Decimal`` math; the order builders take
SDK instrument objects (Equity, Option, Future, FutureOption,
Cryptocurrency) — ``server.py`` and ``api.tastytrade`` resolve the symbol
to the SDK object before calling these.

Sign convention for ``NewOrder.price``:
  positive value → credit (you receive)
  negative value → debit (you pay)

This is the SDK's convention and matches tasty-bot's. ``tasty.loss``
uses the OPPOSITE convention on ``CandidateOrder.price`` (positive=debit)
because "max you can lose" maps more directly to a positive number;
``tasty.resolver`` flips signs at the boundary.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, Decimal
from typing import Any

from tastytrade.order import NewOrder, OrderAction, OrderTimeInForce, OrderType

# ---------------------------------------------------------------------------
# Tick rounding (pure)
# ---------------------------------------------------------------------------


def round_to_tick(
    price: Decimal,
    tick: Decimal,
    rounding: str = ROUND_HALF_EVEN,
) -> Decimal:
    """Round ``price`` to the nearest multiple of ``tick``.

    Use this for prices on instruments with non-cent ticks. ``Decimal``'s
    built-in ``quantize`` only sets the *exponent*, not the multiple, so
    e.g. ``Decimal("1.03").quantize(Decimal("0.05"))`` returns
    ``Decimal("1.03")`` not ``Decimal("1.05")``.

    Brokers reject orders priced off-tick. Always round before submission.

    For credit/debit-aware rounding:
      * Credits (positive price): use ``ROUND_DOWN`` — accept slightly
        less credit for a valid tick; preserves "fair-or-better".
      * Debits (negative price): use ``ROUND_UP`` — pay slightly more to
        fill; ``ROUND_UP`` rounds AWAY from zero, so -0.23 → -0.25.
    """
    if tick <= 0:
        return price
    return (price / tick).quantize(Decimal("1"), rounding=rounding) * tick


def mes_option_tick(price: Decimal) -> Decimal:
    """CME /MES options tick rule: 0.05 below $5.00, 0.25 at-or-above.

    Threshold is on absolute value, not signed price — a debit close at
    -$5.20 is in the 0.25-tick zone, same as a credit at +$5.20.
    """
    return Decimal("0.25") if abs(price) >= Decimal("5") else Decimal("0.05")


def credit_aware_round(price: Decimal, tick: Decimal) -> Decimal:
    """Round preserving the trader's edge: credits down, debits up.

    Equivalent to ``round_to_tick(price, tick, ROUND_DOWN)`` for
    positive prices and ``round_to_tick(price, tick, ROUND_UP)`` for
    negative — but spelled out as a single call so callers don't have
    to remember the mapping.
    """
    if price > 0:
        return round_to_tick(price, tick, ROUND_DOWN)
    return round_to_tick(price, tick, ROUND_UP)


# ---------------------------------------------------------------------------
# Single-leg builders
# ---------------------------------------------------------------------------


def equity_buy(
    equity: Any,
    qty: Decimal,
    price: Decimal,
    *,
    order_type: OrderType = OrderType.LIMIT,
    time_in_force: OrderTimeInForce = OrderTimeInForce.DAY,
    stop_price: Decimal | None = None,
) -> NewOrder:
    """Buy-to-open an equity position. ``price`` is positive USD per share."""
    leg = equity.build_leg(qty, OrderAction.BUY_TO_OPEN)
    # SDK convention: debit is negative price. We're buying, so flip.
    return NewOrder(
        time_in_force=time_in_force,
        order_type=order_type,
        legs=[leg],
        price=-price,
        stop_trigger=stop_price,
    )


def equity_sell_close(
    equity: Any,
    qty: Decimal,
    price: Decimal,
    *,
    order_type: OrderType = OrderType.LIMIT,
    time_in_force: OrderTimeInForce = OrderTimeInForce.DAY,
    stop_price: Decimal | None = None,
) -> NewOrder:
    """Sell-to-close existing equity position. ``price`` is positive credit."""
    leg = equity.build_leg(qty, OrderAction.SELL_TO_CLOSE)
    return NewOrder(
        time_in_force=time_in_force,
        order_type=order_type,
        legs=[leg],
        price=price,
        stop_trigger=stop_price,
    )


def long_call(option: Any, qty: Decimal, premium: Decimal) -> NewOrder:
    """Buy-to-open a call. ``premium`` is positive debit dollars per contract."""
    leg = option.build_leg(qty, OrderAction.BUY_TO_OPEN)
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[leg],
        price=-premium,  # debit
    )


def long_put(option: Any, qty: Decimal, premium: Decimal) -> NewOrder:
    """Buy-to-open a put. ``premium`` is positive debit dollars per contract."""
    leg = option.build_leg(qty, OrderAction.BUY_TO_OPEN)
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[leg],
        price=-premium,
    )


def short_put(option: Any, qty: Decimal, credit: Decimal) -> NewOrder:
    """Cash-secured short put. ``credit`` is positive USD you expect to receive."""
    leg = option.build_leg(qty, OrderAction.SELL_TO_OPEN)
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[leg],
        price=credit,  # positive = credit
    )


def covered_call(option: Any, qty: Decimal, credit: Decimal) -> NewOrder:
    """Sell-to-open a call against held shares. Caller is responsible for
    asserting the cover (held_underlying_qty ≥ qty × 100) — the safety
    layer also checks via ``loss.is_naked_short_call``.
    """
    leg = option.build_leg(qty, OrderAction.SELL_TO_OPEN)
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[leg],
        price=credit,
    )


def close_leg(option: Any, qty: Decimal, is_short: bool, debit: Decimal) -> NewOrder:
    """Close an existing option position. ``debit`` negative to pay,
    positive to receive.
    """
    action = OrderAction.BUY_TO_CLOSE if is_short else OrderAction.SELL_TO_CLOSE
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[option.build_leg(qty, action)],
        price=debit,
    )


# ---------------------------------------------------------------------------
# Multi-leg builders (lifted from tasty-bot)
# ---------------------------------------------------------------------------


def vertical_put_spread(
    long_put_opt: Any,
    short_put_opt: Any,
    qty: Decimal,
    net_credit: Decimal,
) -> NewOrder:
    """Bull put spread: short put nearer-the-money, long put further OTM."""
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[
            short_put_opt.build_leg(qty, OrderAction.SELL_TO_OPEN),
            long_put_opt.build_leg(qty, OrderAction.BUY_TO_OPEN),
        ],
        price=net_credit,
    )


def vertical_call_spread(
    long_call_opt: Any,
    short_call_opt: Any,
    qty: Decimal,
    net_credit: Decimal,
) -> NewOrder:
    """Bear call spread: short call nearer-the-money, long call further OTM."""
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[
            short_call_opt.build_leg(qty, OrderAction.SELL_TO_OPEN),
            long_call_opt.build_leg(qty, OrderAction.BUY_TO_OPEN),
        ],
        price=net_credit,
    )


def short_strangle(
    call_opt: Any,
    put_opt: Any,
    qty: Decimal,
    net_credit: Decimal,
) -> NewOrder:
    """Short strangle: sell OTM call + sell OTM put, same expiration.

    NOTE: undefined max loss on the call side without a hedge — the
    safety gate refuses unhedged short strangles. Provided for
    completeness; pair with long wings for an iron condor.
    """
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[
            call_opt.build_leg(qty, OrderAction.SELL_TO_OPEN),
            put_opt.build_leg(qty, OrderAction.SELL_TO_OPEN),
        ],
        price=net_credit,
    )


def iron_condor(
    short_call: Any,
    long_call_opt: Any,
    short_put_opt: Any,
    long_put_opt: Any,
    qty: Decimal,
    net_credit: Decimal,
) -> NewOrder:
    """Short iron condor: SELL OTM call + BUY further-OTM call + SELL OTM put + BUY further-OTM put.

    Defined risk both sides. ``net_credit`` is positive USD per combo
    you expect to receive. Caller asserts strikes:
    long_put < short_put < short_call < long_call.
    """
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[
            short_call.build_leg(qty, OrderAction.SELL_TO_OPEN),
            long_call_opt.build_leg(qty, OrderAction.BUY_TO_OPEN),
            short_put_opt.build_leg(qty, OrderAction.SELL_TO_OPEN),
            long_put_opt.build_leg(qty, OrderAction.BUY_TO_OPEN),
        ],
        price=net_credit,
    )


def close_complex(
    legs_with_actions: list[tuple[Any, Decimal, OrderAction]],
    net_price: Decimal,
) -> NewOrder:
    """Close a multi-leg complex position as a single order.

    ``legs_with_actions`` is a list of ``(option, qty, action)`` tuples
    where action is ``OrderAction.BUY_TO_CLOSE`` for shorts and
    ``OrderAction.SELL_TO_CLOSE`` for longs.

    Sign on ``net_price`` follows SDK convention: positive = credit you
    receive, negative = debit you pay. For a profitable iron condor
    close, you typically pay a smaller debit than the open credit, so
    ``net_price`` is negative.
    """
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[opt.build_leg(qty, action) for opt, qty, action in legs_with_actions],
        price=net_price,
    )


# ---------------------------------------------------------------------------
# Crypto / future / bond builders (single-leg, mostly thin)
# ---------------------------------------------------------------------------


def crypto_buy(crypto: Any, qty: Decimal, price: Decimal) -> NewOrder:
    """Buy crypto. ``price`` is positive USD per unit."""
    leg = crypto.build_leg(qty, OrderAction.BUY_TO_OPEN)
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[leg],
        price=-price,
    )


def crypto_sell_close(crypto: Any, qty: Decimal, price: Decimal) -> NewOrder:
    leg = crypto.build_leg(qty, OrderAction.SELL_TO_CLOSE)
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[leg],
        price=price,
    )


def future_buy(future: Any, qty: Decimal, price: Decimal) -> NewOrder:
    leg = future.build_leg(qty, OrderAction.BUY_TO_OPEN)
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[leg],
        price=-price,
    )


def future_sell_close(future: Any, qty: Decimal, price: Decimal) -> NewOrder:
    leg = future.build_leg(qty, OrderAction.SELL_TO_CLOSE)
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT,
        legs=[leg],
        price=price,
    )

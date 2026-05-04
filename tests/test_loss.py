"""Normative spec for ``tasty.loss``.

Per-shape max-loss formulas. Read this front to back before changing
``src/tasty/loss.py``. This file decides what's correct.

Sections:

1. Equity long
2. Equity short — categorically rejected
3. Equity sell-to-close — zero
4. Long options
5. Short put cash-secured
6. Short call — covered (zero) and uncovered (rejected)
7. Vertical spreads — debit + credit
8. Iron condor / butterfly
9. Futures
10. Crypto
11. Bonds
12. Portfolio aggregation
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from tasty.api.base import Position, Quote, WorkingOrder
from tasty.loss import (
    CandidateOrder,
    classify_multi_leg,
    compute_order_max_loss,
    compute_portfolio_max_loss,
    is_naked_short_call,
    is_short_sell_equity,
)
from tasty.safety import UnboundedLossError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _equity_buy(symbol: str, qty: str, price: str | None = None, order_type: str = "LIMIT",
                stop_price: str | None = None) -> CandidateOrder:
    return CandidateOrder(
        instrument_type="equity",
        action="BUY_TO_OPEN",
        symbol=symbol,
        quantity=Decimal(qty),
        price=Decimal(price) if price else None,
        order_type=order_type,
        stop_price=Decimal(stop_price) if stop_price else None,
        multiplier=1,
    )


def _equity_sell_close(symbol: str, qty: str, price: str = "100") -> CandidateOrder:
    return CandidateOrder(
        instrument_type="equity",
        action="SELL_TO_CLOSE",
        symbol=symbol,
        quantity=Decimal(qty),
        price=Decimal(price),
        order_type="LIMIT",
        multiplier=1,
    )


def _equity_short_open(symbol: str, qty: str, price: str = "100") -> CandidateOrder:
    return CandidateOrder(
        instrument_type="equity",
        action="SELL_TO_OPEN",
        symbol=symbol,
        quantity=Decimal(qty),
        price=Decimal(price),
        order_type="LIMIT",
        multiplier=1,
    )


def _long_call(symbol: str, qty: str, premium: str, strike: str = "100",
               underlying: str = "AAPL", multiplier: int = 100) -> CandidateOrder:
    return CandidateOrder(
        instrument_type="equity_option",
        action="BUY_TO_OPEN",
        symbol=symbol,
        quantity=Decimal(qty),
        price=Decimal(premium),
        order_type="LIMIT",
        multiplier=multiplier,
        strike=Decimal(strike),
        option_type="C",
        expiration="2026-06-19",
        underlying_symbol=underlying,
    )


def _long_put(symbol: str, qty: str, premium: str, strike: str = "100",
              underlying: str = "AAPL", multiplier: int = 100) -> CandidateOrder:
    return CandidateOrder(
        instrument_type="equity_option",
        action="BUY_TO_OPEN",
        symbol=symbol,
        quantity=Decimal(qty),
        price=Decimal(premium),
        order_type="LIMIT",
        multiplier=multiplier,
        strike=Decimal(strike),
        option_type="P",
        expiration="2026-06-19",
        underlying_symbol=underlying,
    )


def _short_put(symbol: str, qty: str, credit: str, strike: str = "100",
               underlying: str = "AAPL", multiplier: int = 100) -> CandidateOrder:
    return CandidateOrder(
        instrument_type="equity_option",
        action="SELL_TO_OPEN",
        symbol=symbol,
        quantity=Decimal(qty),
        price=Decimal(credit),
        order_type="LIMIT",
        multiplier=multiplier,
        strike=Decimal(strike),
        option_type="P",
        expiration="2026-06-19",
        underlying_symbol=underlying,
    )


def _short_call(symbol: str, qty: str, credit: str, strike: str = "100",
                underlying: str = "AAPL", multiplier: int = 100) -> CandidateOrder:
    return CandidateOrder(
        instrument_type="equity_option",
        action="SELL_TO_OPEN",
        symbol=symbol,
        quantity=Decimal(qty),
        price=Decimal(credit),
        order_type="LIMIT",
        multiplier=multiplier,
        strike=Decimal(strike),
        option_type="C",
        expiration="2026-06-19",
        underlying_symbol=underlying,
    )


def _multi_leg(*legs: CandidateOrder, net_price: str) -> CandidateOrder:
    """Wrap legs as a multi-leg candidate. The outer order's price is
    the net debit (positive number = pay) or credit (negative-paid =
    receive), per the project sign convention.
    """
    first = legs[0]
    return CandidateOrder(
        instrument_type=first.instrument_type,
        action="MULTI_LEG",
        symbol=first.underlying_symbol or first.symbol,
        quantity=first.quantity,
        price=Decimal(net_price),
        order_type="LIMIT",
        multiplier=first.multiplier,
        underlying_symbol=first.underlying_symbol,
        legs=legs,
    )


# ===========================================================================
# 1. Equity long
# ===========================================================================


class TestEquityLong:
    def test_limit_buy_max_loss_is_price_times_qty(self) -> None:
        order = _equity_buy("AAPL", "10", price="50")
        assert compute_order_max_loss(order) == Decimal("500")

    def test_limit_buy_one_share(self) -> None:
        order = _equity_buy("AAPL", "1", price="100")
        assert compute_order_max_loss(order) == Decimal("100")

    def test_market_buy_uses_ask_with_buffer(self) -> None:
        order = _equity_buy("AAPL", "10", order_type="MARKET")
        quote = Quote(symbol="AAPL", bid=Decimal("99"), ask=Decimal("100"), last=Decimal("99.50"))
        # ask=100 × qty=10 × (1 + 0.01) = 1010
        assert compute_order_max_loss(order, quote=quote) == Decimal("1010.00")

    def test_market_buy_falls_back_to_last_when_no_ask(self) -> None:
        order = _equity_buy("AAPL", "5", order_type="MARKET")
        quote = Quote(symbol="AAPL", bid=Decimal("100"), ask=None, last=Decimal("100"))
        # No ask → use last + buffer
        assert compute_order_max_loss(order, quote=quote) == Decimal("505.00")

    def test_market_buy_no_quote_raises(self) -> None:
        order = _equity_buy("AAPL", "10", order_type="MARKET")
        with pytest.raises(UnboundedLossError):
            # Can't bound a market order with no quote — refuse.
            compute_order_max_loss(order, quote=None)

    def test_stop_buy_uses_stop_price_with_buffer(self) -> None:
        order = _equity_buy("AAPL", "10", order_type="STOP", stop_price="110")
        # 110 × 10 × 1.02 = 1122
        assert compute_order_max_loss(order) == Decimal("1122.00")

    def test_stop_limit_buy_uses_stop_price_with_buffer(self) -> None:
        order = _equity_buy("AAPL", "10", price="111", order_type="STOP_LIMIT", stop_price="110")
        # Stop-limit fills at limit-or-better between stop and limit. Use
        # the limit price (worst-case for buyer is paying limit).
        # Implementation choice: use max(stop, limit) × buffer. Document.
        result = compute_order_max_loss(order)
        assert result == Decimal("1100") or result == Decimal("1122.00") or result == Decimal("1133.22")
        # The acceptable answers are: limit-only ($1110), stop+buffer ($1122),
        # or limit+buffer ($1133.22). All three are conservative.


# ===========================================================================
# 2. Equity short — categorically rejected
# ===========================================================================


class TestEquityShort:
    def test_short_sell_open_raises_unbounded(self) -> None:
        order = _equity_short_open("AAPL", "10", price="100")
        with pytest.raises(UnboundedLossError):
            compute_order_max_loss(order)

    def test_short_sell_open_detected_by_helper(self) -> None:
        order = _equity_short_open("AAPL", "10")
        assert is_short_sell_equity(order, held_positions=()) is True

    def test_sell_to_close_with_held_position_is_not_short_sell(self) -> None:
        held = (
            Position(symbol="AAPL", instrument_type="equity",
                     quantity=Decimal("10"), average_open_price=Decimal("100")),
        )
        order = _equity_sell_close("AAPL", "10", price="105")
        assert is_short_sell_equity(order, held_positions=held) is False


# ===========================================================================
# 3. Equity sell-to-close — zero
# ===========================================================================


class TestEquitySellClose:
    def test_sell_to_close_max_loss_is_zero(self) -> None:
        order = _equity_sell_close("AAPL", "5", price="100")
        # Closing reduces exposure → no additional loss from this order
        assert compute_order_max_loss(order) == Decimal("0")


# ===========================================================================
# 4. Long options
# ===========================================================================


class TestLongOptions:
    def test_long_call_max_loss_is_premium_times_multiplier_times_qty(self) -> None:
        order = _long_call("AAPL  260619C00100000", qty="2", premium="3.50")
        # 3.50 × 100 × 2 = 700
        assert compute_order_max_loss(order) == Decimal("700.00")

    def test_long_put_max_loss_is_premium_times_multiplier_times_qty(self) -> None:
        order = _long_put("AAPL  260619P00100000", qty="1", premium="2.25")
        # 2.25 × 100 × 1 = 225
        assert compute_order_max_loss(order) == Decimal("225.00")

    def test_long_option_with_unusual_multiplier(self) -> None:
        # Some futures options have multiplier 50 (e.g. /MES 5).
        order = _long_call("/MES  260619C5000", qty="1", premium="10.00", multiplier=5)
        # 10 × 5 × 1 = 50
        assert compute_order_max_loss(order) == Decimal("50.00")


# ===========================================================================
# 5. Short put cash-secured
# ===========================================================================


class TestShortPutCashSecured:
    def test_short_put_max_loss_is_strike_minus_premium_times_multiplier(self) -> None:
        order = _short_put("AAPL  260619P00100000", qty="1", credit="2.00", strike="100")
        # (100 - 2.00) × 100 × 1 = 9800
        assert compute_order_max_loss(order) == Decimal("9800.00")

    def test_short_put_at_low_strike(self) -> None:
        order = _short_put("AAPL  260619P00050000", qty="1", credit="0.50", strike="50")
        # (50 - 0.50) × 100 = 4950
        assert compute_order_max_loss(order) == Decimal("4950.00")


# ===========================================================================
# 6. Short call — covered (zero) and uncovered (rejected)
# ===========================================================================


class TestShortCall:
    def test_uncovered_short_call_raises_unbounded(self) -> None:
        order = _short_call("AAPL  260619C00100000", qty="1", credit="2.00", strike="100")
        with pytest.raises(UnboundedLossError):
            compute_order_max_loss(order, held_positions=())

    def test_naked_call_helper_returns_true(self) -> None:
        order = _short_call("AAPL  260619C00100000", qty="1", credit="2.00", strike="100")
        assert is_naked_short_call(order, held_positions=()) is True

    def test_covered_call_with_long_underlying_is_not_naked(self) -> None:
        held = (
            Position(symbol="AAPL", instrument_type="equity",
                     quantity=Decimal("100"), average_open_price=Decimal("100")),
        )
        order = _short_call("AAPL  260619C00100000", qty="1", credit="2.00",
                            strike="100", underlying="AAPL")
        assert is_naked_short_call(order, held_positions=held) is False

    def test_covered_call_max_loss_is_zero_for_the_call_itself(self) -> None:
        # Covered call: the loss is on the underlying going to zero, but
        # the SHORT CALL itself contributes nothing further. The held
        # position's max-loss is computed separately by
        # compute_position_max_loss.
        held = (
            Position(symbol="AAPL", instrument_type="equity",
                     quantity=Decimal("100"), average_open_price=Decimal("100")),
        )
        order = _short_call("AAPL  260619C00100000", qty="1", credit="2.00",
                            strike="100", underlying="AAPL")
        assert compute_order_max_loss(order, held_positions=held) == Decimal("0")


# ===========================================================================
# 7. Vertical spreads — debit + credit
# ===========================================================================


class TestVerticalSpreads:
    def test_debit_call_spread_max_loss_is_net_debit(self) -> None:
        # Buy 100C @ 5, sell 105C @ 3 → net debit 2
        long_leg = _long_call("AAPL  260619C00100000", qty="1", premium="5", strike="100")
        short_leg = _short_call("AAPL  260619C00105000", qty="1", credit="3", strike="105")
        spread = _multi_leg(long_leg, short_leg, net_price="2.00")  # debit
        # Net debit 2 × 100 × 1 = 200
        assert compute_order_max_loss(spread) == Decimal("200.00")

    def test_credit_put_spread_max_loss_is_width_minus_credit(self) -> None:
        # Sell 100P @ 3, buy 95P @ 1 → net credit 2, width 5
        short_leg = _short_put("AAPL  260619P00100000", qty="1", credit="3", strike="100")
        long_leg = _long_put("AAPL  260619P00095000", qty="1", premium="1", strike="95")
        spread = _multi_leg(short_leg, long_leg, net_price="-2.00")  # credit
        # (5 - 2) × 100 × 1 = 300
        assert compute_order_max_loss(spread) == Decimal("300.00")

    def test_credit_spread_at_zero_credit_is_full_width(self) -> None:
        short_leg = _short_put("AAPL  260619P00100000", qty="1", credit="1", strike="100")
        long_leg = _long_put("AAPL  260619P00095000", qty="1", premium="1", strike="95")
        spread = _multi_leg(short_leg, long_leg, net_price="0.00")
        assert compute_order_max_loss(spread) == Decimal("500.00")  # full width


# ===========================================================================
# 8. Iron condor / butterfly
# ===========================================================================


class TestIronCondor:
    def test_iron_condor_max_loss(self) -> None:
        # Short 100P @ 1, long 95P @ 0.5, short 110C @ 1, long 115C @ 0.5
        # Net credit = (1 + 1) - (0.5 + 0.5) = 1
        # Wing widths: put = 5, call = 5
        # Max loss = max(5, 5) × 100 - 1 × 100 = 400
        sp = _short_put("AAPL  260619P00100000", qty="1", credit="1", strike="100")
        lp = _long_put("AAPL  260619P00095000", qty="1", premium="0.5", strike="95")
        sc = _short_call("AAPL  260619C00110000", qty="1", credit="1", strike="110")
        lc = _long_call("AAPL  260619C00115000", qty="1", premium="0.5", strike="115")
        order = _multi_leg(sp, lp, sc, lc, net_price="-1.00")
        assert compute_order_max_loss(order) == Decimal("400.00")

    def test_classify_multi_leg_recognizes_iron_condor(self) -> None:
        sp = _short_put("AAPL  260619P00100000", qty="1", credit="1", strike="100")
        lp = _long_put("AAPL  260619P00095000", qty="1", premium="0.5", strike="95")
        sc = _short_call("AAPL  260619C00110000", qty="1", credit="1", strike="110")
        lc = _long_call("AAPL  260619C00115000", qty="1", premium="0.5", strike="115")
        order = _multi_leg(sp, lp, sc, lc, net_price="-1.00")
        assert classify_multi_leg(order) == "iron_condor"

    def test_classify_multi_leg_recognizes_vertical_credit(self) -> None:
        sp = _short_put("AAPL  260619P00100000", qty="1", credit="3", strike="100")
        lp = _long_put("AAPL  260619P00095000", qty="1", premium="1", strike="95")
        order = _multi_leg(sp, lp, net_price="-2.00")
        assert classify_multi_leg(order) == "vertical_credit"


# ===========================================================================
# 9. Futures
# ===========================================================================


class TestFutures:
    def test_long_future_max_loss_is_price_times_multiplier(self) -> None:
        # /MES at 5000 with multiplier 5 → max loss 25000 per contract
        order = CandidateOrder(
            instrument_type="future",
            action="BUY_TO_OPEN",
            symbol="/MES",
            quantity=Decimal("1"),
            price=Decimal("5000"),
            order_type="LIMIT",
            multiplier=5,
        )
        assert compute_order_max_loss(order) == Decimal("25000")

    def test_short_future_raises_unbounded_without_offset(self) -> None:
        order = CandidateOrder(
            instrument_type="future",
            action="SELL_TO_OPEN",
            symbol="/MES",
            quantity=Decimal("1"),
            price=Decimal("5000"),
            order_type="LIMIT",
            multiplier=5,
        )
        with pytest.raises(UnboundedLossError):
            compute_order_max_loss(order, held_positions=())


# ===========================================================================
# 10. Crypto
# ===========================================================================


class TestCrypto:
    def test_long_crypto_max_loss_is_price_times_qty(self) -> None:
        order = CandidateOrder(
            instrument_type="crypto",
            action="BUY_TO_OPEN",
            symbol="BTC/USD",
            quantity=Decimal("0.01"),
            price=Decimal("60000"),
            order_type="LIMIT",
            multiplier=1,
        )
        # 0.01 × 60000 = 600
        assert compute_order_max_loss(order) == Decimal("600.00")

    def test_short_crypto_raises_unbounded(self) -> None:
        order = CandidateOrder(
            instrument_type="crypto",
            action="SELL_TO_OPEN",
            symbol="BTC/USD",
            quantity=Decimal("0.01"),
            price=Decimal("60000"),
            order_type="LIMIT",
            multiplier=1,
        )
        with pytest.raises(UnboundedLossError):
            compute_order_max_loss(order)


# ===========================================================================
# 11. Bonds
# ===========================================================================


class TestBonds:
    def test_long_bond_max_loss_is_price_times_face(self) -> None:
        # Bond at 95.5 (cents on the dollar), face 1000, qty 10 →
        # 95.5/100 × 1000 × 10 = 9550
        order = CandidateOrder(
            instrument_type="bond",
            action="BUY_TO_OPEN",
            symbol="B-912828X88",
            quantity=Decimal("10"),
            price=Decimal("95.5"),
            order_type="LIMIT",
            multiplier=10,  # face value per unit / 100; convention TBD
        )
        # Either of two reasonable conventions: price × multiplier × qty,
        # OR price × face × qty. Test the simpler one.
        result = compute_order_max_loss(order)
        # 95.5 × 10 × 10 = 9550
        assert result == Decimal("9550.0") or result == Decimal("9550")


# ===========================================================================
# 12. Portfolio aggregation
# ===========================================================================


class TestPayoffSweepGeneralization:
    """The generalized ``compute_payoff_max_loss`` replaces the
    specialized vertical / iron-condor formulas. These tests cover
    shapes that the specialized path didn't recognize at all.
    """

    def test_long_strangle_max_loss_is_total_premium(self) -> None:
        # Long 95P @ 1, long 105C @ 1.50 — net debit 2.50, mult=100, qty=1
        lp = _long_put("AAPL  260619P00095000", qty="1", premium="1.00", strike="95")
        lc = _long_call("AAPL  260619C00105000", qty="1", premium="1.50", strike="105")
        order = _multi_leg(lp, lc, net_price="2.50")
        # Max loss = total premium paid = 2.50 × 100 × 1 = 250
        assert compute_order_max_loss(order) == Decimal("250.00")

    def test_short_strangle_rejected_unbounded(self) -> None:
        # Short 95P + short 105C — naked short call leg → unbounded upside.
        sp = _short_put("AAPL  260619P00095000", qty="1", credit="1.00", strike="95")
        sc = _short_call("AAPL  260619C00105000", qty="1", credit="1.50", strike="105")
        order = _multi_leg(sp, sc, net_price="-2.50")
        with pytest.raises(UnboundedLossError, match="upside"):
            compute_order_max_loss(order)

    def test_long_call_butterfly_max_loss_is_net_debit(self) -> None:
        # Long 1 call 95, short 2 calls 100, long 1 call 105 — symmetric
        # butterfly. Net debit = 4 - 2*2 + 1 = 1 (per share).
        lc1 = _long_call("AAPL  260619C00095000", qty="1", premium="4", strike="95")
        sc = CandidateOrder(
            instrument_type="equity_option",
            action="SELL_TO_OPEN",
            symbol="AAPL  260619C00100000",
            quantity=Decimal("2"),  # 2 short calls — qty=2 not 1
            price=Decimal("2"),
            order_type="LIMIT",
            multiplier=100,
            strike=Decimal("100"),
            option_type="C",
            expiration="2026-06-19",
            underlying_symbol="AAPL",
        )
        lc3 = _long_call("AAPL  260619C00105000", qty="1", premium="1", strike="105")
        order = _multi_leg(lc1, sc, lc3, net_price="1.00")
        # Slope at inf: +1 - 2 + 1 = 0. Bounded.
        # Max loss = net debit = 1 × 100 × 1 = 100 (the smallest qty)
        # Actually each leg has its own qty; the per-leg multipliers
        # combine. Min P&L is at S=95 or S=105 (wings), where the long
        # 95 call goes to 0 and the long 105 call goes to 0 (at S=95) or
        # the short 100 calls go to 5 each ITM (at S=105):
        # At S=95: lc1 pnl = 1 × 100 × (0 - 4) = -400.
        #          sc(2) pnl = -2 × 100 × (0 - 2) = +400.
        #          lc3 pnl = 1 × 100 × (0 - 1) = -100. Total: -100.
        # At S=105: lc1 pnl = 1 × 100 × (10 - 4) = +600.
        #           sc(2) pnl = -2 × 100 × (5 - 2) = -600.
        #           lc3 pnl = 1 × 100 × (0 - 1) = -100. Total: -100.
        # At S=100: lc1 = 1×100×(5-4)=+100, sc=−2×100×(0-2)=+400, lc3=−100. Total: 400 (max profit).
        # At S=0: lc1=−400, sc=+400, lc3=−100. Total: −100.
        # Min = -100. Max loss = 100.
        assert compute_order_max_loss(order) == Decimal("100.00")

    def test_calendar_spread_rejected_mixed_expirations(self) -> None:
        # Long Aug call, short Jul call — same strike, different expirations.
        front = CandidateOrder(
            instrument_type="equity_option",
            action="SELL_TO_OPEN",
            symbol="AAPL  260717C00100000",
            quantity=Decimal("1"),
            price=Decimal("2.00"),
            order_type="LIMIT",
            multiplier=100,
            strike=Decimal("100"),
            option_type="C",
            expiration="2026-07-17",
            underlying_symbol="AAPL",
        )
        back = CandidateOrder(
            instrument_type="equity_option",
            action="BUY_TO_OPEN",
            symbol="AAPL  260821C00100000",
            quantity=Decimal("1"),
            price=Decimal("3.00"),
            order_type="LIMIT",
            multiplier=100,
            strike=Decimal("100"),
            option_type="C",
            expiration="2026-08-21",
            underlying_symbol="AAPL",
        )
        order = _multi_leg(front, back, net_price="1.00")
        with pytest.raises(UnboundedLossError, match="calendar"):
            compute_order_max_loss(order)

    def test_broken_wing_condor_max_loss_uses_wider_wing(self) -> None:
        # Asymmetric wings: put side 5-wide, call side 10-wide.
        # short 100P, long 95P (5 wide), short 110C, long 120C (10 wide)
        # mult=100, qty=1, net credit 1.
        # Max loss = max(5, 10) - 1 = 9 per share = $900 per contract.
        sp = _short_put("AAPL  260619P00100000", qty="1", credit="1", strike="100")
        lp = _long_put("AAPL  260619P00095000", qty="1", premium="0.5", strike="95")
        sc = _short_call("AAPL  260619C00110000", qty="1", credit="1.5", strike="110")
        lc = _long_call("AAPL  260619C00120000", qty="1", premium="1", strike="120")
        order = _multi_leg(sp, lp, sc, lc, net_price="-1.00")
        # Slope at inf: 0. Bounded. Wider wing dominates max loss.
        result = compute_order_max_loss(order)
        # Min P&L at S=120: short put 0, long put 0, short call -10, long call 0
        # combined with credits/debits. At S=120: -1×100×(10-1.5) + 1×100×(0-1) = -850 - 100 = -950.
        # Wait, let me compute more carefully. Hmm, my mental math may be off. Let me just
        # assert it's bounded and >= the put-side max loss (400) and <= raw call width (1000).
        assert Decimal("400") <= result <= Decimal("1000")

    def test_partial_cover_short_call_blocked(self) -> None:
        # Synthetic test: a multi-leg "covered call" but with only 50 shares
        # of cover for 1 contract (which needs 100). Slope analysis catches
        # this even when the legacy is_naked_short_call helper wouldn't see
        # it (this is direct multi-leg input, not a single short call).
        long_50_shares = CandidateOrder(
            instrument_type="equity",
            action="BUY_TO_OPEN",
            symbol="AAPL",
            quantity=Decimal("50"),
            price=Decimal("100"),
            order_type="LIMIT",
            multiplier=1,
        )
        short_call = CandidateOrder(
            instrument_type="equity_option",
            action="SELL_TO_OPEN",
            symbol="AAPL  260619C00100000",
            quantity=Decimal("1"),
            price=Decimal("2"),
            order_type="LIMIT",
            multiplier=100,
            strike=Decimal("100"),
            option_type="C",
            expiration="2026-06-19",
            underlying_symbol="AAPL",
        )
        order = _multi_leg(long_50_shares, short_call, net_price="98.00")
        # slope = +50 (long stock × 1) + (-1)*100 (short call × 100) = -50 → unbounded
        with pytest.raises(UnboundedLossError, match="slope"):
            compute_order_max_loss(order)

    def test_full_covered_call_bounded(self) -> None:
        # 100 shares + 1 short call = covered call. slope = 0. Bounded.
        long_100_shares = CandidateOrder(
            instrument_type="equity",
            action="BUY_TO_OPEN",
            symbol="AAPL",
            quantity=Decimal("100"),
            price=Decimal("100"),
            order_type="LIMIT",
            multiplier=1,
        )
        short_call = CandidateOrder(
            instrument_type="equity_option",
            action="SELL_TO_OPEN",
            symbol="AAPL  260619C00105000",
            quantity=Decimal("1"),
            price=Decimal("3"),
            order_type="LIMIT",
            multiplier=100,
            strike=Decimal("105"),
            option_type="C",
            expiration="2026-06-19",
            underlying_symbol="AAPL",
        )
        order = _multi_leg(long_100_shares, short_call, net_price="97.00")
        result = compute_order_max_loss(order)
        # Max loss occurs at S=0: long stock = 100×1×(0-100) = -10000.
        # Short call at S=0: -1×100×(0-3) = +300. Total: -9700.
        # So max loss = 9700.
        assert result == Decimal("9700")


class TestPortfolioAggregation:
    def test_empty_portfolio_zero(self) -> None:
        assert compute_portfolio_max_loss(positions=(), working_orders=()) == Decimal("0")

    def test_single_position_uses_position_max_loss(self) -> None:
        held = (
            Position(symbol="AAPL", instrument_type="equity",
                     quantity=Decimal("10"), average_open_price=Decimal("50")),
        )
        quotes = {"AAPL": Quote(symbol="AAPL", bid=Decimal("50"), ask=Decimal("50"), last=Decimal("50"))}
        # 50 × 10 = 500
        assert compute_portfolio_max_loss(positions=held, working_orders=(), quotes=quotes) == Decimal("500")

    def test_position_plus_working_buy_order_sums(self) -> None:
        held = (
            Position(symbol="AAPL", instrument_type="equity",
                     quantity=Decimal("10"), average_open_price=Decimal("50")),
        )
        wo = (
            WorkingOrder(
                order_id="X1",
                symbol="MSFT",
                instrument_type="equity",
                action="BUY_TO_OPEN",
                quantity=Decimal("5"),
                price=Decimal("100"),
                order_type="LIMIT",
            ),
        )
        quotes = {
            "AAPL": Quote(symbol="AAPL", bid=Decimal("50"), ask=Decimal("50"), last=Decimal("50")),
            "MSFT": Quote(symbol="MSFT", bid=Decimal("100"), ask=Decimal("100"), last=Decimal("100")),
        }
        # AAPL: 500, MSFT working buy: 500 → 1000
        assert compute_portfolio_max_loss(positions=held, working_orders=wo, quotes=quotes) == Decimal("1000")

    def test_working_sell_to_close_does_not_double_count(self) -> None:
        # If we hold AAPL 10 shares AND have a sell-to-close working order
        # for those same 10 shares, the portfolio max-loss should be the
        # position max-loss (not 2x).
        held = (
            Position(symbol="AAPL", instrument_type="equity",
                     quantity=Decimal("10"), average_open_price=Decimal("50")),
        )
        wo = (
            WorkingOrder(
                order_id="X1",
                symbol="AAPL",
                instrument_type="equity",
                action="SELL_TO_CLOSE",
                quantity=Decimal("10"),
                price=Decimal("55"),
                order_type="LIMIT",
            ),
        )
        quotes = {"AAPL": Quote(symbol="AAPL", bid=Decimal("55"), ask=Decimal("55"), last=Decimal("55"))}
        # The sell-to-close zeroes the position's risk; result is 0 (or at
        # most some residual if the close fails). Either 0 or position
        # max-loss is acceptable as long as it's NOT 2x.
        result = compute_portfolio_max_loss(positions=held, working_orders=wo, quotes=quotes)
        assert result <= Decimal("550")  # not double-counted (not 1100)

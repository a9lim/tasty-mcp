"""Tests for the broker abstraction layer.

Covers ``api.base`` error taxonomy and ``api.mock.MockBroker`` lifecycle.
The real broker (``api.tastytrade``) gets its own test file in task #5.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from tasty.api.base import (
    AccountNotVisibleError,
    BrokerAuthError,
    BrokerError,
    BrokerNetworkError,
    BrokerOrderRejectedError,
    Position,
    Quote,
)
from tasty.api.mock import MockBroker

# Note: pyproject.toml sets ``asyncio_mode = "auto"``, so async test
# methods are picked up without an explicit marker.


# ---------------------------------------------------------------------------
# Error taxonomy
# ---------------------------------------------------------------------------


class TestErrorTaxonomy:
    def test_specific_errors_are_brokererror_subclasses(self) -> None:
        # The safety layer catches BrokerError; subclasses must inherit.
        for cls in (
            BrokerNetworkError,
            BrokerAuthError,
            BrokerOrderRejectedError,
            AccountNotVisibleError,
        ):
            assert issubclass(cls, BrokerError)

    def test_errors_carry_message(self) -> None:
        e = BrokerOrderRejectedError("insufficient buying power")
        assert "insufficient" in str(e)


# ---------------------------------------------------------------------------
# MockBroker basic lifecycle
# ---------------------------------------------------------------------------


class TestMockBrokerState:
    async def test_empty_state(self) -> None:
        b = MockBroker()
        s = await b.get_state()
        assert s.positions == ()
        assert s.working_orders == ()
        assert s.cash_balance == Decimal("1000")

    async def test_inject_position_appears_in_state(self) -> None:
        b = MockBroker()
        b.inject_position(
            Position(
                symbol="AAPL",
                instrument_type="equity",
                quantity=Decimal("10"),
                average_open_price=Decimal("150"),
            )
        )
        s = await b.get_state()
        assert len(s.positions) == 1
        assert s.positions[0].symbol == "AAPL"

    async def test_set_quote_visible_in_state(self) -> None:
        b = MockBroker()
        b.set_quote(Quote(symbol="AAPL", bid=Decimal("100"), ask=Decimal("101"), last=Decimal("100.5")))
        s = await b.get_state()
        assert "AAPL" in s.quotes

    async def test_nlv_includes_position_market_value(self) -> None:
        b = MockBroker(cash_balance="500")
        b.inject_position(
            Position(
                symbol="AAPL",
                instrument_type="equity",
                quantity=Decimal("10"),
                average_open_price=Decimal("100"),
            )
        )
        b.set_quote(Quote(symbol="AAPL", bid=Decimal("105"), ask=Decimal("106"), last=Decimal("105.5")))
        s = await b.get_state()
        # cash + 10 × 105.5 × 1 = 500 + 1055 = 1555
        assert s.net_liquidating_value == Decimal("1555.0")

    async def test_get_state_can_inject_failure(self) -> None:
        b = MockBroker()
        b.fail_next_get_state(BrokerNetworkError("simulated"))
        with pytest.raises(BrokerNetworkError):
            await b.get_state()
        # After raise, subsequent calls succeed (one-shot).
        s = await b.get_state()
        assert s.positions == ()


# ---------------------------------------------------------------------------
# Place / cancel / modify
# ---------------------------------------------------------------------------


class TestPlaceOrder:
    async def test_place_returns_working_order_with_id(self) -> None:
        b = MockBroker()
        wo = await b.place_order(
            {
                "symbol": "AAPL",
                "instrument_type": "equity",
                "action": "BUY_TO_OPEN",
                "quantity": "5",
                "price": "100",
                "order_type": "LIMIT",
            }
        )
        assert wo.order_id.startswith("M")
        assert wo.symbol == "AAPL"
        assert wo.quantity == Decimal("5")

    async def test_place_appends_to_working_orders(self) -> None:
        b = MockBroker()
        await b.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        s = await b.get_state()
        assert len(s.working_orders) == 1

    async def test_reject_next_raises_rejection(self) -> None:
        b = MockBroker()
        b.reject_next_order("BP exhausted")
        with pytest.raises(BrokerOrderRejectedError, match="BP"):
            await b.place_order(
                {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
            )
        # Subsequent place succeeds (one-shot).
        wo = await b.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        assert wo.order_id

    async def test_unique_order_ids(self) -> None:
        b = MockBroker()
        wo1 = await b.place_order(
            {"symbol": "A", "action": "BUY_TO_OPEN", "quantity": "1", "price": "1"}
        )
        wo2 = await b.place_order(
            {"symbol": "A", "action": "BUY_TO_OPEN", "quantity": "1", "price": "1"}
        )
        assert wo1.order_id != wo2.order_id


class TestCancelOrder:
    async def test_cancel_removes_from_working_orders(self) -> None:
        b = MockBroker()
        wo = await b.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        await b.cancel_order(wo.order_id)
        s = await b.get_state()
        assert s.working_orders == ()

    async def test_cancel_unknown_is_idempotent(self) -> None:
        b = MockBroker()
        # Should not raise — cancel of unknown is a no-op.
        await b.cancel_order("M999")


class TestModifyOrder:
    async def test_modify_updates_price(self) -> None:
        b = MockBroker()
        wo = await b.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        updated = await b.modify_order(wo.order_id, price=Decimal("99"))
        assert updated.price == Decimal("99")
        assert updated.quantity == Decimal("1")  # unchanged

    async def test_modify_updates_quantity(self) -> None:
        b = MockBroker()
        wo = await b.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        updated = await b.modify_order(wo.order_id, quantity=Decimal("3"))
        assert updated.quantity == Decimal("3")
        assert updated.price == Decimal("100")  # unchanged

    async def test_modify_unknown_raises(self) -> None:
        b = MockBroker()
        with pytest.raises(BrokerOrderRejectedError):
            await b.modify_order("M999", price=Decimal("50"))


# ---------------------------------------------------------------------------
# Preview / quote / history
# ---------------------------------------------------------------------------


class TestPreview:
    async def test_preview_returns_buying_power_effect(self) -> None:
        b = MockBroker()
        prev = await b.preview_order(
            {"action": "BUY_TO_OPEN", "quantity": "10", "price": "50",
             "instrument_type": "equity", "multiplier": 1}
        )
        # qty=10 × price=50 × mult=1 = 500
        assert prev.buying_power_effect == Decimal("500")
        assert prev.fees == Decimal("0")

    async def test_preview_options_include_fees(self) -> None:
        b = MockBroker()
        prev = await b.preview_order(
            {"action": "BUY_TO_OPEN", "quantity": "2", "price": "1.50",
             "instrument_type": "equity_option", "multiplier": 100}
        )
        # qty=2 × price=1.50 × mult=100 = 300; fees = 2 × 0.65 = 1.30
        assert prev.buying_power_effect == Decimal("300.00")
        assert prev.fees == Decimal("1.30")

    async def test_preview_close_orders_zero_bp(self) -> None:
        b = MockBroker()
        prev = await b.preview_order(
            {"action": "SELL_TO_CLOSE", "quantity": "5", "price": "100",
             "instrument_type": "equity"}
        )
        assert prev.buying_power_effect == Decimal("0")


class TestQuote:
    async def test_returns_set_quote(self) -> None:
        b = MockBroker()
        b.set_quote(Quote(symbol="AAPL", bid=Decimal("99"), ask=Decimal("101"), last=Decimal("100")))
        q = await b.get_quote("AAPL")
        assert q.bid == Decimal("99")

    async def test_unset_returns_default(self) -> None:
        b = MockBroker()
        q = await b.get_quote("UNKNOWN")
        # Default is 100 flat — tests that need a specific quote should set one
        assert q.bid == Decimal("100")
        assert q.ask == Decimal("100")


class TestHistory:
    async def test_history_records_place(self) -> None:
        b = MockBroker()
        await b.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        hist = await b.get_history()
        assert len(hist) == 1
        assert hist[0]["event"] == "place"

    async def test_history_records_cancel(self) -> None:
        b = MockBroker()
        wo = await b.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        await b.cancel_order(wo.order_id)
        hist = await b.get_history()
        events = [h["event"] for h in hist]
        assert events == ["place", "cancel"]

    async def test_history_records_modify(self) -> None:
        b = MockBroker()
        wo = await b.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        await b.modify_order(wo.order_id, price=Decimal("99"))
        hist = await b.get_history()
        events = [h["event"] for h in hist]
        assert events == ["place", "modify"]

    async def test_history_filters_by_symbol(self) -> None:
        b = MockBroker()
        await b.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        await b.place_order(
            {"symbol": "MSFT", "action": "BUY_TO_OPEN", "quantity": "1", "price": "200"}
        )
        hist = await b.get_history(symbol="AAPL")
        assert len(hist) == 1
        assert hist[0]["symbol"] == "AAPL"

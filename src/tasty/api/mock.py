"""In-memory ``MockBroker`` for tests and ``tasty dry-run``.

Stateful: tracks positions, working orders, cash balance, and a canned
quote book. Mirrors ``TastyBroker``'s async interface verbatim — the
server can swap a ``MockBroker`` in for a ``TastytradeBroker`` without
changing a line of handler code.

Test helpers (``inject_position``, ``inject_quote``, ``reject_next_order``,
``set_quote``) are sync and live alongside the async API. The dry-run
runner uses them to set up scenarios.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any

from tasty.api.base import (
    BrokerOrderRejectedError,
    BrokerState,
    OrderPreview,
    Position,
    Quote,
    TastyBroker,
    WorkingOrder,
)


class MockBroker(TastyBroker):
    """Stateful in-memory broker.

    The contract for ``new_order`` is a dict with these keys (matching
    ``CandidateOrder`` shape, but the mock doesn't import from
    ``tasty.loss`` to keep the dependency one-way):

      symbol, instrument_type, action, quantity, price, order_type,
      stop_price (optional), multiplier (optional), legs (optional).
    """

    def __init__(
        self,
        *,
        cash_balance: Decimal | str | int = "1000",
        quotes: dict[str, Quote] | None = None,
    ) -> None:
        self._positions: list[Position] = []
        self._working_orders: list[WorkingOrder] = []
        self._history: list[dict[str, Any]] = []
        self._cash_balance: Decimal = Decimal(str(cash_balance))
        self._quotes: dict[str, Quote] = dict(quotes) if quotes else {}
        self._next_order_seq: int = 1
        # Test hooks — when set, the next call of the matching kind raises
        # the configured exception class. Mock author flips these from
        # tests; production code never sees them.
        self._reject_next_place: bool = False
        self._raise_on_get_state: BaseException | None = None
        self._raise_on_place: BaseException | None = None

    # ---- Test helpers (sync) ----

    def inject_position(self, position: Position) -> None:
        self._positions.append(position)

    def inject_working_order(self, order: WorkingOrder) -> None:
        self._working_orders.append(order)

    def set_quote(self, quote: Quote) -> None:
        self._quotes[quote.symbol] = quote

    def reject_next_order(self, message: str = "mock: rejection injected") -> None:
        self._raise_on_place = BrokerOrderRejectedError(message)

    def fail_next_get_state(self, exc: BaseException) -> None:
        self._raise_on_get_state = exc

    # ---- TastyBroker interface ----

    async def get_state(self) -> BrokerState:
        if self._raise_on_get_state is not None:
            exc = self._raise_on_get_state
            self._raise_on_get_state = None
            raise exc
        # NLV is cash + sum(market value of positions). Market value uses
        # the canned quote when available, else avg open price.
        positions_mv = Decimal("0")
        for p in self._positions:
            ref: Decimal | None = None
            q = self._quotes.get(p.symbol)
            if q is not None:
                ref = q.last if q.last is not None else q.bid
            if ref is None:
                ref = p.average_open_price
            positions_mv += ref * p.quantity * Decimal(p.multiplier)
        return BrokerState(
            positions=tuple(self._positions),
            working_orders=tuple(self._working_orders),
            quotes=dict(self._quotes),
            cash_balance=self._cash_balance,
            net_liquidating_value=self._cash_balance + positions_mv,
        )

    async def preview_order(self, new_order: Any) -> OrderPreview:
        # Naive BP estimate: notional × multiplier × qty for buys, with a
        # flat $0.65 fee per contract for options. Good enough for mocked
        # tests; the real broker's preview is the source of truth in
        # production.
        bp = self._estimate_bp(new_order)
        is_option = self._field(new_order, "instrument_type", "equity") in (
            "equity_option",
            "future_option",
        )
        qty_raw = self._field(new_order, "quantity", 1)
        try:
            qty = Decimal(str(qty_raw))
        except Exception:
            qty = Decimal("1")
        fees = Decimal("0.65") * qty if is_option else Decimal("0")
        return OrderPreview(
            buying_power_effect=bp,
            fees=fees,
            raw=new_order,
        )

    async def place_order(self, new_order: Any) -> WorkingOrder:
        if self._raise_on_place is not None:
            exc = self._raise_on_place
            self._raise_on_place = None
            raise exc
        if self._reject_next_place:
            self._reject_next_place = False
            raise BrokerOrderRejectedError("mock: pre-armed rejection")
        order_id = f"M{self._next_order_seq:06d}"
        self._next_order_seq += 1
        price_raw = self._field(new_order, "price", None)
        stop_raw = self._field(new_order, "stop_price", None)
        wo = WorkingOrder(
            order_id=order_id,
            symbol=str(self._field(new_order, "symbol", "UNKNOWN")),
            instrument_type=str(self._field(new_order, "instrument_type", "equity")),
            action=str(self._field(new_order, "action", "BUY_TO_OPEN")),
            quantity=Decimal(str(self._field(new_order, "quantity", "1"))),
            price=Decimal(str(price_raw)) if price_raw is not None else None,
            order_type=str(self._field(new_order, "order_type", "LIMIT")),
            stop_price=Decimal(str(stop_raw)) if stop_raw is not None else None,
            multiplier=int(self._field(new_order, "multiplier", 1)),
            legs=(),
        )
        self._working_orders.append(wo)
        self._history.append(
            {
                "event": "place",
                "order_id": order_id,
                "symbol": wo.symbol,
                "action": wo.action,
                "quantity": str(wo.quantity),
                "price": str(wo.price) if wo.price else None,
            }
        )
        return wo

    async def cancel_order(self, order_id: str) -> None:
        # Idempotent — canceling an unknown / already-filled order is fine.
        before = len(self._working_orders)
        self._working_orders = [o for o in self._working_orders if o.order_id != order_id]
        if len(self._working_orders) != before:
            self._history.append({"event": "cancel", "order_id": order_id})

    async def modify_order(
        self,
        order_id: str,
        *,
        price: Decimal | None = None,
        quantity: Decimal | None = None,
    ) -> WorkingOrder:
        for i, o in enumerate(self._working_orders):
            if o.order_id == order_id:
                updated = replace(
                    o,
                    price=price if price is not None else o.price,
                    quantity=quantity if quantity is not None else o.quantity,
                )
                self._working_orders[i] = updated
                self._history.append(
                    {
                        "event": "modify",
                        "order_id": order_id,
                        "new_price": str(updated.price) if updated.price else None,
                        "new_quantity": str(updated.quantity),
                    }
                )
                return updated
        raise BrokerOrderRejectedError(
            f"mock: order {order_id} not in working set"
        )

    async def get_history(
        self,
        days: int = 30,
        symbol: str | None = None,
    ) -> list[dict[str, Any]]:
        del days  # the mock doesn't time-window; tests inject what they need
        if symbol is None:
            return list(self._history)
        return [h for h in self._history if h.get("symbol") == symbol]

    async def get_quote(self, symbol: str) -> Quote:
        if symbol in self._quotes:
            return self._quotes[symbol]
        # Default quote: $100 flat. Tests override via set_quote.
        return Quote(
            symbol=symbol,
            bid=Decimal("100"),
            ask=Decimal("100"),
            last=Decimal("100"),
        )

    # ---- Internals ----

    @staticmethod
    def _field(new_order: Any, key: str, default: Any) -> Any:
        if isinstance(new_order, dict):
            return new_order.get(key, default)  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
        return getattr(new_order, key, default)

    def _estimate_bp(self, new_order: Any) -> Decimal:
        action = str(self._field(new_order, "action", "BUY_TO_OPEN"))
        if action in ("BUY_TO_CLOSE", "SELL_TO_CLOSE"):
            return Decimal("0")
        try:
            qty = Decimal(str(self._field(new_order, "quantity", "1")))
            price_raw = self._field(new_order, "price", None)
            price = Decimal(str(price_raw)) if price_raw is not None else Decimal("100")
            mult = Decimal(str(self._field(new_order, "multiplier", 1)))
        except Exception:
            return Decimal("0")
        return abs(price * mult * qty)

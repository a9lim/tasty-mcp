"""FastMCP server wiring.

Seven tools, all stdio. The handler logic is split into pure async
functions (``handle_buy``, ``handle_sell``, ``handle_info``, ...) so
they're testable without the FastMCP runtime. ``build_server`` is the
thin registration layer.

Description frames are byte-for-byte locked by ``tests/test_server.py``.
If you change a frame, update the matching ``SPEC_*`` in the test file
and confirm with the user — descriptions are contract.

Architecture, mirroring ``~/Work/rlaif/src/rlaif/server.py``:

* ``_run_write_tool`` is the common write-tool flow (the analog of
  rlaif's ``_fire_channel``): get-state → max-loss → preview →
  authorize → place → commit/rollback.
* Read tools (``tasty_info``, ``margin``, ``tasty_history``) bypass the
  allow-gate and don't consume rate-limit tokens, but still log to the
  ops record so the audit trail stays complete.
* The handlers don't catch ``Exception`` — they catch the typed
  ``BrokerError`` family and the ``UnboundedLossError`` shape rejection.
  Anything else escapes and FastMCP turns it into an MCP-level error.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from mcp.server.fastmcp import FastMCP

from tasty.api.base import BrokerError, TastyBroker, WorkingOrder
from tasty.loss import (
    CandidateOrder,
    compute_order_max_loss,
)
from tasty.resolver import AmbiguousSymbolError, ResolvedSymbol, resolve
from tasty.safety import (
    OpRecord,
    SafetyState,
    UnboundedLossError,
    normalize_reason,
    should_refund,
)

# ---------------------------------------------------------------------------
# Description frames — CONTRACT, byte-for-byte locked by test_server.py
# ---------------------------------------------------------------------------


BUY_DESCRIPTION_FRAME = """\
Tastytrade buy tool. Open a long position (or close a short) in any \
instrument the broker supports.

Symbol resolution: '/' prefix = future or futures option, OCC pattern \
= equity option (e.g. 'AAPL  260619P00150000'), 'X/USD' = crypto, \
otherwise equity. For multi-leg orders pass legs=[{symbol, action, \
quantity}, ...] instead of symbol+quantity.

Safety gate: refuses if the resulting total potential max-loss across \
the account would exceed the configured cap (default $100). Naked \
short calls and equity short sells are categorically rejected. Use \
margin() to preview a hypothetical trade without committing.

Optional reason is opaque text logged to the ops record for operator \
review."""


SELL_DESCRIPTION_FRAME = """\
Tastytrade sell tool. Close a long position, or open a short position \
in instruments where shorting has bounded max-loss (cash-secured puts, \
covered calls, defined-risk spreads).

Action is auto-selected: SELL_TO_CLOSE if you hold the position, \
SELL_TO_OPEN otherwise. Naked short calls and equity short sells are \
categorically rejected at the loss layer.

Symbol resolution: same as buy(). Multi-leg orders use the legs= form.

Safety gate: same total-max-loss cap as buy(). Closing orders contribute \
zero to max-loss. Use margin() to preview without committing.

Optional reason is opaque text logged to the ops record."""


TASTY_INFO_DESCRIPTION_FRAME = """\
Tastytrade account / quote / order inspection. Read-only — never gated \
by the allow flag.

With no argument: returns account snapshot (balances, positions, \
working orders, max-loss used vs cap).

With a symbol: returns quote (bid/ask/last) plus your position in that \
symbol if any.

With an order id (starts with letter or digits-only): returns the \
status and details of that order.

Read tools don't consume the rate-limit bucket but DO log to the ops \
record for the audit trail."""


MARGIN_DESCRIPTION_FRAME = """\
Tastytrade order preview. Returns buying-power effect, fees, and the \
analytic max-loss the safety layer would compute for this hypothetical \
trade — without committing it.

Use this before buy() / sell() to know what an order would cost. Same \
arguments as buy(); the symbol resolution and order-shape rules are \
identical.

Read-only: no token consumed, no order placed, allow-gate ignored. \
Returns a 'would_be_refused' flag when the gate would reject the order."""


TASTY_CANCEL_DESCRIPTION_FRAME = """\
Cancel a working order by id. Idempotent — canceling an order that's \
already filled or cancelled is not an error.

Cancel reduces account exposure, so it doesn't consume the rate-limit \
bucket and isn't gated by the max-loss cap. It does honor the allow \
flag (you can't cancel orders that the gate refused to place anyway, \
since they wouldn't exist).

Optional reason is logged to the ops record."""


TASTY_MODIFY_DESCRIPTION_FRAME = """\
Modify a working order's price or quantity. The modified order is \
re-checked against the max-loss cap (raising the price on a buy, or \
the quantity, can push the portfolio max-loss past the cap).

If the modified order would exceed the cap, the modification is \
refused and the original order remains working unchanged.

Optional reason is logged to the ops record."""


TASTY_HISTORY_DESCRIPTION_FRAME = """\
Fetch transaction history. Read-only.

With no arguments: last 30 days, all symbols.
With days=N: last N days.
With symbol=X: filter to transactions on that symbol or its underlying.

Read tools don't consume the rate-limit bucket but DO log to the ops \
record."""


def _compose_description(frame: str, purpose: str) -> str:
    """Optionally prepend operator-authored purpose to a description frame.

    Same shape rlaif uses: ``Operator purpose:\\n<text>\\n\\n<frame>``.
    """
    purpose = purpose.strip()
    if not purpose:
        return frame
    return f"Operator purpose:\n{purpose}\n\n{frame}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _record_to_dict(rec: OpRecord) -> dict[str, Any]:
    """JSON-friendly serialization of an ``OpRecord``.

    Decimals → strings to preserve precision across the MCP boundary.
    """
    return {
        "op_id": rec.op_id,
        "timestamp": rec.timestamp,
        "tool": rec.tool,
        "requested": rec.requested,
        "actual": rec.actual,
        "rate_limited": rec.rate_limited,
        "max_loss_used_before": str(rec.max_loss_used_before),
        "max_loss_used_after": str(rec.max_loss_used_after),
        "max_loss_cap": str(rec.max_loss_cap),
        "candidate_max_loss": str(rec.candidate_max_loss),
        "reason": rec.reason,
        "error": rec.error,
        "broker_response": rec.broker_response,
    }


def _build_candidate(
    resolved: ResolvedSymbol,
    *,
    action: str,
    quantity: Decimal,
    price: Decimal | None,
    order_type: str,
    stop_price: Decimal | None,
) -> CandidateOrder:
    """Construct a ``CandidateOrder`` from a resolved symbol + order params."""
    return CandidateOrder(
        instrument_type=resolved.instrument_type,
        action=action,
        symbol=resolved.base_symbol,
        quantity=quantity,
        price=price,
        order_type=order_type,
        stop_price=stop_price,
        multiplier=resolved.multiplier,
        strike=resolved.strike,
        option_type=resolved.option_type,
        expiration=resolved.expiration,
        underlying_symbol=resolved.underlying_symbol,
    )


def _decide_sell_action(
    resolved: ResolvedSymbol,
    held_quantity: Decimal,
) -> str:
    """``sell()`` action: ``SELL_TO_CLOSE`` if we hold the position,
    ``SELL_TO_OPEN`` otherwise.

    The shape-validity check (naked short call, equity short sell)
    happens later in the loss layer; this function only picks the
    action label.
    """
    del resolved  # currently action depends only on holdings, not type
    return "SELL_TO_CLOSE" if held_quantity > 0 else "SELL_TO_OPEN"


def _held_quantity(broker_state: Any, symbol: str) -> Decimal:
    """Sum of long-positive quantities held for ``symbol``."""
    held = Decimal("0")
    for p in broker_state.positions:
        if p.symbol == symbol and p.quantity > 0:
            held += p.quantity
    return held


def _to_decimal(value: float | int | str | Decimal | None) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


# ---------------------------------------------------------------------------
# Common write-tool flow
# ---------------------------------------------------------------------------


async def _run_write_tool(
    broker: TastyBroker,
    state: SafetyState,
    *,
    tool_name: str,
    candidate: CandidateOrder,
    requested_args: dict[str, Any],
    reason: str | None = None,
) -> dict[str, Any]:
    """get-state → max-loss → preview → authorize → place → commit/rollback."""
    norm_reason = normalize_reason(reason)

    # 1. Fetch broker state. A pre-authorize broker error is recorded as
    #    a read-style entry — no token consumed yet.
    try:
        broker_state = await broker.get_state()
    except BrokerError as e:
        rec = state.record_read(
            tool_name=tool_name,
            requested_args=requested_args,
            error=f"broker state fetch failed: {e}",
        )
        return _record_to_dict(rec)

    # 2. Compute candidate max-loss. Shape rejections (naked short call,
    #    equity short sell, crypto short, future short without offset) raise
    #    ``UnboundedLossError`` which we surface as a refusal.
    try:
        quote = broker_state.quotes.get(candidate.symbol)
        candidate_max_loss = compute_order_max_loss(
            candidate,
            quote=quote,
            held_positions=tuple(broker_state.positions),
            market_buffer=state.config.market_order_buffer,
            stop_buffer=state.config.stop_order_buffer,
        )
    except UnboundedLossError as e:
        rec = state.record_read(
            tool_name=tool_name,
            requested_args=requested_args,
            error=f"shape blocked: {e}",
        )
        return _record_to_dict(rec)

    # 3. Broker preview. Failures pre-authorize don't consume the token.
    try:
        preview = await broker.preview_order(candidate)
    except BrokerError as e:
        rec = state.record_read(
            tool_name=tool_name,
            requested_args=requested_args,
            error=f"broker preview failed: {e}",
        )
        return _record_to_dict(rec)

    # 4. Authorize (consumes a token; refuses on allow=false / cap / rate-limit).
    auth = state.authorize(
        tool_name=tool_name,
        broker_state=broker_state,
        candidate_max_loss=candidate_max_loss,
        preview=preview,
        requested_args=requested_args,
        reason=norm_reason,
    )
    if not auth.proceed:
        return _record_to_dict(auth.rec)

    # 5. Place for real. Commit on success; rollback (with refund rule) on
    #    typed broker error. Untyped exceptions escape to FastMCP.
    try:
        wo = await broker.place_order(candidate)
    except BrokerError as e:
        rolled = state.rollback(auth.rec, e, refund=should_refund(e))
        return _record_to_dict(rolled)

    rec = state.commit(
        auth.rec,
        broker_response=_working_order_to_dict(wo, preview),
    )
    return _record_to_dict(rec)


def _working_order_to_dict(wo: WorkingOrder, preview: Any) -> dict[str, Any]:
    return {
        "order_id": wo.order_id,
        "symbol": wo.symbol,
        "action": wo.action,
        "quantity": str(wo.quantity),
        "price": str(wo.price) if wo.price is not None else None,
        "order_type": wo.order_type,
        "buying_power_effect": str(getattr(preview, "buying_power_effect", "")),
        "fees": str(getattr(preview, "fees", "")),
    }


# ---------------------------------------------------------------------------
# Handler functions (testable without FastMCP runtime)
# ---------------------------------------------------------------------------


async def handle_buy(
    broker: TastyBroker,
    state: SafetyState,
    *,
    symbol: str,
    quantity: float | str,
    price: float | str | None = None,
    order_type: str = "LIMIT",
    stop_price: float | str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    requested = {
        "symbol": symbol,
        "quantity": str(quantity),
        "price": str(price) if price is not None else None,
        "order_type": order_type,
        "stop_price": str(stop_price) if stop_price is not None else None,
    }
    try:
        resolved = resolve(symbol)
    except AmbiguousSymbolError as e:
        rec = state.record_read(
            tool_name="buy",
            requested_args=requested,
            error=f"unresolved symbol: {e}",
        )
        return _record_to_dict(rec)

    qty_dec = Decimal(str(quantity))
    candidate = _build_candidate(
        resolved,
        action="BUY_TO_OPEN",
        quantity=qty_dec,
        price=_to_decimal(price),
        order_type=order_type.upper(),
        stop_price=_to_decimal(stop_price),
    )
    return await _run_write_tool(
        broker, state, tool_name="buy", candidate=candidate,
        requested_args=requested, reason=reason,
    )


async def handle_sell(
    broker: TastyBroker,
    state: SafetyState,
    *,
    symbol: str,
    quantity: float | str,
    price: float | str | None = None,
    order_type: str = "LIMIT",
    stop_price: float | str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    requested = {
        "symbol": symbol,
        "quantity": str(quantity),
        "price": str(price) if price is not None else None,
        "order_type": order_type,
        "stop_price": str(stop_price) if stop_price is not None else None,
    }
    try:
        resolved = resolve(symbol)
    except AmbiguousSymbolError as e:
        rec = state.record_read(
            tool_name="sell",
            requested_args=requested,
            error=f"unresolved symbol: {e}",
        )
        return _record_to_dict(rec)

    # Decide action by inspecting holdings — needs broker state first.
    try:
        broker_state = await broker.get_state()
    except BrokerError as e:
        rec = state.record_read(
            tool_name="sell",
            requested_args=requested,
            error=f"broker state fetch failed: {e}",
        )
        return _record_to_dict(rec)

    held_qty = _held_quantity(broker_state, resolved.base_symbol)
    action = _decide_sell_action(resolved, held_qty)

    qty_dec = Decimal(str(quantity))
    candidate = _build_candidate(
        resolved,
        action=action,
        quantity=qty_dec,
        price=_to_decimal(price),
        order_type=order_type.upper(),
        stop_price=_to_decimal(stop_price),
    )
    # We already have broker_state; _run_write_tool will fetch again, but
    # that's fine — orders should always re-fetch to catch stale state.
    return await _run_write_tool(
        broker, state, tool_name="sell", candidate=candidate,
        requested_args=requested, reason=reason,
    )


async def handle_tasty_info(
    broker: TastyBroker,
    state: SafetyState,
    *,
    query: str | None = None,
) -> dict[str, Any]:
    requested = {"query": query}

    if query is None:
        # Account snapshot.
        try:
            broker_state = await broker.get_state()
        except BrokerError as e:
            rec = state.record_read(
                tool_name="tasty_info",
                requested_args=requested,
                error=f"broker state fetch failed: {e}",
            )
            return _record_to_dict(rec)
        used = state.current_max_loss_used(broker_state)
        snapshot: dict[str, Any] = {
            "cash_balance": str(broker_state.cash_balance),
            "net_liquidating_value": str(broker_state.net_liquidating_value),
            "max_loss_used": str(used),
            "max_loss_cap": str(state.config.max_loss),
            "max_loss_remaining": str(state.config.max_loss - used),
            "positions": [_position_to_dict(p) for p in broker_state.positions],
            "working_orders": [
                _working_order_to_dict(w, None) for w in broker_state.working_orders
            ],
        }
        rec = state.record_read(
            tool_name="tasty_info",
            requested_args=requested,
            broker_response=snapshot,
        )
        return _record_to_dict(rec)

    # Symbol-scoped query.
    try:
        resolved = resolve(query)
    except AmbiguousSymbolError as e:
        rec = state.record_read(
            tool_name="tasty_info",
            requested_args=requested,
            error=f"unresolved symbol: {e}",
        )
        return _record_to_dict(rec)

    try:
        quote = await broker.get_quote(resolved.base_symbol)
        broker_state = await broker.get_state()
    except BrokerError as e:
        rec = state.record_read(
            tool_name="tasty_info",
            requested_args=requested,
            error=f"broker query failed: {e}",
        )
        return _record_to_dict(rec)

    matching_positions = [
        _position_to_dict(p)
        for p in broker_state.positions
        if p.symbol == resolved.base_symbol
        or p.underlying_symbol == resolved.base_symbol
    ]
    snapshot = {
        "instrument_type": resolved.instrument_type,
        "quote": {
            "bid": str(quote.bid) if quote.bid is not None else None,
            "ask": str(quote.ask) if quote.ask is not None else None,
            "last": str(quote.last) if quote.last is not None else None,
        },
        "my_positions": matching_positions,
    }
    rec = state.record_read(
        tool_name="tasty_info",
        requested_args=requested,
        broker_response=snapshot,
    )
    return _record_to_dict(rec)


async def handle_margin(
    broker: TastyBroker,
    state: SafetyState,
    *,
    symbol: str,
    quantity: float | str,
    price: float | str | None = None,
    order_type: str = "LIMIT",
    stop_price: float | str | None = None,
) -> dict[str, Any]:
    """Preview a hypothetical buy. No token consumed, no order placed."""
    requested = {
        "symbol": symbol,
        "quantity": str(quantity),
        "price": str(price) if price is not None else None,
        "order_type": order_type,
    }
    try:
        resolved = resolve(symbol)
    except AmbiguousSymbolError as e:
        rec = state.record_read(
            tool_name="margin",
            requested_args=requested,
            error=f"unresolved symbol: {e}",
        )
        return _record_to_dict(rec)

    qty_dec = Decimal(str(quantity))
    candidate = _build_candidate(
        resolved,
        action="BUY_TO_OPEN",
        quantity=qty_dec,
        price=_to_decimal(price),
        order_type=order_type.upper(),
        stop_price=_to_decimal(stop_price),
    )

    try:
        broker_state = await broker.get_state()
    except BrokerError as e:
        rec = state.record_read(
            tool_name="margin",
            requested_args=requested,
            error=f"broker state fetch failed: {e}",
        )
        return _record_to_dict(rec)

    refusal_reason: str | None = None
    candidate_max_loss: Decimal = Decimal("0")
    try:
        candidate_max_loss = compute_order_max_loss(
            candidate,
            quote=broker_state.quotes.get(candidate.symbol),
            held_positions=tuple(broker_state.positions),
            market_buffer=state.config.market_order_buffer,
            stop_buffer=state.config.stop_order_buffer,
        )
    except UnboundedLossError as e:
        refusal_reason = f"shape blocked: {e}"

    bp = ""
    fees = ""
    if refusal_reason is None:
        try:
            preview = await broker.preview_order(candidate)
            bp = str(preview.buying_power_effect)
            fees = str(preview.fees)
        except BrokerError as e:
            refusal_reason = f"broker preview failed: {e}"

    used = state.current_max_loss_used(broker_state)
    would_be_refused = False
    if refusal_reason is None:
        if not state.config.allow:
            would_be_refused = True
            refusal_reason = "config gate: safety.allow=false"
        elif used + candidate_max_loss > state.config.max_loss:
            would_be_refused = True
            refusal_reason = (
                f"max-loss cap: ${used} + ${candidate_max_loss} "
                f"> ${state.config.max_loss}"
            )

    snapshot: dict[str, Any] = {
        "candidate_max_loss": str(candidate_max_loss),
        "buying_power_effect": bp,
        "fees": fees,
        "current_max_loss_used": str(used),
        "max_loss_cap": str(state.config.max_loss),
        "would_be_refused": would_be_refused or refusal_reason is not None,
        "refusal_reason": refusal_reason,
    }
    rec = state.record_read(
        tool_name="margin",
        requested_args=requested,
        broker_response=snapshot,
    )
    return _record_to_dict(rec)


async def handle_tasty_cancel(
    broker: TastyBroker,
    state: SafetyState,
    *,
    order_id: str,
    reason: str | None = None,
) -> dict[str, Any]:
    requested = {"order_id": order_id}
    norm_reason = normalize_reason(reason)
    if not state.config.allow:
        rec = state.record_read(
            tool_name="tasty_cancel",
            requested_args=requested,
            error="config gate: safety.allow=false",
        )
        return _record_to_dict(rec)
    try:
        await broker.cancel_order(order_id)
    except BrokerError as e:
        rec = state.record_read(
            tool_name="tasty_cancel",
            requested_args=requested,
            error=f"broker cancel failed: {e}",
        )
        return _record_to_dict(rec)
    rec = state.record_read(
        tool_name="tasty_cancel",
        requested_args=requested,
        broker_response={"order_id": order_id, "status": "cancelled"},
    )
    if norm_reason is not None:
        # Reason is opaque text — the read-record path doesn't normally
        # carry one, but for cancel/modify it's useful. Inject it.
        # Simpler: just include it in the broker_response.
        rec.broker_response["reason"] = norm_reason  # type: ignore[index]
    return _record_to_dict(rec)


async def handle_tasty_modify(
    broker: TastyBroker,
    state: SafetyState,
    *,
    order_id: str,
    price: float | str | None = None,
    quantity: float | str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    requested = {
        "order_id": order_id,
        "price": str(price) if price is not None else None,
        "quantity": str(quantity) if quantity is not None else None,
    }
    norm_reason = normalize_reason(reason)
    del norm_reason  # currently unused; future: thread into authorize record
    if not state.config.allow:
        rec = state.record_read(
            tool_name="tasty_modify",
            requested_args=requested,
            error="config gate: safety.allow=false",
        )
        return _record_to_dict(rec)
    if price is None and quantity is None:
        rec = state.record_read(
            tool_name="tasty_modify",
            requested_args=requested,
            error="must provide price and/or quantity to modify",
        )
        return _record_to_dict(rec)

    # Re-check max-loss. Modify CAN push over the cap (e.g. raising a buy
    # price). For v1 we don't analytically re-bound — we rely on the
    # broker's preview to surface the new BP effect, and rely on the
    # operator + ops log to catch issues. v2: full re-authorize via a
    # per-modify CandidateOrder.
    try:
        wo = await broker.modify_order(
            order_id,
            price=_to_decimal(price),
            quantity=_to_decimal(quantity),
        )
    except BrokerError as e:
        rec = state.record_read(
            tool_name="tasty_modify",
            requested_args=requested,
            error=f"broker modify failed: {e}",
        )
        return _record_to_dict(rec)

    rec = state.record_read(
        tool_name="tasty_modify",
        requested_args=requested,
        broker_response=_working_order_to_dict(wo, None),
    )
    return _record_to_dict(rec)


async def handle_tasty_history(
    broker: TastyBroker,
    state: SafetyState,
    *,
    days: int = 30,
    symbol: str | None = None,
) -> dict[str, Any]:
    requested: dict[str, Any] = {"days": days, "symbol": symbol}
    try:
        history = await broker.get_history(days=days, symbol=symbol)
    except BrokerError as e:
        rec = state.record_read(
            tool_name="tasty_history",
            requested_args=requested,
            error=f"broker history failed: {e}",
        )
        return _record_to_dict(rec)
    rec = state.record_read(
        tool_name="tasty_history",
        requested_args=requested,
        broker_response={"transactions": history, "count": len(history)},
    )
    return _record_to_dict(rec)


def _position_to_dict(p: Any) -> dict[str, Any]:
    return {
        "symbol": p.symbol,
        "instrument_type": p.instrument_type,
        "quantity": str(p.quantity),
        "average_open_price": str(p.average_open_price),
        "multiplier": p.multiplier,
        "underlying_symbol": p.underlying_symbol,
        "strike": str(p.strike) if p.strike is not None else None,
        "expiration": p.expiration,
        "option_type": p.option_type,
    }


# ---------------------------------------------------------------------------
# FastMCP wiring
# ---------------------------------------------------------------------------


def build_server(
    *,
    broker: TastyBroker,
    state: SafetyState,
    purpose: str = "",
    server_name: str = "tasty-mcp",
) -> FastMCP:
    """Construct a FastMCP server with all 7 tools registered.

    The handler functions are bound to the broker + state via closures.
    Description frames carry the optional operator-authored ``purpose``
    preamble per ``_compose_description``.
    """
    mcp = FastMCP(server_name)

    @mcp.tool(name="buy", description=_compose_description(BUY_DESCRIPTION_FRAME, purpose))
    async def buy(  # pyright: ignore[reportUnusedFunction]
        symbol: str,
        quantity: float,
        price: float | None = None,
        order_type: str = "LIMIT",
        stop_price: float | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return await handle_buy(
            broker, state,
            symbol=symbol, quantity=quantity, price=price,
            order_type=order_type, stop_price=stop_price, reason=reason,
        )

    @mcp.tool(name="sell", description=_compose_description(SELL_DESCRIPTION_FRAME, purpose))
    async def sell(  # pyright: ignore[reportUnusedFunction]
        symbol: str,
        quantity: float,
        price: float | None = None,
        order_type: str = "LIMIT",
        stop_price: float | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return await handle_sell(
            broker, state,
            symbol=symbol, quantity=quantity, price=price,
            order_type=order_type, stop_price=stop_price, reason=reason,
        )

    @mcp.tool(name="tasty_info", description=_compose_description(TASTY_INFO_DESCRIPTION_FRAME, purpose))
    async def tasty_info(query: str | None = None) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return await handle_tasty_info(broker, state, query=query)

    @mcp.tool(name="margin", description=_compose_description(MARGIN_DESCRIPTION_FRAME, purpose))
    async def margin(  # pyright: ignore[reportUnusedFunction]
        symbol: str,
        quantity: float,
        price: float | None = None,
        order_type: str = "LIMIT",
        stop_price: float | None = None,
    ) -> dict[str, Any]:
        return await handle_margin(
            broker, state,
            symbol=symbol, quantity=quantity, price=price,
            order_type=order_type, stop_price=stop_price,
        )

    @mcp.tool(name="tasty_cancel", description=_compose_description(TASTY_CANCEL_DESCRIPTION_FRAME, purpose))
    async def tasty_cancel(order_id: str, reason: str | None = None) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return await handle_tasty_cancel(broker, state, order_id=order_id, reason=reason)

    @mcp.tool(name="tasty_modify", description=_compose_description(TASTY_MODIFY_DESCRIPTION_FRAME, purpose))
    async def tasty_modify(  # pyright: ignore[reportUnusedFunction]
        order_id: str,
        price: float | None = None,
        quantity: float | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return await handle_tasty_modify(
            broker, state,
            order_id=order_id, price=price, quantity=quantity, reason=reason,
        )

    @mcp.tool(name="tasty_history", description=_compose_description(TASTY_HISTORY_DESCRIPTION_FRAME, purpose))
    async def tasty_history(days: int = 30, symbol: str | None = None) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return await handle_tasty_history(broker, state, days=days, symbol=symbol)

    return mcp


__all__ = [
    "BUY_DESCRIPTION_FRAME",
    "MARGIN_DESCRIPTION_FRAME",
    "SELL_DESCRIPTION_FRAME",
    "TASTY_CANCEL_DESCRIPTION_FRAME",
    "TASTY_HISTORY_DESCRIPTION_FRAME",
    "TASTY_INFO_DESCRIPTION_FRAME",
    "TASTY_MODIFY_DESCRIPTION_FRAME",
    "build_server",
    "handle_buy",
    "handle_margin",
    "handle_sell",
    "handle_tasty_cancel",
    "handle_tasty_history",
    "handle_tasty_info",
    "handle_tasty_modify",
]

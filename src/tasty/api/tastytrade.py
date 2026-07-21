"""Real Tastytrade broker — wraps the official ``tastytrade`` SDK.

Lifts session-management and account-resolution patterns from
``~/Work/tasty-bot/bot/broker.py:11-124``. The error-translation seam
catches every ``TastytradeError`` and maps it onto the
``BrokerError`` taxonomy in ``api.base`` so ``server.py`` only has to
catch the local types.

Sandbox vs live is baked at construction time per the plan's "single env
per config" decision — the ``is_sandbox`` flag selects between
``api.cert.tastyworks.com`` (free 15-min-delayed quotes) and live.

This module imports the SDK at module-load time. The ``MockBroker`` in
``api.mock`` does not, so the safety + loss tests stay decoupled from
the SDK.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any, cast

from tastytrade import Account, DXLinkStreamer, Session
from tastytrade.dxfeed import Quote as DXQuote
from tastytrade.instruments import (
    Cryptocurrency,
    Equity,
    Forex,
    Future,
    FutureOption,
    NestedFutureOptionChain,
    NestedOptionChain,
    Option,
    Warrant,
)
from tastytrade.order import (
    NewOrder,
    OrderAction,
    OrderTimeInForce,
    OrderType,
)
from tastytrade.utils import TastytradeError

from tasty.api.base import (
    AccountNotVisibleError,
    BrokerAuthError,
    BrokerError,
    BrokerNetworkError,
    BrokerOrderRejectedError,
    BrokerState,
    OrderPreview,
    Position,
    Quote,
    TastyBroker,
    WorkingOrder,
)
from tasty.loss import CandidateOrder

# Map our normalized action strings → SDK enum. Used when translating a
# ``CandidateOrder`` into an SDK ``NewOrder`` for preview / place.
_ACTION_MAP: dict[str, OrderAction] = {
    "BUY_TO_OPEN": OrderAction.BUY_TO_OPEN,
    "SELL_TO_OPEN": OrderAction.SELL_TO_OPEN,
    "BUY_TO_CLOSE": OrderAction.BUY_TO_CLOSE,
    "SELL_TO_CLOSE": OrderAction.SELL_TO_CLOSE,
}

_ORDER_TYPE_MAP: dict[str, OrderType] = {
    "LIMIT": OrderType.LIMIT,
    "MARKET": OrderType.MARKET,
    "STOP": OrderType.STOP,
    "STOP_LIMIT": OrderType.STOP_LIMIT,
}

# Live order statuses that mean "still working" — same set as
# tasty-bot/bot/broker.py:161.
_OPEN_STATUSES: frozenset[str] = frozenset({"Live", "Received", "Routed"})


# ---------------------------------------------------------------------------
# Translation helpers (SDK shapes → our dataclasses)
# ---------------------------------------------------------------------------


def _decimal(value: Any) -> Decimal:
    """Best-effort Decimal coercion. None / unparseable → Decimal("0")."""
    if value is None:
        return Decimal("0")
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal("0")


def _translate_position(sdk_pos: Any) -> Position:
    """Translate an SDK ``CurrentPosition`` (or similar) to our ``Position``.

    The SDK's exact class name + field shape varies between minor versions;
    we read by attribute name with ``getattr`` defaults so a v9 → v9.1
    rename doesn't break us.
    """
    qty = _decimal(getattr(sdk_pos, "quantity", 0))
    direction = getattr(sdk_pos, "quantity_direction", "Long")
    if isinstance(direction, str) and direction.lower() == "short":
        qty = -qty

    raw_it = cast(Any, getattr(sdk_pos, "instrument_type", "Equity"))
    instrument_type_str = str(getattr(raw_it, "value", raw_it))
    instrument_type = _normalize_instrument_type(instrument_type_str)

    return Position(
        symbol=str(getattr(sdk_pos, "symbol", "")),
        instrument_type=instrument_type,
        quantity=qty,
        average_open_price=_decimal(getattr(sdk_pos, "average_open_price", 0)),
        multiplier=int(getattr(sdk_pos, "multiplier", 1) or 1),
        underlying_symbol=getattr(sdk_pos, "underlying_symbol", None),
        # The SDK doesn't always carry strike/expiration on positions —
        # they live on the linked instrument. v1 leaves these None and
        # ``loss.compute_position_max_loss`` falls back to conservative
        # bounds for short options.
        strike=_decimal(getattr(sdk_pos, "strike_price", None))
        if getattr(sdk_pos, "strike_price", None) is not None
        else None,
        expiration=getattr(sdk_pos, "expiration_date", None) or None,
        option_type=_translate_option_type(getattr(sdk_pos, "call_or_put", None)),
    )


def _translate_option_type(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).upper()
    if s.startswith("C"):
        return "C"
    if s.startswith("P"):
        return "P"
    return None


def _normalize_instrument_type(raw: str) -> str:
    """Map SDK instrument-type names onto our taxonomy.

    SDK uses "Equity", "Equity Option", "Future", "Future Option",
    "Cryptocurrency", "Bond" (capitalized, sometimes spaced).
    """
    s = raw.strip().lower().replace(" ", "_")
    if s in ("equity", "stock"):
        return "equity"
    if s in ("equity_option", "option"):
        return "equity_option"
    if s == "future":
        return "future"
    if s in ("future_option",):
        return "future_option"
    if s in ("cryptocurrency", "crypto"):
        return "crypto"
    if s == "bond":
        return "bond"
    return s  # pass-through for anything we haven't mapped — caller may not care


def _translate_order(sdk_order: Any) -> WorkingOrder:
    """Translate an SDK ``Order`` (live) into our ``WorkingOrder``.

    Single-leg orders populate top-level fields; multi-leg orders also
    populate ``legs`` for richer max-loss math.
    """
    legs_raw = list(getattr(sdk_order, "legs", []) or [])
    first_leg = legs_raw[0] if legs_raw else None

    # Order-level fields (from the order itself OR the first leg as fallback).
    symbol = str(
        getattr(first_leg, "symbol", None)
        or getattr(sdk_order, "underlying_symbol", "")
        or ""
    )
    instrument_type = _normalize_instrument_type(
        str(
            getattr(first_leg, "instrument_type", None)
            or getattr(sdk_order, "instrument_type", "Equity")
        )
        if first_leg or hasattr(sdk_order, "instrument_type")
        else "equity"
    )
    action_raw = (
        getattr(first_leg, "action", None)
        if first_leg
        else getattr(sdk_order, "order_action", "BUY_TO_OPEN")
    )
    action = str(getattr(action_raw, "value", action_raw) or "BUY_TO_OPEN").upper().replace(" ", "_")

    qty = _decimal(getattr(sdk_order, "size", None) or getattr(first_leg, "quantity", 1))
    price = (
        _decimal(getattr(sdk_order, "price", None))
        if getattr(sdk_order, "price", None) is not None
        else None
    )

    order_type_raw = getattr(sdk_order, "order_type", "Limit")
    order_type = str(getattr(order_type_raw, "value", order_type_raw)).upper().replace(" ", "_")

    return WorkingOrder(
        order_id=str(getattr(sdk_order, "id", "")),
        symbol=symbol,
        instrument_type=instrument_type,
        action=action,
        quantity=qty,
        price=price,
        order_type=order_type,
        stop_price=_decimal(getattr(sdk_order, "stop_trigger", None))
        if getattr(sdk_order, "stop_trigger", None) is not None
        else None,
        multiplier=int(getattr(first_leg, "multiplier", 1) or 1) if first_leg else 1,
        legs=(),  # v1 leaves legs empty on live orders; populate later if needed
    )


# ---------------------------------------------------------------------------
# Error translation
# ---------------------------------------------------------------------------


def _translate_error(exc: BaseException) -> BrokerError:
    """Map a TastytradeError (or other) to our taxonomy.

    Heuristic: lowercase string match on the error message. The SDK
    doesn't expose typed error subclasses for these conditions, so we
    classify by content. Callers should still check ``isinstance`` on
    the result.
    """
    msg = str(exc).lower()
    if "insufficient" in msg or "buying power" in msg or "rejected" in msg or "halted" in msg:
        return BrokerOrderRejectedError(str(exc))
    if "auth" in msg or "401" in msg or "token" in msg or "unauthorized" in msg or "scope" in msg:
        return BrokerAuthError(str(exc))
    if "timeout" in msg or "connection" in msg or "network" in msg or "5" in msg[:1] and "0" in msg:
        return BrokerNetworkError(str(exc))
    # Default: substantive (don't refund the bucket).
    return BrokerError(str(exc))


# ---------------------------------------------------------------------------
# Account resolution helper (lifted from tasty-bot/bot/broker.py:11-69)
# ---------------------------------------------------------------------------


async def _list_visible_accounts(session: Session) -> list[Account]:
    """Best-effort list of every account visible to this session.

    ``Account.get(session)`` (no account_number) returns the full list per
    the SDK's overloaded signature.
    """
    try:
        result = cast(Any, await Account.get(session))
        if isinstance(result, list):
            return cast(list[Account], result)
        return [cast(Account, result)]
    except Exception:
        return []


async def _resolve_account(
    session: Session,
    configured_number: str,
    mode: str,
) -> Account:
    """Fetch the configured Account, diagnosing mismatches when the lookup
    fails. Lifted near-verbatim from tasty-bot/bot/broker.py.
    """
    visible = await _list_visible_accounts(session)
    visible_numbers = {getattr(a, "account_number", None) for a in visible}

    if configured_number not in visible_numbers:
        visible_summary = (
            "\n  ".join(
                f"{getattr(a, 'account_number', '?')} "
                f"({getattr(a, 'nickname', None) or 'no nickname'})"
                for a in visible
            )
            if visible
            else "(none — check OAuth scopes / credentials)"
        )
        raise AccountNotVisibleError(
            f"Account {configured_number!r} not visible on the {mode} session.\n"
            f"Accounts this session CAN see:\n  {visible_summary}\n"
            "Common fixes:\n"
            "  • Sandbox vs live confusion: sandbox uses developer.tastytrade.com "
            "credentials, NOT tastytrade.com.\n"
            "  • OAuth scope: the granted app needs `read`. A `trade`-only grant "
            "blocks balance/positions endpoints.\n"
            "  • Wrong env: maybe the configured account number belongs to a "
            "different mode."
        )

    try:
        return await Account.get(session, configured_number)
    except TastytradeError as e:
        raise BrokerError(
            f"Account.get({configured_number}) failed on {mode} session "
            f"despite being in the visible list ({len(visible)} accounts). "
            f"Original error: {e}"
        ) from e


# ---------------------------------------------------------------------------
# TastytradeBroker
# ---------------------------------------------------------------------------


class TastytradeBroker(TastyBroker):
    """Async broker implementation against the official tastytrade SDK.

    Use as an async context manager:

        async with TastytradeBroker(client_secret="...", ...) as broker:
            state = await broker.get_state()
            ...

    The ``__aenter__`` opens the SDK session and resolves the account
    (raising ``AccountNotVisibleError`` if mismatched). ``__aexit__``
    closes the session cleanly.
    """

    def __init__(
        self,
        *,
        client_secret: str,
        refresh_token: str,
        account_number: str,
        is_sandbox: bool,
    ) -> None:
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self._account_number = account_number
        self._is_sandbox = is_sandbox
        self._session: Session | None = None
        self._account: Account | None = None

    async def __aenter__(self) -> TastytradeBroker:
        try:
            session = Session(
                self._client_secret,
                self._refresh_token,
                is_test=self._is_sandbox,
            )
        except TastytradeError as e:
            raise _translate_error(e) from e
        # Session itself may not be an async context manager in all SDK
        # versions; tasty-bot uses it as one (``async with Session(...)``).
        self._session = await session.__aenter__()
        try:
            self._account = await _resolve_account(
                self._session,
                self._account_number,
                "sandbox" if self._is_sandbox else "live",
            )
        except AccountNotVisibleError:
            await session.__aexit__(None, None, None)
            self._session = None
            raise
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._session is not None:
            try:
                await self._session.__aexit__(exc_type, exc, tb)
            finally:
                self._session = None
                self._account = None

    # ------------------------------------------------------------------
    # TastyBroker interface
    # ------------------------------------------------------------------

    async def get_state(self) -> BrokerState:
        session = self._require_session()
        account = self._require_account()
        try:
            positions_sdk = await account.get_positions(session)
            balances_sdk = await account.get_balances(session)
            live_orders_sdk = await account.get_live_orders(session)
        except TastytradeError as e:
            raise _translate_error(e) from e

        positions = tuple(_translate_position(p) for p in positions_sdk)
        working_orders = tuple(
            _translate_order(o)
            for o in live_orders_sdk
            if str(getattr(getattr(o, "status", None), "value", "")).strip()
            in _OPEN_STATUSES
        )

        # Snapshot quotes for every symbol referenced by positions or
        # working orders. The safety layer wants these for market-order
        # max-loss math and for current-mark valuation.
        symbols: set[str] = set()
        for p in positions:
            symbols.add(p.symbol)
        for w in working_orders:
            symbols.add(w.symbol)
        quotes = await self.snapshot_quotes(sorted(symbols)) if symbols else {}

        return BrokerState(
            positions=positions,
            working_orders=working_orders,
            quotes=quotes,
            cash_balance=_decimal(getattr(balances_sdk, "cash_balance", 0)),
            net_liquidating_value=_decimal(
                getattr(balances_sdk, "net_liquidating_value", 0)
            ),
        )

    async def preview_order(self, new_order: Any) -> OrderPreview:
        session = self._require_session()
        account = self._require_account()
        sdk_order = await self._to_sdk_new_order(new_order)
        try:
            preview = await account.place_order(session, sdk_order, dry_run=True)
        except TastytradeError as e:
            raise _translate_error(e) from e
        bp = _decimal(
            getattr(
                getattr(preview, "buying_power_effect", None),
                "change_in_buying_power",
                0,
            )
        )
        fees = _decimal(
            getattr(getattr(preview, "fee_calculation", None), "total_fees", 0)
        )
        return OrderPreview(
            buying_power_effect=bp,
            fees=fees,
            raw=preview,
        )

    async def place_order(self, new_order: Any) -> WorkingOrder:
        session = self._require_session()
        account = self._require_account()
        sdk_order = await self._to_sdk_new_order(new_order)
        try:
            resp = await account.place_order(session, sdk_order, dry_run=False)
        except TastytradeError as e:
            raise _translate_error(e) from e
        return _translate_order(getattr(resp, "order", resp))

    async def _to_sdk_new_order(self, candidate: Any) -> NewOrder:
        """Translate a ``CandidateOrder`` (or pass-through ``NewOrder``) into the
        SDK's pydantic ``NewOrder`` shape.

        Sign convention flip: ``CandidateOrder.price`` is action-naive (the
        magnitude the operator typed). The SDK uses positive=credit /
        negative=debit, so BUY_* legs negate the user-supplied price and
        SELL_* legs pass it through. Multi-leg uses ``CandidateOrder.price``
        directly (loss.py's positive=debit convention) and flips once at
        the boundary.
        """
        # Pass-through if the caller already built an SDK NewOrder (tests, or
        # future callers that want to bypass the translator).
        if isinstance(candidate, NewOrder):
            return candidate
        if not isinstance(candidate, CandidateOrder):
            raise BrokerError(
                f"_to_sdk_new_order: expected CandidateOrder, got {type(candidate).__name__}"
            )

        if candidate.legs:
            legs_sdk: list[Any] = []
            for leg in candidate.legs:
                instrument = await self.lookup_instrument(
                    instrument_type=leg.instrument_type,
                    symbol=leg.symbol,
                )
                if not hasattr(instrument, "build_leg"):
                    raise BrokerError(
                        f"{leg.instrument_type} {leg.symbol!r}: not tradeable "
                        "(no build_leg method on the SDK class)."
                    )
                action = _ACTION_MAP.get(leg.action)
                if action is None:
                    raise BrokerError(f"unknown action {leg.action!r} on multi-leg")
                legs_sdk.append(instrument.build_leg(leg.quantity, action))
            sdk_price = (
                -candidate.price if candidate.price is not None else None
            )
        else:
            instrument = await self.lookup_instrument(
                instrument_type=candidate.instrument_type,
                symbol=candidate.symbol,
            )
            if not hasattr(instrument, "build_leg"):
                raise BrokerError(
                    f"{candidate.instrument_type} {candidate.symbol!r}: not "
                    "tradeable (no build_leg method on the SDK class)."
                )
            action = _ACTION_MAP.get(candidate.action)
            if action is None:
                raise BrokerError(f"unknown action {candidate.action!r}")
            legs_sdk = [instrument.build_leg(candidate.quantity, action)]
            # Single-leg: flip per action. BUY_* = debit (negative on SDK),
            # SELL_* = credit (positive on SDK).
            sdk_price = candidate.price
            if sdk_price is not None and candidate.action.startswith("BUY"):
                sdk_price = -sdk_price

        sdk_order_type = _ORDER_TYPE_MAP.get(
            candidate.order_type.upper(), OrderType.LIMIT
        )

        return NewOrder(
            time_in_force=OrderTimeInForce.DAY,
            order_type=sdk_order_type,
            legs=legs_sdk,
            price=sdk_price,
            stop_trigger=candidate.stop_price,
        )

    async def cancel_order(self, order_id: str) -> None:
        session = self._require_session()
        account = self._require_account()
        try:
            # SDK exposes cancel via account method in some versions, via
            # session in others. Try the account first.
            cancel_fn = getattr(account, "cancel_order", None) or getattr(
                session, "cancel_order", None
            )
            if cancel_fn is None:
                raise BrokerError("SDK has no cancel_order method available")
            # Some signatures take (session, order_id), some (order_id).
            try:
                await cancel_fn(session, order_id)  # type: ignore[misc]
            except TypeError:
                await cancel_fn(order_id)  # type: ignore[misc]
        except TastytradeError as e:
            raise _translate_error(e) from e

    async def modify_order(
        self,
        order_id: str,
        *,
        price: Decimal | None = None,
        quantity: Decimal | None = None,
    ) -> WorkingOrder:
        # SDK doesn't have a stable in-place "modify" — typical flow is
        # cancel + replace. Implement that explicitly so the caller
        # treats it as one logical operation. v1: not implemented;
        # surface the limitation rather than silently doing nothing.
        del order_id, price, quantity
        raise BrokerError(
            "modify_order: not yet implemented for the real broker. "
            "Use cancel + new place for now (the agent can do this in "
            "two tool calls)."
        )

    async def get_history(
        self,
        days: int = 30,
        symbol: str | None = None,
    ) -> list[dict[str, Any]]:
        session = self._require_session()
        account = cast(Any, self._require_account())
        try:
            # SDK method name varies; transactions endpoint is the canonical
            # one. The Account class isn't fully typed in the SDK so we cast
            # to Any to bypass pyright's attribute-access complaints.
            txns_raw = await account.get_transactions(session, types=None)
        except TastytradeError as e:
            raise _translate_error(e) from e
        txns: list[Any] = list(txns_raw) if txns_raw else []
        out: list[dict[str, Any]] = []
        for t in txns:
            d: dict[str, Any] = {
                "id": str(getattr(t, "id", "")),
                "type": str(getattr(t, "transaction_type", "")),
                "symbol": getattr(t, "symbol", None),
                "underlying_symbol": getattr(t, "underlying_symbol", None),
                "executed_at": str(getattr(t, "executed_at", "")),
                "value": str(getattr(t, "value", "")),
                "quantity": str(getattr(t, "quantity", "")),
            }
            if symbol is None or d["symbol"] == symbol or d["underlying_symbol"] == symbol:
                out.append(d)
        del days  # SDK may not honor a days filter; operator-side filtering
        return out

    async def get_quote(self, symbol: str) -> Quote:
        snapshot = await self.snapshot_quotes([symbol])
        if symbol in snapshot:
            return snapshot[symbol]
        return Quote(symbol=symbol, bid=None, ask=None, last=None)

    # ------------------------------------------------------------------
    # Instrument lookup (SDK class dispatch)
    # ------------------------------------------------------------------

    async def lookup_instrument(
        self,
        *,
        instrument_type: str,
        symbol: str,
    ) -> Any:
        """Fetch the SDK instrument object for a resolved symbol.

        Tradeable types return objects with ``build_leg()``: ``equity``,
        ``equity_option``, ``future``, ``future_option``, ``crypto``.
        Info-only types return objects without ``build_leg()``:
        ``forex``, ``warrant``. Unsupported types raise ``BrokerError``.

        Used by ``preview_order`` / ``place_order`` to translate a
        ``CandidateOrder`` into an SDK ``NewOrder``. Also useful from
        ``handle_tasty_info`` to surface instrument metadata.
        """
        session = self._require_session()

        def _unwrap(r: Any) -> Any:
            return cast(Any, r[0]) if isinstance(r, list) else r

        try:
            if instrument_type == "equity":
                return _unwrap(await Equity.get(session, [symbol]))
            if instrument_type == "equity_option":
                return await Option.get(session, symbol)
            if instrument_type == "future":
                return _unwrap(await Future.get(session, [symbol]))
            if instrument_type == "future_option":
                return await FutureOption.get(session, symbol)
            if instrument_type == "crypto":
                return _unwrap(await Cryptocurrency.get(session, [symbol]))
            if instrument_type == "forex":
                # SDK exposes Forex.get(session) as a list-only call —
                # filter client-side for the requested pair.
                pairs: Any = await Forex.get(session)
                for p in pairs:
                    if getattr(p, "symbol", None) == symbol:
                        return p
                raise BrokerError(f"forex pair {symbol!r} not found in available list")
            if instrument_type == "warrant":
                return _unwrap(await Warrant.get(session, [symbol]))
            if instrument_type == "bond":
                raise BrokerError(
                    f"bond {symbol!r}: not directly tradeable via tastytrade SDK 12.4.1 "
                    "(no Bond class). Bonds are quoted via the corporate-actions "
                    "endpoint and require manual order routing."
                )
        except TastytradeError as e:
            raise _translate_error(e) from e
        raise BrokerError(f"unknown instrument_type {instrument_type!r}")

    async def get_option_chain(self, underlying_symbol: str) -> Any:
        """Fetch the nested option chain for an underlying. Used by
        ``handle_tasty_info(symbol)`` to enumerate available expirations
        and strikes when the agent asks about an equity.
        """
        session = self._require_session()
        try:
            return await NestedOptionChain.get(session, underlying_symbol)
        except TastytradeError as e:
            raise _translate_error(e) from e

    async def get_futures_option_chain(self, product_code: str) -> Any:
        """Fetch the nested futures-option chain by product code (e.g. 'MES')."""
        session = self._require_session()
        try:
            return await NestedFutureOptionChain.get(session, product_code)
        except TastytradeError as e:
            raise _translate_error(e) from e

    # ------------------------------------------------------------------
    # Quote streamer (one-shot snapshot — lifted from tasty-bot/bot/stream.py)
    # ------------------------------------------------------------------

    async def snapshot_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """One-shot DXLink quote grab. Hold the streamer open in a loop
        for actual streaming; this just collects the first quote per
        symbol and returns.

        Zero bid/ask is a *valid* quote (near-worthless options at exit
        time) — checks use ``is not None`` per the rlaif/tasty-bot rule.
        """
        if not symbols:
            return {}
        session = self._require_session()
        out: dict[str, Quote] = {}
        async with DXLinkStreamer(session) as streamer:
            await streamer.subscribe(DXQuote, symbols)
            remaining: set[str] = set(symbols)
            async for q in streamer.listen(DXQuote):
                ev = getattr(q, "event_symbol", None)
                if ev is None or ev not in remaining:
                    continue
                bid = (
                    _decimal(getattr(q, "bid_price", None))
                    if getattr(q, "bid_price", None) is not None
                    else None
                )
                ask = (
                    _decimal(getattr(q, "ask_price", None))
                    if getattr(q, "ask_price", None) is not None
                    else None
                )
                out[ev] = Quote(symbol=ev, bid=bid, ask=ask, last=None)
                remaining.discard(ev)
                if not remaining:
                    break
        return out

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _require_session(self) -> Session:
        if self._session is None:
            raise BrokerError(
                "TastytradeBroker not entered. Use as `async with TastytradeBroker(...) as broker:`."
            )
        return self._session

    def _require_account(self) -> Account:
        if self._account is None:
            raise BrokerError(
                "TastytradeBroker account not resolved. Use as async context manager."
            )
        return self._account


# ---------------------------------------------------------------------------
# Convenience: open_session helper that mirrors tasty-bot's API for
# operators who want to drop into a session manually (e.g. from `tasty
# doctor`).
# ---------------------------------------------------------------------------


@asynccontextmanager
async def open_session(
    *,
    client_secret: str,
    refresh_token: str,
    account_number: str,
    is_sandbox: bool,
) -> AsyncGenerator[TastytradeBroker, None]:
    """Convenience wrapper. Opens, resolves, yields, closes."""
    broker = TastytradeBroker(
        client_secret=client_secret,
        refresh_token=refresh_token,
        account_number=account_number,
        is_sandbox=is_sandbox,
    )
    async with broker:
        yield broker


__all__ = [
    "TastytradeBroker",
    "open_session",
]

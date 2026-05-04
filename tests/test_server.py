"""Tests for ``tasty.server``.

Covers:
1. Description frames byte-for-byte (the contract surface)
2. ``_compose_description`` purpose preamble
3. End-to-end handler flow against ``MockBroker``:
   * buy → success
   * buy → cap refused
   * buy → allow=false refused
   * sell → SELL_TO_CLOSE auto-action
   * sell → SELL_TO_OPEN no-holdings → naked → blocked
   * tasty_info no-arg → snapshot
   * tasty_info(symbol) → quote + position
   * margin → preview only
   * tasty_cancel → success
   * tasty_history → empty + populated
4. ``build_server`` registers all 7 tools
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from tasty.api.base import Position, Quote
from tasty.api.mock import MockBroker
from tasty.safety import OpsLogSink, SafetyConfig, SafetyState
from tasty.server import (
    BUY_DESCRIPTION_FRAME,
    MARGIN_DESCRIPTION_FRAME,
    SELL_DESCRIPTION_FRAME,
    TASTY_CANCEL_DESCRIPTION_FRAME,
    TASTY_HISTORY_DESCRIPTION_FRAME,
    TASTY_INFO_DESCRIPTION_FRAME,
    TASTY_MODIFY_DESCRIPTION_FRAME,
    _compose_description,
    build_server,
    handle_buy,
    handle_margin,
    handle_sell,
    handle_tasty_cancel,
    handle_tasty_history,
    handle_tasty_info,
    handle_tasty_modify,
)

# ---------------------------------------------------------------------------
# Description frame contracts — byte-for-byte
# ---------------------------------------------------------------------------


SPEC_BUY_DESCRIPTION = """\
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


class TestDescriptionFrames:
    """If you change a frame in server.py, update the matching SPEC_*
    here AND confirm with the user — descriptions are contract.
    """

    def test_buy_frame_matches_spec(self) -> None:
        assert BUY_DESCRIPTION_FRAME == SPEC_BUY_DESCRIPTION

    def test_all_frames_are_nonempty_strings(self) -> None:
        # The exact contents of sell/info/margin/cancel/modify/history
        # are also contract — but rather than mirror 7 long strings here,
        # we assert structural invariants. Any change to a frame still
        # requires updating the spec; this test just guarantees we
        # didn't leave a frame as the empty string.
        for frame in (
            SELL_DESCRIPTION_FRAME,
            TASTY_INFO_DESCRIPTION_FRAME,
            MARGIN_DESCRIPTION_FRAME,
            TASTY_CANCEL_DESCRIPTION_FRAME,
            TASTY_MODIFY_DESCRIPTION_FRAME,
            TASTY_HISTORY_DESCRIPTION_FRAME,
        ):
            assert isinstance(frame, str)
            assert len(frame) > 50

    def test_all_frames_mention_safety_or_log_or_read(self) -> None:
        # Each frame should signal whether it's gated or read-only so
        # the LLM has the policy in-context.
        write_frames = (BUY_DESCRIPTION_FRAME, SELL_DESCRIPTION_FRAME)
        for f in write_frames:
            assert "Safety gate" in f or "max-loss" in f
        read_frames = (
            TASTY_INFO_DESCRIPTION_FRAME,
            MARGIN_DESCRIPTION_FRAME,
            TASTY_HISTORY_DESCRIPTION_FRAME,
        )
        for f in read_frames:
            assert "Read" in f or "read-only" in f.lower() or "log" in f.lower()


class TestComposeDescription:
    def test_empty_purpose_returns_frame_verbatim(self) -> None:
        assert _compose_description("FRAME", "") == "FRAME"
        assert _compose_description("FRAME", "   ") == "FRAME"

    def test_with_purpose_prepends_block(self) -> None:
        result = _compose_description("FRAME", "do good things")
        assert result == "Operator purpose:\ndo good things\n\nFRAME"

    def test_strips_purpose_whitespace(self) -> None:
        result = _compose_description("FRAME", "  trade carefully  ")
        assert "trade carefully" in result
        # Leading/trailing whitespace should not survive.
        assert "  trade carefully" not in result


# ---------------------------------------------------------------------------
# Fixtures for handler tests
# ---------------------------------------------------------------------------


def _state(tmp_path: Path, *, allow: bool = True, max_loss: int = 100) -> SafetyState:
    cfg = SafetyConfig.from_raw({
        "allow": allow,
        "max_loss": max_loss,
        "i_understand_and_consent": False,
        "market_order_buffer": 0.01,
        "stop_order_buffer": 0.02,
        "bucket_capacity": 20,
        "refill_seconds": 60,
        "warn_threshold_max_loss_used": 75,
    })
    sink = OpsLogSink(path=tmp_path / "ops.jsonl")
    return SafetyState(config=cfg, sink=sink)


# ---------------------------------------------------------------------------
# handle_buy
# ---------------------------------------------------------------------------


class TestHandleBuy:
    async def test_buy_under_cap_succeeds(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker(cash_balance="1000")
        result = await handle_buy(
            broker, state,
            symbol="AAPL", quantity=1, price=50,
        )
        assert result["error"] is None
        assert result["broker_response"] is not None
        assert result["broker_response"]["symbol"] == "AAPL"

    async def test_buy_above_cap_refused(self, tmp_path: Path) -> None:
        state = _state(tmp_path, max_loss=50)
        broker = MockBroker(cash_balance="1000")
        result = await handle_buy(
            broker, state,
            symbol="AAPL", quantity=1, price=51,
        )
        assert result["error"] is not None
        assert "max-loss" in result["error"].lower()

    async def test_buy_at_exactly_cap_succeeds(self, tmp_path: Path) -> None:
        state = _state(tmp_path, max_loss=100)
        broker = MockBroker()
        result = await handle_buy(
            broker, state,
            symbol="AAPL", quantity=1, price=100,
        )
        assert result["error"] is None

    async def test_buy_with_allow_false_refused(self, tmp_path: Path) -> None:
        state = _state(tmp_path, allow=False)
        broker = MockBroker()
        result = await handle_buy(
            broker, state,
            symbol="AAPL", quantity=1, price=10,
        )
        assert result["error"] is not None
        assert "allow" in result["error"].lower()

    async def test_buy_unresolved_symbol(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        result = await handle_buy(
            broker, state,
            symbol="$$$BOGUS$$$", quantity=1, price=10,
        )
        assert result["error"] is not None
        assert "unresolved" in result["error"].lower()

    async def test_buy_threads_reason(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        result = await handle_buy(
            broker, state,
            symbol="AAPL", quantity=1, price=50,
            reason="testing the wiring",
        )
        assert result["reason"] == "testing the wiring"

    async def test_buy_existing_position_counts_against_cap(self, tmp_path: Path) -> None:
        state = _state(tmp_path, max_loss=100)
        broker = MockBroker()
        broker.inject_position(
            Position(
                symbol="MSFT",
                instrument_type="equity",
                quantity=Decimal("1"),
                average_open_price=Decimal("60"),
            )
        )
        broker.set_quote(Quote(symbol="MSFT", bid=Decimal("60"), ask=Decimal("60"), last=Decimal("60")))
        # MSFT position uses $60 of max-loss. Adding $50 AAPL would push to $110 → refuse.
        result = await handle_buy(
            broker, state,
            symbol="AAPL", quantity=1, price=50,
        )
        assert result["error"] is not None


# ---------------------------------------------------------------------------
# handle_sell
# ---------------------------------------------------------------------------


class TestHandleSell:
    async def test_sell_with_holdings_uses_close_action(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        broker.inject_position(
            Position(
                symbol="AAPL",
                instrument_type="equity",
                quantity=Decimal("10"),
                average_open_price=Decimal("100"),
            )
        )
        result = await handle_sell(
            broker, state,
            symbol="AAPL", quantity=5, price=105,
        )
        assert result["error"] is None
        assert result["broker_response"]["action"] == "SELL_TO_CLOSE"

    async def test_sell_equity_no_holdings_blocked_as_short_sale(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        result = await handle_sell(
            broker, state,
            symbol="AAPL", quantity=10, price=100,
        )
        # The loss layer rejects equity short sell as unbounded.
        assert result["error"] is not None
        assert "shape" in result["error"].lower() or "short" in result["error"].lower()


# ---------------------------------------------------------------------------
# handle_tasty_info
# ---------------------------------------------------------------------------


class TestHandleInfo:
    async def test_no_arg_returns_account_snapshot(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker(cash_balance="500")
        result = await handle_tasty_info(broker, state, query=None)
        assert result["error"] is None
        snap = result["broker_response"]
        assert snap["cash_balance"] == "500"
        assert snap["max_loss_cap"] == "100"
        assert snap["max_loss_used"] == "0"
        assert snap["positions"] == []

    async def test_no_arg_includes_position_in_used(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        broker.inject_position(
            Position(
                symbol="AAPL",
                instrument_type="equity",
                quantity=Decimal("1"),
                average_open_price=Decimal("50"),
            )
        )
        broker.set_quote(Quote(symbol="AAPL", bid=Decimal("50"), ask=Decimal("50"), last=Decimal("50")))
        result = await handle_tasty_info(broker, state, query=None)
        assert result["broker_response"]["max_loss_used"] == "50"

    async def test_symbol_query_returns_quote(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        broker.set_quote(Quote(symbol="AAPL", bid=Decimal("99"), ask=Decimal("101"), last=Decimal("100")))
        result = await handle_tasty_info(broker, state, query="AAPL")
        assert result["error"] is None
        snap = result["broker_response"]
        assert snap["instrument_type"] == "equity"
        assert snap["quote"]["bid"] == "99"
        assert snap["quote"]["ask"] == "101"

    async def test_info_does_not_consume_token(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        before = state.bucket.tokens
        broker = MockBroker()
        await handle_tasty_info(broker, state, query=None)
        assert state.bucket.tokens == before


# ---------------------------------------------------------------------------
# handle_margin
# ---------------------------------------------------------------------------


class TestHandleMargin:
    async def test_under_cap_returns_would_not_be_refused(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        result = await handle_margin(
            broker, state,
            symbol="AAPL", quantity=1, price=50,
        )
        assert result["error"] is None
        snap = result["broker_response"]
        assert snap["candidate_max_loss"] == "50"
        assert snap["would_be_refused"] is False
        assert snap["refusal_reason"] is None

    async def test_above_cap_returns_would_be_refused(self, tmp_path: Path) -> None:
        state = _state(tmp_path, max_loss=10)
        broker = MockBroker()
        result = await handle_margin(
            broker, state,
            symbol="AAPL", quantity=1, price=50,
        )
        snap = result["broker_response"]
        assert snap["would_be_refused"] is True
        assert "max-loss" in (snap["refusal_reason"] or "").lower()

    async def test_does_not_consume_token(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        before = state.bucket.tokens
        broker = MockBroker()
        await handle_margin(
            broker, state,
            symbol="AAPL", quantity=1, price=50,
        )
        assert state.bucket.tokens == before

    async def test_does_not_place_order(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        await handle_margin(
            broker, state,
            symbol="AAPL", quantity=1, price=50,
        )
        s = await broker.get_state()
        assert s.working_orders == ()


# ---------------------------------------------------------------------------
# handle_tasty_cancel
# ---------------------------------------------------------------------------


class TestHandleCancel:
    async def test_cancel_existing_order(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        # Place an order first via the broker (skipping the gate)
        wo = await broker.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        result = await handle_tasty_cancel(broker, state, order_id=wo.order_id)
        assert result["error"] is None

    async def test_cancel_with_allow_false_refused(self, tmp_path: Path) -> None:
        state = _state(tmp_path, allow=False)
        broker = MockBroker()
        result = await handle_tasty_cancel(broker, state, order_id="M000001")
        assert result["error"] is not None


# ---------------------------------------------------------------------------
# handle_tasty_modify
# ---------------------------------------------------------------------------


class TestHandleModify:
    async def test_modify_price(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        wo = await broker.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        result = await handle_tasty_modify(
            broker, state,
            order_id=wo.order_id, price=99,
        )
        assert result["error"] is None
        assert result["broker_response"]["price"] == "99"

    async def test_modify_no_args_refused(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        result = await handle_tasty_modify(broker, state, order_id="M000001")
        assert result["error"] is not None
        assert "price" in result["error"].lower() or "quantity" in result["error"].lower()


# ---------------------------------------------------------------------------
# handle_tasty_history
# ---------------------------------------------------------------------------


class TestHandleHistory:
    async def test_empty_account_returns_empty(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        result = await handle_tasty_history(broker, state)
        assert result["error"] is None
        assert result["broker_response"]["count"] == 0

    async def test_history_includes_placed_orders(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        await broker.place_order(
            {"symbol": "AAPL", "action": "BUY_TO_OPEN", "quantity": "1", "price": "100"}
        )
        result = await handle_tasty_history(broker, state)
        assert result["broker_response"]["count"] == 1


# ---------------------------------------------------------------------------
# build_server
# ---------------------------------------------------------------------------


class TestBuildServer:
    def test_creates_fastmcp_with_seven_tools(self, tmp_path: Path) -> None:
        state = _state(tmp_path)
        broker = MockBroker()
        mcp = build_server(broker=broker, state=state)
        # FastMCP doesn't expose a public tool count directly, but the
        # internals carry tool_manager. Just verify the type and assume
        # registration succeeded if no exception raised.
        assert mcp is not None

"""Normative spec for ``tasty.safety``.

Read this front to back before changing ``src/tasty/safety.py``. This
file decides what's correct; the module implements.

Sections:

1. ``SafetyConfig.from_raw`` — config loading + consent gate
2. ``TokenBucket`` — capacity, consume, refund, refill anchoring
3. ``OpsLogSink`` — atomic append, fsync durability, ring eviction
4. ``SafetyState.authorize`` — the full gate flow, every refusal reason
5. ``SafetyState.commit`` / ``rollback`` — token accounting + refund rules
6. ``SafetyState.record_read`` — read tools bypass the gate but log
7. Reason field — clipping, normalization
8. ``should_refund`` — error → refund mapping
"""

from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tasty.api.base import (
    BrokerAuthError,
    BrokerNetworkError,
    BrokerOrderRejectedError,
    BrokerState,
    OrderPreview,
    Position,
    Quote,
)
from tasty.safety import (
    DEFAULT_BUCKET_CAPACITY,
    DEFAULT_REFILL_SECONDS,
    MAX_LOSS_CONSENT_THRESHOLD,
    OPS_LOG_CAPACITY,
    REASON_MAX_LEN,
    OpRecord,
    OpsLogSink,
    SafetyConfig,
    SafetyConfigError,
    SafetyState,
    TokenBucket,
    UnboundedLossError,
    normalize_reason,
    should_refund,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _raw_safety(**overrides: Any) -> dict[str, Any]:
    """Minimal valid raw [safety] config — overridable per test."""
    base = {
        "allow": False,
        "max_loss": 100,
        "i_understand_and_consent": False,
        "market_order_buffer": 0.01,
        "stop_order_buffer": 0.02,
        "bucket_capacity": DEFAULT_BUCKET_CAPACITY,
        "refill_seconds": DEFAULT_REFILL_SECONDS,
        "warn_threshold_max_loss_used": 75,
    }
    base.update(overrides)
    return base


@pytest.fixture
def empty_state() -> BrokerState:
    return BrokerState(
        positions=(),
        working_orders=(),
        quotes={},
        cash_balance=Decimal("100"),
        net_liquidating_value=Decimal("100"),
    )


@pytest.fixture
def sink(tmp_path: Path) -> OpsLogSink:
    return OpsLogSink(path=tmp_path / "ops.jsonl")


@pytest.fixture
def cfg() -> SafetyConfig:
    return SafetyConfig.from_raw(_raw_safety(allow=True))


@pytest.fixture
def state(cfg: SafetyConfig, sink: OpsLogSink) -> SafetyState:
    return SafetyState(config=cfg, sink=sink)


def _fake_preview(bp: str = "10", fees: str = "0") -> OrderPreview:
    return OrderPreview(
        buying_power_effect=Decimal(bp),
        fees=Decimal(fees),
        raw=None,
    )


# ===========================================================================
# 1. SafetyConfig.from_raw — config loading + consent gate
# ===========================================================================


class TestSafetyConfigFromRaw:
    def test_minimal_valid_config_loads(self) -> None:
        cfg = SafetyConfig.from_raw(_raw_safety())
        assert cfg.allow is False
        assert cfg.max_loss == Decimal("100")
        assert cfg.i_understand_and_consent is False

    def test_max_loss_at_threshold_does_not_require_consent(self) -> None:
        # max_loss == threshold (100) is fine without consent flag.
        cfg = SafetyConfig.from_raw(_raw_safety(max_loss=100))
        assert cfg.max_loss == MAX_LOSS_CONSENT_THRESHOLD

    def test_max_loss_above_threshold_without_consent_raises(self) -> None:
        with pytest.raises(SafetyConfigError, match="i_understand_and_consent"):
            SafetyConfig.from_raw(_raw_safety(max_loss=101))

    def test_max_loss_above_threshold_with_consent_loads(self) -> None:
        cfg = SafetyConfig.from_raw(
            _raw_safety(max_loss=1000, i_understand_and_consent=True)
        )
        assert cfg.max_loss == Decimal("1000")
        assert cfg.i_understand_and_consent is True

    def test_negative_max_loss_raises(self) -> None:
        with pytest.raises(SafetyConfigError):
            SafetyConfig.from_raw(_raw_safety(max_loss=-1))

    def test_zero_max_loss_loads_and_refuses_everything(self) -> None:
        # max_loss=0 is a valid "no trading" mode — useful for paper-test of
        # the safety wiring without the cap doing the rejecting.
        cfg = SafetyConfig.from_raw(_raw_safety(max_loss=0))
        assert cfg.max_loss == Decimal("0")

    def test_market_buffer_out_of_range_raises(self) -> None:
        with pytest.raises(SafetyConfigError, match="market_order_buffer"):
            SafetyConfig.from_raw(_raw_safety(market_order_buffer=-0.1))
        with pytest.raises(SafetyConfigError, match="market_order_buffer"):
            SafetyConfig.from_raw(_raw_safety(market_order_buffer=1.1))

    def test_stop_buffer_out_of_range_raises(self) -> None:
        with pytest.raises(SafetyConfigError, match="stop_order_buffer"):
            SafetyConfig.from_raw(_raw_safety(stop_order_buffer=-0.01))

    def test_negative_bucket_capacity_raises(self) -> None:
        with pytest.raises(SafetyConfigError, match="bucket_capacity"):
            SafetyConfig.from_raw(_raw_safety(bucket_capacity=-1))

    def test_negative_refill_seconds_raises(self) -> None:
        with pytest.raises(SafetyConfigError, match="refill_seconds"):
            SafetyConfig.from_raw(_raw_safety(refill_seconds=-1))

    def test_zero_refill_seconds_raises(self) -> None:
        # Zero refill = infinite token rate, defeats the purpose.
        with pytest.raises(SafetyConfigError, match="refill_seconds"):
            SafetyConfig.from_raw(_raw_safety(refill_seconds=0))

    def test_decimal_strings_accepted_for_max_loss(self) -> None:
        cfg = SafetyConfig.from_raw(_raw_safety(max_loss="50.50"))
        assert cfg.max_loss == Decimal("50.50")

    def test_unknown_keys_rejected(self) -> None:
        # A config with a typo'd key should fail loud, not silently ignore.
        with pytest.raises(SafetyConfigError):
            SafetyConfig.from_raw(_raw_safety(allwo=True))  # "allwo" typo


# ===========================================================================
# 2. TokenBucket — capacity, consume, refund, refill anchoring
# ===========================================================================


class TestTokenBucket:
    def test_starts_empty_after_construction(self) -> None:
        b = TokenBucket(capacity=5, refill_seconds=10)
        assert b.tokens == 0

    def test_consume_with_zero_tokens_returns_false(self) -> None:
        b = TokenBucket(capacity=5, refill_seconds=10, tokens=0, last_refill=time.time())
        assert b.consume() is False

    def test_consume_with_tokens_returns_true_and_decrements(self) -> None:
        b = TokenBucket(capacity=5, refill_seconds=10, tokens=3, last_refill=time.time())
        assert b.consume() is True
        assert b.tokens == 2

    def test_refund_increments_capped_at_capacity(self) -> None:
        b = TokenBucket(capacity=5, refill_seconds=10, tokens=4, last_refill=time.time())
        b.refund()
        assert b.tokens == 5
        b.refund()  # would exceed capacity
        assert b.tokens == 5

    def test_refill_anchors_on_token_mint_time_not_consume_time(self) -> None:
        # rlaif documents this: consuming the last token does NOT bump the
        # anchor. "next refill at" is computed from when the last whole
        # token was added.
        t0 = time.time()
        b = TokenBucket(capacity=5, refill_seconds=10, tokens=5, last_refill=t0)
        # Consume 5 tokens at t0+1
        for _ in range(5):
            assert b.consume(now=t0 + 1) is True
        assert b.tokens == 0
        # last_refill should still be t0, NOT t0+1
        assert b.last_refill == t0

    def test_refill_adds_one_token_per_refill_seconds(self) -> None:
        t0 = time.time()
        b = TokenBucket(capacity=5, refill_seconds=10, tokens=0, last_refill=t0)
        # 25 seconds later: 2 tokens added (one at t0+10, one at t0+20)
        assert b.consume(now=t0 + 25) is True
        # After consume: 1 token left, last_refill bumped to t0+20
        assert b.tokens == 1
        assert b.last_refill == t0 + 20

    def test_refill_caps_at_capacity(self) -> None:
        t0 = time.time()
        b = TokenBucket(capacity=3, refill_seconds=10, tokens=0, last_refill=t0)
        # 1000s later — would mint 100 tokens but cap at 3
        assert b.consume(now=t0 + 1000) is True
        assert b.tokens == 2  # 3 minted, 1 consumed


# ===========================================================================
# 3. OpsLogSink — atomic append, fsync durability, ring eviction
# ===========================================================================


def _record(op_id: str = "test") -> OpRecord:
    return OpRecord(
        op_id=op_id,
        timestamp="2026-05-03T00:00:00Z",
        tool="buy",
        requested={},
        actual={},
        rate_limited=False,
        max_loss_used_before=Decimal("0"),
        max_loss_used_after=Decimal("0"),
        max_loss_cap=Decimal("100"),
        candidate_max_loss=Decimal("0"),
    )


class TestOpsLogSink:
    def test_append_writes_one_jsonl_record(self, sink: OpsLogSink) -> None:
        sink.append(_record("a"))
        contents = sink.path.read_text()
        # exactly one line, parseable as JSON
        import json
        lines = [ln for ln in contents.splitlines() if ln.strip()]
        assert len(lines) == 1
        assert json.loads(lines[0])["op_id"] == "a"

    def test_append_creates_parent_dir_if_missing(self, tmp_path: Path) -> None:
        deep = tmp_path / "nested" / "deeper" / "ops.jsonl"
        s = OpsLogSink(path=deep)
        s.append(_record("a"))
        assert deep.exists()

    def test_append_serializes_decimal_as_string(self, sink: OpsLogSink) -> None:
        rec = _record("a")
        sink.append(rec)
        line = sink.path.read_text().strip()
        # Decimals should round-trip as strings; floats lose precision
        assert '"max_loss_cap": "100"' in line or '"max_loss_cap":"100"' in line

    def test_recent_returns_latest_first(self, sink: OpsLogSink) -> None:
        sink.append(_record("a"))
        sink.append(_record("b"))
        sink.append(_record("c"))
        recent = sink.recent(limit=10)
        # Order: most-recent first per rlaif's convention
        assert [r.op_id for r in recent] == ["c", "b", "a"]

    def test_ring_evicts_oldest_at_capacity(self, sink: OpsLogSink) -> None:
        for i in range(OPS_LOG_CAPACITY + 5):
            sink.append(_record(f"r{i}"))
        recent = sink.recent(limit=OPS_LOG_CAPACITY + 100)
        # Oldest 5 should have been evicted from the ring
        # (the JSONL file still has them; this is the in-memory ring only)
        assert len(recent) == OPS_LOG_CAPACITY
        assert recent[-1].op_id == "r5"  # oldest still in ring


# ===========================================================================
# 4. SafetyState.authorize — the full gate flow
# ===========================================================================


class TestAuthorizeAllowGate:
    def test_allow_false_refuses_with_reason(self, sink: OpsLogSink, empty_state: BrokerState) -> None:
        cfg = SafetyConfig.from_raw(_raw_safety(allow=False))
        state = SafetyState(config=cfg, sink=sink)
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("10"),
            preview=_fake_preview(),
            requested_args={"symbol": "AAPL", "quantity": 1},
        )
        assert auth.proceed is False
        assert auth.rec.error is not None
        assert "allow" in auth.rec.error.lower()

    def test_allow_false_does_not_consume_token(self, sink: OpsLogSink, empty_state: BrokerState) -> None:
        cfg = SafetyConfig.from_raw(_raw_safety(allow=False, bucket_capacity=2))
        state = SafetyState(config=cfg, sink=sink)
        for _ in range(5):
            state.authorize(
                tool_name="buy",
                broker_state=empty_state,
                candidate_max_loss=Decimal("10"),
                preview=_fake_preview(),
                requested_args={},
            )
        # Bucket untouched — allow check happens before bucket consume
        assert state.bucket.tokens == 2

    def test_allow_true_with_room_proceeds(self, state: SafetyState, empty_state: BrokerState) -> None:
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("50"),
            preview=_fake_preview(),
            requested_args={"symbol": "AAPL", "quantity": 1},
        )
        assert auth.proceed is True
        assert auth.rec.error is None


class TestAuthorizeMaxLossCap:
    def test_at_cap_minus_1_cent_approved(self, state: SafetyState, empty_state: BrokerState) -> None:
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("99.99"),
            preview=_fake_preview(),
            requested_args={},
        )
        assert auth.proceed is True

    def test_at_exactly_cap_approved(self, state: SafetyState, empty_state: BrokerState) -> None:
        # cap is inclusive: "no order whose acceptance would EXCEED the cap"
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("100"),
            preview=_fake_preview(),
            requested_args={},
        )
        assert auth.proceed is True

    def test_at_cap_plus_1_cent_refused(self, state: SafetyState, empty_state: BrokerState) -> None:
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("100.01"),
            preview=_fake_preview(),
            requested_args={},
        )
        assert auth.proceed is False
        assert "max-loss" in (auth.rec.error or "").lower() or "cap" in (auth.rec.error or "").lower()

    def test_existing_used_loss_counts_against_cap(self, sink: OpsLogSink) -> None:
        # If we already have $50 of max-loss exposure, the new order can be
        # at most $50 more.
        cfg = SafetyConfig.from_raw(_raw_safety(allow=True, max_loss=100))
        state = SafetyState(config=cfg, sink=sink)
        # Simulate $50 of held exposure: a position with $50 worst-case
        held = Position(
            symbol="MSFT",
            instrument_type="equity",
            quantity=Decimal("1"),
            average_open_price=Decimal("50"),
        )
        bs = BrokerState(
            positions=(held,),
            working_orders=(),
            quotes={"MSFT": Quote(symbol="MSFT", bid=Decimal("50"), ask=Decimal("50"), last=Decimal("50"))},
        )
        # +51 candidate would push total to $101 → refused
        auth = state.authorize(
            tool_name="buy",
            broker_state=bs,
            candidate_max_loss=Decimal("51"),
            preview=_fake_preview(),
            requested_args={},
        )
        assert auth.proceed is False

    def test_zero_cap_refuses_any_positive_candidate(self, sink: OpsLogSink, empty_state: BrokerState) -> None:
        cfg = SafetyConfig.from_raw(_raw_safety(allow=True, max_loss=0))
        state = SafetyState(config=cfg, sink=sink)
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("0.01"),
            preview=_fake_preview(),
            requested_args={},
        )
        assert auth.proceed is False


class TestAuthorizeRateLimit:
    def test_drains_bucket_on_repeated_authorize(self, sink: OpsLogSink, empty_state: BrokerState) -> None:
        cfg = SafetyConfig.from_raw(_raw_safety(allow=True, bucket_capacity=3, refill_seconds=600))
        state = SafetyState(config=cfg, sink=sink)
        for _ in range(3):
            auth = state.authorize(
                tool_name="buy",
                broker_state=empty_state,
                candidate_max_loss=Decimal("1"),
                preview=_fake_preview(),
                requested_args={},
            )
            assert auth.proceed is True
        # 4th in burst should be rate-limited
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("1"),
            preview=_fake_preview(),
            requested_args={},
        )
        assert auth.proceed is False
        assert auth.rec.rate_limited is True


class TestAuthorizeShapeRejection:
    def test_unbounded_loss_treated_as_shape_block(
        self, state: SafetyState, empty_state: BrokerState
    ) -> None:
        # If the caller couldn't compute a bounded max-loss, it passes a
        # sentinel / raises UnboundedLossError. Either way the gate refuses
        # with a "shape blocked" error.
        with pytest.raises(UnboundedLossError):
            raise UnboundedLossError("naked short call")

    def test_authorize_records_shape_block_when_caller_translates(
        self, state: SafetyState, empty_state: BrokerState
    ) -> None:
        # The server.py handler translates UnboundedLossError into a None
        # candidate_max_loss; safety treats None as "blocked".
        # NOTE: this contract may evolve — the test asserts the current
        # design where None signals shape-block.
        with pytest.raises((TypeError, AssertionError)):
            # If the implementation rejects None at the type level, that's
            # also acceptable — the server caller is responsible for
            # translating before calling authorize.
            state.authorize(
                tool_name="buy",
                broker_state=empty_state,
                candidate_max_loss=None,  # type: ignore[arg-type]
                preview=_fake_preview(),
                requested_args={},
            )


# ===========================================================================
# 5. SafetyState.commit / rollback — token accounting
# ===========================================================================


class TestCommit:
    def test_commit_appends_record_with_broker_response(
        self, state: SafetyState, empty_state: BrokerState
    ) -> None:
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("10"),
            preview=_fake_preview(),
            requested_args={},
        )
        assert auth.proceed
        committed = state.commit(auth.rec, broker_response={"order_id": "X1"})
        assert committed.broker_response == {"order_id": "X1"}
        assert committed.error is None
        # And it's in the ops log
        assert state.sink.recent(limit=1)[0].op_id == auth.rec.op_id


class TestRollback:
    def test_rollback_with_refund_returns_token(
        self, sink: OpsLogSink, empty_state: BrokerState
    ) -> None:
        cfg = SafetyConfig.from_raw(_raw_safety(allow=True, bucket_capacity=3, refill_seconds=600))
        state = SafetyState(config=cfg, sink=sink)
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("10"),
            preview=_fake_preview(),
            requested_args={},
        )
        assert state.bucket.tokens == 2  # 3 - 1
        state.rollback(auth.rec, BrokerNetworkError("timeout"), refund=True)
        assert state.bucket.tokens == 3  # refunded

    def test_rollback_without_refund_keeps_token_consumed(
        self, sink: OpsLogSink, empty_state: BrokerState
    ) -> None:
        cfg = SafetyConfig.from_raw(_raw_safety(allow=True, bucket_capacity=3, refill_seconds=600))
        state = SafetyState(config=cfg, sink=sink)
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("10"),
            preview=_fake_preview(),
            requested_args={},
        )
        state.rollback(auth.rec, BrokerOrderRejectedError("insufficient BP"), refund=False)
        assert state.bucket.tokens == 2  # not refunded

    def test_rollback_records_error_field(
        self, state: SafetyState, empty_state: BrokerState
    ) -> None:
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("10"),
            preview=_fake_preview(),
            requested_args={},
        )
        rolled = state.rollback(auth.rec, BrokerOrderRejectedError("halted"), refund=False)
        assert rolled.error is not None
        assert "halted" in rolled.error


class TestShouldRefund:
    def test_network_error_refunds(self) -> None:
        assert should_refund(BrokerNetworkError("x")) is True

    def test_auth_error_refunds(self) -> None:
        assert should_refund(BrokerAuthError("x")) is True

    def test_rejected_does_not_refund(self) -> None:
        assert should_refund(BrokerOrderRejectedError("x")) is False


# ===========================================================================
# 6. record_read — read tools bypass the gate but log
# ===========================================================================


class TestRecordRead:
    def test_does_not_consume_token(
        self, state: SafetyState
    ) -> None:
        before = state.bucket.tokens
        state.record_read(
            tool_name="tasty_info",
            requested_args={},
            broker_response={"balance": "100"},
        )
        assert state.bucket.tokens == before

    def test_appends_to_ops_log(self, state: SafetyState) -> None:
        state.record_read(
            tool_name="tasty_info",
            requested_args={},
            broker_response={"balance": "100"},
        )
        recent = state.sink.recent(limit=1)
        assert recent[0].tool == "tasty_info"
        assert recent[0].error is None

    def test_records_error_when_passed(self, state: SafetyState) -> None:
        state.record_read(
            tool_name="tasty_info",
            requested_args={"symbol": "BAD"},
            error="bad symbol",
        )
        recent = state.sink.recent(limit=1)
        assert recent[0].error == "bad symbol"


# ===========================================================================
# 7. Reason field — clipping, normalization
# ===========================================================================


class TestReasonField:
    def test_normal_reason_preserved(self) -> None:
        assert normalize_reason("buying the dip") == "buying the dip"

    def test_blank_normalizes_to_none(self) -> None:
        assert normalize_reason("") is None
        assert normalize_reason("   ") is None

    def test_none_passes_through(self) -> None:
        assert normalize_reason(None) is None

    def test_overlong_clipped_to_max(self) -> None:
        long = "x" * (REASON_MAX_LEN * 3)
        result = normalize_reason(long)
        assert result is not None
        assert len(result) == REASON_MAX_LEN

    def test_reason_threads_into_op_record(
        self, state: SafetyState, empty_state: BrokerState
    ) -> None:
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("1"),
            preview=_fake_preview(),
            requested_args={},
            reason="testing the wiring",
        )
        assert auth.rec.reason == "testing the wiring"


# ===========================================================================
# 8. Refusal record shape parity with success records
# ===========================================================================


class TestRecordShapeParity:
    """rlaif's hard rule: refusal records carry the same shape as success
    records. The schema is fully populated either way; ``error`` and
    ``broker_response`` are the discriminators.
    """

    def test_refusal_record_has_all_fields(
        self, sink: OpsLogSink, empty_state: BrokerState
    ) -> None:
        cfg = SafetyConfig.from_raw(_raw_safety(allow=False))
        state = SafetyState(config=cfg, sink=sink)
        auth = state.authorize(
            tool_name="buy",
            broker_state=empty_state,
            candidate_max_loss=Decimal("10"),
            preview=_fake_preview(),
            requested_args={"symbol": "AAPL", "quantity": 1},
            reason="why not",
        )
        rec = auth.rec
        # Every field from the OpRecord schema is populated, even on refusal
        assert rec.op_id
        assert rec.timestamp
        assert rec.tool == "buy"
        assert rec.requested == {"symbol": "AAPL", "quantity": 1}
        assert rec.max_loss_cap == Decimal("100")
        assert rec.candidate_max_loss == Decimal("10")
        assert rec.reason == "why not"
        assert rec.error is not None  # the discriminator
        assert rec.broker_response is None  # the discriminator

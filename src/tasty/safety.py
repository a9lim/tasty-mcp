"""Safety core for tasty-mcp.

This module is the entire reason the server exists rather than the raw
Tastytrade SDK being wired straight to MCP. Read ``tests/test_safety.py``
front to back before changing anything here — that file is the normative
spec. This module implements; the test file decides what's correct.

Architecture rules (mirrored from ~/Work/rlaif/CLAUDE.md "Hard rules"):

1. ``safety.py`` imports nothing from ``mcp.*``, nothing from
   ``tasty.api.*`` runtime code (only ``api.base`` for type definitions
   like ``BrokerState`` and ``OrderPreview`` — those are pure dataclasses).
2. ``loss.py`` is the only sibling allowed to participate in safety
   decisions; it's pure functions and dataclasses, no I/O.
3. Refusal records carry the same JSON shape as success records and
   land in the ops log atomically with ``f.flush(); os.fsync(...)``
   before close.
4. Token consumed on ``authorize``, refunded only on broker-side
   transient failures (network, auth). Substantive rejections (broker
   rejected the order) DO NOT refund.
5. ``max_loss > 100`` requires ``i_understand_and_consent = true`` at
   config load. There is no code ceiling above that.
6. Categorically rejected shapes (naked short call, equity short sell,
   crypto short, future short without offset) stay rejected regardless
   of cap or consent.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tasty.api.base import BrokerOrderRejectedError, BrokerState, OrderPreview

if TYPE_CHECKING:
    pass


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

REASON_MAX_LEN: int = 200
MAX_LOSS_CONSENT_THRESHOLD: Decimal = Decimal("100")
DEFAULT_BUCKET_CAPACITY: int = 20
DEFAULT_REFILL_SECONDS: int = 60
OPS_LOG_CAPACITY: int = 200

_ALLOWED_SAFETY_KEYS: frozenset[str] = frozenset(
    {
        "allow",
        "max_loss",
        "i_understand_and_consent",
        "market_order_buffer",
        "stop_order_buffer",
        "bucket_capacity",
        "refill_seconds",
        "warn_threshold_max_loss_used",
    }
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SafetyConfigError(Exception):
    """Raised at config load when the safety section is invalid."""


class UnboundedLossError(Exception):
    """Raised by ``tasty.loss`` when an order shape has undefined max loss.

    The safety layer catches this in ``authorize`` callers and converts
    it into a refusal record with ``error = "shape blocked: <reason>"``.
    """


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OpRecord:
    """One MCP tool invocation — success or refusal, same shape either way."""

    op_id: str
    timestamp: str
    tool: str
    requested: dict[str, Any]
    actual: dict[str, Any]
    rate_limited: bool
    max_loss_used_before: Decimal
    max_loss_used_after: Decimal
    max_loss_cap: Decimal
    candidate_max_loss: Decimal
    reason: str | None = None
    error: str | None = None
    broker_response: dict[str, Any] | None = None


@dataclass(frozen=True)
class Authorization:
    """Result of ``SafetyState.authorize``."""

    proceed: bool
    rec: OpRecord


# ---------------------------------------------------------------------------
# Channel spec
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChannelSpec:
    name: str
    max_loss_consent_threshold: Decimal
    bucket_capacity_default: int
    refill_seconds_default: int


BROKER_CHANNEL: ChannelSpec = ChannelSpec(
    name="broker",
    max_loss_consent_threshold=MAX_LOSS_CONSENT_THRESHOLD,
    bucket_capacity_default=DEFAULT_BUCKET_CAPACITY,
    refill_seconds_default=DEFAULT_REFILL_SECONDS,
)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SafetyConfig:
    allow: bool
    max_loss: Decimal
    i_understand_and_consent: bool
    market_order_buffer: Decimal
    stop_order_buffer: Decimal
    bucket_capacity: int
    refill_seconds: int
    warn_threshold_pct: int

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> SafetyConfig:
        """Validate + construct. Raises ``SafetyConfigError`` on rule
        violations; the error message names the offending key.
        """
        unknown = set(raw.keys()) - _ALLOWED_SAFETY_KEYS
        if unknown:
            raise SafetyConfigError(
                f"unknown safety keys: {sorted(unknown)}. "
                f"Allowed: {sorted(_ALLOWED_SAFETY_KEYS)}"
            )

        allow = bool(raw.get("allow", False))

        try:
            max_loss = Decimal(str(raw.get("max_loss", 100)))
        except Exception as exc:  # pragma: no cover  - Decimal raises a few types
            raise SafetyConfigError(f"safety.max_loss: not parseable ({exc})") from exc
        if max_loss < 0:
            raise SafetyConfigError(f"safety.max_loss must be >= 0 (got {max_loss})")

        consent = bool(raw.get("i_understand_and_consent", False))
        if max_loss > MAX_LOSS_CONSENT_THRESHOLD and not consent:
            raise SafetyConfigError(
                f"safety.max_loss = {max_loss} > {MAX_LOSS_CONSENT_THRESHOLD} "
                "requires i_understand_and_consent = true. "
                "This is the deliberate friction for raising the cap."
            )

        try:
            mbuf = Decimal(str(raw.get("market_order_buffer", "0.01")))
        except Exception as exc:
            raise SafetyConfigError(f"safety.market_order_buffer: {exc}") from exc
        if mbuf < 0 or mbuf > 1:
            raise SafetyConfigError(
                f"safety.market_order_buffer must be in [0, 1] (got {mbuf})"
            )

        try:
            sbuf = Decimal(str(raw.get("stop_order_buffer", "0.02")))
        except Exception as exc:
            raise SafetyConfigError(f"safety.stop_order_buffer: {exc}") from exc
        if sbuf < 0 or sbuf > 1:
            raise SafetyConfigError(
                f"safety.stop_order_buffer must be in [0, 1] (got {sbuf})"
            )

        bucket_capacity = int(raw.get("bucket_capacity", DEFAULT_BUCKET_CAPACITY))
        if bucket_capacity < 0:
            raise SafetyConfigError(
                f"safety.bucket_capacity must be >= 0 (got {bucket_capacity})"
            )

        refill_seconds = int(raw.get("refill_seconds", DEFAULT_REFILL_SECONDS))
        if refill_seconds <= 0:
            raise SafetyConfigError(
                f"safety.refill_seconds must be > 0 (got {refill_seconds}). "
                "Zero refill = infinite token rate, defeats rate limiting."
            )

        warn_pct = int(raw.get("warn_threshold_max_loss_used", 75))
        if warn_pct < 0 or warn_pct > 100:
            raise SafetyConfigError(
                f"safety.warn_threshold_max_loss_used must be in [0, 100] (got {warn_pct})"
            )

        return cls(
            allow=allow,
            max_loss=max_loss,
            i_understand_and_consent=consent,
            market_order_buffer=mbuf,
            stop_order_buffer=sbuf,
            bucket_capacity=bucket_capacity,
            refill_seconds=refill_seconds,
            warn_threshold_pct=warn_pct,
        )


# ---------------------------------------------------------------------------
# Token bucket
# ---------------------------------------------------------------------------


@dataclass
class TokenBucket:
    """Steady-rate refill bucket. ``last_refill`` anchors on token-mint
    time, not consume time — consuming the last token does NOT bump the
    anchor.
    """

    capacity: int
    refill_seconds: int
    tokens: int = 0
    last_refill: float = 0.0

    def _maybe_refill(self, now: float) -> None:
        if self.refill_seconds <= 0:
            return
        elapsed = now - self.last_refill
        if elapsed < self.refill_seconds:
            return
        new_tokens = int(elapsed // self.refill_seconds)
        # Advance anchor by exactly the time covered by minted tokens —
        # this preserves "next mint at" semantics regardless of whether
        # tokens were capped on the way in.
        self.last_refill += new_tokens * self.refill_seconds
        self.tokens = min(self.capacity, self.tokens + new_tokens)

    def consume(self, now: float | None = None) -> bool:
        if now is None:
            now = time.time()
        self._maybe_refill(now)
        if self.tokens <= 0:
            return False
        self.tokens -= 1
        return True

    def refund(self) -> None:
        if self.tokens < self.capacity:
            self.tokens += 1


# ---------------------------------------------------------------------------
# Ops log sink
# ---------------------------------------------------------------------------


def _decimal_to_str(obj: Any) -> Any:
    """Recursively convert ``Decimal`` to ``str`` for JSON serialization.

    ``json.dumps(..., default=str)`` would lose nested Decimals inside
    ``actual``/``requested`` dicts because those are walked before the
    ``default`` fallback runs on each leaf. This walks first.
    """
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, dict):
        return {  # pyright: ignore[reportUnknownVariableType]
            k: _decimal_to_str(v) for k, v in obj.items()  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
        }
    if isinstance(obj, (list, tuple)):
        return [  # pyright: ignore[reportUnknownVariableType]
            _decimal_to_str(x) for x in obj  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
        ]
    return obj


class OpsLogSink:
    """Atomic-append ops log + in-memory ring."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._ring: list[OpRecord] = []
        self._lock = threading.Lock()

    def append(self, rec: OpRecord) -> None:
        # Ensure parent dir exists.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Serialize first so a serialization bug doesn't leave a partial line.
        d = _decimal_to_str(asdict(rec))
        line = json.dumps(d, default=str) + "\n"
        with self.path.open("a") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        with self._lock:
            self._ring.append(rec)
            if len(self._ring) > OPS_LOG_CAPACITY:
                # Slice-rebuild rather than pop(0) for amortized cost.
                self._ring = self._ring[-OPS_LOG_CAPACITY:]

    def recent(self, limit: int = 100) -> list[OpRecord]:
        with self._lock:
            tail = self._ring[-limit:] if limit > 0 else []
            return list(reversed(tail))


# ---------------------------------------------------------------------------
# SafetyState
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """ISO 8601 UTC timestamp, second precision, ``Z`` suffix."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_op_id() -> str:
    return uuid.uuid4().hex[:12]


class SafetyState:
    """The safety gate's full lifecycle.

    Public API:
      * ``authorize`` — gate-check + token consume; returns Authorization
      * ``commit`` — record a successful broker call
      * ``rollback`` — record a failed broker call, optionally refund token
      * ``record_read`` — record a read-only tool call (no gate, no token)
      * ``current_max_loss_used`` — wrapper over ``loss.compute_portfolio_max_loss``
    """

    def __init__(
        self,
        config: SafetyConfig,
        sink: OpsLogSink,
        spec: ChannelSpec = BROKER_CHANNEL,
    ) -> None:
        self.config = config
        self.sink = sink
        self.spec = spec
        self.bucket = TokenBucket(
            capacity=config.bucket_capacity,
            refill_seconds=config.refill_seconds,
            tokens=config.bucket_capacity,
            last_refill=time.time(),
        )

    def authorize(
        self,
        *,
        tool_name: str,
        broker_state: BrokerState,
        candidate_max_loss: Decimal,
        preview: OrderPreview | None,
        requested_args: dict[str, Any],
        reason: str | None = None,
    ) -> Authorization:
        # Type discipline: candidate_max_loss must be a Decimal. None is
        # not accepted — callers translate UnboundedLossError into a
        # refusal before reaching authorize, OR they pass a sentinel
        # large value (e.g. cap + 1) to force the cap branch. The latter
        # is cleaner because the refusal record then says "shape blocked"
        # rather than "max-loss cap" by inspection of the error string
        # the caller passed via a side channel — but for now the contract
        # is "authorize gets a Decimal; shape rejection is the caller's
        # job." See test_authorize_records_shape_block_when_caller_translates.
        if candidate_max_loss is None or not isinstance(candidate_max_loss, Decimal):  # type: ignore[unreachable]
            raise TypeError(
                "candidate_max_loss must be a Decimal — shape rejection "
                "should be translated by the caller before authorize."
            )

        op_id = _new_op_id()
        timestamp = _now_iso()
        cap = self.config.max_loss
        used_before = self.current_max_loss_used(broker_state)
        norm_reason = normalize_reason(reason)

        def _refusal(error: str, *, rate_limited: bool = False) -> Authorization:
            rec = OpRecord(
                op_id=op_id,
                timestamp=timestamp,
                tool=tool_name,
                requested=requested_args,
                actual={},
                rate_limited=rate_limited,
                max_loss_used_before=used_before,
                max_loss_used_after=used_before,  # refused — no advance
                max_loss_cap=cap,
                candidate_max_loss=candidate_max_loss,
                reason=norm_reason,
                error=error,
                broker_response=None,
            )
            self.sink.append(rec)
            return Authorization(proceed=False, rec=rec)

        # 1. Allow gate (checked BEFORE bucket consume — see
        #    test_allow_false_does_not_consume_token).
        if not self.config.allow:
            return _refusal("config gate: safety.allow=false")

        # 2. Token bucket. ``consume`` returns False when empty; rate
        #    limit refusal does not consume (already empty).
        if not self.bucket.consume():
            return _refusal(
                f"rate-limited: write tool bucket empty "
                f"(refills 1 per {self.config.refill_seconds}s)",
                rate_limited=True,
            )

        # 3. Cap check. NO refund on cap failure — the bucket is the
        #    brake on bad agent decisions.
        #
        #    Closing orders (candidate_max_loss == 0) are always allowed,
        #    even if used_before is already over the cap (e.g. an
        #    unfavorable market move pushed us over). Refusing closes
        #    when over-cap would create a deadlock — the only way to
        #    get back under is to close, but closing would be refused.
        used_after = used_before + candidate_max_loss
        if candidate_max_loss > 0 and used_after > cap:
            return _refusal(
                f"max-loss cap: ${used_before} used + ${candidate_max_loss} "
                f"candidate = ${used_after} > ${cap} cap"
            )

        # 4. Approved. Build the success-track record (caller commits
        #    or rolls back; we don't append yet).
        rec = OpRecord(
            op_id=op_id,
            timestamp=timestamp,
            tool=tool_name,
            requested=requested_args,
            actual={},
            rate_limited=False,
            max_loss_used_before=used_before,
            max_loss_used_after=used_after,
            max_loss_cap=cap,
            candidate_max_loss=candidate_max_loss,
            reason=norm_reason,
            error=None,
            broker_response=None,
        )
        return Authorization(proceed=True, rec=rec)

    def commit(self, rec: OpRecord, broker_response: dict[str, Any]) -> OpRecord:
        committed = OpRecord(
            op_id=rec.op_id,
            timestamp=rec.timestamp,
            tool=rec.tool,
            requested=rec.requested,
            actual=broker_response,
            rate_limited=rec.rate_limited,
            max_loss_used_before=rec.max_loss_used_before,
            max_loss_used_after=rec.max_loss_used_after,
            max_loss_cap=rec.max_loss_cap,
            candidate_max_loss=rec.candidate_max_loss,
            reason=rec.reason,
            error=None,
            broker_response=broker_response,
        )
        self.sink.append(committed)
        return committed

    def rollback(
        self,
        rec: OpRecord,
        error: BaseException,
        *,
        refund: bool,
    ) -> OpRecord:
        if refund:
            self.bucket.refund()
        rolled = OpRecord(
            op_id=rec.op_id,
            timestamp=rec.timestamp,
            tool=rec.tool,
            requested=rec.requested,
            actual={},
            rate_limited=rec.rate_limited,
            max_loss_used_before=rec.max_loss_used_before,
            # rollback: no advance; the order didn't go through.
            max_loss_used_after=rec.max_loss_used_before,
            max_loss_cap=rec.max_loss_cap,
            candidate_max_loss=rec.candidate_max_loss,
            reason=rec.reason,
            error=str(error) if str(error) else type(error).__name__,
            broker_response=None,
        )
        self.sink.append(rolled)
        return rolled

    def record_read(
        self,
        *,
        tool_name: str,
        requested_args: dict[str, Any],
        broker_response: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> OpRecord:
        rec = OpRecord(
            op_id=_new_op_id(),
            timestamp=_now_iso(),
            tool=tool_name,
            requested=requested_args,
            actual=broker_response if broker_response is not None else {},
            rate_limited=False,
            max_loss_used_before=Decimal("0"),
            max_loss_used_after=Decimal("0"),
            max_loss_cap=self.config.max_loss,
            candidate_max_loss=Decimal("0"),
            reason=None,
            error=error,
            broker_response=broker_response,
        )
        self.sink.append(rec)
        return rec

    def current_max_loss_used(self, broker_state: BrokerState) -> Decimal:
        # Local import to keep the module-load dependency graph one-way:
        # loss imports safety, not the other way around at import time.
        from tasty.loss import compute_portfolio_max_loss

        return compute_portfolio_max_loss(
            positions=broker_state.positions,
            working_orders=broker_state.working_orders,
            quotes=broker_state.quotes,
            market_buffer=self.config.market_order_buffer,
            stop_buffer=self.config.stop_order_buffer,
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def normalize_reason(raw: str | None) -> str | None:
    """Clip to ``REASON_MAX_LEN``, normalize blank to None."""
    if raw is None:
        return None
    if not raw.strip():
        return None
    return raw[:REASON_MAX_LEN]


def should_refund(error: BaseException) -> bool:
    """``BrokerOrderRejectedError`` does NOT refund; everything else does."""
    return not isinstance(error, BrokerOrderRejectedError)

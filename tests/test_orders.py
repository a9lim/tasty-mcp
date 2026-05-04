"""Tests for ``tasty.orders``.

Focused on the pure utilities (tick rounding). The SDK-NewOrder builders
are exercised end-to-end by the dry-run integration test in task #9; here
we verify the pure-Python helpers that don't require an SDK instrument
mock.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_UP, Decimal

from tasty.orders import credit_aware_round, mes_option_tick, round_to_tick


class TestRoundToTick:
    def test_quarter_tick_rounds_correctly(self) -> None:
        assert round_to_tick(Decimal("1.10"), Decimal("0.25")) == Decimal("1.00")
        assert round_to_tick(Decimal("1.13"), Decimal("0.25")) == Decimal("1.25")
        assert round_to_tick(Decimal("1.37"), Decimal("0.25")) == Decimal("1.25")

    def test_nickel_tick(self) -> None:
        # The exact case Decimal.quantize fails on:
        # Decimal("1.03").quantize(Decimal("0.05")) == Decimal("1.03"), wrong.
        assert round_to_tick(Decimal("1.03"), Decimal("0.05")) == Decimal("1.05")
        assert round_to_tick(Decimal("1.07"), Decimal("0.05")) == Decimal("1.05")

    def test_zero_tick_returns_unchanged(self) -> None:
        assert round_to_tick(Decimal("1.234"), Decimal("0")) == Decimal("1.234")

    def test_negative_tick_returns_unchanged(self) -> None:
        # Defensive: a negative tick is nonsense, just pass through.
        assert round_to_tick(Decimal("1.234"), Decimal("-0.05")) == Decimal("1.234")

    def test_round_down_caps_credit(self) -> None:
        # Credit at $1.07, nickel ticks → $1.05 (you accept slightly less)
        assert round_to_tick(Decimal("1.07"), Decimal("0.05"), ROUND_DOWN) == Decimal("1.05")

    def test_round_up_pays_more_for_debit(self) -> None:
        # Debit -$0.23 → -$0.25 (pay slightly more to fill)
        assert round_to_tick(Decimal("-0.23"), Decimal("0.05"), ROUND_UP) == Decimal("-0.25")


class TestMesOptionTick:
    def test_below_5_uses_nickel(self) -> None:
        assert mes_option_tick(Decimal("4.99")) == Decimal("0.05")
        assert mes_option_tick(Decimal("0.05")) == Decimal("0.05")
        assert mes_option_tick(Decimal("0")) == Decimal("0.05")

    def test_at_or_above_5_uses_quarter(self) -> None:
        assert mes_option_tick(Decimal("5.00")) == Decimal("0.25")
        assert mes_option_tick(Decimal("10.50")) == Decimal("0.25")

    def test_threshold_is_absolute_value(self) -> None:
        # The threshold is on |price|, not signed price — a debit close
        # at -$5.20 is in the 0.25-tick zone same as +$5.20.
        assert mes_option_tick(Decimal("-5.20")) == Decimal("0.25")
        assert mes_option_tick(Decimal("-4.99")) == Decimal("0.05")


class TestCreditAwareRound:
    def test_positive_credit_rounds_down(self) -> None:
        # $1.07 credit, nickel tick → $1.05 (away from us in our favor at fill)
        assert credit_aware_round(Decimal("1.07"), Decimal("0.05")) == Decimal("1.05")

    def test_negative_debit_rounds_away_from_zero(self) -> None:
        # -$0.23 debit, nickel tick → -$0.25 (pay more for fillable price)
        assert credit_aware_round(Decimal("-0.23"), Decimal("0.05")) == Decimal("-0.25")

    def test_zero_returns_zero(self) -> None:
        # Edge: 0 falls into the negative branch, but ROUND_UP of 0 is 0.
        assert credit_aware_round(Decimal("0"), Decimal("0.05")) == Decimal("0")

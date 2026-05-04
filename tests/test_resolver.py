"""Symbol resolution dispatch."""

from __future__ import annotations

from decimal import Decimal

import pytest

from tasty.resolver import AmbiguousSymbolError, resolve


class TestEquity:
    def test_basic_ticker(self) -> None:
        r = resolve("AAPL")
        assert r.instrument_type == "equity"
        assert r.base_symbol == "AAPL"
        assert r.multiplier == 1

    def test_lowercase_normalized(self) -> None:
        r = resolve("aapl")
        assert r.base_symbol == "AAPL"

    def test_short_ticker(self) -> None:
        r = resolve("F")
        assert r.instrument_type == "equity"

    def test_dotted_ticker(self) -> None:
        # BRK.B style
        r = resolve("BRK.B")
        assert r.instrument_type == "equity"


class TestEquityOption:
    def test_occ_pattern(self) -> None:
        # AAPL 2026-06-19 P 150
        r = resolve("AAPL  260619P00150000")
        assert r.instrument_type == "equity_option"
        assert r.option_type == "P"
        assert r.strike == Decimal("150")
        assert r.expiration == "2026-06-19"
        assert r.underlying_symbol == "AAPL"
        assert r.multiplier == 100

    def test_occ_call(self) -> None:
        r = resolve("SPY   260315C00450000")
        assert r.instrument_type == "equity_option"
        assert r.option_type == "C"
        assert r.strike == Decimal("450")
        assert r.underlying_symbol == "SPY"

    def test_occ_no_extra_spaces(self) -> None:
        r = resolve("AAPL260619P00150000")
        assert r.instrument_type == "equity_option"
        assert r.underlying_symbol == "AAPL"

    def test_occ_fractional_strike(self) -> None:
        # $150.50 strike = "00150500"
        r = resolve("AAPL  260619C00150500")
        assert r.strike == Decimal("150.500")


class TestFuture:
    def test_basic_micro(self) -> None:
        r = resolve("/MES")
        assert r.instrument_type == "future"
        assert r.multiplier == 5

    def test_basic_full(self) -> None:
        r = resolve("/ES")
        assert r.instrument_type == "future"
        assert r.multiplier == 50

    def test_with_contract_code(self) -> None:
        # /MES H4 = March 2024 micro S&P
        r = resolve("/MES H4")
        assert r.instrument_type == "future"
        assert r.multiplier == 5

    def test_unknown_future_default_multiplier(self) -> None:
        r = resolve("/XYZ")
        assert r.instrument_type == "future"
        # Unknown futures default to multiplier=1; safety gate underestimates
        # but the cap will still bound (just less precisely).
        assert r.multiplier == 1


class TestFutureOption:
    def test_basic(self) -> None:
        r = resolve("/MES  260619C5000")
        assert r.instrument_type == "future_option"
        assert r.option_type == "C"
        assert r.strike == Decimal("5000")
        assert r.expiration == "2026-06-19"
        assert r.underlying_symbol == "/MES"
        # Inherits the underlying future's multiplier.
        assert r.multiplier == 5


class TestCrypto:
    def test_btc_usd(self) -> None:
        r = resolve("BTC/USD")
        assert r.instrument_type == "crypto"
        assert r.multiplier == 1

    def test_eth_usd(self) -> None:
        r = resolve("ETH/USD")
        assert r.instrument_type == "crypto"

    def test_usdc_quote(self) -> None:
        r = resolve("BTC/USDC")
        assert r.instrument_type == "crypto"


class TestForex:
    def test_eur_usd(self) -> None:
        r = resolve("EUR/USD")
        assert r.instrument_type == "forex"

    def test_gbp_jpy(self) -> None:
        r = resolve("GBP/JPY")
        assert r.instrument_type == "forex"

    def test_aud_cad(self) -> None:
        r = resolve("AUD/CAD")
        assert r.instrument_type == "forex"

    def test_btc_usd_remains_crypto_not_forex(self) -> None:
        # BTC is not a fiat code → still routes to crypto.
        r = resolve("BTC/USD")
        assert r.instrument_type == "crypto"


class TestWarrant:
    def test_basic_warrant(self) -> None:
        r = resolve("ABCD.W")
        assert r.instrument_type == "warrant"

    def test_ws_suffix(self) -> None:
        r = resolve("XYZ.WS")
        assert r.instrument_type == "warrant"


class TestBond:
    def test_b_prefix(self) -> None:
        r = resolve("B-912828X88")
        assert r.instrument_type == "bond"

    def test_cusip_alphanumeric(self) -> None:
        # 9-char alphanumeric with mixed letters and digits
        r = resolve("912828AB7")
        assert r.instrument_type == "bond"

    def test_pure_digit_string_is_not_cusip(self) -> None:
        # CUSIPs require at least one letter to be recognized; pure-digit
        # strings would otherwise collide with weird ticker symbols.
        with pytest.raises(AmbiguousSymbolError):
            resolve("123456789")

    def test_pure_letters_are_not_cusip(self) -> None:
        # 9 letters without digits → ticker-shaped, but length 9 is too
        # long for an equity ticker. Should fail the equity regex too.
        with pytest.raises(AmbiguousSymbolError):
            resolve("ABCDEFGHI")


class TestErrors:
    def test_empty_raises(self) -> None:
        with pytest.raises(AmbiguousSymbolError, match="empty"):
            resolve("")

    def test_whitespace_only_raises(self) -> None:
        with pytest.raises(AmbiguousSymbolError):
            resolve("   ")

    def test_garbage_raises_with_suggestion(self) -> None:
        with pytest.raises(AmbiguousSymbolError) as exc_info:
            resolve("$$$###")
        assert exc_info.value.suggestion is not None
        assert "ticker" in exc_info.value.suggestion.lower()


class TestPrecedence:
    """Edge cases where multiple patterns could match — make sure we pick
    the right one.
    """

    def test_occ_beats_equity(self) -> None:
        # An OCC option string starts with letters too. Must not be
        # mis-resolved as a long equity ticker.
        r = resolve("AAPL  260619P00150000")
        assert r.instrument_type == "equity_option"

    def test_futures_option_beats_future(self) -> None:
        # /MES with extra suffix is a futures option, not the future.
        r = resolve("/MES  260619C5000")
        assert r.instrument_type == "future_option"

    def test_future_beats_crypto_for_leading_slash(self) -> None:
        # /MES has leading slash — could not be crypto (which has slash
        # in the middle).
        r = resolve("/MES")
        assert r.instrument_type == "future"

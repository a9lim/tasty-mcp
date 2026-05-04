"""Symbol → instrument-type dispatcher.

Pure parser: takes a free-form symbol string the LLM passed to a tool
(``buy("AAPL", ...)``, ``sell("/MES", ...)``, ``info("BTC/USD")``) and
returns a ``ResolvedSymbol`` with enough metadata for the safety layer
to compute max-loss without an SDK lookup.

The actual broker-side instrument fetch (``Equity.get()``, ``Option.get()``,
``Future.get()``, ...) happens in ``tasty.api.tastytrade``; this module
only reads the shape of the string.

Detection rules (in order):

1. OCC option pattern (``[ROOT][YYMMDD][CP][8-digit-strike]``) — equity option
2. Futures options (``/ROOT [YYMMDD][CP][strike]``) — futures option
3. Futures (``/ROOT`` or ``/ROOT M4`` for month code) — future
4. Crypto (``X/USD``, ``X/USDT``, etc.) — crypto
5. Bonds (``B-`` prefix or 9-char CUSIP) — bond
6. Otherwise — equity
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal


class AmbiguousSymbolError(Exception):
    """Raised when a symbol can't be unambiguously resolved.

    The caller surfaces this as a refusal record with the suggestion
    string so the agent knows what to retry with.
    """

    def __init__(self, message: str, suggestion: str | None = None) -> None:
        super().__init__(message)
        self.suggestion = suggestion


@dataclass(frozen=True)
class ResolvedSymbol:
    instrument_type: str
    raw_symbol: str
    base_symbol: str  # cleaned-up form for SDK lookup
    multiplier: int
    strike: Decimal | None = None
    option_type: str | None = None  # "C" | "P"
    expiration: str | None = None  # ISO YYYY-MM-DD
    underlying_symbol: str | None = None


# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------

# OCC equity option: 1-6 char root (letters/dot), then optional spaces, then
# YYMMDD, then C or P, then 8-digit strike (price × 1000).
_OCC_OPTION = re.compile(
    r"^(?P<root>[A-Z][A-Z.]{0,5})\s*"
    r"(?P<exp>\d{6})"
    r"(?P<cp>[CP])"
    r"(?P<strike>\d{8})$"
)

# Futures option: /ROOT then optional spaces and contract code, then YYMMDD,
# then C/P, then variable strike (futures option strikes don't always pad
# to 8 digits the way OCC does).
_FUTURES_OPTION = re.compile(
    r"^/(?P<root>[A-Z]{1,4})\s*"
    r"(?P<contract>[A-Z]\d)?\s*"
    r"(?P<exp>\d{6})"
    r"(?P<cp>[CP])"
    r"(?P<strike>\d+)$"
)

# Futures: /ROOT or /ROOT contract-code (e.g., /MES H4 = March 2024 /MES)
_FUTURE = re.compile(r"^/(?P<root>[A-Z]{1,4})(\s+[A-Z]\d)?$")

# Crypto: X/USD, X/USDT, X/USDC. Distinguished from futures (which start
# with /) and from forex (whose base is a fiat currency code).
_CRYPTO = re.compile(r"^(?P<base>[A-Z]{2,5})/(?P<quote>USD|USDT|USDC)$")

# Forex: ISO-4217 fiat code on both sides (e.g. EUR/USD, GBP/JPY).
# Distinguished from crypto by the base being a known fiat ticker.
_FOREX = re.compile(r"^(?P<base>[A-Z]{3})/(?P<quote>[A-Z]{3})$")

# Known fiat currency codes — any X/Y pair where X is in this set routes
# to forex rather than crypto. Curated to the major + common minor
# currencies tastytrade-style brokers cover. Update as needed.
_FIAT_CODES: frozenset[str] = frozenset({
    "USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD", "CNY",
    "HKD", "SGD", "INR", "BRL", "MXN", "ZAR", "KRW", "NOK", "SEK",
    "DKK", "PLN", "RUB", "TRY", "ILS", "AED", "SAR", "THB", "PHP",
    "MYR", "IDR", "TWD", "VND", "CZK", "HUF", "RON", "BGN", "HRK",
})

# Warrant: ticker followed by ".W" or ".WS" suffix (Tastytrade convention).
_WARRANT = re.compile(r"^(?P<root>[A-Z]{1,5})\.WS?$")

# CUSIP: 9 alphanumeric chars, no leading slash, mixed letters and digits.
# The mixed-content check rules out most equities (which are pure letters).
_CUSIP = re.compile(r"^(?=.*\d)(?=.*[A-Z])[A-Z0-9]{9}$")


# ---------------------------------------------------------------------------
# Multiplier defaults
# ---------------------------------------------------------------------------

# Standard equity option multiplier is 100 universally. Mini-options (10x)
# and weeklies (still 100x) don't change this.
_EQUITY_OPTION_MULTIPLIER = 100

# Futures multipliers — common contracts. The agent should pass an explicit
# ``multiplier`` override when trading anything not on this list, otherwise
# the resolver returns 1 and the safety gate underestimates max-loss.
# v1 approach: default unknown futures to multiplier=1 + log a warning.
# v2: extend this table from the SDK's instrument metadata.
_FUTURES_MULTIPLIERS: dict[str, int] = {
    "/MES": 5,
    "/ES": 50,
    "/MNQ": 2,
    "/NQ": 20,
    "/MYM": 1,  # technically 0.50 — round up to be conservative
    "/YM": 5,
    "/RTY": 50,
    "/M2K": 5,
    "/MGC": 10,
    "/GC": 100,
    "/MCL": 100,
    "/CL": 1000,
    "/MBT": 1,  # technically 0.10 — conservative
    "/MET": 1,  # technically 0.10 — conservative
    "/ZB": 1000,
    "/ZN": 1000,
    "/ZF": 1000,
    "/ZT": 2000,
    "/6E": 125000,
    "/6J": 12500000,  # JPY pairs use a 0.0001 quote
    "/6B": 62500,
    "/6A": 100000,
    "/6C": 100000,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _expiration_to_iso(yymmdd: str) -> str:
    year = 2000 + int(yymmdd[0:2])
    month = int(yymmdd[2:4])
    day = int(yymmdd[4:6])
    return f"{year:04d}-{month:02d}-{day:02d}"


def _occ_strike(strike8: str) -> Decimal:
    # OCC strike encoding: integer × 1000 (so $150.00 = "00150000")
    return Decimal(strike8) / Decimal("1000")


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def resolve(symbol: str) -> ResolvedSymbol:
    """Parse a symbol and return a ``ResolvedSymbol``.

    Raises ``AmbiguousSymbolError`` for inputs that don't unambiguously
    match any known pattern.
    """
    raw = symbol
    s = symbol.strip().upper()
    if not s:
        raise AmbiguousSymbolError("empty symbol")

    # 1. Equity option (OCC) — try tightest pattern first.
    m = _OCC_OPTION.match(s)
    if m:
        return ResolvedSymbol(
            instrument_type="equity_option",
            raw_symbol=raw,
            base_symbol=s,
            multiplier=_EQUITY_OPTION_MULTIPLIER,
            strike=_occ_strike(m.group("strike")),
            option_type=m.group("cp"),
            expiration=_expiration_to_iso(m.group("exp")),
            underlying_symbol=m.group("root").strip("."),
        )

    # 2. Futures option.
    m = _FUTURES_OPTION.match(s)
    if m:
        root = "/" + m.group("root")
        # Futures option strikes are integers (no implicit ÷1000) — see
        # /MES options at e.g. "5000" for $5000 strike.
        return ResolvedSymbol(
            instrument_type="future_option",
            raw_symbol=raw,
            base_symbol=s,
            multiplier=_FUTURES_MULTIPLIERS.get(root, 1),
            strike=Decimal(m.group("strike")),
            option_type=m.group("cp"),
            expiration=_expiration_to_iso(m.group("exp")),
            underlying_symbol=root,
        )

    # 3. Future (must be checked AFTER futures-option to avoid /MES H4 false-positive).
    m = _FUTURE.match(s)
    if m:
        root = "/" + m.group("root")
        return ResolvedSymbol(
            instrument_type="future",
            raw_symbol=raw,
            base_symbol=s,
            multiplier=_FUTURES_MULTIPLIERS.get(root, 1),
        )

    # 4. Forex: X/Y where X is a known fiat code. Checked BEFORE crypto
    #    so EUR/USD doesn't get mis-resolved as crypto. SDK 12.4.1 has
    #    Forex.get() but not Forex.build_leg() — so forex is info-only;
    #    place_order will raise BrokerError if the operator tries to
    #    trade.
    m = _FOREX.match(s)
    if m and m.group("base") in _FIAT_CODES:
        return ResolvedSymbol(
            instrument_type="forex",
            raw_symbol=raw,
            base_symbol=s,
            multiplier=1,
        )

    # 5. Crypto. Catches anything else with the X/USDish pattern (BTC/USD,
    #    ETH/USD, LTC/USD, etc.). Tradeable via SDK's Cryptocurrency.
    m = _CRYPTO.match(s)
    if m:
        return ResolvedSymbol(
            instrument_type="crypto",
            raw_symbol=raw,
            base_symbol=s,
            multiplier=1,
        )

    # 6. Warrants: TICKER.W or TICKER.WS. SDK has Warrant.get() but not
    #    build_leg() — info-only like forex; place_order raises.
    m = _WARRANT.match(s)
    if m:
        return ResolvedSymbol(
            instrument_type="warrant",
            raw_symbol=raw,
            base_symbol=s,
            multiplier=1,
        )

    # 7. Bonds: explicit B- prefix or 9-char CUSIP. SDK 12.4.1 has NO
    #    Bond class — bonds are queried via the corporate-actions
    #    endpoint and not directly tradeable through the standard order
    #    interface. resolver still tags them so margin/info paths can
    #    surface a useful error.
    if s.startswith("B-"):
        return ResolvedSymbol(
            instrument_type="bond",
            raw_symbol=raw,
            base_symbol=s,
            multiplier=10,  # face value per percent quote (95.5 × 10 × qty)
        )
    if _CUSIP.match(s):
        return ResolvedSymbol(
            instrument_type="bond",
            raw_symbol=raw,
            base_symbol=s,
            multiplier=10,
        )

    # 6. Equity (default). Validate it looks like a ticker — letters,
    # optional dot, length 1-6.
    if re.match(r"^[A-Z][A-Z.]{0,5}$", s):
        return ResolvedSymbol(
            instrument_type="equity",
            raw_symbol=raw,
            base_symbol=s,
            multiplier=1,
        )

    raise AmbiguousSymbolError(
        f"could not resolve symbol {raw!r}",
        suggestion=(
            "Use a plain ticker (e.g. 'AAPL'), an OCC option string "
            "(e.g. 'AAPL  260619P00150000'), a futures symbol "
            "(e.g. '/MES'), a crypto pair (e.g. 'BTC/USD'), or a "
            "bond CUSIP."
        ),
    )

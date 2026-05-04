# CLAUDE.md — tasty-mcp

Working notes for Claude agents editing this repo. Global rules in the
user's `~/.claude/CLAUDE.md` still apply.

## What this is

Single-account MCP server wrapping the Tastytrade API for LLM-driven
trading. The point of this tool — vs. wiring the SDK directly to MCP —
is the **total-max-loss safety gate**: every write tool checks that the
resulting rolling sum of "worst-case loss across the account" stays
under the configured cap. Default $100. Raising past $100 requires an
explicit `i_understand_and_consent = true` in config.

The MCP surface is seven tools: `buy`, `sell`, `tasty_info`, `margin`,
`tasty_cancel`, `tasty_modify`, `tasty_history`. Three are read-only
(`tasty_info`, `margin`, `tasty_history`) and bypass the allow-gate.
Four are writes (`buy`, `sell`, `tasty_cancel`, `tasty_modify`) and run
through `safety.authorize → broker → commit | rollback`.

**Every edit here lives inside the safety envelope.** The envelope is
not decorative. Read `tests/test_safety.py` and `tests/test_loss.py`
front to back before changing anything in `src/tasty/safety.py` or
`src/tasty/loss.py` — those test files are the normative spec for what
the server will and will not do.

## Architecture

```
src/tasty/
  safety.py       # pure Python. zero MCP imports, zero broker SDK imports.
                  # owns cap, allow gate, token bucket, ops log, reason
                  # field, OpRecord shape, ChannelSpec.
  loss.py         # pure functions. per-instrument-shape max-loss formulas.
                  # raises UnboundedLossError for naked short calls,
                  # equity short sells, crypto shorts, future shorts
                  # without offset. SafetyState catches and translates
                  # into refusal records.
  resolver.py     # symbol → instrument-type dispatcher. pure parser.
  orders.py       # SDK NewOrder builders. tick rounding utilities.
                  # Lifted from tasty-bot/bot/orders.py.
  api/
    base.py       # TastyBroker ABC + BrokerError taxonomy
                  # (BrokerNetworkError, BrokerAuthError,
                  # BrokerOrderRejectedError, AccountNotVisibleError) +
                  # Position / Quote / WorkingOrder / BrokerState /
                  # OrderPreview dataclasses. The seam server.py
                  # depends on; new brokers MUST raise these typed
                  # errors, not raw SDK exceptions.
    tastytrade.py # real broker. Wraps tastytrade>=9.0 SDK.
                  # OAuth session, account resolution with diagnostic
                  # message, error normalization. Lifted patterns from
                  # tasty-bot/bot/broker.py.
    mock.py       # MockBroker. Stateful in-memory account. Used by
                  # tests + dry_run. Knows nothing about the SDK.
  server.py       # FastMCP wiring. Description frames byte-for-byte
                  # locked by tests/test_server.py. Handler functions
                  # (handle_buy, handle_sell, ...) split out so they're
                  # testable without the FastMCP runtime.
  config.py       # TOML loader, env-var overrides, schema validation.
                  # Delegates safety section to SafetyConfig.from_raw.
  cli.py          # `tasty` console-script. argparse dispatcher; each
                  # subcommand is a module with `run()` returning rc.
  init.py         # `tasty init` — interactive wizard.
  doctor.py       # `tasty doctor` — read-only connectivity probe.
  dry_run.py      # `tasty dry-run` — MockBroker integration test.
                  # Asserts safety invariants. Exits nonzero on
                  # violation. Run after every nontrivial safety edit.
  live_smoke.py   # `tasty live-smoke` — TTY-gated tiny order in sandbox.
  log.py          # `tasty log` — ops log viewer with stats. Lifted
                  # from rlaif/log.py near-verbatim.
  notify.py       # Optional Discord webhook / iMessage notification.
                  # Falls open on dispatch failure — never blocks an
                  # order.
  installer.py    # `tasty install` / `tasty uninstall` — auto-writer
                  # for 8 MCP clients across 3 formats (JSON, TOML,
                  # YAML). Lifted from rlaif/installer.py with rename.
  snippet.py      # `tasty snippet <client>` — paste-able config emitter
                  # for all 10 clients. Lifted from rlaif/snippet.py.
  _clients.py     # CLIENTS_REGISTRY — single source of truth for per-
                  # client metadata. Lifted from rlaif/_clients.py.
  _util.py        # tiny shared helpers (pretty_json).
```

## Hard rules

1. **Do not add new MCP tools** without explicit user approval. The
   surface (buy, sell, tasty_info, margin, tasty_cancel, tasty_modify,
   tasty_history) is deliberately scoped. No `set_max_loss`, no
   `enable_trading` — those would let the agent neutralize the safety
   layer.

2. **Do not move safety logic out of `safety.py`.** The handler's job
   is `authorize → preview → fire → commit | rollback`, nothing more.
   Cap, allow, token-bucket, ops-log all live in `safety.py`. The
   `loss.py` sibling owns shape-by-shape max-loss math but no I/O and
   no state.

3. **`safety.py` imports nothing from `mcp.*`, nothing from
   `tasty.api.*` runtime code.** It must remain unit-testable without
   an MCP runtime or any broker SDK. The dataclasses
   (`BrokerState`, `OrderPreview`, `Position`, ...) live in
   `api/base.py` because that's a pure-Python module, not a runtime
   one.

4. **Do not weaken the safety gate.** `max_loss > 100` requires
   `i_understand_and_consent = true` at config load. Categorically
   rejected shapes (naked short call, equity short sell, crypto short,
   future short without offset) stay rejected regardless of cap or
   consent. The shapes are coded in `loss.py`; expanding them requires
   a unit test plus operator sign-off.

5. **Ops log refusal entries carry the same shape as success entries.**
   Refusals (allow=false, rate-limited, cap-exceeded, shape-blocked,
   broker-rejected, broker-network) are appended with full schema; the
   `error` and `broker_response` fields are the discriminators. Don't
   silently drop refused calls.

6. **Token accounting:**
   * Consumed on `authorize`.
   * Refunded on `BrokerNetworkError`, `BrokerAuthError` via
     `should_refund` (transient — agent should retry).
   * **NOT** refunded on `BrokerOrderRejectedError` (substantive — the
     broker said no for a real reason; slow the agent down until the
     operator reviews).
   * **NOT** refunded on cap refusals (the bucket is the brake on bad
     agent decisions).
   * **NOT** refunded on shape-block refusals (same reason).
   * Pre-authorize state-fetch failures don't consume the token in the
     first place (the `_run_write_tool` flow records as a read-style
     entry).

7. **All money math uses `Decimal`, never `float`.** The `MockBroker`
   accepts `str | int | Decimal` for prices and quantities and coerces
   internally. Brokers reject off-tick orders — use
   `orders.round_to_tick` + `orders.mes_option_tick` for /MES options
   (0.05 below $5, 0.25 at-or-above).

8. **Account-number mismatch fails loud at startup** with a diagnostic
   listing every visible account on the session — lifted from
   `tasty-bot/bot/broker.py:22-54`. Most setup errors map to this
   diagnostic.

9. **Sandbox / live env is baked at init time.** No runtime toggle.
   Switching requires re-running `tasty init`. The `live-smoke`
   subcommand refuses to fire against any non-sandbox config.

10. **Every write tool internally previews (dry-run) before live
    placement.** The preview is fed into `SafetyState.authorize` so
    the BP effect is part of the safety record, even when the safety
    layer doesn't gate on it directly. New brokers MUST honor the
    preview / place split.

## Sign convention

* **`CandidateOrder.price`** (used by `loss.py`):
  positive = debit (you pay), negative = credit (you receive).
* **SDK `NewOrder.price`** (used by `orders.py`):
  positive = credit (you receive), negative = debit (you pay).

The flip lives at the resolver / orders boundary. `loss.py` uses the
"max loss" sign because positive numbers map directly to "this much you
can lose"; SDK uses the credit sign because tastytrade's API does.

## SDK instrument coverage (12.4.1)

The `tastytrade` SDK 12.4.1 surface, mapped to our resolver tags:

| Resolver tag    | SDK class            | `build_leg` | tradeable |
| --------------- | -------------------- | ----------- | --------- |
| `equity`        | `Equity`             | yes         | yes       |
| `equity_option` | `Option`             | yes         | yes       |
| `future`        | `Future`             | yes         | yes       |
| `future_option` | `FutureOption`       | yes         | yes       |
| `crypto`        | `Cryptocurrency`     | yes         | yes       |
| `forex`         | `Forex`              | no          | info-only |
| `warrant`       | `Warrant`            | no          | info-only |
| `bond`          | (no class)           | n/a         | not in SDK |

Tradeable types route through `TastytradeBroker.lookup_instrument` →
`_unwrap(await <Class>.get(...))` → SDK `NewOrder`. Info-only types
return SDK metadata for `tasty_info` / `margin` queries but raise
`BrokerError` if the operator tries to `buy` / `sell` them. Bonds are
parsed by the resolver so margin-preview can compute a max-loss bound,
but `lookup_instrument` raises with the "no Bond class in SDK" message.

`NestedOptionChain` and `NestedFutureOptionChain` are exposed via
`get_option_chain` / `get_futures_option_chain` for chain enumeration
(useful from `tasty_info(symbol)` to list expirations and strikes).

## Multi-leg max-loss: the payoff-curve sweep

`compute_payoff_max_loss` (in `loss.py`) replaces the specialized
vertical-spread / iron-condor formulas with a single algorithm lifted
from `~/Work/a9lim.github.io/shoals/src/strategy.js:594-678`:

  1. **Asymptotic slope as S → ∞**: sum of signed_qty × multiplier
     across `call` and `stock`-like legs. If slope < 0, the position
     has unbounded loss as the underlying rises — raise
     `UnboundedLossError`. This generalizes the naked-short-call check:
     it correctly handles partial covers (50 shares + 1 short call →
     refused), butterflies (slope = 0, bounded), risk reversals
     (slope ≥ 0, bounded), and any custom multi-leg.
  2. **Kink sampling**: payoff at expiration is piecewise linear in S,
     with kinks at every distinct strike. Evaluate P&L at S = 0 and at
     each strike. The minimum across kinks is the max-loss.
  3. **Refuse mixed expirations**: calendars / diagonals need
     per-time-step modeling that v1 doesn't do. Raise
     `UnboundedLossError("calendar / diagonal spread not yet supported")`.
  4. **Refuse mixed instrument types**: e.g. equity + futures option in
     one order. Single-multiplier slope analysis assumes one underlying.

Subsumed shapes (no longer need specialized formulas):
vertical debit/credit, iron condor, iron butterfly, long/short
strangles + straddles, butterflies (call/put/iron), risk reversals,
broken-wing condors, custom 3+5+ leg structures.

## Adding a new instrument type

1. Add detection rule to `resolver.py` so the symbol parses to a
   `ResolvedSymbol` with the right `instrument_type` tag.
2. Add the max-loss formula to `loss.py`. Every new shape MUST raise
   `UnboundedLossError` for the unbounded variants (e.g. crypto
   short).
3. Add unit tests in `tests/test_loss.py` covering both bounded and
   unbounded variants.
4. Add a NewOrder builder to `orders.py` if the instrument needs a
   custom shape.
5. Add SDK lookup to `api/tastytrade.py` if needed.
6. Update `dry_run.py` to exercise the new path.
7. Document in this file under "Architecture" and in
   `config.example.toml` if relevant.

## Testing

```sh
uv run pytest                           # full suite
uv run pytest tests/test_safety.py      # safety spec
uv run pytest tests/test_loss.py        # max-loss math per shape
uv run pyright                          # strict on src/tasty
uv run ruff check
uv run python -m tasty.dry_run          # safety invariants e2e against MockBroker
```

`dry_run` exits nonzero on any safety invariant violation. Run it after
any nontrivial safety edit.

## Things that look like bugs but are not

* `compute_position_max_loss` for short calls without explicit cover
  info raises `UnboundedLossError`. The portfolio aggregator should
  detect covered-call relationships (long underlying ≥ qty × multiplier)
  before reaching this path. v1 doesn't do that aggregation, so a held
  short call from a previous session will raise. Fix is to expand
  `compute_portfolio_max_loss` to detect covers before walking
  positions individually.
* The cap check uses `if candidate_max_loss > 0 and used_after > cap`
  — i.e., closing orders (candidate=0) are always allowed even when
  already over cap. This avoids a deadlock where the agent can't close
  to get back under cap.
* `OpsLogSink.append` calls `f.flush(); os.fsync(f.fileno())` before
  closing on every write. Cost is one fsync per MCP tool call; on any
  modern SSD this is invisible at human-rate volumes. Don't remove —
  it's the durability promise the audit-log story implies.
* `TokenBucket.last_refill` advances by `new_tokens × refill_seconds`,
  not by elapsed time. This preserves "next mint at" semantics
  regardless of whether tokens were capped on the way in. Same
  rationale rlaif documents.
* `MockBroker.get_state()` snapshots positions + orders + quotes BUT
  the quote dict only contains symbols the operator explicitly
  injected via `set_quote`. The default `get_quote` returns $100 flat
  — fine for tests, do not extend this to imply mark-to-market in
  production scenarios.
* `notify.py` falls open on every dispatch failure — including auth
  failures, rate limits, and network errors. This is intentional: a
  notification failure must NEVER block an order. Failures log at
  warn-level only.

## Style

* Type hints throughout. `pyright strict` on `src/tasty/`.
* No comments that restate the code. Keep the why-comments.
* Error messages are operator-facing. Write them so the operator
  knows how to fix the problem, ideally pointing at the specific TOML
  path (`safety.allow`, `safety.max_loss`, `broker.account_number`).
* Log keys are dotted and tool-prefixed (`tasty.buy.authorized`,
  `tasty.sell.refused`, `tasty.config_error`) so grepping stays easy.

## Deploy / package

`tastytrade>=9.0` is the official async SDK. Same major as tasty-bot;
stay on the same major across the two repos.

`mcp>=1.2.0` is the Python MCP SDK. We use FastMCP (the high-level
decorator API) over stdio.

`structlog`, `httpx`, `tomlkit`, `ruamel-yaml` — same versions as
rlaif. The TOML/YAML round-trip parsers are only used by the installer.

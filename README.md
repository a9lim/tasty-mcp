# tasty-mcp

[![CI](https://github.com/a9lim/tasty-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/a9lim/tasty-mcp/actions/workflows/ci.yml)

Tastytrade MCP server with a total-max-loss safety gate.

> Single-account broker integration that exposes Tastytrade's full
> surface to any LLM agent, gated by a hard cap on total potential
> portfolio max-loss across all open positions and working orders.

## Why

If you want an LLM agent to trade your account, you want one strong
guardrail: "the agent can never expose more than $X to loss". That's
what this is. The cap is enforced on every write tool and stacks
across positions, working orders, and the candidate new order.
Default is $100. Raising past $100 requires an explicit
`i_understand_and_consent = true` in config.

Other guardrails: equity short sells and naked short calls are
categorically rejected (undefined max loss). Closing orders are
always allowed, even when usage is at or above the cap, so the agent
can always reduce exposure. A token-bucket rate limit slows the agent
down on bad decisions.

## MCP tools

| Tool             | Behavior                                                                                                          |
| ---------------- | ----------------------------------------------------------------------------------------------------------------- |
| `buy`            | Open a long position. Routes by symbol shape: equities, options, futures, crypto, bonds.                          |
| `sell`           | Close a long, or open a defined-risk short (cash-secured put, covered call, spread). Auto-detects close vs. open. |
| `tasty_info`     | Account snapshot, quote+position lookup, or order status. Read-only.                                              |
| `margin`         | Preview a hypothetical trade — buying-power effect, fees, candidate max-loss, would-be-refused flag. Read-only.   |
| `tasty_cancel`   | Cancel a working order.                                                                                           |
| `tasty_modify`   | Modify a working order's price or quantity.                                                                       |
| `tasty_history`  | Transaction history. Read-only.                                                                                   |

## Install

```sh
uv tool install tasty-mcp
tasty init                  # interactive setup wizard
tasty doctor                # verify credentials reach your account
tasty install claude-code   # auto-install into your MCP client
```

Supported MCP clients (auto-install): Claude Desktop, Claude Code,
Cursor, Windsurf, Antigravity, OpenCode, Codex, Hermes. VS Code and
Zed have a `tasty snippet` paste-able config since their formats
aren't round-trip-safe.

From source:

```sh
git clone https://github.com/a9lim/tasty-mcp
cd tasty-mcp
uv sync --extra dev
uv run tasty init
```

## Credentials

Sandbox: mint at <https://developer.tastytrade.com>. Free, separate
account, 15-min-delayed quotes.

Live: mint at my.tastytrade.com → Manage → API Access → OAuth
Applications. Required scopes: `read + trade + openid`.

## Configuration

Default location: `~/.config/tasty-mcp/config.toml`, mode 0600. See
[`config.example.toml`](config.example.toml) for the full schema.

Env-var overrides for credentials: `TASTY_CLIENT_SECRET`,
`TASTY_REFRESH_TOKEN`, `TASTY_ACCOUNT_NUMBER`, `TASTY_ENV`.

## Before flipping `allow = true`

1. `tasty doctor` — confirms the account is visible and state is fetchable.
2. `tasty live-smoke --env sandbox` — places + cancels a tiny order in sandbox.
3. Try `margin("AAPL", 1)` from your MCP client — should preview without committing.
4. Try `tasty_info()` — should show $100 cap, 0 used.
5. Set `safety.allow = true` in the config.
6. `buy("AAPL", 1)` should now succeed (well under cap).

## Safety architecture

* `src/tasty/safety.py` is the safety core — pure Python, no MCP
  imports, no broker SDK imports. The token bucket, allow gate, ops
  log, and OpRecord shape live here.
* `src/tasty/loss.py` computes max-loss per shape. `UnboundedLossError`
  for naked short calls / equity short sells / crypto shorts /
  futures shorts without offset. The portfolio aggregator nets
  closing orders against held positions to avoid double-counting.
* `src/tasty/server.py` is the FastMCP wiring. Description frames are
  byte-for-byte locked by tests.
* `src/tasty/api/base.py` is the broker abstraction with a typed
  error taxonomy. `api/tastytrade.py` is the real implementation;
  `api/mock.py` is the in-memory test broker.

See [`CLAUDE.md`](CLAUDE.md) for the architecture deep-dive.

## Testing

```sh
uv run pytest                      # full suite
uv run pyright src/tasty           # strict type-check
uv run ruff check src/tasty tests  # lint
uv run python -m tasty.dry_run     # safety invariants e2e against MockBroker
```

## License

AGPL-3.0-or-later. See [LICENSE](LICENSE).

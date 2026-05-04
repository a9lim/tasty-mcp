# Contributing

Thanks for the interest. A few ground rules for tasty-mcp specifically.

## Before you change anything in `safety.py` or `loss.py`

Read `tests/test_safety.py` and `tests/test_loss.py` front to back.
Those files are the normative spec — the modules implement, the tests
decide what's correct. Changing safety logic without updating the spec
is rejected on review.

After any nontrivial safety edit, run:

```sh
uv run pytest tests/test_safety.py tests/test_loss.py
uv run python -m tasty.dry_run
```

`dry-run` exits nonzero on any safety invariant violation.

## Style

* Type hints throughout. `pyright strict` on `src/tasty`.
* `ruff check` clean.
* All money math in `Decimal`, never `float`.
* Tests for new functionality. Coverage is checked informally — if
  you can't test it, that's usually a smell about the design.

## Commits and PRs

* Small commits, descriptive messages, one logical change per commit.
* PR description: what changed, why, and what tests cover it.
* Mention the safety implications explicitly if any.

## Adding a new instrument type

Walkthrough in `CLAUDE.md` under "Adding a new instrument type".

## Adding a new MCP client to the auto-installer

The registry is `src/tasty/_clients.py`. One entry per client, with a
matching adapter/path-fn in `installer.py` if the client's config
format is round-trip-safe (JSON / TOML / YAML). VS Code and Zed remain
snippet-only because their formats (JSONC, multi-purpose
`settings.json`) aren't safely auto-mutable.

## License

By contributing you agree your contributions are licensed under
AGPL-3.0-or-later, same as the rest of the project.

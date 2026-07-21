"""``tasty`` console-script dispatcher.

Subcommand layout mirrors ``rlaif``: each subcommand lives in its own
module and exposes a ``run()`` returning an exit code. Adding a new
subcommand = new module + one branch in ``main``.

Subcommands:
  serve       — start the MCP server over stdio
  init        — interactive setup wizard
  doctor      — read-only connectivity probe
  install     — auto-install into MCP clients
  uninstall   — remove tasty entries from MCP clients
  snippet     — emit a paste-able config block
  dry-run     — exercise tools against MockBroker (safety invariants)
  live-smoke  — place + cancel a tiny order in sandbox
  log         — view ops log
"""

from __future__ import annotations

import argparse
import asyncio
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tasty",
        description="Tastytrade MCP server with a total-max-loss safety gate.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=False)

    sub.add_parser("serve", help="Start the MCP server over stdio.")
    sub.add_parser("init", help="Interactive setup wizard.")
    sub.add_parser("doctor", help="Read-only connectivity / account probe.")

    install = sub.add_parser("install", help="Auto-install into one or all MCP clients.")
    install.add_argument("client", nargs="?", default=None)
    install.add_argument("--dry-run", action="store_true", dest="install_dry_run")
    install.add_argument("--force", action="store_true")
    install.add_argument("--dev-path", default=None)

    uninstall = sub.add_parser("uninstall", help="Remove tasty entries from MCP clients.")
    uninstall.add_argument("client", nargs="?", default=None)
    uninstall.add_argument("--dry-run", action="store_true", dest="uninstall_dry_run")

    snippet = sub.add_parser("snippet", help="Emit a paste-able config block for an MCP client.")
    snippet.add_argument("client")
    snippet.add_argument("--dev-path", default=None)

    sub.add_parser("dry-run", help="Exercise tools against MockBroker; assert safety invariants.")

    live_smoke = sub.add_parser("live-smoke", help="Place + cancel a tiny order against a real session.")
    live_smoke.add_argument("--env", choices=("sandbox",), required=False, default=None)
    live_smoke.add_argument("--no-tty-check", action="store_true")

    log_cmd = sub.add_parser("log", help="View the ops log.")
    log_cmd.add_argument("--tail", type=int, default=10)
    log_cmd.add_argument("--stats", action="store_true")
    log_cmd.add_argument("--raw", action="store_true")

    args, _rest = parser.parse_known_args(argv)
    if args.subcommand is None:
        parser.print_help()
        return 0

    if args.subcommand == "serve":
        return _run_serve()
    if args.subcommand == "init":
        from tasty.init import run as init_run
        return init_run()
    if args.subcommand == "doctor":
        from tasty.doctor import run as doctor_run
        return doctor_run()
    if args.subcommand == "install":
        from tasty.installer import install, install_detected
        if args.client:
            return install(
                args.client,
                dry_run=args.install_dry_run,
                force=args.force,
                dev_path=args.dev_path,
            )
        return install_detected(
            dry_run=args.install_dry_run,
            force=args.force,
            dev_path=args.dev_path,
        )
    if args.subcommand == "uninstall":
        from tasty.installer import uninstall, uninstall_detected
        if args.client:
            return uninstall(args.client, dry_run=args.uninstall_dry_run)
        return uninstall_detected(dry_run=args.uninstall_dry_run)
    if args.subcommand == "snippet":
        from tasty.snippet import run as snippet_run
        return snippet_run(client=args.client, dev_path=args.dev_path)
    if args.subcommand == "dry-run":
        from tasty.dry_run import run as dry_run_run
        return dry_run_run()
    if args.subcommand == "live-smoke":
        from tasty.live_smoke import run as smoke_run
        smoke_argv: list[str] = []
        if args.env:
            smoke_argv.extend(["--env", args.env])
        if args.no_tty_check:
            smoke_argv.append("--no-tty-check")
        return smoke_run(smoke_argv)
    if args.subcommand == "log":
        from tasty.log import run as log_run
        return log_run(
            tail=args.tail,
            stats=args.stats,
            raw=args.raw,
        )

    print(f"unknown subcommand: {args.subcommand}", file=sys.stderr)
    return 2


def _run_serve() -> int:
    """Build the FastMCP server from config + a real broker, run on stdio."""
    from tasty.api.tastytrade import TastytradeBroker
    from tasty.config import ConfigError, load
    from tasty.safety import OpsLogSink, SafetyState
    from tasty.server import build_server

    try:
        cfg = load()
    except ConfigError as e:
        print(f"❌ config: {e}", file=sys.stderr)
        return 1

    sink = OpsLogSink(path=cfg.ops_log_path)
    state = SafetyState(config=cfg.safety, sink=sink)

    async def _serve() -> int:
        broker = TastytradeBroker(
            client_secret=cfg.broker.client_secret,
            refresh_token=cfg.broker.refresh_token,
            account_number=cfg.broker.account_number,
            is_sandbox=cfg.broker.is_sandbox,
        )
        async with broker:
            mcp = build_server(broker=broker, state=state, purpose=cfg.tool.purpose)
            # NB: ``FastMCP.run("stdio")`` is the sync wrapper — it calls
            # ``anyio.run(...)`` internally and blows up with "Already running
            # asyncio in this thread" when invoked from inside ``asyncio.run``.
            # We need the broker open as an async context manager *around* the
            # serve loop, so call the async variant directly.
            await mcp.run_stdio_async()
            return 0

    return asyncio.run(_serve())


if __name__ == "__main__":
    raise SystemExit(main())

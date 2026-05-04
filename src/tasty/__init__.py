"""tasty-mcp — Tastytrade MCP server with a total-max-loss safety gate.

Public exports stay deliberately small. The MCP surface lives in
``tasty.server``; the safety core lives in ``tasty.safety``; consumers
who reach past ``__version__`` are usually testing internals.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]

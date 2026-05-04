"""Internal shared helpers.

Tiny dedupe seam — nothing safety-relevant lives here. Used by ``log.py``,
``dry_run.py``, ``live_smoke.py``.
"""

from __future__ import annotations

import json
from typing import Any


def pretty_json(obj: Any) -> str:
    """Pretty-print a JSON-serializable object.

    Uses ``default=str`` so ``Decimal`` and other non-JSON-native types
    serialize without raising — preserving the same round-trip
    convention the ops log uses.
    """
    return json.dumps(obj, indent=2, default=str, ensure_ascii=False)


__all__ = ["pretty_json"]

"""Broker abstraction for tasty-mcp.

``api.base`` defines the ``TastyBroker`` ABC and the normalized error
taxonomy that ``server.py`` catches on. ``api.tastytrade`` wraps the
official async ``tastytrade`` SDK and translates its exceptions onto that
taxonomy. ``api.mock`` is a stateful in-memory broker used by ``dry_run``
and the test suite.

The factory ``build_broker`` lives here so consumers don't import the real
SDK at module load time when they only want the mock (relevant for the
safety tests, which run without any broker SDK installed).
"""

from tasty.api.base import (
    AccountNotVisibleError,
    BrokerAuthError,
    BrokerError,
    BrokerNetworkError,
    BrokerOrderRejectedError,
    BrokerState,
    TastyBroker,
)

__all__ = [
    "AccountNotVisibleError",
    "BrokerAuthError",
    "BrokerError",
    "BrokerNetworkError",
    "BrokerOrderRejectedError",
    "BrokerState",
    "TastyBroker",
]

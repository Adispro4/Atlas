"""Knows whether Atlas can reach IBKR, and since when.

Two links can break: the one between Atlas and TWS, and the one between TWS
and IBKR. Orders and fills need both.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from src.core.live_api import ConnectionStatus


__all__: list[str] = ["ConnectionWatch"]

_LINK_LOST_CODES = frozenset({1100, 2110})
_LINK_RESTORED_CODES = frozenset({1101, 1102})
_NO_TWS = "no connection to TWS"
_NO_IBKR = "TWS has lost its own connection to IBKR"


class ConnectionWatch:
    """Follows both links by the events of the gateway."""

    def __init__(self, gateway: Any) -> None:
        self._gateway = gateway
        self._link_lost = False
        self._problem: str | None = None
        self._since = datetime.now(UTC)
        self.status()

    async def run(self) -> None:
        """Follow the events until cancelled."""
        events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        kinds = frozenset({"connection_closed", "heartbeat_timeout", "reconnection_complete", "error"})
        self._gateway.register_consumer("connection_status", events, kinds)
        try:
            while True:
                self.handle(await events.get())
        finally:
            self._gateway.deregister_consumer("connection_status")

    def handle(self, event: dict[str, Any]) -> None:
        """Take one event of the gateway into account."""
        if event["type"] == "reconnection_complete":
            self._link_lost = False
        elif event["type"] == "error":
            if event["error_code"] in _LINK_LOST_CODES:
                self._link_lost = True
            elif event["error_code"] in _LINK_RESTORED_CODES:
                self._link_lost = False
            else:
                return
        self.status()

    def status(self) -> ConnectionStatus:
        """The connection now, and when it last changed."""
        if not self._gateway.is_connected:
            problem: str | None = _NO_TWS
        else:
            problem = _NO_IBKR if self._link_lost else None
        if problem != self._problem:
            self._problem, self._since = problem, datetime.now(UTC)
        return ConnectionStatus(connected=problem is None, since=self._since, problem=problem)

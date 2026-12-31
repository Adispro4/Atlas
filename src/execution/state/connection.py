"""Knows whether Atlas can reach IBKR, and since when.

Two links can break: the one between Atlas and TWS, and the one between TWS
and IBKR. Orders and fills need both. TWS starts itself again every night, so the
operator hears of a loss only when it lasts.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from src.core.live_api import ConnectionStatus


if TYPE_CHECKING:
    from src.core.types import NotifierProtocol


__all__: list[str] = ["ConnectionWatch"]

_LINK_LOST_CODES = frozenset({1100, 2110})
_LINK_RESTORED_CODES = frozenset({1101, 1102})
_REPORT_AFTER = timedelta(minutes=3)
"""A loss that lasts this long is reported."""
_NO_TWS = "no connection to TWS"
_NO_IBKR = "TWS has lost its own connection to IBKR"


class ConnectionWatch:
    """Follows both links by the events of the gateway."""

    def __init__(self, gateway: Any, notifier: NotifierProtocol | None = None) -> None:
        self._gateway = gateway
        self._notifier = notifier
        self._reported: datetime | None = None
        """Since when the connection is lost that was reported."""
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
                with contextlib.suppress(TimeoutError):
                    self.handle(await asyncio.wait_for(events.get(), self._seconds_to_report()))
                self._report()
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

    def _seconds_to_report(self) -> float | None:
        """How long to wait for the next event, or ``None`` if nothing has to be reported meanwhile."""
        if self._notifier is None or self.status().connected or self._reported is not None:
            return None
        return max((self._since + _REPORT_AFTER - datetime.now(UTC)).total_seconds(), 0.0)

    def _report(self) -> None:
        """Tell the operator about a loss that lasts, and about its end."""
        status = self.status()
        if self._notifier is None:
            return
        if status.connected and self._reported is not None:
            minutes = round((status.since - self._reported).total_seconds() / 60)
            self._reported = None
            self._notifier.notify("INFO", "connection_back", f"It was lost for {minutes} minutes.")
        elif not status.connected and self._reported is None and datetime.now(UTC) - self._since >= _REPORT_AFTER:
            self._reported = self._since
            self._notifier.notify(
                "CRITICAL",
                "connection_lost",
                f"Since {self._since:%H:%M} UTC there is {status.problem}."
                if status.problem == _NO_TWS
                else f"{status.problem}, since {self._since:%H:%M} UTC.",
            )

    def status(self) -> ConnectionStatus:
        """The connection now, and when it last changed."""
        if not self._gateway.is_connected:
            problem: str | None = _NO_TWS
        else:
            problem = _NO_IBKR if self._link_lost else None
        if problem != self._problem:
            self._problem, self._since = problem, datetime.now(UTC)
        return ConnectionStatus(connected=problem is None, since=self._since, problem=problem)

"""Tells the operator about a trading process that cannot say itself that something is wrong (R46).

A thread of the dashboard looks at each account. It reports a process that runs
but does not answer, and one that is gone without having said that it ends.
Whatever ``live.py`` could report itself is not reported again.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.dashboard.trading_process import ProcessState


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from zoneinfo import ZoneInfo

    from src.core.types import NotifierProtocol
    from src.dashboard.own_db import OwnDatabase
    from src.dashboard.trading_process import ProcessView, TradingProcess


__all__: list[str] = ["Watcher"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

LOOK_SECONDS = 30.0
SILENT_SECONDS = 120.0
"""How long a process must not respond, without a break, before it is reported."""
_OLDEST = timedelta(hours=24)
"""A run that ended while nobody watched is only reported if its last record is younger."""
_KEY = "reported_gone_"


@dataclass
class _Seen:
    """What the looks before found of one account."""

    silent_since: float | None = None
    silent_told: bool = False
    ran: bool = False
    """Whether it ran at one of the looks."""
    gone: datetime | None = None
    """The last record of a vanished run that the look before found."""


class Watcher:
    """``look`` does one round, and ``start`` does it every 30 seconds in a thread of its own."""

    def __init__(
        self,
        trading: Mapping[str, TradingProcess],
        notifier: NotifierProtocol,
        database: OwnDatabase,
        *,
        time_zone: ZoneInfo,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._trading = trading
        """By trading mode."""
        self._notifier = notifier
        self._database = database
        self._time_zone = time_zone
        self._clock = clock
        self._seen = {mode: _Seen() for mode in trading}
        self._quit = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Look at the accounts until ``close``."""
        self._quit.clear()
        self._thread = threading.Thread(target=self._work, name="watcher", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """End the thread."""
        self._quit.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def _work(self) -> None:
        while not self._quit.is_set():
            self.look()
            self._quit.wait(LOOK_SECONDS)

    def look(self) -> None:
        """One look at each account. A fault is logged, and the other accounts are still looked at."""
        for mode, process in self._trading.items():
            try:
                self._judge(process, process.look(), self._seen[mode])
            except Exception:
                logger.exception("Could not watch the trading process of %s", mode, extra=_DOMAIN)

    def _judge(self, process: TradingProcess, view: ProcessView, seen: _Seen) -> None:
        if view.state is ProcessState.SILENT:
            self._judge_silent(process, seen)
        else:
            seen.silent_since = None
        if view.live is not None or view.running is False:
            seen.silent_told = False  # it answers again, or that process is over
        if view.running and view.state is not ProcessState.STARTING:
            seen.ran = True
        self._judge_gone(process, view, seen)

    def _judge_silent(self, process: TradingProcess, seen: _Seen) -> None:
        now = self._clock()
        seen.silent_since = now if seen.silent_since is None else seen.silent_since
        if seen.silent_told or now - seen.silent_since < SILENT_SECONDS:
            return
        self._tell(
            f"{process.account.label} trading runs but does not respond. Stops and targets stay at IBKR. "
            "To close everything, use the kill switch page, which works without its answer. "
            "Or end the process live.py in the Task Manager."
        )
        seen.silent_told = True

    def _judge_gone(self, process: TradingProcess, view: ProcessView, seen: _Seen) -> None:
        if view.running is None:
            return  # nobody knows, so the next look decides
        before, seen.gone = seen.gone, view.last_record if view.vanished else None
        ended = seen.gone
        if ended is None:
            return
        # A process releases its lock a moment before it writes its last line, so one look is not enough.
        if before != ended or (not seen.ran and datetime.now(UTC) - ended >= _OLDEST):
            return
        key = f"{_KEY}{process.account.mode}"
        if self._database.get_setting(key) == ended.isoformat():
            return
        self._tell(
            f"{process.account.label} trading is gone without saying why. Its last log line was at "
            f"{ended.astimezone(self._time_zone):%H:%M on %d %b}. Stops and targets stay at IBKR. "
            "Check that the PC and TWS run, look at the positions, and start trading again on the dashboard."
        )
        self._database.set_setting(key, ended.isoformat())

    def _tell(self, message: str) -> None:
        self._notifier.notify("CRITICAL", "process_lost", message)

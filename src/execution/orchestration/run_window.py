"""Reserves IBKR's request limit for the morning run, against downloads by research."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING

from src.core.run_window import run_window_lock
from src.core.waiting import sleep_until


if TYPE_CHECKING:
    import asyncio
    from collections.abc import Collection
    from datetime import date

    from src.core.config import SystemConfig
    from src.core.file_lock import FileLock
    from src.core.markets import Market


__all__: list[str] = ["hold_run_windows", "window_end"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}

BEFORE_RUN = timedelta(minutes=15)
AFTER_DEADLINE = timedelta(minutes=20)
"""The deadline for orders lies before the open, and they need some minutes after it to fill."""

_LOCK_TIMEOUT_SECONDS = 1.0
"""Another process looks at the lock for an instant only."""

_SATURDAY = 5


async def hold_run_windows(config: SystemConfig, markets: Collection[Market], *stop: asyncio.Event) -> None:
    """Hold the run window lock around the morning run of each of the *markets*, until a *stop* event is set.

    A holiday counts as a run, which only delays a download.
    """
    if not markets:
        return
    lock = run_window_lock(config.ibkr.trading_mode)
    day = datetime.now(UTC).date()
    try:
        while True:
            for start, end in _windows(config, markets, day) if day.weekday() < _SATURDAY else ():
                if datetime.now(UTC) >= end:
                    continue
                if not await sleep_until(start, *stop):
                    return
                _take(lock)
                if not await sleep_until(end, *stop):
                    return
                lock.release()
            day += timedelta(days=1)
    finally:
        lock.release()


def window_end(config: SystemConfig, markets: Collection[Market], now: datetime) -> datetime | None:
    """The end of the run window that *now* is in, or ``None`` between the runs."""
    today = now.date()
    if today.weekday() >= _SATURDAY:
        return None
    return next((end for start, end in _windows(config, markets, today) if start <= now < end), None)


def _take(lock: FileLock) -> None:
    """Take the lock. A failure is logged only, because it must never stop trading."""
    try:
        if lock.acquire(_LOCK_TIMEOUT_SECONDS):
            return
        reason = "the lock is taken"
    except OSError as exc:
        reason = str(exc)
    logger.warning("Downloads are not held back during this run: %s", reason, extra=_DOMAIN)


def _windows(config: SystemConfig, markets: Collection[Market], day: date) -> list[tuple[datetime, datetime]]:
    """Start and end of the run of each market on *day*, first one first. Those that overlap are one."""
    windows: list[tuple[datetime, datetime]] = []
    for start, end in sorted(
        (
            market.at(day, time.fromisoformat(times.run)) - BEFORE_RUN,
            market.at(day, time.fromisoformat(times.deadline)) + AFTER_DEADLINE,
        )
        for market in markets
        for times in [config.execution.markets.of(market)]
    ):
        if windows and start <= windows[-1][1]:
            windows[-1] = windows[-1][0], max(end, windows[-1][1])
        else:
            windows.append((start, end))
    return windows

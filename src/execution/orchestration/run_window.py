"""Reserves IBKR's request limit for the morning run, against downloads by research."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING

from src.core.run_window import run_window_lock
from src.core.waiting import sleep_until
from src.execution.orchestration.schedule import ET


if TYPE_CHECKING:
    import asyncio
    from datetime import date

    from src.core.config import SystemConfig
    from src.core.file_lock import FileLock


__all__: list[str] = ["hold_run_windows"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}

BEFORE_RUN = timedelta(minutes=15)
AFTER_DEADLINE = timedelta(minutes=20)
"""The deadline for orders lies before the open, and they need some minutes after it to fill."""

_LOCK_TIMEOUT_SECONDS = 1.0
"""Another process looks at the lock for an instant only."""

_SATURDAY = 5


async def hold_run_windows(config: SystemConfig, *stop: asyncio.Event) -> None:
    """Hold the run window lock around every morning run, until a *stop* event is set.

    A holiday counts as a run, which only delays a download.
    """
    if not (config.execution.strategies or config.execution.universe_strategies):
        return
    lock = run_window_lock(config.ibkr.trading_mode)
    day = datetime.now(ET).date()
    try:
        while True:
            start, end = _window(config, day)
            if day.weekday() < _SATURDAY and datetime.now(UTC) < end:
                if not await sleep_until(start, *stop):
                    return
                _take(lock)
                if not await sleep_until(end, *stop):
                    return
                lock.release()
            day += timedelta(days=1)
    finally:
        lock.release()


def _take(lock: FileLock) -> None:
    """Take the lock. A failure is logged only, because it must never stop trading."""
    try:
        if lock.acquire(_LOCK_TIMEOUT_SECONDS):
            return
        reason = "the lock is taken"
    except OSError as exc:
        reason = str(exc)
    logger.warning("Downloads are not held back during this run: %s", reason, extra=_DOMAIN)


def _window(config: SystemConfig, day: date) -> tuple[datetime, datetime]:
    wake = datetime.combine(day, time.fromisoformat(config.execution.daily_wake_time_et), ET)
    deadline = datetime.combine(day, time.fromisoformat(config.execution.order_submission_deadline_et), ET)
    return (wake - BEFORE_RUN).astimezone(UTC), (deadline + AFTER_DEADLINE).astimezone(UTC)

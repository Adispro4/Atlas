"""Waiting for a clock time or a stop event, for scheduled background tasks."""

import asyncio
from datetime import UTC, datetime


__all__: list[str] = ["sleep_or_stop", "sleep_until"]

MAX_NAP_SECONDS: float = 30.0
"""Longest single sleep. The clock is read again after each one, so a target
time is still met after the PC was asleep or its clock was corrected."""


async def sleep_or_stop(seconds: float, *stop: asyncio.Event) -> bool:
    """Sleep for *seconds*, or until any *stop* event is set.

    Returns ``True`` if the full time passed, ``False`` if stopped.
    """
    if any(event.is_set() for event in stop):
        return False
    waits = [asyncio.create_task(event.wait()) for event in stop]
    if not waits:
        await asyncio.sleep(seconds)
        return True
    try:
        done, _pending = await asyncio.wait(waits, timeout=max(seconds, 0.0), return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()
    return not done


async def sleep_until(target: datetime, *stop: asyncio.Event) -> bool:
    """Sleep until the UTC time *target*, or until any *stop* event is set.

    Returns ``True`` if the time was reached, ``False`` if stopped.
    """
    while (remaining := (target - datetime.now(UTC)).total_seconds()) > 0:
        if not await sleep_or_stop(min(remaining, MAX_NAP_SECONDS), *stop):
            return False
    return not any(event.is_set() for event in stop)

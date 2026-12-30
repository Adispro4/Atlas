"""Keeps research downloads out of the way of trading runs.

IBKR limits how much history one TWS may ask for, whoever asks. Around each
morning run, a trading process holds a lock file, and downloads wait until no
trading process holds one. A lock ends with its process, so a crash never
blocks downloads.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from src.core.const import KILL_SWITCH_DIR
from src.core.file_lock import FileLock


if TYPE_CHECKING:
    from collections.abc import Callable


__all__: list[str] = ["run_window_lock", "running_accounts", "wait_for_trading_runs"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

POLL_SECONDS: float = 5.0
_PREFIX = ".run_window_"


def run_window_lock(trading_mode: str) -> FileLock:
    """The lock that the trading process of *trading_mode* holds around its runs."""
    return FileLock(Path(KILL_SWITCH_DIR) / f"{_PREFIX}{trading_mode}.lock")


def running_accounts() -> list[str]:
    """Trading modes whose run is near or under way."""
    busy = []
    for path in sorted(Path(KILL_SWITCH_DIR).glob(f"{_PREFIX}*.lock")):
        lock = FileLock(path)
        if lock.acquire():
            lock.release()
        else:
            busy.append(path.name.removeprefix(_PREFIX).removesuffix(".lock"))
    return busy


def wait_for_trading_runs(sleep: Callable[[float], None] = time.sleep) -> None:
    """Return once no trading run is near. Blocks the calling thread."""
    waited = False
    while busy := running_accounts():
        if not waited:
            logger.info("Download waits for the morning run of: %s", ", ".join(busy), extra=_DOMAIN)
            waited = True
        sleep(POLL_SECONDS)
    if waited:
        logger.info("Download goes on after the morning run", extra=_DOMAIN)

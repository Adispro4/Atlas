"""Price jumps that Adam has marked as real, in ``strategy_registry.sqlite``.

``research.py accept-jump`` writes them. Live trading and the backtest read them.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from pathlib import Path


__all__: list[str] = ["accept_jump", "read_accepted_jumps", "withdraw_jump"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}
_TIMEOUT_SECONDS = 5.0
_CREATE = """
    CREATE TABLE IF NOT EXISTS accepted_jumps (
        symbol TEXT NOT NULL,
        day TEXT NOT NULL,
        accepted_at TEXT NOT NULL,
        PRIMARY KEY (symbol, day)
    )
"""


def read_accepted_jumps(database: Path) -> frozenset[tuple[str, date]]:
    """Symbol and day of every marked jump. None if they cannot be read, so that a strategy rather skips a day."""
    if not database.exists():
        return frozenset()
    try:
        with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)) as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'accepted_jumps'").fetchone():
                return frozenset()
            rows = connection.execute("SELECT symbol, day FROM accepted_jumps").fetchall()
        return frozenset((symbol, date.fromisoformat(day)) for symbol, day in rows)
    except (sqlite3.Error, ValueError):
        logger.exception("Cannot read the accepted jumps from %s", database, extra=_DOMAIN)
        return frozenset()


def accept_jump(database: Path, symbol: str, day: date) -> None:
    """Mark the jump of *symbol* on *day* as real. Raises ``sqlite3.Error`` or ``OSError``."""
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
        connection.execute(_CREATE)
        connection.execute(
            "INSERT OR IGNORE INTO accepted_jumps VALUES (?, ?, ?)",
            (symbol, day.isoformat(), datetime.now(UTC).isoformat()),
        )


def withdraw_jump(database: Path, symbol: str, day: date) -> bool:
    """Take the mark back. Returns whether there was one. Raises ``sqlite3.Error`` or ``OSError``."""
    if (symbol, day) not in read_accepted_jumps(database):
        return False
    with closing(sqlite3.connect(database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
        connection.execute("DELETE FROM accepted_jumps WHERE symbol = ? AND day = ?", (symbol, day.isoformat()))
    return True

"""What research keeps about a strategy besides its versions and runs.

The tables are in the research database. The commands write them, the dashboard reads them.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from src.core.definitions import DefinitionStore
from src.core.releases import open_read_only


if TYPE_CHECKING:
    from pathlib import Path


__all__: list[str] = ["ResearchPeriods"]

_TIMEOUT_SECONDS = 5.0
_PERIODS = """
CREATE TABLE IF NOT EXISTS research_periods (
    strategy TEXT PRIMARY KEY, unseen_from TEXT NOT NULL, created_at TEXT NOT NULL
)
"""


class ResearchPeriods:
    """The first day of each strategy that is kept aside for the check on unseen data (R70).

    It is set once and never changes. A copy has the day of the strategy that
    it was copied from. Every method can raise ``sqlite3.Error``.
    """

    def __init__(self, database: Path) -> None:
        self._database = database
        self._definitions = DefinitionStore(database)

    def unseen_from(self, strategy: str) -> date | None:
        """The day, or ``None`` if the strategy has not been tested to develop it yet."""
        if not self._database.exists():
            return None
        with closing(open_read_only(self._database)) as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'research_periods'").fetchone() is None:
                return None
            row = connection.execute(
                "SELECT unseen_from FROM research_periods WHERE strategy = ?", (self._definitions.origin(strategy),)
            ).fetchone()
        return None if row is None else date.fromisoformat(row[0])

    def set(self, strategy: str, unseen_from: date) -> date:
        """Keep the days from *unseen_from* aside, unless a day is set already. Returns the day that counts."""
        origin = self._definitions.origin(strategy)
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute(_PERIODS)
            connection.execute(
                "INSERT OR IGNORE INTO research_periods (strategy, unseen_from, created_at) VALUES (?, ?, ?)",
                (origin, unseen_from.isoformat(), datetime.now(UTC).isoformat()),
            )
            [(day,)] = connection.execute("SELECT unseen_from FROM research_periods WHERE strategy = ?", (origin,))
        return date.fromisoformat(day)

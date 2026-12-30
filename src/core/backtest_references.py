"""The reference runs: saved backtests that are repeated to find changes (R12).

The table is in the research database. ``research.py reference`` and the pages
of the dashboard mark and unmark runs with this store, and the check in
``src/backtest/references.py`` writes what it found.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.core.releases import open_read_only


if TYPE_CHECKING:
    from pathlib import Path


__all__: list[str] = ["MAX_NOTE", "Reference", "ReferenceStore"]

MAX_NOTE = 500
_TIMEOUT_SECONDS = 5.0
_TABLE = """
CREATE TABLE IF NOT EXISTS backtest_references (
    run_id TEXT PRIMARY KEY, note TEXT, created_at TEXT NOT NULL,
    checked_at TEXT, checked_version TEXT, differences TEXT
)
"""


@dataclass(frozen=True)
class Reference:
    """A run that is marked, with what the last check of it found."""

    run_id: str
    note: str | None
    created_at: str
    checked_at: str | None
    checked_version: str | None
    result: dict[str, Any] | None
    """``None`` until it has been checked. ``result["outcome"]`` is ``same``, ``differs`` or ``failed``."""


class ReferenceStore:
    """Reading creates nothing. Every method can raise ``sqlite3.Error``, and ``ValueError``."""

    def __init__(self, database: Path) -> None:
        self._database = database

    def add(self, run_id: str, note: str | None = None) -> None:
        """Mark a finished backtest. A run that is marked already gets the new note, and keeps the rest.

        Raises ``ValueError`` with the reason for a run that does not exist, is
        not finished or replays a release, and for a note that is too long.
        """
        note = (note or "").strip() or None
        if note is not None and len(note) > MAX_NOTE:
            msg = f"the note has at most {MAX_NOTE} characters"
            raise ValueError(msg)
        self._refuse_unfit(run_id)
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute(_TABLE)
            connection.execute(
                "INSERT INTO backtest_references (run_id, note, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT (run_id) DO UPDATE SET note = COALESCE(excluded.note, note)",
                (run_id, note, datetime.now(UTC).isoformat()),
            )

    def remove(self, run_id: str) -> bool:
        """Take the mark back. ``False`` if the run was not marked."""
        if self.get(run_id) is None:
            return False
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute("DELETE FROM backtest_references WHERE run_id = ?", (run_id,))
        return True

    def get(self, run_id: str) -> Reference | None:
        return next((found for found in self.all() if found.run_id == run_id), None)

    def all(self) -> list[Reference]:
        """Every reference run, the one marked first at the top."""
        if not self._database.exists():
            return []
        with closing(open_read_only(self._database)) as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'backtest_references'").fetchone() is None:
                return []
            rows = connection.execute(
                "SELECT run_id, note, created_at, checked_at, checked_version, differences "
                "FROM backtest_references ORDER BY created_at, run_id"
            ).fetchall()
        return [
            Reference(run_id, note, created, checked, version, None if found is None else json.loads(found))
            for run_id, note, created, checked, version, found in rows
        ]

    def record(self, run_id: str, version: str | None, result: dict[str, Any]) -> None:
        """Keep what a check found. A run that was unmarked meanwhile stays unmarked."""
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute(
                "UPDATE backtest_references SET checked_at = ?, checked_version = ?, differences = ? WHERE run_id = ?",
                (datetime.now(UTC).isoformat(), version, json.dumps(result), run_id),
            )

    def _refuse_unfit(self, run_id: str) -> None:
        row = None
        if self._database.exists():
            with closing(open_read_only(self._database)) as connection:
                if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'backtest_runs'").fetchone():
                    row = connection.execute(
                        "SELECT status, release_id FROM backtest_runs WHERE run_id = ?", (run_id,)
                    ).fetchone()
        if row is None:
            msg = f"there is no run {run_id}"
            raise ValueError(msg)
        if row[1] is not None:
            msg = f"run {run_id} repeats the days that a release traded, so it cannot be a reference"
            raise ValueError(msg)
        if row[0] != "finished":
            msg = f"run {run_id} is not finished, so it cannot be a reference"
            raise ValueError(msg)

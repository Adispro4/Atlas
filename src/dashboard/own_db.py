"""``data/dashboard.sqlite``: what the dashboard itself keeps. Nothing that trades reads it.

Every call opens a connection of its own, because pages are served from several threads.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.core.errors import ConfigurationError


if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path


__all__: list[str] = ["ActionRecord", "ConfigChange", "OwnDatabase", "StoredComparison", "Wish"]

SCHEMA_VERSION = 3
"""2: ``config_changes``. 3: ``comparisons``."""
_TIMEOUT_SECONDS = 5.0
_SHORT_TIMEOUT_SECONDS = 1.0
"""For a record that somebody waits for in a hurry."""

_DDL: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """
    CREATE TABLE IF NOT EXISTS actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        who TEXT NOT NULL,
        from_address TEXT NOT NULL,
        action TEXT NOT NULL,
        target TEXT NOT NULL,
        details TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('started', 'done', 'failed', 'refused')),
        result TEXT,
        finished_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        arguments TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'stopping', 'finished', 'failed', 'stopped')),
        started_at TEXT,
        finished_at TEXT,
        exit_code INTEGER,
        run_id TEXT,
        share REAL,
        progress_text TEXT,
        result TEXT,
        error TEXT,
        action_id INTEGER,
        queue_order INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status)",
    """
    CREATE TABLE IF NOT EXISTS wishes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        text TEXT NOT NULL,
        strategy TEXT NOT NULL,
        done_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS config_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        who TEXT NOT NULL,
        file TEXT NOT NULL,
        what TEXT NOT NULL,
        before TEXT NOT NULL,
        after TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS comparisons (
        account TEXT NOT NULL,
        release_id TEXT NOT NULL,
        last_day TEXT NOT NULL,
        strategy TEXT NOT NULL,
        first_day TEXT,
        bars_day TEXT NOT NULL,
        at TEXT NOT NULL,
        run_id TEXT,
        counts TEXT NOT NULL,
        differences TEXT NOT NULL,
        problem TEXT,
        PRIMARY KEY (account, release_id, last_day)
    )
    """,
)


@dataclass(frozen=True)
class ActionRecord:
    """One change that was asked for, and what became of it."""

    id: int
    at: str
    who: str
    from_address: str
    action: str
    target: str
    details: str
    status: str
    result: str | None
    finished_at: str | None


@dataclass(frozen=True)
class Wish:
    """Something that the builder could not express, and the strategy it was for (R61)."""

    id: int
    at: str
    text: str
    strategy: str
    done_at: str | None


@dataclass(frozen=True)
class StoredComparison:
    """What the newest comparison of a release with its backtest found, or why it failed."""

    account: str
    strategy: str
    release_id: str
    first_day: str | None
    """``None`` if no comparison of these days has worked."""
    last_day: str
    bars_day: str
    """The newest stored day of prices when the replay was asked for."""
    at: str
    run_id: str | None
    counts: Mapping[str, Any]
    differences: list[Mapping[str, Any]]
    problem: str | None


_COMPARISON = "account, strategy, release_id, first_day, last_day, bars_day, at, run_id, counts, differences, problem"


@dataclass(frozen=True)
class ConfigChange:
    """One change of a portfolio file, with the whole file before and after it."""

    id: int
    at: str
    who: str
    file: str
    what: str
    before: str
    after: str


class OwnDatabase:
    """Settings of the display, the record of every action, the jobs, the wishes, and changes of portfolio files."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._create()
        except (sqlite3.Error, OSError) as exc:
            msg = f"Cannot open the dashboard database {path}: {exc}"
            raise ConfigurationError(msg) from exc

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=_TIMEOUT_SECONDS)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """A connection for one transaction, which is saved at the end of the block and closed."""
        with closing(self._connect()) as connection, connection:
            yield connection

    def _create(self) -> None:
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            with connection:
                for ddl in _DDL:
                    connection.execute(ddl)
                row = connection.execute("SELECT version FROM schema_version").fetchone()
                if row is None:
                    connection.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
                elif row[0] in (1, 2):  # only new tables came since
                    connection.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
                elif row[0] != SCHEMA_VERSION:
                    msg = f"{self.path} has schema version {row[0]}, and this Atlas knows version {SCHEMA_VERSION}"
                    raise ConfigurationError(msg)

    def get_setting(self, key: str) -> str | None:
        """The stored value, or ``None`` if it was never set."""
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def set_setting(self, key: str, value: str) -> None:
        """Store *value* under *key*, replacing what was there."""
        with closing(self._connect()) as connection, connection:
            connection.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))

    def start_action(
        self, *, who: str, from_address: str, action: str, target: str, details: Mapping[str, object]
    ) -> int:
        """Record an action as started and return its number."""
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                "INSERT INTO actions (at, who, from_address, action, target, details, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'started')",
                (_now(), who, from_address, action, target, json.dumps(dict(details), default=str)),
            )
        if cursor.lastrowid is None:
            msg = "The action was not recorded"
            raise sqlite3.DatabaseError(msg)
        return cursor.lastrowid

    def finish_action(self, action_id: int, status: str, result: str) -> None:
        """Record what became of an action."""
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE actions SET status = ?, result = ?, finished_at = ? WHERE id = ?",
                (status, result, _now(), action_id),
            )

    def record_action(
        self,
        *,
        who: str,
        from_address: str,
        action: str,
        target: str,
        details: Mapping[str, object],
        status: str,
        result: str,
    ) -> int | None:
        """Record an action that is over, and return its number. It waits only a moment for a database in use."""
        now = _now()
        with closing(sqlite3.connect(self.path, timeout=_SHORT_TIMEOUT_SECONDS)) as connection, connection:
            return connection.execute(
                "INSERT INTO actions (at, who, from_address, action, target, details, status, result, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (now, who, from_address, action, target, json.dumps(dict(details), default=str), status, result, now),
            ).lastrowid

    def add_wish(self, text: str, strategy: str) -> int:
        """Save a wish and return its number."""
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                "INSERT INTO wishes (at, text, strategy) VALUES (?, ?, ?)", (_now(), text, strategy)
            )
        if cursor.lastrowid is None:
            msg = "The wish was not saved"
            raise sqlite3.DatabaseError(msg)
        return cursor.lastrowid

    def wishes(self) -> list[Wish]:
        """Every wish, those that are open first, the newest first."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT id, at, text, strategy, done_at FROM wishes ORDER BY done_at IS NOT NULL, id DESC"
            ).fetchall()
        return [Wish(*row) for row in rows]

    def finish_wish(self, wish_id: int) -> bool:
        """Mark a wish as done. ``False`` if there is no open wish with this number."""
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                "UPDATE wishes SET done_at = ? WHERE id = ? AND done_at IS NULL", (_now(), wish_id)
            )
        return cursor.rowcount == 1

    @contextmanager
    def config_change(self, *, who: str, file: Path, what: str, before: str, after: str) -> Iterator[None]:
        """Record a change of *file*, which is made inside the block. An error there takes the record back.

        The record is saved before the block runs, so that no file can change without the version before it being kept.
        """
        with self.connect() as connection:
            number = connection.execute(
                "INSERT INTO config_changes (at, who, file, what, before, after) VALUES (?, ?, ?, ?, ?, ?)",
                (_now(), who, str(file), what, before, after),
            ).lastrowid
        try:
            yield
        except BaseException:
            with self.connect() as connection:
                connection.execute("DELETE FROM config_changes WHERE id = ?", (number,))
            raise

    def config_changes(self, file: Path, limit: int = 50) -> list[ConfigChange]:
        """The newest changes of *file* first."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT id, at, who, file, what, before, after FROM config_changes WHERE file = ? "
                "ORDER BY id DESC LIMIT ?",
                (str(file), limit),
            ).fetchall()
        return [ConfigChange(*row) for row in rows]

    def save_comparison(  # noqa: PLR0913 — one argument for each column
        self,
        *,
        account: str,
        strategy: str,
        release_id: str,
        first_day: str,
        last_day: str,
        bars_day: str,
        run_id: str,
        counts: Mapping[str, object],
        differences: list[dict[str, object]],
    ) -> None:
        """Keep a comparison. It replaces the one up to the same day."""
        with self.connect() as connection:
            connection.execute(
                f"INSERT OR REPLACE INTO comparisons ({_COMPARISON}) "  # noqa: S608 — fixed names
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    account,
                    strategy,
                    release_id,
                    first_day,
                    last_day,
                    bars_day,
                    _now(),
                    run_id,
                    json.dumps(dict(counts)),
                    json.dumps(differences),
                ),
            )

    def save_comparison_problem(
        self, *, account: str, strategy: str, release_id: str, bars_day: str, problem: str
    ) -> None:
        """Keep why a comparison failed. What an earlier one up to the same day found stays."""
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO comparisons (account, strategy, release_id, last_day, bars_day, at, counts, "
                "differences, problem) VALUES (?, ?, ?, ?, ?, ?, '{}', '[]', ?) "
                "ON CONFLICT (account, release_id, last_day) DO UPDATE SET at = excluded.at, "
                "problem = excluded.problem",
                (account, strategy, release_id, bars_day, bars_day, _now(), problem),
            )

    def comparisons(self, account: str, release_id: str) -> list[StoredComparison]:
        """Those of a release in an account, the one saved last first."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"SELECT {_COMPARISON} FROM comparisons WHERE account = ? AND release_id = ? "  # noqa: S608
                "ORDER BY at DESC, last_day DESC",
                (account, release_id),
            ).fetchall()
        return [
            StoredComparison(*row[:8], json.loads(row[8]), json.loads(row[9]), row[10])  # type: ignore[call-arg]
            for row in rows
        ]

    def recent_actions(self, limit: int = 50) -> list[ActionRecord]:
        """The newest actions first."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT id, at, who, from_address, action, target, details, status, result, finished_at "
                "FROM actions ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [ActionRecord(*row) for row in rows]


def _now() -> str:
    return datetime.now(UTC).isoformat()

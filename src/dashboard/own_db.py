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
    from collections.abc import Collection, Iterator, Mapping
    from pathlib import Path


__all__: list[str] = [
    "ActionRecord",
    "ConfigChange",
    "NewFinding",
    "OwnDatabase",
    "StoredComparison",
    "StoredIncident",
    "StoredReport",
    "Wish",
]

SCHEMA_VERSION = 3
"""2: ``config_changes``. 3: ``comparisons``, ``reports`` and ``incidents``."""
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
    """
    CREATE TABLE IF NOT EXISTS reports (
        account TEXT NOT NULL,
        day TEXT NOT NULL,
        at TEXT NOT NULL,
        notes TEXT NOT NULL,
        complete INTEGER NOT NULL,
        PRIMARY KEY (account, day)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS incidents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account TEXT NOT NULL,
        day TEXT NOT NULL,
        key TEXT NOT NULL,
        check_name TEXT NOT NULL,
        strategy TEXT NOT NULL,
        symbol TEXT NOT NULL,
        serious INTEGER NOT NULL,
        expected TEXT NOT NULL,
        happened TEXT NOT NULL,
        why TEXT NOT NULL,
        action TEXT NOT NULL,
        evidence TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('open', 'solved', 'closed')),
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        closed_reason TEXT,
        note TEXT,
        told_at TEXT,
        UNIQUE (account, key)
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


CLOSED_REASON = "A later look at this day no longer found it."

_INCIDENT = (
    "id, account, day, key, check_name, strategy, symbol, serious, expected, happened, why, action, evidence, "
    "status, first_seen, last_seen, closed_reason, note, told_at"
)


@dataclass(frozen=True)
class StoredIncident:
    """One finding of a report, with what became of it."""

    id: int
    account: str
    day: str
    key: str
    check: str
    strategy: str
    symbol: str
    serious: bool
    expected: str
    happened: str
    why: str
    action: str
    evidence: list[str]
    status: str
    first_seen: str
    last_seen: str
    closed_reason: str | None
    note: str | None
    told_at: str | None


@dataclass(frozen=True)
class StoredReport:
    """That an account and a day were looked at."""

    account: str
    day: str
    at: str
    notes: list[str]
    complete: bool
    """The comparison with the backtest of that day was there."""


@dataclass(frozen=True)
class NewFinding:
    """A finding to keep. See ``src.core.incident_checks.Finding``."""

    key: str
    check: str
    strategy: str
    symbol: str
    serious: bool
    expected: str
    happened: str
    why: str
    action: str
    evidence: list[str]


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

    # ── Incident reports ─────────────────────────────────────────────────

    def save_report(
        self,
        account: str,
        day: str,
        findings: Collection[NewFinding],
        *,
        judged: Collection[str],
        notes: Collection[str],
        complete: bool,
    ) -> None:
        """Keep a look at *day*.

        A finding that is there already is updated, with its note and its state. One that was closed by
        itself opens again. An open one of a check in *judged* that is no longer found is closed.
        """
        now = _now()
        with self.connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO reports (account, day, at, notes, complete) VALUES (?, ?, ?, ?, ?)",
                (account, day, now, json.dumps(list(notes)), int(complete)),
            )
            for found in findings:
                connection.execute(
                    "INSERT INTO incidents (account, day, key, check_name, strategy, symbol, serious, expected, "
                    "happened, why, action, evidence, status, first_seen, last_seen) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?) "
                    "ON CONFLICT (account, key) DO UPDATE SET serious = excluded.serious, "
                    "expected = excluded.expected, happened = excluded.happened, why = excluded.why, "
                    "action = excluded.action, evidence = excluded.evidence, last_seen = excluded.last_seen, "
                    "status = CASE status WHEN 'closed' THEN 'open' ELSE status END, closed_reason = NULL",
                    (
                        account,
                        day,
                        found.key,
                        found.check,
                        found.strategy,
                        found.symbol,
                        int(found.serious),
                        found.expected,
                        found.happened,
                        found.why,
                        found.action,
                        json.dumps(found.evidence),
                        now,
                        now,
                    ),
                )
            keys = {found.key for found in findings}
            rows = connection.execute(
                "SELECT id, key, check_name FROM incidents WHERE account = ? AND day = ? AND status = 'open'",
                (account, day),
            ).fetchall()
            connection.executemany(
                "UPDATE incidents SET status = 'closed', closed_reason = ? WHERE id = ?",
                [(CLOSED_REASON, number) for number, key, check in rows if check in judged and key not in keys],
            )

    def add_incidents(self, account: str, findings: Collection[tuple[str, NewFinding]]) -> None:
        """Keep findings, each with its day, without a look at those days.

        No report is written or changed, nothing is closed, and an incident that exists stays as it is.
        """
        now = _now()
        with self.connect() as connection:
            connection.executemany(
                "INSERT INTO incidents (account, day, key, check_name, strategy, symbol, serious, expected, "
                "happened, why, action, evidence, status, first_seen, last_seen) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?) "
                "ON CONFLICT (account, key) DO NOTHING",
                [
                    (
                        account,
                        day,
                        found.key,
                        found.check,
                        found.strategy,
                        found.symbol,
                        int(found.serious),
                        found.expected,
                        found.happened,
                        found.why,
                        found.action,
                        json.dumps(found.evidence),
                        now,
                        now,
                    )
                    for day, found in findings
                ],
            )

    def reports(self, account: str, limit: int = 100) -> list[StoredReport]:
        """The newest days first."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT account, day, at, notes, complete FROM reports WHERE account = ? ORDER BY day DESC LIMIT ?",
                (account, limit),
            ).fetchall()
        return [StoredReport(a, day, at, json.loads(notes), bool(done)) for a, day, at, notes, done in rows]

    def report(self, account: str, day: str) -> StoredReport | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT account, day, at, notes, complete FROM reports WHERE account = ? AND day = ?", (account, day)
            ).fetchone()
        return None if row is None else StoredReport(row[0], row[1], row[2], json.loads(row[3]), bool(row[4]))

    def incidents(self, account: str, *, day: str | None = None, open_only: bool = False) -> list[StoredIncident]:
        """Open ones first, then the serious ones, then the newest day."""
        where, values = "account = ?", [account]
        if day is not None:
            where, values = f"{where} AND day = ?", [*values, day]
        if open_only:
            where = f"{where} AND status = 'open'"
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"SELECT {_INCIDENT} FROM incidents WHERE {where} "  # noqa: S608 - fixed names
                "ORDER BY status != 'open', serious DESC, day DESC, id",
                values,
            ).fetchall()
        return [_incident(row) for row in rows]

    def incident(self, number: int) -> StoredIncident | None:
        with closing(self._connect()) as connection:
            row = connection.execute(f"SELECT {_INCIDENT} FROM incidents WHERE id = ?", (number,)).fetchone()  # noqa: S608
        return None if row is None else _incident(row)

    def set_incident_note(self, number: int, note: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute("UPDATE incidents SET note = ? WHERE id = ?", (note or None, number))
        return cursor.rowcount == 1

    def solve_incident(self, number: int) -> bool:
        """``False`` if there is no open one with this number."""
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE incidents SET status = 'solved' WHERE id = ? AND status = 'open'", (number,)
            )
        return cursor.rowcount == 1

    def mark_incident_told(self, number: int) -> None:
        with self.connect() as connection:
            connection.execute("UPDATE incidents SET told_at = ? WHERE id = ?", (_now(), number))

    def newest_comparison(self, account: str) -> str | None:
        """When a comparison of this account was saved last."""
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT MAX(at) FROM comparisons WHERE account = ?", (account,)).fetchone()
        return None if row[0] is None else str(row[0])

    def recent_actions(self, limit: int = 50) -> list[ActionRecord]:
        """The newest actions first."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT id, at, who, from_address, action, target, details, status, result, finished_at "
                "FROM actions ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [ActionRecord(*row) for row in rows]


def _incident(row: tuple[Any, ...]) -> StoredIncident:
    values = list(row)
    values[7] = bool(values[7])
    values[12] = json.loads(values[12])
    return StoredIncident(*values)


def _now() -> str:
    return datetime.now(UTC).isoformat()

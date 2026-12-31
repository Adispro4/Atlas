"""What research keeps about a strategy besides its versions and runs.

The tables are in the research database. The commands write them, the dashboard reads them.
"""

from __future__ import annotations

import json
import math
import secrets
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, fields
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Literal

from src.core.definitions import DefinitionStore
from src.core.releases import open_read_only


if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path


__all__: list[str] = [
    "NewStep",
    "ResearchDay",
    "ResearchPeriods",
    "ResearchStep",
    "ResearchStore",
    "ResearchTry",
    "family_of",
    "first_unseen_day",
]

_TIMEOUT_SECONDS = 5.0
_PERIODS = """
CREATE TABLE IF NOT EXISTS research_periods (
    strategy TEXT PRIMARY KEY, unseen_from TEXT NOT NULL, created_at TEXT NOT NULL
)
"""
_STEPS = """
CREATE TABLE IF NOT EXISTS research_steps (
    step_id TEXT PRIMARY KEY, strategy TEXT NOT NULL, version INTEGER, step TEXT NOT NULL,
    status TEXT NOT NULL, fingerprint TEXT NOT NULL, parameters TEXT NOT NULL, symbol TEXT NOT NULL,
    schedule TEXT NOT NULL, provider TEXT NOT NULL, start TEXT NOT NULL, first_day TEXT, last_day TEXT,
    settings TEXT NOT NULL, run_id TEXT, source_step TEXT, progress REAL, result TEXT, error TEXT,
    code_version TEXT, created_by TEXT NOT NULL, batch TEXT, created_at TEXT NOT NULL, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS research_tries (
    step_id TEXT NOT NULL, number INTEGER NOT NULL, setting TEXT NOT NULL, numbers TEXT NOT NULL,
    total_return REAL NOT NULL, sharpe REAL NOT NULL, max_drawdown REAL NOT NULL, trades INTEGER NOT NULL,
    neighbourhood REAL NOT NULL, PRIMARY KEY (step_id, number)
);
CREATE TABLE IF NOT EXISTS research_days (
    step_id TEXT NOT NULL, window_number INTEGER NOT NULL, day TEXT NOT NULL, daily_return REAL NOT NULL,
    PRIMARY KEY (step_id, window_number, day)
);
"""


@dataclass(frozen=True)
class ResearchStep:
    """One step of research on a strategy, such as a search."""

    step_id: str
    strategy: str
    version: int | None
    """Of a strategy built from components. ``None`` for one written as code."""
    step: str
    """``search``, ``walk_forward``, ``check``, ``costs``, ``stress``, ``monte_carlo`` or ``correlation``."""
    status: str
    """``running``, ``finished``, ``failed`` or ``stopped``."""
    fingerprint: str
    parameters: Mapping[str, Any]
    """The definition of the version, or the parameters of a strategy written as code."""
    symbol: str
    schedule: str
    provider: str
    start: date
    """The first day that was asked for."""
    first_day: date | None
    last_day: date | None
    settings: Mapping[str, Any]
    run_id: str | None
    """The saved backtest that the step made."""
    source_step: str | None
    """The step that it took its numbers, its ranges or its days from. For the last four kinds, the check that
    made the backtest they begin at, if a check made it."""
    progress: float | None
    result: Mapping[str, Any] | None
    error: str | None
    code_version: str | None
    created_by: str
    batch: str | None
    created_at: str
    finished_at: str | None


@dataclass(frozen=True)
class NewStep:
    """A step as it begins. The fields are those of ``ResearchStep``."""

    strategy: str
    version: int | None
    step: str
    fingerprint: str
    parameters: Mapping[str, Any]
    symbol: str
    schedule: str
    provider: str
    start: date
    settings: Mapping[str, Any]
    code_version: str | None
    created_by: str
    batch: str | None
    source_step: str | None = None


@dataclass(frozen=True)
class ResearchTry:
    """One combination of a search."""

    number: int
    setting: tuple[int, ...]
    """Which value of each range, counted from 0."""
    numbers: Mapping[str, float]
    """The value at each path of the ranges."""
    total_return: float
    sharpe: float
    max_drawdown: float
    trades: int
    neighbourhood: float
    """Average Sharpe of this setting and its neighbours."""


@dataclass(frozen=True)
class ResearchDay:
    """The return of one day of a test window of walk-forward, in the base currency."""

    window: int
    """Counted from 1."""
    day: date
    daily_return: float


def first_unseen_day(sessions: Sequence[date], share: float) -> date:
    """The first day of the last *share* of *sessions*, which is kept aside while a strategy is developed (R70)."""
    seen = math.ceil(round(len(sessions) * (1 - share), 6))  # 10 * (1 - 0.7) is a little more than 3
    if not 0 < seen < len(sessions):
        msg = f"{len(sessions)} sessions are too few to keep {share:.0%} of them aside"
        raise ValueError(msg)
    return sessions[seen]


class ResearchPeriods:
    """The first day of each strategy that is kept aside for the check on unseen data (R70).

    It is set once. It can only be changed as long as no result has shown the new
    day or a later one. A copy has the day of the strategy that it was copied
    from. Every method can raise ``sqlite3.Error``.
    """

    def __init__(self, database: Path) -> None:
        self._database = database
        self._definitions = DefinitionStore(database)

    def unseen_from(self, strategy: str) -> date | None:
        """The day, or ``None`` if the strategy has not been tested to develop it yet."""
        rows = _read(
            self._database,
            "research_periods",
            "SELECT unseen_from FROM research_periods WHERE strategy = ?",
            (self._definitions.origin(strategy),),
        )
        return date.fromisoformat(rows[0][0]) if rows else None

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

    def change(self, strategy: str, unseen_from: date) -> None:
        """Keep the days from *unseen_from* aside instead of those of before.

        Raises ``ValueError`` if a finished run or step of the strategy, of the
        one that it was copied from or of a copy has shown that day or a later
        one, because what was seen cannot become unseen again.
        """
        origin = self._definitions.origin(strategy)
        family = family_of(self._database, strategy)
        marks = ", ".join("?" * len(family))
        day = unseen_from.isoformat()
        self._database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS, isolation_level=None)) as connection:
            connection.execute(_PERIODS)
            connection.execute("BEGIN IMMEDIATE")  # no run may finish between the look and the change
            try:
                tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master")}
                shown: list[tuple[str, str, str]] = []
                if "backtest_runs" in tables:
                    shown += connection.execute(
                        "SELECT 'run ' || r.run_id, s.strategy, r.last_day FROM backtest_runs r "  # noqa: S608
                        "JOIN backtest_strategies s ON s.run_id = r.run_id "
                        f"WHERE r.status = 'finished' AND r.last_day >= ? AND s.strategy IN ({marks})",
                        (day, *family),
                    ).fetchall()
                if "research_steps" in tables:
                    shown += connection.execute(
                        "SELECT 'step ' || step_id, strategy, last_day FROM research_steps "  # noqa: S608
                        f"WHERE status = 'finished' AND last_day >= ? AND strategy IN ({marks})",
                        (day, *family),
                    ).fetchall()
                if shown:
                    what, name, last = max(shown, key=lambda row: row[2])
                    msg = (
                        f"the days from {day} cannot be kept aside, because {what} of {name} has shown the days "
                        f"up to {last}. Choose a later day"
                    )
                    raise ValueError(msg)
                connection.execute(
                    "INSERT INTO research_periods (strategy, unseen_from, created_at) VALUES (?, ?, ?) "
                    "ON CONFLICT (strategy) DO UPDATE SET unseen_from = excluded.unseen_from",
                    (origin, day, datetime.now(UTC).isoformat()),
                )
                connection.execute("COMMIT")
            finally:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")


def family_of(database: Path, strategy: str) -> list[str]:
    """*strategy*, the one that it was copied from, and all copies of that one, deleted ones included."""
    definitions = DefinitionStore(database)
    origin = definitions.origin(strategy)
    names = [
        name for (name,) in _read(database, "strategy_definitions", "SELECT DISTINCT name FROM strategy_definitions")
    ]
    return sorted({strategy, origin, *(name for name in names if definitions.origin(name) == origin)})


class ResearchStore:
    """The saved steps. Reading creates nothing. Every method can raise ``sqlite3.Error``."""

    def __init__(self, database: Path) -> None:
        self._database = database

    def begin(self, new: NewStep) -> str:
        """Save a new step as running and return its ID."""
        step_id = secrets.token_hex(6)
        row = asdict(new) | {
            "step_id": step_id,
            "status": "running",
            "parameters": _json(new.parameters),
            "settings": _json(new.settings),
            "start": new.start.isoformat(),
            "progress": 0.0,
            "created_at": datetime.now(UTC).isoformat(),
        }
        columns = ", ".join(row)
        values = ", ".join(f":{name}" for name in row)
        self._database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection:
            connection.executescript(_STEPS)
            with connection:
                connection.execute(f"INSERT INTO research_steps ({columns}) VALUES ({values})", row)  # noqa: S608
        return step_id

    def progress(self, step_id: str, share: float, *, run_id: str | None = None) -> None:
        """Save how far the step is, and the backtest that it makes."""
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute(
                "UPDATE research_steps SET progress = ?, run_id = COALESCE(?, run_id) WHERE step_id = ?",
                (share, run_id, step_id),
            )

    def finish(
        self,
        step_id: str,
        *,
        result: Mapping[str, Any],
        first_day: date,
        last_day: date,
        tries: Iterable[ResearchTry] = (),
        days: Iterable[ResearchDay] = (),
    ) -> None:
        """Save the results and mark the step as finished, all or nothing."""
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.executemany(
                "INSERT INTO research_tries (step_id, number, setting, numbers, total_return, sharpe, max_drawdown, "
                "trades, neighbourhood) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        step_id,
                        one.number,
                        json.dumps(list(one.setting)),
                        _json(one.numbers),
                        one.total_return,
                        one.sharpe,
                        one.max_drawdown,
                        one.trades,
                        one.neighbourhood,
                    )
                    for one in tries
                ],
            )
            connection.executemany(
                "INSERT INTO research_days (step_id, window_number, day, daily_return) VALUES (?, ?, ?, ?)",
                [(step_id, one.window, one.day.isoformat(), one.daily_return) for one in days],
            )
            connection.execute(
                "UPDATE research_steps SET status = 'finished', progress = 1, result = ?, first_day = ?, "
                "last_day = ?, finished_at = ? WHERE step_id = ?",
                (
                    _json(result),
                    first_day.isoformat(),
                    last_day.isoformat(),
                    datetime.now(UTC).isoformat(),
                    step_id,
                ),
            )

    def close(self, step_id: str, status: Literal["failed", "stopped"], error: str | None = None) -> None:
        """Mark a step without results."""
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute(
                "UPDATE research_steps SET status = ?, error = ?, finished_at = ? WHERE step_id = ?",
                (status, error, datetime.now(UTC).isoformat(), step_id),
            )

    def get(self, step_id: str) -> ResearchStep | None:
        """One step."""
        found = self._steps("WHERE step_id = ?", (step_id,))
        return found[0] if found else None

    def steps(self, *strategies: str) -> list[ResearchStep]:
        """The steps of these strategies, the newest first."""
        marks = ", ".join("?" * len(strategies))
        return self._steps(f"WHERE strategy IN ({marks}) ORDER BY created_at DESC, rowid DESC", strategies)

    def strategies_with(self, step: str) -> list[str]:
        """The strategies that have a step of this kind, by name."""
        rows = _read(
            self._database,
            "research_steps",
            "SELECT DISTINCT strategy FROM research_steps WHERE step = ? ORDER BY strategy",
            (step,),
        )
        return [name for (name,) in rows]

    def family(self, strategy: str) -> list[str]:
        """See ``family_of()``."""
        return family_of(self._database, strategy)

    def tries(self, step_id: str) -> list[ResearchTry]:
        """The combinations of a search, in the order in which they were counted."""
        rows = _read(
            self._database,
            "research_tries",
            "SELECT number, setting, numbers, total_return, sharpe, max_drawdown, trades, neighbourhood "
            "FROM research_tries WHERE step_id = ? ORDER BY number",
            (step_id,),
        )
        return [ResearchTry(row[0], tuple(json.loads(row[1])), json.loads(row[2]), *row[3:]) for row in rows]

    def days(self, step_id: str) -> list[ResearchDay]:
        """The days of the test windows of a walk-forward."""
        rows = _read(
            self._database,
            "research_days",
            "SELECT window_number, day, daily_return FROM research_days WHERE step_id = ? ORDER BY day",
            (step_id,),
        )
        return [ResearchDay(window, date.fromisoformat(day), value) for window, day, value in rows]

    def develop_starts(self, strategy: str, version: int | None) -> list[tuple[str, date]]:
        """When each finished backtest to develop this version was made, and from which day it was asked for."""
        rows = _read(
            self._database,
            "backtest_runs",
            "SELECT created_at, request FROM backtest_runs WHERE status = 'finished' AND release_id IS NULL",
        )
        found = []
        for created_at, text in rows:
            request = json.loads(text)
            if request.get("develop") and any(
                (item["name"], item.get("version")) == (strategy, version) for item in request["strategies"]
            ):
                found.append((created_at, date.fromisoformat(request["start"])))
        return found

    def versions_tested(self, strategy: str) -> int:
        """How many different candidates of the strategy and its copies have a finished backtest (R77).

        A candidate is the rules with their numbers, the symbols and the
        schedule. The name does not count, so that a copy without a change is not
        another one.
        """
        family = self.family(strategy)
        marks = ", ".join("?" * len(family))
        rows = _read(
            self._database,
            "backtest_runs",
            "SELECT s.parameters, s.symbols, s.schedule FROM backtest_strategies s "  # noqa: S608
            "JOIN backtest_runs r ON r.run_id = s.run_id "
            f"WHERE r.status = 'finished' AND r.release_id IS NULL AND s.strategy IN ({marks})",
            tuple(family),
        )
        candidates = set()
        for parameters, symbols, schedule in rows:
            values = {name: value for name, value in json.loads(parameters).items() if name != "name"}
            candidates.add((_json(values), symbols, schedule))
        return len(candidates)

    def _steps(self, tail: str, values: Sequence[object]) -> list[ResearchStep]:
        columns = ", ".join(item.name for item in fields(ResearchStep))
        rows = _read(self._database, "research_steps", f"SELECT {columns} FROM research_steps {tail}", values)  # noqa: S608
        steps = []
        for row in rows:
            step = dict(zip((item.name for item in fields(ResearchStep)), row, strict=True))
            for name in ("parameters", "settings", "result"):
                step[name] = None if step[name] is None else json.loads(step[name])
            for name in ("start", "first_day", "last_day"):
                step[name] = None if step[name] is None else date.fromisoformat(step[name])
            steps.append(ResearchStep(**step))
        return steps


def _read(database: Path, table: str, sql: str, values: Sequence[object] = ()) -> list[tuple[Any, ...]]:
    """The rows, or none if the database or *table* is not there."""
    if not database.exists():
        return []
    with closing(open_read_only(database)) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone() is None:
            return []
        return connection.execute(sql, tuple(values)).fetchall()


def _json(value: object) -> str:
    return json.dumps(value, allow_nan=False, sort_keys=True)

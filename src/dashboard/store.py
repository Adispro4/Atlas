"""Read-only access to the trading databases and files of each account (R3, R82).

Nothing here writes, and nothing raises to a page: a file or table that is not
there yet gives no value, and one that cannot be read gives a sentence about it.
"""

from __future__ import annotations

import math
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from src.core.file_lock import is_locked


if TYPE_CHECKING:
    from pathlib import Path

    from src.dashboard.settings import Account


__all__: list[str] = [
    "AccountSnapshot",
    "AccountState",
    "EquityRecord",
    "FileFacts",
    "RunState",
    "account_state",
    "backtest_run_status",
    "file_facts",
    "read_account",
]

_TIMEOUT_SECONDS = 1.0
"""A page is asked for every few seconds, so it does not wait long for a locked file."""

_lock_guard = threading.Lock()
"""Looking at a lock takes it for an instant, so two pages must not look at once."""


class RunState(StrEnum):
    """What the trading process of an account is doing, as far as its files tell."""

    HALTED = "Halted"
    RUNNING = "Running"
    STOPPED = "Stopped"
    UNKNOWN = "State unknown"


@dataclass(frozen=True)
class AccountState:
    """The state of an account. ``process_running`` is ``None`` if it cannot be told."""

    state: RunState
    process_running: bool | None


@dataclass(frozen=True)
class EquityRecord:
    """The newest row of ``portfolio_equity``. ``equity`` is in ``currency``."""

    session_date: date
    as_of: datetime
    equity: Decimal
    currency: str
    in_dollars_only: bool = False
    """The database was written before both currencies were stored."""


@dataclass(frozen=True)
class AccountSnapshot:
    """What the databases of an account hold at this moment."""

    equity: EquityRecord | None
    open_positions: int | None
    last_heartbeat: datetime | None
    problems: tuple[str, ...]


@dataclass(frozen=True)
class FileFacts:
    """Size and last change of a file. Both are ``None`` if it is not there."""

    path: Path
    size: int | None
    modified: float | None


def account_state(account: Account) -> AccountState:
    """Halted if the kill switch file exists, else running if the trading lock is held, else stopped."""
    try:
        with _lock_guard:
            running = is_locked(account.lock_file)
        halted = account.kill_switch_file.exists()
    except OSError:
        return AccountState(RunState.UNKNOWN, None)
    if halted:
        return AccountState(RunState.HALTED, running)
    return AccountState(RunState.RUNNING if running else RunState.STOPPED, running)


def read_account(account: Account, currency: str) -> AccountSnapshot:
    """The last recorded equity, the open positions and the last heartbeat.

    The equity is in *currency* if the newest day has a row for it. Otherwise it is
    in the currency of the row that there is, which the record says.
    """
    problems: list[str] = []
    equity: EquityRecord | None = None
    positions: int | None = None
    heartbeat: datetime | None = None

    try:
        equity = _last_equity(account.audit_db, currency)
    except (sqlite3.Error, OSError, ValueError, ArithmeticError) as exc:
        problems.append(_problem(account.audit_db, exc))

    try:
        row = _last_row(account.state_db, "session_state", "SELECT last_heartbeat_time FROM session_state WHERE id = 1")
        if row is not None:
            heartbeat = _moment(row[0])
        row = _last_row(
            account.state_db, "strategy_positions", "SELECT COUNT(*) FROM strategy_positions WHERE quantity != 0"
        )
        if row is not None:
            positions = int(str(row[0]))
    except (sqlite3.Error, OSError, ValueError) as exc:
        problems.append(_problem(account.state_db, exc))

    return AccountSnapshot(equity, positions, heartbeat, tuple(problems))


def backtest_run_status(stored: str, job: str | None) -> str:
    """The true status of a saved backtest run.

    A process that was killed leaves ``running`` in the registry, which the dashboard must not
    change (R3). *stored* is the status in ``backtest_runs``. *job* is the status of the job
    that made the run (``JobQueue.status_of_run``), or ``None`` if no job of ours knows it.
    """
    if stored != "running":
        return stored
    if job in ("running", "stopping"):
        return "running"
    if job is not None:
        return "failed"
    return "unknown, started outside the dashboard"


def file_facts(path: Path) -> FileFacts:
    """Size and last change of *path*, with the write-ahead file of a database counted in."""
    size: int | None = None
    modified: float | None = None
    for candidate in (path, path.with_name(f"{path.name}-wal")):
        try:
            status = candidate.stat()
        except OSError:
            if candidate == path:
                break
            continue
        size = (size or 0) + status.st_size
        modified = max(modified or 0.0, status.st_mtime)
    return FileFacts(path, size, modified)


def _last_equity(path: Path, currency: str) -> EquityRecord | None:
    """The newest equity. A database before version 4 has one row for each day, in dollars."""
    old = not _has_column(path, "portfolio_equity", "currency")
    if old:
        query = "SELECT session_date, as_of, equity, 'USD' FROM portfolio_equity ORDER BY session_date DESC LIMIT 1"
        parameters: tuple[object, ...] = ()
    else:
        query = (
            "SELECT session_date, as_of, equity, currency FROM portfolio_equity "
            "ORDER BY session_date DESC, currency = ? DESC LIMIT 1"
        )
        parameters = (currency,)
    row = _last_row(path, "portfolio_equity", query, parameters)
    if row is None:
        return None
    return EquityRecord(date.fromisoformat(str(row[0])), _moment(row[1]), _amount(row[2]), str(row[3]), old)


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=_TIMEOUT_SECONDS)


def _has_column(path: Path, table: str, column: str) -> bool:
    """Whether *table* has *column*. ``True`` while the file or table is not there, as a new one will."""
    if not path.exists():
        return True
    with closing(_connect(path)) as connection:
        found = {str(row[1]) for row in connection.execute("SELECT * FROM pragma_table_info(?)", (table,))}
    return not found or column in found


def _last_row(path: Path, table: str, query: str, parameters: tuple[object, ...] = ()) -> tuple[object, ...] | None:
    """The first row of *query*, or ``None`` while the file or *table* is not there yet."""
    if not path.exists():
        return None
    with closing(_connect(path)) as connection:
        known = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,))
        if known.fetchone() is None:
            return None
        row: tuple[object, ...] | None = connection.execute(query, parameters).fetchone()
        return row


def _moment(value: object) -> datetime:
    moment = datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        msg = f"time without a time zone: {value}"
        raise ValueError(msg)
    return moment


def _amount(value: object) -> Decimal:
    number = float(str(value))
    if not math.isfinite(number):
        msg = f"amount that is not a number: {value}"
        raise ValueError(msg)
    return Decimal(str(number))


def _problem(path: Path, exc: Exception) -> str:
    return f"{path.name} cannot be read: {exc}"

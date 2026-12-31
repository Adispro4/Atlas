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
from typing import TYPE_CHECKING, Any

from src.core.const import WORKING_ORDER_STATUSES
from src.core.drift import DRIFT_PAUSE
from src.core.file_lock import is_locked


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from src.dashboard.settings import Account


__all__: list[str] = [
    "AccountSnapshot",
    "AccountState",
    "DriftPrompt",
    "DriftStored",
    "EquityRecord",
    "FileFacts",
    "Holdings",
    "RunState",
    "StoredOrder",
    "StoredPosition",
    "StoredStrategy",
    "UnpricedTrade",
    "account_state",
    "backtest_run_status",
    "file_facts",
    "read_account",
    "read_drift",
    "read_holdings",
    "table_columns",
    "table_rows",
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
class StoredPosition:
    """A position in ``strategy_positions``. A negative quantity is a short position."""

    strategy_name: str
    symbol: str
    quantity: float
    avg_entry_price: float
    currency: str


@dataclass(frozen=True)
class StoredOrder:
    """An order in ``order_audit`` that the broker may still fill."""

    strategy_name: str
    symbol: str
    action: str
    order_type: str
    remaining: float
    price: float | None
    """Limit price, or the trigger price of a stop."""
    status: str
    protects: bool
    """A stop or target that belongs to an entry."""


@dataclass(frozen=True)
class StoredStrategy:
    """What ``strategy_state`` holds about one strategy."""

    state: str
    reason: str | None
    since: datetime | None
    times_stopped: int


@dataclass(frozen=True)
class UnpricedTrade:
    """A trade of which IBKR reported no price, so that an estimate counts."""

    trade_id: int
    strategy_name: str
    symbol: str
    side: str
    quantity: float
    estimate: float
    currency: str
    at: datetime


@dataclass(frozen=True)
class Holdings:
    """What the databases of an account hold, for its trading pages."""

    positions: tuple[StoredPosition, ...]
    orders: tuple[StoredOrder, ...]
    strategies: dict[str, StoredStrategy]
    unpriced: tuple[UnpricedTrade, ...]
    heartbeat: datetime | None
    newest_order: datetime | None
    """The last change of any order."""
    halted_on: date | None
    """The day on which the daily loss limit was reached last."""
    problems: tuple[str, ...]


@dataclass(frozen=True)
class DriftPrompt:
    """A prompt of the drift check that waits for an answer."""

    prompt_id: int
    strategy_name: str
    session_date: date
    level: int
    reason: str
    done: str | None
    """What Atlas did by itself."""
    paused_by_check: bool
    """The drift check has paused the strategy, so keeping it means trading it again."""


@dataclass(frozen=True)
class DriftStored:
    """What the drift check saved in the database of an account."""

    prompts: tuple[DriftPrompt, ...]
    halved: frozenset[str]
    """Strategies whose new positions get less than their full size."""
    problem: str | None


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


def read_holdings(account: Account) -> Holdings:
    """Positions, working orders, strategy states and trades without a price, as last recorded.

    A part that cannot be read is empty and named in ``problems``, so that the
    others are still shown.
    """
    problems: list[str] = []

    def rows(path: Path, table: str, query: str, make: Callable[..., object], *parameters: object) -> list[Any]:
        try:
            return [make(*row) for row in _all_rows(path, table, query, parameters)]
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            problems.append(_problem(path, exc))
            return []

    def has(path: Path, table: str, column: str) -> bool:
        try:
            return _has_column(path, table, column)
        except (sqlite3.Error, OSError):
            return True  # the query says what is wrong

    state_db, audit_db = account.state_db, account.audit_db
    currency = "currency" if has(state_db, "strategy_positions", "currency") else "'USD'"
    positions = rows(
        state_db,
        "strategy_positions",
        f"SELECT strategy_name, symbol, quantity, avg_entry_price, {currency} FROM strategy_positions "  # noqa: S608
        "WHERE quantity != 0 ORDER BY strategy_name, symbol",
        lambda name, symbol, quantity, price, money: StoredPosition(
            str(name), str(symbol), float(quantity), float(price), str(money)
        ),
    )
    marks = ", ".join("?" * len(WORKING_ORDER_STATUSES))
    orders = rows(
        audit_db,
        "order_audit",
        "SELECT strategy_name, symbol, action, order_type, remaining_qty, COALESCE(limit_price, aux_price), status, "  # noqa: S608 - marks only
        f"COALESCE(parent_id, 0) FROM order_audit WHERE status IN ({marks}) ORDER BY id",
        lambda name, symbol, action, kind, left, price, status, parent: StoredOrder(
            str(name),
            str(symbol),
            str(action),
            str(kind),
            float(left),
            None if price is None else float(price),
            str(status),
            bool(parent),
        ),
        *WORKING_ORDER_STATUSES,
    )
    strategies = rows(
        state_db,
        "strategy_state",
        "SELECT strategy_name, current_state, transition_reason, last_transition_at, isolation_count "
        "FROM strategy_state",
        lambda name, state, reason, since, stopped: (
            str(name),
            StoredStrategy(str(state), None if reason is None else str(reason), _moment(since), int(stopped or 0)),
        ),
    )
    unpriced: list[Any] = []
    if has(state_db, "strategy_trades", "price_unknown"):
        currency = "currency" if has(state_db, "strategy_trades", "currency") else "'USD'"
        unpriced = rows(
            state_db,
            "strategy_trades",
            f"SELECT id, strategy_name, symbol, side, quantity, fill_price, {currency}, trade_time "  # noqa: S608
            "FROM strategy_trades WHERE price_unknown = 1 ORDER BY id",
            lambda number, name, symbol, side, quantity, price, money, at: UnpricedTrade(
                int(number), str(name), str(symbol), str(side), float(quantity), float(price), str(money), _moment(at)
            ),
        )
    halted = "daily_halt_date" if has(state_db, "session_state", "daily_halt_date") else "NULL"
    session = rows(
        state_db,
        "session_state",
        f"SELECT last_heartbeat_time, {halted} FROM session_state WHERE id = 1",  # noqa: S608 - a column or NULL
        lambda beat, day: (_moment(beat), None if day is None else date.fromisoformat(str(day))),
    )
    newest = rows(
        audit_db,
        "order_audit",
        "SELECT MAX(last_updated_at) FROM order_audit",
        lambda at: None if at is None else _moment(at),
    )
    return Holdings(
        positions=tuple(positions),
        orders=tuple(orders),
        strategies=dict(strategies),
        unpriced=tuple(unpriced),
        heartbeat=session[0][0] if session else None,
        newest_order=newest[0] if newest else None,
        halted_on=session[0][1] if session else None,
        problems=tuple(dict.fromkeys(problems)),
    )


def read_drift(account: Account) -> DriftStored:
    """Open prompts, the more urgent first, and who has half size.

    A database from before the drift check has neither, which is no problem.
    """
    path = account.state_db
    try:
        prompts = tuple(
            DriftPrompt(
                prompt_id=int(str(number)),
                strategy_name=str(name),
                session_date=date.fromisoformat(str(day)),
                level=int(str(level)),
                reason=str(reason),
                done=None if done is None else str(done),
                paused_by_check=state == "paused" and str(why or "").startswith(DRIFT_PAUSE),
            )
            for number, name, day, level, reason, done, state, why in _all_rows(
                path,
                "drift_prompts",
                "SELECT p.id, p.strategy_name, p.session_date, p.level, p.reason, p.done, s.current_state, "
                "s.transition_reason FROM drift_prompts p LEFT JOIN strategy_state s "
                "ON s.strategy_name = p.strategy_name WHERE p.answer IS NULL ORDER BY p.level DESC, p.id",
                (),
            )
        )
        halved = frozenset(
            str(name)
            for name, factor in _all_rows(
                path,
                "size_changes",
                "SELECT strategy_name, factor FROM size_changes "
                "WHERE id IN (SELECT MAX(id) FROM size_changes GROUP BY strategy_name)",
                (),
            )
            if float(str(factor)) < 1
        )
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        return DriftStored((), frozenset(), _problem(path, exc))
    return DriftStored(prompts, halved, None)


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


def table_columns(path: Path, table: str) -> frozenset[str]:
    """The columns of *table*, none while the file or the table is not there."""
    if not path.exists():
        return frozenset()
    with closing(_connect(path)) as connection:
        found = connection.execute("SELECT * FROM pragma_table_info(?)", (table,))
        return frozenset(str(row[1]) for row in found)


def table_rows(path: Path, table: str, query: str, parameters: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    """Every row of *query*, none while the file or *table* is not there yet."""
    return _all_rows(path, table, query, parameters)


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


def _all_rows(path: Path, table: str, query: str, parameters: tuple[object, ...]) -> list[tuple[object, ...]]:
    """Every row of *query*, none while the file or *table* is not there yet."""
    if not path.exists():
        return []
    with closing(_connect(path)) as connection:
        known = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,))
        if known.fetchone() is None:
            return []
        return connection.execute(query, parameters).fetchall()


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

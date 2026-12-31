"""State persistence — SQLite adapter for live_state.sqlite.

Manages the persistence layer beneath the in-memory ``VirtualLedger``
(Feature 4.4) and the strategy lifecycle state machine.

Module layout (Feature 4.5):
  - ``StatePersistence`` — async context manager owning a persistent
    ``sqlite3.Connection`` to ``live_state.sqlite``.  Creates 5 tables
    (``strategy_positions``, ``strategy_trades``, ``strategy_state``,
    ``risk_events``, ``session_state``) plus ``strategy_transitions`` in
    ``audit.sqlite``.
  - Schema version tracking (C-26): ``schema_version`` table in both
    ``live_state.sqlite`` and ``audit.sqlite``.  Sequential migrations
    bring each database up to ``CURRENT_SCHEMA_VERSION`` on startup.

Dependency constraints:
  - No imports from ``src/backtest/`` (enforced by import-linter).
  - Imports ``VirtualLedger``, ``VirtualPosition`` from
    ``src/execution/execution``.
  - Imports ``StateError``, ``StateCorruptionError`` from
    ``src/core/errors``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import shutil
import sqlite3
import sys
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.core.alerts import alert
from src.core.currency import VIEW_CURRENCIES, FillInViews, NewestRate, Profit
from src.core.errors import PrecisionError, StateCorruptionError, StateError, StateTransitionError
from src.core.precision import to_execution_decimal
from src.execution.state.history import HISTORY_DDLS, HistoryStore


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping
    from types import TracebackType

    from src.core.context import LiveContext
    from src.core.types import NotifierProtocol
    from src.execution.orders.execution import VirtualLedger, VirtualPosition
    from src.execution.state.history import TradingTerms


logger = logging.getLogger(__name__)

__all__: list[str] = [
    "CURRENT_AUDIT_SCHEMA_VERSION",
    "CURRENT_SCHEMA_VERSION",
    "RUNNING_STATES",
    "SHUTDOWN_PAUSE_REASON",
    "VALID_TRANSITIONS",
    "DailySession",
    "StatePersistence",
    "StrategyRecord",
    "resume_strategy",
]

_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag for state persistence operations (product_requirements.md §3)."""

_STRATEGY_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}
"""Logging domain tag for strategy lifecycle operations (product_requirements.md §3)."""

# ── Valid lifecycle state transitions (contracts.md §13) ──────────────────────

VALID_TRANSITIONS: dict[str, set[str]] = {
    "discovered": {"validated"},
    "validated": {"backtested"},
    "backtested": {"promoted"},
    "promoted": {"active"},
    "active": {"paused", "isolated", "disabled", "flattened"},
    "paused": {"active", "isolated", "disabled"},
    "isolated": {"active", "disabled"},
    "flattened": {"disabled"},
    "disabled": set(),
}
"""Allowed (from_state → to_state) pairs for strategy lifecycle transitions.

Only the operator starts a disabled strategy again, see ``resume_strategy()``.
"""

_STATES_BEFORE_ACTIVE: tuple[str, ...] = ("discovered", "validated", "backtested", "promoted")

RUNNING_STATES: frozenset[str] = frozenset({"active", "paused"})
"""In these states a strategy is asked what it wants. If it is paused, the risk gate refuses its entries."""

SHUTDOWN_PAUSE_REASON: str = "graceful_shutdown"
"""Transition reason of strategies that a normal shutdown pauses. A restart activates them again."""

_RESUME_REASON: str = "operator_resume"

_ALL_STATES: frozenset[str] = frozenset(VALID_TRANSITIONS)
"""All recognized lifecycle states."""

_MAX_ISOLATION_COUNT: int = 3
"""Auto-disable threshold: strategy disabled after this many isolations."""

# ── Valid session phase transitions (Feature 4.6, Req 1.3) ───────────────────

_VALID_PHASE_TRANSITIONS: dict[str, set[str]] = {
    "booting": {"reconciling"},
    "reconciling": {"gap_filling", "operational"},
    "gap_filling": {"operational"},
    "operational": {"shutting_down"},
    "shutting_down": {"stopped"},
}
"""Allowed (from_phase → to_phase) pairs for session boot phases.

Special rule: any phase → ``"crashed"`` is always valid and is NOT
listed here — handled by a guard clause in ``update_phase()``.
"""


# ── DDL statements ───────────────────────────────────────────────────────────

_DDL_STRATEGY_POSITIONS: str = """
CREATE TABLE IF NOT EXISTS strategy_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity REAL NOT NULL,
    avg_entry_price REAL NOT NULL,
    entry_time TEXT NOT NULL,
    last_update_time TEXT NOT NULL,
    perm_id INTEGER,
    unrealized_pnl REAL NOT NULL DEFAULT 0.0,
    realized_pnl REAL NOT NULL DEFAULT 0.0,
    UNIQUE(strategy_name, symbol)
)
"""

_DDL_STRATEGY_TRADES: str = """
CREATE TABLE IF NOT EXISTS strategy_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    trade_time TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity REAL NOT NULL,
    fill_price REAL NOT NULL,
    perm_id INTEGER NOT NULL,
    commission REAL NOT NULL DEFAULT 0.0,
    realized_pnl_delta REAL NOT NULL DEFAULT 0.0
)
"""

_DDL_STRATEGY_STATE: str = """
CREATE TABLE IF NOT EXISTS strategy_state (
    strategy_name TEXT PRIMARY KEY,
    current_state TEXT NOT NULL,
    previous_state TEXT,
    transition_reason TEXT,
    last_transition_at TEXT NOT NULL,
    isolation_count INTEGER NOT NULL DEFAULT 0,
    activated_at TEXT
)
"""

_DDL_RISK_EVENTS: str = """
CREATE TABLE IF NOT EXISTS risk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    event_type TEXT NOT NULL,
    gate_number INTEGER,
    error_code INTEGER,
    reason TEXT NOT NULL,
    severity TEXT NOT NULL
)
"""

_DDL_SESSION_STATE: str = """
CREATE TABLE IF NOT EXISTS session_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    session_dirty INTEGER NOT NULL,
    process_start_time TEXT NOT NULL,
    last_heartbeat_time TEXT NOT NULL,
    trading_mode TEXT NOT NULL,
    active_strategy_count INTEGER NOT NULL DEFAULT 0
)
"""

_DDL_STRATEGY_TRANSITIONS: str = """
CREATE TABLE IF NOT EXISTS strategy_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    reason TEXT,
    timestamp TEXT NOT NULL
)
"""

_DDL_DRIFT_EVALUATIONS: str = """
CREATE TABLE IF NOT EXISTS drift_evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    evaluation_timestamp TEXT NOT NULL,
    evaluation_type TEXT NOT NULL,
    window_type TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    baseline_json TEXT NOT NULL,
    sigma_json TEXT NOT NULL,
    escalation_tier TEXT NOT NULL,
    worst_metric TEXT NOT NULL,
    worst_sigma REAL NOT NULL,
    slippage_mean REAL,
    slippage_median REAL,
    slippage_p95 REAL,
    slippage_max REAL,
    slippage_count INTEGER NOT NULL DEFAULT 0,
    regime_context TEXT
)
"""

_DDL_DRIFT_EVALUATIONS_INDEX: str = """
CREATE INDEX IF NOT EXISTS idx_drift_eval_strategy_ts
    ON drift_evaluations (strategy_name, evaluation_timestamp)
"""

_DDL_SHUTDOWN_SNAPSHOTS: str = """
CREATE TABLE IF NOT EXISTS shutdown_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_json TEXT NOT NULL,
    shutdown_mode TEXT NOT NULL,
    trigger_source TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

_DDL_IDX_ORDER_AUDIT_REBALANCE_ID: str = (
    "CREATE INDEX IF NOT EXISTS idx_order_audit_rebalance_id ON order_audit(rebalance_id)"
)

# All state DB DDLs in creation order.
_STATE_DB_DDLS: tuple[str, ...] = (
    _DDL_STRATEGY_POSITIONS,
    _DDL_STRATEGY_TRADES,
    _DDL_STRATEGY_STATE,
    _DDL_RISK_EVENTS,
    _DDL_SESSION_STATE,
)

# ── Schema versioning (C-26) ─────────────────────────────────────────────────

CURRENT_SCHEMA_VERSION: int = 6
"""Current schema version for ``live_state.sqlite``.

Version 1 represents the full schema including all tables, columns,
and indexes as of the C-26 introduction.  Version 2 adds execution IDs
to trades and the daily halt to the session.  Version 3 adds the exit
reason and the release to trades, and removes the table of rebalance
cycles, which nothing filled.  Version 4 adds currencies and exchange
rates to positions and trades, and the results of each trade in every view
currency.  Version 5 adds the weight and limits that each strategy last started
with.  Version 6 marks trades whose price is only an estimate, and remembers which
executions made outside Atlas are booked already.  Future features that modify the schema increment this and add a migration function to
``_STATE_DB_MIGRATIONS``.
"""

_DDL_SCHEMA_VERSION: str = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL,
    applied_at TEXT NOT NULL
)
"""


def _migrate_v0_to_v1(conn: sqlite3.Connection) -> None:
    """Bootstrap migration: create all tables for the v1 schema.

    This handles both new databases (no tables at all) and existing
    pre-versioning databases (tables exist but no ``schema_version``).
    All DDL statements are ``CREATE TABLE IF NOT EXISTS`` / ``ALTER TABLE``
    with column-existence checks, so they are fully idempotent.
    """
    # Core tables
    for ddl in _STATE_DB_DDLS:
        conn.execute(ddl)

    # Column migrations (idempotent — check before ALTER)
    _idempotent_add_column(conn, "session_state", "phase", "TEXT NOT NULL DEFAULT 'stopped'")
    _idempotent_add_column(conn, "session_state", "pid", "INTEGER")
    _idempotent_add_column(conn, "session_state", "active_strategies", "TEXT DEFAULT '[]'")
    _idempotent_add_column(conn, "strategy_positions", "close_reason", "TEXT")
    _idempotent_add_column(conn, "strategy_state", "dispatch_mode", "TEXT")
    _idempotent_add_column(conn, "session_state", "high_water_mark_equity", "TEXT")
    _idempotent_add_column(conn, "strategy_positions", "sec_type", "TEXT NOT NULL DEFAULT 'STK'")


def _idempotent_add_column(conn: sqlite3.Connection, table: str, column: str, col_type: str) -> None:
    """Add a column to *table* if it does not already exist."""
    cursor = conn.execute(f"PRAGMA table_info({table})")
    existing = {row[1] for row in cursor.fetchall()}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return column in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """Add execution IDs to trades, and the daily halt and equity base to the session.

    Clears the stored equity peak. It was calculated with a formula that
    counted the full value of every position as profit, so keeping it
    could cause a false kill switch.
    """
    _idempotent_add_column(conn, "strategy_trades", "exec_id", "TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_strategy_trades_exec_id "
        "ON strategy_trades (exec_id) WHERE exec_id IS NOT NULL"
    )
    _idempotent_add_column(conn, "session_state", "daily_halt_date", "TEXT")
    _idempotent_add_column(conn, "session_state", "daily_session_date", "TEXT")
    _idempotent_add_column(conn, "session_state", "daily_session_start_equity", "TEXT")
    _idempotent_add_column(conn, "session_state", "hwm_initial_capital", "TEXT")
    _idempotent_add_column(conn, "strategy_state", "last_run_date", "TEXT")

    row = conn.execute("SELECT high_water_mark_equity FROM session_state WHERE id = 1").fetchone()
    if row is not None and row[0]:
        conn.execute("UPDATE session_state SET high_water_mark_equity = NULL WHERE id = 1")
        logger.warning(
            "Cleared the stored equity peak %s: it was calculated with the old equity formula. "
            "A new peak is recorded from now on.",
            row[0],
            extra=_DOMAIN,
        )


def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    """Add the reason why a fill reduced or closed a position, and the release behind it. Drop an unused table."""
    _idempotent_add_column(conn, "strategy_trades", "exit_reason", "TEXT")
    _idempotent_add_column(conn, "strategy_trades", "release_id", "TEXT")
    conn.execute("DROP TABLE IF EXISTS rebalance_cycles")


def _migrate_v3_to_v4(conn: sqlite3.Connection) -> None:
    """Add currencies. What is stored so far was all in dollars.

    The rates of old trades stay empty until ``rate_history.py`` fills them in.
    """
    for table in ("strategy_positions", "strategy_trades"):
        _idempotent_add_column(conn, table, "currency", "TEXT NOT NULL DEFAULT 'USD'")
        for column in ("gbp_rate", "usd_rate"):
            _idempotent_add_column(conn, table, column, "REAL")
    _idempotent_add_column(conn, "strategy_trades", "commission_currency", "TEXT NOT NULL DEFAULT 'USD'")
    for column in (
        "price_pnl_gbp",
        "currency_pnl_gbp",
        "price_pnl_usd",
        "currency_pnl_usd",
        "commission_gbp",
        "commission_usd",
    ):
        _idempotent_add_column(conn, "strategy_trades", column, "REAL")
    _idempotent_add_column(conn, "session_state", "base_currency", "TEXT NOT NULL DEFAULT 'USD'")
    _idempotent_add_column(conn, "session_state", "first_rate", "TEXT")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS exchange_rates (pair TEXT PRIMARY KEY, rate TEXT NOT NULL, as_of TEXT NOT NULL)"
    )


def _migrate_v4_to_v5(conn: sqlite3.Connection) -> None:
    """Add the weight and the limits of each strategy at its last start, see ``changed_terms.py``."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS strategy_terms "
        "(strategy_name TEXT PRIMARY KEY, terms TEXT NOT NULL, since TEXT NOT NULL)"
    )


def _migrate_v5_to_v6(conn: sqlite3.Connection) -> None:
    """Add what a position that changed outside Atlas needs, see ``outside_changes.py``."""
    _idempotent_add_column(conn, "strategy_trades", "price_unknown", "INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE TABLE IF NOT EXISTS outside_executions (exec_id TEXT PRIMARY KEY, booked_at TEXT NOT NULL)")


# Migration registry: version_number → migration function
_STATE_DB_MIGRATIONS: dict[int, object] = {
    1: _migrate_v0_to_v1,
    2: _migrate_v1_to_v2,
    3: _migrate_v2_to_v3,
    4: _migrate_v3_to_v4,
    5: _migrate_v4_to_v5,
    6: _migrate_v5_to_v6,
}


# ── Audit DB schema version (C-26) ──────────────────────────────────────────

CURRENT_AUDIT_SCHEMA_VERSION: int = 4
"""Current schema version for ``audit.sqlite``.

Version 2 adds the signal and equity history, version 3 the release, capital, equity
and entry block to signals, version 4 currencies to all of them and the currency exposure.
"""


def _migrate_audit_v0_to_v1(conn: sqlite3.Connection) -> None:
    """Bootstrap migration for audit.sqlite: create all tables."""
    conn.execute(_DDL_STRATEGY_TRANSITIONS)
    conn.execute(_DDL_DRIFT_EVALUATIONS)
    conn.execute(_DDL_DRIFT_EVALUATIONS_INDEX)
    conn.execute(_DDL_SHUTDOWN_SNAPSHOTS)
    # Create index on order_audit(rebalance_id) if the table exists
    table_check = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='order_audit'").fetchone()
    if table_check is not None:
        conn.execute(_DDL_IDX_ORDER_AUDIT_REBALANCE_ID)


def _migrate_audit_v1_to_v2(conn: sqlite3.Connection) -> None:
    """Add the history of signals and equity."""
    for ddl in HISTORY_DDLS:
        conn.execute(ddl)


def _migrate_audit_v2_to_v3(conn: sqlite3.Connection) -> None:
    """Add the release of the strategy to its signals, and what it could work with."""
    for column, kind in (
        ("release_id", "TEXT"),
        ("capital", "REAL"),
        ("account_equity", "REAL"),
        ("entry_block", "TEXT"),
    ):
        _idempotent_add_column(conn, "strategy_signals", column, kind)


def _migrate_audit_v3_to_v4(conn: sqlite3.Connection) -> None:
    """Add currencies. What is stored so far was all in dollars, so it had no profit from exchange rates."""
    _idempotent_add_column(conn, "strategy_signals", "base_currency", "TEXT")
    conn.execute(
        "UPDATE strategy_signals SET base_currency = 'USD' WHERE base_currency IS NULL AND capital IS NOT NULL"
    )
    old = [table for table in ("portfolio_equity", "strategy_equity") if not _has_column(conn, table, "currency")]
    for table in old:
        conn.execute(f"ALTER TABLE {table} RENAME TO {table}_v3")
    for ddl in HISTORY_DDLS:
        conn.execute(ddl)
    if "strategy_equity" in old:
        conn.execute(
            "INSERT INTO strategy_equity SELECT session_date, strategy_name, 'USD', as_of, realized_pnl, "
            "unrealized_pnl, realized_pnl + unrealized_pnl, 0, commission, exposure, market_value, open_positions, "
            "allocated FROM strategy_equity_v3"
        )
    if "portfolio_equity" in old:
        conn.execute(
            "INSERT INTO portfolio_equity SELECT session_date, 'USD', as_of, equity, initial_equity, "
            "equity - initial_equity + paid, 0, paid, exposure, broker_net_liquidation FROM (SELECT p.*, COALESCE("
            "(SELECT SUM(s.commission) FROM strategy_equity s WHERE s.session_date = p.session_date), 0) AS paid "
            "FROM portfolio_equity_v3 p)"
        )
    for table in old:
        conn.execute(f"DROP TABLE {table}_v3")


_AUDIT_DB_MIGRATIONS: dict[int, object] = {
    1: _migrate_audit_v0_to_v1,
    2: _migrate_audit_v1_to_v2,
    3: _migrate_audit_v2_to_v3,
    4: _migrate_audit_v3_to_v4,
}


# ── StatePersistence ─────────────────────────────────────────────────────────


def _rate_values(position: VirtualPosition) -> tuple[float | None, ...]:
    rates = position.entry_rates
    return tuple(float(rates[view]) if rates is not None else None for view in VIEW_CURRENCIES)


def _write_position(conn: sqlite3.Connection, position: VirtualPosition) -> None:
    """Save a position in place of its last state. The caller commits."""
    conn.execute(
        "INSERT OR REPLACE INTO strategy_positions "
        "(strategy_name, symbol, side, quantity, avg_entry_price, "
        "entry_time, last_update_time, perm_id, unrealized_pnl, realized_pnl, close_reason, sec_type, "
        "currency, gbp_rate, usd_rate) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            position.strategy_name,
            position.symbol,
            position.side,
            float(position.quantity),
            float(position.avg_entry_price),
            position.entry_time.isoformat(),
            position.last_update_time.isoformat(),
            position.perm_id,
            float(position.unrealized_pnl),
            float(position.realized_pnl),
            position.close_reason,
            position.sec_type,
            position.currency,
            *_rate_values(position),
        ),
    )


def _insert_trade(  # noqa: PLR0913 - one row
    conn: sqlite3.Connection,
    position: VirtualPosition,
    *,
    trade_time: datetime,
    side: str,
    quantity: Decimal,
    price: Decimal,
    perm_id: int,
    commission: Decimal,
    realized_pnl_delta: Decimal,
    exec_id: str | None,
    exit_reason: str | None,
    release_id: str | None,
    in_views: FillInViews | None,
    price_unknown: bool = False,
) -> None:
    """Add a trade that led to *position*. The caller commits."""
    conn.execute(
        "INSERT INTO strategy_trades "
        "(strategy_name, symbol, trade_time, side, quantity, fill_price, "
        "perm_id, commission, realized_pnl_delta, exec_id, exit_reason, release_id, currency, "
        "commission_currency, gbp_rate, usd_rate, price_pnl_gbp, currency_pnl_gbp, price_pnl_usd, currency_pnl_usd, "
        "commission_gbp, commission_usd, price_unknown) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            position.strategy_name,
            position.symbol,
            trade_time.isoformat(),
            side,
            float(abs(quantity)),
            float(price),
            perm_id,
            float(commission),
            float(realized_pnl_delta),
            exec_id,
            exit_reason,
            release_id,
            position.currency,
            in_views.commission_currency if in_views is not None else position.currency,
            *(in_views.values() if in_views is not None else [None] * 8),
            int(price_unknown),
        ),
    )


@dataclass(frozen=True)
class OutsideTrade:
    """A change of a position that no order of Atlas made, and the position after it."""

    position: VirtualPosition
    when: datetime
    quantity: Decimal
    """Signed."""
    price: Decimal
    price_known: bool
    realized_pnl_delta: Decimal
    exit_reason: str
    in_views: FillInViews


@dataclass(frozen=True)
class DailySession:
    """The daily loss limit's day, which starts when the first market opens."""

    session_date: date
    start_equity: Decimal
    halt_date: date | None


@dataclass(frozen=True)
class StrategyRecord:
    """What ``strategy_state`` holds about one strategy."""

    state: str
    reason: str | None
    since: datetime
    times_stopped: int
    """How often it was stopped after errors."""

    @property
    def goes_on_at_start(self) -> bool:
        """Whether only the last normal shutdown paused it."""
        return self.state == "paused" and self.reason == SHUTDOWN_PAUSE_REASON


def resume_strategy(state_db: Path, audit_db: Path, strategy_name: str, *, cause_solved: bool = False) -> str | None:
    """Let a strategy that is paused or was stopped after errors trade again, on the operator's order.

    For the command line while Atlas does not run. Returns why it had
    stopped, or ``None`` if there is nothing to resume. Raises
    ``StateTransitionError`` as ``StatePersistence.resume_strategy()`` does.
    """
    with closing(sqlite3.connect(state_db)) as conn, conn:
        resumed = _resume(conn, strategy_name, cause_solved=cause_solved)
    if resumed is None:
        return None
    state, reason, now = resumed
    with closing(sqlite3.connect(audit_db)) as conn, conn:
        conn.execute(
            "INSERT INTO strategy_transitions (strategy_name, from_state, to_state, reason, timestamp) "
            "VALUES (?, ?, 'active', ?, ?)",
            (strategy_name, state, _RESUME_REASON, now),
        )
    return f"{state}: {reason or 'no reason recorded'}"


def _resume(conn: sqlite3.Connection, strategy_name: str, *, cause_solved: bool) -> tuple[str, str | None, str] | None:
    """Make the strategy active. Returns the state and reason until now, and the time of the change."""
    row = conn.execute(
        "SELECT current_state, transition_reason FROM strategy_state "
        "WHERE strategy_name = ? AND current_state IN ('paused', 'isolated', 'disabled')",
        (strategy_name,),
    ).fetchone()
    if row is None:
        return None
    if row[0] == "disabled" and not cause_solved:
        msg = (
            f"'{strategy_name}' was stopped after errors {_MAX_ISOLATION_COUNT} times or more. "
            "It starts again only if you confirm that the cause is solved"
        )
        raise StateTransitionError(msg)
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "UPDATE strategy_state SET current_state = 'active', previous_state = current_state, "
        "transition_reason = ?, last_transition_at = ? WHERE strategy_name = ?",
        (_RESUME_REASON, now, strategy_name),
    )
    return str(row[0]), row[1], now


class StatePersistence:
    """SQLite persistence adapter for ``live_state.sqlite``.

    Async context manager that opens the database, sets WAL + NORMAL
    pragmas, runs an integrity check, creates all tables, and upserts
    the ``session_state`` singleton.

    All ``sqlite3`` operations are synchronous — they run in the asyncio
    thread, heartbeat and backup included.  Never call them from another
    thread: a transaction belongs to the connection, so two threads would
    commit or roll back each other's writes.

    Parameters
    ----------
    context : LiveContext
        Shared Phase 4 infrastructure container.  Must have
        ``state_db_path`` set to a non-None ``Path``.
    ledger : VirtualLedger
        The in-memory position tracker to persist from / rehydrate into.
    """

    def __init__(
        self, context: LiveContext, ledger: VirtualLedger, *, release_ids: Mapping[str, str] | None = None
    ) -> None:
        config = context.config

        # Validate state_db_path is set (fail-fast before any I/O)
        if context.state_db_path is None:
            raise StateError("State database path is not configured")

        self._state_db_path: Path = context.state_db_path
        self._ledger: VirtualLedger = ledger
        self._config = config
        self._release_ids = release_ids or {}
        self.terms_of: Callable[[str], TradingTerms] | None = None
        """Gives the capital of a strategy, for the record of its signals. Set once the capital is known."""
        self._trading_mode: str = config.ibkr.trading_mode

        # Audit DB (optional — skip audit writes if not configured)
        if context.audit_db_path is None:
            logger.warning(
                "audit_db_path is not configured — lifecycle transition audit logging disabled",
                extra=_DOMAIN,
            )
            self._audit_enabled: bool = False
            self._audit_db_path: Path | None = None
        else:
            self._audit_enabled = True
            self._audit_db_path = context.audit_db_path

        # Connection state (set in __aenter__)
        self._conn: sqlite3.Connection | None = None
        self._previous_session: dict[str, object] | None = None

        # Optional notifier for CRITICAL alerts (Feature 6.1)
        self._notifier: NotifierProtocol | None = context.notifier

        # Heartbeat state (set in start_heartbeat, Layer 9)
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._consecutive_heartbeat_failures: int = 0
        self._last_backup_second: str = ""

    @property
    def history(self) -> HistoryStore:
        """Where signals and equity are recorded for later. Does nothing if the audit DB is off."""
        return HistoryStore(self._audit_db_path if self._audit_enabled else None, self._release_ids, self.terms_of)

    def _check_conn(self) -> sqlite3.Connection:
        """Return the active connection or raise if used after close / before __aenter__."""
        if self._conn is None:
            raise StateCorruptionError("StatePersistence connection is None — used after close or before __aenter__")
        return self._conn

    async def __aenter__(self) -> StatePersistence:
        """Open the database, configure pragmas, create tables, upsert session.

        Steps:
          1. Create parent directories for the state DB file.
          2. Open ``sqlite3.connect()`` to ``live_state.sqlite``.
          3. Set ``PRAGMA journal_mode=WAL`` and ``PRAGMA synchronous=NORMAL``.
          4. Run ``PRAGMA integrity_check``.  If corrupt, raise
             ``StateCorruptionError`` (corruption recovery in Layer 8).
          5. Create all tables via ``CREATE TABLE IF NOT EXISTS``.
          6. Create ``strategy_transitions`` table in audit DB if enabled.
          7. Keep the last session's row for crash detection, then start a new
             session in it with ``session_dirty=1``.

        Returns
        -------
        StatePersistence
            Self, for ``async with`` usage.

        Raises
        ------
        StateError
            If the database cannot be opened or parent directory
            creation fails.
        StateCorruptionError
            If ``PRAGMA integrity_check`` returns non-``"ok"`` (placeholder
            — replaced with full corruption recovery in Layer 8).
        """
        self._open_connection()
        self._configure_pragmas()
        self._check_integrity()
        self._run_migrations()
        self._init_audit_db()
        self._previous_session = self.get_session_state()
        self._upsert_session_state()

        logger.info(
            "StatePersistence initialized: db=%s mode=%s",
            self._state_db_path,
            self._trading_mode,
            extra=_DOMAIN,
        )
        return self

    def _open_connection(self) -> None:
        """Create parent directories and open the SQLite connection."""
        try:
            self._state_db_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            msg = f"Cannot create state DB directory {self._state_db_path.parent}: {exc}"
            logger.critical(msg, extra=_DOMAIN)
            raise StateError(msg) from exc

        try:
            self._conn = sqlite3.connect(str(self._state_db_path))
        except (sqlite3.OperationalError, OSError) as exc:
            msg = f"Cannot open state database at {self._state_db_path}: {exc}"
            logger.critical(msg, extra=_DOMAIN)
            raise StateError(msg) from exc

    def _configure_pragmas(self) -> None:
        """Set WAL journal mode and synchronous=NORMAL.

        If pragma execution fails with ``DatabaseError`` (file is not
        a valid SQLite database), delegates to ``_check_integrity()``
        which handles corruption recovery or raises
        ``StateCorruptionError``.
        """
        conn = self._check_conn()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.DatabaseError:
            # File is not a valid SQLite DB — treat as corruption
            # Delegate to _check_integrity which handles recovery
            self._check_integrity()
            return

        result = conn.execute("PRAGMA journal_mode").fetchone()
        if result is None or result[0] != "wal":
            actual = result[0] if result else "unknown"
            logger.warning(
                "journal_mode is '%s' instead of 'wal' — performance may be degraded",
                actual,
                extra=_DOMAIN,
            )

    def _check_integrity(self) -> None:
        """Run ``PRAGMA integrity_check``; attempt backup restoration on corruption.

        If the database is corrupt:
          1. Log CRITICAL with integrity check result.
          2. Notify via optional notifier (if available).
          3. Enumerate backups newest-first, find first valid one.
          4. Copy-then-rename to restore the valid backup.
          5. Re-open connection and re-configure pragmas.

        If no valid backup exists, writes an incident journal entry
        and raises ``StateCorruptionError`` to halt the process.
        """
        conn = self._check_conn()

        # Attempt integrity check — DatabaseError means the file is not a valid DB
        try:
            integrity_result = conn.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.DatabaseError:
            integrity_result = None

        if integrity_result is not None and integrity_result[0] == "ok":
            return  # Database is healthy

        actual = integrity_result[0] if integrity_result else "no result"
        msg = f"State database integrity check failed: {actual}"
        logger.critical(msg, extra=_DOMAIN)

        # Notify via optional notifier (Feature 6.1)
        if self._notifier is not None:
            try:
                self._notifier.notify("CRITICAL", "records_failed", f"{msg}. The newest good backup is used instead.")
            except Exception:  # Best-effort notification — see steering_friction_log.md 2026-09-09
                logger.warning("Failed to send corruption notification", extra=_DOMAIN)

        # Close the corrupt connection before attempting restore
        conn.close()
        self._conn = None

        # Attempt backup restoration
        restored = self._attempt_backup_restore()

        if not restored:
            # No valid backup — write incident and halt
            self._write_incident(
                event_type="state_db_corruption",
                details={
                    "integrity_check_result": actual,
                    "backup_count_examined": self._count_backup_files(),
                },
            )
            raise StateCorruptionError(msg)

    def _attempt_backup_restore(self) -> bool:
        """Try to restore from the newest valid backup.

        Returns ``True`` if a valid backup was restored and the
        connection re-opened successfully, ``False`` otherwise.
        """
        backup_dir = self._state_db_path.parent / "backups"
        if not backup_dir.is_dir():
            logger.critical("No backups directory found at %s", backup_dir, extra=_DOMAIN)
            return False

        prefix = f"live_state_{self._trading_mode}_"
        suffix = ".sqlite"

        # Collect and sort newest-first by filename timestamp
        backup_files: list[tuple[str, Path]] = []
        for f in backup_dir.iterdir():
            name = f.name
            if name.startswith(prefix) and name.endswith(suffix) and f.is_file():
                ts_part = name[len(prefix) : -len(suffix)]
                backup_files.append((ts_part, f))

        if not backup_files:
            logger.critical("No backup files found in %s", backup_dir, extra=_DOMAIN)
            return False

        # Sort newest first (descending)
        backup_files.sort(key=lambda x: x[0], reverse=True)

        skipped = 0
        for _ts, backup_path in backup_files:
            # Validate the backup via integrity check
            try:
                test_conn = sqlite3.connect(str(backup_path))
                try:
                    result = test_conn.execute("PRAGMA integrity_check").fetchone()
                    is_valid = result is not None and result[0] == "ok"
                finally:
                    test_conn.close()
            except (sqlite3.Error, OSError):
                is_valid = False

            if not is_valid:
                skipped += 1
                continue

            # Found a valid backup — copy-then-rename
            if self._restore_from_backup(backup_path):
                logger.warning(
                    "Restored state DB from backup %s (skipped %d corrupt backups)",
                    backup_path.name,
                    skipped,
                    extra=_DOMAIN,
                )
                return True

            # Copy-then-rename failed — fall through
            logger.critical(
                "Copy-then-rename failed for backup %s",
                backup_path.name,
                extra=_DOMAIN,
            )
            break

        return False

    def _restore_from_backup(self, backup_path: Path) -> bool:
        """Safe copy-then-rename from *backup_path* to ``live_state.sqlite``.

        1. Copy backup to a temp file in the same directory.
        2. Verify the copy via ``PRAGMA integrity_check``.
        3. Atomically rename temp to ``live_state.sqlite``.
        4. Re-open connection and re-configure pragmas.

        Returns ``True`` on success, ``False`` on any failure.
        """
        temp_path = self._state_db_path.with_suffix(".sqlite.tmp")
        try:
            # Step 1: Copy
            shutil.copy2(str(backup_path), str(temp_path))

            # Step 2: Verify the copy
            verify_conn = sqlite3.connect(str(temp_path))
            try:
                result = verify_conn.execute("PRAGMA integrity_check").fetchone()
                if result is None or result[0] != "ok":
                    return False
            finally:
                verify_conn.close()

            # Step 3: Atomic rename (same filesystem)
            temp_path.replace(self._state_db_path)

            # Step 4: Re-open connection and configure pragmas
            self._conn = sqlite3.connect(str(self._state_db_path))
            self._configure_pragmas()

            return True
        except (OSError, sqlite3.Error) as exc:
            logger.critical(
                "Failed to restore from backup %s: %s",
                backup_path,
                exc,
                extra=_DOMAIN,
            )
            # Clean up temp file if it exists
            if temp_path.exists():
                with contextlib.suppress(OSError):
                    temp_path.unlink()
            return False

    def _count_backup_files(self) -> int:
        """Count backup files for the current mode (for incident reporting)."""
        backup_dir = self._state_db_path.parent / "backups"
        if not backup_dir.is_dir():
            return 0
        prefix = f"live_state_{self._trading_mode}_"
        suffix = ".sqlite"
        return sum(
            1 for f in backup_dir.iterdir() if f.name.startswith(prefix) and f.name.endswith(suffix) and f.is_file()
        )

    def _create_tables(self) -> None:
        """Create all state DB tables."""
        conn = self._check_conn()
        for ddl in _STATE_DB_DDLS:
            conn.execute(ddl)
        conn.commit()

    # ── Schema migration framework (C-26) ─────────────────────────────

    def _run_migrations(self) -> None:
        """Bring the database schema up to ``CURRENT_SCHEMA_VERSION``.

        Sequence:
          1. Ensure ``schema_version`` table exists.
          2. Read current version (0 if no rows → bootstrap).
          3. Run sequential migration functions up to ``CURRENT_SCHEMA_VERSION``.
          4. Each migration runs inside a transaction.
        """
        conn = self._check_conn()

        # Ensure schema_version table exists
        conn.execute(_DDL_SCHEMA_VERSION)
        conn.commit()

        # Read current version (0 if empty → bootstrap)
        row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        current_version: int = row[0] if row is not None and row[0] is not None else 0

        if current_version >= CURRENT_SCHEMA_VERSION:
            logger.debug(
                "Schema is up to date: version=%d",
                current_version,
                extra=_DOMAIN,
            )
            return

        self._copy_before_migration(current_version)

        # Run sequential migrations
        for target_version in range(current_version + 1, CURRENT_SCHEMA_VERSION + 1):
            migration_fn = _STATE_DB_MIGRATIONS.get(target_version)
            if migration_fn is None:
                msg = f"Missing migration function for version {target_version}"
                logger.critical(msg, extra=_DOMAIN)
                raise StateError(msg)

            logger.info(
                "Running state DB migration: v%d → v%d",
                target_version - 1,
                target_version,
                extra=_DOMAIN,
            )

            conn.execute("BEGIN")
            try:
                migration_fn(conn)
                now_iso = datetime.now(UTC).isoformat()
                conn.execute(
                    "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                    (target_version, now_iso),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                msg = f"Migration to v{target_version} failed"
                logger.critical(msg, exc_info=True, extra=_DOMAIN)
                raise StateError(msg) from None

        logger.info(
            "Schema migration complete: v%d → v%d",
            current_version,
            CURRENT_SCHEMA_VERSION,
            extra=_DOMAIN,
        )

    def _copy_before_migration(self, current_version: int) -> None:
        """Copy an existing database beside itself before changing its schema."""
        conn = self._check_conn()
        has_data = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'strategy_positions'"
        ).fetchone()
        if has_data is None:
            return
        path = self._state_db_path
        target = path.with_name(f"{path.stem}.v{current_version}-{datetime.now(UTC):%Y%m%d_%H%M%S}{path.suffix}")
        try:
            copy = sqlite3.connect(str(target))
            try:
                conn.backup(copy)
            finally:
                copy.close()
        except (sqlite3.Error, OSError) as exc:
            msg = f"Could not copy {path} to {target} before migrating it: {exc}"
            logger.critical(msg, extra=_DOMAIN)
            raise StateError(msg) from exc
        logger.info("Copied the state database to %s before migrating it", target, extra=_DOMAIN)

    def _migrate_session_state(self) -> None:
        """Add ``phase``, ``pid``, ``active_strategies`` columns if missing.

        Idempotent — safe to call multiple times on the same database.
        Uses ``PRAGMA table_info(session_state)`` to detect which
        columns already exist before issuing ``ALTER TABLE``.

        Called from ``__aenter__()`` after ``_create_tables()`` and
        before ``_upsert_session_state()``.
        """
        conn = self._check_conn()
        cursor = conn.execute("PRAGMA table_info(session_state)")
        existing_columns: set[str] = {row[1] for row in cursor.fetchall()}

        if "phase" not in existing_columns:
            conn.execute("ALTER TABLE session_state ADD COLUMN phase TEXT NOT NULL DEFAULT 'stopped'")
        if "pid" not in existing_columns:
            conn.execute("ALTER TABLE session_state ADD COLUMN pid INTEGER")
        if "active_strategies" not in existing_columns:
            conn.execute("ALTER TABLE session_state ADD COLUMN active_strategies TEXT DEFAULT '[]'")
        conn.commit()

    def _migrate_close_reason_column(self) -> None:
        """Add ``close_reason`` column to ``strategy_positions`` if missing.

        Idempotent — safe to call multiple times.
        """
        conn = self._check_conn()
        cursor = conn.execute("PRAGMA table_info(strategy_positions)")
        existing_columns: set[str] = {row[1] for row in cursor.fetchall()}

        if "close_reason" not in existing_columns:
            conn.execute("ALTER TABLE strategy_positions ADD COLUMN close_reason TEXT")
            conn.commit()

    def _migrate_dispatch_mode(self) -> None:
        """Add ``dispatch_mode`` column to ``strategy_state`` if missing.

        Idempotent — safe to call multiple times.  Existing rows get
        ``dispatch_mode = NULL`` which the dispatcher interprets as
        "use the global default from ``config.execution.dispatch_mode``".
        """
        conn = self._check_conn()
        cursor = conn.execute("PRAGMA table_info(strategy_state)")
        existing_columns: set[str] = {row[1] for row in cursor.fetchall()}

        if "dispatch_mode" not in existing_columns:
            conn.execute("ALTER TABLE strategy_state ADD COLUMN dispatch_mode TEXT")
            conn.commit()

    def _migrate_kill_switch_state(self) -> None:
        """Add ``high_water_mark_equity`` column to ``session_state`` and ``sec_type`` column to ``strategy_positions`` if missing.

        Idempotent — safe to call multiple times on the same database.
        Uses ``PRAGMA table_info()`` to detect which columns already
        exist before issuing ``ALTER TABLE``.

        The ``high_water_mark_equity`` column stores a ``decimal.Decimal``
        as its string representation.  ``NULL`` until first HWM set.

        The ``sec_type`` column stores the IBKR contract security type
        (``"STK"``, ``"FUT"``, ``"OPT"``, ``"CASH"``).  Defaults to
        ``"STK"`` for pre-existing rows.

        Called from ``__aenter__()`` after ``_migrate_dispatch_mode()``.
        """
        conn = self._check_conn()

        # HWM column on session_state
        cursor = conn.execute("PRAGMA table_info(session_state)")
        session_columns: set[str] = {row[1] for row in cursor.fetchall()}
        if "high_water_mark_equity" not in session_columns:
            conn.execute("ALTER TABLE session_state ADD COLUMN high_water_mark_equity TEXT")

        # sec_type column on strategy_positions
        cursor = conn.execute("PRAGMA table_info(strategy_positions)")
        position_columns: set[str] = {row[1] for row in cursor.fetchall()}
        if "sec_type" not in position_columns:
            conn.execute("ALTER TABLE strategy_positions ADD COLUMN sec_type TEXT NOT NULL DEFAULT 'STK'")

        conn.commit()

    def _init_audit_db(self) -> None:
        """Create and migrate audit DB schema if enabled."""
        if not self._audit_enabled or self._audit_db_path is None:
            return
        try:
            self._audit_db_path.parent.mkdir(parents=True, exist_ok=True)
            audit_conn = sqlite3.connect(str(self._audit_db_path))
            try:
                audit_conn.execute("PRAGMA journal_mode=WAL")
                audit_conn.execute("PRAGMA synchronous=NORMAL")

                # Schema versioning for audit DB (C-26)
                audit_conn.execute(_DDL_SCHEMA_VERSION)
                audit_conn.commit()

                row = audit_conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
                current_version: int = row[0] if row is not None and row[0] is not None else 0

                for target_version in range(current_version + 1, CURRENT_AUDIT_SCHEMA_VERSION + 1):
                    migration_fn = _AUDIT_DB_MIGRATIONS.get(target_version)
                    if migration_fn is None:
                        logger.critical(
                            "Missing audit migration for version %d",
                            target_version,
                            extra=_DOMAIN,
                        )
                        break

                    logger.info(
                        "Running audit DB migration: v%d → v%d",
                        target_version - 1,
                        target_version,
                        extra=_DOMAIN,
                    )
                    audit_conn.execute("BEGIN")
                    try:
                        migration_fn(audit_conn)
                        now_iso = datetime.now(UTC).isoformat()
                        audit_conn.execute(
                            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                            (target_version, now_iso),
                        )
                        audit_conn.execute("COMMIT")
                    except Exception:
                        audit_conn.execute("ROLLBACK")
                        logger.warning(
                            "Audit DB migration to v%d failed — audit logging may be degraded",
                            target_version,
                            exc_info=True,
                            extra=_DOMAIN,
                        )
                        break

                # Always attempt to create the order_audit index — the table
                # may have been created by ExecutionManager after the initial
                # migration ran.
                table_check = audit_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='order_audit'"
                ).fetchone()
                if table_check is not None:
                    audit_conn.execute(_DDL_IDX_ORDER_AUDIT_REBALANCE_ID)
                    audit_conn.commit()
            finally:
                audit_conn.close()
        except (sqlite3.Error, OSError) as exc:
            logger.warning(
                "Failed to initialize audit DB at %s: %s — audit logging disabled",
                self._audit_db_path,
                exc,
                extra=_DOMAIN,
            )
            self._audit_enabled = False

    def _upsert_session_state(self) -> None:
        """Start a new session in the singleton row.

        The equity peak and the daily halt stay as they are, because they
        have to survive a restart.
        """
        conn = self._check_conn()
        now_iso = datetime.now(UTC).isoformat()
        try:
            conn.execute(
                "INSERT INTO session_state "
                "(id, session_dirty, process_start_time, last_heartbeat_time, "
                "trading_mode, active_strategy_count, phase, pid, active_strategies) "
                "VALUES (1, 1, ?, ?, ?, 0, 'booting', ?, '[]') "
                "ON CONFLICT (id) DO UPDATE SET "
                "session_dirty = excluded.session_dirty, "
                "process_start_time = excluded.process_start_time, "
                "last_heartbeat_time = excluded.last_heartbeat_time, "
                "trading_mode = excluded.trading_mode, "
                "active_strategy_count = excluded.active_strategy_count, "
                "phase = excluded.phase, pid = excluded.pid, "
                "active_strategies = excluded.active_strategies",
                (now_iso, now_iso, self._trading_mode, os.getpid()),
            )
            conn.commit()
        except sqlite3.Error as exc:
            msg = f"Failed to upsert session_state: {exc}"
            logger.critical(msg, extra=_DOMAIN)
            self._write_incident(
                event_type="session_state_upsert_failure",
                details={"error": str(exc), "db_path": str(self._state_db_path)},
            )
            sys.exit(1)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close the database connection."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # ── Daily loss limit ──────────────────────────────────────────────

    def load_daily_session(self) -> DailySession | None:
        """The daily loss session that was last saved, or ``None``."""
        row = (
            self._check_conn()
            .execute(
                "SELECT daily_session_date, daily_session_start_equity, daily_halt_date FROM session_state WHERE id = 1"
            )
            .fetchone()
        )
        if row is None or row[0] is None or row[1] is None:
            return None
        return DailySession(
            session_date=date.fromisoformat(row[0]),
            start_equity=Decimal(row[1]),
            halt_date=date.fromisoformat(row[2]) if row[2] else None,
        )

    def save_daily_session(self, *, session_date: date, start_equity: Decimal, halt_date: date | None) -> None:
        """Replace the saved daily loss session."""
        conn = self._check_conn()
        conn.execute(
            "UPDATE session_state SET daily_session_date = ?, daily_session_start_equity = ?, daily_halt_date = ? "
            "WHERE id = 1",
            (session_date.isoformat(), str(start_equity), halt_date.isoformat() if halt_date else None),
        )
        conn.commit()

    # ── Session state tracking (Layer 7) ──────────────────────────────

    def _update_session_heartbeat(self) -> None:
        """Update the session_state heartbeat timestamp and active strategy count.

        Called by the heartbeat timer (Layer 9).  Counts strategies
        currently in ``active`` state and writes the current UTC
        timestamp.
        """
        conn = self._check_conn()
        active_count = conn.execute("SELECT COUNT(*) FROM strategy_state WHERE current_state = 'active'").fetchone()[0]
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "UPDATE session_state SET last_heartbeat_time = ?, active_strategy_count = ? WHERE id = 1",
            (now_iso, active_count),
        )
        conn.commit()

    def mark_clean_shutdown(self) -> None:
        """Mark the session as cleanly shut down.

        Sets ``session_dirty = 0``, ``phase = 'stopped'``, and updates
        ``last_heartbeat_time``.  Called by Feature 5.5 (Graceful
        Shutdown) as the final persistence operation before process exit.
        """
        conn = self._check_conn()
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "UPDATE session_state SET session_dirty = 0, phase = 'stopped', last_heartbeat_time = ? WHERE id = 1",
            (now_iso,),
        )
        conn.commit()

    def update_phase(self, phase: str) -> None:
        """Transition the session boot phase with validation.

        Valid transitions are defined in ``_VALID_PHASE_TRANSITIONS``.
        Any phase → ``"crashed"`` is always valid (special rule).

        Parameters
        ----------
        phase : str
            Target phase.  One of ``"booting"``, ``"reconciling"``,
            ``"gap_filling"``, ``"operational"``, ``"shutting_down"``,
            ``"stopped"``, ``"crashed"``.

        Raises
        ------
        StateTransitionError
            If the requested transition is not valid.
        """
        conn = self._check_conn()

        row = conn.execute("SELECT phase FROM session_state WHERE id = 1").fetchone()
        current_phase: str = row[0] if row is not None else "booting"

        # Any phase → "crashed" is always valid
        if phase != "crashed":
            allowed = _VALID_PHASE_TRANSITIONS.get(current_phase, set())
            if phase not in allowed:
                msg = f"Invalid session phase transition: {current_phase!r} -> {phase!r}"
                raise StateTransitionError(msg)

        conn.execute(
            "UPDATE session_state SET phase = ? WHERE id = 1",
            (phase,),
        )
        conn.commit()
        logger.info(
            "Session phase: %s -> %s",
            current_phase,
            phase,
            extra={"domain": "[SYSTEM.CORE]"},
        )

    @property
    def previous_session(self) -> dict[str, object] | None:
        """The session row as the last process left it, or ``None`` on the first start."""
        return self._previous_session

    def get_session_state(self) -> dict[str, object] | None:
        """Read the current ``session_state`` singleton row.

        Returns
        -------
        dict or None
            Dict with keys ``session_dirty``, ``process_start_time``,
            ``last_heartbeat_time``, ``trading_mode``,
            ``active_strategy_count``, ``phase``, ``pid``,
            ``active_strategies``.  Returns ``None`` if no row exists.
        """
        conn = self._check_conn()
        row = conn.execute(
            "SELECT session_dirty, process_start_time, last_heartbeat_time, "
            "trading_mode, active_strategy_count, phase, pid, active_strategies "
            "FROM session_state WHERE id = 1"
        ).fetchone()

        if row is None:
            return None

        return {
            "session_dirty": row[0],
            "process_start_time": row[1],
            "last_heartbeat_time": row[2],
            "trading_mode": row[3],
            "active_strategy_count": row[4],
            "phase": row[5],
            "pid": row[6],
            "active_strategies": row[7],
        }

    def get_intentionally_closed_positions(self) -> dict[tuple[str, str], str]:
        """Return positions with ``close_reason`` set and ``quantity = 0``.

        Used by boot reconciliation to filter out positions that were
        deliberately closed (kill switch, operator flatten, etc.) so
        their absence on the broker side is not treated as a discrepancy.

        Returns
        -------
        dict[tuple[str, str], str]
            Mapping of ``(strategy_name, symbol)`` to ``close_reason``.
        """
        conn = self._check_conn()
        rows = conn.execute(
            "SELECT strategy_name, symbol, close_reason "
            "FROM strategy_positions "
            "WHERE ABS(quantity) = 0 AND close_reason IS NOT NULL"
        ).fetchall()

        return {(row[0], row[1]): row[2] for row in rows}

    # ── High-water mark persistence (Feature 5.4, Layer 1) ───────────

    def persist_hwm(self, hwm: Decimal) -> None:
        """Persist the high-water mark equity to ``session_state``.

        Stores ``hwm`` as its string representation in the
        ``high_water_mark_equity`` column.  Synchronous commit.

        Best-effort: on ``sqlite3.Error``, logs WARNING and does NOT
        raise — HWM is persisted for cross-restart recovery but a
        failure must not disrupt live monitoring.

        Parameters
        ----------
        hwm : Decimal
            The current high-water mark equity value.
        """
        conn = self._check_conn()
        try:
            conn.execute(
                "UPDATE session_state SET high_water_mark_equity = ? WHERE id = 1",
                (str(hwm),),
            )
            conn.commit()
        except sqlite3.Error:
            logger.warning(
                "Failed to persist HWM equity=%s — continuing with in-memory value",
                hwm,
                exc_info=True,
                extra=_DOMAIN,
            )

    def load_hwm(self) -> Decimal | None:
        """Load the persisted high-water mark equity from ``session_state``.

        Returns
        -------
        Decimal or None
            The stored HWM as ``Decimal``, or ``None`` if no HWM has
            been persisted (column is ``NULL`` or empty string) or if
            the stored value is invalid.
        """
        conn = self._check_conn()
        try:
            row = conn.execute("SELECT high_water_mark_equity FROM session_state WHERE id = 1").fetchone()
            if row is None or row[0] is None or row[0] == "":
                return None
            return Decimal(row[0])
        except Exception:
            logger.warning(
                "Failed to load HWM from session_state — returning None",
                exc_info=True,
                extra=_DOMAIN,
            )
            return None

    def use_base_currency(self, currency: str) -> None:
        """Forget amounts that were stored in another base currency: the equity peak and the day's starting equity.

        Compared with an equity in pounds, a peak in dollars would look like a
        loss. A day on which the loss limit was reached stays as it is, so the
        change does not lift the halt.
        """
        conn = self._check_conn()
        row = conn.execute("SELECT base_currency, high_water_mark_equity FROM session_state WHERE id = 1").fetchone()
        if row is None or row[0] == currency:
            return
        logger.log(
            logging.INFO if row[1] is None else logging.WARNING,
            "The base currency is now %s and was %s. The equity peak %s and the start of the daily loss limit "
            "begin again.",
            currency,
            row[0],
            row[1],
            extra=_DOMAIN,
        )
        conn.execute(
            "UPDATE session_state SET base_currency = ?, high_water_mark_equity = NULL, hwm_initial_capital = NULL, "
            "first_rate = NULL, daily_session_date = CASE WHEN daily_halt_date IS NULL THEN NULL ELSE daily_session_date END, "
            "daily_session_start_equity = CASE WHEN daily_halt_date IS NULL THEN NULL ELSE daily_session_start_equity "
            "END WHERE id = 1",
            (currency,),
        )
        conn.commit()

    # ── Exchange rates ─────────────────────────────────────────────────

    def first_rate(self, rate_now: Decimal) -> Decimal:
        """The dollars per pound of the day on which Atlas began to count in this base currency.

        The starting equity in the other view currency is worked out with it,
        so that it does not change from day to day. The first call stores
        *rate_now*.
        """
        conn = self._check_conn()
        row = conn.execute("SELECT first_rate FROM session_state WHERE id = 1").fetchone()
        if row is not None and row[0]:
            return Decimal(row[0])
        conn.execute("UPDATE session_state SET first_rate = ? WHERE id = 1", (str(rate_now),))
        conn.commit()
        return rate_now

    def load_rate(self, pair: tuple[str, str]) -> NewestRate | None:
        """The rate that was last saved."""
        row = (
            self._check_conn()
            .execute("SELECT rate, as_of FROM exchange_rates WHERE pair = ?", (".".join(pair),))
            .fetchone()
        )
        return NewestRate(Decimal(row[0]), datetime.fromisoformat(row[1])) if row is not None else None

    def save_rate(self, pair: tuple[str, str], rate: NewestRate) -> None:
        """Replace the saved rate of *pair*."""
        conn = self._check_conn()
        conn.execute(
            "INSERT OR REPLACE INTO exchange_rates (pair, rate, as_of) VALUES (?, ?, ?)",
            (".".join(pair), str(rate.value), rate.as_of.isoformat()),
        )
        conn.commit()

    def align_hwm_with_capital(self, starting_equity: Decimal) -> None:
        """Move the equity peak by any change to ``risk.initial_equity``.

        The peak includes the starting equity from the config. Without this,
        lowering that setting would look like a loss and could liquidate the
        account, and raising it would hide one.
        """
        conn = self._check_conn()
        row = conn.execute(
            "SELECT high_water_mark_equity, hwm_initial_capital FROM session_state WHERE id = 1"
        ).fetchone()
        if row is not None and row[0] and row[1] and Decimal(row[1]) != starting_equity:
            moved = Decimal(row[0]) + starting_equity - Decimal(row[1])
            logger.warning(
                "Starting equity changed from %s to %s, so the equity peak moves from %s to %s",
                row[1],
                starting_equity,
                row[0],
                moved,
                extra=_DOMAIN,
            )
            conn.execute("UPDATE session_state SET high_water_mark_equity = ? WHERE id = 1", (str(moved),))
        conn.execute("UPDATE session_state SET hwm_initial_capital = ? WHERE id = 1", (str(starting_equity),))
        conn.commit()

    # ── Heartbeat timer (Layer 9) ────────────────────────────────────────

    _MAX_CONSECUTIVE_HEARTBEAT_FAILURES: int = 3
    """Log CRITICAL after this many consecutive heartbeat failures."""

    async def start_heartbeat(self) -> None:
        """Start the periodic heartbeat timer as a background asyncio task.

        The timer fires every ``heartbeat_interval_sec`` seconds,
        flushing all in-memory positions to SQLite and triggering a backup.
        It runs on the event loop, like every other write: a second thread on
        the same connection would end or roll back the transaction of a fill.

        Consecutive ``sqlite3.Error`` failures are counted.  After
        ``_MAX_CONSECUTIVE_HEARTBEAT_FAILURES``, a CRITICAL log warns
        that crash recovery data may be stale.  The timer continues
        regardless.
        """
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def _heartbeat_loop(self) -> None:
        """Internal heartbeat loop — runs until cancelled."""
        interval = self._config.storage.heartbeat_interval_sec
        while True:
            await asyncio.sleep(interval)
            try:
                self._heartbeat_batch_persist()
                self._consecutive_heartbeat_failures = 0
            except sqlite3.Error as exc:
                self._consecutive_heartbeat_failures += 1
                logger.warning(
                    "Heartbeat persist failed (consecutive=%d): %s",
                    self._consecutive_heartbeat_failures,
                    exc,
                    extra=_DOMAIN,
                )
                if self._consecutive_heartbeat_failures >= self._MAX_CONSECUTIVE_HEARTBEAT_FAILURES:
                    logger.critical(
                        "Heartbeat persist failed %d consecutive times — crash recovery data may be stale",
                        self._consecutive_heartbeat_failures,
                        extra=_DOMAIN | alert("records_failed"),
                    )

    def _heartbeat_batch_persist(self) -> None:
        """Flush all in-memory positions to SQLite in a single transaction.

        Synchronous, on the event loop.  Writes all positions atomically
        (``BEGIN``/``COMMIT``), then updates the session heartbeat
        timestamp and triggers a backup.
        """
        conn = self._check_conn()

        all_positions = self._ledger.get_all_positions()

        # Atomic batch write: BEGIN → N INSERTs → COMMIT
        conn.execute("BEGIN")
        try:
            for strat_positions in all_positions.values():
                for position in strat_positions.values():
                    _write_position(conn, position)
            conn.execute("COMMIT")
        except sqlite3.Error:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise

        self._update_session_heartbeat()
        self.create_backup()

    async def stop_heartbeat(self) -> None:
        """Stop the heartbeat timer and execute a final flush.

        Cancels the background task (if running), awaits its
        cancellation, then executes one final batch persist to ensure
        all in-memory positions are flushed to disk.

        Safe to call even if the timer was never started or was
        already stopped.
        """
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                logger.info("Heartbeat timer cancelled", extra=_DOMAIN)
            self._heartbeat_task = None

        # Final flush — best-effort
        try:
            self._heartbeat_batch_persist()
        except (sqlite3.Error, OSError) as exc:
            logger.warning(
                "Final heartbeat flush failed: %s",
                exc,
                extra=_DOMAIN,
            )

    def flush_positions(self) -> None:
        """One-shot synchronous flush of all in-memory positions to SQLite.

        Public wrapper for ``_heartbeat_batch_persist()``.  Intended for
        callers that need a single immediate persist outside the
        heartbeat cycle (e.g. ``ShutdownManager`` re-persisting after
        post-snapshot fills).

        Raises on ``sqlite3.Error`` — caller is responsible for
        catching.
        """
        self._heartbeat_batch_persist()

    # ── Backup (Layer 8) ────────────────────────────────────────────────

    def create_backup(self) -> None:
        """Create a backup of ``live_state.sqlite`` with FIFO rotation.

        Computes backup filename as
        ``live_state_{mode}_{YYYYMMDD_HHMMSS}.sqlite``, copies via
        ``sqlite3.Connection.backup()``, and rotates old backups to
        stay within ``max_backup_count``.

        Same-second calls are skipped (dedup guard).

        On any failure (``OSError``, ``sqlite3.Error``), logs WARNING
        and returns — trading continues regardless.
        """
        if self._conn is None:
            return

        try:
            self._do_backup()
        except (OSError, sqlite3.Error) as exc:
            logger.warning(
                "Backup failed for %s: %s — trading continues",
                self._state_db_path,
                exc,
                extra=_DOMAIN,
            )

    def _do_backup(self) -> None:
        """Inner backup logic — raises on failure so caller can catch."""
        conn = self._check_conn()

        backup_dir = self._state_db_path.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)

        # Compute timestamp for filename
        now = datetime.now(UTC)
        ts_str = now.strftime("%Y%m%d_%H%M%S")

        # Same-second dedup
        if ts_str == self._last_backup_second:
            return

        filename = f"live_state_{self._trading_mode}_{ts_str}.sqlite"
        backup_path = backup_dir / filename

        # Copy via sqlite3 backup API
        dest_conn = sqlite3.connect(str(backup_path))
        try:
            conn.backup(dest_conn)
        finally:
            dest_conn.close()

        self._last_backup_second = ts_str

        # Rotate: delete oldest files exceeding max_backup_count
        self._rotate_backups(backup_dir)

    def _rotate_backups(self, backup_dir: Path) -> None:
        """Delete oldest backups exceeding ``max_backup_count``.

        Files are sorted by the ``YYYYMMDD_HHMMSS`` timestamp embedded
        in the filename (not filesystem mtime).  Never deletes the only
        remaining file for the current mode.
        """
        prefix = f"live_state_{self._trading_mode}_"
        suffix = ".sqlite"
        max_count = self._config.storage.max_backup_count

        # Collect matching files with their timestamp strings
        backup_files: list[tuple[str, Path]] = []
        for f in backup_dir.iterdir():
            name = f.name
            if name.startswith(prefix) and name.endswith(suffix) and f.is_file():
                ts_part = name[len(prefix) : -len(suffix)]
                backup_files.append((ts_part, f))

        if len(backup_files) <= max_count:
            return

        # Sort by timestamp ascending (oldest first)
        backup_files.sort(key=lambda x: x[0])

        # Delete oldest, but never the only remaining file
        to_delete = len(backup_files) - max_count
        for i in range(to_delete):
            if len(backup_files) - i <= 1:
                break  # Never delete the only remaining file
            try:
                backup_files[i][1].unlink()
            except OSError as exc:
                logger.warning(
                    "Failed to delete old backup %s: %s — retry next cycle",
                    backup_files[i][1],
                    exc,
                    extra=_DOMAIN,
                )

    # ── Rehydration (Layer 4) ────────────────────────────────────────────

    def rehydrate_positions(self, ledger: VirtualLedger) -> int:
        """Restore persisted positions into the in-memory ledger.

        Reads all rows from ``strategy_positions``, converts monetary ``REAL`` columns back to
        ``Decimal`` via ``to_execution_decimal()``, resets
        ``unrealized_pnl`` to zero (mark-to-market requires live
        prices), and calls ``ledger.restore_position()`` for each.

        Parameters
        ----------
        ledger : VirtualLedger
            The in-memory position tracker to populate.

        Returns
        -------
        int
            Number of open positions loaded.

        Raises
        ------
        StateError
            If a ``sqlite3.Error`` occurs during the read — the
            process cannot start without position integrity.
        """
        conn = self._check_conn()

        try:
            rows = conn.execute(
                "SELECT strategy_name, symbol, side, quantity, avg_entry_price, "
                "entry_time, last_update_time, perm_id, unrealized_pnl, realized_pnl, "
                "close_reason, sec_type, currency, gbp_rate, usd_rate "
                "FROM strategy_positions"
            ).fetchall()
        except sqlite3.Error as exc:
            msg = f"Failed to read strategy_positions for rehydration: {exc}"
            raise StateError(msg) from exc

        loaded = 0
        strategies_seen: set[str] = set()

        for row in rows:
            (
                strategy_name,
                symbol,
                side,
                raw_qty,
                raw_avg_price,
                entry_time_str,
                last_update_str,
                perm_id,
                _raw_unrealized,  # ignored — reset to zero below
                raw_realized,
                close_reason,
                raw_sec_type,
                currency,
                *raw_rates,
            ) = row

            try:
                entry_rates = None
                if None not in raw_rates:
                    entry_rates = dict(zip(VIEW_CURRENCIES, map(to_execution_decimal, raw_rates), strict=True))
                quantity = to_execution_decimal(raw_qty)
                avg_entry_price = to_execution_decimal(raw_avg_price)
                realized_pnl = to_execution_decimal(raw_realized)
            except PrecisionError:
                logger.warning(
                    "Skipping position %s/%s during rehydration: precision conversion failed "
                    "for monetary column (qty=%s, avg_price=%s, realized=%s)",
                    strategy_name,
                    symbol,
                    raw_qty,
                    raw_avg_price,
                    raw_realized,
                    extra=_DOMAIN,
                )
                continue

            # Parse ISO 8601 timestamps
            entry_time = datetime.fromisoformat(entry_time_str)
            last_update_time = datetime.fromisoformat(last_update_str)

            # Import VirtualPosition at call time (TYPE_CHECKING guard)
            from src.execution.orders.execution import VirtualPosition

            position = VirtualPosition(
                strategy_name=strategy_name,
                symbol=symbol,
                side=side if quantity != Decimal("0") else "FLAT",
                quantity=quantity,
                avg_entry_price=avg_entry_price,
                entry_time=entry_time,
                last_update_time=last_update_time,
                perm_id=perm_id,
                unrealized_pnl=Decimal("0"),  # Reset — MtM requires live prices
                realized_pnl=realized_pnl,
                close_reason=close_reason,
                sec_type=raw_sec_type if raw_sec_type else "STK",
                currency=currency,
                entry_rates=entry_rates,
            )

            # A closed position is restored too, because its realised profit
            # is part of the account's equity.
            restored = ledger.restore_position(
                position, self._open_lots(position), self._realized_in_views(strategy_name, symbol)
            )
            if quantity and restored.currency != currency:
                msg = (
                    f"{strategy_name} holds {symbol} in {currency}, but execution.listings now says "
                    f"{restored.currency}. Undo that change until the position is closed"
                )
                raise StateError(msg)
            if quantity != Decimal("0"):
                loaded += 1
                strategies_seen.add(strategy_name)

        logger.info(
            "Rehydrated %d positions across %d strategies",
            loaded,
            len(strategies_seen),
            extra=_DOMAIN,
        )
        return loaded

    def _realized_in_views(self, strategy_name: str, symbol: str) -> dict[str, Profit]:
        """What the trades of a position have realised so far, for each view currency."""
        row = (
            self._check_conn()
            .execute(
                "SELECT COALESCE(SUM(price_pnl_gbp), 0), COALESCE(SUM(currency_pnl_gbp), 0), "
                "COALESCE(SUM(price_pnl_usd), 0), COALESCE(SUM(currency_pnl_usd), 0) "
                "FROM strategy_trades WHERE strategy_name = ? AND symbol = ?",
                (strategy_name, symbol),
            )
            .fetchone()
        )
        amounts = iter([to_execution_decimal(value) for value in row])
        return {view: Profit(price=next(amounts), currency=next(amounts)) for view in VIEW_CURRENCIES}

    def _open_lots(
        self, position: VirtualPosition
    ) -> list[tuple[Decimal, Decimal, Mapping[str, Decimal] | None]] | None:
        """Price, size and exchange rates of each entry that *position* still consists of, worked out from its trades.

        ``None`` if the trades do not add up to the position, for example
        because it was changed outside Atlas. Its average price then counts.
        """
        if not position.quantity:
            return None
        rows = self._check_conn().execute(
            "SELECT side, quantity, fill_price, gbp_rate, usd_rate FROM strategy_trades "
            "WHERE strategy_name = ? AND symbol = ? ORDER BY id",
            (position.strategy_name, position.symbol),
        )
        lots: deque[tuple[Decimal, Decimal, Mapping[str, Decimal] | None]] = deque()
        sign = 0
        for side, quantity, price, *raw_rates in rows:
            left, trade_sign = to_execution_decimal(quantity), 1 if side == "BUY" else -1
            while left and lots and trade_sign != sign:
                lot_price, size, rates = lots.popleft()
                if size > left:
                    lots.appendleft((lot_price, size - left, rates))
                left = max(left - size, Decimal(0))
            if left:
                bought_at = None
                if None not in raw_rates:
                    bought_at = dict(zip(VIEW_CURRENCIES, map(to_execution_decimal, raw_rates), strict=True))
                lots.append((to_execution_decimal(price), left, bought_at))
                sign = trade_sign
        size = sum((size for _price, size, _rates in lots), Decimal(0))
        cost = sum((price * size for price, size, _rates in lots), Decimal(0))
        if sign * size != position.quantity:
            return None
        return list(lots) if math.isclose(cost / size, position.avg_entry_price, rel_tol=1e-9) else None

    # ── Query interface (Layer 4) ─────────────────────────────────────

    def _row_to_position(self, row: tuple[object, ...]) -> VirtualPosition | None:
        """Convert a strategy_positions row tuple to a VirtualPosition.

        Returns ``None`` if a monetary column fails precision conversion
        (logs WARNING and the caller skips the row).
        """
        (
            _id,
            strategy_name,
            symbol,
            side,
            raw_qty,
            raw_avg_price,
            entry_time_str,
            last_update_str,
            perm_id,
            raw_unrealized,
            raw_realized,
            close_reason,
            *extra,
        ) = row

        raw_sec_type, currency, *_rates = extra

        try:
            quantity = to_execution_decimal(raw_qty)
            avg_entry_price = to_execution_decimal(raw_avg_price)
            unrealized_pnl = to_execution_decimal(raw_unrealized)
            realized_pnl = to_execution_decimal(raw_realized)
        except PrecisionError:
            logger.warning(
                "Skipping position %s/%s: precision conversion failed",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
            return None

        from src.execution.orders.execution import VirtualPosition

        return VirtualPosition(
            strategy_name=strategy_name,
            symbol=symbol,
            side=side,
            quantity=quantity,
            avg_entry_price=avg_entry_price,
            entry_time=datetime.fromisoformat(entry_time_str),
            last_update_time=datetime.fromisoformat(last_update_str),
            perm_id=perm_id,
            unrealized_pnl=unrealized_pnl,
            realized_pnl=realized_pnl,
            close_reason=close_reason,
            sec_type=raw_sec_type if raw_sec_type else "STK",
            currency=str(currency),
        )

    def get_all_positions(self) -> dict[str, dict[str, VirtualPosition]]:
        """Return all non-flat positions grouped by strategy then symbol.

        Monetary ``REAL`` columns are converted to ``Decimal`` via
        ``to_execution_decimal()``.  Rows that fail precision conversion
        are skipped with a WARNING log.
        """
        conn = self._check_conn()
        rows = conn.execute("SELECT * FROM strategy_positions WHERE ABS(quantity) > 0").fetchall()

        result: dict[str, dict[str, VirtualPosition]] = {}
        for row in rows:
            pos = self._row_to_position(row)
            if pos is None:
                continue
            if pos.strategy_name not in result:
                result[pos.strategy_name] = {}
            result[pos.strategy_name][pos.symbol] = pos
        return result

    def get_positions_by_symbol(self, symbol: str) -> list[VirtualPosition]:
        """Return all non-flat positions for a given symbol across strategies."""
        conn = self._check_conn()
        rows = conn.execute(
            "SELECT * FROM strategy_positions WHERE symbol = ? AND ABS(quantity) > 0",
            (symbol,),
        ).fetchall()

        result: list[VirtualPosition] = []
        for row in rows:
            pos = self._row_to_position(row)
            if pos is not None:
                result.append(pos)
        return result

    def get_position_summary(self) -> dict[str, object]:
        """Return aggregate position statistics.

        Returns a dict with:
          - ``position_count``: number of non-FLAT positions.
          - ``strategy_count``: distinct strategies with non-FLAT positions.
          - ``total_notional``: always ``None`` (until Feature 5.4).
          - ``per_strategy_realized_pnl``: dict mapping strategy name
            to ``Decimal`` total realized PnL.
        """
        conn = self._check_conn()
        rows = conn.execute(
            "SELECT strategy_name, realized_pnl FROM strategy_positions WHERE ABS(quantity) > 0"
        ).fetchall()

        per_strategy: dict[str, Decimal] = {}
        strategies: set[str] = set()
        for strategy_name, raw_pnl in rows:
            strategies.add(strategy_name)
            try:
                pnl = to_execution_decimal(raw_pnl)
            except PrecisionError:
                pnl = Decimal("0")
            if strategy_name in per_strategy:
                per_strategy[strategy_name] += pnl
            else:
                per_strategy[strategy_name] = pnl

        return {
            "position_count": len(rows),
            "strategy_count": len(strategies),
            "total_notional": None,
            "per_strategy_realized_pnl": per_strategy,
        }

    def get_trades(
        self,
        strategy_name: str | None = None,
        symbol: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        """Return recent trades filtered by optional strategy and symbol.

        Ordered by ``trade_time DESC``.  Capped at *limit*
        (1 ≤ limit ≤ 10000).  Monetary ``REAL`` columns are converted
        to ``Decimal`` via ``to_execution_decimal()``.
        """
        conn = self._check_conn()
        limit = max(1, min(limit, 10000))

        query = (
            "SELECT id, strategy_name, symbol, trade_time, side, quantity, fill_price, "
            "perm_id, commission, realized_pnl_delta FROM strategy_trades WHERE 1=1"
        )
        params: list[object] = []
        if strategy_name is not None:
            query += " AND strategy_name = ?"
            params.append(strategy_name)
        if symbol is not None:
            query += " AND symbol = ?"
            params.append(symbol)
        query += " ORDER BY trade_time DESC LIMIT ?"
        params.append(limit)

        rows = conn.execute(query, params).fetchall()
        result: list[dict[str, object]] = []
        for row in rows:
            (_id, sn, sym, trade_time, side, raw_qty, raw_price, perm_id, raw_comm, raw_pnl_delta) = row
            try:
                quantity = to_execution_decimal(raw_qty)
                fill_price = to_execution_decimal(raw_price)
                commission = to_execution_decimal(raw_comm)
                realized_pnl_delta = to_execution_decimal(raw_pnl_delta)
            except PrecisionError:
                continue
            result.append(
                {
                    "id": _id,
                    "strategy_name": sn,
                    "symbol": sym,
                    "trade_time": trade_time,
                    "side": side,
                    "quantity": quantity,
                    "fill_price": fill_price,
                    "perm_id": perm_id,
                    "commission": commission,
                    "realized_pnl_delta": realized_pnl_delta,
                }
            )
        return result

    @contextlib.contextmanager
    def _order_audit(self) -> Iterator[sqlite3.Connection]:
        """Open the audit database, which holds ``order_audit``."""
        if self._audit_db_path is None:
            raise StateError("audit_db_path is not configured, so orders cannot be read")
        conn = sqlite3.connect(str(self._audit_db_path))
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def get_cancellable_order_ids(self) -> list[int]:
        """Return order IDs of working entries.

        Reads ``order_audit`` for orders with ``status IN ('SUBMITTED',
        'PARTIAL_FILL')`` and no parent.  A parent is stored as 0, as in
        the IBKR API, or as NULL.  Orders with a parent are stops and
        take-profits and are excluded.  So are exits, which are the orders
        that go against the position.

        Used by ``DailyCircuitBreaker._cancel_non_bracket_orders()``
        to determine which orders to cancel on daily halt activation.

        Returns
        -------
        list[int]
            Order IDs of cancellable non-bracket working orders.
            Empty list if no qualifying orders exist or on query error.
        """
        try:
            with self._order_audit() as conn:
                rows = conn.execute(
                    "SELECT order_id, strategy_name, symbol, action FROM order_audit "
                    "WHERE status IN ('SUBMITTED', 'PARTIAL_FILL') AND COALESCE(parent_id, 0) = 0"
                ).fetchall()
            return [
                order_id
                for order_id, strategy_name, symbol, action in rows
                if self._ledger.get_position(strategy_name, symbol).side != ("LONG" if action == "SELL" else "SHORT")
            ]
        except Exception:
            logger.error(
                "Failed to query cancellable order IDs from order_audit",
                exc_info=True,
                extra=_DOMAIN,
            )
            return []

    def update_order_status_on_cancel(
        self,
        order_id: int,
        *,
        rejection_reason: str = "",
    ) -> None:
        """Update an order's status to CANCELLED with a rejection reason.

        Best-effort: logs WARNING on failure, does NOT raise.
        Used by ``ShutdownManager._run_pause()`` to record
        ``rejection_reason="graceful_pause"`` (Req 2.8).
        """
        now_iso = datetime.now(UTC).isoformat()
        try:
            with self._order_audit() as conn:
                conn.execute(
                    "UPDATE order_audit SET status = 'CANCELLED', "
                    "rejection_reason = ?, last_updated_at = ? "
                    "WHERE order_id = ?",
                    (rejection_reason, now_iso, order_id),
                )
        except Exception:
            logger.warning(
                "Failed to update order_audit status for order %d",
                order_id,
                exc_info=True,
                extra=_DOMAIN,
            )

    def has_rebalance_for_date(self, strategy_name: str, date_str: str) -> bool:
        """Return ``True`` if an ``order_audit`` row with a non-NULL ``rebalance_id`` exists for *strategy_name* on *date_str*.

        Used by ``UniverseRebalanceScheduler`` for double-wake prevention
        (Req 2.5).  Fails **closed** (returns ``True``) on database error
        to prevent accidental double-rebalance.

        Parameters
        ----------
        strategy_name:
            Strategy name to check.
        date_str:
            Date in ``YYYY-MM-DD`` format, matched via SQLite ``DATE()``
            function against ``created_at``.
        """
        try:
            with self._order_audit() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) FROM order_audit "
                    "WHERE strategy_name = ? AND rebalance_id IS NOT NULL "
                    "AND DATE(created_at) = ?",
                    (strategy_name, date_str),
                ).fetchone()
            return row is not None and row[0] > 0
        except (sqlite3.Error, StateError):
            logger.warning(
                "Failed to check rebalance history for %s on %s — fail-closed (skip rebalance)",
                strategy_name,
                date_str,
                extra=_DOMAIN,
            )
            return True

    def get_risk_events(
        self,
        strategy_name: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        """Return recent risk events filtered by optional strategy.

        Ordered by ``timestamp DESC``.  Capped at *limit*
        (1 ≤ limit ≤ 10000).
        """
        conn = self._check_conn()
        limit = max(1, min(limit, 10000))

        query = "SELECT * FROM risk_events WHERE 1=1"
        params: list[object] = []
        if strategy_name is not None:
            query += " AND strategy_name = ?"
            params.append(strategy_name)
        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)

        rows = conn.execute(query, params).fetchall()
        result: list[dict[str, object]] = []
        for row in rows:
            (_id, ts, sn, sym, event_type, gate_number, error_code, reason, severity) = row
            result.append(
                {
                    "id": _id,
                    "timestamp": ts,
                    "strategy_name": sn,
                    "symbol": sym,
                    "event_type": event_type,
                    "gate_number": gate_number,
                    "error_code": error_code,
                    "reason": reason,
                    "severity": severity,
                }
            )
        return result

    # ── Strategy lifecycle state machine (Layer 5) ────────────────────

    def register_strategy(self, strategy_name: str, initial_state: str = "discovered") -> None:
        """Register a strategy with an initial lifecycle state.

        Idempotent — a duplicate call with the same ``strategy_name``
        is silently ignored (``INSERT OR IGNORE``).  Does not overwrite
        an existing row.
        """
        conn = self._check_conn()
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT OR IGNORE INTO strategy_state "
            "(strategy_name, current_state, last_transition_at, isolation_count) "
            "VALUES (?, ?, ?, 0)",
            (strategy_name, initial_state, now_iso),
        )
        conn.commit()

    def activate_strategy(self, strategy_name: str) -> bool:
        """Make a configured strategy active, if its saved state allows that.

        New strategies and those paused by a normal shutdown become active.
        One that was paused, isolated or disabled for any other reason
        stays so until the operator resumes it. Returns whether it runs: a
        paused one does, but only to close what it holds.
        """
        self.register_strategy(strategy_name, "promoted")
        row = (
            self._check_conn()
            .execute(
                "SELECT current_state, transition_reason FROM strategy_state WHERE strategy_name = ?", (strategy_name,)
            )
            .fetchone()
        )
        state, reason = str(row[0]), row[1]
        if state in _STATES_BEFORE_ACTIVE:
            for next_state in _STATES_BEFORE_ACTIVE[_STATES_BEFORE_ACTIVE.index(state) + 1 :]:
                self.transition_state(strategy_name, next_state, reason="listed in config")
        elif state == "paused" and reason != SHUTDOWN_PAUSE_REASON:
            logger.critical(
                "Strategy '%s' opens no positions: it is paused (%s). Its closing rule goes on. "
                "After checking why, use: python live.py resume --strategy %s",
                strategy_name,
                reason,
                strategy_name,
                extra=_STRATEGY_DOMAIN
                | alert("strategy_paused", strategy_name, text=f"It opens no positions: it is paused ({reason})."),
            )
            return True
        if state == "active":  # left by a crash
            return True
        if state in _STATES_BEFORE_ACTIVE or state == "paused":
            self.transition_state(strategy_name, "active", reason="activation")
            return True
        logger.critical(
            "Strategy '%s' does not run: it is %s (%s). After checking why, use: python live.py resume --strategy %s%s",
            strategy_name,
            state,
            reason,
            strategy_name,
            " --cause-solved" if state == "disabled" else "",
            extra=_STRATEGY_DOMAIN
            | alert("strategy_not_started", strategy_name, text=f"It does not run: it is {state} ({reason})."),
        )
        return False

    def pause_at_start(self, strategy_name: str, reason: str) -> bool:
        """Pause a strategy that would otherwise become active at this start. Returns whether it would have.

        The normal shutdown before has paused it too, but only until this
        start. A strategy that the operator or a fault stopped stays as it is.
        """
        conn = self._check_conn()
        row = conn.execute(
            "SELECT current_state, transition_reason FROM strategy_state WHERE strategy_name = ?", (strategy_name,)
        ).fetchone()
        if row is None:
            return False
        state, old_reason = str(row[0]), row[1]
        if state == "active":  # left by a crash
            self.transition_state(strategy_name, "paused", reason=reason)
            return True
        if state != "paused" or old_reason != SHUTDOWN_PAUSE_REASON:
            return False
        now = datetime.now(UTC).isoformat()
        conn.execute(
            "UPDATE strategy_state SET transition_reason = ?, last_transition_at = ? WHERE strategy_name = ?",
            (reason, now, strategy_name),
        )
        conn.commit()
        self._write_audit_transition(strategy_name, state, state, reason, now)
        return True

    def resume_strategy(self, strategy_name: str, *, cause_solved: bool = False) -> bool:
        """Let a strategy that is paused or was stopped after errors be active again, on the operator's order.

        Returns ``False`` if it is neither. From the third stop after errors
        on, raises ``StateTransitionError`` unless the operator says that the
        cause is solved.
        """
        conn = self._check_conn()
        resumed = _resume(conn, strategy_name, cause_solved=cause_solved)
        conn.commit()
        if resumed is None:
            return False
        state, _reason, now = resumed
        self._write_audit_transition(strategy_name, state, "active", _RESUME_REASON, now)
        return True

    def strategy_records(self) -> dict[str, StrategyRecord]:
        """State, reason and time of the last change of every strategy that ever started."""
        rows = self._check_conn().execute(
            "SELECT strategy_name, current_state, transition_reason, last_transition_at, isolation_count "
            "FROM strategy_state"
        )
        return {
            name: StrategyRecord(state, reason, datetime.fromisoformat(since), stopped)
            for name, state, reason, since, stopped in rows
        }

    def load_terms(self, strategy_name: str) -> dict[str, Any] | None:
        """The weight and limits with which the strategy last started, or ``None`` if it never has."""
        row = (
            self._check_conn()
            .execute("SELECT terms FROM strategy_terms WHERE strategy_name = ?", (strategy_name,))
            .fetchone()
        )
        return dict(json.loads(row[0])) if row is not None else None

    def save_terms(self, strategy_name: str, terms: Mapping[str, Any]) -> None:
        """Remember the weight and limits of this start."""
        conn = self._check_conn()
        conn.execute(
            "INSERT INTO strategy_terms (strategy_name, terms, since) VALUES (?, ?, ?) "
            "ON CONFLICT (strategy_name) DO UPDATE SET terms = excluded.terms, since = excluded.since",
            (strategy_name, json.dumps(dict(terms), sort_keys=True), datetime.now(UTC).isoformat()),
        )
        conn.commit()

    def record_run(self, strategy_name: str, day: date) -> None:
        """Remember that a strategy's scheduled run of *day* is done."""
        conn = self._check_conn()
        conn.execute(
            "UPDATE strategy_state SET last_run_date = ? WHERE strategy_name = ?", (day.isoformat(), strategy_name)
        )
        conn.commit()

    def last_run(self, strategy_name: str) -> date | None:
        """The day of a strategy's newest scheduled run."""
        row = (
            self._check_conn()
            .execute("SELECT last_run_date FROM strategy_state WHERE strategy_name = ?", (strategy_name,))
            .fetchone()
        )
        return date.fromisoformat(row[0]) if row is not None and row[0] else None

    def transition_state(self, strategy_name: str, to_state: str, *, reason: str = "") -> None:
        """Transition a strategy to a new lifecycle state.

        Validates the ``(current_state, to_state)`` pair against the
        ``VALID_TRANSITIONS`` table.  Invalid transitions raise
        ``StateTransitionError``.  Missing strategies raise ``KeyError``.

        If ``to_state == "isolated"``, the ``isolation_count`` is
        incremented.  If ``isolation_count >= 3`` after increment,
        an automatic ``isolated → disabled`` transition follows with
        reason ``"max_isolation_count_reached"``.

        If ``to_state == "active"`` and ``activated_at`` is ``NULL``,
        it is set to the current UTC timestamp (first activation only).

        After committing to ``live_state.sqlite``, a best-effort audit
        record is written to ``audit.sqlite`` via a connection-per-write
        pattern.  Audit failures are logged at WARNING but never roll
        back the primary transition.

        Raises
        ------
        KeyError
            If ``strategy_name`` is not registered.
        StateTransitionError
            If the transition is not in the allowed transitions table.
        """
        conn = self._check_conn()

        # Read current state
        row = conn.execute(
            "SELECT current_state, isolation_count FROM strategy_state WHERE strategy_name = ?",
            (strategy_name,),
        ).fetchone()
        if row is None:
            msg = f"Strategy '{strategy_name}' is not registered"
            raise KeyError(msg)

        current_state: str = row[0]
        isolation_count: int = row[1]

        # Validate transition
        allowed = VALID_TRANSITIONS.get(current_state, set())
        if to_state not in allowed:
            msg = f"Invalid transition for '{strategy_name}': '{current_state}' → '{to_state}' is not allowed"
            logger.error(msg, extra=_STRATEGY_DOMAIN)
            raise StateTransitionError(msg)

        # Compute new isolation_count
        if to_state == "isolated":
            isolation_count += 1

        # Compute activated_at — only set on first activation
        set_activated_at = False
        if to_state == "active":
            at_row = conn.execute(
                "SELECT activated_at FROM strategy_state WHERE strategy_name = ?",
                (strategy_name,),
            ).fetchone()
            if at_row is not None and at_row[0] is None:
                set_activated_at = True

        now_iso = datetime.now(UTC).isoformat()

        # Update the primary state DB
        if set_activated_at:
            conn.execute(
                "UPDATE strategy_state SET current_state = ?, previous_state = ?, "
                "transition_reason = ?, last_transition_at = ?, isolation_count = ?, "
                "activated_at = ? WHERE strategy_name = ?",
                (to_state, current_state, reason, now_iso, isolation_count, now_iso, strategy_name),
            )
        else:
            conn.execute(
                "UPDATE strategy_state SET current_state = ?, previous_state = ?, "
                "transition_reason = ?, last_transition_at = ?, isolation_count = ? "
                "WHERE strategy_name = ?",
                (to_state, current_state, reason, now_iso, isolation_count, strategy_name),
            )
        conn.commit()

        # Best-effort audit write
        self._write_audit_transition(strategy_name, current_state, to_state, reason, now_iso)

        # Auto-disable at max isolations
        if to_state == "isolated" and isolation_count >= _MAX_ISOLATION_COUNT:
            self.transition_state(strategy_name, "disabled", reason="max_isolation_count_reached")

    def _write_audit_transition(
        self,
        strategy_name: str,
        from_state: str,
        to_state: str,
        reason: str,
        timestamp: str,
    ) -> None:
        """Best-effort insert into audit.sqlite strategy_transitions table.

        Uses connection-per-write pattern matching ``ExecutionManager._get_audit_conn()``.
        Wrapped in bare ``try/except Exception`` per the steering friction log entry
        2026-09-09 — audit writes are non-critical secondary operations that must not
        prevent the primary ``live_state.sqlite`` transition from proceeding.
        """
        if not self._audit_enabled or self._audit_db_path is None:
            return
        try:  # Bare except Exception — see steering_friction_log.md 2026-09-09 entry
            audit_conn = sqlite3.connect(str(self._audit_db_path))
            try:
                audit_conn.execute(
                    "INSERT INTO strategy_transitions "
                    "(strategy_name, from_state, to_state, reason, timestamp) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (strategy_name, from_state, to_state, reason, timestamp),
                )
                audit_conn.commit()
            finally:
                audit_conn.close()
        except Exception:  # Bare except — see steering_friction_log.md 2026-09-09 entry
            logger.warning(
                "Failed to write audit transition for %s: %s → %s",
                strategy_name,
                from_state,
                to_state,
                extra=_STRATEGY_DOMAIN,
            )

    # ── Drift evaluation persistence (Layer 3, Feature 5.3) ──────────

    def write_drift_evaluation(  # noqa: PLR0913 — keyword-only params mirror DDL columns
        self,
        *,
        strategy_name: str,
        evaluation_timestamp: str,
        evaluation_type: str,
        window_type: str,
        metrics_json: str,
        baseline_json: str,
        sigma_json: str,
        escalation_tier: str,
        worst_metric: str,
        worst_sigma: float,
        slippage_mean: float | None,
        slippage_median: float | None,
        slippage_p95: float | None,
        slippage_max: float | None,
        slippage_count: int,
        regime_context: str | None,
    ) -> None:
        """INSERT a drift evaluation record into ``drift_evaluations`` in audit.sqlite.

        Best-effort — logs WARNING on ``sqlite3.Error``, does NOT raise.
        Uses connection-per-write pattern (same as ``_write_audit_transition``).
        """
        if not self._audit_enabled or self._audit_db_path is None:
            return
        try:
            audit_conn = sqlite3.connect(str(self._audit_db_path))
            try:
                audit_conn.execute(
                    "INSERT INTO drift_evaluations "
                    "(strategy_name, evaluation_timestamp, evaluation_type, window_type, "
                    "metrics_json, baseline_json, sigma_json, escalation_tier, "
                    "worst_metric, worst_sigma, slippage_mean, slippage_median, "
                    "slippage_p95, slippage_max, slippage_count, regime_context) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        strategy_name,
                        evaluation_timestamp,
                        evaluation_type,
                        window_type,
                        metrics_json,
                        baseline_json,
                        sigma_json,
                        escalation_tier,
                        worst_metric,
                        worst_sigma,
                        slippage_mean,
                        slippage_median,
                        slippage_p95,
                        slippage_max,
                        slippage_count,
                        regime_context,
                    ),
                )
                audit_conn.commit()
            finally:
                audit_conn.close()
        except (sqlite3.Error, OSError) as exc:
            logger.warning(
                "Failed to write drift evaluation for %s: %s",
                strategy_name,
                exc,
                extra=_STRATEGY_DOMAIN,
            )

    def get_drift_evaluations(
        self,
        strategy_name: str,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, object]]:
        """SELECT drift evaluation records ordered by ``evaluation_timestamp DESC``.

        Returns a list of dicts (one per row).  Returns an empty list on
        error or if audit is disabled.
        """
        if not self._audit_enabled or self._audit_db_path is None:
            return []
        try:
            audit_conn = sqlite3.connect(str(self._audit_db_path))
            audit_conn.row_factory = sqlite3.Row
            try:
                cursor = audit_conn.execute(
                    "SELECT * FROM drift_evaluations "
                    "WHERE strategy_name = ? "
                    "ORDER BY evaluation_timestamp DESC "
                    "LIMIT ? OFFSET ?",
                    (strategy_name, limit, offset),
                )
                return [dict(row) for row in cursor.fetchall()]
            finally:
                audit_conn.close()
        except (sqlite3.Error, OSError) as exc:
            logger.warning(
                "Failed to read drift evaluations for %s: %s",
                strategy_name,
                exc,
                extra=_STRATEGY_DOMAIN,
            )
            return []

    def get_last_evaluation_at(self, strategy_name: str) -> str | None:
        """Return ``MAX(evaluation_timestamp)`` from ``drift_evaluations``.

        Returns ``None`` if no rows exist for the strategy or on error.
        """
        if not self._audit_enabled or self._audit_db_path is None:
            return None
        try:
            audit_conn = sqlite3.connect(str(self._audit_db_path))
            try:
                row = audit_conn.execute(
                    "SELECT MAX(evaluation_timestamp) FROM drift_evaluations WHERE strategy_name = ?",
                    (strategy_name,),
                ).fetchone()
                if row is None or row[0] is None:
                    return None
                return str(row[0])
            finally:
                audit_conn.close()
        except (sqlite3.Error, OSError) as exc:
            logger.warning(
                "Failed to read last evaluation timestamp for %s: %s",
                strategy_name,
                exc,
                extra=_STRATEGY_DOMAIN,
            )
            return None

    def get_strategy_trades(
        self,
        strategy_name: str,
        since: str | None = None,
        until: str | None = None,
    ) -> list[tuple[str, str, float, float]]:
        """Query ``strategy_trades`` from ``live_state.sqlite``.

        Returns ``list[(trade_time_iso, symbol, fill_price, realized_pnl_delta)]``
        ordered by ``trade_time ASC``.  Filters by ``strategy_name`` and
        optional ``trade_time`` range ``[since, until]``.

        Returns an empty list on error.
        """
        conn = self._check_conn()
        try:
            query = (
                "SELECT trade_time, symbol, fill_price, realized_pnl_delta FROM strategy_trades WHERE strategy_name = ?"
            )
            params: list[str] = [strategy_name]
            if since is not None:
                query += " AND trade_time >= ?"
                params.append(since)
            if until is not None:
                query += " AND trade_time <= ?"
                params.append(until)
            query += " ORDER BY trade_time ASC"
            rows = conn.execute(query, params).fetchall()
            return [(str(r[0]), str(r[1]), float(r[2]), float(r[3])) for r in rows]
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to read strategy trades for %s: %s",
                strategy_name,
                exc,
                extra=_STRATEGY_DOMAIN,
            )
            return []

    def get_state(self, strategy_name: str) -> str:
        """Return the current lifecycle state for a strategy.

        Raises ``KeyError`` if the strategy is not registered.
        """
        conn = self._check_conn()
        row = conn.execute(
            "SELECT current_state FROM strategy_state WHERE strategy_name = ?",
            (strategy_name,),
        ).fetchone()
        if row is None:
            msg = f"Strategy '{strategy_name}' is not registered"
            raise KeyError(msg)
        return row[0]

    def get_all_states(self) -> dict[str, str]:
        """Return a dict mapping strategy_name → current_state for all registered strategies."""
        conn = self._check_conn()
        rows = conn.execute("SELECT strategy_name, current_state FROM strategy_state").fetchall()
        return dict(rows)

    def get_activated_at(self, strategy_name: str) -> str | None:
        """Return the ``activated_at`` timestamp for a strategy.

        Returns ``None`` if the strategy has never been activated or is
        not registered.  The timestamp is an ISO 8601 UTC string set on
        first ``active`` transition.
        """
        conn = self._check_conn()
        row = conn.execute(
            "SELECT activated_at FROM strategy_state WHERE strategy_name = ?",
            (strategy_name,),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        return str(row[0])

    def update_dispatch_mode(self, strategy_name: str, dispatch_mode: str) -> None:
        """Persist the dispatch mode for a registered strategy.

        Updates the ``dispatch_mode`` column in ``strategy_state``.
        A row for *strategy_name* MUST already exist (via ``register_strategy``).
        """
        conn = self._check_conn()
        conn.execute(
            "UPDATE strategy_state SET dispatch_mode = ? WHERE strategy_name = ?",
            (dispatch_mode, strategy_name),
        )
        conn.commit()
        logger.info(
            "Strategy '%s' dispatch mode set to '%s'",
            strategy_name,
            dispatch_mode,
            extra=_DOMAIN,
        )

    # ── Risk events (Layer 6) ────────────────────────────────────────

    _VALID_EVENT_TYPES: frozenset[str] = frozenset(
        {
            "daily_circuit_breaker_activation",
            "drift_escalation",
            "dry_run_would_trigger",
            "execution_correction",
            "graceful_pause",
            "graceful_shutdown",
            "ibkr_rejection",
            "kill_switch_activation",
            "portfolio_risk_rejection",
            "portfolio_risk_truncation",
            "position_difference",
            "risk_gate_rejection",
        }
    )
    """Allowed ``event_type`` values for ``write_risk_event()``."""

    _CRITICAL_IBKR_CODES: frozenset[int] = frozenset({201, 203})
    """IBKR error codes that map to ``"CRITICAL"`` severity."""

    _MAX_REASON_LENGTH: int = 500
    """Maximum character length for ``reason`` field truncation."""

    def write_risk_event(
        self,
        *,
        strategy_name: str,
        symbol: str,
        event_type: str,
        reason: str,
        error_code: int | None = None,
        gate_number: int | None = None,
        severity: str | None = None,
    ) -> None:
        """Write a rejection or escalation event to the ``risk_events`` table.

        Validates ``event_type`` against the allowed set:
        ``"risk_gate_rejection"``, ``"ibkr_rejection"``, ``"drift_escalation"``.

        Severity derivation:
        - When ``severity`` is explicitly provided (not ``None``), it is
          used directly — this is the path for drift escalation events
          where the caller knows the tier-to-severity mapping.
        - When ``severity`` is ``None`` (default, backward-compatible),
          severity is auto-derived from IBKR error codes: codes 201 and
          203 map to ``"CRITICAL"``, all others to ``"WARNING"``.

        On ``sqlite3.Error``, logs WARNING and does NOT raise — the
        order rejection flow must continue regardless.  On ``ValueError``
        (bad ``event_type``), raises to caller.

        The ``risk_events`` table is append-only.  No public method
        deletes or modifies existing rows.

        Parameters
        ----------
        severity : str | None
            When provided, overrides auto-derived severity.  When ``None``,
            retains existing IBKR error code derivation.

        Raises
        ------
        ValueError
            If ``event_type`` is not in the allowed set.
        """
        if event_type not in self._VALID_EVENT_TYPES:
            msg = f"Invalid event_type '{event_type}'. Must be one of: {sorted(self._VALID_EVENT_TYPES)}"
            raise ValueError(msg)

        # Derive severity: explicit override takes precedence
        resolved_severity: str
        if severity is not None:
            resolved_severity = severity
        elif error_code is not None and error_code in self._CRITICAL_IBKR_CODES:
            resolved_severity = "CRITICAL"
        else:
            resolved_severity = "WARNING"

        # Truncate reason
        truncated_reason = reason[: self._MAX_REASON_LENGTH]

        conn = self._check_conn()
        try:
            conn.execute(
                "INSERT INTO risk_events "
                "(timestamp, strategy_name, symbol, event_type, gate_number, "
                "error_code, reason, severity) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    datetime.now(UTC).isoformat(),
                    strategy_name,
                    symbol,
                    event_type,
                    gate_number,
                    error_code,
                    truncated_reason,
                    resolved_severity,
                ),
            )
            conn.commit()
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to write risk event for %s/%s: %s",
                strategy_name,
                symbol,
                exc,
                extra=_DOMAIN,
            )

    def write_shutdown_snapshot(
        self,
        snapshot_data: dict[str, object],
        mode: str,
        trigger_source: str,
    ) -> None:
        """Persist shutdown snapshot to ``audit.sqlite`` and ``logs/incidents/``.

        Performs two independent writes.  Failure of one does NOT prevent
        the other from being attempted (Req 5.5, Property 12: Snapshot
        Write Independence).

        Write 1 — ``audit.sqlite → shutdown_snapshots`` table:
          Opens a NEW connection (audit DB is separate from live_state DB),
          inserts a single row with the JSON blob, and commits synchronously.

        Write 2 — ``logs/incidents/`` → standalone JSON file:
          Delegates to ``_write_incident(event_type="shutdown_snapshot", ...)``.

        Parameters
        ----------
        snapshot_data : dict[str, object]
            The complete state snapshot dict.  ``Decimal`` values should
            already be converted to ``str`` by the caller.
        mode : str
            ``"pause"`` or ``"full"``.
        trigger_source : str
            ``"signal"``, ``"programmatic"``, or ``"dashboard"``.
        """
        # ── Write 1: audit.sqlite ────────────────────────────────────
        if self._audit_enabled and self._audit_db_path is not None:
            audit_conn: sqlite3.Connection | None = None
            try:
                audit_conn = sqlite3.connect(str(self._audit_db_path))
                audit_conn.execute("PRAGMA journal_mode=WAL")
                audit_conn.execute("PRAGMA synchronous=NORMAL")
                audit_conn.execute(
                    "INSERT INTO shutdown_snapshots "
                    "(snapshot_json, shutdown_mode, trigger_source, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        json.dumps(snapshot_data, default=str),
                        mode,
                        trigger_source,
                        datetime.now(UTC).isoformat(),
                    ),
                )
                audit_conn.commit()
            except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
                logger.error(
                    "Failed to write shutdown snapshot to audit.sqlite: %s",
                    exc,
                    extra=_DOMAIN,
                )
            finally:
                if audit_conn is not None:
                    audit_conn.close()

        # ── Write 2: logs/incidents/ ─────────────────────────────────
        try:
            self._write_incident(
                event_type="shutdown_snapshot",
                details=snapshot_data,
            )
        except (OSError, TypeError, ValueError) as exc:
            logger.warning(
                "Failed to write shutdown snapshot to incidents/: %s",
                exc,
                extra=_DOMAIN,
            )

    # ── Position & trade persistence (Layer 3) ─────────────────────────

    def persist_position(self, position: VirtualPosition) -> None:
        """Write a position snapshot to ``strategy_positions``.

        Uses ``INSERT OR REPLACE`` keyed on the ``UNIQUE(strategy_name,
        symbol)`` constraint.  Converts ``Decimal`` fields to ``float``
        at the write boundary for SQLite ``REAL`` storage.

        Synchronous — called from the asyncio thread.  Single-statement
        commit.
        """
        conn = self._check_conn()
        _write_position(conn, position)
        conn.commit()

    def persist_trade(  # noqa: PLR0913 — keyword-only params with defaults mirror fill event fields
        self,
        *,
        strategy_name: str,
        symbol: str,
        trade_time: datetime,
        side: str,
        quantity: Decimal,
        fill_price: Decimal,
        perm_id: int,
        commission: Decimal = Decimal("0"),
        realized_pnl_delta: Decimal = Decimal("0"),
    ) -> None:
        """Append a trade record to ``strategy_trades``.

        ``quantity`` is unsigned absolute value (sign captured by the
        ``side`` column: ``"BUY"`` or ``"SELL"``).

        Converts ``Decimal`` fields to ``float`` at the write boundary.
        Synchronous — single-statement commit.
        """
        conn = self._check_conn()
        conn.execute(
            "INSERT INTO strategy_trades "
            "(strategy_name, symbol, trade_time, side, quantity, fill_price, "
            "perm_id, commission, realized_pnl_delta) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                strategy_name,
                symbol,
                trade_time.isoformat(),
                side,
                float(abs(quantity)),
                float(fill_price),
                perm_id,
                float(commission),
                float(realized_pnl_delta),
            ),
        )
        conn.commit()

    def persist_outside_trades(self, trades: Iterable[OutsideTrade], exec_ids: Iterable[str]) -> None:
        """Store changes that no order of Atlas made, with the executions that are booked by them. All or nothing.

        Raises ``sqlite3.Error``, unlike ``persist_fill()``: nothing has happened at IBKR
        just now, so the next check can book it.
        """
        now = datetime.now(UTC).isoformat()
        with self._check_conn() as conn:
            for trade in trades:
                _write_position(conn, trade.position)
                _insert_trade(
                    conn,
                    trade.position,
                    trade_time=trade.when,
                    side="BUY" if trade.quantity > 0 else "SELL",
                    quantity=trade.quantity,
                    price=trade.price,
                    perm_id=0,
                    commission=Decimal(0),
                    realized_pnl_delta=trade.realized_pnl_delta,
                    exec_id=None,
                    exit_reason=trade.exit_reason,
                    release_id=None,
                    in_views=trade.in_views,
                    price_unknown=not trade.price_known,
                )
            conn.executemany(
                "INSERT OR IGNORE INTO outside_executions (exec_id, booked_at) VALUES (?, ?)",
                [(exec_id, now) for exec_id in exec_ids],
            )

    def is_outside_execution_known(self, exec_id: str) -> bool:
        """Whether an execution that no order of Atlas made is booked already."""
        row = self._check_conn().execute("SELECT 1 FROM outside_executions WHERE exec_id = ?", (exec_id,)).fetchone()
        return row is not None

    def has_execution(self, exec_id: str) -> bool:
        """Whether this broker execution is already in ``strategy_trades``."""
        row = self._check_conn().execute("SELECT 1 FROM strategy_trades WHERE exec_id = ?", (exec_id,)).fetchone()
        return row is not None

    def executed_quantity(self, perm_id: int) -> float:
        """Shares recorded in ``strategy_trades`` for one order."""
        row = (
            self._check_conn()
            .execute("SELECT COALESCE(SUM(quantity), 0) FROM strategy_trades WHERE perm_id = ?", (perm_id,))
            .fetchone()
        )
        return float(row[0])

    def has_other_version_of_execution(self, exec_id: str) -> bool:
        """Whether a different version of this execution is already recorded.

        IBKR sends a corrected execution with the same ID apart from the
        digits after the last full stop.
        """
        stem = exec_id.rpartition(".")[0]
        if not stem:
            return False
        row = (
            self._check_conn()
            .execute(
                "SELECT 1 FROM strategy_trades WHERE exec_id != ? AND substr(exec_id, 1, ?) = ? "
                "AND instr(substr(exec_id, ?), '.') = 0",
                (exec_id, len(stem) + 1, f"{stem}.", len(stem) + 2),
            )
            .fetchone()
        )
        return row is not None

    def persist_commission(
        self, exec_id: str, commission: Decimal, currency: str, in_views: Mapping[str, Decimal]
    ) -> bool:
        """Store the commission of a recorded execution. ``False`` if it is not recorded.

        The exchange rates of the fill count. TWS reports the executions of the
        day again after a restart, and *in_views* is at the rate of now. It is
        used only for a trade that has no rates.
        """
        conn = self._check_conn()
        row = conn.execute("SELECT gbp_rate, usd_rate FROM strategy_trades WHERE exec_id = ?", (exec_id,)).fetchone()
        if row is not None and None not in row and currency in VIEW_CURRENCIES:
            of_fill = dict(zip(VIEW_CURRENCIES, map(to_execution_decimal, row), strict=True))
            in_views = {view: commission * of_fill[view] / of_fill[currency] for view in VIEW_CURRENCIES}
        cursor = conn.execute(
            "UPDATE strategy_trades SET commission = ?, commission_currency = ?, commission_gbp = ?, "
            "commission_usd = ? WHERE exec_id = ?",
            (float(commission), currency, *(float(in_views[view]) for view in VIEW_CURRENCIES), exec_id),
        )
        conn.commit()
        return cursor.rowcount > 0

    def get_commissions(self, view: str) -> dict[str, Decimal]:
        """All commissions paid since the start in a view currency, per strategy."""
        rows = self._check_conn().execute(
            "SELECT strategy_name, COALESCE(SUM(commission_gbp), 0), COALESCE(SUM(commission_usd), 0) "
            "FROM strategy_trades GROUP BY strategy_name"
        )
        column = VIEW_CURRENCIES.index(view)
        return {name: to_execution_decimal(totals[column]) for name, *totals in rows}

    def persist_fill(  # noqa: PLR0913 — one row in each of two tables
        self,
        position: VirtualPosition,
        *,
        trade_time: datetime,
        side: str,
        fill_qty: Decimal,
        fill_price: Decimal,
        perm_id: int,
        commission: Decimal = Decimal("0"),
        realized_pnl_delta: Decimal = Decimal("0"),
        exec_id: str | None = None,
        exit_reason: str | None = None,
        release_id: str | None = None,
        in_views: FillInViews | None = None,
    ) -> None:
        """Atomically persist a position update and trade record.

        Wraps ``persist_position()`` + ``persist_trade()`` in a single
        ``BEGIN``/``COMMIT`` transaction.  On ``sqlite3.Error``, the
        transaction is rolled back; the error is logged at CRITICAL but
        NOT re-raised — the in-memory ledger remains authoritative when
        SQLite fails.

        Non-SQLite exceptions (e.g. ``TypeError``) propagate normally.

        Without *in_views* the rates and results in the view currencies stay
        empty, and ``rate_history.py`` fills them in at the next start.

        After successful commit, triggers ``create_backup()`` (no-op
        placeholder until Layer 8).
        """
        conn = self._check_conn()
        try:
            conn.execute("BEGIN")
            _write_position(conn, position)
            _insert_trade(
                conn,
                position,
                trade_time=trade_time,
                side=side,
                quantity=fill_qty,
                price=fill_price,
                perm_id=perm_id,
                commission=commission,
                realized_pnl_delta=realized_pnl_delta,
                exec_id=exec_id,
                exit_reason=exit_reason,
                release_id=release_id,
                in_views=in_views,
            )
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            logger.critical(
                "persist_fill failed for strategy=%s symbol=%s perm_id=%s: %s — in-memory ledger remains authoritative",
                position.strategy_name,
                position.symbol,
                perm_id,
                exc,
                extra=_DOMAIN
                | alert(
                    "records_failed", position.strategy_name, text=f"A fill in {position.symbol} was not saved: {exc}"
                ),
            )
            return

        self.create_backup()

    def get_connection(self) -> sqlite3.Connection:
        """Return the active database connection."""
        return self._check_conn()

    # ── Incident journal ─────────────────────────────────────────────────

    def write_incident(
        self,
        *,
        event_type: str,
        details: dict[str, object],
    ) -> None:
        """Write a standalone incident JSON file to ``logs/incidents/``.

        Public wrapper around ``_write_incident()`` for cross-module
        callers (e.g. ``ShutdownManager``).  Same semantics: best-effort,
        never raises.
        """
        self._write_incident(event_type=event_type, details=details)

    def _write_incident(
        self,
        *,
        event_type: str,
        details: dict[str, object],
    ) -> None:
        """Write a standalone incident JSON file to ``logs/incidents/``.

        Per LG-08, incident files are never rotated or deleted
        automatically.  This is a permanent forensic record.

        Failures during incident writing are logged but never raised —
        the incident journal is best-effort and must not prevent the
        primary operation from completing (or the process from exiting).
        """
        try:
            incidents_dir = Path(self._config.storage.log_dir) / "incidents"
            incidents_dir.mkdir(parents=True, exist_ok=True)

            timestamp = datetime.now(UTC).isoformat()
            filename = f"{timestamp.replace(':', '-')}_{event_type}.json"
            incident_path = incidents_dir / filename

            incident = {
                "timestamp": timestamp,
                "event_type": event_type,
                "db_path": str(self._state_db_path),
                "trading_mode": self._trading_mode,
                **details,
            }
            incident_path.write_text(json.dumps(incident, indent=2), encoding="utf-8")
            logger.info("Incident journal written: %s", incident_path, extra=_DOMAIN)
        except (OSError, TypeError, ValueError) as exc:
            logger.warning(
                "Failed to write incident journal for %s: %s",
                event_type,
                exc,
                extra=_DOMAIN,
            )

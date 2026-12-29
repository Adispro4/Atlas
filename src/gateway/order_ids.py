"""Centralized order ID allocator with SQLite persistence and TWS seeding.

Thread-safe monotonically increasing counter. Sole source of order IDs.
Persists to SQLite after every allocation for crash recovery.

Dependency constraints (architecture.md §4):
  - src/gateway/ MUST NOT import from src/backtest/ or src/execution/.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path  # noqa: TC003 — used at runtime: .parent.mkdir(), str() conversion

from src.core.const import FIRST_LIVE_REQUEST_ID


__all__: list[str] = ["OrderIdDispenser"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}


class OrderIdDispenser:
    """Thread-safe, monotonically increasing order ID allocator.

    A single instance MUST be shared across all modules that submit
    orders to TWS. IDs are never reused within or across process
    lifetimes.

    # threading.Lock acceptable here: protects atomic counter,
    # not application state (see tech.md §2 exception)

    Parameters
    ----------
    db_path
        Path to the SQLite database for persistence (e.g.,
        ``Path("./data/live_state.sqlite")``). Supports dual-process
        isolation (live vs paper) per architecture.md §1.
    start_id
        Initial seed value. Must be >= 1.

    Raises
    ------
    ValueError
        If ``start_id < 1``.
    """

    # Table name is a class constant, not user input. f-string interpolation
    # for identifiers is safe here. Value parameters use ? placeholders (Req 3 AC-9).
    _TABLE_NAME: str = "order_id_state"

    def __init__(self, db_path: Path, start_id: int = 1) -> None:
        if start_id < 1:
            msg = f"start_id must be >= 1, got {start_id}"
            raise ValueError(msg)

        self._db_path = db_path
        self._lock = threading.Lock()
        self._next_id: int = start_id
        self._has_allocated: bool = False
        self._seeded: bool = False

        # Ensure parent directory exists
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

        # Initialize DB and load persisted state
        self._init_db()
        self._load_persisted_state()

    def _init_db(self) -> None:
        """Create persistence table if it does not exist.

        Configures WAL journal mode + synchronous=NORMAL (SR-06).
        """
        conn = sqlite3.connect(str(self._db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                # _TABLE_NAME is a class constant, not user input — safe to interpolate.
                f"CREATE TABLE IF NOT EXISTS {self._TABLE_NAME} ("
                "    id INTEGER PRIMARY KEY CHECK (id = 1),"
                "    last_allocated_id INTEGER NOT NULL,"
                "    updated_at TEXT NOT NULL"
                ")"
            )
            conn.commit()
        finally:
            conn.close()

    def _load_persisted_state(self) -> None:
        """Load last persisted ID from SQLite on startup.

        If the table is empty (first-ever run), relies on the
        constructor's start_id.  If the persisted data is corrupt
        (non-integer, negative, etc.), logs a WARNING and falls back
        to start_id — the TWS seed will correct the counter on
        connection.
        """
        conn = None
        try:
            conn = sqlite3.connect(str(self._db_path))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            cursor = conn.execute(
                # _TABLE_NAME is a class constant, not user input — safe to interpolate.
                # Value parameters use ? placeholders per Req 3 AC-9.
                f"SELECT last_allocated_id FROM {self._TABLE_NAME} WHERE id = ?",  # noqa: S608
                (1,),
            )
            row = cursor.fetchone()
            if row is not None:
                persisted_id = row[0]
                if not isinstance(persisted_id, int) or persisted_id < 0:
                    logger.warning(
                        "Corrupt persisted order ID value: %r — falling back to start_id=%d",
                        persisted_id,
                        self._next_id,
                        extra=_DOMAIN,
                    )
                else:
                    with self._lock:
                        # max(persisted + 1, current start_id)
                        self._next_id = max(persisted_id + 1, self._next_id)
                        self._has_allocated = True
                    logger.info(
                        "Loaded persisted order ID: last_allocated=%d, next_id=%d",
                        persisted_id,
                        self._next_id,
                        extra=_DOMAIN,
                    )
            else:
                logger.info(
                    "No persisted order ID found (first run), start_id=%d",
                    self._next_id,
                    extra=_DOMAIN,
                )
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            logger.warning(
                "Failed to load persisted order ID state: %s — falling back to start_id=%d",
                exc,
                self._next_id,
                extra=_DOMAIN,
            )
        finally:
            if conn is not None:
                conn.close()

    def seed(self, next_valid_id: int) -> None:
        """Apply TWS nextValidId seed.

        Sets internal counter to ``max(current_next_id, next_valid_id)``.
        Safe to call multiple times (e.g., after reconnection).

        Parameters
        ----------
        next_valid_id
            Value from TWS ``nextValidId()`` callback. Must be >= 1.

        Raises
        ------
        ValueError
            If ``next_valid_id`` is not a positive integer.
        """
        if not isinstance(next_valid_id, int) or next_valid_id < 1:
            msg = f"next_valid_id must be a positive integer, got {next_valid_id!r}"
            raise ValueError(msg)

        with self._lock:
            previous = self._next_id
            self._next_id = max(self._next_id, next_valid_id)
            self._seeded = True

        if self._next_id > previous:
            logger.info(
                "TWS seed advanced counter: %d -> %d (nextValidId=%d)",
                previous,
                self._next_id,
                next_valid_id,
                extra=_DOMAIN,
            )
        elif next_valid_id < previous:
            logger.warning(
                "TWS nextValidId %d is lower than current counter %d — using persisted value",
                next_valid_id,
                previous,
                extra=_DOMAIN,
            )

    def allocate(self, count: int = 1) -> tuple[int, ...]:
        """Allocate ``count`` consecutive order IDs atomically.

        The lock is held only for the counter increment (~microseconds).
        SQLite persistence happens after lock release but before
        returning to the caller. Self-healing seed covers
        crash-between-lock-and-persist on restart.

        Parameters
        ----------
        count
            Number of consecutive IDs to allocate. Must be >= 1.
            Use ``count=3`` for bracket orders (parent + TP + SL).

        Returns
        -------
        tuple[int, ...]
            Tuple of ``count`` consecutive ascending integers.
            E.g., ``allocate(3)`` might return ``(100, 101, 102)``.

        Raises
        ------
        ValueError
            If ``count < 1``, or if the IDs would reach the request ID range.
        """
        if count < 1:
            msg = f"count must be >= 1, got {count}"
            raise ValueError(msg)

        with self._lock:
            start = self._next_id
            if start + count > FIRST_LIVE_REQUEST_ID:
                msg = (
                    f"Order ID {start + count - 1} would reach the request ID range, which starts at "
                    f"{FIRST_LIVE_REQUEST_ID}. Reset the order IDs in TWS (Global Configuration, API, Settings)."
                )
                raise ValueError(msg)
            self._next_id += count
            value_to_persist = self._next_id - 1
            self._has_allocated = True

        # Persist OUTSIDE the lock — ibapi thread can seed() while we write
        self._persist(value_to_persist)

        return tuple(range(start, start + count))

    def _persist(self, last_allocated_id: int) -> None:
        """Write last allocated ID to SQLite.

        Uses INSERT OR REPLACE on a single-row table (id=1 constraint).
        On failure, logs ERROR and continues — in-memory counter
        remains authoritative.
        """
        try:
            conn = sqlite3.connect(str(self._db_path))
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute(
                    # _TABLE_NAME is a class constant, not user input — safe to interpolate.
                    # Value parameters use ? placeholders per Req 3 AC-9.
                    f"INSERT OR REPLACE INTO {self._TABLE_NAME} "  # noqa: S608
                    "(id, last_allocated_id, updated_at) VALUES (?, ?, ?)",
                    (1, last_allocated_id, datetime.now(tz=UTC).isoformat()),
                )
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            logger.error(
                "Failed to persist order ID %d: %s",
                last_allocated_id,
                exc,
                extra=_DOMAIN,
            )

    @property
    def last_allocated_id(self) -> int | None:
        """Return the highest allocated ID, or None if no allocation yet.

        Returns None only when no allocate() call has been made in this
        process lifetime AND no persisted state was loaded. After loading
        persisted state or any allocate() call, returns the highest ID.
        Thread-safe read.
        """
        with self._lock:
            if not self._has_allocated:
                return None
            return self._next_id - 1

    @property
    def next_id(self) -> int:
        """Return the next ID that will be allocated (for diagnostics)."""
        with self._lock:
            return self._next_id

    @property
    def is_seeded(self) -> bool:
        """Whether ``seed()`` has been called at least once.

        Returns ``False`` until the first ``seed()`` call completes,
        then ``True`` permanently.  The flag is monotonic — once set,
        it never reverts.

        Used by ``BootReconciler`` to verify that the TWS
        ``nextValidId()`` handshake completed before reconciliation
        allocates any order IDs.
        """
        with self._lock:
            return self._seeded

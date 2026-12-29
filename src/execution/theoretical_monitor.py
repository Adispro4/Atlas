"""Theoretical performance monitor — system-wide execution quality observer.

Records every signal/rebalance cycle and measures execution quality by
comparing submitted target orders against actual broker fills.

Non-blocking: all ``sqlite3`` errors are caught and logged at WARNING
with domain ``[ORDER.MGMT]``, never propagated to callers.  The monitor
is observational — it must never block or interfere with the order path.

**Live path**: accepts a ``StatePersistence`` instance (C-28
consolidation) — DB operations go through the shared connection.

**CLI / research path**: ``from_db_path()`` factory opens a standalone
connection for offline finalization and stale-cycle repair.

Feature 8.4 — Theoretical Performance Monitor (Layer 2).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from src.core.errors import PrecisionError
from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

# ── Terminal status set ──────────────────────────────────────────────────────
# 7-member set: broker-side (4) verified against _map_ibapi_status():
#   FILLED, CANCELLED, REJECTED (mapped from Inactive), CANCELLED_EXPIRED
# Internal (3):
#   BURNED (mark_burned_orders), ABORTED_KILL_SWITCH (submit_signal kill
#   switch guard), SUBMIT_FAILED (gateway connection failure in submit_signal)
_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {
        "FILLED",
        "CANCELLED",
        "CANCELLED_EXPIRED",
        "REJECTED",
        "BURNED",
        "ABORTED_KILL_SWITCH",
        "SUBMIT_FAILED",
    }
)

# ── Belt-and-suspenders DDL (same as state.py) ──────────────────────────────
_DDL_REBALANCE_CYCLES: str = """
CREATE TABLE IF NOT EXISTS rebalance_cycles (
    rebalance_id TEXT PRIMARY KEY,
    strategy_name TEXT NOT NULL,
    strategy_type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    target_portfolio_json TEXT,
    submitted_orders_json TEXT,
    actual_fills_json TEXT,
    end_prices_json TEXT,
    theoretical_pnl REAL,
    actual_pnl REAL,
    slippage_bps REAL,
    price_source TEXT,
    first_stale_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
)
"""

_DDL_IDX_STATUS: str = "CREATE INDEX IF NOT EXISTS idx_rebalance_cycles_status ON rebalance_cycles(status)"

__all__: list[str] = ["TheoreticalPerformanceMonitor"]


# ── Standalone persistence adapter for CLI / research path ───────────────────


class _StandalonePersistence:
    """Lightweight persistence adapter for CLI/research use.

    Implements the same ``monitor_*`` method signatures as
    ``StatePersistence`` so ``TheoreticalPerformanceMonitor`` can use
    either via duck typing.  Opens its own WAL-mode connection.

    NOT for the live path — use ``StatePersistence`` instead.
    """

    def __init__(self, db_path: Path) -> None:
        self._conn: sqlite3.Connection = sqlite3.connect(str(db_path))
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(_DDL_REBALANCE_CYCLES)
        self._conn.execute(_DDL_IDX_STATUS)
        self._conn.commit()

    # ── monitor_* methods (match StatePersistence signatures) ────────

    def monitor_insert_cycle(
        self,
        rebalance_id: str,
        strategy_name: str,
        strategy_type: str,
        timestamp: str,
        target_json: str,
    ) -> bool:
        try:
            try:
                self._conn.execute(
                    "INSERT INTO rebalance_cycles "
                    "(rebalance_id, strategy_name, strategy_type, timestamp, "
                    "target_portfolio_json, status) "
                    "VALUES (?, ?, ?, ?, ?, 'pending')",
                    (rebalance_id, strategy_name, strategy_type, timestamp, target_json),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                logger.warning(
                    "Duplicate rebalance_id=%s — ignoring re-registration",
                    rebalance_id,
                    extra=_DOMAIN,
                )
                return False
        except sqlite3.DatabaseError:
            logger.warning(
                "monitor_insert_cycle failed for rebalance_id=%s",
                rebalance_id,
                exc_info=True,
                extra=_DOMAIN,
            )
            return False

    def monitor_query_cycle(
        self,
        rebalance_id: str,
        columns: tuple[str, ...],
    ) -> tuple[object, ...] | None:
        try:
            col_str = ", ".join(columns)
            return self._conn.execute(
                f"SELECT {col_str} FROM rebalance_cycles WHERE rebalance_id = ?",  # noqa: S608
                (rebalance_id,),
            ).fetchone()
        except sqlite3.DatabaseError:
            logger.warning(
                "monitor_query_cycle failed for rebalance_id=%s",
                rebalance_id,
                exc_info=True,
                extra=_DOMAIN,
            )
            return None

    def monitor_update_cycle(
        self,
        rebalance_id: str,
        updates: dict[str, object],
    ) -> bool:
        try:
            set_parts = [f"{col} = ?" for col in updates]
            set_clause = ", ".join(set_parts)
            values = list(updates.values())
            values.append(rebalance_id)
            self._conn.execute(
                f"UPDATE rebalance_cycles SET {set_clause} WHERE rebalance_id = ?",  # noqa: S608
                values,
            )
            self._conn.commit()
            return True
        except sqlite3.DatabaseError:
            logger.warning(
                "monitor_update_cycle failed for rebalance_id=%s",
                rebalance_id,
                exc_info=True,
                extra=_DOMAIN,
            )
            return False

    def monitor_query_order_audit(
        self,
        rebalance_id: str,
        columns: tuple[str, ...],
        *,
        entry_only: bool = False,
    ) -> list[tuple[object, ...]]:
        try:
            col_str = ", ".join(columns)
            sql = f"SELECT {col_str} FROM order_audit WHERE rebalance_id = ?"  # noqa: S608
            if entry_only:
                sql += " AND COALESCE(parent_id, 0) = 0"
            return self._conn.execute(sql, (rebalance_id,)).fetchall()
        except sqlite3.DatabaseError:
            logger.warning(
                "monitor_query_order_audit failed for rebalance_id=%s",
                rebalance_id,
                exc_info=True,
                extra=_DOMAIN,
            )
            return []

    def monitor_get_pending_cycle_ids(self) -> list[str]:
        try:
            rows = self._conn.execute(
                "SELECT rebalance_id FROM rebalance_cycles WHERE status = 'pending'",
            ).fetchall()
            return [r[0] for r in rows]
        except sqlite3.DatabaseError:
            logger.warning("monitor_get_pending_cycle_ids failed", exc_info=True, extra=_DOMAIN)
            return []

    def monitor_get_unfinalized_cycle_ids(self, trading_date: str) -> list[str]:
        try:
            rows = self._conn.execute(
                "SELECT rebalance_id FROM rebalance_cycles WHERE timestamp LIKE ? AND theoretical_pnl IS NULL",
                (trading_date + "%",),
            ).fetchall()
            return [r[0] for r in rows]
        except sqlite3.DatabaseError:
            logger.warning(
                "monitor_get_unfinalized_cycle_ids failed for %s",
                trading_date,
                exc_info=True,
                extra=_DOMAIN,
            )
            return []

    def monitor_get_stale_cycles(self) -> list[dict[str, object]]:
        try:
            rows = self._conn.execute(
                "SELECT rebalance_id, strategy_name, timestamp, "
                "submitted_orders_json, first_stale_at "
                "FROM rebalance_cycles WHERE price_source = 'parquet_stale'",
            ).fetchall()
            return [
                {
                    "rebalance_id": row[0],
                    "strategy_name": row[1],
                    "timestamp": row[2],
                    "submitted_orders_json": row[3],
                    "first_stale_at": row[4],
                }
                for row in rows
            ]
        except sqlite3.DatabaseError:
            logger.warning("monitor_get_stale_cycles failed", exc_info=True, extra=_DOMAIN)
            return []

    def monitor_commit(self) -> None:
        try:
            self._conn.commit()
        except sqlite3.DatabaseError:
            logger.warning("monitor_commit failed", exc_info=True, extra=_DOMAIN)

    def get_connection(self) -> sqlite3.Connection:
        """Return the standalone connection (for direct queries in CLI path)."""
        return self._conn

    def close(self) -> None:
        """Close the standalone connection."""
        self._conn.close()


# ── TheoreticalPerformanceMonitor ────────────────────────────────────────────


class TheoreticalPerformanceMonitor:
    """System-wide execution quality observer.

    Non-blocking: all SQLite errors caught, logged ``[ORDER.MGMT]``
    WARNING, never propagated.  Runs in the asyncio thread — all methods
    synchronous, completing within 5 ms.

    Parameters
    ----------
    state_persistence : StatePersistence
        Shared persistence layer from ``LiveContext``.  The monitor
        delegates all DB operations through this object (C-28).
        Duck-typed: any object implementing the ``monitor_*`` methods
        (``StatePersistence`` or ``_StandalonePersistence``).
    """

    def __init__(self, state_persistence: Any) -> None:
        self._sp: Any = state_persistence

    @classmethod
    def from_db_path(cls, db_path: Path) -> TheoreticalPerformanceMonitor:
        """Create a standalone monitor for CLI / research use.

        Opens its own WAL-mode connection to *db_path*.  The monitor
        owns this connection and ``close()`` releases it.

        This factory exists because the CLI finalize-cycle and
        stale-cycle-repair codepaths (documented architectural exception
        in ``architecture.md`` §1) need the monitor without
        ``LiveContext`` / ``StatePersistence`` infrastructure.
        """
        instance = cls.__new__(cls)
        instance._sp = _StandalonePersistence(db_path)
        return instance

    # ── Cycle registration ───────────────────────────────────────────────

    def register_cycle(
        self,
        rebalance_id: str,
        strategy_name: str,
        strategy_type: str,
        target_json: str,
    ) -> None:
        """INSERT a new pending row into ``rebalance_cycles``.

        Parameters
        ----------
        rebalance_id : str
            UUID4 hex (32 chars).  Primary key.
        strategy_name : str
            Strategy name matching ``[a-z][a-z0-9_]*``.
        strategy_type : str
            ``"single_symbol"`` or ``"universe"``.
        target_json : str
            JSON string from ``SignalOutput.model_dump_json()`` or
            ``PortfolioTarget.model_dump_json()``.
        """
        ts = datetime.now(UTC).isoformat()
        success = self._sp.monitor_insert_cycle(
            rebalance_id,
            strategy_name,
            strategy_type,
            ts,
            target_json,
        )
        if success:
            logger.info(
                "Registered cycle rebalance_id=%s strategy=%s type=%s",
                rebalance_id,
                strategy_name,
                strategy_type,
                extra=_DOMAIN,
            )

    # ── Order capture ────────────────────────────────────────────────────

    def capture_orders_from_audit(self, rebalance_id: str) -> None:
        """Derive ``submitted_orders_json`` from ``order_audit`` rows.

        Queries ``order_audit WHERE rebalance_id = ?`` and builds a JSON
        array with numeric values (not strings) for quantity, prices, and
        IDs.

        Parameters
        ----------
        rebalance_id : str
            Existing cycle primary key.
        """
        rows = self._sp.monitor_query_order_audit(
            rebalance_id,
            ("symbol", "action", "quantity", "limit_price", "aux_price", "order_id", "parent_id"),
        )
        orders: list[dict[str, Any]] = [
            {
                "symbol": row[0],
                "action": row[1],
                "quantity": row[2],
                "limit_price": row[3],
                "aux_price": row[4],
                "order_id": row[5],
                "parent_id": row[6],
            }
            for row in rows
        ]
        orders_json = json.dumps(orders)
        self._sp.monitor_update_cycle(rebalance_id, {"submitted_orders_json": orders_json})
        logger.debug(
            "Captured %d orders for rebalance_id=%s",
            len(orders),
            rebalance_id,
            extra=_DOMAIN,
        )

    # ── Fill tracking & status classification ────────────────────────────

    def _classify_cycle_status(self, rebalance_id: str) -> str | None:
        """Determine terminal status from ``order_audit`` state.

        Considers ONLY entry orders (``parent_id IS NULL``).

        Returns
        -------
        str | None
            ``"complete"`` if all entry orders filled, ``"partial"`` if
            some filled, ``"aborted"`` if none filled, or ``None`` if not
            all orders have reached a terminal state yet.
        """
        rows = self._sp.monitor_query_order_audit(
            rebalance_id,
            ("status", "filled_qty"),
            entry_only=True,
        )

        if not rows:
            return None

        statuses = {row[0] for row in rows}
        if not statuses.issubset(_TERMINAL_STATUSES):
            return None

        all_filled = all(row[0] == "FILLED" and (row[1] or 0) > 0 for row in rows)
        has_filled = any(row[0] == "FILLED" for row in rows)

        if all_filled:
            return "complete"
        if has_filled:
            return "partial"
        return "aborted"

    def update_fills(self, rebalance_id: str) -> None:
        """Re-derive ``actual_fills_json`` and evaluate status transition.

        Queries ``order_audit WHERE rebalance_id = ?`` for entry orders
        (``parent_id IS NULL``).  Rebuilds ``actual_fills_json`` from
        rows with ``filled_qty > 0``, then checks whether all entry
        orders have reached terminal state for status classification.

        Terminal status immutability: if the cycle's current status is
        already ``complete``, ``partial``, or ``aborted``, the status
        field is NOT overwritten.

        Parameters
        ----------
        rebalance_id : str
            Existing cycle primary key.
        """
        # Build actual_fills_json from entry orders with fills
        rows = self._sp.monitor_query_order_audit(
            rebalance_id,
            ("symbol", "action", "filled_qty", "avg_fill_price", "perm_id"),
            entry_only=True,
        )
        fills: list[dict[str, Any]] = []
        for row in rows:
            filled_qty = row[2]
            if filled_qty is not None and filled_qty > 0:
                fills.append(
                    {
                        "symbol": row[0],
                        "action": row[1],
                        "filled_qty": row[2],
                        "avg_fill_price": row[3],
                        "perm_id": row[4],
                    }
                )
        fills_json = json.dumps(fills)
        self._sp.monitor_update_cycle(rebalance_id, {"actual_fills_json": fills_json})
        logger.debug(
            "Updated fills for rebalance_id=%s (%d fill entries)",
            rebalance_id,
            len(fills),
            extra=_DOMAIN,
        )

        # Classify and transition status if still pending
        new_status = self._classify_cycle_status(rebalance_id)
        if new_status is not None:
            current_row = self._sp.monitor_query_cycle(rebalance_id, ("status",))
            if current_row is not None and current_row[0] == "pending":
                self._sp.monitor_update_cycle(rebalance_id, {"status": new_status})
                logger.info(
                    "Cycle rebalance_id=%s transitioned pending → %s",
                    rebalance_id,
                    new_status,
                    extra=_DOMAIN,
                )

    # ── Batch sweep ──────────────────────────────────────────────────────

    def sweep_pending_cycles(self) -> int:
        """Batch-evaluate all pending cycles for terminal readiness.

        Returns the count of cycles whose status was transitioned.
        """
        pending_ids = self._sp.monitor_get_pending_cycle_ids()
        transitioned = 0
        for rebalance_id in pending_ids:
            new_status = self._classify_cycle_status(rebalance_id)
            if new_status is not None:
                self._sp.monitor_update_cycle(rebalance_id, {"status": new_status})
                transitioned += 1
                logger.info(
                    "Sweep: rebalance_id=%s transitioned pending → %s",
                    rebalance_id,
                    new_status,
                    extra=_DOMAIN,
                )
        return transitioned

    # ── PnL finalization engine (Layer 3) ────────────────────────────────

    def finalize_cycle_pnl(  # noqa: PLR0912 — sequential edge-case guards are inherent to PnL finalization
        self,
        rebalance_id: str,
        close_prices: dict[str, float],
        price_source: str,
    ) -> None:
        """Compute and persist PnL + slippage for one cycle.

        All arithmetic in ``decimal.Decimal`` via ``to_execution_decimal()``.
        Float conversion only at the SQLite storage boundary.

        Entry orders only (``parent_id IS NULL``) contribute to PnL.
        Bracket children are excluded.

        Parameters
        ----------
        rebalance_id : str
            Existing cycle primary key.
        close_prices : dict[str, float]
            Symbol → end-of-day close price mapping.
        price_source : str
            One of ``"tws"``, ``"bar_cache"``, ``"parquet"``,
            ``"parquet_stale"``.
        """
        # Verify cycle exists
        cycle_row = self._sp.monitor_query_cycle(rebalance_id, ("theoretical_pnl",))
        if cycle_row is None:
            logger.warning(
                "finalize_cycle_pnl: unknown rebalance_id=%s — skipping",
                rebalance_id,
                extra=_DOMAIN,
            )
            return

        # Detect re-finalization
        if cycle_row[0] is not None:
            logger.warning(
                "finalize_cycle_pnl: re-finalizing rebalance_id=%s (overwriting existing PnL)",
                rebalance_id,
                extra=_DOMAIN,
            )

        # Fetch entry orders only (parent_id IS NULL)
        entry_rows = self._sp.monitor_query_order_audit(
            rebalance_id,
            ("symbol", "action", "quantity", "limit_price", "filled_qty", "avg_fill_price"),
            entry_only=True,
        )

        if not entry_rows:
            logger.warning(
                "finalize_cycle_pnl: no entry orders for rebalance_id=%s — skipping",
                rebalance_id,
                extra=_DOMAIN,
            )
            return

        # Check all entry-order symbols have a close price
        missing_symbols: list[str] = []
        for row in entry_rows:
            symbol = row[0]
            if symbol not in close_prices:
                missing_symbols.append(symbol)
        if missing_symbols:
            for sym in missing_symbols:
                logger.warning(
                    "finalize_cycle_pnl: missing close price for %s in rebalance_id=%s",
                    sym,
                    rebalance_id,
                    extra=_DOMAIN,
                )
            return

        # Convert and compute PnL using Decimal arithmetic
        try:
            theo_pnl = Decimal("0")
            actual_pnl = Decimal("0")
            theo_notional = Decimal("0")

            for row in entry_rows:
                symbol, action, quantity_raw, limit_raw, filled_raw, avg_fill_raw = row

                qty = to_execution_decimal(quantity_raw)
                limit = to_execution_decimal(limit_raw)
                close = to_execution_decimal(close_prices[symbol])

                theo_notional += abs(qty * limit)

                # Theoretical PnL
                if action == "BUY":
                    theo_pnl += qty * (close - limit)
                else:  # SELL
                    theo_pnl += qty * (limit - close)

                # Actual PnL
                if filled_raw is not None and filled_raw != 0 and avg_fill_raw is not None:
                    fill_qty = to_execution_decimal(filled_raw)
                    fill_price = to_execution_decimal(avg_fill_raw)
                    if action == "BUY":
                        actual_pnl += fill_qty * (close - fill_price)
                    else:  # SELL
                        actual_pnl += fill_qty * (fill_price - close)

            # Slippage BPS
            if theo_notional != Decimal("0"):
                slippage_bps = (theo_pnl - actual_pnl) / abs(theo_notional) * Decimal("10000")
            else:
                slippage_bps = Decimal("0")

        except PrecisionError:
            logger.warning(
                "finalize_cycle_pnl: PrecisionError for rebalance_id=%s — skipping PnL",
                rebalance_id,
                exc_info=True,
                extra=_DOMAIN,
            )
            return

        # Store as float at SQLite boundary
        end_prices_json = json.dumps(close_prices)
        self._sp.monitor_update_cycle(
            rebalance_id,
            {
                "theoretical_pnl": float(theo_pnl),
                "actual_pnl": float(actual_pnl),
                "slippage_bps": float(slippage_bps),
                "end_prices_json": end_prices_json,
                "price_source": price_source,
            },
        )
        logger.info(
            "Finalized PnL for rebalance_id=%s: theo=%.6f actual=%.6f slippage_bps=%.4f source=%s",
            rebalance_id,
            float(theo_pnl),
            float(actual_pnl),
            float(slippage_bps),
            price_source,
            extra=_DOMAIN,
        )

    def finalize_batch(
        self,
        trading_date: str,
        close_prices: dict[str, float],
        price_source: str,
    ) -> int:
        """Finalize all un-finalized cycles for a trading date.

        Selects cycles whose ``timestamp`` starts with *trading_date*
        (YYYY-MM-DD) and whose ``theoretical_pnl`` is still NULL, then
        calls :meth:`finalize_cycle_pnl` for each.

        Parameters
        ----------
        trading_date : str
            ISO date string (YYYY-MM-DD).
        close_prices : dict[str, float]
            Symbol → close price mapping.
        price_source : str
            One of ``"tws"``, ``"bar_cache"``, ``"parquet"``,
            ``"parquet_stale"``.

        Returns
        -------
        int
            Count of cycles attempted (some may be skipped by
            ``finalize_cycle_pnl`` due to missing prices).
        """
        cycle_ids = self._sp.monitor_get_unfinalized_cycle_ids(trading_date)
        count = len(cycle_ids)
        for rid in cycle_ids:
            self.finalize_cycle_pnl(rid, close_prices, price_source)
        logger.info(
            "finalize_batch: trading_date=%s cycles_attempted=%d source=%s",
            trading_date,
            count,
            price_source,
            extra=_DOMAIN,
        )
        return count

    def get_stale_cycles(self) -> list[dict[str, object]]:
        """Query cycles with ``price_source='parquet_stale'``.

        Returns
        -------
        list[dict[str, object]]
            Each dict: ``rebalance_id``, ``strategy_name``, ``timestamp``,
            ``submitted_orders_json``, ``first_stale_at``.
        """
        return self._sp.monitor_get_stale_cycles()

    # ── Lifecycle ────────────────────────────────────────────────────────

    def close(self) -> None:
        """Close the monitor's standalone connection (if any).

        No-op when using ``StatePersistence`` (connection is managed
        by ``StatePersistence.__aexit__``).
        """
        if isinstance(self._sp, _StandalonePersistence):
            self._sp.close()

"""Unit tests for TheoreticalPerformanceMonitor (Feature 8.4, Layer 2).

Tests use real SQLite databases via ``tmp_path``.  Both ``order_audit``
and ``rebalance_cycles`` tables are created in the same DB for test
isolation (the monitor queries both from its single connection).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path  # noqa: TC003 — used at runtime: tmp_path / name, sqlite3.connect(str(path))

import pytest  # noqa: TC002 — used at runtime: pytest.LogCaptureFixture type annotations

from src.execution.theoretical_monitor import TheoreticalPerformanceMonitor


# ── Helpers ──────────────────────────────────────────────────────────────────

# Minimal order_audit DDL matching execution.py's real schema.
_ORDER_AUDIT_DDL: str = """
CREATE TABLE IF NOT EXISTS order_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    perm_id INTEGER,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    order_type TEXT NOT NULL,
    quantity REAL NOT NULL,
    limit_price REAL,
    aux_price REAL,
    status TEXT NOT NULL,
    filled_qty REAL NOT NULL DEFAULT 0.0,
    remaining_qty REAL NOT NULL,
    avg_fill_price REAL,
    last_fill_price REAL,
    parent_id INTEGER,
    timeframe TEXT NOT NULL,
    error_code INTEGER,
    rejection_reason TEXT,
    rebalance_id TEXT,
    created_at TEXT NOT NULL,
    submitted_at TEXT,
    last_updated_at TEXT NOT NULL,
    UNIQUE(order_id)
)
"""


def _make_db(tmp_path: Path) -> Path:
    """Create a temp SQLite DB with order_audit pre-created, return its path."""
    db_path = tmp_path / "test_state.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute(_ORDER_AUDIT_DDL)
    conn.commit()
    conn.close()
    return db_path


def _make_monitor(tmp_path: Path) -> tuple[TheoreticalPerformanceMonitor, Path]:
    """Create a monitor with a fresh DB, return (monitor, db_path)."""
    db_path = _make_db(tmp_path)
    monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
    return monitor, db_path


def _insert_order(  # noqa: PLR0913 — keyword-only params with defaults mirror all DB columns
    conn: sqlite3.Connection,
    *,
    order_id: int,
    rebalance_id: str,
    symbol: str = "AAPL",
    action: str = "BUY",
    order_type: str = "LMT",
    quantity: float = 100.0,
    limit_price: float | None = 150.25,
    aux_price: float | None = None,
    status: str = "FILLED",
    filled_qty: float = 100.0,
    remaining_qty: float = 0.0,
    avg_fill_price: float | None = 150.30,
    parent_id: int | None = None,
    perm_id: int | None = None,
) -> None:
    """Insert a row into order_audit for testing."""
    conn.execute(
        "INSERT INTO order_audit "
        "(order_id, perm_id, strategy_name, symbol, action, order_type, "
        "quantity, limit_price, aux_price, status, filled_qty, remaining_qty, "
        "avg_fill_price, last_fill_price, parent_id, timeframe, "
        "rebalance_id, created_at, last_updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            order_id,
            perm_id,
            "test_strategy",
            symbol,
            action,
            order_type,
            quantity,
            limit_price,
            aux_price,
            status,
            filled_qty,
            remaining_qty,
            avg_fill_price,
            None,  # last_fill_price
            parent_id,
            "5 mins",
            rebalance_id,
            "2025-01-15T10:00:00+00:00",
            "2025-01-15T10:00:01+00:00",
        ),
    )
    conn.commit()


# ── TestRegisterCycle ────────────────────────────────────────────────────────


class TestRegisterCycle:
    """Tests for register_cycle() method."""

    def test_row_inserted_with_pending_status(self, tmp_path: Path) -> None:
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("abc123", "my_strat", "single_symbol", '{"signal": 1}')

            conn = sqlite3.connect(str(db_path))
            row = conn.execute(
                "SELECT rebalance_id, strategy_name, strategy_type, "
                "target_portfolio_json, status FROM rebalance_cycles "
                "WHERE rebalance_id = ?",
                ("abc123",),
            ).fetchone()
            conn.close()

            assert row is not None
            assert row[0] == "abc123"
            assert row[1] == "my_strat"
            assert row[2] == "single_symbol"
            assert row[3] == '{"signal": 1}'
            assert row[4] == "pending"
        finally:
            monitor.close()

    def test_pnl_columns_null_on_registration(self, tmp_path: Path) -> None:
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("abc123", "my_strat", "universe", "{}")

            conn = sqlite3.connect(str(db_path))
            row = conn.execute(
                "SELECT theoretical_pnl, actual_pnl, slippage_bps, "
                "submitted_orders_json, actual_fills_json, end_prices_json "
                "FROM rebalance_cycles WHERE rebalance_id = ?",
                ("abc123",),
            ).fetchone()
            conn.close()

            assert row is not None
            for col in row:
                assert col is None
        finally:
            monitor.close()

    def test_timestamp_is_iso8601_utc(self, tmp_path: Path) -> None:
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("abc123", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            row = conn.execute(
                "SELECT timestamp FROM rebalance_cycles WHERE rebalance_id = ?",
                ("abc123",),
            ).fetchone()
            conn.close()

            assert row is not None
            ts = row[0]
            # Should be parseable as ISO 8601 and contain UTC marker
            assert "+" in ts or ts.endswith("Z") or "UTC" in ts
        finally:
            monitor.close()

    def test_duplicate_rebalance_id_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        monitor, _db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("dup1", "s", "single_symbol", "{}")
            with caplog.at_level(logging.WARNING):
                monitor.register_cycle("dup1", "s2", "universe", '{"x":1}')
            assert "Duplicate rebalance_id=dup1" in caplog.text
        finally:
            monitor.close()

    def test_database_error_caught_and_logged(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        monitor, _db_path = _make_monitor(tmp_path)
        monitor.close()  # Close connection to provoke DatabaseError
        with caplog.at_level(logging.WARNING):
            monitor.register_cycle("err1", "s", "single_symbol", "{}")
        assert "monitor_insert_cycle failed" in caplog.text


# ── TestCaptureOrders ────────────────────────────────────────────────────────


class TestCaptureOrders:
    """Tests for capture_orders_from_audit() method."""

    def test_bracket_set_captured_as_json(self, tmp_path: Path) -> None:
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("cap1", "s", "single_symbol", "{}")

            # Insert a bracket set: entry + TP + SL
            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=1001,
                rebalance_id="cap1",
                symbol="AAPL",
                action="BUY",
                order_type="LMT",
                quantity=100.0,
                limit_price=150.25,
                aux_price=None,
                parent_id=None,
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
                avg_fill_price=None,
            )
            _insert_order(
                conn,
                order_id=1002,
                rebalance_id="cap1",
                symbol="AAPL",
                action="SELL",
                order_type="LMT",
                quantity=100.0,
                limit_price=155.00,
                aux_price=None,
                parent_id=1001,
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
                avg_fill_price=None,
            )
            _insert_order(
                conn,
                order_id=1003,
                rebalance_id="cap1",
                symbol="AAPL",
                action="SELL",
                order_type="STP",
                quantity=100.0,
                limit_price=None,
                aux_price=148.00,
                parent_id=1001,
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
                avg_fill_price=None,
            )
            conn.close()

            monitor.capture_orders_from_audit("cap1")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT submitted_orders_json FROM rebalance_cycles WHERE rebalance_id = ?",
                ("cap1",),
            ).fetchone()
            conn2.close()

            assert row is not None
            orders = json.loads(row[0])
            assert len(orders) == 3

            # Entry order
            entry = next(o for o in orders if o["parent_id"] is None)
            assert entry["symbol"] == "AAPL"
            assert entry["action"] == "BUY"
            assert isinstance(entry["quantity"], int | float)
            assert entry["quantity"] == 100.0
            assert isinstance(entry["limit_price"], int | float)
            assert entry["limit_price"] == 150.25
            assert entry["aux_price"] is None
            assert entry["order_id"] == 1001

            # TP child
            tp = next(o for o in orders if o["order_id"] == 1002)
            assert tp["parent_id"] == 1001
            assert tp["limit_price"] == 155.00

            # SL child
            sl = next(o for o in orders if o["order_id"] == 1003)
            assert sl["parent_id"] == 1001
            assert sl["limit_price"] is None
            assert isinstance(sl["aux_price"], int | float)
            assert sl["aux_price"] == 148.00
        finally:
            monitor.close()

    def test_numeric_types_in_json(self, tmp_path: Path) -> None:
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("num1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=2001,
                rebalance_id="num1",
                quantity=50.5,
                limit_price=200.75,
                parent_id=None,
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=50.5,
                avg_fill_price=None,
            )
            conn.close()

            monitor.capture_orders_from_audit("num1")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT submitted_orders_json FROM rebalance_cycles WHERE rebalance_id = ?",
                ("num1",),
            ).fetchone()
            conn2.close()

            orders = json.loads(row[0])
            assert len(orders) == 1
            o = orders[0]
            assert isinstance(o["quantity"], int | float)
            assert isinstance(o["limit_price"], int | float)
            assert isinstance(o["order_id"], int)
        finally:
            monitor.close()

    def test_zero_matching_rows_no_crash(self, tmp_path: Path) -> None:
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("empty1", "s", "single_symbol", "{}")
            # No orders inserted for this rebalance_id
            monitor.capture_orders_from_audit("empty1")

            conn = sqlite3.connect(str(db_path))
            row = conn.execute(
                "SELECT submitted_orders_json FROM rebalance_cycles WHERE rebalance_id = ?",
                ("empty1",),
            ).fetchone()
            conn.close()

            assert row is not None
            orders = json.loads(row[0])
            assert orders == []
        finally:
            monitor.close()

    def test_database_error_caught(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        monitor, _db_path = _make_monitor(tmp_path)
        monitor.close()
        with caplog.at_level(logging.WARNING):
            monitor.capture_orders_from_audit("x")
        assert "monitor_query_order_audit failed" in caplog.text


# ── TestUpdateFills ──────────────────────────────────────────────────────────


class TestUpdateFills:
    """Tests for update_fills() and _classify_cycle_status()."""

    def test_actual_fills_json_populated(self, tmp_path: Path) -> None:
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("fill1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=3001,
                rebalance_id="fill1",
                symbol="AAPL",
                action="BUY",
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                avg_fill_price=150.30,
                parent_id=None,
                perm_id=98765,
            )
            conn.close()

            monitor.update_fills("fill1")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT actual_fills_json FROM rebalance_cycles WHERE rebalance_id = ?",
                ("fill1",),
            ).fetchone()
            conn2.close()

            fills = json.loads(row[0])
            assert len(fills) == 1
            assert fills[0]["symbol"] == "AAPL"
            assert fills[0]["filled_qty"] == 100.0
            assert fills[0]["avg_fill_price"] == 150.30
            assert fills[0]["perm_id"] == 98765
        finally:
            monitor.close()

    def test_all_filled_transitions_to_complete(self, tmp_path: Path) -> None:
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("comp1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=4001,
                rebalance_id="comp1",
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                parent_id=None,
            )
            _insert_order(
                conn,
                order_id=4002,
                rebalance_id="comp1",
                symbol="MSFT",
                status="FILLED",
                filled_qty=50.0,
                remaining_qty=0.0,
                parent_id=None,
            )
            conn.close()

            monitor.update_fills("comp1")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                ("comp1",),
            ).fetchone()
            conn2.close()
            assert row[0] == "complete"
        finally:
            monitor.close()

    def test_mixed_filled_cancelled_transitions_to_partial(self, tmp_path: Path) -> None:
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("part1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=5001,
                rebalance_id="part1",
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                parent_id=None,
            )
            _insert_order(
                conn,
                order_id=5002,
                rebalance_id="part1",
                symbol="MSFT",
                status="CANCELLED",
                filled_qty=0.0,
                remaining_qty=50.0,
                parent_id=None,
                avg_fill_price=None,
            )
            conn.close()

            monitor.update_fills("part1")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                ("part1",),
            ).fetchone()
            conn2.close()
            assert row[0] == "partial"
        finally:
            monitor.close()

    def test_all_cancelled_transitions_to_aborted(self, tmp_path: Path) -> None:
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("abort1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=6001,
                rebalance_id="abort1",
                status="CANCELLED",
                filled_qty=0.0,
                remaining_qty=100.0,
                parent_id=None,
                avg_fill_price=None,
            )
            _insert_order(
                conn,
                order_id=6002,
                rebalance_id="abort1",
                symbol="MSFT",
                status="REJECTED",
                filled_qty=0.0,
                remaining_qty=50.0,
                parent_id=None,
                avg_fill_price=None,
            )
            conn.close()

            monitor.update_fills("abort1")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                ("abort1",),
            ).fetchone()
            conn2.close()
            assert row[0] == "aborted"
        finally:
            monitor.close()

    def test_internal_terminal_burned_aborted(self, tmp_path: Path) -> None:
        """BURNED orders count as 'not filled' → aborted."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("burn1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=7001,
                rebalance_id="burn1",
                status="BURNED",
                filled_qty=0.0,
                remaining_qty=100.0,
                parent_id=None,
                avg_fill_price=None,
            )
            conn.close()

            monitor.update_fills("burn1")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                ("burn1",),
            ).fetchone()
            conn2.close()
            assert row[0] == "aborted"
        finally:
            monitor.close()

    def test_internal_terminal_aborted_kill_switch_partial(self, tmp_path: Path) -> None:
        """FILLED + ABORTED_KILL_SWITCH → partial."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("ks1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=8001,
                rebalance_id="ks1",
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                parent_id=None,
            )
            _insert_order(
                conn,
                order_id=8002,
                rebalance_id="ks1",
                symbol="MSFT",
                status="ABORTED_KILL_SWITCH",
                filled_qty=0.0,
                remaining_qty=50.0,
                parent_id=None,
                avg_fill_price=None,
            )
            conn.close()

            monitor.update_fills("ks1")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                ("ks1",),
            ).fetchone()
            conn2.close()
            assert row[0] == "partial"
        finally:
            monitor.close()

    def test_internal_terminal_submit_failed_aborted(self, tmp_path: Path) -> None:
        """All SUBMIT_FAILED → aborted."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("sf1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=9001,
                rebalance_id="sf1",
                status="SUBMIT_FAILED",
                filled_qty=0.0,
                remaining_qty=100.0,
                parent_id=None,
                avg_fill_price=None,
            )
            conn.close()

            monitor.update_fills("sf1")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                ("sf1",),
            ).fetchone()
            conn2.close()
            assert row[0] == "aborted"
        finally:
            monitor.close()

    def test_pending_with_zero_orders_stays_pending(self, tmp_path: Path) -> None:
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("noop1", "s", "single_symbol", "{}")
            # No orders in order_audit
            monitor.update_fills("noop1")

            conn = sqlite3.connect(str(db_path))
            row = conn.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                ("noop1",),
            ).fetchone()
            conn.close()
            assert row[0] == "pending"
        finally:
            monitor.close()

    def test_non_terminal_order_stays_pending(self, tmp_path: Path) -> None:
        """If some orders are still in-flight, status stays pending."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("inflight1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=10001,
                rebalance_id="inflight1",
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                parent_id=None,
            )
            _insert_order(
                conn,
                order_id=10002,
                rebalance_id="inflight1",
                symbol="MSFT",
                status="SUBMITTED",  # Not terminal
                filled_qty=0.0,
                remaining_qty=50.0,
                parent_id=None,
                avg_fill_price=None,
            )
            conn.close()

            monitor.update_fills("inflight1")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                ("inflight1",),
            ).fetchone()
            conn2.close()
            assert row[0] == "pending"
        finally:
            monitor.close()

    def test_terminal_status_immutability(self, tmp_path: Path) -> None:
        """Once complete/partial/aborted, update_fills does NOT change status."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("imm1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=11001,
                rebalance_id="imm1",
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                parent_id=None,
            )
            conn.close()

            # First update transitions pending → complete
            monitor.update_fills("imm1")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                ("imm1",),
            ).fetchone()
            assert row[0] == "complete"

            # Add a cancelled order — but status should NOT change
            _insert_order(
                conn2,
                order_id=11002,
                rebalance_id="imm1",
                symbol="MSFT",
                status="CANCELLED",
                filled_qty=0.0,
                remaining_qty=50.0,
                parent_id=None,
                avg_fill_price=None,
            )
            conn2.close()

            monitor.update_fills("imm1")

            conn3 = sqlite3.connect(str(db_path))
            row2 = conn3.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                ("imm1",),
            ).fetchone()
            conn3.close()
            # Status must remain "complete" — terminal immutability
            assert row2[0] == "complete"
        finally:
            monitor.close()

    def test_database_error_caught(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        monitor, _db_path = _make_monitor(tmp_path)
        monitor.close()
        with caplog.at_level(logging.WARNING):
            monitor.update_fills("x")
        assert "monitor_query_order_audit failed" in caplog.text


# ── TestSweepPendingCycles ───────────────────────────────────────────────────


class TestSweepPendingCycles:
    """Tests for sweep_pending_cycles() method."""

    def test_sweep_transitions_matching_cycles(self, tmp_path: Path) -> None:
        """3 pending cycles with different order states → count matches."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            # Cycle 1: all filled → should transition to "complete"
            monitor.register_cycle("sw1", "s1", "single_symbol", "{}")
            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=20001,
                rebalance_id="sw1",
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                parent_id=None,
            )

            # Cycle 2: all cancelled → should transition to "aborted"
            monitor.register_cycle("sw2", "s2", "single_symbol", "{}")
            _insert_order(
                conn,
                order_id=20002,
                rebalance_id="sw2",
                status="CANCELLED",
                filled_qty=0.0,
                remaining_qty=100.0,
                parent_id=None,
                avg_fill_price=None,
            )

            # Cycle 3: still in-flight → should NOT transition
            monitor.register_cycle("sw3", "s3", "single_symbol", "{}")
            _insert_order(
                conn,
                order_id=20003,
                rebalance_id="sw3",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
                parent_id=None,
                avg_fill_price=None,
            )
            conn.close()

            count = monitor.sweep_pending_cycles()
            assert count == 2

            # Verify final states
            conn2 = sqlite3.connect(str(db_path))
            sw1 = conn2.execute("SELECT status FROM rebalance_cycles WHERE rebalance_id = 'sw1'").fetchone()
            sw2 = conn2.execute("SELECT status FROM rebalance_cycles WHERE rebalance_id = 'sw2'").fetchone()
            sw3 = conn2.execute("SELECT status FROM rebalance_cycles WHERE rebalance_id = 'sw3'").fetchone()
            conn2.close()

            assert sw1[0] == "complete"
            assert sw2[0] == "aborted"
            assert sw3[0] == "pending"
        finally:
            monitor.close()

    def test_non_pending_cycles_untouched(self, tmp_path: Path) -> None:
        """Cycles already in terminal status are not re-evaluated."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("np1", "s1", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            # Manually set to complete
            conn.execute("UPDATE rebalance_cycles SET status = 'complete' WHERE rebalance_id = 'np1'")
            conn.commit()
            conn.close()

            count = monitor.sweep_pending_cycles()
            assert count == 0
        finally:
            monitor.close()

    def test_database_error_returns_zero(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        monitor, _db_path = _make_monitor(tmp_path)
        monitor.close()
        with caplog.at_level(logging.WARNING):
            count = monitor.sweep_pending_cycles()
        assert count == 0
        assert "monitor_get_pending_cycle_ids failed" in caplog.text

    def test_sweep_return_count_matches_transitions(self, tmp_path: Path) -> None:
        """Return count precisely equals the number of actual transitions."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            # 5 cycles: 3 terminal-ready, 2 not
            for i in range(1, 4):
                rid = f"ready{i}"
                monitor.register_cycle(rid, f"s{i}", "single_symbol", "{}")
                conn = sqlite3.connect(str(db_path))
                _insert_order(
                    conn,
                    order_id=30000 + i,
                    rebalance_id=rid,
                    status="FILLED",
                    filled_qty=100.0,
                    remaining_qty=0.0,
                    parent_id=None,
                )
                conn.close()

            for i in range(4, 6):
                rid = f"notready{i}"
                monitor.register_cycle(rid, f"s{i}", "single_symbol", "{}")
                conn = sqlite3.connect(str(db_path))
                _insert_order(
                    conn,
                    order_id=30000 + i,
                    rebalance_id=rid,
                    status="SUBMITTED",
                    filled_qty=0.0,
                    remaining_qty=100.0,
                    parent_id=None,
                    avg_fill_price=None,
                )
                conn.close()

            count = monitor.sweep_pending_cycles()
            assert count == 3
        finally:
            monitor.close()


# ── TestFinalizeCyclePnl ─────────────────────────────────────────────────────


class TestFinalizeCyclePnl:
    """Tests for finalize_cycle_pnl() method (Layer 3)."""

    def test_buy_entry_positive_pnl(self, tmp_path: Path) -> None:
        """BUY 100 at limit=150, close=155, filled at 150.30."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("buy1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=40001,
                rebalance_id="buy1",
                symbol="AAPL",
                action="BUY",
                quantity=100.0,
                limit_price=150.0,
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                avg_fill_price=150.30,
                parent_id=None,
            )
            conn.close()

            monitor.finalize_cycle_pnl("buy1", {"AAPL": 155.0}, "parquet")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl, actual_pnl, slippage_bps, price_source "
                "FROM rebalance_cycles WHERE rebalance_id = ?",
                ("buy1",),
            ).fetchone()
            conn2.close()

            assert row is not None
            # theo = 100 * (155 - 150) = 500.0
            assert abs(row[0] - 500.0) < 1e-8
            # actual = 100 * (155 - 150.30) = 470.0
            assert abs(row[1] - 470.0) < 1e-8
            assert row[3] == "parquet"
        finally:
            monitor.close()

    def test_sell_entry_positive_pnl(self, tmp_path: Path) -> None:
        """SELL 50 at limit=200, close=195 → theo = 50*(200-195) = 250."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("sell1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=40101,
                rebalance_id="sell1",
                symbol="AAPL",
                action="SELL",
                quantity=50.0,
                limit_price=200.0,
                status="FILLED",
                filled_qty=50.0,
                remaining_qty=0.0,
                avg_fill_price=200.10,
                parent_id=None,
            )
            conn.close()

            monitor.finalize_cycle_pnl("sell1", {"AAPL": 195.0}, "parquet")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl, actual_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                ("sell1",),
            ).fetchone()
            conn2.close()

            # theo = 50 * (200 - 195) = 250.0
            assert abs(row[0] - 250.0) < 1e-8
            # actual = 50 * (200.10 - 195) = 255.0
            assert abs(row[1] - 255.0) < 1e-8
        finally:
            monitor.close()

    def test_slippage_formula(self, tmp_path: Path) -> None:
        """Verify slippage = (theo - actual) / |theo_notional| * 10000."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("slip1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=40201,
                rebalance_id="slip1",
                symbol="AAPL",
                action="BUY",
                quantity=100.0,
                limit_price=150.0,
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                avg_fill_price=150.50,
                parent_id=None,
            )
            conn.close()

            monitor.finalize_cycle_pnl("slip1", {"AAPL": 155.0}, "parquet")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl, actual_pnl, slippage_bps FROM rebalance_cycles WHERE rebalance_id = ?",
                ("slip1",),
            ).fetchone()
            conn2.close()

            theo = 100.0 * (155.0 - 150.0)  # 500
            actual = 100.0 * (155.0 - 150.50)  # 450
            notional = abs(100.0 * 150.0)  # 15000
            expected_bps = (theo - actual) / notional * 10000  # ~33.333..

            assert abs(row[2] - expected_bps) < 1e-8
        finally:
            monitor.close()

    def test_slippage_zero_when_notional_zero(self, tmp_path: Path) -> None:
        """Zero quantity → notional=0 → slippage=0."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("zn1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=40301,
                rebalance_id="zn1",
                symbol="AAPL",
                action="BUY",
                quantity=0.0,
                limit_price=150.0,
                status="FILLED",
                filled_qty=0.0,
                remaining_qty=0.0,
                avg_fill_price=None,
                parent_id=None,
            )
            conn.close()

            monitor.finalize_cycle_pnl("zn1", {"AAPL": 155.0}, "parquet")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT slippage_bps FROM rebalance_cycles WHERE rebalance_id = ?",
                ("zn1",),
            ).fetchone()
            conn2.close()

            assert row is not None
            assert abs(row[0] - 0.0) < 1e-8
        finally:
            monitor.close()

    def test_entry_order_only_filtering(self, tmp_path: Path) -> None:
        """Only entry orders (parent_id IS NULL) contribute to PnL."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("eof1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            # Entry order: BUY 100 at 150
            _insert_order(
                conn,
                order_id=40401,
                rebalance_id="eof1",
                symbol="AAPL",
                action="BUY",
                quantity=100.0,
                limit_price=150.0,
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                avg_fill_price=150.30,
                parent_id=None,
            )
            # TP child: SELL at 155 (should be ignored)
            _insert_order(
                conn,
                order_id=40402,
                rebalance_id="eof1",
                symbol="AAPL",
                action="SELL",
                quantity=100.0,
                limit_price=155.0,
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                avg_fill_price=155.0,
                parent_id=40401,
            )
            # SL child: SELL at 148 (should be ignored)
            _insert_order(
                conn,
                order_id=40403,
                rebalance_id="eof1",
                symbol="AAPL",
                action="SELL",
                order_type="STP",
                quantity=100.0,
                limit_price=None,
                aux_price=148.0,
                status="CANCELLED",
                filled_qty=0.0,
                remaining_qty=100.0,
                avg_fill_price=None,
                parent_id=40401,
            )
            conn.close()

            monitor.finalize_cycle_pnl("eof1", {"AAPL": 155.0}, "parquet")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl, actual_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                ("eof1",),
            ).fetchone()
            conn2.close()

            # Only entry order contributes: theo = 100*(155-150) = 500
            assert abs(row[0] - 500.0) < 1e-8
            # actual = 100*(155-150.30) = 470
            assert abs(row[1] - 470.0) < 1e-8
        finally:
            monitor.close()

    def test_missing_close_price_warns_no_update(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Missing close price for a symbol → WARNING, PnL stays NULL."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("mcp1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=40501,
                rebalance_id="mcp1",
                symbol="AAPL",
                action="BUY",
                quantity=100.0,
                limit_price=150.0,
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                avg_fill_price=150.30,
                parent_id=None,
            )
            _insert_order(
                conn,
                order_id=40502,
                rebalance_id="mcp1",
                symbol="MSFT",
                action="BUY",
                quantity=50.0,
                limit_price=300.0,
                status="FILLED",
                filled_qty=50.0,
                remaining_qty=0.0,
                avg_fill_price=300.50,
                parent_id=None,
            )
            conn.close()

            with caplog.at_level(logging.WARNING):
                monitor.finalize_cycle_pnl("mcp1", {"AAPL": 155.0}, "parquet")

            assert "missing close price for MSFT" in caplog.text

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                ("mcp1",),
            ).fetchone()
            conn2.close()

            assert row[0] is None
        finally:
            monitor.close()

    def test_unknown_rebalance_id_warns(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Non-existent rebalance_id → WARNING, no modification."""
        monitor, _db_path = _make_monitor(tmp_path)
        try:
            with caplog.at_level(logging.WARNING):
                monitor.finalize_cycle_pnl("nonexistent_id", {"AAPL": 155.0}, "parquet")
            assert "unknown rebalance_id=nonexistent_id" in caplog.text
        finally:
            monitor.close()

    def test_re_finalization_overwrites_with_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Second finalization overwrites PnL and logs WARNING."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("ref1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=40701,
                rebalance_id="ref1",
                symbol="AAPL",
                action="BUY",
                quantity=100.0,
                limit_price=150.0,
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                avg_fill_price=150.30,
                parent_id=None,
            )
            conn.close()

            monitor.finalize_cycle_pnl("ref1", {"AAPL": 155.0}, "parquet")

            with caplog.at_level(logging.WARNING):
                monitor.finalize_cycle_pnl("ref1", {"AAPL": 160.0}, "parquet")

            assert "re-finalizing rebalance_id=ref1" in caplog.text

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                ("ref1",),
            ).fetchone()
            conn2.close()

            # Overwritten with new price: theo = 100*(160-150) = 1000
            assert abs(row[0] - 1000.0) < 1e-8
        finally:
            monitor.close()

    def test_precision_error_nan_warns_skip(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """NaN close price → PrecisionError caught, PnL stays NULL."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("nan1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=40801,
                rebalance_id="nan1",
                symbol="AAPL",
                action="BUY",
                quantity=100.0,
                limit_price=150.0,
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                avg_fill_price=150.30,
                parent_id=None,
            )
            conn.close()

            with caplog.at_level(logging.WARNING):
                monitor.finalize_cycle_pnl("nan1", {"AAPL": float("nan")}, "parquet")

            assert "PrecisionError" in caplog.text

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                ("nan1",),
            ).fetchone()
            conn2.close()

            assert row[0] is None
        finally:
            monitor.close()

    def test_filled_qty_zero_contributes_zero_actual(self, tmp_path: Path) -> None:
        """Entry order with filled_qty=0 contributes zero to actual PnL."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("fq0", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            _insert_order(
                conn,
                order_id=40901,
                rebalance_id="fq0",
                symbol="AAPL",
                action="BUY",
                quantity=100.0,
                limit_price=150.0,
                status="CANCELLED",
                filled_qty=0.0,
                remaining_qty=100.0,
                avg_fill_price=None,
                parent_id=None,
            )
            conn.close()

            monitor.finalize_cycle_pnl("fq0", {"AAPL": 155.0}, "parquet")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl, actual_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                ("fq0",),
            ).fetchone()
            conn2.close()

            # theo = 100 * (155-150) = 500
            assert abs(row[0] - 500.0) < 1e-8
            # actual = 0 (no fill)
            assert abs(row[1] - 0.0) < 1e-8
        finally:
            monitor.close()

    def test_zero_entry_orders_warns_and_skips(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Only bracket-child orders (parent_id != NULL) → WARNING, PnL stays NULL."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("noentry1", "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            # Insert ONLY bracket-child orders (parent_id is set)
            _insert_order(
                conn,
                order_id=41001,
                rebalance_id="noentry1",
                symbol="AAPL",
                action="SELL",
                order_type="LMT",
                quantity=100.0,
                limit_price=155.0,
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                avg_fill_price=155.0,
                parent_id=99999,
            )
            _insert_order(
                conn,
                order_id=41002,
                rebalance_id="noentry1",
                symbol="AAPL",
                action="SELL",
                order_type="STP",
                quantity=100.0,
                limit_price=None,
                aux_price=148.0,
                status="CANCELLED",
                filled_qty=0.0,
                remaining_qty=100.0,
                avg_fill_price=None,
                parent_id=99999,
            )
            conn.close()

            with caplog.at_level(logging.WARNING):
                monitor.finalize_cycle_pnl("noentry1", {"AAPL": 155.0}, "parquet")

            assert "no entry orders for rebalance_id=noentry1" in caplog.text

            # Verify PnL columns remain NULL
            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl, actual_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                ("noentry1",),
            ).fetchone()
            conn2.close()

            assert row is not None
            assert row[0] is None
            assert row[1] is None
        finally:
            monitor.close()

    def test_database_error_caught(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Closed connection → DatabaseError caught, no exception."""
        monitor, _db_path = _make_monitor(tmp_path)
        monitor.close()
        with caplog.at_level(logging.WARNING):
            monitor.finalize_cycle_pnl("x", {"AAPL": 155.0}, "parquet")
        assert "monitor_query_cycle failed" in caplog.text


# ── TestFinalizeBatch ────────────────────────────────────────────────────────


class TestFinalizeBatch:
    """Tests for finalize_batch() method."""

    def test_batch_3_same_date_returns_3(self, tmp_path: Path) -> None:
        """3 cycles on same date, all un-finalized → returns 3."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            for i in range(3):
                rid = f"batch3_{i}"
                monitor.register_cycle(rid, f"s{i}", "single_symbol", "{}")

                conn = sqlite3.connect(str(db_path))
                # Force timestamp to the target date
                conn.execute(
                    "UPDATE rebalance_cycles SET timestamp = ? WHERE rebalance_id = ?",
                    (f"2025-01-15T{10 + i}:00:00+00:00", rid),
                )
                _insert_order(
                    conn,
                    order_id=50001 + i,
                    rebalance_id=rid,
                    symbol="AAPL",
                    action="BUY",
                    quantity=100.0,
                    limit_price=150.0,
                    status="FILLED",
                    filled_qty=100.0,
                    remaining_qty=0.0,
                    avg_fill_price=150.30,
                    parent_id=None,
                )
                conn.commit()
                conn.close()

            count = monitor.finalize_batch("2025-01-15", {"AAPL": 155.0}, "parquet")
            assert count == 3
        finally:
            monitor.close()

    def test_batch_excludes_different_date(self, tmp_path: Path) -> None:
        """Only cycles matching the target date are finalized."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            # 2 on target date
            for i in range(2):
                rid = f"bd_{i}"
                monitor.register_cycle(rid, f"s{i}", "single_symbol", "{}")
                conn = sqlite3.connect(str(db_path))
                conn.execute(
                    "UPDATE rebalance_cycles SET timestamp = ? WHERE rebalance_id = ?",
                    (f"2025-01-15T{10 + i}:00:00+00:00", rid),
                )
                _insert_order(
                    conn,
                    order_id=51001 + i,
                    rebalance_id=rid,
                    symbol="AAPL",
                    action="BUY",
                    quantity=100.0,
                    limit_price=150.0,
                    status="FILLED",
                    filled_qty=100.0,
                    remaining_qty=0.0,
                    avg_fill_price=150.30,
                    parent_id=None,
                )
                conn.commit()
                conn.close()

            # 1 on different date
            monitor.register_cycle("bd_other", "s2", "single_symbol", "{}")
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "UPDATE rebalance_cycles SET timestamp = ? WHERE rebalance_id = ?",
                ("2025-01-16T10:00:00+00:00", "bd_other"),
            )
            _insert_order(
                conn,
                order_id=51003,
                rebalance_id="bd_other",
                symbol="AAPL",
                action="BUY",
                quantity=100.0,
                limit_price=150.0,
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                avg_fill_price=150.30,
                parent_id=None,
            )
            conn.commit()
            conn.close()

            count = monitor.finalize_batch("2025-01-15", {"AAPL": 155.0}, "parquet")
            assert count == 2
        finally:
            monitor.close()

    def test_batch_excludes_already_finalized(self, tmp_path: Path) -> None:
        """Cycle with theoretical_pnl already set → not included in batch."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            # One un-finalized
            monitor.register_cycle("baf1", "s1", "single_symbol", "{}")
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "UPDATE rebalance_cycles SET timestamp = ? WHERE rebalance_id = ?",
                ("2025-01-15T10:00:00+00:00", "baf1"),
            )
            _insert_order(
                conn,
                order_id=52001,
                rebalance_id="baf1",
                symbol="AAPL",
                action="BUY",
                quantity=100.0,
                limit_price=150.0,
                status="FILLED",
                filled_qty=100.0,
                remaining_qty=0.0,
                avg_fill_price=150.30,
                parent_id=None,
            )
            conn.commit()
            conn.close()

            # One already finalized
            monitor.register_cycle("baf2", "s2", "single_symbol", "{}")
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "UPDATE rebalance_cycles SET timestamp = ?, theoretical_pnl = 500.0 WHERE rebalance_id = ?",
                ("2025-01-15T11:00:00+00:00", "baf2"),
            )
            conn.commit()
            conn.close()

            count = monitor.finalize_batch("2025-01-15", {"AAPL": 155.0}, "parquet")
            assert count == 1
        finally:
            monitor.close()

    def test_database_error_returns_zero(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Closed connection → DatabaseError caught, returns 0."""
        monitor, _db_path = _make_monitor(tmp_path)
        monitor.close()
        with caplog.at_level(logging.WARNING):
            count = monitor.finalize_batch("2025-01-15", {"AAPL": 155.0}, "parquet")
        assert count == 0
        assert "monitor_get_unfinalized_cycle_ids failed" in caplog.text


# ── TestGetStaleCycles ───────────────────────────────────────────────────────


class TestGetStaleCycles:
    """Tests for get_stale_cycles() method."""

    def test_returns_stale_only(self, tmp_path: Path) -> None:
        """Only rows with price_source='parquet_stale' are returned."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            for i, source in enumerate(["parquet_stale", "parquet_stale", "parquet"]):
                rid = f"stale_{i}"
                monitor.register_cycle(rid, f"s{i}", "single_symbol", "{}")
                conn = sqlite3.connect(str(db_path))
                conn.execute(
                    "UPDATE rebalance_cycles SET price_source = ? WHERE rebalance_id = ?",
                    (source, rid),
                )
                conn.commit()
                conn.close()

            result = monitor.get_stale_cycles()
            assert len(result) == 2
            rids = {r["rebalance_id"] for r in result}
            assert rids == {"stale_0", "stale_1"}
        finally:
            monitor.close()

    def test_empty_on_no_stale(self, tmp_path: Path) -> None:
        """No stale rows → empty list."""
        monitor, db_path = _make_monitor(tmp_path)
        try:
            monitor.register_cycle("ns1", "s", "single_symbol", "{}")
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "UPDATE rebalance_cycles SET price_source = 'parquet' WHERE rebalance_id = 'ns1'",
            )
            conn.commit()
            conn.close()

            result = monitor.get_stale_cycles()
            assert result == []
        finally:
            monitor.close()

    def test_returns_empty_on_error(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Closed connection → returns empty list."""
        monitor, _db_path = _make_monitor(tmp_path)
        monitor.close()
        with caplog.at_level(logging.WARNING):
            result = monitor.get_stale_cycles()
        assert result == []
        assert "monitor_get_stale_cycles failed" in caplog.text


# ── Package Export Tests (Task 11.2) ────────────────────────────────────────


class TestPackageExports:
    """Verify TheoreticalPerformanceMonitor is exported from src.execution."""

    def test_import_from_package(self) -> None:
        """from src.execution import TheoreticalPerformanceMonitor succeeds
        and resolves to the same class object as the direct module import."""
        from src.execution import TheoreticalPerformanceMonitor as FromPackage
        from src.execution.theoretical_monitor import (
            TheoreticalPerformanceMonitor as FromModule,
        )

        assert FromPackage is FromModule

    def test_in_all(self) -> None:
        """TheoreticalPerformanceMonitor is listed in src.execution.__all__."""
        import src.execution as ex

        assert "TheoreticalPerformanceMonitor" in ex.__all__

    def test_all_alphabetically_sorted(self) -> None:
        """__all__ entries are in strict alphabetical order."""
        import src.execution as ex

        assert list(ex.__all__) == sorted(ex.__all__)

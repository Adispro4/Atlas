# Feature: execution-manager-risk-gate
# Task 9.2: Unit tests for audit DB initialization and burned orders
"""Unit tests for ExecutionManager audit DB methods.

Tests verify:
  - ``initialize_audit_db()`` creates the ``order_audit`` table with correct columns.
  - WAL journal mode and ``synchronous=NORMAL`` are set.
  - ``mark_burned_orders()`` transitions ``PENDING_SUBMIT`` (with ``perm_id IS NULL``)
    to ``BURNED``.
  - ``mark_burned_orders()`` leaves rows with ``perm_id IS NOT NULL`` unchanged.
  - ``mark_burned_orders()`` leaves rows with other statuses unchanged.
  - Uses ``tmp_path`` for SQLite database in tests.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path  # noqa: TC003 — used at runtime: tmp_path / name, sqlite3.connect(str(path))
from typing import Any
from unittest.mock import MagicMock

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager
from src.execution.orders.risk import RiskGate


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_execution_manager(
    tmp_path: Path,
    *,
    audit_db_name: str = "audit.sqlite",
) -> ExecutionManager:
    """Create an ExecutionManager with a tmp_path audit DB for testing."""
    config = SystemConfig()
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty

    audit_path = tmp_path / audit_db_name
    context = LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        audit_db_path=audit_path,
    )
    ks = asyncio.Event()
    risk_gate = RiskGate(config=config, kill_switch_event=ks)
    mock_gateway: Any = MagicMock()

    return ExecutionManager(
        context=context,
        gateway=mock_gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
    )


def _insert_audit_row(
    db_path: Path,
    *,
    order_id: int,
    status: str,
    perm_id: int | None = None,
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
) -> None:
    """Insert a test row into the order_audit table."""
    now_iso = datetime.now(UTC).isoformat()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, perm_id, strategy_name, symbol, action, order_type, "
            "quantity, status, remaining_qty, timeframe, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                perm_id,
                strategy_name,
                symbol,
                "BUY",
                "LMT",
                100.0,
                status,
                100.0,
                "5 mins",
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _get_row_status(db_path: Path, order_id: int) -> str | None:
    """Read the status of a specific order_id from the audit DB."""
    conn = sqlite3.connect(str(db_path))
    try:
        cursor = conn.execute(
            "SELECT status FROM order_audit WHERE order_id = ?",
            (order_id,),
        )
        row = cursor.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# initialize_audit_db() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestInitializeAuditDB:
    """Tests for ExecutionManager.initialize_audit_db()."""

    def test_creates_order_audit_table(self, tmp_path: Path) -> None:
        """The order_audit table is created with the expected columns."""
        em = _make_execution_manager(tmp_path)
        em.initialize_audit_db()

        conn = sqlite3.connect(str(tmp_path / "audit.sqlite"))
        try:
            cursor = conn.execute("PRAGMA table_info(order_audit)")
            columns = {row[1] for row in cursor.fetchall()}
        finally:
            conn.close()

        expected_columns = {
            "id",
            "order_id",
            "perm_id",
            "strategy_name",
            "symbol",
            "action",
            "order_type",
            "quantity",
            "limit_price",
            "aux_price",
            "status",
            "filled_qty",
            "remaining_qty",
            "avg_fill_price",
            "last_fill_price",
            "parent_id",
            "timeframe",
            "error_code",
            "rejection_reason",
            "rebalance_id",
            "exit_reason",
            "release_id",
            "created_at",
            "submitted_at",
            "last_updated_at",
        }
        assert columns == expected_columns

    def test_wal_journal_mode(self, tmp_path: Path) -> None:
        """Audit DB uses WAL journal mode."""
        em = _make_execution_manager(tmp_path)
        em.initialize_audit_db()

        conn = sqlite3.connect(str(tmp_path / "audit.sqlite"))
        try:
            cursor = conn.execute("PRAGMA journal_mode")
            mode = cursor.fetchone()[0]
        finally:
            conn.close()

        assert mode == "wal"

    def test_synchronous_normal(self, tmp_path: Path) -> None:
        """_get_audit_conn() sets synchronous=NORMAL (value 1) per connection.

        PRAGMA synchronous is per-connection, not persisted to file.
        We verify it on the connection returned by _get_audit_conn().
        """
        em = _make_execution_manager(tmp_path)
        em.initialize_audit_db()

        # Use the manager's own connection factory to verify pragmas
        conn = em._get_audit_conn()
        try:
            cursor = conn.execute("PRAGMA synchronous")
            sync_val = cursor.fetchone()[0]
        finally:
            conn.close()

        assert sync_val == 1

    def test_idempotent_initialization(self, tmp_path: Path) -> None:
        """Calling initialize_audit_db() twice does not fail or corrupt data."""
        em = _make_execution_manager(tmp_path)
        em.initialize_audit_db()

        # Insert a test row
        _insert_audit_row(tmp_path / "audit.sqlite", order_id=1, status="SUBMITTED")

        # Re-initialize — should not drop the existing data
        em.initialize_audit_db()

        assert _get_row_status(tmp_path / "audit.sqlite", 1) == "SUBMITTED"

    def test_unique_order_id_constraint(self, tmp_path: Path) -> None:
        """The UNIQUE(order_id) constraint prevents duplicate order IDs."""
        em = _make_execution_manager(tmp_path)
        em.initialize_audit_db()

        db_path = tmp_path / "audit.sqlite"
        _insert_audit_row(db_path, order_id=42, status="SUBMITTED")

        # Second insert with same order_id should fail
        conn = sqlite3.connect(str(db_path))
        try:
            raised = False
            try:
                conn.execute(
                    "INSERT INTO order_audit "
                    "(order_id, strategy_name, symbol, action, order_type, "
                    "quantity, status, remaining_qty, timeframe, created_at, last_updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (42, "s", "X", "BUY", "LMT", 1.0, "PENDING", 1.0, "5 mins", "t", "t"),
                )
            except sqlite3.IntegrityError:
                raised = True
            assert raised, "UNIQUE(order_id) constraint did not fire"
        finally:
            conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# mark_burned_orders() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestMarkBurnedOrders:
    """Tests for ExecutionManager.mark_burned_orders()."""

    def test_burns_pending_submit_with_no_perm_id(self, tmp_path: Path) -> None:
        """PENDING_SUBMIT with perm_id IS NULL → status becomes BURNED."""
        em = _make_execution_manager(tmp_path)
        em.initialize_audit_db()

        db_path = tmp_path / "audit.sqlite"
        _insert_audit_row(db_path, order_id=100, status="PENDING_SUBMIT", perm_id=None)

        em.mark_burned_orders()

        assert _get_row_status(db_path, 100) == "BURNED"

    def test_leaves_pending_submit_with_perm_id_unchanged(self, tmp_path: Path) -> None:
        """PENDING_SUBMIT with perm_id IS NOT NULL → NOT burned."""
        em = _make_execution_manager(tmp_path)
        em.initialize_audit_db()

        db_path = tmp_path / "audit.sqlite"
        _insert_audit_row(db_path, order_id=200, status="PENDING_SUBMIT", perm_id=99999)

        em.mark_burned_orders()

        assert _get_row_status(db_path, 200) == "PENDING_SUBMIT"

    def test_leaves_other_statuses_unchanged(self, tmp_path: Path) -> None:
        """Rows with statuses other than PENDING_SUBMIT are not touched."""
        em = _make_execution_manager(tmp_path)
        em.initialize_audit_db()

        db_path = tmp_path / "audit.sqlite"
        _insert_audit_row(db_path, order_id=300, status="SUBMITTED", perm_id=None)
        _insert_audit_row(db_path, order_id=301, status="FILLED", perm_id=88888)
        _insert_audit_row(db_path, order_id=302, status="CANCELLED", perm_id=None)

        em.mark_burned_orders()

        assert _get_row_status(db_path, 300) == "SUBMITTED"
        assert _get_row_status(db_path, 301) == "FILLED"
        assert _get_row_status(db_path, 302) == "CANCELLED"

    def test_burns_multiple_pending_orders(self, tmp_path: Path) -> None:
        """Multiple PENDING_SUBMIT rows without perm_id all get burned."""
        em = _make_execution_manager(tmp_path)
        em.initialize_audit_db()

        db_path = tmp_path / "audit.sqlite"
        _insert_audit_row(db_path, order_id=400, status="PENDING_SUBMIT", perm_id=None)
        _insert_audit_row(db_path, order_id=401, status="PENDING_SUBMIT", perm_id=None)
        _insert_audit_row(db_path, order_id=402, status="PENDING_SUBMIT", perm_id=None)

        em.mark_burned_orders()

        assert _get_row_status(db_path, 400) == "BURNED"
        assert _get_row_status(db_path, 401) == "BURNED"
        assert _get_row_status(db_path, 402) == "BURNED"

    def test_no_burned_orders_is_clean(self, tmp_path: Path) -> None:
        """When no PENDING_SUBMIT rows exist, no error and no changes."""
        em = _make_execution_manager(tmp_path)
        em.initialize_audit_db()

        db_path = tmp_path / "audit.sqlite"
        _insert_audit_row(db_path, order_id=500, status="FILLED", perm_id=11111)

        em.mark_burned_orders()

        assert _get_row_status(db_path, 500) == "FILLED"

    def test_mixed_rows_only_eligible_burned(self, tmp_path: Path) -> None:
        """Only rows matching PENDING_SUBMIT + perm_id IS NULL are burned."""
        em = _make_execution_manager(tmp_path)
        em.initialize_audit_db()

        db_path = tmp_path / "audit.sqlite"
        _insert_audit_row(db_path, order_id=600, status="PENDING_SUBMIT", perm_id=None)  # burned
        _insert_audit_row(db_path, order_id=601, status="PENDING_SUBMIT", perm_id=77777)  # kept
        _insert_audit_row(db_path, order_id=602, status="SUBMITTED", perm_id=None)  # kept
        _insert_audit_row(db_path, order_id=603, status="FILLED", perm_id=66666)  # kept

        em.mark_burned_orders()

        assert _get_row_status(db_path, 600) == "BURNED"
        assert _get_row_status(db_path, 601) == "PENDING_SUBMIT"
        assert _get_row_status(db_path, 602) == "SUBMITTED"
        assert _get_row_status(db_path, 603) == "FILLED"

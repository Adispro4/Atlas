"""Property-based tests for TheoreticalPerformanceMonitor (Feature 8.4, Layer 2).

Uses Hypothesis to validate correctness properties from the design document.
Each test is tagged with the property number and title.
"""

from __future__ import annotations

import json
import random
import sqlite3
from decimal import Decimal
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from src.execution.theoretical_monitor import TheoreticalPerformanceMonitor


# ── Shared helpers ───────────────────────────────────────────────────────────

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


def _make_db(tmp_path: Path, suffix: str = "") -> Path:
    db_path = tmp_path / f"prop_state{suffix}.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute(_ORDER_AUDIT_DDL)
    conn.commit()
    conn.close()
    return db_path


def _insert_entry_order(
    conn: sqlite3.Connection,
    *,
    order_id: int,
    rebalance_id: str,
    status: str,
    filled_qty: float = 0.0,
    symbol: str = "AAPL",
    action: str = "BUY",
) -> None:
    conn.execute(
        "INSERT INTO order_audit "
        "(order_id, perm_id, strategy_name, symbol, action, order_type, "
        "quantity, limit_price, aux_price, status, filled_qty, remaining_qty, "
        "avg_fill_price, last_fill_price, parent_id, timeframe, "
        "rebalance_id, created_at, last_updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            order_id,
            None,
            "prop_strat",
            symbol,
            action,
            "LMT",
            100.0,
            150.0,
            None,
            status,
            filled_qty,
            100.0 - filled_qty,
            150.30 if filled_qty > 0 else None,
            None,
            None,  # parent_id = NULL → entry order
            "5 mins",
            rebalance_id,
            "2025-01-15T10:00:00+00:00",
            "2025-01-15T10:00:01+00:00",
        ),
    )
    conn.commit()


# ── Property 1: Cycle registration creates exactly one row per rebalance_id ──
# Feature: theoretical-performance-monitor, Property 1: Registration creates exactly one row


# Strategy for safe text inputs (no null bytes which SQLite may reject in some contexts)
_safe_text = st.text(
    alphabet=st.characters(whitelist_categories=("L", "N", "P", "Z")),
    min_size=1,
    max_size=50,
)


@settings(max_examples=100)
@given(
    rebalance_id=_safe_text,
    strategy_name=_safe_text,
    strategy_type=st.sampled_from(["single_symbol", "universe"]),
    target_json=st.just("{}"),
)
def test_property_1_registration_creates_one_row(
    rebalance_id: str,
    strategy_name: str,
    strategy_type: str,
    target_json: str,
    tmp_path_factory: object,
) -> None:
    """For any valid inputs, register_cycle creates exactly one row with status='pending'."""
    # Use a unique temp dir per example to avoid cross-contamination
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        db_path = _make_db(Path(td))
        monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
        try:
            monitor.register_cycle(rebalance_id, strategy_name, strategy_type, target_json)

            conn = sqlite3.connect(str(db_path))
            rows = conn.execute(
                "SELECT status, theoretical_pnl, actual_pnl, slippage_bps FROM rebalance_cycles WHERE rebalance_id = ?",
                (rebalance_id,),
            ).fetchall()
            conn.close()

            assert len(rows) == 1
            assert rows[0][0] == "pending"
            # PnL columns all NULL
            assert rows[0][1] is None
            assert rows[0][2] is None
            assert rows[0][3] is None
        finally:
            monitor.close()


# ── Property 2: Order capture serializes all orders with correct numeric types ──
# Feature: theoretical-performance-monitor, Property 2: Numeric types in order JSON

_order_st = st.fixed_dictionaries(
    {
        "symbol": st.sampled_from(["AAPL", "MSFT", "GOOG", "TSLA"]),
        "action": st.sampled_from(["BUY", "SELL"]),
        "order_type": st.sampled_from(["LMT", "STP"]),
        "quantity": st.floats(min_value=1.0, max_value=10000.0, allow_nan=False),
        "limit_price": st.one_of(st.none(), st.floats(min_value=1.0, max_value=5000.0, allow_nan=False)),
        "aux_price": st.one_of(st.none(), st.floats(min_value=1.0, max_value=5000.0, allow_nan=False)),
    }
)


@settings(max_examples=100)
@given(orders=st.lists(_order_st, min_size=1, max_size=5))
def test_property_2_order_capture_numeric_types(
    orders: list[dict[str, object]],
) -> None:
    """submitted_orders_json has numeric quantity/prices, not strings."""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        db_path = _make_db(Path(td))
        monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
        try:
            rid = "prop2test"
            monitor.register_cycle(rid, "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            for i, order in enumerate(orders):
                conn.execute(
                    "INSERT INTO order_audit "
                    "(order_id, perm_id, strategy_name, symbol, action, "
                    "order_type, quantity, limit_price, aux_price, status, "
                    "filled_qty, remaining_qty, avg_fill_price, "
                    "last_fill_price, parent_id, timeframe, rebalance_id, "
                    "created_at, last_updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        1000 + i,
                        None,
                        "s",
                        order["symbol"],
                        order["action"],
                        order["order_type"],
                        order["quantity"],
                        order["limit_price"],
                        order["aux_price"],
                        "SUBMITTED",
                        0.0,
                        order["quantity"],
                        None,
                        None,
                        None,
                        "5 mins",
                        rid,
                        "2025-01-15T10:00:00+00:00",
                        "2025-01-15T10:00:01+00:00",
                    ),
                )
            conn.commit()
            conn.close()

            monitor.capture_orders_from_audit(rid)

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT submitted_orders_json FROM rebalance_cycles WHERE rebalance_id = ?",
                (rid,),
            ).fetchone()
            conn2.close()

            parsed = json.loads(row[0])
            assert len(parsed) == len(orders)
            for o in parsed:
                assert isinstance(o["quantity"], int | float)
                assert isinstance(o["order_id"], int)
                if o["limit_price"] is not None:
                    assert isinstance(o["limit_price"], int | float)
                if o["aux_price"] is not None:
                    assert isinstance(o["aux_price"], int | float)
                if o["parent_id"] is not None:
                    assert isinstance(o["parent_id"], int)
        finally:
            monitor.close()


# ── Property 6: Terminal status immutability ─────────────────────────────────
# Feature: theoretical-performance-monitor, Property 6: Terminal status immutability


@settings(max_examples=100)
@given(
    terminal_status=st.sampled_from(["complete", "partial", "aborted"]),
)
def test_property_6_terminal_immutability(terminal_status: str) -> None:
    """Cycles in terminal status are not modified by update_fills or sweep."""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        db_path = _make_db(Path(td))
        monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
        try:
            rid = "imm_prop6"
            monitor.register_cycle(rid, "s", "single_symbol", "{}")

            # Force the cycle into a terminal status
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "UPDATE rebalance_cycles SET status = ? WHERE rebalance_id = ?",
                (terminal_status, rid),
            )
            conn.commit()

            # Insert a FILLED order that would normally trigger "complete"
            _insert_entry_order(conn, order_id=6001, rebalance_id=rid, status="FILLED", filled_qty=100.0)
            conn.close()

            # Both operations should NOT change the status
            monitor.update_fills(rid)
            monitor.sweep_pending_cycles()

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                (rid,),
            ).fetchone()
            conn2.close()
            assert row[0] == terminal_status
        finally:
            monitor.close()


# ── Property 7: Classification deterministic and order-independent ───────────
# Feature: theoretical-performance-monitor, Property 7: Deterministic classification

_terminal_status_st = st.sampled_from(
    [
        "FILLED",
        "CANCELLED",
        "CANCELLED_EXPIRED",
        "REJECTED",
        "BURNED",
        "ABORTED_KILL_SWITCH",
        "SUBMIT_FAILED",
    ]
)


@settings(max_examples=100)
@given(
    statuses=st.lists(
        st.tuples(
            _terminal_status_st,
            st.floats(min_value=0.0, max_value=1000.0, allow_nan=False),
        ),
        min_size=1,
        max_size=5,
    ),
)
def test_property_7_classification_deterministic(
    statuses: list[tuple[str, float]],
) -> None:
    """Same order_audit rows produce same classification regardless of insertion order."""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        db_path = _make_db(Path(td))
        monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
        try:
            rid = "det_prop7"
            monitor.register_cycle(rid, "s", "single_symbol", "{}")

            # Insert orders in original order
            conn = sqlite3.connect(str(db_path))
            for i, (status, filled_qty) in enumerate(statuses):
                actual_filled = filled_qty if status == "FILLED" else 0.0
                _insert_entry_order(
                    conn,
                    order_id=7000 + i,
                    rebalance_id=rid,
                    status=status,
                    filled_qty=actual_filled,
                )
            conn.close()

            result1 = monitor._classify_cycle_status(rid)

            # Shuffle: delete all and re-insert in random order
            conn2 = sqlite3.connect(str(db_path))
            conn2.execute("DELETE FROM order_audit WHERE rebalance_id = ?", (rid,))
            conn2.commit()

            shuffled = list(enumerate(statuses))
            random.shuffle(shuffled)
            for i, (status, filled_qty) in shuffled:
                actual_filled = filled_qty if status == "FILLED" else 0.0
                _insert_entry_order(
                    conn2,
                    order_id=7100 + i,
                    rebalance_id=rid,
                    status=status,
                    filled_qty=actual_filled,
                )
            conn2.close()

            result2 = monitor._classify_cycle_status(rid)
            assert result1 == result2
        finally:
            monitor.close()


# ── Property 9: SQLite errors never propagate ────────────────────────────────
# Feature: theoretical-performance-monitor, Property 9: Non-propagation of SQLite errors


@settings(max_examples=100)
@given(
    method=st.sampled_from(["register_cycle", "capture_orders_from_audit", "update_fills", "sweep_pending_cycles"]),
)
def test_property_9_sqlite_errors_never_propagate(
    method: str,
) -> None:
    """Closing the connection before calling any method → no exception raised."""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        db_path = _make_db(Path(td))
        monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
        monitor.close()  # Provoke DatabaseError on next call

        # None of these should raise
        if method == "register_cycle":
            monitor.register_cycle("x", "s", "single_symbol", "{}")
        elif method == "capture_orders_from_audit":
            monitor.capture_orders_from_audit("x")
        elif method == "update_fills":
            monitor.update_fills("x")
        elif method == "sweep_pending_cycles":
            result = monitor.sweep_pending_cycles()
            assert result == 0


# ── Property 12: Sweep return count matches actual transitions ───────────────
# Feature: theoretical-performance-monitor, Property 12: Sweep count matches transitions


@settings(max_examples=100)
@given(
    cycle_configs=st.lists(
        st.tuples(
            st.booleans(),  # True = terminal-ready, False = still pending
            _terminal_status_st,
        ),
        min_size=0,
        max_size=8,
    ),
)
def test_property_12_sweep_count_matches_transitions(
    cycle_configs: list[tuple[bool, str]],
) -> None:
    """sweep_pending_cycles returns count equal to actual status transitions."""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        db_path = _make_db(Path(td))
        monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
        try:
            expected_transitions = 0
            conn = sqlite3.connect(str(db_path))

            for i, (terminal_ready, status) in enumerate(cycle_configs):
                rid = f"sweep_p12_{i}"
                monitor.register_cycle(rid, f"s{i}", "single_symbol", "{}")

                if terminal_ready:
                    filled_qty = 100.0 if status == "FILLED" else 0.0
                    _insert_entry_order(
                        conn,
                        order_id=12000 + i,
                        rebalance_id=rid,
                        status=status,
                        filled_qty=filled_qty,
                    )
                    expected_transitions += 1
                else:
                    # Insert a non-terminal order → stays pending
                    _insert_entry_order(
                        conn,
                        order_id=12000 + i,
                        rebalance_id=rid,
                        status="SUBMITTED",
                        filled_qty=0.0,
                    )
            conn.close()

            actual_count = monitor.sweep_pending_cycles()
            assert actual_count == expected_transitions
        finally:
            monitor.close()


# ── Property 3: PnL uses only entry orders ───────────────────────────────────
# Feature: theoretical-performance-monitor, Property 3: PnL uses only entry orders


@settings(max_examples=100)
@given(
    close_price=st.floats(min_value=50.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    limit_price=st.floats(min_value=50.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    quantity=st.floats(min_value=1.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
    bracket_filled=st.booleans(),
)
def test_property_3_pnl_entry_orders_only(
    close_price: float,
    limit_price: float,
    quantity: float,
    bracket_filled: bool,
) -> None:
    """PnL is identical regardless of bracket children fill state."""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        db_path = _make_db(Path(td))
        monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
        try:
            # Cycle with entry + bracket children
            rid1 = "p3_with_brackets"
            monitor.register_cycle(rid1, "s", "single_symbol", "{}")
            conn = sqlite3.connect(str(db_path))
            # Entry order
            conn.execute(
                "INSERT INTO order_audit "
                "(order_id, perm_id, strategy_name, symbol, action, order_type, "
                "quantity, limit_price, aux_price, status, filled_qty, remaining_qty, "
                "avg_fill_price, last_fill_price, parent_id, timeframe, "
                "rebalance_id, created_at, last_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    1,
                    None,
                    "s",
                    "AAPL",
                    "BUY",
                    "LMT",
                    quantity,
                    limit_price,
                    None,
                    "FILLED",
                    quantity,
                    0.0,
                    limit_price + 0.05,
                    None,
                    None,
                    "5 mins",
                    rid1,
                    "2025-01-15T10:00:00+00:00",
                    "2025-01-15T10:00:01+00:00",
                ),
            )
            # TP child
            tp_fill = quantity if bracket_filled else 0.0
            conn.execute(
                "INSERT INTO order_audit "
                "(order_id, perm_id, strategy_name, symbol, action, order_type, "
                "quantity, limit_price, aux_price, status, filled_qty, remaining_qty, "
                "avg_fill_price, last_fill_price, parent_id, timeframe, "
                "rebalance_id, created_at, last_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    2,
                    None,
                    "s",
                    "AAPL",
                    "SELL",
                    "LMT",
                    quantity,
                    limit_price + 5.0,
                    None,
                    "FILLED" if bracket_filled else "CANCELLED",
                    tp_fill,
                    quantity - tp_fill,
                    limit_price + 5.0 if bracket_filled else None,
                    None,
                    1,
                    "5 mins",
                    rid1,
                    "2025-01-15T10:00:00+00:00",
                    "2025-01-15T10:00:01+00:00",
                ),
            )
            conn.commit()
            conn.close()

            monitor.finalize_cycle_pnl(rid1, {"AAPL": close_price}, "parquet")

            # Cycle without bracket children
            rid2 = "p3_entry_only"
            monitor.register_cycle(rid2, "s", "single_symbol", "{}")
            conn2 = sqlite3.connect(str(db_path))
            conn2.execute(
                "INSERT INTO order_audit "
                "(order_id, perm_id, strategy_name, symbol, action, order_type, "
                "quantity, limit_price, aux_price, status, filled_qty, remaining_qty, "
                "avg_fill_price, last_fill_price, parent_id, timeframe, "
                "rebalance_id, created_at, last_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    3,
                    None,
                    "s",
                    "AAPL",
                    "BUY",
                    "LMT",
                    quantity,
                    limit_price,
                    None,
                    "FILLED",
                    quantity,
                    0.0,
                    limit_price + 0.05,
                    None,
                    None,
                    "5 mins",
                    rid2,
                    "2025-01-15T10:00:00+00:00",
                    "2025-01-15T10:00:01+00:00",
                ),
            )
            conn2.commit()
            conn2.close()

            monitor.finalize_cycle_pnl(rid2, {"AAPL": close_price}, "parquet")

            # Compare PnL values
            conn3 = sqlite3.connect(str(db_path))
            row1 = conn3.execute(
                "SELECT theoretical_pnl, actual_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                (rid1,),
            ).fetchone()
            row2 = conn3.execute(
                "SELECT theoretical_pnl, actual_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                (rid2,),
            ).fetchone()
            conn3.close()

            assert row1 is not None and row2 is not None
            assert abs(row1[0] - row2[0]) < 1e-8
            assert abs(row1[1] - row2[1]) < 1e-8
        finally:
            monitor.close()


# ── Property 4: Decimal round-trip within 1e-8 ──────────────────────────────
# Feature: theoretical-performance-monitor, Property 4: Decimal round-trip precision


@settings(max_examples=100)
@given(
    quantity=st.floats(min_value=1.0, max_value=10000.0, allow_nan=False, allow_infinity=False),
    limit_price=st.floats(min_value=1.0, max_value=5000.0, allow_nan=False, allow_infinity=False),
    close_price=st.floats(min_value=1.0, max_value=5000.0, allow_nan=False, allow_infinity=False),
    fill_price=st.floats(min_value=1.0, max_value=5000.0, allow_nan=False, allow_infinity=False),
)
def test_property_4_decimal_round_trip(
    quantity: float,
    limit_price: float,
    close_price: float,
    fill_price: float,
) -> None:
    """PnL via to_execution_decimal → float storage is within 1e-8 of pure Decimal."""
    import tempfile

    # Pure Decimal computation (reference)
    d_qty = Decimal(str(quantity))
    d_limit = Decimal(str(limit_price))
    d_close = Decimal(str(close_price))
    d_fill = Decimal(str(fill_price))

    expected_theo = float(d_qty * (d_close - d_limit))
    expected_actual = float(d_qty * (d_close - d_fill))

    with tempfile.TemporaryDirectory() as td:
        db_path = _make_db(Path(td))
        monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
        try:
            rid = "p4_rt"
            monitor.register_cycle(rid, "s", "single_symbol", "{}")
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO order_audit "
                "(order_id, perm_id, strategy_name, symbol, action, order_type, "
                "quantity, limit_price, aux_price, status, filled_qty, remaining_qty, "
                "avg_fill_price, last_fill_price, parent_id, timeframe, "
                "rebalance_id, created_at, last_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    1,
                    None,
                    "s",
                    "AAPL",
                    "BUY",
                    "LMT",
                    quantity,
                    limit_price,
                    None,
                    "FILLED",
                    quantity,
                    0.0,
                    fill_price,
                    None,
                    None,
                    "5 mins",
                    rid,
                    "2025-01-15T10:00:00+00:00",
                    "2025-01-15T10:00:01+00:00",
                ),
            )
            conn.commit()
            conn.close()

            monitor.finalize_cycle_pnl(rid, {"AAPL": close_price}, "parquet")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl, actual_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                (rid,),
            ).fetchone()
            conn2.close()

            assert row is not None
            assert abs(row[0] - expected_theo) < 1e-8
            assert abs(row[1] - expected_actual) < 1e-8
        finally:
            monitor.close()


# ── Property 5: Slippage=0 when theoretical notional=0 ──────────────────────
# Feature: theoretical-performance-monitor, Property 5: Zero-notional slippage


@settings(max_examples=100)
@given(
    close_price=st.floats(min_value=1.0, max_value=5000.0, allow_nan=False, allow_infinity=False),
    use_zero_qty=st.booleans(),
)
def test_property_5_slippage_zero_when_notional_zero(
    close_price: float,
    use_zero_qty: bool,
) -> None:
    """When quantity*limit_price==0, slippage is always 0."""
    import tempfile

    # Either quantity=0 or limit_price=0
    qty = 0.0 if use_zero_qty else 100.0
    limit = 100.0 if use_zero_qty else 0.0

    with tempfile.TemporaryDirectory() as td:
        db_path = _make_db(Path(td))
        monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
        try:
            rid = "p5_zero"
            monitor.register_cycle(rid, "s", "single_symbol", "{}")
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO order_audit "
                "(order_id, perm_id, strategy_name, symbol, action, order_type, "
                "quantity, limit_price, aux_price, status, filled_qty, remaining_qty, "
                "avg_fill_price, last_fill_price, parent_id, timeframe, "
                "rebalance_id, created_at, last_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    1,
                    None,
                    "s",
                    "AAPL",
                    "BUY",
                    "LMT",
                    qty,
                    limit,
                    None,
                    "FILLED",
                    qty,
                    0.0,
                    limit + 0.05 if limit > 0 else None,
                    None,
                    None,
                    "5 mins",
                    rid,
                    "2025-01-15T10:00:00+00:00",
                    "2025-01-15T10:00:01+00:00",
                ),
            )
            conn.commit()
            conn.close()

            monitor.finalize_cycle_pnl(rid, {"AAPL": close_price}, "parquet")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT slippage_bps FROM rebalance_cycles WHERE rebalance_id = ?",
                (rid,),
            ).fetchone()
            conn2.close()

            assert row is not None
            assert abs(row[0] - 0.0) < 1e-8
        finally:
            monitor.close()


# ── Property 8: Missing close prices prevent PnL update ─────────────────────
# Feature: theoretical-performance-monitor, Property 8: Missing prices prevent update


@settings(max_examples=100)
@given(
    n_symbols=st.integers(min_value=2, max_value=5),
    missing_index=st.integers(min_value=0, max_value=4),
)
def test_property_8_missing_prices_prevent_update(
    n_symbols: int,
    missing_index: int,
) -> None:
    """When close_prices is missing any symbol, PnL remains NULL."""
    import tempfile

    # Clamp missing_index within range
    actual_missing = missing_index % n_symbols
    symbols = [f"SYM{i}" for i in range(n_symbols)]

    with tempfile.TemporaryDirectory() as td:
        db_path = _make_db(Path(td))
        monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
        try:
            rid = "p8_miss"
            monitor.register_cycle(rid, "s", "single_symbol", "{}")

            conn = sqlite3.connect(str(db_path))
            for i, sym in enumerate(symbols):
                conn.execute(
                    "INSERT INTO order_audit "
                    "(order_id, perm_id, strategy_name, symbol, action, order_type, "
                    "quantity, limit_price, aux_price, status, filled_qty, remaining_qty, "
                    "avg_fill_price, last_fill_price, parent_id, timeframe, "
                    "rebalance_id, created_at, last_updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        100 + i,
                        None,
                        "s",
                        sym,
                        "BUY",
                        "LMT",
                        100.0,
                        150.0,
                        None,
                        "FILLED",
                        100.0,
                        0.0,
                        150.30,
                        None,
                        None,
                        "5 mins",
                        rid,
                        "2025-01-15T10:00:00+00:00",
                        "2025-01-15T10:00:01+00:00",
                    ),
                )
            conn.commit()
            conn.close()

            # Provide close prices for all EXCEPT the missing one
            close_prices = {sym: 155.0 for j, sym in enumerate(symbols) if j != actual_missing}

            monitor.finalize_cycle_pnl(rid, close_prices, "parquet")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                (rid,),
            ).fetchone()
            conn2.close()

            assert row[0] is None
        finally:
            monitor.close()


# ── Property 10: Directional correctness ─────────────────────────────────────
# Feature: theoretical-performance-monitor, Property 10: Directional correctness


@settings(max_examples=100)
@given(
    action=st.sampled_from(["BUY", "SELL"]),
    quantity=st.floats(min_value=1.0, max_value=10000.0, allow_nan=False, allow_infinity=False),
    base_price=st.floats(min_value=10.0, max_value=4000.0, allow_nan=False, allow_infinity=False),
    delta=st.floats(min_value=0.01, max_value=100.0, allow_nan=False, allow_infinity=False),
)
def test_property_10_directional_correctness(
    action: str,
    quantity: float,
    base_price: float,
    delta: float,
) -> None:
    """BUY with close > limit → positive PnL. SELL with limit > close → positive PnL."""
    import tempfile

    if action == "BUY":
        limit_price = base_price
        close_price = base_price + delta  # close > limit → positive
    else:
        limit_price = base_price + delta  # limit > close → positive
        close_price = base_price

    with tempfile.TemporaryDirectory() as td:
        db_path = _make_db(Path(td))
        monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
        try:
            rid = "p10_dir"
            monitor.register_cycle(rid, "s", "single_symbol", "{}")
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO order_audit "
                "(order_id, perm_id, strategy_name, symbol, action, order_type, "
                "quantity, limit_price, aux_price, status, filled_qty, remaining_qty, "
                "avg_fill_price, last_fill_price, parent_id, timeframe, "
                "rebalance_id, created_at, last_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    1,
                    None,
                    "s",
                    "AAPL",
                    action,
                    "LMT",
                    quantity,
                    limit_price,
                    None,
                    "FILLED",
                    quantity,
                    0.0,
                    limit_price,
                    None,
                    None,
                    "5 mins",
                    rid,
                    "2025-01-15T10:00:00+00:00",
                    "2025-01-15T10:00:01+00:00",
                ),
            )
            conn.commit()
            conn.close()

            monitor.finalize_cycle_pnl(rid, {"AAPL": close_price}, "parquet")

            conn2 = sqlite3.connect(str(db_path))
            row = conn2.execute(
                "SELECT theoretical_pnl FROM rebalance_cycles WHERE rebalance_id = ?",
                (rid,),
            ).fetchone()
            conn2.close()

            assert row is not None
            assert row[0] > 0.0
        finally:
            monitor.close()

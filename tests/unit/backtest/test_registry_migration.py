"""Unit and property tests for strategy_type column migration (Feature 8.1)."""

from __future__ import annotations

import sqlite3

from src.backtest.zipline_portfolio_engine import (
    _ensure_strategy_type_column,
    _init_registry_db,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_OLD_DDL: str = """
CREATE TABLE IF NOT EXISTS strategies (
    strategy_name TEXT PRIMARY KEY,
    source_hash TEXT NOT NULL,
    optimized_parameters TEXT NOT NULL,
    oos_split_ratio REAL NOT NULL,
    oos_bar_count INTEGER NOT NULL,
    is_bar_count INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'screened',
    metrics_json TEXT NOT NULL,
    selected_sizing_rule TEXT,
    sizing_parameters TEXT,
    sizing_adjusted_metrics TEXT
);
""".strip()


def _get_columns(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("PRAGMA table_info(strategies)").fetchall()
    return {row[1] for row in rows}


# ---------------------------------------------------------------------------
# Property 13: Registry Migration Idempotency
# Feature: universe-strategy-backtest-adapter, Property 13: Registry migration idempotency
# ---------------------------------------------------------------------------


def test_property_13_adds_column_when_absent() -> None:
    """Migration adds strategy_type column to a legacy table."""
    conn = sqlite3.connect(":memory:")
    conn.execute(_OLD_DDL)
    conn.commit()

    assert "strategy_type" not in _get_columns(conn)

    _ensure_strategy_type_column(conn)
    conn.commit()

    assert "strategy_type" in _get_columns(conn)
    conn.close()


def test_property_13_idempotent_second_call() -> None:
    """Running migration twice is a no-op on the second call."""
    conn = sqlite3.connect(":memory:")
    conn.execute(_OLD_DDL)
    conn.commit()

    _ensure_strategy_type_column(conn)
    conn.commit()
    _ensure_strategy_type_column(conn)
    conn.commit()

    assert "strategy_type" in _get_columns(conn)
    conn.close()


def test_property_13_idempotent_triple_call() -> None:
    """Running migration three times is still safe."""
    conn = sqlite3.connect(":memory:")
    conn.execute(_OLD_DDL)
    conn.commit()

    for _ in range(3):
        _ensure_strategy_type_column(conn)
        conn.commit()

    assert "strategy_type" in _get_columns(conn)
    conn.close()


def test_property_13_default_value_is_single_symbol() -> None:
    """Existing rows get default value 'single_symbol'."""
    conn = sqlite3.connect(":memory:")
    conn.execute(_OLD_DDL)
    conn.execute(
        "INSERT INTO strategies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("test_strat", "abc", "{}", 0.3, 100, 200, "2024-01-01", "screened", "{}", None, None, None),
    )
    conn.commit()

    _ensure_strategy_type_column(conn)
    conn.commit()

    row = conn.execute("SELECT strategy_type FROM strategies WHERE strategy_name='test_strat'").fetchone()
    assert row is not None
    assert row[0] == "single_symbol"
    conn.close()


def test_property_13_existing_data_preserved() -> None:
    """Migration does not modify existing row values."""
    conn = sqlite3.connect(":memory:")
    conn.execute(_OLD_DDL)
    conn.execute(
        "INSERT INTO strategies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "my_strat",
            "hash123",
            '{"fast": 10}',
            0.3,
            50,
            150,
            "2024-06-01",
            "evaluated",
            '{"sharpe": 1.5}',
            None,
            None,
            None,
        ),
    )
    conn.commit()

    _ensure_strategy_type_column(conn)
    conn.commit()

    row = conn.execute("SELECT strategy_name, source_hash, status FROM strategies").fetchone()
    assert row == ("my_strat", "hash123", "evaluated")
    conn.close()


def test_property_13_no_op_when_column_already_exists() -> None:
    """No error or modification when column already present (new-schema DB)."""
    conn = sqlite3.connect(":memory:")
    # Use the NEW DDL that already has strategy_type
    conn.execute(
        """CREATE TABLE strategies (
            strategy_name TEXT PRIMARY KEY,
            source_hash TEXT NOT NULL,
            optimized_parameters TEXT NOT NULL,
            oos_split_ratio REAL NOT NULL,
            oos_bar_count INTEGER NOT NULL,
            is_bar_count INTEGER NOT NULL,
            timestamp TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'screened',
            metrics_json TEXT NOT NULL,
            selected_sizing_rule TEXT,
            sizing_parameters TEXT,
            sizing_adjusted_metrics TEXT,
            strategy_type TEXT NOT NULL DEFAULT 'single_symbol'
        )"""
    )
    conn.execute(
        "INSERT INTO strategies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("existing", "hash", "{}", 0.3, 10, 20, "2024-01-01", "screened", "{}", None, None, None, "universe"),
    )
    conn.commit()

    _ensure_strategy_type_column(conn)
    conn.commit()

    row = conn.execute("SELECT strategy_type FROM strategies WHERE strategy_name='existing'").fetchone()
    assert row is not None
    assert row[0] == "universe"  # Not overwritten to 'single_symbol'
    conn.close()


def test_init_registry_db_creates_with_strategy_type(tmp_path: object) -> None:
    """_init_registry_db creates a DB with strategy_type column from the start."""
    from pathlib import Path

    db_path = Path(str(tmp_path)) / "test_registry.sqlite"
    _init_registry_db(db_path)

    conn = sqlite3.connect(str(db_path))
    assert "strategy_type" in _get_columns(conn)
    conn.close()

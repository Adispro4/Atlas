"""Unit tests for the execution-report CLI subcommand (Feature 8.4 Task 9)."""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pandas as pd

from src.cli.research.commands import (
    _auto_repair_stale_cycles,
    _build_parser,
    _cmd_execution_report,
)


if TYPE_CHECKING:
    import pytest


# Patch targets
_CMDS_REG = "src.cli.research.registry_commands"
_CMDS_DATA = "src.cli.research.data_commands"


# ---------------------------------------------------------------------------
# DDL — same as production (minimal for test isolation)
# ---------------------------------------------------------------------------

_DDL_REBALANCE_CYCLES = """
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
);
"""

_DDL_ORDER_AUDIT = """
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
    created_at TEXT NOT NULL,
    submitted_at TEXT,
    last_updated_at TEXT NOT NULL,
    rebalance_id TEXT,
    UNIQUE(order_id)
);
"""

_DDL_STRATEGY_POSITIONS = """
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
);
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config(tmp_path: Path) -> MagicMock:
    config = MagicMock()
    config.storage.live_state_db = str(tmp_path / "live_state.sqlite")
    config.storage.historical_data_path = str(tmp_path / "historical")
    config.ibkr.host = "127.0.0.1"
    config.ibkr.port = 7497
    config.ibkr.client_id_paper = 2
    config.ibkr.client_id_live = 1
    config.ibkr.trading_mode = "paper"
    config.ibkr.heartbeat_timeout_sec = 10
    config.ibkr.outbound_msg_rate_limit = 50
    return config


def _make_args(**overrides: object) -> argparse.Namespace:
    defaults: dict[str, object] = {
        "command": "execution-report",
        "config": None,
        "strategy": None,
        "start": None,
        "end": None,
        "summary": False,
        "finalize": False,
        "date": None,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _create_db(db_path: Path) -> sqlite3.Connection:
    """Create a test DB with the necessary tables."""
    conn = sqlite3.connect(str(db_path))
    conn.execute(_DDL_REBALANCE_CYCLES)
    conn.execute(_DDL_ORDER_AUDIT)
    conn.execute(_DDL_STRATEGY_POSITIONS)
    conn.commit()
    return conn


def _insert_cycle(  # noqa: PLR0913
    conn: sqlite3.Connection,
    rebalance_id: str,
    strategy_name: str = "test_strat",
    strategy_type: str = "universe",
    timestamp: str = "2025-01-15T10:00:00",
    submitted_orders_json: str | None = None,
    actual_fills_json: str | None = None,
    theoretical_pnl: float | None = None,
    actual_pnl: float | None = None,
    slippage_bps: float | None = None,
    status: str = "complete",
    price_source: str | None = None,
    first_stale_at: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO rebalance_cycles "
        "(rebalance_id, strategy_name, strategy_type, timestamp, "
        "submitted_orders_json, actual_fills_json, theoretical_pnl, "
        "actual_pnl, slippage_bps, status, price_source, first_stale_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            rebalance_id,
            strategy_name,
            strategy_type,
            timestamp,
            submitted_orders_json,
            actual_fills_json,
            theoretical_pnl,
            actual_pnl,
            slippage_bps,
            status,
            price_source,
            first_stale_at,
        ),
    )
    conn.commit()


def _insert_order(  # noqa: PLR0913
    conn: sqlite3.Connection,
    order_id: int,
    rebalance_id: str,
    symbol: str = "AAPL",
    action: str = "BUY",
    quantity: float = 10.0,
    limit_price: float = 150.0,
    filled_qty: float = 10.0,
    avg_fill_price: float = 150.05,
    status: str = "FILLED",
    parent_id: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO order_audit "
        "(order_id, strategy_name, symbol, action, order_type, quantity, "
        "limit_price, status, filled_qty, remaining_qty, avg_fill_price, "
        "parent_id, timeframe, created_at, last_updated_at, rebalance_id) "
        "VALUES (?, 'test_strat', ?, ?, 'LMT', ?, ?, ?, ?, ?, ?, ?, '5 mins', "
        "datetime('now'), datetime('now'), ?)",
        (
            order_id,
            symbol,
            action,
            quantity,
            limit_price,
            status,
            filled_qty,
            quantity - filled_qty,
            avg_fill_price,
            parent_id,
            rebalance_id,
        ),
    )
    conn.commit()


# ===========================================================================
# A) Parser Tests
# ===========================================================================


class TestExecutionReportParser:
    """Tests for the execution-report subparser in _build_parser()."""

    def test_subcommand_exists(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["execution-report"])
        assert args.command == "execution-report"

    def test_default_values(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["execution-report"])
        assert args.strategy is None
        assert args.start is None
        assert args.end is None
        assert args.summary is False
        assert args.finalize is False
        assert args.date is None

    def test_all_arguments(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(
            [
                "execution-report",
                "--strategy",
                "my_strat",
                "--start",
                "20250101",
                "--end",
                "20250131",
                "--summary",
                "--finalize",
                "--date",
                "20250115",
            ]
        )
        assert args.strategy == "my_strat"
        assert args.start == "20250101"
        assert args.end == "20250131"
        assert args.summary is True
        assert args.finalize is True
        assert args.date == "20250115"


# ===========================================================================
# B) Validation Tests
# ===========================================================================


class TestExecutionReportValidation:
    """Tests for input validation in _cmd_execution_report."""

    def test_db_not_found_returns_1(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        # DB does not exist yet
        args = _make_args()
        result = _cmd_execution_report(args, config)
        assert result == 1

    def test_invalid_start_format_returns_1(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)
        conn.close()

        args = _make_args(start="2025-01-01")
        result = _cmd_execution_report(args, config)
        assert result == 1

    def test_invalid_end_format_returns_1(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)
        conn.close()

        args = _make_args(end="not-a-date")
        result = _cmd_execution_report(args, config)
        assert result == 1


# ===========================================================================
# C) Report Mode Tests
# ===========================================================================


class TestExecutionReportReportMode:
    """Tests for the default tabular report mode."""

    def test_basic_table_output(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)

        orders_json = json.dumps(
            [
                {"symbol": "AAPL", "action": "BUY", "quantity": 10, "limit_price": 150.0, "parent_id": None},
            ]
        )
        fills_json = json.dumps(
            [
                {"symbol": "AAPL", "action": "BUY", "filled_qty": 10, "avg_fill_price": 150.05},
            ]
        )
        _insert_cycle(
            conn,
            "cycle-1",
            submitted_orders_json=orders_json,
            actual_fills_json=fills_json,
            theoretical_pnl=5.0,
            actual_pnl=4.5,
            slippage_bps=3.33,
        )
        conn.close()

        args = _make_args()
        result = _cmd_execution_report(args, config)
        assert result == 0

        captured = capsys.readouterr()
        assert "test_strat" in captured.out
        assert "2025-01-15" in captured.out
        assert "complete" in captured.out

    def test_strategy_filter(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)

        _insert_cycle(conn, "c1", strategy_name="alpha", theoretical_pnl=1.0, actual_pnl=0.5, slippage_bps=1.0)
        _insert_cycle(conn, "c2", strategy_name="beta", theoretical_pnl=2.0, actual_pnl=1.0, slippage_bps=2.0)
        conn.close()

        args = _make_args(strategy="alpha")
        result = _cmd_execution_report(args, config)
        assert result == 0

        captured = capsys.readouterr()
        assert "alpha" in captured.out
        assert "beta" not in captured.out

    def test_start_end_filter(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)

        _insert_cycle(conn, "c1", timestamp="2025-01-10T10:00:00", theoretical_pnl=1.0, actual_pnl=0.5)
        _insert_cycle(conn, "c2", timestamp="2025-01-15T10:00:00", theoretical_pnl=2.0, actual_pnl=1.0)
        _insert_cycle(conn, "c3", timestamp="2025-01-20T10:00:00", theoretical_pnl=3.0, actual_pnl=1.5)
        conn.close()

        # Only cycles on 2025-01-15
        args = _make_args(start="20250115", end="20250115")
        result = _cmd_execution_report(args, config)
        assert result == 0

        captured = capsys.readouterr()
        assert "2025-01-15" in captured.out
        assert "2025-01-10" not in captured.out
        assert "2025-01-20" not in captured.out

    def test_zero_rows_returns_0(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)
        conn.close()

        args = _make_args()
        result = _cmd_execution_report(args, config)
        assert result == 0

    def test_malformed_json_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)

        _insert_cycle(
            conn,
            "c-bad-json",
            submitted_orders_json="NOT VALID JSON{{{",
            actual_fills_json="ALSO BAD",
            theoretical_pnl=1.0,
            actual_pnl=0.5,
        )
        conn.close()

        args = _make_args()
        result = _cmd_execution_report(args, config)
        assert result == 0

        assert any("Malformed" in record.message for record in caplog.records)


# ===========================================================================
# D) Summary Mode Tests
# ===========================================================================


class TestExecutionReportSummary:
    """Tests for the --summary aggregate mode."""

    def test_summary_output(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)

        orders_1 = json.dumps([{"symbol": "AAPL", "parent_id": None}])
        fills_1 = json.dumps([{"symbol": "AAPL", "filled_qty": 10}])

        _insert_cycle(
            conn,
            "c1",
            status="complete",
            submitted_orders_json=orders_1,
            actual_fills_json=fills_1,
            theoretical_pnl=10.0,
            actual_pnl=9.0,
            slippage_bps=5.0,
        )
        _insert_cycle(
            conn,
            "c2",
            status="partial",
            submitted_orders_json=orders_1,
            actual_fills_json=fills_1,
            theoretical_pnl=20.0,
            actual_pnl=18.0,
            slippage_bps=3.0,
        )
        _insert_cycle(
            conn,
            "c3",
            status="pending",
            submitted_orders_json=orders_1,
            actual_fills_json=None,
            theoretical_pnl=None,
            actual_pnl=None,
            slippage_bps=None,
        )
        conn.close()

        args = _make_args(summary=True)
        result = _cmd_execution_report(args, config)
        assert result == 0

        captured = capsys.readouterr()
        assert "Total cycles:" in captured.out
        assert "3" in captured.out
        assert "Fill rate:" in captured.out
        assert "Mean slippage" in captured.out
        assert "Unfinalized cycles:" in captured.out

    def test_summary_correct_aggregates(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)

        # Two complete cycles with known slippage values
        _insert_cycle(conn, "c1", status="complete", slippage_bps=4.0, theoretical_pnl=10.0, actual_pnl=9.0)
        _insert_cycle(conn, "c2", status="complete", slippage_bps=6.0, theoretical_pnl=20.0, actual_pnl=18.0)
        conn.close()

        args = _make_args(summary=True)
        result = _cmd_execution_report(args, config)
        assert result == 0

        captured = capsys.readouterr()
        # Mean slippage = (4.0 + 6.0) / 2 = 5.0
        assert "5.0000" in captured.out
        # Median slippage = (4.0 + 6.0) / 2 = 5.0
        assert "Median slippage" in captured.out
        # Fill rate = 2 complete / 2 total = 100%
        assert "100.00%" in captured.out


# ===========================================================================
# E) Finalize Validation Tests
# ===========================================================================


class TestFinalizeValidation:
    """Tests for --finalize input validation."""

    def test_finalize_without_date_returns_1(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)
        # Need at least one row so we don't hit "no rows" first
        _insert_cycle(conn, "c1", status="pending")
        conn.close()

        args = _make_args(finalize=True, date=None)
        result = _cmd_execution_report(args, config)
        assert result == 1

    def test_date_future_returns_1(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)
        _insert_cycle(conn, "c1", status="pending")
        conn.close()

        future = (datetime.now(tz=UTC) + timedelta(days=30)).strftime("%Y%m%d")
        args = _make_args(finalize=True, date=future)
        result = _cmd_execution_report(args, config)
        assert result == 1

    def test_date_invalid_format_returns_1(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)
        _insert_cycle(conn, "c1", status="pending")
        conn.close()

        args = _make_args(finalize=True, date="2025-01-15")
        result = _cmd_execution_report(args, config)
        assert result == 1


# ===========================================================================
# F) Finalize Mode Tests
# ===========================================================================


class TestFinalizeMode:
    """Tests for --finalize mode with mocked ResearchClient + ParquetStore."""

    @patch(f"{_CMDS_REG}.ParquetStore")
    @patch(f"{_CMDS_REG}.RequestIdDispenser")
    def test_tws_failure_parquet_fallback(
        self,
        mock_dispenser_cls: MagicMock,
        mock_store_cls: MagicMock,
        tmp_path: Path,
    ) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)

        # Insert a pending cycle with orders
        orders_json = json.dumps(
            [
                {"symbol": "AAPL", "action": "BUY", "quantity": 10, "limit_price": 150.0, "parent_id": None},
            ]
        )
        _insert_cycle(conn, "c1", status="pending", timestamp="2025-01-15T10:00:00", submitted_orders_json=orders_json)
        _insert_order(conn, 1001, "c1", symbol="AAPL", action="BUY", quantity=10, limit_price=150.0)

        # Position with nonzero qty
        conn.execute(
            "INSERT INTO strategy_positions (strategy_name, symbol, side, quantity, "
            "avg_entry_price, entry_time, last_update_time) "
            "VALUES ('test_strat', 'AAPL', 'LONG', 10, 150.0, datetime('now'), datetime('now'))",
        )
        conn.commit()
        conn.close()

        # Mock ParquetStore to return a valid DataFrame
        mock_store = MagicMock()
        idx = pd.DatetimeIndex([datetime(2025, 1, 15, tzinfo=UTC)], name="timestamp")
        df = pd.DataFrame(
            {"open": [149.0], "high": [151.0], "low": [148.0], "close": [150.50], "volume": [1000.0]},
            index=idx,
        )
        mock_store.read.return_value = df
        mock_store_cls.return_value = mock_store

        # Make ResearchClient connection fail
        with patch("src.data.research_client.ResearchClient") as mock_client_cls:
            from src.core.errors import IBKRConnectionError

            mock_client_cls.return_value.connect.side_effect = IBKRConnectionError("No TWS")

            args = _make_args(finalize=True, date="20250115")
            # Use a date that's not in the future for the validation
            result = _cmd_execution_report(args, config)

        assert result == 0
        # Verify ParquetStore was used
        mock_store.read.assert_called()

    @patch(f"{_CMDS_REG}.ParquetStore")
    @patch(f"{_CMDS_REG}.RequestIdDispenser")
    def test_staleness_detection(
        self,
        mock_dispenser_cls: MagicMock,
        mock_store_cls: MagicMock,
        tmp_path: Path,
    ) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)

        orders_json = json.dumps(
            [
                {"symbol": "MSFT", "action": "SELL", "quantity": 5, "limit_price": 400.0, "parent_id": None},
            ]
        )
        _insert_cycle(
            conn, "c-stale", status="pending", timestamp="2025-01-20T10:00:00", submitted_orders_json=orders_json
        )
        _insert_order(conn, 2001, "c-stale", symbol="MSFT", action="SELL", quantity=5, limit_price=400.0)

        conn.execute(
            "INSERT INTO strategy_positions (strategy_name, symbol, side, quantity, "
            "avg_entry_price, entry_time, last_update_time) "
            "VALUES ('test_strat', 'MSFT', 'SHORT', 5, 400.0, datetime('now'), datetime('now'))",
        )
        conn.commit()
        conn.close()

        # ParquetStore returns old data — stale
        mock_store = MagicMock()
        old_date = pd.DatetimeIndex([datetime(2025, 1, 10, tzinfo=UTC)], name="timestamp")
        df = pd.DataFrame(
            {"open": [398.0], "high": [401.0], "low": [397.0], "close": [399.0], "volume": [500.0]},
            index=old_date,
        )
        mock_store.read.return_value = df
        mock_store_cls.return_value = mock_store

        with patch("src.data.research_client.ResearchClient") as mock_client_cls:
            from src.core.errors import IBKRConnectionError

            mock_client_cls.return_value.connect.side_effect = IBKRConnectionError("No TWS")

            args = _make_args(finalize=True, date="20250120")
            result = _cmd_execution_report(args, config)

        assert result == 0

        # Verify first_stale_at was set
        verify_conn = sqlite3.connect(str(db_path))
        row = verify_conn.execute(
            "SELECT first_stale_at, price_source FROM rebalance_cycles WHERE rebalance_id = 'c-stale'"
        ).fetchone()
        verify_conn.close()

        assert row is not None
        assert row[0] is not None  # first_stale_at was set
        assert row[1] == "parquet_stale"


# ===========================================================================
# G) Auto-Repair Tests
# ===========================================================================


class TestAutoRepair:
    """Tests for _auto_repair_stale_cycles."""

    @patch(f"{_CMDS_DATA}.ParquetStore")
    def test_stale_cycles_repaired(self, mock_store_cls: MagicMock, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)

        # Create a stale cycle with entry orders
        orders_json = json.dumps(
            [
                {"symbol": "AAPL", "action": "BUY", "quantity": 10, "limit_price": 150.0, "parent_id": None},
            ]
        )
        _insert_cycle(
            conn,
            "stale-1",
            status="complete",
            timestamp="2025-01-15T10:00:00",
            submitted_orders_json=orders_json,
            theoretical_pnl=5.0,
            actual_pnl=4.0,
            slippage_bps=3.0,
            price_source="parquet_stale",
            first_stale_at="2025-01-15T12:00:00",
        )
        # Need matching order_audit entry for finalize_cycle_pnl to work
        _insert_order(
            conn,
            3001,
            "stale-1",
            symbol="AAPL",
            action="BUY",
            quantity=10,
            limit_price=150.0,
            filled_qty=10,
            avg_fill_price=150.05,
        )
        conn.close()

        # Mock ParquetStore with fresh data
        mock_store = MagicMock()
        idx = pd.DatetimeIndex(
            [
                datetime(2025, 1, 14, tzinfo=UTC),
                datetime(2025, 1, 15, tzinfo=UTC),
            ],
            name="timestamp",
        )
        df = pd.DataFrame(
            {
                "open": [149.0, 150.0],
                "high": [151.0, 152.0],
                "low": [148.0, 149.0],
                "close": [150.0, 151.0],
                "volume": [1000.0, 1100.0],
            },
            index=idx,
        )
        mock_store.read.return_value = df
        mock_store_cls.return_value = mock_store

        _auto_repair_stale_cycles(config)

        # Verify price_source changed to "parquet" (re-finalized with fresh data)
        verify_conn = sqlite3.connect(str(db_path))
        row = verify_conn.execute(
            "SELECT price_source, first_stale_at, theoretical_pnl FROM rebalance_cycles WHERE rebalance_id = 'stale-1'"
        ).fetchone()
        verify_conn.close()

        assert row is not None
        # Price source updated by finalize_cycle_pnl to 'parquet'
        assert row[0] == "parquet"
        # first_stale_at preserved (finalize_cycle_pnl doesn't touch it)
        assert row[1] == "2025-01-15T12:00:00"

    def test_no_stale_cycles_noop(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)
        _insert_cycle(conn, "c1", status="complete", price_source="tws", theoretical_pnl=5.0, actual_pnl=4.0)
        conn.close()

        # Should not raise or crash
        _auto_repair_stale_cycles(config)

    def test_db_missing_silent_return(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        # DB doesn't exist — should return silently
        _auto_repair_stale_cycles(config)


# ===========================================================================
# G-2) Auto-Repair Sec-Type Fallback Tests
# ===========================================================================


class TestAutoRepairSecTypeFallback:
    """Tests for sec_type fallback loop in _auto_repair_stale_cycles."""

    @patch(f"{_CMDS_DATA}.ParquetStore")
    def test_non_stk_symbol_uses_fallback(self, mock_store_cls: MagicMock, tmp_path: Path) -> None:
        """ParquetStore.read returns None for STK but a valid DataFrame for FUT; cycle is re-finalized."""
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)

        orders_json = json.dumps(
            [
                {"symbol": "ES", "action": "BUY", "quantity": 1, "limit_price": 5000.0, "parent_id": None},
            ]
        )
        _insert_cycle(
            conn,
            "stale-fut",
            status="complete",
            timestamp="2025-01-15T10:00:00",
            submitted_orders_json=orders_json,
            theoretical_pnl=50.0,
            actual_pnl=45.0,
            slippage_bps=2.0,
            price_source="parquet_stale",
            first_stale_at="2025-01-15T12:00:00",
        )
        _insert_order(
            conn,
            6001,
            "stale-fut",
            symbol="ES",
            action="BUY",
            quantity=1,
            limit_price=5000.0,
            filled_qty=1,
            avg_fill_price=5000.25,
        )
        conn.close()

        # Mock ParquetStore: STK returns None, FUT returns valid data
        mock_store = MagicMock()
        idx = pd.DatetimeIndex(
            [datetime(2025, 1, 15, tzinfo=UTC)],
            name="timestamp",
        )
        fut_df = pd.DataFrame(
            {
                "open": [4990.0],
                "high": [5010.0],
                "low": [4985.0],
                "close": [5005.0],
                "volume": [500.0],
            },
            index=idx,
        )

        def _read_side_effect(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame | None:
            if symbol == "ES" and sec_type == "FUT" and bar_size == "1 day":
                return fut_df
            return None

        mock_store.read.side_effect = _read_side_effect
        mock_store_cls.return_value = mock_store

        _auto_repair_stale_cycles(config)

        # Verify store.read was called with FUT (after STK returned None)
        call_args_list = mock_store.read.call_args_list
        stk_call = any(c.args == ("ES", "STK", "1 day") for c in call_args_list)
        fut_call = any(c.args == ("ES", "FUT", "1 day") for c in call_args_list)
        assert stk_call, "Expected store.read to be called with STK first"
        assert fut_call, "Expected store.read to fall back to FUT"

        # Verify the cycle was re-finalized (price_source changed from parquet_stale to parquet)
        verify_conn = sqlite3.connect(str(db_path))
        row = verify_conn.execute(
            "SELECT price_source, first_stale_at FROM rebalance_cycles WHERE rebalance_id = 'stale-fut'"
        ).fetchone()
        verify_conn.close()

        assert row is not None
        assert row[0] == "parquet"
        assert row[1] == "2025-01-15T12:00:00"  # first_stale_at preserved


# ===========================================================================
# H) Property Tests
# ===========================================================================


class TestPropertyFirstStaleAtPreserved:
    """Property 11: first_stale_at is preserved after auto-repair."""

    @patch(f"{_CMDS_DATA}.ParquetStore")
    def test_property_11_first_stale_at_preserved(self, mock_store_cls: MagicMock, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)

        original_stale_at = "2025-01-15T08:00:00+00:00"
        orders_json = json.dumps(
            [
                {"symbol": "GOOG", "action": "BUY", "quantity": 5, "limit_price": 170.0, "parent_id": None},
            ]
        )
        _insert_cycle(
            conn,
            "prop11",
            status="complete",
            timestamp="2025-01-15T10:00:00",
            submitted_orders_json=orders_json,
            theoretical_pnl=2.0,
            actual_pnl=1.5,
            slippage_bps=1.0,
            price_source="parquet_stale",
            first_stale_at=original_stale_at,
        )
        _insert_order(
            conn,
            5001,
            "prop11",
            symbol="GOOG",
            action="BUY",
            quantity=5,
            limit_price=170.0,
            filled_qty=5,
            avg_fill_price=170.10,
        )
        conn.close()

        mock_store = MagicMock()
        idx = pd.DatetimeIndex([datetime(2025, 1, 15, tzinfo=UTC)], name="timestamp")
        df = pd.DataFrame(
            {"open": [169.0], "high": [171.0], "low": [168.0], "close": [170.50], "volume": [800.0]},
            index=idx,
        )
        mock_store.read.return_value = df
        mock_store_cls.return_value = mock_store

        _auto_repair_stale_cycles(config)

        verify_conn = sqlite3.connect(str(db_path))
        row = verify_conn.execute(
            "SELECT first_stale_at FROM rebalance_cycles WHERE rebalance_id = 'prop11'"
        ).fetchone()
        verify_conn.close()

        assert row is not None
        assert row[0] == original_stale_at


class TestPropertySQLInjectionSafety:
    """Property 13: SQL metacharacters in --strategy/--start/--end execute safely."""

    def test_property_13_sql_injection_safety(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        db_path = Path(config.storage.live_state_db)
        conn = _create_db(db_path)
        _insert_cycle(conn, "c1", strategy_name="safe_strat", theoretical_pnl=1.0, actual_pnl=0.5)
        conn.close()

        # SQL injection attempts — all should execute safely (return 0 with no crash)
        malicious_inputs = [
            "'; DROP TABLE rebalance_cycles; --",
            "' OR '1'='1",
            "Robert'); DROP TABLE order_audit;--",
            "1; SELECT * FROM sqlite_master",
        ]

        for payload in malicious_inputs:
            args = _make_args(strategy=payload)
            result = _cmd_execution_report(args, config)
            # Should return 0 (no matching rows for injected strategy name) — not crash
            assert result == 0

        # Verify the table still exists and data is intact
        verify_conn = sqlite3.connect(str(db_path))
        count = verify_conn.execute("SELECT COUNT(*) FROM rebalance_cycles").fetchone()[0]
        verify_conn.close()
        assert count == 1  # Original row still there


# ===========================================================================
# I) Import Verification for TheoreticalPerformanceMonitor in __init__
# ===========================================================================


class TestTheoreticalMonitorExport:
    """Verify TheoreticalPerformanceMonitor is exported from src.execution."""

    def test_import_succeeds(self) -> None:
        from src.execution import TheoreticalPerformanceMonitor

        assert TheoreticalPerformanceMonitor is not None

    def test_in_all(self) -> None:
        import src.execution

        assert "TheoreticalPerformanceMonitor" in src.execution.__all__

    def test_all_alphabetically_sorted(self) -> None:
        import src.execution

        assert src.execution.__all__ == sorted(src.execution.__all__)

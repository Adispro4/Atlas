"""Unit tests for SIMULATION_TRADE_DTYPE and converter functions (Feature 9.7)."""

from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError

from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE
from src.backtest.portfolio_simulator import (
    SIMULATION_TRADE_DTYPE,
    SimulationConfig,
    SimulationResult,
    to_trade_analysis_input,
    to_trade_pnls,
    to_trade_records,
)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_sample_trade(  # noqa: PLR0913  # test factory: 1 kwarg per SIMULATION_TRADE_DTYPE field
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    side: str = "LONG",
    entry_bar: int = 5,
    exit_bar: int = 10,
    entry_price: float = 100.0,
    exit_price: float = 110.0,
    quantity: float = 10.0,
    pnl: float = 95.0,
    return_pct: float = 9.5,
    duration_bars: int = 5,
    ranking_score: float = 0.85,
    sizing_rule: str = "fixed_fractional",
    capital_at_entry: float = 50000.0,
    fill_model: str = "NEXT_OPEN",
    exit_type: str = "stop",
    commission: float = 5.0,
    slippage_cost: float = 2.0,
) -> np.ndarray:
    """Create a single-element SIMULATION_TRADE_DTYPE array."""
    arr = np.empty(1, dtype=SIMULATION_TRADE_DTYPE)
    arr[0] = (
        strategy_name,
        symbol,
        side,
        entry_bar,
        exit_bar,
        entry_price,
        exit_price,
        quantity,
        pnl,
        return_pct,
        duration_bars,
        ranking_score,
        sizing_rule,
        capital_at_entry,
        fill_model,
        exit_type,
        commission,
        slippage_cost,
    )
    return arr


def _make_multi_trade_array(n: int = 3) -> np.ndarray:
    """Create an n-element SIMULATION_TRADE_DTYPE array with varying data."""
    arr = np.empty(n, dtype=SIMULATION_TRADE_DTYPE)
    for i in range(n):
        arr[i] = (
            f"strat_{i}",
            f"SYM{i}",
            "LONG" if i % 2 == 0 else "SHORT",
            i * 5,
            i * 5 + 3,
            100.0 + i * 10,
            105.0 + i * 10,
            float(10 + i),
            float(50 * ((-1) ** i)),  # alternating +/-
            float(5 * ((-1) ** i)),
            3,
            0.5 + i * 0.1,
            "atr_scaled",
            50000.0,
            "NEXT_OPEN",
            "stop" if i % 2 == 0 else "limit",
            2.0 + i,
            1.0 + i * 0.5,
        )
    return arr


# ═══════════════════════════════════════════════════════════════════════════════
# SIMULATION_TRADE_DTYPE tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestSimulationTradeDtype:
    """Tests for SIMULATION_TRADE_DTYPE structured array."""

    def test_has_18_fields(self) -> None:
        assert len(SIMULATION_TRADE_DTYPE.names) == 18

    def test_field_names_match_design(self) -> None:
        expected = [
            "strategy_name",
            "symbol",
            "side",
            "entry_bar",
            "exit_bar",
            "entry_price",
            "exit_price",
            "quantity",
            "pnl",
            "return_pct",
            "duration_bars",
            "ranking_score",
            "sizing_rule",
            "capital_at_entry",
            "fill_model",
            "exit_type",
            "commission",
            "slippage_cost",
        ]
        assert list(SIMULATION_TRADE_DTYPE.names) == expected

    def test_string_field_dtypes(self) -> None:
        """String fields use fixed-width Unicode."""
        assert SIMULATION_TRADE_DTYPE["strategy_name"] == np.dtype("U64")
        assert SIMULATION_TRADE_DTYPE["symbol"] == np.dtype("U16")
        assert SIMULATION_TRADE_DTYPE["side"] == np.dtype("U5")
        assert SIMULATION_TRADE_DTYPE["sizing_rule"] == np.dtype("U20")
        assert SIMULATION_TRADE_DTYPE["fill_model"] == np.dtype("U10")
        assert SIMULATION_TRADE_DTYPE["exit_type"] == np.dtype("U12")

    def test_numeric_field_dtypes(self) -> None:
        """Numeric fields use correct dtypes."""
        assert SIMULATION_TRADE_DTYPE["entry_bar"] == np.dtype(np.int64)
        assert SIMULATION_TRADE_DTYPE["exit_bar"] == np.dtype(np.int64)
        assert SIMULATION_TRADE_DTYPE["entry_price"] == np.dtype(np.float64)
        assert SIMULATION_TRADE_DTYPE["exit_price"] == np.dtype(np.float64)
        assert SIMULATION_TRADE_DTYPE["quantity"] == np.dtype(np.float64)
        assert SIMULATION_TRADE_DTYPE["pnl"] == np.dtype(np.float64)
        assert SIMULATION_TRADE_DTYPE["return_pct"] == np.dtype(np.float64)
        assert SIMULATION_TRADE_DTYPE["duration_bars"] == np.dtype(np.int64)
        assert SIMULATION_TRADE_DTYPE["ranking_score"] == np.dtype(np.float64)
        assert SIMULATION_TRADE_DTYPE["capital_at_entry"] == np.dtype(np.float64)
        assert SIMULATION_TRADE_DTYPE["commission"] == np.dtype(np.float64)
        assert SIMULATION_TRADE_DTYPE["slippage_cost"] == np.dtype(np.float64)

    def test_can_create_array(self) -> None:
        """Structured array creation works with all 18 fields."""
        arr = _make_sample_trade()
        assert arr.dtype == SIMULATION_TRADE_DTYPE
        assert len(arr) == 1
        assert str(arr[0]["strategy_name"]) == "test_strat"
        assert arr[0]["pnl"] == 95.0


# ═══════════════════════════════════════════════════════════════════════════════
# to_trade_records() tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestToTradeRecords:
    """Tests for to_trade_records() converter."""

    def test_extracts_7_fields(self) -> None:
        """Extracts correct 7 fields into TRADE_RECORD_DTYPE."""
        sim = _make_sample_trade(
            entry_bar=5,
            exit_bar=10,
            entry_price=100.0,
            exit_price=110.0,
            pnl=95.0,
            return_pct=9.5,
            duration_bars=5,
        )
        result = to_trade_records(sim)
        assert result.dtype == TRADE_RECORD_DTYPE
        assert len(result) == 1
        assert result[0]["entry_bar"] == 5
        assert result[0]["exit_bar"] == 10
        assert result[0]["entry_price"] == 100.0
        assert result[0]["exit_price"] == 110.0
        assert result[0]["pnl"] == 95.0
        assert result[0]["return_pct"] == 9.5
        assert result[0]["duration_bars"] == 5

    def test_multi_trade_conversion(self) -> None:
        """Multiple trades convert correctly."""
        sim = _make_multi_trade_array(3)
        result = to_trade_records(sim)
        assert result.dtype == TRADE_RECORD_DTYPE
        assert len(result) == 3

    def test_empty_input(self) -> None:
        """Zero trades returns empty array of correct dtype (Req 10.6)."""
        sim = np.empty(0, dtype=SIMULATION_TRADE_DTYPE)
        result = to_trade_records(sim)
        assert result.dtype == TRADE_RECORD_DTYPE
        assert len(result) == 0

    def test_compatible_with_adapt_from_numpy_dtype(self) -> None:
        """Output dtype matches TRADE_RECORD_DTYPE exactly."""
        sim = _make_sample_trade()
        result = to_trade_records(sim)
        assert result.dtype == TRADE_RECORD_DTYPE
        # Verify all 7 field names present
        assert set(result.dtype.names) == {
            "entry_bar",
            "exit_bar",
            "entry_price",
            "exit_price",
            "pnl",
            "return_pct",
            "duration_bars",
        }


# ═══════════════════════════════════════════════════════════════════════════════
# to_trade_pnls() tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestToTradePnls:
    """Tests for to_trade_pnls() converter."""

    def test_extracts_1d_pnl_array(self) -> None:
        sim = _make_multi_trade_array(3)
        result = to_trade_pnls(sim)
        assert result.dtype == np.float64
        assert result.ndim == 1
        assert len(result) == 3
        # Verify values match input
        for i in range(3):
            assert result[i] == sim[i]["pnl"]

    def test_empty_input(self) -> None:
        sim = np.empty(0, dtype=SIMULATION_TRADE_DTYPE)
        result = to_trade_pnls(sim)
        assert result.dtype == np.float64
        assert len(result) == 0


# ═══════════════════════════════════════════════════════════════════════════════
# to_trade_analysis_input() tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestToTradeAnalysisInput:
    """Tests for to_trade_analysis_input() converter."""

    def test_returns_correct_tuple_shape(self) -> None:
        sim = _make_multi_trade_array(3)
        close_prices = np.array([100.0, 101.0, 102.0], dtype=np.float64)
        records, sides, prices = to_trade_analysis_input(sim, close_prices)

        assert records.dtype == TRADE_RECORD_DTYPE
        assert len(records) == 3
        assert len(sides) == 3
        assert all(isinstance(s, str) for s in sides)
        np.testing.assert_array_equal(prices, close_prices)

    def test_sides_extracted_correctly(self) -> None:
        sim = _make_multi_trade_array(3)
        _, sides, _ = to_trade_analysis_input(sim, np.zeros(3, dtype=np.float64))
        assert sides[0] == "LONG"
        assert sides[1] == "SHORT"
        assert sides[2] == "LONG"

    def test_empty_input(self) -> None:
        sim = np.empty(0, dtype=SIMULATION_TRADE_DTYPE)
        close_prices = np.array([100.0], dtype=np.float64)
        records, sides, prices = to_trade_analysis_input(sim, close_prices)

        assert records.dtype == TRADE_RECORD_DTYPE
        assert len(records) == 0
        assert sides == []
        np.testing.assert_array_equal(prices, close_prices)


# ═══════════════════════════════════════════════════════════════════════════════
# SimulationResult tests
# ═══════════════════════════════════════════════════════════════════════════════


def _make_minimal_result(**overrides: object) -> SimulationResult:
    """Create a minimal SimulationResult for testing."""
    from src.backtest.portfolio_simulator import IndicatorCondition, IndicatorRef

    defaults: dict[str, object] = {
        "run_id": "test-uuid-1234",
        "label": "test_run",
        "strategies": [
            SimulationConfig(
                name="test_strat",
                entry_setup=[
                    IndicatorCondition(
                        left=IndicatorRef(indicator="sma", params={"period": 10}),
                        right=IndicatorRef(indicator="sma", params={"period": 30}),
                        rule="cross_above",
                    )
                ],
            )
        ],
        "symbols": ["AAPL"],
        "bar_size": "5 mins",
        "sec_type": "STK",
        "start_date": "20220101",
        "end_date": "20231231",
        "initial_capital": 100000.0,
        "final_equity": 105000.0,
        "num_bars": 1000,
        "num_trades": 5,
        "equity_curve": [100000.0, 101000.0, 105000.0],
        "metrics": {"sharpe": 1.5, "max_drawdown": -0.05},
        "per_strategy_metrics": {"test_strat": {"sharpe": 1.5}},
        "trade_records_list": [{"pnl": 500.0, "symbol": "AAPL"}],
        "started_at": "2024-01-01T00:00:00Z",
        "completed_at": "2024-01-01T00:01:00Z",
        "duration_seconds": 60.0,
        "persisted": True,
        "status": "completed",
        "error_message": None,
    }
    defaults.update(overrides)
    return SimulationResult(**defaults)  # type: ignore[arg-type]


class TestSimulationResult:
    """Tests for SimulationResult Pydantic model."""

    def test_valid_construction(self) -> None:
        result = _make_minimal_result()
        assert result.run_id == "test-uuid-1234"
        assert result.status == "completed"
        assert result.error_message is None

    def test_frozen_immutability(self) -> None:
        result = _make_minimal_result()
        with pytest.raises(ValidationError):
            result.status = "error"  # type: ignore[misc]

    def test_equity_curve_array_property(self) -> None:
        result = _make_minimal_result(equity_curve=[100.0, 200.0, 300.0])
        arr = result.equity_curve_array
        assert arr.dtype == np.float64
        assert len(arr) == 3
        np.testing.assert_array_equal(arr, [100.0, 200.0, 300.0])

    def test_trade_pnls_array_property(self) -> None:
        result = _make_minimal_result(
            trade_records_list=[
                {"pnl": 100.0, "symbol": "A"},
                {"pnl": -50.0, "symbol": "B"},
                {"pnl": 200.0, "symbol": "C"},
            ],
            num_trades=3,
        )
        arr = result.trade_pnls_array
        assert arr.dtype == np.float64
        assert len(arr) == 3
        np.testing.assert_array_equal(arr, [100.0, -50.0, 200.0])

    def test_empty_equity_curve(self) -> None:
        result = _make_minimal_result(equity_curve=[], num_bars=0)
        arr = result.equity_curve_array
        assert len(arr) == 0
        assert arr.dtype == np.float64

    def test_empty_trade_records(self) -> None:
        result = _make_minimal_result(trade_records_list=[], num_trades=0)
        arr = result.trade_pnls_array
        assert len(arr) == 0
        assert arr.dtype == np.float64

    def test_error_result(self) -> None:
        result = _make_minimal_result(
            status="error",
            error_message="Data not found",
            final_equity=0.0,
            num_trades=0,
            equity_curve=[],
            trade_records_list=[],
            metrics={},
            per_strategy_metrics={},
        )
        assert result.status == "error"
        assert result.error_message == "Data not found"

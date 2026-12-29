"""Integration test: full WFA flow with fixture data (Feature 9.4, BT-08).

Validates end-to-end: run() → persistence → JSON export → report generation.
Uses synthetic data and a mock adapter to avoid real Parquet/strategy deps.
"""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import numpy as np
import pandas as pd

from src.backtest.parameter_sweep import ParameterSpace
from src.backtest.vectorbt_screener import VectorbtAdapter
from src.backtest.walk_forward import WalkForwardAnalyzer, WalkForwardResult


if TYPE_CHECKING:
    from pathlib import Path


class _FakeParamRange:
    """Minimal fake for ParamRange.generate_values()."""

    def __init__(self, values: list[float]) -> None:
        self._values = values

    def generate_values(self) -> list[float]:
        return self._values


def _make_fixture_df(n_bars: int = 500) -> pd.DataFrame:
    """Build a synthetic OHLCV DataFrame with UTC DatetimeIndex."""
    rng = np.random.default_rng(42)
    close = 100.0 + np.cumsum(rng.normal(0, 0.5, n_bars))
    close = np.maximum(close, 10.0)
    return pd.DataFrame(
        {
            "open": close - rng.uniform(0, 0.5, n_bars),
            "high": close + rng.uniform(0, 1.0, n_bars),
            "low": close - rng.uniform(0, 1.0, n_bars),
            "close": close,
            "volume": rng.uniform(1000, 5000, n_bars),
        },
        index=pd.date_range("2022-01-01", periods=n_bars, freq="h", tz="UTC"),
    )


def _make_strategy_class() -> type:
    """Build a strategy class with a ParameterSpace mock."""
    cls = type("IntegTestStrat", (), {"name": "integ_test_strat", "min_warmup_bars": 5})
    ps = MagicMock(spec=ParameterSpace)
    ps.parameters = {"fast": _FakeParamRange([10.0, 20.0])}
    ps.indicators = []
    ps.entry_rule = MagicMock()
    ps.exit_rule = MagicMock()
    ps.short_entry_rule = None
    ps.short_exit_rule = None
    cls.parameter_space = ps  # type: ignore[attr-defined]
    return cls


def _make_mock_adapter(n_combos: int, n_bars: int) -> VectorbtAdapter:
    """Build a mock VectorbtAdapter with deterministic returns."""
    adapter = MagicMock(spec=VectorbtAdapter)
    equity = np.empty((n_bars, n_combos), dtype=np.float64)
    pnls_list: list[np.ndarray] = []
    records_list: list[np.ndarray] = []

    for col in range(n_combos):
        daily_return = 1.0 + 0.001 * (col + 1)
        curve = 100_000.0 * np.cumprod(np.full(n_bars, daily_return))
        equity[:, col] = curve
        pnls_list.append(np.array([10.0 * (col + 1), -5.0], dtype=np.float64))
        records_list.append(np.empty(0, dtype=np.float64))

    adapter.execute_vectorized.return_value = (equity, pnls_list, records_list)
    return adapter


class TestWalkForwardIntegration:
    """Full end-to-end WFA integration test with fixture data."""

    def test_full_flow(self, tmp_path: Path) -> None:
        """Invoke run() → verify result, persistence, JSON export, report."""
        import src.backtest.walk_forward as wf_module

        db_path = tmp_path / "test_registry.sqlite"
        output_dir = tmp_path / "output"

        mock_config = MagicMock()
        mock_config.backtest.default_slippage_bps = 2
        mock_config.backtest.transaction_costs = {}

        analyzer = WalkForwardAnalyzer(
            system_config=mock_config,
            registry_db_path=db_path,
            output_dir=output_dir,
        )

        # Patch adapter and param grid
        adapter = _make_mock_adapter(n_combos=2, n_bars=100)
        analyzer._build_adapter = lambda sec_type: adapter  # type: ignore[method-assign]
        original_build = wf_module.build_param_grid
        wf_module.build_param_grid = lambda s, m: [{"fast": 10.0}, {"fast": 20.0}]  # type: ignore[assignment]

        try:
            df = _make_fixture_df(n_bars=500)
            cls = _make_strategy_class()

            result = analyzer.run(
                cls,
                df,
                "AAPL",
                "5 mins",
                is_bars=200,
                oos_bars=50,
                mode="rolling",
                export_json=True,
                generate_report=True,
            )

            # ── Verify result structure ───────────────────────────────────
            assert isinstance(result, WalkForwardResult)
            assert result.strategy_name == "integ_test_strat"
            assert result.symbol == "AAPL"
            assert result.n_windows_completed > 0
            assert result.wfe is not None or result.wfe_interpretation == "indeterminate"
            assert len(result.per_window_results) > 0
            assert result.parameter_drift is not None
            assert "fast" in result.parameter_drift

            # ── Verify combined OOS curve ─────────────────────────────────
            assert len(result.combined_oos_equity_curve) > 0

            # ── Verify persistence ────────────────────────────────────────
            assert result.persisted is True
            conn = sqlite3.connect(str(db_path))
            rows = conn.execute(
                "SELECT * FROM walk_forward_results WHERE strategy_name = ?", ("integ_test_strat",)
            ).fetchall()
            conn.close()
            assert len(rows) == 1

            # ── Verify JSON export ────────────────────────────────────────
            json_path = output_dir / "walk_forward" / "integ_test_strat" / "AAPL" / f"{result.wfa_id}.json"
            assert json_path.exists()
            parsed = json.loads(json_path.read_text(encoding="utf-8"))
            assert parsed["strategy_name"] == "integ_test_strat"

            # ── Verify report file ────────────────────────────────────────
            report_path = output_dir / "walk_forward" / "integ_test_strat" / "AAPL" / f"{result.wfa_id}_report.md"
            assert report_path.exists()
            report_text = report_path.read_text(encoding="utf-8")
            assert "Walk-Forward Analysis" in report_text
            assert "integ_test_strat" in report_text

            # ── Verify report in model ────────────────────────────────────
            assert result.report_markdown is not None
            assert "Walk-Forward Analysis" in result.report_markdown

            # ── Verify determinism ────────────────────────────────────────
            # Reset adapter call state
            adapter.execute_vectorized.reset_mock()
            adapter.execute_vectorized.return_value = _make_mock_adapter(
                n_combos=2, n_bars=100
            ).execute_vectorized.return_value

            result2 = analyzer.run(
                cls,
                df,
                "AAPL",
                "5 mins",
                is_bars=200,
                oos_bars=50,
                mode="rolling",
                export_json=False,
                generate_report=False,
            )

            # WFE and per-window metrics should match (timing fields differ)
            assert result.wfe == result2.wfe
            assert result.wfe_interpretation == result2.wfe_interpretation
            assert len(result.per_window_results) == len(result2.per_window_results)
            for wr1, wr2 in zip(result.per_window_results, result2.per_window_results, strict=False):
                assert wr1.status == wr2.status
                assert wr1.optimal_params == wr2.optimal_params

        finally:
            wf_module.build_param_grid = original_build  # type: ignore[assignment]

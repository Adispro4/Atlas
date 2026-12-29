"""Integration test: full Monte Carlo CLI flow with fixture trade data (Feature 9.3)."""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING

import numpy as np

from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE
from src.backtest.monte_carlo import MonteCarloSimulator


if TYPE_CHECKING:
    from pathlib import Path


def _create_fixture_registry(db_path: Path, strategy_name: str = "integ_strat") -> None:
    """Create a minimal strategy_registry.sqlite with a known strategy."""
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS strategies ("
        "  strategy_name TEXT PRIMARY KEY,"
        "  source_hash TEXT,"
        "  optimized_parameters TEXT,"
        "  oos_split_ratio REAL,"
        "  oos_bar_count INTEGER,"
        "  is_bar_count INTEGER,"
        "  timestamp TEXT,"
        "  status TEXT NOT NULL DEFAULT 'screened',"
        "  metrics_json TEXT NOT NULL"
        ")"
    )
    metrics = json.dumps(
        {
            "is_metrics": {"sharpe": 1.5},
            "oos_metrics": {"sharpe": 1.2},
            "data_start_date": "2021-01-01",
            "data_end_date": "2024-12-31",
            "bar_size": "5 mins",
        }
    )
    params = json.dumps({"fast_period": 10.0, "slow_period": 30.0})
    conn.execute(
        "INSERT INTO strategies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (strategy_name, "hash_abc", params, 0.3, 100, 230, "2026-01-01T00:00:00", "screened", metrics),
    )
    conn.commit()
    conn.close()


def _make_fixture_pnls() -> np.ndarray:
    """Known trade PnLs for deterministic testing."""
    return np.array([50.0, -20.0, 80.0, -10.0, 30.0, 60.0, -15.0, 45.0], dtype=np.float64)


def _make_fixture_records(pnls: np.ndarray) -> np.ndarray:
    """Build TRADE_RECORD_DTYPE array from PnLs."""
    n = len(pnls)
    records = np.empty(n, dtype=TRADE_RECORD_DTYPE)
    records["entry_bar"] = np.arange(0, n * 2, 2)
    records["exit_bar"] = np.arange(1, n * 2 + 1, 2)
    records["entry_price"] = np.full(n, 100.0)
    records["exit_price"] = 100.0 + pnls
    records["pnl"] = pnls
    records["return_pct"] = pnls / 100.0
    records["duration_bars"] = np.ones(n, dtype=np.int64)
    return records


class TestMonteCarloIntegration:
    """Full CLI-like flow: create fixtures, run simulation, verify outputs."""

    def test_full_flow_with_trade_pnls(self, tmp_path: Path) -> None:
        """Direct API call with fixture PnLs: DB persistence + charts + report."""
        db_path = tmp_path / "registry.sqlite"
        output_dir = tmp_path / "output"
        output_dir.mkdir()

        pnls = _make_fixture_pnls()
        sim = MonteCarloSimulator(registry_db_path=db_path, output_dir=output_dir)
        result = sim.run(
            trade_pnls=pnls,
            n_iterations=50,
            random_seed=42,
            strategy_name="integ_strat",
            percentiles=[5.0, 50.0, 95.0],
            ruin_thresholds_pct=[25.0, 50.0],
        )

        # ── Verify result model ───────────────────────────────────────────
        assert result.strategy_name == "integ_strat"
        assert result.method == "bootstrap"
        assert result.n_iterations == 50
        assert result.n_trades == len(pnls)
        assert result.input_mode == "trades"
        assert result.persisted is True

        # ── Verify DB row ─────────────────────────────────────────────────
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT strategy_name, method, n_iterations FROM monte_carlo_results WHERE run_id = ?",
            (result.run_id,),
        ).fetchone()
        conn.close()
        assert row is not None
        assert row[0] == "integ_strat"
        assert row[1] == "bootstrap"
        assert row[2] == 50

        # ── Verify chart files ────────────────────────────────────────────
        html_paths = [p for p in result.chart_paths if p.endswith(".html")]
        assert len(html_paths) >= 2
        for hp in html_paths:
            assert (output_dir / hp).exists()

        # ── Verify report ─────────────────────────────────────────────────
        assert result.report_path is not None
        report_full = output_dir / result.report_path
        assert report_full.exists()
        content = report_full.read_text(encoding="utf-8")
        assert "### Monte Carlo Simulation Report" in content
        assert "integ_strat" in content

    def test_determinism_same_seed(self, tmp_path: Path) -> None:
        """Two runs with same seed produce identical percentile_results."""
        pnls = _make_fixture_pnls()
        sim = MonteCarloSimulator()
        kwargs: dict[str, object] = {
            "trade_pnls": pnls,
            "n_iterations": 50,
            "random_seed": 42,
            "strategy_name": "integ_det",
            "percentiles": [5.0, 50.0, 95.0],
        }

        r1 = sim.run(**kwargs)  # type: ignore[arg-type]
        r2 = sim.run(**kwargs)  # type: ignore[arg-type]

        assert r1.percentile_results == r2.percentile_results
        assert r1.ruin_probabilities == r2.ruin_probabilities
        assert r1.summary_stats == r2.summary_stats

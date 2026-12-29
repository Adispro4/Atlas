"""Integration test: full MAE/MFE trade analysis CLI flow with fixture data.

Verifies the end-to-end path from TradeRecord construction through
excursion computation, charting, and dual-target persistence.
"""

import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE
from src.backtest.trade_analysis import (
    AggregateStats,
    TradeAnalysisResult,
    TradeAnalyzer,
    TradeRecord,
    adapt_from_numpy,
)


def _build_fixture_data(
    n_bars: int = 50,
) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    """Create synthetic OHLCV DataFrame and TRADE_RECORD_DTYPE array."""
    rng = np.random.default_rng(12345)
    close = 100.0 + np.cumsum(rng.standard_normal(n_bars) * 0.5)
    close = np.maximum(close, 1.0)
    high = close + rng.uniform(0.5, 2.0, n_bars)
    low = close - rng.uniform(0.5, 2.0, n_bars)
    low = np.maximum(low, 0.01)
    volume = rng.uniform(1000, 5000, n_bars).astype(np.float64)
    idx = pd.date_range("2024-01-02 09:30", periods=n_bars, freq="5min", tz="UTC")
    df = pd.DataFrame(
        {"open": close, "high": high, "low": low, "close": close, "volume": volume},
        index=idx,
    )

    # Build 5 trade records
    n_trades = 5
    records = np.empty(n_trades, dtype=TRADE_RECORD_DTYPE)
    for i in range(n_trades):
        eb = i * 8
        xb = eb + 5
        records[i]["entry_bar"] = eb
        records[i]["exit_bar"] = xb
        records[i]["entry_price"] = float(close[eb])
        records[i]["exit_price"] = float(close[xb])
        records[i]["pnl"] = float(close[xb] - close[eb])
        records[i]["return_pct"] = float((close[xb] - close[eb]) / close[eb])
        records[i]["duration_bars"] = 5

    return df, records, close


class TestTradeAnalysisIntegration:
    """Full integration: adapt -> analyze -> verify persistence."""

    def test_full_flow_success(self, tmp_path: Path) -> None:
        df, raw_records, close = _build_fixture_data()
        trades = adapt_from_numpy(raw_records, close, side="LONG", quantity=1.0)

        db_path = tmp_path / "registry.sqlite"
        out_dir = tmp_path / "output"
        analyzer = TradeAnalyzer(registry_db_path=db_path, output_dir=out_dir)

        result = analyzer.analyze(
            trades=trades,
            price_df=df,
            bar_size="5 mins",
            strategy_name="integ_strat",
            symbol="AAPL",
            value_mode="percent_entry",
            histogram_bins=10,
        )

        # Verify result model
        assert result.strategy_name == "integ_strat"
        assert result.symbol == "AAPL"
        assert result.total_trade_count == 5
        assert result.qualifying_trade_count >= 1

        # Verify JSON written
        json_files = list(out_dir.rglob("*.json"))
        assert len(json_files) >= 1

        # Verify JSON round-trip
        restored = TradeAnalysisResult.model_validate_json(json_files[0].read_text(encoding="utf-8"))
        assert restored.run_id == result.run_id

        # Verify SQLite row
        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute("SELECT run_id, strategy_name FROM trade_analysis_results").fetchall()
            assert len(rows) == 1
            assert rows[0][0] == result.run_id
            assert rows[0][1] == "integ_strat"
        finally:
            conn.close()

        # Verify chart files produced
        html_files = list(out_dir.rglob("*.html"))
        assert len(html_files) >= 3  # at least the 3 scatter + 2 histogram HTML files

    def test_append_only_sqlite(self, tmp_path: Path) -> None:
        """Two analyze() calls produce two distinct rows."""
        df, raw_records, close = _build_fixture_data()
        trades = adapt_from_numpy(raw_records, close, side="LONG", quantity=1.0)

        db_path = tmp_path / "registry.sqlite"
        analyzer = TradeAnalyzer(registry_db_path=db_path, output_dir=tmp_path / "out")

        r1 = analyzer.analyze(trades, df, "5 mins", "strat", "AAPL")
        r2 = analyzer.analyze(trades, df, "5 mins", "strat", "AAPL")

        assert r1.run_id != r2.run_id

        conn = sqlite3.connect(str(db_path))
        try:
            count = conn.execute("SELECT COUNT(*) FROM trade_analysis_results").fetchone()[0]
            assert count == 2
        finally:
            conn.close()

    def test_zero_qualifying_still_persists(self, tmp_path: Path) -> None:
        """Trades with all-NaN price data → zero qualifying → still writes result."""
        n = 10
        idx = pd.date_range("2024-01-02 09:30", periods=n, freq="5min", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.full(n, np.nan),
                "high": np.full(n, np.nan),
                "low": np.full(n, np.nan),
                "close": np.full(n, np.nan),
                "volume": np.zeros(n),
            },
            index=idx,
        )

        trades = [
            TradeRecord(
                entry_bar=0,
                exit_bar=5,
                entry_price=100.0,
                exit_price=105.0,
                side="LONG",
                pnl=5.0,
                quantity=1.0,
            )
        ]

        db_path = tmp_path / "reg.sqlite"
        out_dir = tmp_path / "out"
        analyzer = TradeAnalyzer(registry_db_path=db_path, output_dir=out_dir)

        result = analyzer.analyze(trades, df, "5 mins", "strat", "SPY")

        assert result.qualifying_trade_count == 0
        assert result.skipped_trade_count == 1
        assert result.excursion_records == []
        assert result.mae_stats == AggregateStats()

        # SQLite row still written
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT qualifying_trade_count FROM trade_analysis_results WHERE run_id = ?",
                (result.run_id,),
            ).fetchone()
            assert row is not None
            assert row[0] == 0
        finally:
            conn.close()

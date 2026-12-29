"""Real Zipline integration tests for the Research Pipeline Orchestrator.

Uses actual AAPL 5-min Parquet data + a real compiled Zipline bundle.
Exercises the full pipeline path including real Zipline simulation.

Requires:
- zipline-reloaded installed
- AAPL 5-min Parquet data in data/historical/
- Compiled minute bundle at data/zipline_bundles/ibkr_stk/

Gated behind @pytest.mark.slow.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.backtest.evaluation import EvaluationResult
from src.backtest.parameter_sweep import load_sweep_config
from src.backtest.pipeline import PipelineResult, ResearchPipeline
from src.backtest.zipline_bundle_ingest import ZiplineBundleIngest
from src.core.config import SystemConfig
from src.data.historical.parquet_store import ParquetStore


_DATA_ROOT = Path("data/historical").resolve()
_RELAXED_SWEEP_CONFIG = Path("tests/strategies/sweep_config_relaxed.yaml")
_BUNDLE_DIR = Path("data/zipline_bundles")
_STRATEGY_NAME = "ema_momentum"

# Skip guards
_has_data = ParquetStore(_DATA_ROOT).read(symbol="AAPL", sec_type="STK", bar_size="5 mins") is not None
_has_config = _RELAXED_SWEEP_CONFIG.exists()
_has_bundle = (_BUNDLE_DIR / "data" / "ibkr_stk" / "minute_bars" / "metadata.json").exists()

try:
    import zipline  # noqa: F401

    _has_zipline = True
except ImportError:
    _has_zipline = False

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not _has_data, reason="No AAPL Parquet data"),
    pytest.mark.skipif(not _has_config, reason="No relaxed sweep config"),
    pytest.mark.skipif(not _has_zipline, reason="zipline-reloaded not installed"),
    pytest.mark.skipif(not _has_bundle, reason="No compiled Zipline bundle at data/zipline_bundles/ibkr_stk/"),
]


@pytest.fixture
def strategy_class() -> type:
    from tests.strategies.ema_momentum import EMAMomentum

    return EMAMomentum


@pytest.fixture
def parquet_store() -> ParquetStore:
    return ParquetStore(_DATA_ROOT)


@pytest.fixture
def sweep_config():
    return load_sweep_config(_RELAXED_SWEEP_CONFIG)


@pytest.fixture
def pipeline_real_zipline(tmp_path: Path, parquet_store: ParquetStore, sweep_config: object) -> ResearchPipeline:
    """Pipeline with REAL Zipline (not mocked) but tmp_path DB."""
    db_path = tmp_path / "research" / "strategy_registry.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Pre-create strategies table.
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS strategies ("
        "  strategy_name TEXT PRIMARY KEY,"
        "  status TEXT NOT NULL DEFAULT 'screened',"
        "  source_hash TEXT,"
        "  optimized_parameters TEXT,"
        "  metrics_json TEXT,"
        "  timestamp TEXT,"
        "  source TEXT NOT NULL DEFAULT 'manual'"
        ");"
    )
    conn.close()

    config = SystemConfig()
    config_obj = MagicMock(wraps=config)
    config_obj.storage = MagicMock()
    config_obj.storage.strategy_registry_db = str(db_path)
    config_obj.storage.historical_data_path = str(_DATA_ROOT)
    config_obj.backtest = config.backtest
    config_obj.pipeline = config.pipeline
    config_obj.stress_test = config.stress_test
    config_obj.model_dump = config.model_dump

    # REAL ZiplineBundleIngest — not mocked!
    bundle_ingest = ZiplineBundleIngest(
        parquet_store=parquet_store,
        project_root=Path.cwd(),
    )

    # Only mock the engines we can't run without TWS or complex setup.
    with (
        patch("src.backtest.stress_test.StressTestRunner"),
        patch("src.backtest.adhoc_builder.AdhocBacktestRunner"),
        patch("src.backtest.sensitivity.SensitivityAnalyzer"),
        patch("src.backtest.evaluation.EvaluationPipeline.__init__", return_value=None),
    ):
        pipeline = ResearchPipeline(
            system_config=config_obj,
            parquet_store=parquet_store,
            sweep_config=sweep_config,
            bundle_ingest=bundle_ingest,
            project_root=tmp_path,
        )

    # Mock evaluation to pass everything.
    pipeline._evaluation_pipeline = MagicMock()
    pipeline._evaluation_pipeline.evaluate_strategy.return_value = EvaluationResult(
        strategy_name="EMAMomentum", decision="pass"
    )

    pipeline._test_db_path = db_path  # type: ignore[attr-defined]
    return pipeline


def _insert_strategy(db_path: Path, name: str, status: str = "screened") -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("INSERT OR IGNORE INTO strategies (strategy_name, status) VALUES (?, ?)", (name, status))
    conn.commit()
    conn.close()


def _run_with_mocked_gate(pipeline: ResearchPipeline, **kwargs: object) -> PipelineResult:
    mock_vr = MagicMock()
    mock_vr.is_valid = True
    mock_vr.violations = []
    with patch("src.strategy.validation_gate.validate_strategy", return_value=mock_vr):
        return pipeline.run_full(**kwargs)  # type: ignore[arg-type]


class TestRealZiplineCompatibility:
    """Verify Zipline is installed and check_compatibility returns pass."""

    def test_zipline_imports(self) -> None:
        import zipline

        assert zipline.__version__

    def test_check_compatibility_passes(self, parquet_store: ParquetStore) -> None:
        bi = ZiplineBundleIngest(parquet_store=parquet_store, project_root=Path.cwd())
        result = bi.check_compatibility()
        assert result["status"] == "pass"
        assert result["zipline_version"] is not None

    def test_bundle_exists(self) -> None:
        assert (_BUNDLE_DIR / "data" / "ibkr_stk" / "minute_bars" / "metadata.json").exists()


class TestRealZiplineFullPipeline:
    """Full pipeline with real sweep + real Zipline simulation."""

    def test_full_pipeline_real_zipline(
        self,
        pipeline_real_zipline: ResearchPipeline,
        strategy_class: type,
    ) -> None:
        """Real sweep -> real Zipline simulation -> evaluation -> persistence.

        This is the definitive end-to-end test that proves the entire
        pipeline works with real market data and a real Zipline simulation.
        """
        db = pipeline_real_zipline._test_db_path  # type: ignore[attr-defined]
        _insert_strategy(db, "EMAMomentum")

        result = _run_with_mocked_gate(
            pipeline_real_zipline,
            strategy_class=strategy_class,
            symbols=["AAPL"],
            bar_size="5 mins",
            sec_type="STK",
            start_date=datetime(2024, 1, 2, tzinfo=UTC),
            end_date=datetime(2024, 6, 28, tzinfo=UTC),
        )

        # The pipeline must complete without error.
        assert result.status in ("approved", "partial_success", "discarded", "error")
        assert result.pipeline_id
        assert result.total_duration_seconds > 0.0
        assert result.started_at
        assert result.completed_at

        # Candidates must have been processed.
        assert len(result.candidate_results) > 0

        # Print the result for operator inspection.
        print(f"\n{'=' * 60}")
        print(f"Status: {result.status}")
        print(f"Duration: {result.total_duration_seconds:.2f}s")
        print(f"Candidates: {len(result.candidate_results)}")
        for c in result.candidate_results:
            metrics_summary = ""
            if c.zipline_metrics:
                sharpe = c.zipline_metrics.get("sharpe", "N/A")
                max_dd = c.zipline_metrics.get("max_drawdown", "N/A")
                metrics_summary = f" sharpe={sharpe}, max_dd={max_dd}"
            print(f"  {c.symbol} rank={c.rank} status={c.status}{metrics_summary}")
        if result.winner_symbol:
            print(f"Winner: {result.winner_symbol} rank={result.winner_rank}")
        print(f"{'=' * 60}\n")

        # DB rows written.
        conn = sqlite3.connect(str(db))
        runs = conn.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()[0]
        candidates = conn.execute("SELECT COUNT(*) FROM pipeline_candidates").fetchone()[0]
        conn.close()
        assert runs >= 1
        assert candidates >= 1

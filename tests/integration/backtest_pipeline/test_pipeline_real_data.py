"""Real-data integration tests for the Research Pipeline Orchestrator (Feature 3.8).

Uses actual AAPL 5-min Parquet data from ``data/historical/`` with the
``EMAMomentum`` test strategy. Exercises every non-Zipline pipeline path
with real market data, and the Zipline path with a mocked engine (Zipline
is not installed in this environment).

All tests use ``tmp_path`` for the registry DB so runs are isolated and
repeatable without manual cleanup. The Parquet data itself is read-only.

These tests are gated behind ``@pytest.mark.slow`` because the sweep
processes a real parameter grid against ~39k bars of 5-min data.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from src.backtest.evaluation import EvaluationResult
from src.backtest.parameter_sweep import ParameterSpace, load_sweep_config
from src.backtest.pipeline import (
    PipelineResult,
    ResearchPipeline,
)
from src.backtest.vectorbt_screener import SweepOutput
from src.backtest.zipline_portfolio_engine import PortfolioSimResult
from src.core.config import SystemConfig
from src.core.errors import PipelineExecutionError, PipelineValidationError
from src.data.historical.parquet_store import ParquetStore


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DATA_ROOT = _REPO_ROOT / "data" / "historical"
_SWEEP_CONFIG_PATH = _REPO_ROOT / "research" / "sweep_config.yaml"
_RELAXED_SWEEP_CONFIG_PATH = _REPO_ROOT / "tests" / "strategies" / "sweep_config_relaxed.yaml"
_STRATEGY_NAME = "ema_momentum"
_STRATEGY_CLASS_NAME = "EMAMomentum"  # What the sweep engine uses (class __name__)
_SYMBOL = "AAPL"
_BAR_SIZE = "5 mins"
_SEC_TYPE = "STK"

# ---------------------------------------------------------------------------
# Skip guard — real data must be present
# ---------------------------------------------------------------------------

_has_real_data = ParquetStore(_DATA_ROOT).read(symbol=_SYMBOL, sec_type=_SEC_TYPE, bar_size=_BAR_SIZE) is not None
_has_sweep_config = _SWEEP_CONFIG_PATH.exists() and _RELAXED_SWEEP_CONFIG_PATH.exists()

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not _has_real_data, reason=f"No Parquet data for {_SYMBOL} at {_DATA_ROOT}"),
    pytest.mark.skipif(not _has_sweep_config, reason=f"No sweep config at {_SWEEP_CONFIG_PATH}"),
]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _in_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The sweep writes to the relative folder research/optimized_params."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def strategy_class() -> type:
    """Load the EMAMomentum test strategy."""
    from tests.strategies.ema_momentum import EMAMomentum

    return EMAMomentum


@pytest.fixture
def parquet_store() -> ParquetStore:
    """Real ParquetStore pointing to the actual data directory."""
    return ParquetStore(_DATA_ROOT)


@pytest.fixture
def sweep_config():
    """Load the relaxed sweep config for testing (lower pruning thresholds)."""
    return load_sweep_config(_RELAXED_SWEEP_CONFIG_PATH)


@pytest.fixture
def pipeline_no_zipline(tmp_path: Path, parquet_store: ParquetStore, sweep_config: object) -> ResearchPipeline:
    """Build a ResearchPipeline with a mocked ZiplineBundleIngest.

    Zipline is not installed, so we mock bundle_ingest.check_compatibility()
    to return status="fail". This means run_full() will require skip_zipline=True
    or will raise PipelineExecutionError — which is the correct behaviour.
    """
    # Point the config's registry DB to tmp_path.
    db_path = tmp_path / "research" / "strategy_registry.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Pre-create the strategies table (normally created by the sweep engine).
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

    bundle_ingest = MagicMock()
    bundle_ingest.check_compatibility.return_value = {
        "python_version": "3.12.7",
        "zipline_version": None,
        "status": "fail",
        "timestamp": datetime.now(tz=UTC).isoformat(),
    }

    # Patch only the engines that need Zipline or external deps.
    # SweepEngine is NOT mocked — we want real sweeps against real Parquet data.
    with (
        patch("src.backtest.stress_test.StressTestRunner") as _mock_stress,
        patch("src.backtest.zipline_portfolio_engine.ZiplinePortfolioEngine") as _mock_zpe,
        patch("src.backtest.adhoc_builder.AdhocBacktestRunner") as _mock_adhoc,
        patch("src.backtest.sensitivity.SensitivityAnalyzer") as _mock_sens,
        patch("src.backtest.evaluation.EvaluationPipeline.__init__", return_value=None),
    ):
        pipeline = ResearchPipeline(
            system_config=config_obj,
            parquet_store=parquet_store,
            sweep_config=sweep_config,
            bundle_ingest=bundle_ingest,
            project_root=tmp_path,
        )

    pipeline._test_db_path = db_path  # type: ignore[attr-defined]
    return pipeline


@pytest.fixture
def pipeline_with_mocked_zipline(tmp_path: Path, parquet_store: ParquetStore, sweep_config: object) -> ResearchPipeline:
    """Build a ResearchPipeline with Zipline mocked to 'pass' and return metrics.

    This exercises the full run_full path including the Zipline step, but with
    the Zipline engine itself mocked so no actual Zipline installation is needed.
    """
    db_path = tmp_path / "research" / "strategy_registry.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Pre-create the strategies table.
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

    bundle_ingest = MagicMock()
    bundle_ingest.check_compatibility.return_value = {
        "python_version": "3.12.7",
        "zipline_version": "3.0.0",
        "status": "pass",
        "timestamp": datetime.now(tz=UTC).isoformat(),
    }

    with (
        patch("src.backtest.stress_test.StressTestRunner"),
        patch("src.backtest.zipline_portfolio_engine.ZiplinePortfolioEngine"),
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

    # Configure mock evaluation pipeline.
    pipeline._evaluation_pipeline = MagicMock()
    pipeline._evaluation_pipeline.evaluate_strategy.return_value = EvaluationResult(
        strategy_name=_STRATEGY_CLASS_NAME, decision="pass"
    )

    pipeline._test_db_path = db_path  # type: ignore[attr-defined]
    return pipeline


def _insert_strategy(db_path: Path, name: str, status: str = "screened") -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("INSERT OR IGNORE INTO strategies (strategy_name, status) VALUES (?, ?)", (name, status))
    conn.commit()
    conn.close()


def _count_rows(db_path: Path, table: str) -> int:
    conn = sqlite3.connect(str(db_path))
    count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
    conn.close()
    return int(count)


def _run_with_mocked_gate(pipeline: ResearchPipeline, **kwargs: object) -> PipelineResult:
    """Call run_full with validate_strategy mocked to always pass."""
    mock_vr = MagicMock()
    mock_vr.is_valid = True
    mock_vr.violations = []
    with patch("src.strategy.validation_gate.validate_strategy", return_value=mock_vr):
        return pipeline.run_full(**kwargs)  # type: ignore[arg-type]


# ===========================================================================
# Tests — Real sweep against actual AAPL 5-min data
# ===========================================================================


class TestRealDataScreenOnly:
    """run_screen_only() with real Parquet data and the EMAMomentum strategy."""

    def test_screen_only_produces_ranked_candidates(
        self, pipeline_no_zipline: ResearchPipeline, strategy_class: type
    ) -> None:
        """Sweep runs against real data, producing ranked candidates with real metrics."""
        result = pipeline_no_zipline.run_screen_only(
            strategy_class=strategy_class,
            symbols=[_SYMBOL],
            bar_size=_BAR_SIZE,
            sec_type=_SEC_TYPE,
        )

        assert isinstance(result, dict)
        assert _SYMBOL in result
        sweep_out = result[_SYMBOL]
        assert isinstance(sweep_out, SweepOutput)
        assert sweep_out.metadata.strategy_name == _STRATEGY_CLASS_NAME
        assert sweep_out.metadata.symbol == _SYMBOL
        assert sweep_out.metadata.bar_size == _BAR_SIZE

        # Must have at least one candidate (the grid is 4x4x3 = 48 combos).
        assert len(sweep_out.results) > 0

        # Every candidate must have real metrics.
        for perf in sweep_out.results:
            assert perf.rank >= 1
            assert len(perf.parameters) > 0
            assert perf.is_metrics.sharpe is not None or perf.oos_metrics.sharpe is not None
            assert perf.composite_score is not None

        # No DB rows written.
        db = pipeline_no_zipline._test_db_path  # type: ignore[attr-defined]
        assert _count_rows(db, "pipeline_runs") == 0


class TestRealDataDryRun:
    """run_full(dry_run=True) validates real data availability."""

    def test_dry_run_passes_with_available_data(
        self, pipeline_with_mocked_zipline: ResearchPipeline, strategy_class: type
    ) -> None:
        """Dry run against real data succeeds when Zipline is mocked as available."""
        result = _run_with_mocked_gate(
            pipeline_with_mocked_zipline,
            strategy_class=strategy_class,
            symbols=[_SYMBOL],
            bar_size=_BAR_SIZE,
            sec_type=_SEC_TYPE,
            dry_run=True,
        )

        assert result.status == "dry_run_passed"
        assert result.total_duration_seconds == 0.0

    def test_dry_run_fails_for_missing_symbol(
        self, pipeline_no_zipline: ResearchPipeline, strategy_class: type
    ) -> None:
        """Dry run for a symbol with no data reports the violation."""
        with pytest.raises(PipelineValidationError) as exc_info:
            _run_with_mocked_gate(
                pipeline_no_zipline,
                strategy_class=strategy_class,
                symbols=["ZZZZ_NONEXISTENT"],
                bar_size=_BAR_SIZE,
                sec_type=_SEC_TYPE,
                dry_run=True,
            )

        assert exc_info.value.violations is not None
        assert any("No data" in v for v in exc_info.value.violations)


class TestRealDataSkipZipline:
    """run_full(skip_zipline=True) with real sweep, persisted to tmp DB."""

    def test_skip_zipline_produces_screened_only_with_db_row(
        self, pipeline_no_zipline: ResearchPipeline, strategy_class: type
    ) -> None:
        """Real sweep + skip_zipline writes a pipeline_runs row."""
        db = pipeline_no_zipline._test_db_path  # type: ignore[attr-defined]
        _insert_strategy(db, _STRATEGY_CLASS_NAME)

        result = _run_with_mocked_gate(
            pipeline_no_zipline,
            strategy_class=strategy_class,
            symbols=[_SYMBOL],
            bar_size=_BAR_SIZE,
            sec_type=_SEC_TYPE,
            skip_zipline=True,
        )

        assert result.status == "screened_only"
        assert result.pipeline_id
        assert result.total_duration_seconds > 0.0
        assert _SYMBOL in result.sweep_results
        assert len(result.sweep_results[_SYMBOL].results) > 0

        # DB row persisted.
        assert _count_rows(db, "pipeline_runs") == 1

        conn = sqlite3.connect(str(db))
        row = conn.execute(
            "SELECT status, source FROM pipeline_runs WHERE pipeline_id = ?", (result.pipeline_id,)
        ).fetchone()
        conn.close()
        assert row[0] == "screened_only"
        assert row[1] == "manual"


class TestRealDataZiplineUnavailable:
    """run_full() without skip_zipline raises when Zipline is unavailable."""

    def test_zipline_unavailable_raises(self, pipeline_no_zipline: ResearchPipeline, strategy_class: type) -> None:
        """Zipline status=fail + skip_zipline=False raises PipelineExecutionError."""
        with pytest.raises(PipelineExecutionError, match="Zipline is unavailable"):
            _run_with_mocked_gate(
                pipeline_no_zipline,
                strategy_class=strategy_class,
                symbols=[_SYMBOL],
                bar_size=_BAR_SIZE,
            )


class TestRealDataFullPipelineMockedZipline:
    """run_full() with real sweep and mocked Zipline engine."""

    def test_full_pipeline_with_mocked_zipline(
        self, pipeline_with_mocked_zipline: ResearchPipeline, strategy_class: type, tmp_path: Path
    ) -> None:
        """Real sweep → mocked Zipline → evaluation → persistence."""
        db = pipeline_with_mocked_zipline._test_db_path  # type: ignore[attr-defined]
        _insert_strategy(db, _STRATEGY_CLASS_NAME)

        # Mock _run_zipline_for_candidate to return realistic 3-tuple.
        _mock_metrics = {"sharpe": 1.2, "max_drawdown": -0.08, "sortino": 1.8, "calmar": 0.9}
        _mock_sim = PortfolioSimResult(
            per_strategy_equity_curves={_STRATEGY_CLASS_NAME: np.linspace(100_000.0, 110_000.0, 100, dtype=np.float64)},
            per_strategy_metrics={_STRATEGY_CLASS_NAME: _mock_metrics},
        )
        pipeline_with_mocked_zipline._run_zipline_for_candidate = MagicMock(  # type: ignore[method-assign]
            return_value=(_mock_metrics, _mock_sim, _STRATEGY_CLASS_NAME)
        )

        # Patch MetricsCalculator to avoid real metric computation on mocked equity curves.
        _mock_calc = MagicMock()
        _mock_calc.compute_all.return_value = {"sharpe": 1.2, "max_drawdown": -0.08, "sortino": 1.8, "calmar": 0.9}
        with patch("src.backtest.metrics.MetricsCalculator", return_value=_mock_calc):
            result = _run_with_mocked_gate(
                pipeline_with_mocked_zipline,
                strategy_class=strategy_class,
                symbols=[_SYMBOL],
                bar_size=_BAR_SIZE,
                sec_type=_SEC_TYPE,
            )

        # Should produce a terminal status with candidates.
        assert result.status in ("approved", "partial_success", "discarded")
        assert len(result.candidate_results) > 0
        assert result.total_duration_seconds > 0.0
        assert result.pipeline_id

        # Every candidate should have been processed.
        for c in result.candidate_results:
            assert c.symbol == _SYMBOL
            assert c.rank >= 1
            assert len(c.parameters) > 0
            assert c.status in ("approved", "discarded", "error", "abandoned")

        # DB rows written.
        assert _count_rows(db, "pipeline_runs") == 1
        assert _count_rows(db, "pipeline_candidates") == len(result.candidate_results)

        # Winner should be identified (if any approved).
        if any(c.status == "approved" for c in result.candidate_results):
            assert result.winner_symbol is not None
            assert result.winner_rank is not None

    def test_full_pipeline_agent_source(
        self, pipeline_with_mocked_zipline: ResearchPipeline, strategy_class: type
    ) -> None:
        """source='agent' writes agent_review status to strategies table."""
        db = pipeline_with_mocked_zipline._test_db_path  # type: ignore[attr-defined]
        _insert_strategy(db, _STRATEGY_CLASS_NAME)

        _agent_metrics = {"sharpe": 1.5, "max_drawdown": -0.05}
        _agent_sim = PortfolioSimResult(
            per_strategy_equity_curves={_STRATEGY_CLASS_NAME: np.linspace(100_000.0, 108_000.0, 100, dtype=np.float64)},
            per_strategy_metrics={_STRATEGY_CLASS_NAME: _agent_metrics},
        )
        pipeline_with_mocked_zipline._run_zipline_for_candidate = MagicMock(  # type: ignore[method-assign]
            return_value=(_agent_metrics, _agent_sim, _STRATEGY_CLASS_NAME)
        )

        _mock_calc2 = MagicMock()
        _mock_calc2.compute_all.return_value = {"sharpe": 1.5, "max_drawdown": -0.05}
        with patch("src.backtest.metrics.MetricsCalculator", return_value=_mock_calc2):
            result = _run_with_mocked_gate(
                pipeline_with_mocked_zipline,
                strategy_class=strategy_class,
                symbols=[_SYMBOL],
                bar_size=_BAR_SIZE,
                source="agent",
            )

        conn = sqlite3.connect(str(db))
        row = conn.execute(
            "SELECT status, source FROM strategies WHERE strategy_name = ?", (_STRATEGY_CLASS_NAME,)
        ).fetchone()
        conn.close()

        assert row is not None
        assert row[1] == "agent"
        assert result.source == "agent"


class TestRealDataSweepWithReference:
    """run_sweep_with_reference() with real data."""

    def test_sweep_with_reference_includes_ref_params(
        self, pipeline_no_zipline: ResearchPipeline, strategy_class: type
    ) -> None:
        """Reference params land on the grid; sweep runs without error."""
        ref_params = {"fast_period": 8.0, "slow_period": 25.0, "hold_bars": 10.0}

        result = pipeline_no_zipline.run_sweep_with_reference(
            strategy_class=strategy_class,
            symbols=[_SYMBOL],
            bar_size=_BAR_SIZE,
            reference_params=ref_params,
        )

        assert isinstance(result, dict)
        assert _SYMBOL in result
        # The sweep ran without error and produced a SweepOutput.
        # It may have zero results if all candidates were pruned (min_trades filter).
        assert isinstance(result[_SYMBOL], SweepOutput)


class TestRealDataAdhoc:
    """run_adhoc() with single-valued parameters against real data."""

    def test_adhoc_single_pass_backtest(self, pipeline_no_zipline: ResearchPipeline) -> None:
        """Ad-hoc backtest with scalar params delegates to AdhocBacktestRunner."""
        space = ParameterSpace.model_validate(
            {
                "parameters": {
                    "fast_period": {"start": 10.0, "stop": 10.0, "step": 0.0},
                    "slow_period": {"start": 30.0, "stop": 30.0, "step": 0.0},
                    "hold_bars": {"start": 12.0, "stop": 12.0, "step": 0.0},
                },
                "indicators": [
                    {"func": "ema", "input_col": "close", "param_key": "fast_period", "output_name": "fast_ema"},
                    {"func": "ema", "input_col": "close", "param_key": "slow_period", "output_name": "slow_ema"},
                ],
                "entry_rule": {"rule_type": "cross_above", "indicator_a": "fast_ema", "indicator_b": "slow_ema"},
                "exit_rule": {"rule_type": "cross_below", "indicator_a": "fast_ema", "indicator_b": "slow_ema"},
            }
        )

        # Mock the adhoc runner since it needs its own setup.
        pipeline_no_zipline._adhoc_runner.run.return_value = []

        result = pipeline_no_zipline.run_adhoc(
            parameter_space=space,
            symbols=[_SYMBOL],
            bar_size=_BAR_SIZE,
        )

        assert isinstance(result, list)
        pipeline_no_zipline._adhoc_runner.run.assert_called_once()

    def test_adhoc_rejects_range_params(self, pipeline_no_zipline: ResearchPipeline) -> None:
        """Range-based params are rejected with PipelineValidationError."""
        space = ParameterSpace.model_validate(
            {
                "parameters": {
                    "fast_period": {"start": 5.0, "stop": 20.0, "step": 5.0},
                    "slow_period": {"start": 30.0, "stop": 30.0, "step": 0.0},
                },
                "indicators": [
                    {"func": "ema", "input_col": "close", "param_key": "fast_period", "output_name": "fast_ema"},
                    {"func": "ema", "input_col": "close", "param_key": "slow_period", "output_name": "slow_ema"},
                ],
                "entry_rule": {"rule_type": "cross_above", "indicator_a": "fast_ema", "indicator_b": "slow_ema"},
                "exit_rule": {"rule_type": "cross_below", "indicator_a": "fast_ema", "indicator_b": "slow_ema"},
            }
        )

        with pytest.raises(PipelineValidationError, match="run_screen_only"):
            pipeline_no_zipline.run_adhoc(
                parameter_space=space,
                symbols=[_SYMBOL],
                bar_size=_BAR_SIZE,
            )


class TestRealDataRerunHistory:
    """Multiple runs against the same strategy produce distinct pipeline_ids."""

    def test_two_runs_distinct_ids(self, pipeline_no_zipline: ResearchPipeline, strategy_class: type) -> None:
        db = pipeline_no_zipline._test_db_path  # type: ignore[attr-defined]
        _insert_strategy(db, _STRATEGY_CLASS_NAME)

        r1 = _run_with_mocked_gate(
            pipeline_no_zipline,
            strategy_class=strategy_class,
            symbols=[_SYMBOL],
            bar_size=_BAR_SIZE,
            skip_zipline=True,
        )
        r2 = _run_with_mocked_gate(
            pipeline_no_zipline,
            strategy_class=strategy_class,
            symbols=[_SYMBOL],
            bar_size=_BAR_SIZE,
            skip_zipline=True,
        )

        assert r1.pipeline_id != r2.pipeline_id
        assert _count_rows(db, "pipeline_runs") == 2


class TestRealDataSweepOutputRoundTrip:
    """Real SweepOutput serializes and deserializes correctly."""

    def test_sweep_output_round_trips(
        self, pipeline_no_zipline: ResearchPipeline, strategy_class: type, tmp_path: Path
    ) -> None:
        result = pipeline_no_zipline.run_screen_only(
            strategy_class=strategy_class,
            symbols=[_SYMBOL],
            bar_size=_BAR_SIZE,
        )

        sweep_out = result[_SYMBOL]
        json_str = sweep_out.model_dump_json()

        # Write to file and re-read via _load_sweep_outputs.
        out_file = tmp_path / "research" / "roundtrip.json"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(json_str, encoding="utf-8")

        restored = pipeline_no_zipline._load_sweep_outputs({_SYMBOL: out_file})
        assert _SYMBOL in restored
        assert len(restored[_SYMBOL].results) == len(sweep_out.results)
        assert restored[_SYMBOL].metadata.strategy_name == sweep_out.metadata.strategy_name

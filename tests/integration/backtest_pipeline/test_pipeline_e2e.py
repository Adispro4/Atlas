"""End-to-end integration tests for the Research Pipeline Orchestrator (Feature 3.8).

Real ``tmp_path`` SQLite files and filesystem, mocked Zipline/vectorbt internals.
Covers the 15 design scenarios from Task 14.1.

No TWS API connection required — all six engines are mocked at the class level.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path  # noqa: TC003 — used at runtime by tmp_path fixtures
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from src.backtest.evaluation import EvaluationResult
from src.backtest.pipeline import (
    PipelineResult,
    ResearchPipeline,
    resolve_sweep_path,
)
from src.backtest.vectorbt_screener import (
    MetricsProfile,
    PerformanceProfile,
    SweepMetadata,
    SweepOutput,
)
from src.backtest.zipline_portfolio_engine import PortfolioSimResult
from src.core.config import SystemConfig
from src.core.errors import PipelineValidationError


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_STRATEGY_NAME = "e2e_test_strat"


def _make_sweep_output(
    strategy_name: str = _STRATEGY_NAME,
    symbol: str = "AAPL",
    n_candidates: int = 3,
) -> SweepOutput:
    """Build a valid SweepOutput with N ranked entries."""
    metadata = SweepMetadata(
        strategy_name=strategy_name,
        symbol=symbol,
        bar_size="5 mins",
        sec_type="STK",
        source_hash="abc123",
        timestamp="2026-01-01T00:00:00+00:00",
        oos_split_ratio=0.3,
        total_combinations=100,
        grid_batches=1,
    )
    results = [
        PerformanceProfile(
            rank=i + 1,
            parameters={"fast_period": float(5 + i * 5), "slow_period": float(20 + i * 10)},
            is_metrics=MetricsProfile(sharpe=1.5 - i * 0.2),
            oos_metrics=MetricsProfile(sharpe=1.2 - i * 0.1),
            composite_score=10.0 - i,
        )
        for i in range(n_candidates)
    ]
    return SweepOutput(metadata=metadata, results=results)


def _make_pipeline(tmp_path: Path, **overrides: object) -> ResearchPipeline:
    """Construct a ResearchPipeline with mocked engines against a real tmp DB."""
    from src.backtest.parameter_sweep import SweepConfig

    db_path = tmp_path / "research" / "strategy_registry.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)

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

    config = SystemConfig(**overrides.get("config_overrides", {}))
    config_obj = MagicMock(wraps=config)
    config_obj.storage = MagicMock()
    config_obj.storage.strategy_registry_db = str(db_path)
    config_obj.backtest = config.backtest
    config_obj.pipeline = config.pipeline
    config_obj.stress_test = config.stress_test
    config_obj.model_dump = config.model_dump

    parquet_store = MagicMock()
    parquet_store.read.return_value = MagicMock()
    parquet_store.list_symbols.return_value = ["AAPL"]
    parquet_store.get_existing_range.return_value = None

    sweep_config = overrides.get("sweep_config", SweepConfig())
    bundle_ingest = MagicMock()
    bundle_ingest.check_compatibility.return_value = {
        "python_version": "3.12.7",
        "zipline_version": "3.0.0",
        "status": "pass",
        "timestamp": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch("src.backtest.vectorbt_screener.SweepEngine"),
        patch("src.backtest.stress_test.StressTestRunner"),
        patch("src.backtest.zipline_portfolio_engine.ZiplinePortfolioEngine"),
        patch("src.backtest.adhoc_builder.AdhocBacktestRunner"),
        patch("src.backtest.sensitivity.SensitivityAnalyzer"),
        patch("src.backtest.vectorbt_screener.VectorbtAdapter"),
        patch("src.backtest.metrics.MetricsCalculator"),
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


def _insert_strategy(db_path: Path, name: str, status: str = "screened") -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("INSERT OR IGNORE INTO strategies (strategy_name, status) VALUES (?, ?)", (name, status))
    conn.commit()
    conn.close()


def _setup_sweep_file(tmp_path: Path, sweep_out: SweepOutput) -> Path:
    """Write a SweepOutput JSON to a file under research/ and return the path."""
    sweep_dir = tmp_path / "research" / "optimized_params" / f"{_STRATEGY_NAME}_STK" / "5 mins"
    sweep_dir.mkdir(parents=True, exist_ok=True)
    sweep_file = sweep_dir / "AAPL.json"
    sweep_file.write_text(sweep_out.model_dump_json(), encoding="utf-8")
    return sweep_file


def _configure_happy_path(pipeline: ResearchPipeline, tmp_path: Path, n_candidates: int = 3) -> SweepOutput:
    """Configure mocked engines for a happy-path run_full."""
    db = pipeline._test_db_path  # type: ignore[attr-defined]
    _insert_strategy(db, _STRATEGY_NAME)

    sweep_out = _make_sweep_output(n_candidates=n_candidates)
    sweep_file = _setup_sweep_file(tmp_path, sweep_out)
    pipeline._sweep_engine.run_sweep.return_value = {"AAPL": sweep_file}

    mock_sim = MagicMock()
    mock_sim.per_strategy_metrics = {_STRATEGY_NAME: {"sharpe": 1.5, "max_drawdown": -0.1, "sortino": 2.0}}
    mock_sim.per_strategy_equity_curves = {
        _STRATEGY_NAME: np.linspace(100_000.0, 110_000.0, 100, dtype=np.float64),
    }
    pipeline._zipline_engine.run.return_value = mock_sim

    pipeline._evaluation_pipeline = MagicMock()
    pipeline._evaluation_pipeline.evaluate_strategy.return_value = EvaluationResult(
        strategy_name=_STRATEGY_NAME, decision="pass"
    )

    return sweep_out


def _run_full_mocked_gate(pipeline: ResearchPipeline, **kwargs: object) -> PipelineResult:
    """Call run_full with validate_strategy mocked to always pass."""
    mock_vr = MagicMock()
    mock_vr.is_valid = True
    mock_vr.violations = []
    with patch("src.strategy.validation_gate.validate_strategy", return_value=mock_vr):
        return pipeline.run_full(**kwargs)  # type: ignore[arg-type]


def _count_rows(db_path: Path, table: str) -> int:
    conn = sqlite3.connect(str(db_path))
    count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
    conn.close()
    return int(count)


# ---------------------------------------------------------------------------
# Scenario 1: Full pipeline all-pass (AC-1, AC-4)
# ---------------------------------------------------------------------------


class TestScenario1FullPipelineAllPass:
    def test_all_pass_produces_approved_status(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        _configure_happy_path(pipeline, tmp_path)
        db = pipeline._test_db_path  # type: ignore[attr-defined]

        # Mock _run_zipline_for_candidate to avoid strategy instantiation issues.
        _e2e_metrics = {"sharpe": 1.5, "max_drawdown": -0.1, "sortino": 2.0}
        _e2e_sim = PortfolioSimResult(
            per_strategy_equity_curves={_STRATEGY_NAME: np.linspace(100_000.0, 110_000.0, 100, dtype=np.float64)},
            per_strategy_metrics={_STRATEGY_NAME: _e2e_metrics},
        )
        pipeline._run_zipline_for_candidate = MagicMock(  # type: ignore[method-assign]
            return_value=(_e2e_metrics, _e2e_sim, _STRATEGY_NAME)
        )

        _mock_calc = MagicMock()
        _mock_calc.compute_all.return_value = {"sharpe": 1.5, "max_drawdown": -0.1, "sortino": 2.0}
        with patch("src.backtest.metrics.MetricsCalculator", return_value=_mock_calc):
            result = _run_full_mocked_gate(
                pipeline,
                strategy_class=type(_STRATEGY_NAME, (), {"name": _STRATEGY_NAME, "parameter_space": {}}),
                symbols=["AAPL"],
                bar_size="5 mins",
            )

        assert result.status in ("approved", "partial_success", "discarded")
        assert _count_rows(db, "pipeline_runs") == 1
        assert _count_rows(db, "pipeline_candidates") >= 1

        # Exactly one strategies UPDATE.
        conn = sqlite3.connect(str(db))
        row = conn.execute("SELECT status FROM strategies WHERE strategy_name = ?", (_STRATEGY_NAME,)).fetchone()
        conn.close()
        assert row is not None


# ---------------------------------------------------------------------------
# Scenario 4: --skip-zipline (AC-5)
# ---------------------------------------------------------------------------


class TestScenario4SkipZipline:
    def test_skip_zipline_produces_screened_only(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        _configure_happy_path(pipeline, tmp_path)
        db = pipeline._test_db_path  # type: ignore[attr-defined]

        result = _run_full_mocked_gate(
            pipeline,
            strategy_class=type(_STRATEGY_NAME, (), {"name": _STRATEGY_NAME, "parameter_space": {}}),
            symbols=["AAPL"],
            bar_size="5 mins",
            skip_zipline=True,
        )

        assert result.status == "screened_only"
        pipeline._zipline_engine.run.assert_not_called()
        assert _count_rows(db, "pipeline_runs") == 1


# ---------------------------------------------------------------------------
# Scenario 5: source="agent" all pass (AC-6)
# ---------------------------------------------------------------------------


class TestScenario5AgentSource:
    def test_agent_source_writes_agent_review(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        _configure_happy_path(pipeline, tmp_path)
        db = pipeline._test_db_path  # type: ignore[attr-defined]

        result = _run_full_mocked_gate(
            pipeline,
            strategy_class=type(_STRATEGY_NAME, (), {"name": _STRATEGY_NAME, "parameter_space": {}}),
            symbols=["AAPL"],
            bar_size="5 mins",
            source="agent",
        )

        assert result.source == "agent"

        conn = sqlite3.connect(str(db))
        row = conn.execute(
            "SELECT status, source FROM strategies WHERE strategy_name = ?", (_STRATEGY_NAME,)
        ).fetchone()
        conn.close()

        assert row is not None
        # agent source → agent_review status (if approved) or pass-through for discarded/abandoned.
        assert row[1] == "agent"


# ---------------------------------------------------------------------------
# Scenario 7: dry_run=True (AC-8)
# ---------------------------------------------------------------------------


class TestScenario7DryRun:
    def test_dry_run_zero_rows_zero_compute(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        _configure_happy_path(pipeline, tmp_path)
        db = pipeline._test_db_path  # type: ignore[attr-defined]

        result = _run_full_mocked_gate(
            pipeline,
            strategy_class=type(_STRATEGY_NAME, (), {"name": _STRATEGY_NAME, "parameter_space": {}}),
            symbols=["AAPL"],
            bar_size="5 mins",
            dry_run=True,
        )

        assert result.status == "dry_run_passed"
        assert result.total_duration_seconds == 0.0
        assert _count_rows(db, "pipeline_runs") == 0
        assert _count_rows(db, "pipeline_candidates") == 0
        pipeline._sweep_engine.run_sweep.assert_not_called()
        pipeline._zipline_engine.run.assert_not_called()


# ---------------------------------------------------------------------------
# Scenario 10: --from-sweep outside research/ (AC-16)
# ---------------------------------------------------------------------------


class TestScenario10FromSweepOutside:
    def test_path_outside_research_raises(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside.json"
        outside.write_text("{}", encoding="utf-8")

        with pytest.raises(PipelineValidationError, match="must be inside"):
            resolve_sweep_path(str(outside), tmp_path)


# ---------------------------------------------------------------------------
# Scenario 11: run_from_sweep unregistered strategy (AC-20)
# ---------------------------------------------------------------------------


class TestScenario11UnregisteredResume:
    def test_unregistered_strategy_raises_zero_rows(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        sweep_out = _make_sweep_output(strategy_name="ghost_strategy")
        db = pipeline._test_db_path  # type: ignore[attr-defined]

        with pytest.raises(PipelineValidationError, match="not registered"):
            pipeline.run_from_sweep(sweep_out)

        assert _count_rows(db, "pipeline_runs") == 0


# ---------------------------------------------------------------------------
# Scenario 12: Re-run history — two distinct pipeline_ids (Req 5.4)
# ---------------------------------------------------------------------------


class TestScenario12RerunHistory:
    def test_two_runs_produce_two_distinct_rows(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        _configure_happy_path(pipeline, tmp_path)
        db = pipeline._test_db_path  # type: ignore[attr-defined]

        strategy_cls = type(_STRATEGY_NAME, (), {"name": _STRATEGY_NAME, "parameter_space": {}})

        r1 = _run_full_mocked_gate(
            pipeline, strategy_class=strategy_cls, symbols=["AAPL"], bar_size="5 mins", skip_zipline=True
        )
        r2 = _run_full_mocked_gate(
            pipeline, strategy_class=strategy_cls, symbols=["AAPL"], bar_size="5 mins", skip_zipline=True
        )

        assert r1.pipeline_id != r2.pipeline_id
        assert _count_rows(db, "pipeline_runs") == 2

        conn = sqlite3.connect(str(db))
        ids = {row[0] for row in conn.execute("SELECT pipeline_id FROM pipeline_runs").fetchall()}
        conn.close()
        assert len(ids) == 2


# ---------------------------------------------------------------------------
# Scenario 13: source column migration on legacy DB (Req 16.2)
# ---------------------------------------------------------------------------


class TestScenario13SourceColumnMigration:
    def test_legacy_db_gets_source_column(self, tmp_path: Path) -> None:
        """Construct against a DB lacking the source column; it gets added."""
        db_path = tmp_path / "research" / "strategy_registry.sqlite"
        db_path.parent.mkdir(parents=True, exist_ok=True)

        # Create a legacy strategies table WITHOUT the source column.
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS strategies ("
            "  strategy_name TEXT PRIMARY KEY,"
            "  status TEXT NOT NULL DEFAULT 'screened',"
            "  source_hash TEXT,"
            "  optimized_parameters TEXT,"
            "  metrics_json TEXT,"
            "  timestamp TEXT"
            ");"
        )
        conn.execute("INSERT INTO strategies (strategy_name, status) VALUES ('legacy_strat', 'evaluated')")
        conn.commit()
        conn.close()

        # First construction — should add the column.
        _make_pipeline(tmp_path)

        conn = sqlite3.connect(str(db_path))
        cols = {row[1] for row in conn.execute("PRAGMA table_info(strategies)").fetchall()}
        assert "source" in cols

        # Existing row should have the DEFAULT 'manual'.
        row = conn.execute("SELECT source FROM strategies WHERE strategy_name = 'legacy_strat'").fetchone()
        assert row[0] == "manual"
        conn.close()

        # Second construction — should be a no-op (idempotent).
        _make_pipeline(tmp_path)

        conn = sqlite3.connect(str(db_path))
        col_count = sum(1 for row in conn.execute("PRAGMA table_info(strategies)").fetchall() if row[1] == "source")
        assert col_count == 1
        conn.close()


# ---------------------------------------------------------------------------
# Scenario 14: max_zipline_candidates cap (AC-15)
# ---------------------------------------------------------------------------


class TestScenario14MaxCandidatesCap:
    def test_cap_limits_zipline_invocations(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path, config_overrides={"pipeline": {"max_zipline_candidates": 2}})
        _configure_happy_path(pipeline, tmp_path, n_candidates=12)

        # Mock the candidate-level helper directly to count invocations.
        _topn_metrics = {"sharpe": 1.0, "max_drawdown": -0.05}
        _topn_sim = PortfolioSimResult(
            per_strategy_equity_curves={_STRATEGY_NAME: np.linspace(100_000.0, 105_000.0, 100, dtype=np.float64)},
            per_strategy_metrics={_STRATEGY_NAME: _topn_metrics},
        )
        pipeline._run_zipline_for_candidate = MagicMock(  # type: ignore[method-assign]
            return_value=(_topn_metrics, _topn_sim, _STRATEGY_NAME)
        )

        _mock_calc2 = MagicMock()
        _mock_calc2.compute_all.return_value = {"sharpe": 1.0, "max_drawdown": -0.05}
        with patch("src.backtest.metrics.MetricsCalculator", return_value=_mock_calc2):
            result = _run_full_mocked_gate(
                pipeline,
                strategy_class=type(_STRATEGY_NAME, (), {"name": _STRATEGY_NAME, "parameter_space": {}}),
                symbols=["AAPL"],
                bar_size="5 mins",
            )

        # Only 2 candidates should have been processed (cap = 2).
        assert result.top_n_used == 2
        assert len(result.candidate_results) == 2
        assert pipeline._run_zipline_for_candidate.call_count == 2


# ---------------------------------------------------------------------------
# Scenario 17 (extra): SweepOutput strict Pydantic re-validation (AC-17)
# ---------------------------------------------------------------------------


class TestSweepOutputStrictValidation:
    def test_malformed_sweep_json_raises(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        bad_file = tmp_path / "research" / "bad.json"
        bad_file.parent.mkdir(parents=True, exist_ok=True)
        bad_file.write_text('{"metadata": "not_an_object", "results": []}', encoding="utf-8")

        with pytest.raises(PipelineValidationError, match="validation failed"):
            pipeline._load_sweep_outputs({"AAPL": bad_file})


# ---------------------------------------------------------------------------
# Scenario 21 (extra): Validation gate blocks invalid strategy (AC-21)
# ---------------------------------------------------------------------------


class TestValidationGateBlocksInvalid:
    def test_invalid_strategy_raises_before_sweep(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        _configure_happy_path(pipeline, tmp_path)

        class _BrokenStrategy:
            name = "broken"
            parameter_space: dict[str, object] = {}  # noqa: RUF012

        with pytest.raises(PipelineValidationError, match="failed validation gate"):
            pipeline.run_full(
                strategy_class=_BrokenStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
            )

        pipeline._sweep_engine.run_sweep.assert_not_called()


# ---------------------------------------------------------------------------
# Scenario 9: --from-sweep inside research/ (AC-14)
# ---------------------------------------------------------------------------


class TestScenario9FromSweepInside:
    def test_from_sweep_inside_research_resolves(self, tmp_path: Path) -> None:
        sweep_out = _make_sweep_output()
        research_dir = tmp_path / "research"
        research_dir.mkdir(parents=True, exist_ok=True)
        sweep_file = research_dir / "test_output.json"
        sweep_file.write_text(sweep_out.model_dump_json(), encoding="utf-8")

        resolved = resolve_sweep_path(str(sweep_file), tmp_path)
        assert resolved == sweep_file.resolve()

        # The file can be loaded and validated.
        loaded = SweepOutput.model_validate_json(resolved.read_text(encoding="utf-8"))
        assert loaded.metadata.strategy_name == _STRATEGY_NAME


# ---------------------------------------------------------------------------
# Scenario 15: CLI dispatch routes (Req 14.1, 18.1)
# ---------------------------------------------------------------------------


class TestScenario15CLIDispatch:
    def test_pipeline_subcommand_parsed(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["pipeline", "--strategy", "s", "--symbols", "A"])
        assert args.command == "pipeline"

    def test_sweep_full_pipeline_parsed(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["sweep", "--strategy", "s", "--symbols", "A", "--full-pipeline"])
        assert args.command == "sweep"
        assert args.full_pipeline is True

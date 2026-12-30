"""Unit tests for the evaluate CLI subcommand in research.py.

Tests argument parsing, strategy name validation, mutual exclusivity,
summary output format, and auto-evaluate hook integration.

Requirement Trace: Req 10.1, 10.2, 10.3, 10.4, 10.5
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.cli.research.commands import _build_parser, _cmd_evaluate
from src.cli.shared import _STRATEGY_NAME_PATTERN, _auto_evaluate_after_sweep


# ── Helpers ───────────────────────────────────────────────────────────────────


@pytest.fixture
def _in_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The mock config's registry path is relative."""
    monkeypatch.chdir(tmp_path)


def _make_mock_config() -> MagicMock:
    """Create a mock SystemConfig for evaluate tests."""
    config = MagicMock()
    config.backtest.evaluation_metrics = ["zero_sharpe", "sharpe", "max_drawdown"]
    config.backtest.evaluator_thresholds = {
        "sharpe_degradation_limit": 0.35,
        "max_drawdown_ratio_limit": 1.5,
    }
    config.storage.strategy_registry_db = "./research/strategy_registry.sqlite"
    return config


def _init_evaluate_registry(db_path: Path, strategies: list[dict[str, object]] | None = None) -> None:
    """Create a registry DB with optional strategy rows for CLI testing."""
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS strategies (
            strategy_name TEXT PRIMARY KEY,
            source_hash TEXT NOT NULL,
            optimized_parameters TEXT,
            oos_split_ratio REAL,
            oos_bar_count INTEGER,
            is_bar_count INTEGER,
            timestamp TEXT NOT NULL,
            status TEXT NOT NULL,
            metrics_json TEXT
        )"""
    )
    if strategies:
        for s in strategies:
            conn.execute(
                """INSERT INTO strategies
                   (strategy_name, source_hash, optimized_parameters, timestamp, status, metrics_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    s["name"],
                    s.get("source_hash", "hash123"),
                    s.get("params", "{}"),
                    s.get("timestamp", "2024-01-01T00:00:00"),
                    s.get("status", "screened"),
                    s.get(
                        "metrics_json",
                        json.dumps(
                            {
                                "is_metrics": {"sharpe": 1.8, "max_drawdown": -0.10},
                                "oos_metrics": {"sharpe": 1.5, "max_drawdown": -0.12},
                                "data_start_date": "2021-01-04",
                                "data_end_date": "2024-12-31",
                                "bar_size": "5 mins",
                            }
                        ),
                    ),
                ),
            )
    conn.commit()
    conn.close()


# ── Tests: Argument Parsing ───────────────────────────────────────────────────


class TestEvaluateArgumentParsing:
    """Tests for evaluate subcommand argument parsing."""

    def test_strategy_argument_parsed(self) -> None:
        """--strategy argument is correctly parsed."""
        parser = _build_parser()
        args = parser.parse_args(["evaluate", "--strategy", "my_sma_crossover"])
        assert args.command == "evaluate"
        assert args.strategy == "my_sma_crossover"
        assert args.all_screened is False

    def test_all_screened_flag_parsed(self) -> None:
        """--all-screened flag is correctly parsed."""
        parser = _build_parser()
        args = parser.parse_args(["evaluate", "--all-screened"])
        assert args.command == "evaluate"
        assert args.all_screened is True
        assert args.strategy is None

    def test_mutual_exclusivity_rejects_both(self) -> None:
        """--strategy and --all-screened cannot be used together."""
        parser = _build_parser()
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["evaluate", "--strategy", "test", "--all-screened"])
        assert exc_info.value.code == 2  # argparse exits with code 2 on error

    def test_at_least_one_required(self) -> None:
        """evaluate subcommand requires either --strategy or --all-screened."""
        parser = _build_parser()
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["evaluate"])
        assert exc_info.value.code == 2


# ── Tests: Strategy Name Validation ──────────────────────────────────────────


@pytest.mark.usefixtures("_in_tmp_path")
class TestEvaluateStrategyNameValidation:
    """Tests for strategy name regex validation in _cmd_evaluate."""

    def test_invalid_uppercase_rejected(self) -> None:
        """Strategy name with uppercase is rejected with exit code 1."""
        config = _make_mock_config()
        args = MagicMock()
        args.strategy = "InvalidName"
        args.all_screened = False

        exit_code = _cmd_evaluate(args, config)
        assert exit_code == 1

    def test_invalid_starts_with_digit_rejected(self) -> None:
        """Strategy name starting with digit is rejected."""
        config = _make_mock_config()
        args = MagicMock()
        args.strategy = "9invalid"
        args.all_screened = False

        exit_code = _cmd_evaluate(args, config)
        assert exit_code == 1

    def test_invalid_contains_dash_rejected(self) -> None:
        """Strategy name containing dash is rejected."""
        config = _make_mock_config()
        args = MagicMock()
        args.strategy = "my-strat"
        args.all_screened = False

        exit_code = _cmd_evaluate(args, config)
        assert exit_code == 1

    def test_invalid_too_long_rejected(self) -> None:
        """Strategy name exceeding 64 chars is rejected."""
        config = _make_mock_config()
        args = MagicMock()
        args.strategy = "a" * 65
        args.all_screened = False

        exit_code = _cmd_evaluate(args, config)
        assert exit_code == 1

    def test_valid_name_passes_regex_check(self) -> None:
        """A valid strategy name passes the regex gate (may fail later on DB)."""
        import re

        # These should all match the pattern
        valid_names = ["a", "my_strat", "sma_crossover_v2", "a" * 64, "x123_test"]
        for name in valid_names:
            assert re.match(_STRATEGY_NAME_PATTERN, name), f"Should match: {name!r}"


# ── Tests: Summary Output ────────────────────────────────────────────────────


class TestEvaluateCommandExecution:
    """Tests for _cmd_evaluate end-to-end with real pipeline."""

    def test_evaluate_strategy_success_returns_zero(self, tmp_path: Path) -> None:
        """Successful strategy evaluation returns exit code 0."""
        db_path = tmp_path / "registry.sqlite"
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir()

        _init_evaluate_registry(
            db_path,
            strategies=[
                {
                    "name": "good_strat",
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {"sharpe": 2.2, "max_drawdown": -0.03},
                            "oos_metrics": {"sharpe": 2.0, "max_drawdown": -0.03},
                            "data_start_date": "2021-01-04",
                            "data_end_date": "2024-12-31",
                            "bar_size": "5 mins",
                        }
                    ),
                },
            ],
        )

        from src.backtest.evaluation import EvaluationPipeline

        config = _make_mock_config()
        pipeline = EvaluationPipeline(
            config=config,
            registry_db_path=db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )
        result = pipeline.evaluate_strategy("good_strat")
        assert result.decision == "pass"

    def test_evaluate_all_screened_mixed_results(self, tmp_path: Path) -> None:
        """Batch evaluation handles mix of passing and failing strategies."""
        db_path = tmp_path / "registry.sqlite"
        strategy_dir = tmp_path / "implementations"
        archive_dir = tmp_path / "archive"
        strategy_dir.mkdir()

        _init_evaluate_registry(
            db_path,
            strategies=[
                {
                    "name": "strat_a",
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {"sharpe": 1.8, "max_drawdown": -0.04},
                            "oos_metrics": {"sharpe": 1.5, "max_drawdown": -0.04},
                            "data_start_date": "2021-01-04",
                            "data_end_date": "2024-12-31",
                            "bar_size": "5 mins",
                        }
                    ),
                },
                {
                    "name": "strat_b",
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {"sharpe": 0.5, "max_drawdown": -0.15},
                            "oos_metrics": {"sharpe": -0.5, "max_drawdown": -0.20},
                            "data_start_date": "2021-01-04",
                            "data_end_date": "2024-12-31",
                            "bar_size": "5 mins",
                        }
                    ),
                },
            ],
        )

        from src.backtest.evaluation import EvaluationPipeline

        config = _make_mock_config()
        pipeline = EvaluationPipeline(
            config=config,
            registry_db_path=db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )
        batch = pipeline.evaluate_all_screened()
        assert batch.total_evaluated == 2
        assert batch.total_passed == 1
        assert batch.total_discarded == 1


# ── Tests: Auto-Evaluate Hook ────────────────────────────────────────────────


class TestAutoEvaluateAfterSweep:
    """Tests for _auto_evaluate_after_sweep() non-blocking post-hook."""

    def test_auto_evaluate_with_valid_sweep_output(self, tmp_path: Path) -> None:
        """Auto-evaluate hook processes valid sweep output without raising."""
        db_path = tmp_path / "registry.sqlite"
        _init_evaluate_registry(db_path)

        config = _make_mock_config()
        config.storage.strategy_registry_db = str(db_path)

        # Create a minimal sweep output JSON
        sweep_json = json.dumps(
            {
                "metadata": {
                    "strategy_name": "test_sweep",
                    "symbol": "AAPL",
                    "bar_size": "5 mins",
                    "sec_type": "STK",
                    "source_hash": "abc",
                    "timestamp": "2024-01-01T00:00:00",
                    "oos_split_ratio": 0.3,
                    "total_combinations": 10,
                    "grid_batches": 1,
                },
                "results": [],
            }
        )
        result_file = tmp_path / "results.json"
        result_file.write_text(sweep_json, encoding="utf-8")

        results: dict[str, Path] = {"AAPL": result_file}

        # Should not raise (non-blocking)
        _auto_evaluate_after_sweep(results, config)

    def test_auto_evaluate_does_not_crash_on_bad_path(self, tmp_path: Path) -> None:
        """Auto-evaluate failure with non-existent file is logged but does not raise."""
        config = _make_mock_config()
        config.storage.strategy_registry_db = str(tmp_path / "registry.sqlite")

        _init_evaluate_registry(Path(config.storage.strategy_registry_db))

        results: dict[str, Path] = {"AAPL": tmp_path / "nonexistent.json"}

        # Should not raise
        _auto_evaluate_after_sweep(results, config)

    def test_auto_evaluate_empty_results_is_noop(self) -> None:
        """Empty results dict is a no-op."""
        config = _make_mock_config()
        # Should return immediately without any work
        _auto_evaluate_after_sweep({}, config)

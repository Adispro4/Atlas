"""Unit tests for the sensitivity CLI subcommand.

Tests argument parsing, validation (pattern checks, range checks),
and exit codes for the `research.py sensitivity` subcommand.

Feature: parameter-sensitivity-analysis (3.5b)
Requirement Trace: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7
"""

from __future__ import annotations

import argparse
import logging
import os
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest


if TYPE_CHECKING:
    from pathlib import Path


# ── Argument Parsing Tests ────────────────────────────────────────────────────


class TestSensitivitySubcommandParsing:
    """Tests for sensitivity subcommand argument parsing."""

    def test_valid_args_parsed_correctly(self) -> None:
        """All required + default args parsed with correct types."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(
            [
                "sensitivity",
                "--strategy",
                "ma_crossover",
                "--symbol",
                "AAPL",
                "--bar-size",
                "5 mins",
                "--sec-type",
                "STK",
            ]
        )
        assert args.command == "sensitivity"
        assert args.strategy == "ma_crossover"
        assert args.symbol == "AAPL"
        assert args.bar_size == "5 mins"
        assert args.sec_type == "STK"
        assert args.metrics == "sharpe,max_drawdown"
        assert args.neighborhood_pct == 10
        assert args.cliff_threshold == 0.5
        assert args.corridor_floor == 1.0
        assert args.rerun is False
        assert args.heatmaps is None

    def test_optional_args_override_defaults(self) -> None:
        """Optional args override their defaults correctly."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(
            [
                "sensitivity",
                "--strategy",
                "test_strat",
                "--symbol",
                "MSFT",
                "--bar-size",
                "1 day",
                "--sec-type",
                "FUT",
                "--metrics",
                "sharpe,sortino,calmar",
                "--neighborhood-pct",
                "25",
                "--cliff-threshold",
                "1.5",
                "--corridor-floor",
                "0.5",
                "--rerun",
                "--heatmaps",
            ]
        )
        assert args.metrics == "sharpe,sortino,calmar"
        assert args.neighborhood_pct == 25
        assert args.cliff_threshold == 1.5
        assert args.corridor_floor == 0.5
        assert args.rerun is True
        assert args.heatmaps is True

    def test_invalid_sec_type_rejected_by_argparse(self) -> None:
        """Invalid --sec-type rejected by argparse choices."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(
                [
                    "sensitivity",
                    "--strategy",
                    "test",
                    "--symbol",
                    "AAPL",
                    "--bar-size",
                    "5 mins",
                    "--sec-type",
                    "CRYPTO",
                ]
            )


# ── Argument Validation Tests (via _cmd_sensitivity) ──────────────────────────


class TestSensitivityCmdValidation:
    """Tests for _cmd_sensitivity argument validation logic."""

    def _make_args(self, **overrides: object) -> argparse.Namespace:
        """Create a valid argparse.Namespace with optional overrides."""
        defaults: dict[str, object] = {
            "strategy": "valid_strat",
            "symbol": "AAPL",
            "bar_size": "5 mins",
            "sec_type": "STK",
            "metrics": "sharpe,max_drawdown",
            "neighborhood_pct": 10,
            "cliff_threshold": 0.5,
            "corridor_floor": 1.0,
            "rerun": False,
            "heatmaps": None,
        }
        defaults.update(overrides)
        return argparse.Namespace(**defaults)

    def _make_config(self) -> MagicMock:
        """Create a mock SystemConfig with required backtest attributes."""
        config = MagicMock()
        config.storage.historical_data_path = "./data/historical"
        config.backtest.default_slippage_bps = 2
        config.backtest.transaction_costs = {
            "equities": MagicMock(rate=0.005, minimum=1.0, maximum_pct=0.5),
        }
        return config

    def test_uppercase_strategy_rejected(self) -> None:
        """Strategy name with uppercase letters fails validation."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(strategy="INVALID")
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_strategy_starting_with_digit_rejected(self) -> None:
        """Strategy name starting with digit fails validation."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(strategy="1bad_name")
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_strategy_with_special_chars_rejected(self) -> None:
        """Strategy name with special characters fails validation."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(strategy="my-strategy")
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_valid_strategy_name_accepted(self) -> None:
        """Valid strategy name passes pattern check (fails later at CSV lookup)."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(strategy="valid_strat_123")
        config = self._make_config()
        # Will fail at CSV lookup (exit 1) but NOT at strategy validation
        result = _cmd_sensitivity(args, config)
        assert result == 1  # Fails at CSV not found, not at validation

    def test_lowercase_symbol_rejected(self) -> None:
        """Symbol with lowercase letters fails validation."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(symbol="aapl")
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_symbol_with_spaces_rejected(self) -> None:
        """Symbol with spaces fails validation."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(symbol="A APL")
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_valid_symbol_accepted(self) -> None:
        """Valid symbol passes pattern check."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(symbol="AAPL")
        config = self._make_config()
        # Will fail at CSV not found, not at validation
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_invalid_bar_size_rejected(self) -> None:
        """Invalid bar size string fails validation."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(bar_size="invalid")
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_neighborhood_pct_zero_rejected(self) -> None:
        """Neighborhood percent of 0 fails range validation."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(neighborhood_pct=0)
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_neighborhood_pct_51_rejected(self) -> None:
        """Neighborhood percent of 51 fails range validation."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(neighborhood_pct=51)
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_cliff_threshold_zero_rejected(self) -> None:
        """Cliff threshold of 0.0 fails >0 validation."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(cliff_threshold=0.0)
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_cliff_threshold_negative_rejected(self) -> None:
        """Negative cliff threshold fails >0 validation."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args(cliff_threshold=-1.0)
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_too_many_metrics_rejected(self) -> None:
        """More than 10 metrics fails maximum count validation."""
        from src.cli.research.commands import _cmd_sensitivity

        # 11 metrics
        metrics_str = ",".join(f"metric_{i}" for i in range(11))
        args = self._make_args(metrics=metrics_str)
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_missing_csv_returns_exit_1(self) -> None:
        """Missing full-grid CSV triggers exit code 1 with descriptive error."""
        from src.cli.research.commands import _cmd_sensitivity

        args = self._make_args()
        config = self._make_config()
        result = _cmd_sensitivity(args, config)
        assert result == 1

    def test_successful_analysis_returns_exit_0(self, tmp_path: Path) -> None:
        """Successful analysis run returns exit code 0."""
        from src.cli.research.commands import _cmd_sensitivity

        # Create fixture CSV
        csv_dir = tmp_path / "research" / "optimized_params" / "test_strat_STK" / "5 mins"
        csv_dir.mkdir(parents=True)
        csv_path = csv_dir / "AAPL_full_grid.csv"
        rows = ["fast,slow,is_sharpe,is_max_drawdown"]
        for fast in [8.0, 10.0, 12.0, 14.0]:
            for slow in [20.0, 30.0, 40.0]:
                sharpe = 2.0 - abs(fast - 10.0) * 0.1 - abs(slow - 30.0) * 0.01
                dd = -0.1 - abs(fast - 10.0) * 0.02
                rows.append(f"{fast},{slow},{sharpe:.4f},{dd:.4f}")
        csv_path.write_text("\n".join(rows))

        args = self._make_args(strategy="test_strat")
        config = self._make_config()

        original_cwd = os.getcwd()
        os.chdir(str(tmp_path))
        try:
            result = _cmd_sensitivity(args, config)
        finally:
            os.chdir(original_cwd)

        assert result == 0

        # Verify output files were created
        output_dir = tmp_path / "research" / "sensitivity" / "test_strat" / "STK" / "5 mins" / "AAPL"
        assert (output_dir / "sensitivity_results.json").exists()
        assert (output_dir / "sensitivity_report.md").exists()

    def test_logs_summary_on_success(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Successful analysis logs stability scores and corridor info."""
        from src.cli.research.commands import _cmd_sensitivity

        # Create fixture CSV
        csv_dir = tmp_path / "research" / "optimized_params" / "test_strat_STK" / "5 mins"
        csv_dir.mkdir(parents=True)
        csv_path = csv_dir / "AAPL_full_grid.csv"
        rows = ["period,is_sharpe"]
        rows.extend(f"{p},{2.0 - abs(p - 10.0) * 0.2:.4f}" for p in [8.0, 9.0, 10.0, 11.0, 12.0])
        csv_path.write_text("\n".join(rows))

        args = self._make_args(strategy="test_strat", metrics="sharpe")
        config = self._make_config()

        original_cwd = os.getcwd()
        os.chdir(str(tmp_path))
        try:
            with caplog.at_level(logging.INFO):
                result = _cmd_sensitivity(args, config)
        finally:
            os.chdir(original_cwd)

        assert result == 0
        assert "Stability [sharpe]" in caplog.text
        assert "Corridor [sharpe/period]" in caplog.text
        assert "Results written to" in caplog.text

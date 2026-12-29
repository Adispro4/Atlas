"""Unit tests for backtest reporting CLI integration.

Feature: backtest-reporting, Task 8.4
Tests the `report` subcommand argument parsing, validation, file lookup,
and the auto-report post-sweep hook.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest


if TYPE_CHECKING:
    from pathlib import Path


class TestReportSubcommandParsing:
    """Tests for report subcommand argument parsing."""

    def test_report_valid_args_parsed(self) -> None:
        """Valid --strategy and --symbol are parsed correctly."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["report", "--strategy", "my_sma", "--symbol", "AAPL"])
        assert args.command == "report"
        assert args.strategy == "my_sma"
        assert args.symbol == "AAPL"
        assert args.bar_size == "5 mins"
        assert args.sec_type == "STK"
        assert args.top_n is None

    def test_report_with_top_n_parsed(self) -> None:
        """--top-n is parsed as an integer."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["report", "--strategy", "test", "--symbol", "MSFT", "--top-n", "5"])
        assert args.top_n == 5

    def test_report_with_bar_size_override(self) -> None:
        """--bar-size override is parsed correctly."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["report", "--strategy", "test", "--symbol", "AAPL", "--bar-size", "1 day"])
        assert args.bar_size == "1 day"

    def test_report_with_sec_type_override(self) -> None:
        """--sec-type override is parsed correctly."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["report", "--strategy", "test", "--symbol", "ES", "--sec-type", "FUT"])
        assert args.sec_type == "FUT"

    def test_report_missing_strategy_raises_system_exit(self) -> None:
        """Missing --strategy causes argparse SystemExit."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["report", "--symbol", "AAPL"])

    def test_report_missing_symbol_raises_system_exit(self) -> None:
        """Missing --symbol causes argparse SystemExit."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["report", "--strategy", "test"])


class TestReportCmdValidation:
    """Tests for _cmd_report CLI validation logic."""

    def test_unsafe_strategy_name_returns_exit_1(self, tmp_path: Path) -> None:
        """Unsafe characters in --strategy rejected with exit code 1."""
        from src.cli.research.commands import _cmd_report

        args = MagicMock()
        args.strategy = "bad/strategy"
        args.symbol = "AAPL"
        args.bar_size = "5 mins"
        args.sec_type = "STK"
        args.top_n = None

        config = MagicMock()
        result = _cmd_report(args, config)
        assert result == 1

    def test_unsafe_symbol_returns_exit_1(self, tmp_path: Path) -> None:
        """Unsafe characters in --symbol rejected with exit code 1."""
        from src.cli.research.commands import _cmd_report

        args = MagicMock()
        args.strategy = "valid_name"
        args.symbol = "AA*PL"
        args.bar_size = "5 mins"
        args.sec_type = "STK"
        args.top_n = None

        config = MagicMock()
        result = _cmd_report(args, config)
        assert result == 1

    def test_top_n_zero_returns_exit_1(self, tmp_path: Path) -> None:
        """--top-n=0 rejected with exit code 1."""
        from src.cli.research.commands import _cmd_report

        args = MagicMock()
        args.strategy = "valid"
        args.symbol = "AAPL"
        args.bar_size = "5 mins"
        args.sec_type = "STK"
        args.top_n = 0

        config = MagicMock()
        result = _cmd_report(args, config)
        assert result == 1

    def test_top_n_negative_returns_exit_1(self, tmp_path: Path) -> None:
        """--top-n=-1 rejected with exit code 1."""
        from src.cli.research.commands import _cmd_report

        args = MagicMock()
        args.strategy = "valid"
        args.symbol = "AAPL"
        args.bar_size = "5 mins"
        args.sec_type = "STK"
        args.top_n = -1

        config = MagicMock()
        result = _cmd_report(args, config)
        assert result == 1

    def test_missing_sweep_json_returns_exit_1(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Missing SweepOutput JSON file returns exit code 1 with helpful error."""
        from src.cli.research.commands import _cmd_report

        args = MagicMock()
        args.strategy = "nonexistent"
        args.symbol = "AAPL"
        args.bar_size = "5 mins"
        args.sec_type = "STK"
        args.top_n = None

        config = MagicMock()
        with caplog.at_level(logging.ERROR):
            result = _cmd_report(args, config)

        assert result == 1
        assert any("not found" in r.message.lower() for r in caplog.records)
        assert any("sweep" in r.message.lower() for r in caplog.records)


class TestReportCmdSuccess:
    """Tests for _cmd_report successful execution path."""

    def test_successful_report_generation(self, tmp_path: Path) -> None:
        """Valid sweep JSON triggers successful report generation (exit 0)."""
        from src.cli.research.commands import _cmd_report

        # Create a minimal valid SweepOutput JSON
        sweep_data = {
            "metadata": {
                "strategy_name": "test_strat",
                "symbol": "AAPL",
                "bar_size": "5 mins",
                "sec_type": "STK",
                "source_hash": "abc123",
                "timestamp": "20240101_120000",
                "oos_split_ratio": 0.3,
                "total_combinations": 10,
                "grid_batches": 1,
                "data_start_date": "20210101",
                "data_end_date": "20231231",
            },
            "results": [
                {
                    "rank": 1,
                    "parameters": {"fast_period": 10.0, "slow_period": 30.0},
                    "is_metrics": {"sharpe": 1.5, "sortino": 2.0, "max_drawdown": -0.1},
                    "oos_metrics": {"sharpe": 1.2, "sortino": 1.8, "max_drawdown": -0.12},
                    "composite_score": 0.85,
                }
            ],
        }

        args = MagicMock()
        args.strategy = "test_strat"
        args.symbol = "AAPL"
        args.bar_size = "5 mins"
        args.sec_type = "STK"
        args.top_n = None

        config = MagicMock()
        config.storage.historical_data_path = str(tmp_path / "data")

        mock_store = MagicMock()
        mock_gen = MagicMock()
        mock_gen.generate.return_value = tmp_path / "output"

        with (
            patch("src.cli.research.analysis_commands.ParquetStore", return_value=mock_store),
            patch("src.backtest.reporting.ReportGenerator", return_value=mock_gen),
            patch("pathlib.Path.exists", return_value=True),
            patch("pathlib.Path.read_text", return_value=json.dumps(sweep_data)),
            patch("pathlib.Path.resolve", return_value=tmp_path / "data"),
        ):
            result = _cmd_report(args, config)

        assert result == 0
        mock_gen.generate.assert_called_once()


class TestAutoReportAfterSweep:
    """Tests for _auto_report_after_sweep non-blocking hook."""

    def test_auto_report_called_after_sweep_success(self, tmp_path: Path) -> None:
        """Auto-report hook generates report for each sweep result (mock)."""
        from src.cli.shared import _auto_report_after_sweep

        sweep_data = {
            "metadata": {
                "strategy_name": "test_strat",
                "symbol": "AAPL",
                "bar_size": "5 mins",
                "sec_type": "STK",
                "source_hash": "abc",
                "timestamp": "20240101_120000",
                "oos_split_ratio": 0.3,
                "total_combinations": 10,
                "grid_batches": 1,
            },
            "results": [],
        }

        result_path = tmp_path / "AAPL.json"
        result_path.write_text(json.dumps(sweep_data), encoding="utf-8")
        results = {"AAPL": result_path}

        config = MagicMock()
        config.storage.historical_data_path = str(tmp_path / "data")

        mock_gen = MagicMock()
        mock_gen.generate.return_value = tmp_path / "report_output"

        with (
            patch("src.cli.research.analysis_commands.ParquetStore") as mock_store_cls,
            patch("src.backtest.reporting.ReportGenerator", return_value=mock_gen),
            patch("pathlib.Path.resolve", return_value=tmp_path / "data"),
        ):
            mock_store_cls.return_value = MagicMock()
            _auto_report_after_sweep(results, config)

        mock_gen.generate.assert_called_once()

    def test_auto_report_failure_does_not_abort(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Auto-report failure logs WARNING but does not raise."""
        from src.cli.shared import _auto_report_after_sweep

        result_path = tmp_path / "AAPL.json"
        result_path.write_text("{invalid json", encoding="utf-8")
        results = {"AAPL": result_path}

        config = MagicMock()
        config.storage.historical_data_path = str(tmp_path / "data")

        with (
            caplog.at_level(logging.WARNING),
            patch("pathlib.Path.resolve", return_value=tmp_path / "data"),
        ):
            # Should NOT raise — failures are swallowed
            _auto_report_after_sweep(results, config)

        assert any("failed" in r.message.lower() for r in caplog.records)

    def test_auto_report_empty_results_is_noop(self) -> None:
        """Empty results dict produces no action."""
        from src.cli.shared import _auto_report_after_sweep

        config = MagicMock()
        # Should not raise or log anything
        _auto_report_after_sweep({}, config)

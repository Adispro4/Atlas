"""Additional unit tests for CLI modules — coverage improvement.

Targets shared.py utility functions and key command handlers in commands.py
to raise CLI coverage from 30-32% toward the 80% standard-path threshold.

B-023: CLI modules coverage gap.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# ══════════════════════════════════════════════════════════════════════════════
# shared.py utility functions
# ══════════════════════════════════════════════════════════════════════════════


class TestParseDate:
    """Tests for _parse_date in shared.py."""

    def test_valid_date(self) -> None:
        from src.cli.shared import _parse_date

        result = _parse_date("20240115", "--start")
        assert result == datetime(2024, 1, 15, tzinfo=UTC)

    def test_valid_date_month_boundary(self) -> None:
        from src.cli.shared import _parse_date

        result = _parse_date("20241231", "--end")
        assert result.month == 12
        assert result.day == 31

    def test_invalid_length_exits(self) -> None:
        from src.cli.shared import _parse_date

        with pytest.raises(SystemExit) as exc_info:
            _parse_date("2024011", "--start")
        assert exc_info.value.code == 1

    def test_non_digit_exits(self) -> None:
        from src.cli.shared import _parse_date

        with pytest.raises(SystemExit) as exc_info:
            _parse_date("2024abcd", "--start")
        assert exc_info.value.code == 1

    def test_invalid_calendar_date_exits(self) -> None:
        from src.cli.shared import _parse_date

        with pytest.raises(SystemExit) as exc_info:
            _parse_date("20241332", "--start")  # month 13
        assert exc_info.value.code == 1

    def test_feb_30_exits(self) -> None:
        from src.cli.shared import _parse_date

        with pytest.raises(SystemExit) as exc_info:
            _parse_date("20240230", "--end")  # Feb 30
        assert exc_info.value.code == 1


class TestValidateBarSize:
    """Tests for _validate_bar_size in shared.py."""

    def test_valid_bar_size(self) -> None:
        from src.cli.shared import _validate_bar_size

        # Should not exit
        _validate_bar_size("5 mins")

    def test_valid_1_day(self) -> None:
        from src.cli.shared import _validate_bar_size

        _validate_bar_size("1 day")

    def test_invalid_bar_size_exits(self) -> None:
        from src.cli.shared import _validate_bar_size

        with pytest.raises(SystemExit) as exc_info:
            _validate_bar_size("7 mins")
        assert exc_info.value.code == 1


class TestValidateSecType:
    """Tests for _validate_sec_type in shared.py."""

    def test_opt_exits(self) -> None:
        from src.cli.shared import _validate_sec_type

        with pytest.raises(SystemExit) as exc_info:
            _validate_sec_type("OPT")
        assert exc_info.value.code == 1

    def test_fut_exits(self) -> None:
        from src.cli.shared import _validate_sec_type

        with pytest.raises(SystemExit) as exc_info:
            _validate_sec_type("FUT")
        assert exc_info.value.code == 1

    def test_stk_does_not_exit(self) -> None:
        from src.cli.shared import _validate_sec_type

        # STK is valid — should not exit
        _validate_sec_type("STK")


class TestParseSymbolsArg:
    """Tests for _parse_symbols_arg in shared.py."""

    def test_single_symbol(self) -> None:
        from src.cli.shared import _parse_symbols_arg

        assert _parse_symbols_arg("AAPL") == ["AAPL"]

    def test_multiple_symbols(self) -> None:
        from src.cli.shared import _parse_symbols_arg

        assert _parse_symbols_arg("AAPL, MSFT, GOOG") == ["AAPL", "MSFT", "GOOG"]

    def test_empty_string(self) -> None:
        from src.cli.shared import _parse_symbols_arg

        assert _parse_symbols_arg("") == []

    def test_strips_whitespace(self) -> None:
        from src.cli.shared import _parse_symbols_arg

        result = _parse_symbols_arg("  AAPL ,  MSFT  ")
        assert result == ["AAPL", "MSFT"]

    def test_filters_empty_tokens(self) -> None:
        from src.cli.shared import _parse_symbols_arg

        result = _parse_symbols_arg("AAPL,,MSFT,")
        assert result == ["AAPL", "MSFT"]


class TestComputeDefaultSweepDates:
    """Tests for _compute_default_sweep_dates in shared.py."""

    def test_returns_tuple_of_strings(self) -> None:
        from src.cli.shared import _compute_default_sweep_dates

        start, end = _compute_default_sweep_dates()
        assert isinstance(start, str)
        assert isinstance(end, str)
        assert len(start) == 8
        assert len(end) == 8
        assert start.isdigit()
        assert end.isdigit()

    def test_start_before_end(self) -> None:
        from src.cli.shared import _compute_default_sweep_dates

        start, end = _compute_default_sweep_dates()
        assert int(start) < int(end)


class TestProgressCallback:
    """Tests for _progress_callback in shared.py."""

    def test_logs_progress(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        from src.cli.shared import _progress_callback

        event = MagicMock()
        event.event_type = "chunk_complete"
        event.symbol = "AAPL"
        event.symbols_completed = 1
        event.symbols_total = 5
        event.bars_downloaded = 1000
        event.percentage = 20.0
        with caplog.at_level(logging.INFO):
            _progress_callback(event)
        assert "AAPL" in caplog.text


class TestPrintPipelineSummary:
    """Tests for _print_pipeline_summary in shared.py."""

    def test_prints_basic_summary(self, capsys: pytest.CaptureFixture[str]) -> None:
        from src.cli.shared import _print_pipeline_summary

        result = MagicMock()
        result.strategy_name = "test_strategy"
        result.status = "approved"
        result.total_duration_seconds = 12.5
        result.candidate_results = []
        result.winner_symbol = None
        result.winner_rank = None
        result.discard_reason = None
        result.error_message = None
        result.summary = "Pipeline completed"
        _print_pipeline_summary(result)
        captured = capsys.readouterr()
        assert "test_strategy" in captured.out
        assert "approved" in captured.out

    def test_prints_winner(self, capsys: pytest.CaptureFixture[str]) -> None:
        from src.cli.shared import _print_pipeline_summary

        result = MagicMock()
        result.strategy_name = "test_strategy"
        result.status = "approved"
        result.total_duration_seconds = 10.0
        result.winner_symbol = "AAPL"
        result.winner_rank = 1
        result.discard_reason = None
        result.error_message = None
        result.summary = "Winner: AAPL"
        result.candidate_results = []
        _print_pipeline_summary(result)
        captured = capsys.readouterr()
        assert "AAPL" in captured.out

    def test_prints_candidates_table(self, capsys: pytest.CaptureFixture[str]) -> None:
        from src.cli.shared import _print_pipeline_summary

        candidate = MagicMock()
        candidate.symbol = "AAPL"
        candidate.rank = 1
        candidate.status = "approved"
        candidate.is_winner = True
        result = MagicMock()
        result.strategy_name = "test"
        result.status = "approved"
        result.total_duration_seconds = 5.0
        result.candidate_results = [candidate]
        result.winner_symbol = "AAPL"
        result.winner_rank = 1
        result.discard_reason = None
        result.error_message = None
        result.summary = "Done"
        _print_pipeline_summary(result)
        captured = capsys.readouterr()
        assert "AAPL" in captured.out
        assert "*" in captured.out  # winner mark

    def test_prints_discard_reason(self, capsys: pytest.CaptureFixture[str]) -> None:
        from src.cli.shared import _print_pipeline_summary

        result = MagicMock()
        result.strategy_name = "test"
        result.status = "discarded"
        result.total_duration_seconds = 3.0
        result.candidate_results = []
        result.winner_symbol = None
        result.winner_rank = None
        result.discard_reason = "Sharpe too low"
        result.error_message = None
        result.summary = "Discarded"
        _print_pipeline_summary(result)
        captured = capsys.readouterr()
        assert "Sharpe too low" in captured.out

    def test_prints_error_message(self, capsys: pytest.CaptureFixture[str]) -> None:
        from src.cli.shared import _print_pipeline_summary

        result = MagicMock()
        result.strategy_name = "test"
        result.status = "error"
        result.total_duration_seconds = 1.0
        result.candidate_results = []
        result.winner_symbol = None
        result.winner_rank = None
        result.discard_reason = None
        result.error_message = "DB unreachable"
        result.summary = "Failed"
        _print_pipeline_summary(result)
        captured = capsys.readouterr()
        assert "DB unreachable" in captured.out


# ══════════════════════════════════════════════════════════════════════════════
# shared.py — _build_pipeline
# ══════════════════════════════════════════════════════════════════════════════


class TestBuildPipeline:
    """Tests for _build_pipeline in shared.py."""

    def test_missing_config_file_raises(self) -> None:
        from src.cli.shared import _build_pipeline

        args = argparse.Namespace(config_override="nonexistent_config.yaml")
        config = MagicMock()
        config.storage.historical_data_path = "mock_data"
        with pytest.raises(FileNotFoundError):
            _build_pipeline(args, config)

    def test_default_config_path_not_found(self) -> None:
        from src.cli.shared import _build_pipeline

        args = argparse.Namespace(config_override=None)
        config = MagicMock()
        config.storage.historical_data_path = "mock_data"
        with (
            patch("src.cli.shared.Path.exists", return_value=False),
            pytest.raises(FileNotFoundError, match="Sweep config file not found"),
        ):
            _build_pipeline(args, config)


# ══════════════════════════════════════════════════════════════════════════════
# shared.py — _auto_evaluate_after_sweep
# ══════════════════════════════════════════════════════════════════════════════


class TestAutoEvaluateAfterSweep:
    """Tests for _auto_evaluate_after_sweep in shared.py."""

    def test_empty_results_returns_immediately(self) -> None:
        from src.cli.shared import _auto_evaluate_after_sweep

        # Should not raise when results is empty
        _auto_evaluate_after_sweep({}, MagicMock())

    def test_pipeline_init_failure_logs_and_returns(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        from src.cli.shared import _auto_evaluate_after_sweep

        config = MagicMock()
        config.storage.strategy_registry_db = "nonexistent.sqlite"
        results = {"AAPL": Path("fake.json")}
        with (
            patch("src.backtest.evaluation.EvaluationPipeline", side_effect=RuntimeError("init failed")),
            caplog.at_level(logging.ERROR),
        ):
            _auto_evaluate_after_sweep(results, config)
        assert "init failed" in caplog.text


class TestAutoReportAfterSweep:
    """Tests for _auto_report_after_sweep in shared.py."""

    def test_empty_results_returns_immediately(self) -> None:
        from src.cli.shared import _auto_report_after_sweep

        _auto_report_after_sweep({}, MagicMock())


# ══════════════════════════════════════════════════════════════════════════════
# commands.py — _cmd_pipeline
# ══════════════════════════════════════════════════════════════════════════════


_CMDS = "src.cli.research.commands"
_CMDS_SWEEP = "src.cli.research.sweep_commands"
_CMDS_DATA = "src.cli.research.data_commands"
_CMDS_ANALYSIS = "src.cli.research.analysis_commands"


def _make_config_mock() -> MagicMock:
    """Create a minimal SystemConfig mock for CLI tests."""
    config = MagicMock()
    config.storage.historical_data_path = "mock_data"
    config.storage.strategy_registry_db = "mock_registry.sqlite"
    config.storage.log_dir = "mock_logs"
    config.logging.level = "WARNING"
    config.logging.rotate_max_mb = 50
    config.logging.retention_days = 90
    config.backtest.default_slippage_bps = 2
    config.backtest.oos_split_ratio = 0.3
    config.backtest.transaction_costs = {}
    return config


class TestCmdPipeline:
    """Tests for _cmd_pipeline command handler."""

    def test_neither_strategy_nor_from_sweep_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_pipeline

        args = argparse.Namespace(
            strategy=None,
            symbols=None,
            from_sweep=None,
            config_override=None,
            initial_capital=100000,
            top_n=5,
            skip_zipline=False,
            with_sensitivity=False,
            source="manual",
            start=None,
            end=None,
        )
        result = _cmd_pipeline(args, _make_config_mock())
        assert result == 1

    def test_both_strategy_and_from_sweep_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_pipeline

        args = argparse.Namespace(
            strategy="test_strat",
            symbols="AAPL",
            from_sweep="sweep.json",
            config_override=None,
            initial_capital=100000,
            top_n=5,
            skip_zipline=False,
            with_sensitivity=False,
            source="manual",
            start=None,
            end=None,
        )
        result = _cmd_pipeline(args, _make_config_mock())
        assert result == 1

    def test_from_sweep_build_pipeline_fails(self) -> None:
        from src.cli.research.commands import _cmd_pipeline

        args = argparse.Namespace(
            strategy=None,
            symbols=None,
            from_sweep="sweep.json",
            config_override="nonexistent.yaml",
            initial_capital=100000,
            top_n=5,
            skip_zipline=False,
            with_sensitivity=False,
            source="manual",
            start=None,
            end=None,
        )
        result = _cmd_pipeline(args, _make_config_mock())
        assert result == 1

    def test_strategy_path_not_found_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_pipeline

        args = argparse.Namespace(
            strategy="nonexistent_strategy",
            symbols="AAPL",
            from_sweep=None,
            config_override=None,
            initial_capital=100000,
            top_n=5,
            skip_zipline=False,
            with_sensitivity=False,
            source="manual",
            start=None,
            end=None,
        )
        with patch(f"{_CMDS_SWEEP}._build_pipeline") as mock_build:
            mock_build.return_value = MagicMock()
            result = _cmd_pipeline(args, _make_config_mock())
        assert result == 1


class TestCmdDownload:
    """Tests for _cmd_download command handler."""

    def test_start_after_end_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_download

        args = argparse.Namespace(
            symbols="AAPL",
            bar_size="5 mins",
            start="20240201",
            end="20240101",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            universe=None,
        )
        with patch(f"{_CMDS_DATA}._warn_metadata_orphans", return_value=[]):
            result = _cmd_download(args, _make_config_mock())
        assert result == 1

    def test_invalid_symbols_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_download

        args = argparse.Namespace(
            symbols="",
            bar_size="5 mins",
            start="20240101",
            end="20240201",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            universe=None,
        )
        with (
            patch(f"{_CMDS_DATA}._warn_metadata_orphans", return_value=[]),
            patch(
                "src.data.historical.download_service.StandaloneDownloadService.validate_symbols",
                side_effect=ValueError("no symbols"),
            ),
        ):
            result = _cmd_download(args, _make_config_mock())
        assert result == 1


class TestCmdSweep:
    """Tests for _cmd_sweep command handler."""

    def test_start_after_end_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_sweep

        args = argparse.Namespace(
            strategy="test_strat",
            symbols="AAPL",
            bar_size="5 mins",
            start="20240201",
            end="20240101",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            config_override=None,
            auto_evaluate=False,
            auto_report=False,
            full_pipeline=False,
            register=False,
        )
        result = _cmd_sweep(args, _make_config_mock())
        assert result == 1

    def test_strategy_file_not_found_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_sweep

        args = argparse.Namespace(
            strategy="nonexistent_strategy_xyz",
            symbols="AAPL",
            bar_size="5 mins",
            start="20200101",
            end="20240101",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            config_override=None,
            auto_evaluate=False,
            auto_report=False,
            full_pipeline=False,
            register=False,
        )
        result = _cmd_sweep(args, _make_config_mock())
        assert result == 1


class TestCmdEvaluate:
    """Tests for _cmd_evaluate command handler."""

    def test_invalid_strategy_name_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_evaluate

        args = argparse.Namespace(
            strategy="INVALID-NAME!!",  # Invalid strategy name pattern
            all_screened=False,
            sweep_json=None,
            config_override=None,
        )
        result = _cmd_evaluate(args, _make_config_mock())
        assert result == 1


class TestCmdReport:
    """Tests for _cmd_report command handler."""

    def test_unsafe_strategy_name_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_report

        args = argparse.Namespace(
            strategy="../../hack",  # Contains unsafe path chars
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            top_n=5,
        )
        result = _cmd_report(args, _make_config_mock())
        assert result == 1

    def test_unsafe_symbol_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_report

        args = argparse.Namespace(
            strategy="valid_name",
            symbol="../../hack",  # Contains unsafe path chars
            bar_size="5 mins",
            sec_type="STK",
            top_n=5,
        )
        result = _cmd_report(args, _make_config_mock())
        assert result == 1


class TestCmdNormalize:
    """Tests for _cmd_normalize command handler."""

    def test_invalid_symbol_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_normalize

        args = argparse.Namespace(
            symbols="",  # Empty string → validation failure
            bar_size="5 mins",
            all_symbols=False,
            start=None,
            end=None,
            sec_type="STK",
        )
        config = _make_config_mock()
        result = _cmd_normalize(args, config)
        assert result == 1

    def test_start_after_end_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_normalize

        args = argparse.Namespace(
            symbols="AAPL",
            bar_size="5 mins",
            all_symbols=False,
            start="20240201",
            end="20240101",
            sec_type="STK",
        )
        config = _make_config_mock()
        result = _cmd_normalize(args, config)
        assert result == 1


class TestCmdReconcileMetadata:
    """Tests for _cmd_reconcile_metadata command handler."""

    def test_no_metadata_db_returns_0(self) -> None:
        from src.cli.research.commands import _cmd_reconcile_metadata

        config = _make_config_mock()
        # historical_data_path doesn't exist → metadata.sqlite doesn't exist → early return
        config.storage.historical_data_path = "nonexistent_path_xyz"
        result = _cmd_reconcile_metadata(config)
        assert result == 0

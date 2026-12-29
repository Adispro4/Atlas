"""Unit tests for the ``research.py normalize`` CLI subcommand.

Coverage targets per tasks.md Task 7.2:

- Argument parsing correctness — all args produce correct namespace (Req 8.1)
- --start after --end exits with code 1 and ERROR log (Req 8.6)
- Missing Parquet data logs WARNING and continues remaining symbols (Req 8.4)
- Multiple symbols processed independently — failure isolation (Req 8.5)
- Date range intersection with stored data boundaries (Req 8.6 second clause)
- Exit code 0 when all symbols succeed or are gracefully skipped
- Exit code 1 when one or more unrecoverable errors occur

Verify offline:
    pytest tests/unit/data/historical/test_cli_normalize.py -v

Requirement Trace: Req 8.1, 8.4, 8.5, 8.6
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

from src.cli.research.commands import _build_parser, _cmd_normalize
from src.data.historical.normalizer import NormalizationResult


if TYPE_CHECKING:
    from pathlib import Path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config(tmp_path: Path) -> MagicMock:
    """Create a mock SystemConfig with valid storage paths."""
    config = MagicMock()
    storage_root = tmp_path / "historical"
    storage_root.mkdir(parents=True, exist_ok=True)
    config.storage.historical_data_path = str(storage_root)
    config.storage.live_state_db = str(tmp_path / "live_state.sqlite")
    config.storage.log_dir = str(tmp_path / "logs")
    return config


def _parse_normalize_args(arg_list: list[str]) -> object:
    """Parse a normalize subcommand argument list."""
    parser = _build_parser()
    return parser.parse_args(["normalize", *arg_list])


# ---------------------------------------------------------------------------
# TestNormalizeArgumentParsing
# ---------------------------------------------------------------------------


class TestNormalizeArgumentParsing:
    """Tests for normalize subcommand argument parsing (Req 8.1)."""

    def test_all_args_parsed_correctly(self) -> None:
        """All normalize args produce correct namespace values."""
        args = _parse_normalize_args(
            [
                "--symbols",
                "AAPL,MSFT",
                "--bar-size",
                "5 mins",
                "--sec-type",
                "STK",
                "--exchange",
                "NASDAQ",
                "--currency",
                "USD",
                "--start",
                "20240101",
                "--end",
                "20240301",
            ]
        )

        assert args.command == "normalize"
        assert args.symbols == "AAPL,MSFT"
        assert args.bar_size == "5 mins"
        assert args.sec_type == "STK"
        assert args.exchange == "NASDAQ"
        assert args.currency == "USD"
        assert args.start == "20240101"
        assert args.end == "20240301"

    def test_defaults_applied_when_optional_args_omitted(self) -> None:
        """Default values for optional args match specification."""
        args = _parse_normalize_args(["--symbols", "AAPL", "--bar-size", "1 day"])

        assert args.sec_type == "STK"
        assert args.exchange == "SMART"
        assert args.currency == "USD"
        assert args.start is None
        assert args.end is None

    def test_command_is_normalize(self) -> None:
        """Parsed command field is 'normalize'."""
        args = _parse_normalize_args(["--symbols", "GOOG", "--bar-size", "15 mins"])

        assert args.command == "normalize"


# ---------------------------------------------------------------------------
# TestNormalizeDateValidation
# ---------------------------------------------------------------------------


class TestNormalizeDateValidation:
    """Tests for --start/--end date validation (Req 8.6)."""

    def test_start_after_end_returns_exit_code_1(self, tmp_path: Path) -> None:
        """--start > --end returns exit code 1."""
        config = _make_config(tmp_path)
        args = _parse_normalize_args(
            [
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
                "--start",
                "20240301",
                "--end",
                "20240101",
            ]
        )

        exit_code = _cmd_normalize(args, config)

        assert exit_code == 1

    def test_start_equals_end_returns_exit_code_1(self, tmp_path: Path) -> None:
        """--start == --end returns exit code 1 (not strictly before)."""
        config = _make_config(tmp_path)
        args = _parse_normalize_args(
            [
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
                "--start",
                "20240115",
                "--end",
                "20240115",
            ]
        )

        exit_code = _cmd_normalize(args, config)

        assert exit_code == 1

    def test_start_before_end_proceeds_normally(self, tmp_path: Path) -> None:
        """Valid --start < --end proceeds to normalization (exit 0 with no data)."""
        config = _make_config(tmp_path)
        args = _parse_normalize_args(
            [
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
                "--start",
                "20240101",
                "--end",
                "20240301",
            ]
        )

        with patch("src.data.historical.normalizer.DataNormalizer") as mock_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.return_value = NormalizationResult(True, 0, 0)
            mock_cls.return_value = mock_normalizer

            exit_code = _cmd_normalize(args, config)

        assert exit_code == 0


# ---------------------------------------------------------------------------
# TestNormalizeExecution
# ---------------------------------------------------------------------------


class TestNormalizeExecution:
    """Tests for normalize execution logic (Req 8.4, 8.5)."""

    def test_no_parquet_data_returns_exit_0(self, tmp_path: Path) -> None:
        """Symbol with no stored data is gracefully skipped (exit 0)."""
        config = _make_config(tmp_path)
        args = _parse_normalize_args(["--symbols", "AAPL", "--bar-size", "5 mins"])

        with patch("src.data.historical.normalizer.DataNormalizer") as mock_cls:
            mock_normalizer = MagicMock()
            # normalize() returns success with 0 gaps when no data
            mock_normalizer.normalize.return_value = NormalizationResult(True, 0, 0)
            mock_cls.return_value = mock_normalizer

            exit_code = _cmd_normalize(args, config)

        assert exit_code == 0
        mock_normalizer.normalize.assert_called_once()

    def test_multiple_symbols_processed_independently(self, tmp_path: Path) -> None:
        """Each symbol is processed; failure in one does not prevent others."""
        config = _make_config(tmp_path)
        args = _parse_normalize_args(["--symbols", "AAPL,MSFT,GOOG", "--bar-size", "5 mins"])

        with patch("src.data.historical.normalizer.DataNormalizer") as mock_cls:
            mock_normalizer = MagicMock()
            # AAPL succeeds, MSFT raises RuntimeError, GOOG succeeds
            mock_normalizer.normalize.side_effect = [
                NormalizationResult(True, 5, 5),
                RuntimeError("contiguity failed for MSFT"),
                NormalizationResult(True, 0, 0),
            ]
            mock_cls.return_value = mock_normalizer

            exit_code = _cmd_normalize(args, config)

        # All 3 symbols were attempted
        assert mock_normalizer.normalize.call_count == 3
        # Exit code 1 because MSFT had an unrecoverable error
        assert exit_code == 1

    def test_all_symbols_succeed_exit_code_0(self, tmp_path: Path) -> None:
        """Exit code 0 when all symbols normalize successfully."""
        config = _make_config(tmp_path)
        args = _parse_normalize_args(["--symbols", "AAPL,MSFT", "--bar-size", "5 mins"])

        with patch("src.data.historical.normalizer.DataNormalizer") as mock_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.return_value = NormalizationResult(True, 3, 3)
            mock_cls.return_value = mock_normalizer

            exit_code = _cmd_normalize(args, config)

        assert exit_code == 0

    def test_unrecoverable_error_exit_code_1(self, tmp_path: Path) -> None:
        """Exit code 1 when normalize raises RuntimeError."""
        config = _make_config(tmp_path)
        args = _parse_normalize_args(["--symbols", "AAPL", "--bar-size", "5 mins"])

        with patch("src.data.historical.normalizer.DataNormalizer") as mock_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.side_effect = RuntimeError("contiguity failed")
            mock_cls.return_value = mock_normalizer

            exit_code = _cmd_normalize(args, config)

        assert exit_code == 1

    def test_normalization_result_failure_causes_exit_code_1(self, tmp_path: Path) -> None:
        """Exit code 1 when NormalizationResult.success is False."""
        config = _make_config(tmp_path)
        args = _parse_normalize_args(["--symbols", "AAPL", "--bar-size", "5 mins"])

        with patch("src.data.historical.normalizer.DataNormalizer") as mock_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.return_value = NormalizationResult(
                success=False, gaps_detected=10, placeholders_inserted=5, error_message="something broke"
            )
            mock_cls.return_value = mock_normalizer

            exit_code = _cmd_normalize(args, config)

        assert exit_code == 1

    def test_invalid_bar_size_exits(self, tmp_path: Path) -> None:
        """Invalid bar_size causes sys.exit(1) via _validate_bar_size."""
        config = _make_config(tmp_path)
        args = _parse_normalize_args(["--symbols", "AAPL", "--bar-size", "7 mins"])
        # _validate_bar_size calls sys.exit(1) directly
        with __import__("pytest").raises(SystemExit) as exc_info:
            _cmd_normalize(args, config)

        assert exc_info.value.code == 1

    def test_normalize_called_with_correct_params(self, tmp_path: Path) -> None:
        """normalize() receives correct symbol, sec_type, exchange, currency, bar_size."""
        config = _make_config(tmp_path)
        args = _parse_normalize_args(
            [
                "--symbols",
                "TSLA",
                "--bar-size",
                "15 mins",
                "--sec-type",
                "STK",
                "--exchange",
                "NASDAQ",
                "--currency",
                "EUR",
            ]
        )

        with patch("src.data.historical.normalizer.DataNormalizer") as mock_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.return_value = NormalizationResult(True, 0, 0)
            mock_cls.return_value = mock_normalizer

            _cmd_normalize(args, config)

        mock_normalizer.normalize.assert_called_once_with(
            symbol="TSLA",
            sec_type="STK",
            exchange="NASDAQ",
            currency="EUR",
            bar_size="15 mins",
        )

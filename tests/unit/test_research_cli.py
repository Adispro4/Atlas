"""Unit tests for research.py CLI argument parsing and dispatch.

Covers:
- Valid args parsing produces correct namespace
- Missing --symbols causes SystemExit
- Invalid bar-size rejection
- Start >= end rejection
- Invalid date format rejection
- --sec-type OPT/FUT "Not yet implemented" exit code 1
- _cmd_download calls service with correct parameters (mock service)
- MarketHoursError handled gracefully (exit code 1)
- IBKRConnectionError handled gracefully (exit code 1)
"""

from __future__ import annotations

import argparse
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch


if TYPE_CHECKING:
    from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.cli.research.commands import _build_parser, _cmd_download
from src.cli.shared import _parse_date, _progress_callback, _validate_bar_size, _validate_sec_type
from src.core.const import VALID_BAR_SIZES
from src.core.errors import IBKRConnectionError, MarketHoursError
from src.data.historical.models import BatchResult, ContractResult
from src.data.historical.progress import ProgressEvent


# ---------------------------------------------------------------------------
# Patch targets
# ---------------------------------------------------------------------------

_DOWNLOAD_SERVICE_TARGET: str = "src.data.historical.download_service.StandaloneDownloadService"
"""Patch target for StandaloneDownloadService.

``research._cmd_download()`` performs a function-local
``from src.data.historical.download_service import StandaloneDownloadService``,
so the name is never bound on the ``research`` module and
``patch("research.StandaloneDownloadService")`` fails with AttributeError.
Patching the definition site works because the deferred import re-resolves the
attribute on every call.
"""


# ---------------------------------------------------------------------------
# Parser tests
# ---------------------------------------------------------------------------


class TestBuildParser:
    """Tests for _build_parser() argument parsing."""

    def test_download_valid_args(self) -> None:
        """Valid download args produce correct namespace."""
        parser = _build_parser()
        args = parser.parse_args(
            [
                "--config",
                "config/config.yaml",
                "download",
                "--symbols",
                "AAPL,MSFT",
                "--bar-size",
                "5 mins",
                "--start",
                "20240101",
                "--end",
                "20240201",
                "--sec-type",
                "STK",
                "--exchange",
                "NYSE",
                "--currency",
                "EUR",
            ]
        )
        assert args.command == "download"
        assert args.config == "config/config.yaml"
        assert args.symbols == "AAPL,MSFT"
        assert args.bar_size == "5 mins"
        assert args.start == "20240101"
        assert args.end == "20240201"
        assert args.sec_type == "STK"
        assert args.exchange == "NYSE"
        assert args.currency == "EUR"

    def test_download_defaults(self) -> None:
        """Download subcommand uses correct defaults."""
        parser = _build_parser()
        args = parser.parse_args(
            [
                "download",
                "--symbols",
                "GOOG",
                "--start",
                "20230601",
            ]
        )
        assert args.bar_size == "1 day"
        assert args.end is None
        assert args.sec_type == "STK"
        assert args.exchange == "SMART"
        assert args.currency == "USD"
        assert args.config is None

    def test_download_missing_symbols_exits(self) -> None:
        """Missing --symbols causes SystemExit."""
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["download", "--start", "20240101"])

    def test_download_missing_start_exits(self) -> None:
        """Missing --start causes SystemExit."""
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["download", "--symbols", "AAPL"])

    def test_sec_type_invalid_choice_exits(self) -> None:
        """Invalid --sec-type value causes SystemExit at parse time."""
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(
                [
                    "download",
                    "--symbols",
                    "AAPL",
                    "--start",
                    "20240101",
                    "--sec-type",
                    "INVALID",
                ]
            )

    def test_stub_subcommands_parse(self) -> None:
        """Stub subcommands (generate, registry) parse without error."""
        parser = _build_parser()
        for cmd in ("generate", "registry"):
            args = parser.parse_args([cmd])
            assert args.command == cmd


# ---------------------------------------------------------------------------
# Date parsing tests
# ---------------------------------------------------------------------------


class TestParseDate:
    """Tests for _parse_date() helper."""

    def test_valid_date(self) -> None:
        """Valid YYYYMMDD string parses to correct UTC datetime."""
        result = _parse_date("20240315", "--start")
        assert result == datetime(2024, 3, 15, tzinfo=UTC)

    def test_invalid_format_non_digits(self) -> None:
        """Non-digit characters cause SystemExit."""
        with pytest.raises(SystemExit) as exc_info:
            _parse_date("2024-315", "--start")
        assert exc_info.value.code == 1

    def test_invalid_format_wrong_length(self) -> None:
        """Wrong length string causes SystemExit."""
        with pytest.raises(SystemExit) as exc_info:
            _parse_date("202401", "--start")
        assert exc_info.value.code == 1

    def test_invalid_calendar_date(self) -> None:
        """Invalid calendar date (e.g. Feb 30) causes SystemExit."""
        with pytest.raises(SystemExit) as exc_info:
            _parse_date("20240230", "--end")
        assert exc_info.value.code == 1

    def test_invalid_month(self) -> None:
        """Month 13 causes SystemExit."""
        with pytest.raises(SystemExit) as exc_info:
            _parse_date("20241301", "--start")
        assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# Bar size validation tests
# ---------------------------------------------------------------------------


class TestValidateBarSize:
    """Tests for _validate_bar_size() helper."""

    def test_valid_bar_sizes_pass(self) -> None:
        """All valid bar sizes do not raise."""
        for bs in VALID_BAR_SIZES:
            _validate_bar_size(bs)

    def test_invalid_bar_size_exits(self) -> None:
        """Invalid bar size causes SystemExit."""
        with pytest.raises(SystemExit) as exc_info:
            _validate_bar_size("2 days")
        assert exc_info.value.code == 1

    def test_invalid_bar_size_random_string_exits(self) -> None:
        """Random string causes SystemExit."""
        with pytest.raises(SystemExit) as exc_info:
            _validate_bar_size("foobar")
        assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# Sec type validation tests
# ---------------------------------------------------------------------------


class TestValidateSecType:
    """Tests for _validate_sec_type() helper."""

    def test_stk_passes(self) -> None:
        """STK does not cause SystemExit."""
        _validate_sec_type("STK")

    def test_opt_exits(self) -> None:
        """OPT causes SystemExit with 'Not yet implemented' message."""
        with pytest.raises(SystemExit) as exc_info:
            _validate_sec_type("OPT")
        assert exc_info.value.code == 1

    def test_fut_exits(self) -> None:
        """FUT causes SystemExit with 'Not yet implemented' message."""
        with pytest.raises(SystemExit) as exc_info:
            _validate_sec_type("FUT")
        assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# _cmd_download tests
# ---------------------------------------------------------------------------


def _make_config() -> MagicMock:
    """Create a mock SystemConfig with required attributes."""
    config = MagicMock()
    config.storage.historical_data_path = "C:/test_data/historical"
    config.storage.live_state_db = "C:/test_data/live_state.sqlite"
    config.ibkr = MagicMock()
    config.ibkr.host = "127.0.0.1"
    config.ibkr.port = 7497
    config.ibkr.client_id_paper = 2
    config.ibkr.trading_mode = "paper"
    return config


def _make_args(
    symbols: str = "AAPL",
    bar_size: str = "1 day",
    start: str = "20240101",
    end: str | None = "20240201",
    sec_type: str = "STK",
    exchange: str = "SMART",
    currency: str = "USD",
) -> argparse.Namespace:
    """Create a mock args namespace for download command."""
    return argparse.Namespace(
        symbols=symbols,
        bar_size=bar_size,
        start=start,
        end=end,
        sec_type=sec_type,
        exchange=exchange,
        currency=currency,
        command="download",
    )


class TestCmdDownload:
    """Tests for _cmd_download() function.

    Patch target note: ``research._cmd_download()`` imports
    ``StandaloneDownloadService`` *inside* the function body (a deliberate
    deferred import — the download service pulls in ``ibapi``, which must not
    become a hard dependency of merely importing ``research``). Consequently
    ``research.StandaloneDownloadService`` never exists as a module attribute
    and patching it raises ``AttributeError: <module 'research'> does not have
    the attribute 'StandaloneDownloadService'``.

    The correct target is the definition site. Because the import is resolved
    at call time, patching the source module attribute is picked up by the
    function-local ``from ... import ...`` on every invocation.
    """

    @patch(_DOWNLOAD_SERVICE_TARGET)
    def test_successful_download(self, mock_service_cls: MagicMock) -> None:
        """Successful download returns exit code 0."""
        mock_instance = MagicMock()
        mock_service_cls.return_value = mock_instance
        mock_service_cls.validate_symbols.return_value = ["AAPL"]
        mock_instance.run_batch.return_value = BatchResult(
            total_contracts=1,
            results=[
                ContractResult(
                    symbol="AAPL",
                    sec_type="STK",
                    bar_size="1 day",
                    status="success",
                    bars_downloaded=30,
                ),
            ],
        )

        args = _make_args()
        config = _make_config()
        result = _cmd_download(args, config)
        assert result == 0

    @patch(_DOWNLOAD_SERVICE_TARGET)
    def test_end_none_defaults_to_today(self, mock_service_cls: MagicMock) -> None:
        """When --end is None, end_date defaults to today midnight UTC."""
        mock_instance = MagicMock()
        mock_service_cls.return_value = mock_instance
        mock_service_cls.validate_symbols.return_value = ["AAPL"]
        mock_instance.run_batch.return_value = BatchResult(
            total_contracts=1,
            results=[
                ContractResult(
                    symbol="AAPL",
                    sec_type="STK",
                    bar_size="1 day",
                    status="success",
                    bars_downloaded=30,
                ),
            ],
        )

        # Use a start date well in the past so start < today is guaranteed
        args = _make_args(start="20200101", end=None)
        config = _make_config()
        result = _cmd_download(args, config)

        assert result == 0
        # Verify run_batch was called — confirms end=None didn't crash
        mock_instance.run_batch.assert_called_once()
        # Verify end_date passed to run_batch is today midnight UTC
        call_kwargs = mock_instance.run_batch.call_args.kwargs
        end_date_used = call_kwargs["end_date"]
        now_utc = datetime.now(tz=UTC)
        assert end_date_used.year == now_utc.year
        assert end_date_used.month == now_utc.month
        assert end_date_used.day == now_utc.day
        assert end_date_used.hour == 0
        assert end_date_used.minute == 0
        assert end_date_used.second == 0

    @patch(_DOWNLOAD_SERVICE_TARGET)
    def test_market_hours_error_returns_1(self, mock_service_cls: MagicMock) -> None:
        """MarketHoursError during run_batch returns exit code 1."""
        mock_instance = MagicMock()
        mock_service_cls.return_value = mock_instance
        mock_service_cls.validate_symbols.return_value = ["AAPL"]
        mock_instance.run_batch.side_effect = MarketHoursError("Market is open and live positions exist")

        args = _make_args()
        config = _make_config()
        result = _cmd_download(args, config)
        assert result == 1

    @patch(_DOWNLOAD_SERVICE_TARGET)
    def test_connection_error_returns_1(self, mock_service_cls: MagicMock) -> None:
        """IBKRConnectionError during run_batch returns exit code 1."""
        mock_instance = MagicMock()
        mock_service_cls.return_value = mock_instance
        mock_service_cls.validate_symbols.return_value = ["AAPL"]
        mock_instance.run_batch.side_effect = IBKRConnectionError(message="Connection refused")

        args = _make_args()
        config = _make_config()
        result = _cmd_download(args, config)
        assert result == 1

    def test_invalid_bar_size_exits(self) -> None:
        """Invalid bar size causes SystemExit via _validate_bar_size."""
        args = _make_args(bar_size="invalid_size")
        config = _make_config()
        with pytest.raises(SystemExit) as exc_info:
            _cmd_download(args, config)
        assert exc_info.value.code == 1

    def test_sec_type_opt_exits(self) -> None:
        """--sec-type OPT exits with code 1."""
        args = _make_args(sec_type="OPT")
        config = _make_config()
        with pytest.raises(SystemExit) as exc_info:
            _cmd_download(args, config)
        assert exc_info.value.code == 1

    def test_sec_type_fut_exits(self) -> None:
        """--sec-type FUT exits with code 1."""
        args = _make_args(sec_type="FUT")
        config = _make_config()
        with pytest.raises(SystemExit) as exc_info:
            _cmd_download(args, config)
        assert exc_info.value.code == 1

    def test_start_after_end_returns_1(self) -> None:
        """Start date >= end date returns exit code 1."""
        args = _make_args(start="20240301", end="20240101")
        config = _make_config()
        result = _cmd_download(args, config)
        assert result == 1

    def test_start_equals_end_returns_1(self) -> None:
        """Start date == end date returns exit code 1."""
        args = _make_args(start="20240101", end="20240101")
        config = _make_config()
        result = _cmd_download(args, config)
        assert result == 1

    def test_invalid_start_date_format_exits(self) -> None:
        """Invalid start date format causes SystemExit."""
        args = _make_args(start="2024-01-01")
        config = _make_config()
        with pytest.raises(SystemExit) as exc_info:
            _cmd_download(args, config)
        assert exc_info.value.code == 1

    def test_invalid_end_date_format_exits(self) -> None:
        """Invalid end date format causes SystemExit."""
        args = _make_args(end="not_a_date")
        config = _make_config()
        with pytest.raises(SystemExit) as exc_info:
            _cmd_download(args, config)
        assert exc_info.value.code == 1

    @patch(_DOWNLOAD_SERVICE_TARGET)
    def test_symbol_validation_failure_returns_1(self, mock_service_cls: MagicMock) -> None:
        """Symbol validation failure returns exit code 1."""
        mock_service_cls.validate_symbols.side_effect = ValueError("empty token")

        args = _make_args(symbols=",,,")
        config = _make_config()
        result = _cmd_download(args, config)
        assert result == 1

    @patch(_DOWNLOAD_SERVICE_TARGET)
    def test_service_called_with_correct_params(self, mock_service_cls: MagicMock) -> None:
        """Service is constructed with correct config-derived paths."""
        mock_instance = MagicMock()
        mock_service_cls.return_value = mock_instance
        mock_service_cls.validate_symbols.return_value = ["AAPL", "MSFT"]
        mock_instance.run_batch.return_value = BatchResult(
            total_contracts=2,
            results=[
                ContractResult(
                    symbol="AAPL",
                    sec_type="STK",
                    bar_size="1 day",
                    status="success",
                    bars_downloaded=30,
                ),
                ContractResult(
                    symbol="MSFT",
                    sec_type="STK",
                    bar_size="1 day",
                    status="success",
                    bars_downloaded=25,
                ),
            ],
        )

        args = _make_args(symbols="AAPL,MSFT", bar_size="1 day", start="20240101", end="20240201")
        config = _make_config()
        result = _cmd_download(args, config)

        assert result == 0
        # Verify run_batch was called
        mock_instance.run_batch.assert_called_once()
        call_kwargs = mock_instance.run_batch.call_args.kwargs
        specs = call_kwargs["specs"]
        assert len(specs) == 2
        assert specs[0].symbol == "AAPL"
        assert specs[1].symbol == "MSFT"


# ---------------------------------------------------------------------------
# Progress callback test
# ---------------------------------------------------------------------------


class TestProgressCallback:
    """Tests for _progress_callback() wiring."""

    def test_progress_callback_logs_without_error(self) -> None:
        """Progress callback does not raise on valid ProgressEvent."""
        event = ProgressEvent(
            event_type="symbol_complete",
            symbol="AAPL",
            symbols_completed=1,
            symbols_total=3,
            bars_downloaded=100,
            percentage=33.3,
            status="in_progress",
        )
        # Should not raise
        _progress_callback(event)


# ---------------------------------------------------------------------------
# Property 9: Date validation rejects start >= end
# ---------------------------------------------------------------------------


class TestProperty9DateValidation:
    """Property 9: Date validation rejects start >= end.

    Generates random date pairs where start >= end as valid YYYYMMDD strings.
    Asserts that _cmd_download returns exit code 1 for all such pairs.

    Validates: Requirements 2.8
    """

    @given(
        start_date=st.dates(
            min_value=date(2000, 1, 1),
            max_value=date(2099, 12, 31),
        ),
        end_date=st.dates(
            min_value=date(2000, 1, 1),
            max_value=date(2099, 12, 31),
        ),
    )
    @settings(max_examples=100)
    def test_property_9_start_gte_end_returns_1(
        self,
        start_date,
        end_date,
    ) -> None:
        """Any valid date pair where start >= end MUST return exit code 1."""
        # Ensure start >= end by swapping if needed
        if start_date < end_date:
            start_date, end_date = end_date, start_date

        start_str = start_date.strftime("%Y%m%d")
        end_str = end_date.strftime("%Y%m%d")

        args = _make_args(
            start=start_str,
            end=end_str,
            bar_size="1 day",
            sec_type="STK",
        )
        config = _make_config()

        result = _cmd_download(args, config)
        assert result == 1, f"Expected exit code 1 for start={start_str} >= end={end_str}, got {result}"


# ---------------------------------------------------------------------------
# Property 10: Bar-size validation rejects unknown values
# ---------------------------------------------------------------------------


class TestProperty10BarSizeValidation:
    """Property 10: Bar-size validation rejects unknown values.

    Generates random strings that are NOT in VALID_BAR_SIZES.
    Asserts that _validate_bar_size raises SystemExit for all such strings.

    Validates: Requirements 2.7
    """

    @given(
        invalid_bar_size=st.text(min_size=1, max_size=20).filter(lambda s: s not in VALID_BAR_SIZES),
    )
    @settings(max_examples=100)
    def test_property_10_invalid_bar_size_exits(
        self,
        invalid_bar_size: str,
    ) -> None:
        """Any string NOT in VALID_BAR_SIZES MUST cause SystemExit."""
        with pytest.raises(SystemExit) as exc_info:
            _validate_bar_size(invalid_bar_size)
        assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# Feature 9.9 — CLI execution timing tests (Layer 4)
# ---------------------------------------------------------------------------


class TestExecutionTimingCLI:
    """Tests for --execution-timing flag and set-timing subcommand."""

    def test_cli_execution_timing_case_insensitive(self) -> None:
        """Parse --execution-timing same_close → SAME_CLOSE (AC-6.1)."""
        parser = _build_parser()
        args = parser.parse_args(
            ["pipeline", "--strategy", "test", "--symbols", "AAPL", "--execution-timing", "same_close"]
        )
        assert args.execution_timing == "SAME_CLOSE"

    def test_cli_execution_timing_next_open(self) -> None:
        """Parse --execution-timing next_open → NEXT_OPEN."""
        parser = _build_parser()
        args = parser.parse_args(
            ["pipeline", "--strategy", "test", "--symbols", "AAPL", "--execution-timing", "next_open"]
        )
        assert args.execution_timing == "NEXT_OPEN"

    def test_cli_execution_timing_default_none(self) -> None:
        """--execution-timing defaults to None when omitted."""
        parser = _build_parser()
        args = parser.parse_args(["pipeline", "--strategy", "test", "--symbols", "AAPL"])
        assert args.execution_timing is None

    def test_cli_execution_timing_invalid_exits(self) -> None:
        """Invalid --execution-timing exits with SystemExit (AC-6.6)."""
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["pipeline", "--strategy", "test", "--symbols", "AAPL", "--execution-timing", "BOGUS"])

    def test_cli_set_timing_parses(self) -> None:
        """set-timing subcommand parses correctly."""
        parser = _build_parser()
        args = parser.parse_args(["set-timing", "--strategy", "test_strat", "--timing", "same_close"])
        assert args.command == "set-timing"
        assert args.strategy == "test_strat"
        assert args.timing == "SAME_CLOSE"

    def test_cli_set_timing_invalid_timing_exits(self) -> None:
        """Invalid --timing value exits with SystemExit (AC-7.6)."""
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["set-timing", "--strategy", "test_strat", "--timing", "BOGUS"])

    def test_cmd_set_timing_success(self, tmp_path: Path) -> None:
        """_cmd_set_timing returns 0 and updates column (AC-7.4)."""
        import json
        import sqlite3

        from src.backtest.zipline_portfolio_engine import _init_registry_db
        from src.cli.research.commands import _cmd_set_timing

        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                """INSERT INTO strategies (
                    strategy_name, source_hash, optimized_parameters,
                    oos_split_ratio, oos_bar_count, is_bar_count,
                    timestamp, status, metrics_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("set_strat", "h1", "{}", 0.3, 100, 233, "2026-01-01", "screened", "{}"),
            )
            conn.commit()

        mock_config = MagicMock()
        mock_config.storage.strategy_registry_db = str(db_path)

        mock_args = MagicMock()
        mock_args.strategy = "set_strat"
        mock_args.timing = "SAME_CLOSE"

        result = _cmd_set_timing(mock_args, mock_config)
        assert result == 0

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?", ("set_strat",)
            ).fetchone()
            assert row is not None
            parsed = json.loads(row[0])
            assert parsed["execution_timing"] == "SAME_CLOSE"

    def test_cmd_set_timing_nonexistent_strategy(self, tmp_path: Path) -> None:
        """_cmd_set_timing returns 1 for non-existent strategy (AC-7.3)."""
        from src.backtest.zipline_portfolio_engine import _init_registry_db
        from src.cli.research.commands import _cmd_set_timing

        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        mock_config = MagicMock()
        mock_config.storage.strategy_registry_db = str(db_path)

        mock_args = MagicMock()
        mock_args.strategy = "nonexistent"
        mock_args.timing = "NEXT_OPEN"

        result = _cmd_set_timing(mock_args, mock_config)
        assert result == 1

    def test_cmd_set_timing_db_failure(self) -> None:
        """_cmd_set_timing returns 1 on DB failure (AC-7.7)."""
        from src.cli.research.commands import _cmd_set_timing

        mock_config = MagicMock()
        mock_config.storage.strategy_registry_db = "/nonexistent/path/db.sqlite"

        mock_args = MagicMock()
        mock_args.strategy = "any_strat"
        mock_args.timing = "NEXT_OPEN"

        result = _cmd_set_timing(mock_args, mock_config)
        assert result == 1

    def test_cmd_set_timing_preserves_only_model_fields(self, tmp_path: Path) -> None:
        """Round-trip through BacktestAssumptions strips unrecognized keys (AC-7.2)."""
        import json
        import sqlite3

        from src.backtest.zipline_portfolio_engine import _init_registry_db
        from src.cli.research.commands import _cmd_set_timing

        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        # Insert with extra keys in the blob
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                """INSERT INTO strategies (
                    strategy_name, source_hash, optimized_parameters,
                    oos_split_ratio, oos_bar_count, is_bar_count,
                    timestamp, status, metrics_json, backtest_assumptions
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "strip_strat",
                    "h1",
                    "{}",
                    0.3,
                    100,
                    233,
                    "2026-01-01",
                    "screened",
                    "{}",
                    '{"execution_timing": "NEXT_OPEN", "future_field": 42, "another": "xyz"}',
                ),
            )
            conn.commit()

        mock_config = MagicMock()
        mock_config.storage.strategy_registry_db = str(db_path)

        mock_args = MagicMock()
        mock_args.strategy = "strip_strat"
        mock_args.timing = "SAME_CLOSE"

        result = _cmd_set_timing(mock_args, mock_config)
        assert result == 0

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?", ("strip_strat",)
            ).fetchone()
            parsed = json.loads(row[0])
            # Only model-defined fields should survive
            assert set(parsed.keys()) == {"execution_timing"}
            assert parsed["execution_timing"] == "SAME_CLOSE"

    def test_cli_override_passed_to_pipeline(self, tmp_path: Path) -> None:
        """Verify execution_timing kwarg is forwarded to run_full (AC-6.2)."""
        import os

        from src.cli.research.commands import _cmd_pipeline

        # Create a fake strategy file so the existence check passes
        strategy_dir = tmp_path / "src" / "strategy" / "implementations"
        strategy_dir.mkdir(parents=True)
        (strategy_dir / "test_strat.py").write_text("# fake")

        mock_config = MagicMock()
        mock_config.storage.strategy_registry_db = "fake.sqlite"

        mock_args = MagicMock()
        mock_args.strategy = "test_strat"
        mock_args.symbols = "AAPL"
        mock_args.bar_size = "5 mins"
        mock_args.sec_type = "STK"
        mock_args.start = None
        mock_args.end = None
        mock_args.initial_capital = 100_000.0
        mock_args.top_n = None
        mock_args.skip_zipline = False
        mock_args.dry_run = False
        mock_args.with_sensitivity = False
        mock_args.source = "manual"
        mock_args.from_sweep = None
        mock_args.config_override = None
        mock_args.execution_timing = "SAME_CLOSE"

        # Temporarily change directory so Path("src/strategy/implementations/...") resolves
        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            with (
                patch("src.strategy.validation_gate.load_strategy_class") as mock_load,
                patch("src.strategy.validation_gate.validate_strategy_module") as mock_vg,
                patch("src.cli.research.sweep_commands._build_pipeline") as mock_bp,
            ):
                mock_vg.return_value = MagicMock(has_errors=False, is_valid=True)
                mock_load.return_value = MagicMock
                mock_pipeline = MagicMock()
                mock_bp.return_value = mock_pipeline
                mock_pipeline.run_full.return_value = MagicMock(
                    status="approved",
                    strategy_name="test_strat",
                    total_duration_seconds=1.0,
                    candidate_results=[],
                    pipeline_id="test-id",
                    winner_symbol=None,
                    winner_rank=None,
                    discard_reason=None,
                    error_message=None,
                )

                _cmd_pipeline(mock_args, mock_config)

                mock_pipeline.run_full.assert_called_once()
                call_kwargs = mock_pipeline.run_full.call_args.kwargs
                assert call_kwargs.get("execution_timing") == "SAME_CLOSE"
        finally:
            os.chdir(original_cwd)

"""Unit tests for src/data/historical/download_service.py — Task 5.2.

Covers all requirement traces for StandaloneDownloadService:
- Req 1.1: Connection lifecycle management (connect/disconnect)
- Req 1.4: Guaranteed disconnect via try/finally
- Req 1.5: Connection failure → IBKRConnectionError propagation
- Req 4.2: Symbol validation (reject empty, unsafe, oversized)
- Req 4.3: Batch size enforcement (>500 raises ValueError)
- Req 4.6: Empty batch handling (return empty BatchResult, no connect)
- Req 11.1: Market hours gate (MarketHoursError, no connect)

All tests use mocked collaborators — no live TWS connection required.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.core.config import IBKRConfig
from src.core.errors import IBKRConnectionError, MarketHoursError
from src.core.request_ids import RequestIdDispenser
from src.data.historical.download_service import (
    _MAX_BATCH_SIZE,
    StandaloneDownloadService,
)
from src.data.historical.models import BatchResult, ContractResult, EquitySpec


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def ibkr_config() -> IBKRConfig:
    """Return a minimal valid IBKRConfig for testing."""
    return IBKRConfig(
        host="127.0.0.1",
        port=7497,
        client_id_live=1,
        client_id_paper=2,
        trading_mode="paper",
    )


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    """Return an absolute temporary storage root."""
    return tmp_path / "data"


@pytest.fixture
def metadata_db_path(tmp_path: Path) -> Path:
    """Return an absolute temporary metadata DB path."""
    return tmp_path / "metadata.sqlite"


@pytest.fixture
def live_state_db_path(tmp_path: Path) -> Path:
    """Return an absolute temporary live_state DB path."""
    return tmp_path / "live_state.sqlite"


@pytest.fixture
def dispenser() -> RequestIdDispenser:
    """Return a fresh RequestIdDispenser."""
    return RequestIdDispenser(start_id=5000)


@pytest.fixture
def service(
    ibkr_config: IBKRConfig,
    storage_root: Path,
    metadata_db_path: Path,
    live_state_db_path: Path,
    dispenser: RequestIdDispenser,
) -> StandaloneDownloadService:
    """Return a fully constructed StandaloneDownloadService."""
    return StandaloneDownloadService(
        ibkr_config=ibkr_config,
        storage_root=storage_root,
        metadata_db_path=metadata_db_path,
        live_state_db_path=live_state_db_path,
        request_id_dispenser=dispenser,
    )


@pytest.fixture
def sample_equity_spec() -> EquitySpec:
    """Return a valid EquitySpec for AAPL."""
    return EquitySpec(
        symbol="AAPL",
        exchange="SMART",
        primary_exchange="NASDAQ",
        currency="USD",
    )


# ---------------------------------------------------------------------------
# Construction tests
# ---------------------------------------------------------------------------


class TestConstruction:
    """Verify constructor fail-fast validation and instantiation."""

    def test_import_succeeds(self) -> None:
        """StandaloneDownloadService is importable from the package."""
        from src.data.historical.download_service import StandaloneDownloadService

        assert StandaloneDownloadService is not None

    def test_valid_construction(self, service: StandaloneDownloadService) -> None:
        """Service constructs successfully with valid dependencies."""
        assert service is not None

    def test_construction_with_progress_callback(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        dispenser: RequestIdDispenser,
    ) -> None:
        """Service accepts an optional progress_callback callable."""
        callback = MagicMock()
        svc = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=dispenser,
            progress_callback=callback,
        )
        assert svc is not None

    def test_rejects_non_ibkr_config(
        self,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        dispenser: RequestIdDispenser,
    ) -> None:
        """Constructor raises TypeError for non-IBKRConfig config."""
        with pytest.raises(TypeError, match="ibkr_config must be an IBKRConfig"):
            StandaloneDownloadService(
                ibkr_config="not_a_config",  # type: ignore[arg-type]
                storage_root=storage_root,
                metadata_db_path=metadata_db_path,
                live_state_db_path=live_state_db_path,
                request_id_dispenser=dispenser,
            )

    def test_rejects_relative_storage_root(
        self,
        ibkr_config: IBKRConfig,
        metadata_db_path: Path,
        live_state_db_path: Path,
        dispenser: RequestIdDispenser,
    ) -> None:
        """Constructor raises ValueError for relative storage_root."""
        with pytest.raises(ValueError, match="storage_root must be an absolute Path"):
            StandaloneDownloadService(
                ibkr_config=ibkr_config,
                storage_root=Path("relative/path"),
                metadata_db_path=metadata_db_path,
                live_state_db_path=live_state_db_path,
                request_id_dispenser=dispenser,
            )

    def test_rejects_relative_metadata_db_path(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        live_state_db_path: Path,
        dispenser: RequestIdDispenser,
    ) -> None:
        """Constructor raises ValueError for relative metadata_db_path."""
        with pytest.raises(ValueError, match="metadata_db_path must be an absolute Path"):
            StandaloneDownloadService(
                ibkr_config=ibkr_config,
                storage_root=storage_root,
                metadata_db_path=Path("relative.sqlite"),
                live_state_db_path=live_state_db_path,
                request_id_dispenser=dispenser,
            )

    def test_rejects_non_path_storage_root(
        self,
        ibkr_config: IBKRConfig,
        metadata_db_path: Path,
        live_state_db_path: Path,
        dispenser: RequestIdDispenser,
    ) -> None:
        """Constructor raises TypeError for non-Path storage_root."""
        with pytest.raises(TypeError, match="storage_root must be a Path"):
            StandaloneDownloadService(
                ibkr_config=ibkr_config,
                storage_root="/string/path",  # type: ignore[arg-type]
                metadata_db_path=metadata_db_path,
                live_state_db_path=live_state_db_path,
                request_id_dispenser=dispenser,
            )

    def test_rejects_non_dispenser(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
    ) -> None:
        """Constructor raises TypeError for non-RequestIdDispenser."""
        with pytest.raises(TypeError, match="request_id_dispenser must be a RequestIdDispenser"):
            StandaloneDownloadService(
                ibkr_config=ibkr_config,
                storage_root=storage_root,
                metadata_db_path=metadata_db_path,
                live_state_db_path=live_state_db_path,
                request_id_dispenser="not_a_dispenser",  # type: ignore[arg-type]
            )

    def test_rejects_non_callable_progress_callback(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        dispenser: RequestIdDispenser,
    ) -> None:
        """Constructor raises TypeError for non-callable progress_callback."""
        with pytest.raises(TypeError, match="progress_callback must be callable"):
            StandaloneDownloadService(
                ibkr_config=ibkr_config,
                storage_root=storage_root,
                metadata_db_path=metadata_db_path,
                live_state_db_path=live_state_db_path,
                request_id_dispenser=dispenser,
                progress_callback="not_callable",  # type: ignore[arg-type]
            )


# ---------------------------------------------------------------------------
# validate_symbols tests
# ---------------------------------------------------------------------------


class TestValidateSymbols:
    """Verify static symbol validation logic (Req 4.2, 2.6)."""

    def test_single_valid_symbol(self) -> None:
        """Single symbol parses correctly."""
        result = StandaloneDownloadService.validate_symbols("AAPL")
        assert result == ["AAPL"]

    def test_multiple_valid_symbols(self) -> None:
        """Comma-separated symbols parse and strip correctly."""
        result = StandaloneDownloadService.validate_symbols("AAPL, MSFT, GOOG")
        assert result == ["AAPL", "MSFT", "GOOG"]

    def test_strips_whitespace(self) -> None:
        """Leading and trailing whitespace is stripped from each token."""
        result = StandaloneDownloadService.validate_symbols("  AAPL  ,  MSFT  ")
        assert result == ["AAPL", "MSFT"]

    def test_rejects_empty_token_between_commas(self) -> None:
        """Empty token between commas raises ValueError."""
        with pytest.raises(ValueError, match="empty after stripping"):
            StandaloneDownloadService.validate_symbols("AAPL,,MSFT")

    def test_rejects_trailing_comma(self) -> None:
        """Trailing comma produces empty token and raises ValueError."""
        with pytest.raises(ValueError, match="empty after stripping"):
            StandaloneDownloadService.validate_symbols("AAPL,")

    def test_rejects_leading_comma(self) -> None:
        """Leading comma produces empty token and raises ValueError."""
        with pytest.raises(ValueError, match="empty after stripping"):
            StandaloneDownloadService.validate_symbols(",AAPL")

    def test_rejects_whitespace_only_token(self) -> None:
        """Whitespace-only token raises ValueError after strip."""
        with pytest.raises(ValueError, match="empty after stripping"):
            StandaloneDownloadService.validate_symbols("AAPL,   ,MSFT")

    def test_rejects_too_long_symbol(self) -> None:
        """Symbol exceeding 10 characters raises ValueError."""
        with pytest.raises(ValueError, match="1-10 characters"):
            StandaloneDownloadService.validate_symbols("VERYLONGSYM")

    def test_rejects_forward_slash(self) -> None:
        """Forward slash in symbol raises ValueError."""
        with pytest.raises(ValueError, match="unsafe character"):
            StandaloneDownloadService.validate_symbols("AA/PL")

    def test_rejects_backslash(self) -> None:
        """Backslash in symbol raises ValueError."""
        with pytest.raises(ValueError, match="unsafe character"):
            StandaloneDownloadService.validate_symbols("AA\\PL")

    def test_rejects_null_byte(self) -> None:
        """Null byte in symbol raises ValueError."""
        with pytest.raises(ValueError, match="unsafe character"):
            StandaloneDownloadService.validate_symbols("AA\x00PL")

    def test_rejects_pipe_character(self) -> None:
        """Pipe character in symbol raises ValueError."""
        with pytest.raises(ValueError, match="unsafe character"):
            StandaloneDownloadService.validate_symbols("AA|PL")

    def test_rejects_colon(self) -> None:
        """Colon in symbol raises ValueError."""
        with pytest.raises(ValueError, match="unsafe character"):
            StandaloneDownloadService.validate_symbols("AA:PL")

    def test_rejects_asterisk(self) -> None:
        """Asterisk in symbol raises ValueError."""
        with pytest.raises(ValueError, match="unsafe character"):
            StandaloneDownloadService.validate_symbols("AA*PL")

    def test_rejects_question_mark(self) -> None:
        """Question mark in symbol raises ValueError."""
        with pytest.raises(ValueError, match="unsafe character"):
            StandaloneDownloadService.validate_symbols("AA?PL")

    def test_rejects_angle_brackets(self) -> None:
        """Angle brackets in symbol raise ValueError."""
        with pytest.raises(ValueError, match="unsafe character"):
            StandaloneDownloadService.validate_symbols("A<B>C")

    def test_rejects_double_quote(self) -> None:
        """Double-quote in symbol raises ValueError."""
        with pytest.raises(ValueError, match="unsafe character"):
            StandaloneDownloadService.validate_symbols('AA"PL')

    def test_multiple_errors_reported_in_single_pass(self) -> None:
        """All offending tokens are reported in a single ValueError."""
        with pytest.raises(ValueError, match="2 error") as exc_info:
            StandaloneDownloadService.validate_symbols(",VERYLONGSYMBOL")
        # Both the empty token and the too-long token should be mentioned
        assert "empty after stripping" in str(exc_info.value)
        assert "1-10 characters" in str(exc_info.value)

    def test_ten_char_symbol_accepted(self) -> None:
        """Symbol at exactly 10 characters is valid (boundary)."""
        result = StandaloneDownloadService.validate_symbols("ABCDEFGHIJ")
        assert result == ["ABCDEFGHIJ"]

    def test_single_char_symbol_accepted(self) -> None:
        """Single-character symbol is valid (boundary)."""
        result = StandaloneDownloadService.validate_symbols("A")
        assert result == ["A"]

    def test_numeric_symbol_accepted(self) -> None:
        """Numeric ticker symbols are valid."""
        result = StandaloneDownloadService.validate_symbols("600519")
        assert result == ["600519"]

    def test_hyphenated_symbol_accepted(self) -> None:
        """Hyphens are safe filesystem characters."""
        result = StandaloneDownloadService.validate_symbols("BRK-B")
        assert result == ["BRK-B"]

    def test_dotted_symbol_accepted(self) -> None:
        """Dots are safe filesystem characters."""
        result = StandaloneDownloadService.validate_symbols("BRK.B")
        assert result == ["BRK.B"]


# ---------------------------------------------------------------------------
# run_batch tests — early rejection without connecting (Req 4.3, 4.6, 11.1)
# ---------------------------------------------------------------------------


class TestRunBatchEarlyRejection:
    """Verify run_batch rejects invalid inputs WITHOUT connecting to TWS."""

    def test_empty_specs_returns_empty_result_without_connecting(
        self,
        service: StandaloneDownloadService,
    ) -> None:
        """Empty specs list returns empty BatchResult; no TWS connection made."""
        with patch("src.data.research_client.ResearchClient") as mock_client_cls:
            result = service.run_batch(
                specs=[],
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 3, 1, tzinfo=UTC),
            )

        assert result.total_contracts == 0
        assert result.results == []
        # ResearchClient must NEVER have been instantiated
        mock_client_cls.assert_not_called()

    def test_batch_exceeding_max_raises_without_connecting(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """Batch size > 500 raises ValueError; no TWS connection attempted."""
        oversized = [sample_equity_spec] * (_MAX_BATCH_SIZE + 1)
        with (
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            pytest.raises(ValueError, match="exceeds maximum of 500"),
        ):
            service.run_batch(
                specs=oversized,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 3, 1, tzinfo=UTC),
            )

        # ResearchClient must NEVER have been instantiated
        mock_client_cls.assert_not_called()

    def test_exactly_max_batch_size_passes_size_check(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """Batch at exactly 500 symbols passes size validation."""
        specs_at_limit = [sample_equity_spec] * _MAX_BATCH_SIZE

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch("src.data.historical.download_service.HistoricalDownloader") as mock_dl_cls,
        ):
            mock_client = MagicMock()
            mock_client.fetch_contract_details.return_value = []
            mock_client_cls.return_value = mock_client
            mock_downloader = MagicMock()
            mock_dl_cls.return_value = mock_downloader
            mock_downloader.download_batch.return_value = BatchResult(
                total_contracts=_MAX_BATCH_SIZE,
                results=[
                    ContractResult(
                        symbol="AAPL",
                        sec_type="STK",
                        bar_size="1 day",
                        status="success",
                        bars_downloaded=252,
                        error_message=None,
                    )
                ]
                * _MAX_BATCH_SIZE,
            )

            result = service.run_batch(
                specs=specs_at_limit,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 3, 1, tzinfo=UTC),
            )

        assert result.total_contracts == _MAX_BATCH_SIZE

    def test_market_hours_block_raises_without_connecting(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """MarketHoursError propagates before any TWS connection is made."""
        with (
            patch(
                "src.data.historical.download_service.check_download_safety",
                side_effect=MarketHoursError("Market open AND positions active"),
            ),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            pytest.raises(MarketHoursError, match="Market open"),
        ):
            service.run_batch(
                specs=[sample_equity_spec],
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 3, 1, tzinfo=UTC),
            )

        # ResearchClient must NEVER have been instantiated
        mock_client_cls.assert_not_called()


# ---------------------------------------------------------------------------
# run_batch tests — successful delegation (Req 1.1)
# ---------------------------------------------------------------------------


class TestRunBatchDelegation:
    """Verify run_batch delegates correctly to HistoricalDownloader."""

    def test_successful_batch_delegates_to_downloader_and_disconnects(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """Successful run delegates to download_batch() and disconnects."""
        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch("src.data.historical.download_service.HistoricalDownloader") as mock_dl_cls,
        ):
            mock_client = MagicMock()
            mock_client.fetch_contract_details.return_value = []
            mock_client_cls.return_value = mock_client

            mock_downloader = MagicMock()
            mock_dl_cls.return_value = mock_downloader
            mock_downloader.download_batch.return_value = BatchResult(
                total_contracts=1,
                results=[
                    ContractResult(
                        symbol="AAPL",
                        sec_type="STK",
                        bar_size="1 day",
                        status="success",
                        bars_downloaded=252,
                    )
                ],
            )

            result = service.run_batch(
                specs=[sample_equity_spec],
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 3, 1, tzinfo=UTC),
            )

        # Verify delegation happened
        mock_client.connect.assert_called_once()
        mock_downloader.download_batch.assert_called_once()
        mock_client.disconnect.assert_called_once()
        assert result.total_contracts == 1
        assert result.results[0].status == "success"
        assert result.results[0].bars_downloaded == 252

    def test_batch_tuples_constructed_correctly(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """download_batch receives (spec, bar_size, start, end) tuples."""
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 3, 1, tzinfo=UTC)
        bar_size = "5 mins"

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch("src.data.historical.download_service.HistoricalDownloader") as mock_dl_cls,
        ):
            mock_client = MagicMock()
            mock_client.fetch_contract_details.return_value = []
            mock_client_cls.return_value = mock_client
            mock_downloader = MagicMock()
            mock_dl_cls.return_value = mock_downloader
            mock_downloader.download_batch.return_value = BatchResult(
                total_contracts=1,
                results=[
                    ContractResult(
                        symbol="AAPL",
                        sec_type="STK",
                        bar_size=bar_size,
                        status="success",
                        bars_downloaded=100,
                    )
                ],
            )

            service.run_batch(
                specs=[sample_equity_spec],
                bar_size=bar_size,
                start_date=start,
                end_date=end,
            )

            # Verify tuple structure
            call_kwargs = mock_downloader.download_batch.call_args.kwargs
            batch_tuples = call_kwargs["specs"]
            assert len(batch_tuples) == 1
            spec_arg, bs_arg, sd_arg, ed_arg = batch_tuples[0]
            assert spec_arg is sample_equity_spec
            assert bs_arg == bar_size
            assert sd_arg == start
            assert ed_arg == end

    def test_multi_symbol_batch_constructs_tuples_for_each(
        self,
        service: StandaloneDownloadService,
    ) -> None:
        """Multiple specs produce one tuple per spec, all sharing bar_size/dates."""
        specs = [
            EquitySpec(symbol="AAPL", exchange="SMART", primary_exchange="NASDAQ", currency="USD"),
            EquitySpec(symbol="MSFT", exchange="SMART", primary_exchange="NASDAQ", currency="USD"),
            EquitySpec(symbol="GOOG", exchange="SMART", primary_exchange="NASDAQ", currency="USD"),
        ]
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 6, 1, tzinfo=UTC)

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch("src.data.historical.download_service.HistoricalDownloader") as mock_dl_cls,
        ):
            mock_client = MagicMock()
            mock_client.fetch_contract_details.return_value = []
            mock_client_cls.return_value = mock_client
            mock_downloader = MagicMock()
            mock_dl_cls.return_value = mock_downloader
            mock_downloader.download_batch.return_value = BatchResult(
                total_contracts=3,
                results=[
                    ContractResult(
                        symbol=s.symbol,
                        sec_type="STK",
                        bar_size="1 day",
                        status="success",
                        bars_downloaded=120,
                    )
                    for s in specs
                ],
            )

            result = service.run_batch(
                specs=specs,
                bar_size="1 day",
                start_date=start,
                end_date=end,
            )

        call_kwargs = mock_downloader.download_batch.call_args.kwargs
        batch_tuples = call_kwargs["specs"]
        assert len(batch_tuples) == 3
        for i, (spec_arg, bs_arg, sd_arg, ed_arg) in enumerate(batch_tuples):
            assert spec_arg is specs[i]
            assert bs_arg == "1 day"
            assert sd_arg == start
            assert ed_arg == end
        assert result.total_contracts == 3

    def test_progress_callback_forwarded_to_downloader(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        dispenser: RequestIdDispenser,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """progress_callback is passed through to download_batch()."""
        callback = MagicMock()
        svc = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=dispenser,
            progress_callback=callback,
        )

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch("src.data.historical.download_service.HistoricalDownloader") as mock_dl_cls,
        ):
            mock_client = MagicMock()
            mock_client.fetch_contract_details.return_value = []
            mock_client_cls.return_value = mock_client
            mock_downloader = MagicMock()
            mock_dl_cls.return_value = mock_downloader
            mock_downloader.download_batch.return_value = BatchResult(
                total_contracts=1,
                results=[
                    ContractResult(
                        symbol="AAPL",
                        sec_type="STK",
                        bar_size="1 day",
                        status="success",
                        bars_downloaded=252,
                    )
                ],
            )

            svc.run_batch(
                specs=[sample_equity_spec],
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 3, 1, tzinfo=UTC),
            )

            call_kwargs = mock_downloader.download_batch.call_args.kwargs
            assert call_kwargs["progress_callback"] is callback

    def test_none_progress_callback_forwarded(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """None progress_callback is passed as None to download_batch()."""
        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch("src.data.historical.download_service.HistoricalDownloader") as mock_dl_cls,
        ):
            mock_client = MagicMock()
            mock_client.fetch_contract_details.return_value = []
            mock_client_cls.return_value = mock_client
            mock_downloader = MagicMock()
            mock_dl_cls.return_value = mock_downloader
            mock_downloader.download_batch.return_value = BatchResult(
                total_contracts=1,
                results=[
                    ContractResult(
                        symbol="AAPL",
                        sec_type="STK",
                        bar_size="1 day",
                        status="success",
                        bars_downloaded=252,
                    )
                ],
            )

            service.run_batch(
                specs=[sample_equity_spec],
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 3, 1, tzinfo=UTC),
            )

            call_kwargs = mock_downloader.download_batch.call_args.kwargs
            assert call_kwargs["progress_callback"] is None


# ---------------------------------------------------------------------------
# run_batch tests — connection failure (Req 1.5)
# ---------------------------------------------------------------------------


class TestRunBatchConnectionFailure:
    """Verify IBKRConnectionError propagation from connect()."""

    def test_connection_failure_raises_ibkr_connection_error(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """IBKRConnectionError from connect() propagates to caller."""
        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
        ):
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client
            mock_client.connect.side_effect = IBKRConnectionError("TWS not running or port misconfigured")

            with pytest.raises(IBKRConnectionError, match="TWS not running"):
                service.run_batch(
                    specs=[sample_equity_spec],
                    bar_size="1 day",
                    start_date=datetime(2024, 1, 1, tzinfo=UTC),
                    end_date=datetime(2024, 3, 1, tzinfo=UTC),
                )

    def test_disconnect_not_called_on_connect_failure(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """disconnect() is NOT called when connect() itself fails.

        The try/finally block that guards disconnect only begins AFTER
        connect() succeeds. If connect() raises, the code never enters
        the try block.
        """
        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
        ):
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client
            mock_client.connect.side_effect = IBKRConnectionError("No TWS")

            with pytest.raises(IBKRConnectionError):
                service.run_batch(
                    specs=[sample_equity_spec],
                    bar_size="1 day",
                    start_date=datetime(2024, 1, 1, tzinfo=UTC),
                    end_date=datetime(2024, 3, 1, tzinfo=UTC),
                )

            # disconnect MUST NOT be called since connect raised
            mock_client.disconnect.assert_not_called()


# ---------------------------------------------------------------------------
# run_batch tests — guaranteed disconnect (Req 1.4)
# ---------------------------------------------------------------------------


class TestRunBatchGuaranteedDisconnect:
    """Verify disconnect is called on ALL exit paths after successful connect."""

    def test_disconnect_on_successful_download(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """disconnect() called after successful download_batch completion."""
        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch("src.data.historical.download_service.HistoricalDownloader") as mock_dl_cls,
        ):
            mock_client = MagicMock()
            mock_client.fetch_contract_details.return_value = []
            mock_client_cls.return_value = mock_client
            mock_downloader = MagicMock()
            mock_dl_cls.return_value = mock_downloader
            mock_downloader.download_batch.return_value = BatchResult(
                total_contracts=1,
                results=[
                    ContractResult(
                        symbol="AAPL",
                        sec_type="STK",
                        bar_size="1 day",
                        status="success",
                        bars_downloaded=252,
                    )
                ],
            )

            service.run_batch(
                specs=[sample_equity_spec],
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 3, 1, tzinfo=UTC),
            )

        mock_client.connect.assert_called_once()
        mock_client.disconnect.assert_called_once()

    def test_disconnect_on_download_batch_exception(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """disconnect() called even when download_batch raises an exception."""
        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch("src.data.historical.download_service.HistoricalDownloader") as mock_dl_cls,
        ):
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client
            mock_downloader = MagicMock()
            mock_dl_cls.return_value = mock_downloader
            mock_downloader.download_batch.side_effect = RuntimeError("Network drop")

            with pytest.raises(RuntimeError, match="Network drop"):
                service.run_batch(
                    specs=[sample_equity_spec],
                    bar_size="1 day",
                    start_date=datetime(2024, 1, 1, tzinfo=UTC),
                    end_date=datetime(2024, 3, 1, tzinfo=UTC),
                )

        # disconnect MUST be called despite the exception
        mock_client.disconnect.assert_called_once()

    def test_disconnect_on_downloader_construction_failure(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """disconnect() called even when HistoricalDownloader construction fails."""
        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch(
                "src.data.historical.download_service.HistoricalDownloader",
                side_effect=TypeError("Mock construction failure"),
            ),
        ):
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client

            with pytest.raises(TypeError, match="Mock construction failure"):
                service.run_batch(
                    specs=[sample_equity_spec],
                    bar_size="1 day",
                    start_date=datetime(2024, 1, 1, tzinfo=UTC),
                    end_date=datetime(2024, 3, 1, tzinfo=UTC),
                )

        # disconnect MUST be called even when HistoricalDownloader fails
        mock_client.disconnect.assert_called_once()

    def test_disconnect_on_metadata_index_failure(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """disconnect() called even when MetadataIndex construction fails."""
        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch(
                "src.data.historical.download_service.MetadataIndex",
                side_effect=ValueError("Invalid path"),
            ),
        ):
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client

            with pytest.raises(ValueError, match="Invalid path"):
                service.run_batch(
                    specs=[sample_equity_spec],
                    bar_size="1 day",
                    start_date=datetime(2024, 1, 1, tzinfo=UTC),
                    end_date=datetime(2024, 3, 1, tzinfo=UTC),
                )

        # disconnect MUST be called even when MetadataIndex fails
        mock_client.disconnect.assert_called_once()


# ---------------------------------------------------------------------------
# Property test — symbol validation (Property 2, Req 4.2, 2.6)
# ---------------------------------------------------------------------------


# Characters that validate_symbols considers unsafe (mirrors _UNSAFE_SYMBOL_PATTERN)
_UNSAFE_CHARS: str = '/\\<>:"|?*\x00'

# Characters that are safe for symbols (alphanumeric + common safe punctuation)
_SAFE_CHARS: str = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.-_"


class TestProperty2SymbolValidation:
    """Property 2: Symbol validation rejects all invalid tokens.

    Generates random comma-separated strings with injected empty tokens,
    unsafe characters, and >10 character tokens. Asserts that ValueError
    is always raised with offending token(s) identified in the message.

    Validates: Requirements 4.2, 2.6
    """

    @given(
        valid_symbols=st.lists(
            st.text(alphabet=_SAFE_CHARS, min_size=1, max_size=10),
            min_size=0,
            max_size=5,
        ),
        injection_type=st.sampled_from(["empty", "unsafe", "too_long"]),
        injection_position=st.integers(min_value=0, max_value=5),
    )
    @settings(max_examples=200, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_2_rejects_injected_empty_token(
        self,
        valid_symbols: list[str],
        injection_type: str,
        injection_position: int,
    ) -> None:
        """Any input containing an invalid token MUST raise ValueError."""
        # Build the invalid token based on injection type
        if injection_type == "empty":
            invalid_token = ""
        elif injection_type == "unsafe":
            # Pick a random unsafe char and embed it in an otherwise valid token
            # Use a deterministic selection from the unsafe set for reproducibility
            unsafe_char = _UNSAFE_CHARS[injection_position % len(_UNSAFE_CHARS)]
            invalid_token = f"AB{unsafe_char}CD"
        else:
            # too_long: generate an 11-character token (exceeds 10-char limit)
            invalid_token = "A" * 11

        # Inject the invalid token into the list at the specified position
        tokens = list(valid_symbols)
        insert_idx = min(injection_position, len(tokens))
        tokens.insert(insert_idx, invalid_token)

        # Build comma-separated input
        raw_input = ",".join(tokens)

        # validate_symbols MUST raise ValueError for any input with an invalid token
        with pytest.raises(ValueError, match="Symbol validation failed"):
            StandaloneDownloadService.validate_symbols(raw_input)

    @given(
        unsafe_char=st.sampled_from(list(_UNSAFE_CHARS)),
        prefix=st.text(alphabet=_SAFE_CHARS, min_size=0, max_size=4),
        suffix=st.text(alphabet=_SAFE_CHARS, min_size=0, max_size=4),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_2_unsafe_char_identified_in_error_message(
        self,
        unsafe_char: str,
        prefix: str,
        suffix: str,
    ) -> None:
        """ValueError message identifies the offending unsafe token."""
        # Build a token with the unsafe char embedded
        token_with_unsafe = f"{prefix}{unsafe_char}{suffix}"

        # Skip edge case where total length exceeds 10 (would trigger length error
        # instead of unsafe char error, which is still a valid rejection but
        # tests a different code path)
        if len(token_with_unsafe) > 10:
            return

        # Must raise ValueError mentioning "unsafe character"
        with pytest.raises(ValueError, match="unsafe character"):
            StandaloneDownloadService.validate_symbols(token_with_unsafe)

    @given(
        length=st.integers(min_value=11, max_value=50),
    )
    @settings(max_examples=50, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_2_too_long_tokens_always_rejected(
        self,
        length: int,
    ) -> None:
        """Symbols exceeding 10 characters are always rejected."""
        long_token = "A" * length
        with pytest.raises(ValueError, match="1-10 characters"):
            StandaloneDownloadService.validate_symbols(long_token)

    @given(
        num_empty=st.integers(min_value=1, max_value=5),
        valid_count=st.integers(min_value=0, max_value=3),
    )
    @settings(max_examples=50, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_2_empty_tokens_always_rejected(
        self,
        num_empty: int,
        valid_count: int,
    ) -> None:
        """Any number of empty tokens in the input triggers ValueError."""
        valid_parts = ["AAPL"] * valid_count
        empty_parts = [""] * num_empty
        # Interleave empties into the list
        combined = valid_parts + empty_parts
        raw_input = ",".join(combined)

        with pytest.raises(ValueError, match="empty after stripping"):
            StandaloneDownloadService.validate_symbols(raw_input)


# ---------------------------------------------------------------------------
# Property test — batch size enforcement (Property 3, Req 4.3)
# ---------------------------------------------------------------------------


class TestProperty3BatchSizeEnforcement:
    """Property 3: Batch size enforcement (>500 raises ValueError).

    Generates random lists of ContractSpec with length 501-1000.
    Asserts: ValueError raised without TWS connection attempt.

    Validates: Requirements 4.3
    """

    @given(
        batch_size=st.integers(min_value=501, max_value=1000),
    )
    @settings(max_examples=50, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_3_oversized_batch_raises_value_error(
        self,
        batch_size: int,
        tmp_path: Path,
    ) -> None:
        """Any batch with >500 specs raises ValueError before connecting."""
        # Construct a service with valid dependencies
        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            trading_mode="paper",
        )
        storage_root = tmp_path / "data"
        metadata_db_path = tmp_path / "metadata.sqlite"
        live_state_db_path = tmp_path / "live_state.sqlite"
        dispenser = RequestIdDispenser(start_id=9000)

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=dispenser,
        )

        # Build an oversized batch of valid EquitySpecs
        spec = EquitySpec(
            symbol="AAPL",
            exchange="SMART",
            primary_exchange="NASDAQ",
            currency="USD",
        )
        oversized_specs = [spec] * batch_size

        # Patch ResearchClient to verify it is NEVER instantiated
        with patch("src.data.research_client.ResearchClient") as mock_client_cls:
            with pytest.raises(ValueError, match="exceeds maximum of 500"):
                service.run_batch(
                    specs=oversized_specs,
                    bar_size="1 day",
                    start_date=datetime(2024, 1, 1, tzinfo=UTC),
                    end_date=datetime(2024, 6, 1, tzinfo=UTC),
                )

            # ResearchClient must NEVER have been instantiated
            mock_client_cls.assert_not_called()


# ---------------------------------------------------------------------------
# Property test — guaranteed disconnect (Property 4, Req 1.4)
# ---------------------------------------------------------------------------


class TestProperty4GuaranteedDisconnect:
    """Property 4: Guaranteed disconnect on all exit paths.

    Generates random batches with injected mock failures at various stages.
    Asserts: ResearchClient.disconnect() called exactly once if connected.

    Validates: Requirements 1.4
    """

    @given(
        failure_stage=st.sampled_from(
            [
                "download_batch",
                "downloader_construction",
                "metadata_construction",
                "parquet_store_construction",
            ]
        ),
        batch_size=st.integers(min_value=1, max_value=10),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_4_disconnect_called_on_any_post_connect_failure(
        self,
        failure_stage: str,
        batch_size: int,
        tmp_path: Path,
    ) -> None:
        """disconnect() is called exactly once regardless of failure stage."""
        # Construct a service with valid dependencies
        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            trading_mode="paper",
        )
        storage_root = tmp_path / "data"
        metadata_db_path = tmp_path / "metadata.sqlite"
        live_state_db_path = tmp_path / "live_state.sqlite"
        dispenser = RequestIdDispenser(start_id=9000)

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=dispenser,
        )

        # Build a valid batch
        spec = EquitySpec(
            symbol="AAPL",
            exchange="SMART",
            primary_exchange="NASDAQ",
            currency="USD",
        )
        specs = [spec] * batch_size

        # Configure mocks based on failure stage
        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []

        patches = [
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient", return_value=mock_client),
        ]

        if failure_stage == "download_batch":
            patches.append(
                patch(
                    "src.data.historical.download_service.HistoricalDownloader",
                    return_value=MagicMock(
                        download_batch=MagicMock(side_effect=RuntimeError(f"Failure at {failure_stage}"))
                    ),
                )
            )
        elif failure_stage == "downloader_construction":
            patches.append(
                patch(
                    "src.data.historical.download_service.HistoricalDownloader",
                    side_effect=TypeError(f"Failure at {failure_stage}"),
                )
            )
        elif failure_stage == "metadata_construction":
            patches.append(
                patch(
                    "src.data.historical.download_service.MetadataIndex",
                    side_effect=ValueError(f"Failure at {failure_stage}"),
                )
            )
        elif failure_stage == "parquet_store_construction":
            patches.append(
                patch(
                    "src.data.historical.download_service.ParquetStore",
                    side_effect=ValueError(f"Failure at {failure_stage}"),
                )
            )

        # Execute with all patches active
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)

            with pytest.raises((RuntimeError, TypeError, ValueError)):
                service.run_batch(
                    specs=specs,
                    bar_size="1 day",
                    start_date=datetime(2024, 1, 1, tzinfo=UTC),
                    end_date=datetime(2024, 6, 1, tzinfo=UTC),
                )

        # disconnect MUST be called exactly once after successful connect
        mock_client.disconnect.assert_called_once()

    @given(
        batch_size=st.integers(min_value=1, max_value=20),
    )
    @settings(max_examples=50, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_4_disconnect_called_on_success(
        self,
        batch_size: int,
        tmp_path: Path,
    ) -> None:
        """disconnect() is called exactly once even on successful completion."""
        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            trading_mode="paper",
        )
        storage_root = tmp_path / "data"
        metadata_db_path = tmp_path / "metadata.sqlite"
        live_state_db_path = tmp_path / "live_state.sqlite"
        dispenser = RequestIdDispenser(start_id=9000)

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=dispenser,
        )

        spec = EquitySpec(
            symbol="AAPL",
            exchange="SMART",
            primary_exchange="NASDAQ",
            currency="USD",
        )
        specs = [spec] * batch_size

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []
        mock_downloader = MagicMock()
        mock_downloader.download_batch.return_value = BatchResult(
            total_contracts=batch_size,
            results=[
                ContractResult(
                    symbol="AAPL",
                    sec_type="STK",
                    bar_size="1 day",
                    status="success",
                    bars_downloaded=252,
                )
            ]
            * batch_size,
        )

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient", return_value=mock_client),
            patch(
                "src.data.historical.download_service.HistoricalDownloader",
                return_value=mock_downloader,
            ),
        ):
            result = service.run_batch(
                specs=specs,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 6, 1, tzinfo=UTC),
            )

        assert result.total_contracts == batch_size
        mock_client.connect.assert_called_once()
        mock_client.disconnect.assert_called_once()


# ---------------------------------------------------------------------------
# Property test — result count equals input count (Property 5, Req 4.4, 4.5)
# ---------------------------------------------------------------------------


class TestProperty5ResultCountEqualsInputCount:
    """Property 5: Result count equals input count.

    Generates random valid batches of length 1-100.
    Asserts: len(BatchResult.results) == N and BatchResult.total_contracts == N.

    Validates: Requirements 4.4, 4.5
    """

    @given(
        batch_size=st.integers(min_value=1, max_value=100),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_5_result_count_matches_input_count(
        self,
        batch_size: int,
        tmp_path: Path,
    ) -> None:
        """BatchResult always contains exactly N results for N input specs."""
        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            trading_mode="paper",
        )
        storage_root = tmp_path / "data"
        metadata_db_path = tmp_path / "metadata.sqlite"
        live_state_db_path = tmp_path / "live_state.sqlite"
        dispenser = RequestIdDispenser(start_id=9000)

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=dispenser,
        )

        spec = EquitySpec(
            symbol="AAPL",
            exchange="SMART",
            primary_exchange="NASDAQ",
            currency="USD",
        )
        specs = [spec] * batch_size

        # Mock the downloader to return exactly batch_size results
        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []
        mock_downloader = MagicMock()
        mock_downloader.download_batch.return_value = BatchResult(
            total_contracts=batch_size,
            results=[
                ContractResult(
                    symbol="AAPL",
                    sec_type="STK",
                    bar_size="1 day",
                    status="success",
                    bars_downloaded=252,
                )
            ]
            * batch_size,
        )

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient", return_value=mock_client),
            patch(
                "src.data.historical.download_service.HistoricalDownloader",
                return_value=mock_downloader,
            ),
        ):
            result = service.run_batch(
                specs=specs,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 6, 1, tzinfo=UTC),
            )

        # Core property assertion: result count == input count
        assert result.total_contracts == batch_size
        assert len(result.results) == batch_size

    @given(
        batch_size=st.integers(min_value=1, max_value=50),
        num_failures=st.integers(min_value=0, max_value=10),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_5_result_count_preserved_with_mixed_outcomes(
        self,
        batch_size: int,
        num_failures: int,
        tmp_path: Path,
    ) -> None:
        """Result count == N even when some symbols fail and some succeed."""
        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            trading_mode="paper",
        )
        storage_root = tmp_path / "data"
        metadata_db_path = tmp_path / "metadata.sqlite"
        live_state_db_path = tmp_path / "live_state.sqlite"
        dispenser = RequestIdDispenser(start_id=9000)

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=dispenser,
        )

        spec = EquitySpec(
            symbol="AAPL",
            exchange="SMART",
            primary_exchange="NASDAQ",
            currency="USD",
        )
        specs = [spec] * batch_size

        # Build a mixed-outcome result: some succeed, some fail
        actual_failures = min(num_failures, batch_size)
        results_list: list[ContractResult] = []
        for i in range(batch_size):
            if i < actual_failures:
                results_list.append(
                    ContractResult(
                        symbol="AAPL",
                        sec_type="STK",
                        bar_size="1 day",
                        status="failed",
                        bars_downloaded=0,
                        error_message="Simulated failure",
                    )
                )
            else:
                results_list.append(
                    ContractResult(
                        symbol="AAPL",
                        sec_type="STK",
                        bar_size="1 day",
                        status="success",
                        bars_downloaded=252,
                    )
                )

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []
        mock_downloader = MagicMock()
        mock_downloader.download_batch.return_value = BatchResult(
            total_contracts=batch_size,
            results=results_list,
        )

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient", return_value=mock_client),
            patch(
                "src.data.historical.download_service.HistoricalDownloader",
                return_value=mock_downloader,
            ),
        ):
            result = service.run_batch(
                specs=specs,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 6, 1, tzinfo=UTC),
            )

        # Core property assertion: count always matches, regardless of outcomes
        assert result.total_contracts == batch_size
        assert len(result.results) == batch_size


# ---------------------------------------------------------------------------
# Property test — per-symbol failure isolation (Property 6, Req 4.4)
# ---------------------------------------------------------------------------


class TestProperty6PerSymbolFailureIsolation:
    """Property 6: Per-symbol failure isolation.

    Generates random batches with random failure injection (error 354,
    connection error, server error). Asserts: non-failing symbols have
    status != "failed".

    Validates: Requirements 4.4
    """

    @given(
        batch_size=st.integers(min_value=2, max_value=20),
        failure_indices=st.lists(
            st.integers(min_value=0, max_value=19),
            min_size=1,
            max_size=5,
            unique=True,
        ),
        failure_type=st.sampled_from(["failed", "skipped"]),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_6_non_failing_symbols_not_marked_failed(
        self,
        batch_size: int,
        failure_indices: list[int],
        failure_type: str,
        tmp_path: Path,
    ) -> None:
        """Non-failing symbols always have status != 'failed'."""
        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            trading_mode="paper",
        )
        storage_root = tmp_path / "data"
        metadata_db_path = tmp_path / "metadata.sqlite"
        live_state_db_path = tmp_path / "live_state.sqlite"
        dispenser = RequestIdDispenser(start_id=9000)

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=dispenser,
        )

        # Generate unique symbols for each position
        symbols = [f"SYM{i:03d}" for i in range(batch_size)]
        specs = [
            EquitySpec(
                symbol=sym,
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            )
            for sym in symbols
        ]

        # Clamp failure_indices to valid range for this batch_size
        valid_failure_indices = {idx for idx in failure_indices if idx < batch_size}

        # Build mock results: failures at specified indices, success elsewhere
        results_list: list[ContractResult] = []
        for i in range(batch_size):
            if i in valid_failure_indices:
                error_msg = (
                    "Market data subscription missing (error 354)"
                    if failure_type == "skipped"
                    else "Network error on chunk 1/1"
                )
                results_list.append(
                    ContractResult(
                        symbol=symbols[i],
                        sec_type="STK",
                        bar_size="1 day",
                        status=failure_type,
                        bars_downloaded=0,
                        error_message=error_msg,
                    )
                )
            else:
                results_list.append(
                    ContractResult(
                        symbol=symbols[i],
                        sec_type="STK",
                        bar_size="1 day",
                        status="success",
                        bars_downloaded=252,
                    )
                )

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []
        mock_downloader = MagicMock()
        mock_downloader.download_batch.return_value = BatchResult(
            total_contracts=batch_size,
            results=results_list,
        )

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient", return_value=mock_client),
            patch(
                "src.data.historical.download_service.HistoricalDownloader",
                return_value=mock_downloader,
            ),
        ):
            result = service.run_batch(
                specs=specs,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 6, 1, tzinfo=UTC),
            )

        # Core property assertion: non-failing symbols MUST NOT be marked failed
        for i, contract_result in enumerate(result.results):
            if i not in valid_failure_indices:
                assert contract_result.status != "failed", (
                    f"Symbol {contract_result.symbol} at index {i} should not be 'failed' "
                    f"— only indices {valid_failure_indices} were injected as failures"
                )
                assert contract_result.status == "success"
                assert contract_result.bars_downloaded > 0

    @given(
        batch_size=st.integers(min_value=3, max_value=15),
        single_failure_idx=st.integers(min_value=0, max_value=14),
    )
    @settings(max_examples=75, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_6_single_failure_does_not_corrupt_others(
        self,
        batch_size: int,
        single_failure_idx: int,
        tmp_path: Path,
    ) -> None:
        """A single symbol failure leaves all other symbols with 'success'."""
        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            trading_mode="paper",
        )
        storage_root = tmp_path / "data"
        metadata_db_path = tmp_path / "metadata.sqlite"
        live_state_db_path = tmp_path / "live_state.sqlite"
        dispenser = RequestIdDispenser(start_id=9000)

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=dispenser,
        )

        symbols = [f"T{i:04d}" for i in range(batch_size)]
        specs = [
            EquitySpec(
                symbol=sym,
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            )
            for sym in symbols
        ]

        # Clamp to valid index
        fail_idx = single_failure_idx % batch_size

        # Build results with exactly one failure
        results_list: list[ContractResult] = []
        for i in range(batch_size):
            if i == fail_idx:
                results_list.append(
                    ContractResult(
                        symbol=symbols[i],
                        sec_type="STK",
                        bar_size="1 day",
                        status="failed",
                        bars_downloaded=0,
                        error_message="Network error on chunk 1/1",
                    )
                )
            else:
                results_list.append(
                    ContractResult(
                        symbol=symbols[i],
                        sec_type="STK",
                        bar_size="1 day",
                        status="success",
                        bars_downloaded=120,
                    )
                )

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []
        mock_downloader = MagicMock()
        mock_downloader.download_batch.return_value = BatchResult(
            total_contracts=batch_size,
            results=results_list,
        )

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient", return_value=mock_client),
            patch(
                "src.data.historical.download_service.HistoricalDownloader",
                return_value=mock_downloader,
            ),
        ):
            result = service.run_batch(
                specs=specs,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 6, 1, tzinfo=UTC),
            )

        # Total results preserved
        assert len(result.results) == batch_size

        # The failed symbol is actually failed
        assert result.results[fail_idx].status == "failed"

        # All other symbols are NOT failed
        for i, cr in enumerate(result.results):
            if i != fail_idx:
                assert cr.status == "success", (
                    f"Symbol {cr.symbol} at index {i} should be 'success', "
                    f"only index {fail_idx} was the injected failure"
                )
                assert cr.bars_downloaded == 120


# ---------------------------------------------------------------------------
# run_batch_tuples tests
# ---------------------------------------------------------------------------


class TestRunBatchTuples:
    """Verify run_batch_tuples() lifecycle: validation, delegation, disconnect."""

    def test_empty_tuples_returns_immediately(
        self,
        service: StandaloneDownloadService,
    ) -> None:
        """Empty tuple list returns empty BatchResult without connecting to TWS."""
        with patch("src.data.research_client.ResearchClient") as mock_client_cls:
            result = service.run_batch_tuples(tuples=[])

        assert result.total_contracts == 0
        assert result.results == []
        mock_client_cls.assert_not_called()

    def test_exceeding_max_batch_size_raises(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """Batch exceeding 500 tuples raises ValueError."""
        oversized = [
            (sample_equity_spec, "1 day", datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 3, 1, tzinfo=UTC))
        ] * (_MAX_BATCH_SIZE + 1)
        with pytest.raises(ValueError, match="exceeds maximum of 500"):
            service.run_batch_tuples(tuples=oversized)

    def test_mixed_bar_sizes_raises(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """Tuples with different bar_size values raise ValueError."""
        tuples = [
            (sample_equity_spec, "5 mins", datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 3, 1, tzinfo=UTC)),
            (sample_equity_spec, "1 day", datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 3, 1, tzinfo=UTC)),
        ]
        with pytest.raises(ValueError, match="same bar_size"):
            service.run_batch_tuples(tuples=tuples)

    def test_successful_delegation(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """Successful run delegates tuples to download_batch and disconnects."""
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 6, 1, tzinfo=UTC)
        tuples = [(sample_equity_spec, "5 mins", start, end)]

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch("src.data.historical.download_service.HistoricalDownloader") as mock_dl_cls,
        ):
            mock_client = MagicMock()
            mock_client.fetch_contract_details.return_value = []
            mock_client_cls.return_value = mock_client

            mock_downloader = MagicMock()
            mock_dl_cls.return_value = mock_downloader
            mock_downloader.download_batch.return_value = BatchResult(
                total_contracts=1,
                results=[
                    ContractResult(
                        symbol="AAPL",
                        sec_type="STK",
                        bar_size="5 mins",
                        status="success",
                        bars_downloaded=500,
                    )
                ],
            )

            result = service.run_batch_tuples(tuples=tuples)

        mock_client.connect.assert_called_once()
        mock_downloader.download_batch.assert_called_once()
        mock_client.disconnect.assert_called_once()
        assert result.total_contracts == 1
        assert result.results[0].status == "success"

    def test_per_symbol_date_ranges_forwarded(
        self,
        service: StandaloneDownloadService,
    ) -> None:
        """Each tuple's per-symbol date range is forwarded correctly to download_batch."""
        spec_a = EquitySpec(symbol="AAPL", exchange="SMART", primary_exchange="NASDAQ", currency="USD")
        spec_b = EquitySpec(symbol="MSFT", exchange="SMART", primary_exchange="NASDAQ", currency="USD")

        start_a = datetime(2024, 1, 1, tzinfo=UTC)
        start_b = datetime(2024, 3, 15, tzinfo=UTC)
        end = datetime(2024, 6, 1, tzinfo=UTC)

        tuples = [
            (spec_a, "5 mins", start_a, end),
            (spec_b, "5 mins", start_b, end),
        ]

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch("src.data.historical.download_service.HistoricalDownloader") as mock_dl_cls,
        ):
            mock_client = MagicMock()
            mock_client.fetch_contract_details.return_value = []
            mock_client_cls.return_value = mock_client

            mock_downloader = MagicMock()
            mock_dl_cls.return_value = mock_downloader
            mock_downloader.download_batch.return_value = BatchResult(
                total_contracts=2,
                results=[
                    ContractResult(
                        symbol="AAPL", sec_type="STK", bar_size="5 mins", status="success", bars_downloaded=100
                    ),
                    ContractResult(
                        symbol="MSFT", sec_type="STK", bar_size="5 mins", status="success", bars_downloaded=80
                    ),
                ],
            )

            service.run_batch_tuples(tuples=tuples)

        # Verify tuples were forwarded with per-symbol dates
        call_kwargs = mock_downloader.download_batch.call_args.kwargs
        batch_tuples = call_kwargs["specs"]
        assert len(batch_tuples) == 2
        assert batch_tuples[0] == (spec_a, "5 mins", start_a, end)
        assert batch_tuples[1] == (spec_b, "5 mins", start_b, end)

    def test_guaranteed_disconnect_on_exception(
        self,
        service: StandaloneDownloadService,
        sample_equity_spec: EquitySpec,
    ) -> None:
        """Disconnect is called even when download_batch raises."""
        tuples = [(sample_equity_spec, "1 day", datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 3, 1, tzinfo=UTC))]

        with (
            patch("src.data.historical.download_service.check_download_safety"),
            patch("src.data.research_client.ResearchClient") as mock_client_cls,
            patch("src.data.historical.download_service.HistoricalDownloader") as mock_dl_cls,
        ):
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client

            mock_downloader = MagicMock()
            mock_dl_cls.return_value = mock_downloader
            mock_downloader.download_batch.side_effect = RuntimeError("unexpected")

            with pytest.raises(RuntimeError, match="unexpected"):
                service.run_batch_tuples(tuples=tuples)

        # disconnect MUST be called regardless of exception
        mock_client.disconnect.assert_called_once()

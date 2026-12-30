"""Unit tests for src.data.historical.resolver module.

Tests the DownloadIfMissingResolver with mocked ParquetStore and
StandaloneDownloadService dependencies to verify all three resolution
modes and partial-coverage gap-fill logic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.core.errors import IBKRConnectionError
from src.core.file_lock import LockTimeoutError
from src.data.historical.download_service import StandaloneDownloadService
from src.data.historical.models import BatchResult, ContractResult, EquitySpec
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.resolver import DownloadIfMissingResolver, ResolverResult


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_equity_spec(symbol: str = "AAPL") -> EquitySpec:
    """Create a minimal EquitySpec for testing."""
    return EquitySpec(
        symbol=symbol,
        exchange="SMART",
        primary_exchange="NASDAQ",
        currency="USD",
    )


def _make_df(start: str, periods: int, freq: str = "D") -> pd.DataFrame:
    """Create a minimal OHLCV DataFrame with UTC DatetimeIndex."""
    idx = pd.date_range(start=start, periods=periods, freq=freq, tz="UTC")
    return pd.DataFrame(
        {
            "open": range(periods),
            "high": range(1, periods + 1),
            "low": range(periods),
            "close": range(periods),
            "volume": [100.0] * periods,
        },
        index=idx,
        dtype="float64",
    )


def _make_batch_result(status: str = "success") -> BatchResult:
    """Create a minimal successful BatchResult."""
    return BatchResult(
        total_contracts=1,
        results=[
            ContractResult(
                symbol="AAPL",
                sec_type="STK",
                bar_size="1 day",
                status=status,
                bars_downloaded=10,
            )
        ],
    )


@pytest.fixture
def mock_store(tmp_path):
    """Create a real ParquetStore with mocked read/write methods."""
    return ParquetStore(tmp_path)


@pytest.fixture
def mock_service():
    """Create a MagicMock mimicking StandaloneDownloadService."""
    return MagicMock(spec=StandaloneDownloadService)


@pytest.fixture
def resolver(mock_store, mock_service):
    """Create a DownloadIfMissingResolver with mocked dependencies."""
    # Patch isinstance check for service since we use MagicMock
    with patch(
        "src.data.historical.resolver.isinstance",
        side_effect=lambda obj, cls: True,
    ):
        pass
    # Use real ParquetStore (already valid type), mock the service
    # We need to bypass the isinstance check for the mock service
    resolver = object.__new__(DownloadIfMissingResolver)
    resolver._store = mock_store
    resolver._service = mock_service
    return resolver


# ---------------------------------------------------------------------------
# ResolverResult tests
# ---------------------------------------------------------------------------


class TestResolverResult:
    """Tests for the ResolverResult plain class."""

    def test_attributes_stored(self):
        df = _make_df("2024-01-01", 5)
        result = ResolverResult(data=df, status="full", message="test msg")

        assert result.data is df
        assert result.status == "full"
        assert result.message == "test msg"

    def test_none_data(self):
        result = ResolverResult(data=None, status="not_found")

        assert result.data is None
        assert result.status == "not_found"
        assert result.message == ""

    def test_default_message(self):
        result = ResolverResult(data=None, status="partial_local_only")
        assert result.message == ""


# ---------------------------------------------------------------------------
# Constructor validation tests
# ---------------------------------------------------------------------------


class TestConstructorValidation:
    """Tests for DownloadIfMissingResolver constructor type checking."""

    def test_invalid_store_type_raises(self, mock_service):
        with pytest.raises(TypeError, match="store must be a ParquetStore"):
            DownloadIfMissingResolver(store="not_a_store", download_service=mock_service)

    def test_invalid_service_type_raises(self, tmp_path):
        store = ParquetStore(tmp_path)
        with pytest.raises(TypeError, match="download_service must be a StandaloneDownloadService"):
            DownloadIfMissingResolver(store=store, download_service="not_a_service")


# ---------------------------------------------------------------------------
# Mode: local_only
# ---------------------------------------------------------------------------


class TestLocalOnlyMode:
    """Tests for resolve() with mode='local_only'."""

    def test_no_local_data_returns_not_found(self, resolver, mock_store):
        mock_store.read = MagicMock(return_value=None)
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 31, tzinfo=UTC),
            mode="local_only",
        )

        assert result.status == "not_found"
        assert result.data is None

    def test_local_data_covers_range(self, resolver, mock_store):
        df = _make_df("2024-01-01", 31)
        mock_store.read = MagicMock(return_value=df)
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 1, 5, tzinfo=UTC),
            end_date=datetime(2024, 1, 20, tzinfo=UTC),
            mode="local_only",
        )

        assert result.status == "full"
        assert result.data is not None
        assert len(result.data) > 0
        # Prove no TWS connection was attempted
        resolver._service.run_batch.assert_not_called()

    def test_local_data_does_not_cover_range(self, resolver, mock_store):
        # Data from Jan 1 to Jan 10, requesting Feb data
        df = _make_df("2024-01-01", 10)
        mock_store.read = MagicMock(return_value=df)
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 2, 1, tzinfo=UTC),
            end_date=datetime(2024, 2, 28, tzinfo=UTC),
            mode="local_only",
        )

        assert result.status == "not_found"
        assert result.data is None

    def test_single_day_range_returns_single_row(self, resolver, mock_store):
        """Single-point query (start_date == end_date) returns exactly one row."""
        df = _make_df("2024-01-01", 31)
        mock_store.read = MagicMock(return_value=df)
        spec = _make_equity_spec()

        # Request a single day that exists in the data
        target = datetime(2024, 1, 15, tzinfo=UTC)
        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=target,
            end_date=target,
            mode="local_only",
        )

        assert result.status == "full"
        assert result.data is not None
        assert len(result.data) == 1
        resolver._service.run_batch.assert_not_called()


# ---------------------------------------------------------------------------
# Mode: download_if_missing
# ---------------------------------------------------------------------------


class TestDownloadIfMissingMode:
    """Tests for resolve() with mode='download_if_missing'."""

    def test_full_coverage_returns_local(self, resolver, mock_store):
        df = _make_df("2024-01-01", 31)
        mock_store.get_existing_range = MagicMock(
            return_value=(
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 31, tzinfo=UTC),
            )
        )
        mock_store.read = MagicMock(return_value=df)
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 1, 5, tzinfo=UTC),
            end_date=datetime(2024, 1, 20, tzinfo=UTC),
            mode="download_if_missing",
        )

        assert result.status == "full"
        assert result.data is not None
        # Should NOT trigger download
        resolver._service.run_batch.assert_not_called()

    def test_no_local_data_downloads_full_range(self, resolver, mock_store):
        mock_store.get_existing_range = MagicMock(return_value=None)
        df_after_download = _make_df("2024-01-01", 31)
        mock_store.read = MagicMock(return_value=df_after_download)
        resolver._service.run_batch = MagicMock(return_value=_make_batch_result())
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 31, tzinfo=UTC),
            mode="download_if_missing",
        )

        assert result.status == "downloaded"
        assert result.data is not None
        resolver._service.run_batch.assert_called_once()

    def test_partial_coverage_suffix_gap(self, resolver, mock_store):
        """Local data covers Jan 1-15, requesting Jan 1-31. Should download gap Jan 15-31."""
        mock_store.get_existing_range = MagicMock(
            return_value=(
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 15, tzinfo=UTC),
            )
        )
        full_df = _make_df("2024-01-01", 31)
        mock_store.read = MagicMock(return_value=full_df)
        resolver._service.run_batch = MagicMock(return_value=_make_batch_result())
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 31, tzinfo=UTC),
            mode="download_if_missing",
        )

        assert result.status == "downloaded"
        # Verify the download was called with the gap range
        call_args = resolver._service.run_batch.call_args
        assert call_args.kwargs["start_date"] == datetime(2024, 1, 15, tzinfo=UTC)
        assert call_args.kwargs["end_date"] == datetime(2024, 1, 31, tzinfo=UTC)

    def test_partial_coverage_prefix_gap(self, resolver, mock_store):
        """Local data covers Jan 15-31, requesting Jan 1-31. Should download gap Jan 1-15."""
        mock_store.get_existing_range = MagicMock(
            return_value=(
                datetime(2024, 1, 15, tzinfo=UTC),
                datetime(2024, 1, 31, tzinfo=UTC),
            )
        )
        full_df = _make_df("2024-01-01", 31)
        mock_store.read = MagicMock(return_value=full_df)
        resolver._service.run_batch = MagicMock(return_value=_make_batch_result())
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 31, tzinfo=UTC),
            mode="download_if_missing",
        )

        assert result.status == "downloaded"
        call_args = resolver._service.run_batch.call_args
        assert call_args.kwargs["start_date"] == datetime(2024, 1, 1, tzinfo=UTC)
        assert call_args.kwargs["end_date"] == datetime(2024, 1, 15, tzinfo=UTC)

    def test_connection_failure_falls_back_to_local(self, resolver, mock_store):
        """TWS connection failure returns partial local data with warning status."""
        mock_store.get_existing_range = MagicMock(return_value=None)
        mock_store.read = MagicMock(return_value=None)
        resolver._service.run_batch = MagicMock(side_effect=IBKRConnectionError("TWS unavailable"))
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 31, tzinfo=UTC),
            mode="download_if_missing",
        )

        assert result.status == "partial_local_only"
        assert result.data is None

    def test_connection_failure_with_partial_local_data(self, resolver, mock_store):
        """TWS failure with some local data returns what's available."""
        local_df = _make_df("2024-01-01", 15)
        mock_store.get_existing_range = MagicMock(
            return_value=(
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 15, tzinfo=UTC),
            )
        )
        # First read for fallback, subsequent reads after download attempt
        mock_store.read = MagicMock(return_value=local_df)
        resolver._service.run_batch = MagicMock(side_effect=IBKRConnectionError("TWS unavailable"))
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 31, tzinfo=UTC),
            mode="download_if_missing",
        )

        assert result.status == "partial_local_only"
        assert result.data is not None
        assert len(result.data) > 0

    def test_other_errors_propagate(self, resolver, mock_store):
        """Only a missing connection falls back to stored bars; any other error reaches the caller."""
        mock_store.get_existing_range = MagicMock(return_value=None)
        mock_store.read = MagicMock(return_value=None)
        resolver._service.run_batch = MagicMock(side_effect=LockTimeoutError("file in use"))
        spec = _make_equity_spec()

        with pytest.raises(LockTimeoutError):
            resolver.resolve(
                contract_spec=spec,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 1, 31, tzinfo=UTC),
                mode="download_if_missing",
            )


# ---------------------------------------------------------------------------
# Mode: force_download
# ---------------------------------------------------------------------------


class TestForceDownloadMode:
    """Tests for resolve() with mode='force_download'."""

    def test_successful_download(self, resolver, mock_store):
        df = _make_df("2024-01-01", 31)
        mock_store.read = MagicMock(return_value=df)
        resolver._service.run_batch = MagicMock(return_value=_make_batch_result())
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 31, tzinfo=UTC),
            mode="force_download",
        )

        assert result.status == "downloaded"
        assert result.data is not None
        resolver._service.run_batch.assert_called_once()

    def test_connection_failure_raises(self, resolver, mock_store):
        """force_download mode raises IBKRConnectionError — no fallback."""
        resolver._service.run_batch = MagicMock(side_effect=IBKRConnectionError("TWS unavailable"))
        spec = _make_equity_spec()

        with pytest.raises(IBKRConnectionError):
            resolver.resolve(
                contract_spec=spec,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 1, 31, tzinfo=UTC),
                mode="force_download",
            )

    def test_download_produces_no_data(self, resolver, mock_store):
        mock_store.read = MagicMock(return_value=None)
        resolver._service.run_batch = MagicMock(return_value=_make_batch_result("failed"))
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 31, tzinfo=UTC),
            mode="force_download",
        )

        assert result.status == "not_found"
        assert result.data is None

    def test_force_download_ignores_existing_local_data(self, resolver, mock_store):
        """force_download re-downloads regardless of full local coverage.

        Even when get_existing_range indicates complete local data,
        run_batch MUST still be called — force_download never short-circuits.
        """
        df = _make_df("2024-01-01", 31)
        # Set up full local coverage — download_if_missing would skip this
        mock_store.get_existing_range = MagicMock(
            return_value=(
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 31, tzinfo=UTC),
            )
        )
        mock_store.read = MagicMock(return_value=df)
        resolver._service.run_batch = MagicMock(return_value=_make_batch_result())
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 31, tzinfo=UTC),
            mode="force_download",
        )

        assert result.status == "downloaded"
        assert result.data is not None
        # Prove run_batch is called DESPITE full local coverage
        resolver._service.run_batch.assert_called_once()


# ---------------------------------------------------------------------------
# Invalid mode
# ---------------------------------------------------------------------------


class TestInvalidMode:
    """Tests for invalid mode parameter."""

    def test_invalid_mode_raises_value_error(self, resolver):
        spec = _make_equity_spec()

        with pytest.raises(ValueError, match="Invalid mode"):
            resolver.resolve(
                contract_spec=spec,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 1, 31, tzinfo=UTC),
                mode="invalid_mode",
            )


# ---------------------------------------------------------------------------
# Gap calculation logic
# ---------------------------------------------------------------------------


class TestGapCalculation:
    """Tests for the internal _calculate_gap static method."""

    def test_suffix_gap(self):
        gap_start, gap_end = DownloadIfMissingResolver._calculate_gap(
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 31, tzinfo=UTC),
            local_start=datetime(2024, 1, 1, tzinfo=UTC),
            local_end=datetime(2024, 1, 15, tzinfo=UTC),
        )
        assert gap_start == datetime(2024, 1, 15, tzinfo=UTC)
        assert gap_end == datetime(2024, 1, 31, tzinfo=UTC)

    def test_prefix_gap(self):
        gap_start, gap_end = DownloadIfMissingResolver._calculate_gap(
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 31, tzinfo=UTC),
            local_start=datetime(2024, 1, 15, tzinfo=UTC),
            local_end=datetime(2024, 1, 31, tzinfo=UTC),
        )
        assert gap_start == datetime(2024, 1, 1, tzinfo=UTC)
        assert gap_end == datetime(2024, 1, 15, tzinfo=UTC)

    def test_both_gaps_downloads_full_range(self):
        gap_start, gap_end = DownloadIfMissingResolver._calculate_gap(
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 3, 31, tzinfo=UTC),
            local_start=datetime(2024, 1, 15, tzinfo=UTC),
            local_end=datetime(2024, 3, 15, tzinfo=UTC),
        )
        assert gap_start == datetime(2024, 1, 1, tzinfo=UTC)
        assert gap_end == datetime(2024, 3, 31, tzinfo=UTC)


# ---------------------------------------------------------------------------
# _filter_range static method tests
# ---------------------------------------------------------------------------


class TestFilterRange:
    """Tests for the _filter_range static method."""

    def test_filter_with_tz_naive_input(self):
        """Naive datetime inputs are localized to UTC before filtering."""
        df = _make_df("2024-01-01", 31)  # UTC-aware index
        # Pass naive datetimes (no tzinfo) — intentional to test tz-naive handling
        start = datetime(2024, 1, 10, 0, 0, 0)
        end = datetime(2024, 1, 20, 0, 0, 0)

        result = DownloadIfMissingResolver._filter_range(df, start, end)

        assert len(result) > 0
        assert result.index.min() >= pd.Timestamp("2024-01-10", tz="UTC")
        assert result.index.max() <= pd.Timestamp("2024-01-20", tz="UTC")

    def test_filter_with_none_df_returns_empty(self):
        """None input returns empty DataFrame."""
        result = DownloadIfMissingResolver._filter_range(
            None, datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 31, tzinfo=UTC)
        )
        assert result.empty

    def test_filter_with_empty_df_returns_empty(self):
        """Empty DataFrame input returns empty DataFrame."""
        empty_df = pd.DataFrame()
        result = DownloadIfMissingResolver._filter_range(
            empty_df, datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 31, tzinfo=UTC)
        )
        assert result.empty

    def test_filter_range_outside_data_returns_empty(self):
        """Requesting a range completely outside the data returns empty."""
        df = _make_df("2024-01-01", 10)  # Jan 1-10
        result = DownloadIfMissingResolver._filter_range(
            df, datetime(2024, 6, 1, tzinfo=UTC), datetime(2024, 6, 30, tzinfo=UTC)
        )
        assert result.empty


# ---------------------------------------------------------------------------
# Property 7: Full local coverage skips TWS
# ---------------------------------------------------------------------------


class TestProperty7FullLocalCoverageSkipsTWS:
    """Property 7: Full local coverage skips TWS.

    For any (symbol, bar_size, start_date, end_date) request where
    ParquetStore.get_existing_range() returns a range that fully
    contains [start_date, end_date], DownloadIfMissingResolver.resolve()
    in "download_if_missing" mode returns local data without invoking
    StandaloneDownloadService.run_batch().

    Validates: Requirements 5.2
    """

    @given(
        offset_start=st.integers(min_value=0, max_value=365),
        width=st.integers(min_value=1, max_value=365),
    )
    @settings(max_examples=200, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_7_full_coverage_never_calls_run_batch(
        self,
        resolver: DownloadIfMissingResolver,
        mock_store,
        offset_start: int,
        width: int,
    ) -> None:
        """When local data fully covers the requested range, run_batch is never called."""
        base = datetime(2020, 1, 1, tzinfo=UTC)
        start_date = base + timedelta(days=offset_start)
        end_date = start_date + timedelta(days=width)

        # Local data covers [base, base + 730 days] — always covers any request in range
        local_start = base
        local_end = base + timedelta(days=730)

        mock_store.get_existing_range = MagicMock(return_value=(local_start, local_end))
        df = _make_df(start_date.strftime("%Y-%m-%d"), width)
        mock_store.read = MagicMock(return_value=df)
        spec = _make_equity_spec()

        result = resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=start_date,
            end_date=end_date,
            mode="download_if_missing",
        )

        assert result.status == "full"
        resolver._service.run_batch.assert_not_called()


# ---------------------------------------------------------------------------
# Property 8: Partial coverage downloads only gaps
# ---------------------------------------------------------------------------


class TestProperty8PartialCoverageDownloadsOnlyGaps:
    """Property 8: Partial coverage downloads only gaps.

    For any request where local data covers only part of the range,
    the resolver downloads only the missing portion — not the full range.

    Validates: Requirements 5.3
    """

    @given(
        offset_start=st.integers(min_value=0, max_value=365),
        width=st.integers(min_value=3, max_value=365),
        gap_fraction=st.floats(min_value=0.1, max_value=0.9),
    )
    @settings(max_examples=200, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_8_suffix_gap_downloads_only_missing_tail(
        self,
        resolver: DownloadIfMissingResolver,
        mock_store,
        offset_start: int,
        width: int,
        gap_fraction: float,
    ) -> None:
        """Suffix gap: local covers [start, local_end], download covers [local_end, end]."""
        base = datetime(2020, 1, 1, tzinfo=UTC)
        start_date = base + timedelta(days=offset_start)
        end_date = start_date + timedelta(days=width)

        # Local data ends before end_date (suffix gap)
        covered_days = max(1, int(width * gap_fraction))
        local_end = start_date + timedelta(days=covered_days)

        # Ensure local_end is strictly before end_date
        if local_end >= end_date:
            local_end = end_date - timedelta(days=1)

        mock_store.get_existing_range = MagicMock(return_value=(start_date, local_end))
        full_df = _make_df(start_date.strftime("%Y-%m-%d"), width)
        mock_store.read = MagicMock(return_value=full_df)
        resolver._service.run_batch = MagicMock(return_value=_make_batch_result())
        spec = _make_equity_spec()

        resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=start_date,
            end_date=end_date,
            mode="download_if_missing",
        )

        # run_batch must be called with the gap range, not the full range
        resolver._service.run_batch.assert_called_once()
        call_args = resolver._service.run_batch.call_args
        assert call_args.kwargs["start_date"] == local_end
        assert call_args.kwargs["end_date"] == end_date

    @given(
        offset_start=st.integers(min_value=0, max_value=365),
        width=st.integers(min_value=3, max_value=365),
        gap_fraction=st.floats(min_value=0.1, max_value=0.9),
    )
    @settings(max_examples=200, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_8_prefix_gap_downloads_only_missing_head(
        self,
        resolver: DownloadIfMissingResolver,
        mock_store,
        offset_start: int,
        width: int,
        gap_fraction: float,
    ) -> None:
        """Prefix gap: local covers [local_start, end], download covers [start, local_start]."""
        base = datetime(2020, 1, 1, tzinfo=UTC)
        start_date = base + timedelta(days=offset_start)
        end_date = start_date + timedelta(days=width)

        # Local data starts after start_date (prefix gap)
        gap_days = max(1, int(width * gap_fraction))
        local_start = start_date + timedelta(days=gap_days)

        # Ensure local_start is strictly after start_date
        if local_start <= start_date:
            local_start = start_date + timedelta(days=1)

        mock_store.get_existing_range = MagicMock(return_value=(local_start, end_date))
        full_df = _make_df(start_date.strftime("%Y-%m-%d"), width)
        mock_store.read = MagicMock(return_value=full_df)
        resolver._service.run_batch = MagicMock(return_value=_make_batch_result())
        spec = _make_equity_spec()

        resolver.resolve(
            contract_spec=spec,
            bar_size="1 day",
            start_date=start_date,
            end_date=end_date,
            mode="download_if_missing",
        )

        # run_batch must be called with the gap range, not the full range
        resolver._service.run_batch.assert_called_once()
        call_args = resolver._service.run_batch.call_args
        assert call_args.kwargs["start_date"] == start_date
        assert call_args.kwargs["end_date"] == local_start


# ---------------------------------------------------------------------------
# Module-level exports
# ---------------------------------------------------------------------------


class TestModuleExports:
    """Tests for __all__ and import accessibility."""

    def test_all_exports(self):
        from src.data.historical import resolver

        assert "DownloadIfMissingResolver" in resolver.__all__
        assert "ResolverResult" in resolver.__all__

    def test_import_classes(self):
        from src.data.historical.resolver import (
            DownloadIfMissingResolver,
            ResolverResult,
        )

        assert DownloadIfMissingResolver is not None
        assert ResolverResult is not None

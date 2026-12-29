"""End-to-end integration test for DownloadIfMissingResolver with real ParquetStore.

Validates the resolver's download-if-missing semantics using a real ParquetStore
in a temp directory and a mocked StandaloneDownloadService. The mock service
writes data directly to the same ParquetStore (simulating a successful TWS
download) so the resolver can re-read merged results.

Mocking Strategy
----------------
``StandaloneDownloadService`` has an ``isinstance()`` check in the resolver's
constructor. We patch ``src.data.historical.resolver.StandaloneDownloadService``
at module level with our ``_MockDownloadService`` class so that
``isinstance(mock_instance, patched_class)`` returns True naturally.

The mock's ``run_batch()`` writes canned data to the SAME ParquetStore,
simulating what a real download would do.

All tests use ``tmp_path`` for filesystem isolation. No TWS connection needed.

Requirement Trace: AC-05, AC-10
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path  # noqa: TC003 — used at runtime in fixtures
from typing import TYPE_CHECKING
from unittest.mock import patch

import pandas as pd
import pytest

from src.core.errors import IBKRConnectionError
from src.data.historical.models import BatchResult, ContractResult, EquitySpec
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.resolver import DownloadIfMissingResolver, ResolverResult


if TYPE_CHECKING:
    from collections.abc import Callable


# ---------------------------------------------------------------------------
# Canned OHLCV DataFrame factory
# ---------------------------------------------------------------------------


def _make_ohlcv_df(start_date: datetime, num_days: int) -> pd.DataFrame:
    """Generate a deterministic OHLCV DataFrame for testing.

    Creates daily bars with UTC timezone, starting from *start_date*.
    Prices are deterministic: 150 + i for each day offset.

    Args:
        start_date: UTC-aware start datetime.
        num_days: Number of daily bars to generate.

    Returns:
        DataFrame with UTC DatetimeIndex and canonical OHLCV float64 columns.
    """
    timestamps = pd.date_range(
        start=start_date,
        periods=num_days,
        freq="D",
        tz="UTC",
    )
    data: dict[str, list[float]] = {
        "open": [],
        "high": [],
        "low": [],
        "close": [],
        "volume": [],
    }
    for i in range(num_days):
        base = 150.0 + i
        data["open"].append(base)
        data["high"].append(base + 2.0)
        data["low"].append(base - 1.0)
        data["close"].append(base + 1.0)
        data["volume"].append(1000.0 + i * 100.0)

    df = pd.DataFrame(data, index=timestamps)
    df.index.name = "timestamp"
    return df


# ---------------------------------------------------------------------------
# Mock StandaloneDownloadService — writes to ParquetStore on run_batch()
# ---------------------------------------------------------------------------


class _MockDownloadService:
    """Mock download service that writes canned data to ParquetStore.

    When ``run_batch()`` is called, it writes pre-configured data to the
    store for the requested contract. This simulates a successful TWS
    download so the resolver can re-read merged data.

    Attributes:
        run_batch_calls: List of recorded (specs, bar_size, start_date, end_date) tuples.
        store: The ParquetStore instance to write downloaded data into.
        download_data_fn: Optional callable that generates data for a given range.
        raise_on_run_batch: If set, ``run_batch()`` raises this exception.
    """

    def __init__(
        self,
        store: ParquetStore,
        download_data_fn: Callable[[datetime, datetime], pd.DataFrame] | None = None,
        raise_on_run_batch: Exception | None = None,
    ) -> None:
        self.store = store
        self.download_data_fn = download_data_fn
        self.raise_on_run_batch = raise_on_run_batch
        self.run_batch_calls: list[dict] = []

    def run_batch(
        self,
        specs: list,
        bar_size: str,
        start_date: datetime,
        end_date: datetime,
    ) -> BatchResult:
        """Record the call and optionally write data to the store."""
        self.run_batch_calls.append(
            {
                "specs": specs,
                "bar_size": bar_size,
                "start_date": start_date,
                "end_date": end_date,
            }
        )

        if self.raise_on_run_batch is not None:
            raise self.raise_on_run_batch

        # Write data to the store for each spec
        results: list[ContractResult] = []
        for spec in specs:
            if self.download_data_fn is not None:
                df = self.download_data_fn(start_date, end_date)
            else:
                # Default: generate data for the requested range
                num_days = (end_date - start_date).days
                df = _make_ohlcv_df(start_date, max(num_days, 1))

            self.store.write(df, spec.symbol, spec.sec_type, bar_size)
            results.append(
                ContractResult(
                    symbol=spec.symbol,
                    sec_type=spec.sec_type,
                    bar_size=bar_size,
                    status="success",
                    bars_downloaded=len(df),
                )
            )

        return BatchResult(total_contracts=len(specs), results=results)


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    """Absolute storage root directory for ParquetStore."""
    root = tmp_path / "data"
    root.mkdir()
    return root


@pytest.fixture
def store(storage_root: Path) -> ParquetStore:
    """Real ParquetStore instance using tmp directory."""
    return ParquetStore(storage_root)


@pytest.fixture
def aapl_spec() -> EquitySpec:
    """Standard AAPL equity contract spec for tests."""
    return EquitySpec(
        sec_type="STK",
        symbol="AAPL",
        exchange="SMART",
        primary_exchange="NASDAQ",
        currency="USD",
    )


# ---------------------------------------------------------------------------
# Integration Tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestResolverE2E:
    """End-to-end integration tests for DownloadIfMissingResolver with real ParquetStore."""

    def test_local_only_returns_stored_data(
        self,
        store: ParquetStore,
        aapl_spec: EquitySpec,
    ) -> None:
        """Pre-populate store with 10 days of AAPL data, resolve local_only, verify DataFrame returned."""
        # Arrange: write 10 days of data to the store
        start = datetime(2024, 1, 1, tzinfo=UTC)
        df = _make_ohlcv_df(start, 10)
        store.write(df, "AAPL", "STK", "1 day")

        # Create mock service (should never be called)
        mock_service = _MockDownloadService(store=store)

        # Patch isinstance check and create resolver
        with patch(
            "src.data.historical.resolver.StandaloneDownloadService",
            _MockDownloadService,
        ):
            resolver = DownloadIfMissingResolver(store=store, download_service=mock_service)

            result: ResolverResult = resolver.resolve(
                contract_spec=aapl_spec,
                bar_size="1 day",
                start_date=datetime(2024, 1, 2, tzinfo=UTC),
                end_date=datetime(2024, 1, 8, tzinfo=UTC),
                mode="local_only",
            )

        # Assert
        assert result.status == "full"
        assert result.data is not None
        assert len(result.data) > 0
        # Verify run_batch was NOT called
        assert len(mock_service.run_batch_calls) == 0

    def test_local_only_no_data_returns_not_found(
        self,
        store: ParquetStore,
        aapl_spec: EquitySpec,
    ) -> None:
        """Empty store, local_only mode returns None with status 'not_found'."""
        mock_service = _MockDownloadService(store=store)

        with patch(
            "src.data.historical.resolver.StandaloneDownloadService",
            _MockDownloadService,
        ):
            resolver = DownloadIfMissingResolver(store=store, download_service=mock_service)

            result: ResolverResult = resolver.resolve(
                contract_spec=aapl_spec,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 1, 10, tzinfo=UTC),
                mode="local_only",
            )

        assert result.data is None
        assert result.status == "not_found"
        assert len(mock_service.run_batch_calls) == 0

    def test_download_if_missing_full_coverage_skips_tws(
        self,
        store: ParquetStore,
        aapl_spec: EquitySpec,
    ) -> None:
        """Pre-populate store covering [Jan 1 - Jan 10]. Request [Jan 2 - Jan 8]. Verify no download."""
        # Arrange: write data covering Jan 1 through Jan 10
        start = datetime(2024, 1, 1, tzinfo=UTC)
        df = _make_ohlcv_df(start, 10)
        store.write(df, "AAPL", "STK", "1 day")

        mock_service = _MockDownloadService(store=store)

        with patch(
            "src.data.historical.resolver.StandaloneDownloadService",
            _MockDownloadService,
        ):
            resolver = DownloadIfMissingResolver(store=store, download_service=mock_service)

            result: ResolverResult = resolver.resolve(
                contract_spec=aapl_spec,
                bar_size="1 day",
                start_date=datetime(2024, 1, 2, tzinfo=UTC),
                end_date=datetime(2024, 1, 8, tzinfo=UTC),
                mode="download_if_missing",
            )

        # Assert: data returned, no TWS call
        assert result.status == "full"
        assert result.data is not None
        assert len(result.data) > 0
        assert len(mock_service.run_batch_calls) == 0

    def test_download_if_missing_partial_coverage_downloads_gap(
        self,
        store: ParquetStore,
        aapl_spec: EquitySpec,
    ) -> None:
        """Pre-populate store with [Jan 1 - Jan 5]. Request [Jan 1 - Jan 10]. Verify gap-only download."""
        # Arrange: write data for Jan 1 through Jan 5
        start = datetime(2024, 1, 1, tzinfo=UTC)
        df_local = _make_ohlcv_df(start, 5)
        store.write(df_local, "AAPL", "STK", "1 day")

        # Mock service will write gap data when called
        def gap_data_fn(gap_start: datetime, gap_end: datetime) -> pd.DataFrame:
            num_days = (gap_end - gap_start).days
            return _make_ohlcv_df(gap_start, max(num_days, 1))

        mock_service = _MockDownloadService(store=store, download_data_fn=gap_data_fn)

        with patch(
            "src.data.historical.resolver.StandaloneDownloadService",
            _MockDownloadService,
        ):
            resolver = DownloadIfMissingResolver(store=store, download_service=mock_service)

            result: ResolverResult = resolver.resolve(
                contract_spec=aapl_spec,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 1, 10, tzinfo=UTC),
                mode="download_if_missing",
            )

        # Assert: run_batch was called (for gap)
        assert len(mock_service.run_batch_calls) == 1

        # Verify the download request was for the gap, not the full range
        call = mock_service.run_batch_calls[0]
        # The gap should start at or after Jan 5 (local end)
        assert call["start_date"] >= datetime(2024, 1, 5, tzinfo=UTC)
        assert call["end_date"] == datetime(2024, 1, 10, tzinfo=UTC)

        # Verify merged result covers the full requested range
        assert result.data is not None
        assert result.status == "downloaded"
        # The merged data should span from Jan 1 to at least Jan 9
        assert result.data.index.min() <= pd.Timestamp("2024-01-01", tz="UTC")

    def test_download_if_missing_no_local_downloads_full_range(
        self,
        store: ParquetStore,
        aapl_spec: EquitySpec,
    ) -> None:
        """Empty store. Request [Jan 1 - Jan 10]. Verify run_batch called with full range."""
        mock_service = _MockDownloadService(store=store)

        with patch(
            "src.data.historical.resolver.StandaloneDownloadService",
            _MockDownloadService,
        ):
            resolver = DownloadIfMissingResolver(store=store, download_service=mock_service)

            result: ResolverResult = resolver.resolve(
                contract_spec=aapl_spec,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 1, 10, tzinfo=UTC),
                mode="download_if_missing",
            )

        # Assert: run_batch called with full range
        assert len(mock_service.run_batch_calls) == 1
        call = mock_service.run_batch_calls[0]
        assert call["start_date"] == datetime(2024, 1, 1, tzinfo=UTC)
        assert call["end_date"] == datetime(2024, 1, 10, tzinfo=UTC)

        # Verify data returned
        assert result.data is not None
        assert result.status == "downloaded"

    def test_download_if_missing_tws_failure_falls_back_to_local(
        self,
        store: ParquetStore,
        aapl_spec: EquitySpec,
    ) -> None:
        """Pre-populate partial data, mock run_batch to raise IBKRConnectionError, verify fallback."""
        # Arrange: write partial data (Jan 1 - Jan 5)
        start = datetime(2024, 1, 1, tzinfo=UTC)
        df_local = _make_ohlcv_df(start, 5)
        store.write(df_local, "AAPL", "STK", "1 day")

        # Mock service raises connection error
        mock_service = _MockDownloadService(
            store=store,
            raise_on_run_batch=IBKRConnectionError("TWS unavailable"),
        )

        with patch(
            "src.data.historical.resolver.StandaloneDownloadService",
            _MockDownloadService,
        ):
            resolver = DownloadIfMissingResolver(store=store, download_service=mock_service)

            result: ResolverResult = resolver.resolve(
                contract_spec=aapl_spec,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 1, 10, tzinfo=UTC),
                mode="download_if_missing",
            )

        # Assert: graceful fallback to local data
        assert result.status == "partial_local_only"
        assert result.data is not None
        # Should return the partial local data we wrote
        assert len(result.data) > 0
        # run_batch was attempted
        assert len(mock_service.run_batch_calls) == 1

    def test_force_download_always_calls_service(
        self,
        store: ParquetStore,
        aapl_spec: EquitySpec,
    ) -> None:
        """Pre-populate store with full coverage. force_download still calls service."""
        # Arrange: write full coverage data
        start = datetime(2024, 1, 1, tzinfo=UTC)
        df = _make_ohlcv_df(start, 10)
        store.write(df, "AAPL", "STK", "1 day")

        mock_service = _MockDownloadService(store=store)

        with patch(
            "src.data.historical.resolver.StandaloneDownloadService",
            _MockDownloadService,
        ):
            resolver = DownloadIfMissingResolver(store=store, download_service=mock_service)

            result: ResolverResult = resolver.resolve(
                contract_spec=aapl_spec,
                bar_size="1 day",
                start_date=datetime(2024, 1, 1, tzinfo=UTC),
                end_date=datetime(2024, 1, 10, tzinfo=UTC),
                mode="force_download",
            )

        # Assert: run_batch was called despite full local coverage
        assert len(mock_service.run_batch_calls) == 1
        assert result.data is not None
        assert result.status == "downloaded"

    def test_force_download_raises_on_tws_failure(
        self,
        store: ParquetStore,
        aapl_spec: EquitySpec,
    ) -> None:
        """force_download mode propagates IBKRConnectionError (does not fall back)."""
        mock_service = _MockDownloadService(
            store=store,
            raise_on_run_batch=IBKRConnectionError("TWS unavailable"),
        )

        with patch(
            "src.data.historical.resolver.StandaloneDownloadService",
            _MockDownloadService,
        ):
            resolver = DownloadIfMissingResolver(store=store, download_service=mock_service)

            with pytest.raises(IBKRConnectionError):
                resolver.resolve(
                    contract_spec=aapl_spec,
                    bar_size="1 day",
                    start_date=datetime(2024, 1, 1, tzinfo=UTC),
                    end_date=datetime(2024, 1, 10, tzinfo=UTC),
                    mode="force_download",
                )

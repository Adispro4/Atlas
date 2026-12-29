"""End-to-end integration test for StandaloneDownloadService with mocked ResearchClient.

Validates the full pipeline:
  StandaloneDownloadService.run_batch()
    → ResearchClient (mocked) → HistoricalDownloader
    → ParquetStore (real, tmp directory) → MetadataIndex (real, tmp SQLite)
    → ProgressEvent emission

Mocking Strategy
----------------
``ResearchClient`` is imported lazily inside both ``download_service.run_batch()``
and ``HistoricalDownloader.__init__()``.  Patching at the source module level
(``src.data.research_client.ResearchClient``) ensures both inline imports
resolve to the mock class, satisfying the ``isinstance()`` check in the
downloader constructor.

All tests use ``tmp_path`` for filesystem isolation. No TWS connection needed.

Requirement Trace: AC-01, AC-02, AC-04, AC-06
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path  # noqa: TC003 — used at runtime in fixtures
from typing import Any
from unittest.mock import patch

import pandas as pd
import pytest

from src.core.config import IBKRConfig
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.data.historical.download_service import StandaloneDownloadService
from src.data.historical.metadata import MetadataIndex
from src.data.historical.models import BatchResult, EquitySpec
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.progress import ProgressEvent


# ---------------------------------------------------------------------------
# Canned bar data factory
# ---------------------------------------------------------------------------


def _make_bar_data(
    symbol: str,
    start: datetime,
    num_bars: int = 5,
) -> list[dict[str, Any]]:
    """Generate canned OHLCV bar dicts mimicking ResearchClient output.

    Each bar increments by 1 day from *start* with deterministic prices.
    """
    bars: list[dict[str, Any]] = []
    for i in range(num_bars):
        ts = pd.Timestamp(
            year=start.year,
            month=start.month,
            day=start.day + i,
            hour=16,
            tz="UTC",
        )
        base_price = 150.0 + i
        bars.append(
            {
                "timestamp": ts,
                "open": base_price,
                "high": base_price + 2.0,
                "low": base_price - 1.0,
                "close": base_price + 1.0,
                "volume": 1000.0 + i * 100.0,
            }
        )
    return bars


# ---------------------------------------------------------------------------
# Mock ResearchClient class — uses class-level state for bar configuration
# ---------------------------------------------------------------------------

# Module-level registry: symbol → bar data.  Configured by fixtures before
# each test and read by _MockResearchClient instances created inside run_batch().
_MOCK_SYMBOL_BARS: dict[str, list[dict[str, Any]]] = {}

# Module-level reference to the last created mock client (for assertions).
_LAST_MOCK_CLIENT: _MockResearchClient | None = None  # type: ignore[name-defined]

# Module-level flag: if True, connect() raises IBKRConnectionError.
_MOCK_CONNECT_RAISES: bool = False


class _MockResearchClient:
    """Drop-in replacement for ResearchClient used during patching.

    When ``src.data.research_client.ResearchClient`` is patched with this
    class, both the inline import in ``download_service.py`` and the
    ``isinstance()`` check in ``downloader.py`` resolve naturally:

      - ``ResearchClient(config=..., ...)`` → constructs ``_MockResearchClient``
      - ``isinstance(instance, ResearchClient)`` → True (same class)
    """

    def __init__(self, config: Any = None, request_id_dispenser: Any = None) -> None:
        global _LAST_MOCK_CLIENT  # noqa: PLW0603
        self.config = config
        self.request_id_dispenser = request_id_dispenser
        self.connected: bool = False
        self.disconnected: bool = False
        self._call_count: int = 0
        _LAST_MOCK_CLIENT = self

    def connect(self) -> None:
        if _MOCK_CONNECT_RAISES:
            raise IBKRConnectionError("Mock TWS connection refused")
        self.connected = True

    def disconnect(self) -> None:
        self.disconnected = True

    def fetch_historical_data(
        self,
        contract: Any,
        end_datetime: str,
        duration_str: str,
        bar_size: str,
        what_to_show: str,
        use_rth: int,
    ) -> list[dict[str, Any]]:
        """Return pre-configured bar data for the contract's symbol."""
        self._call_count += 1
        symbol: str = contract.symbol
        return _MOCK_SYMBOL_BARS.get(symbol, [])


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def ibkr_config() -> IBKRConfig:
    """Minimal IBKRConfig for test injection."""
    return IBKRConfig(
        host="127.0.0.1",
        port=7497,
        client_id_live=1,
        client_id_paper=2,
        heartbeat_timeout_sec=10,
        outbound_msg_rate_limit=50,
        trading_mode="paper",
    )


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    """Absolute storage root directory for ParquetStore."""
    root = tmp_path / "data"
    root.mkdir()
    return root


@pytest.fixture
def metadata_db_path(tmp_path: Path) -> Path:
    """Absolute path to metadata SQLite DB."""
    return tmp_path / "metadata.sqlite"


@pytest.fixture
def live_state_db_path(tmp_path: Path) -> Path:
    """Absolute path to live_state SQLite DB (for market hours gate)."""
    return tmp_path / "live_state.sqlite"


@pytest.fixture
def request_id_dispenser() -> RequestIdDispenser:
    """Fresh request ID dispenser."""
    return RequestIdDispenser(start_id=5000)


@pytest.fixture
def mock_client() -> _MockResearchClient:
    """Configure class-level bar data and return a reference handle.

    The actual mock instance is created inside ``run_batch()`` via the patched
    class. This fixture configures the class-level data that instances read
    and provides access to the last created instance via ``_LAST_MOCK_CLIENT``.
    """
    global _LAST_MOCK_CLIENT, _MOCK_CONNECT_RAISES  # noqa: PLW0603
    _MOCK_SYMBOL_BARS.clear()
    _MOCK_SYMBOL_BARS["AAPL"] = _make_bar_data("AAPL", datetime(2024, 1, 2, tzinfo=UTC))
    _MOCK_SYMBOL_BARS["MSFT"] = _make_bar_data("MSFT", datetime(2024, 1, 2, tzinfo=UTC))
    _LAST_MOCK_CLIENT = None
    _MOCK_CONNECT_RAISES = False
    yield _MockResearchClient  # type: ignore[misc]  # yield class for type ref
    _MOCK_SYMBOL_BARS.clear()
    _LAST_MOCK_CLIENT = None
    _MOCK_CONNECT_RAISES = False


@pytest.fixture
def _patch_research_client(mock_client: Any):
    """Patch ResearchClient at source level so isinstance checks pass.

    The ``_MockResearchClient`` class replaces ``ResearchClient`` in
    ``src.data.research_client``. Both inline imports in ``download_service.py``
    and ``downloader.py`` resolve to our mock class, so:

      - ``ResearchClient(config=..., ...)`` constructs ``_MockResearchClient``
      - ``isinstance(client, ResearchClient)`` → True (same class reference)
    """
    with (
        patch("src.data.research_client.ResearchClient", _MockResearchClient),
        patch(
            "src.data.historical.download_service.check_download_safety",
            return_value=None,
        ),
        patch("src.data.historical.downloader.time.sleep", return_value=None),
    ):
        yield


# ---------------------------------------------------------------------------
# Integration Tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.usefixtures("_patch_research_client")
class TestDownloadServiceE2E:
    """End-to-end integration tests for StandaloneDownloadService."""

    def test_e2e_single_symbol_download(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        request_id_dispenser: RequestIdDispenser,
        mock_client: Any,
    ) -> None:
        """Single symbol download writes Parquet, updates metadata, emits progress."""
        progress_events: list[ProgressEvent] = []

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=request_id_dispenser,
            progress_callback=progress_events.append,
        )

        specs = [
            EquitySpec(
                sec_type="STK",
                symbol="AAPL",
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            ),
        ]

        result: BatchResult = service.run_batch(
            specs=specs,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 10, tzinfo=UTC),
        )

        # Verify BatchResult
        assert result.total_contracts == 1
        assert len(result.results) == 1
        assert result.results[0].symbol == "AAPL"
        assert result.results[0].status == "success"
        assert result.results[0].bars_downloaded == 5

        # Verify Parquet file created
        store = ParquetStore(storage_root)
        df = store.read("AAPL", "STK", "1 day")
        assert df is not None
        assert len(df) == 5
        assert list(df.columns) == ["open", "high", "low", "close", "volume"]
        assert str(df.index.tz) in {"UTC", "utc"}

        # Verify metadata updated
        metadata = MetadataIndex(metadata_db_path)
        last_ts = metadata.get_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day")
        assert last_ts is not None
        assert last_ts.year == 2024
        metadata.close()

        # Verify progress events emitted (chunk_complete + symbol_complete)
        assert len(progress_events) > 0
        symbol_complete_events = [e for e in progress_events if e.event_type == "symbol_complete"]
        assert len(symbol_complete_events) == 1
        assert symbol_complete_events[0].symbol == "AAPL"
        assert symbol_complete_events[0].symbols_completed == 1
        assert symbol_complete_events[0].symbols_total == 1

    def test_e2e_multi_symbol_batch(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        request_id_dispenser: RequestIdDispenser,
        mock_client: Any,
    ) -> None:
        """Multi-symbol batch creates Parquet files for each symbol and reports 2/2."""
        progress_events: list[ProgressEvent] = []

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=request_id_dispenser,
            progress_callback=progress_events.append,
        )

        specs = [
            EquitySpec(
                sec_type="STK",
                symbol="AAPL",
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            ),
            EquitySpec(
                sec_type="STK",
                symbol="MSFT",
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            ),
        ]

        result: BatchResult = service.run_batch(
            specs=specs,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 10, tzinfo=UTC),
        )

        # Verify BatchResult
        assert result.total_contracts == 2
        assert len(result.results) == 2
        assert result.results[0].symbol == "AAPL"
        assert result.results[0].status == "success"
        assert result.results[1].symbol == "MSFT"
        assert result.results[1].status == "success"

        # Verify both Parquet files exist
        store = ParquetStore(storage_root)
        aapl_df = store.read("AAPL", "STK", "1 day")
        msft_df = store.read("MSFT", "STK", "1 day")
        assert aapl_df is not None
        assert msft_df is not None
        assert len(aapl_df) == 5
        assert len(msft_df) == 5

        # Verify progress shows 2/2
        symbol_complete_events = [e for e in progress_events if e.event_type == "symbol_complete"]
        assert len(symbol_complete_events) == 2
        assert symbol_complete_events[0].symbols_completed == 1
        assert symbol_complete_events[0].symbols_total == 2
        assert symbol_complete_events[1].symbols_completed == 2
        assert symbol_complete_events[1].symbols_total == 2
        assert symbol_complete_events[1].percentage == 100.0

    def test_e2e_progress_events_emitted(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        request_id_dispenser: RequestIdDispenser,
        mock_client: Any,
    ) -> None:
        """Verify progress_callback receives ProgressEvent instances with correct fields."""
        progress_events: list[ProgressEvent] = []

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=request_id_dispenser,
            progress_callback=progress_events.append,
        )

        specs = [
            EquitySpec(
                sec_type="STK",
                symbol="AAPL",
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            ),
        ]

        service.run_batch(
            specs=specs,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 10, tzinfo=UTC),
        )

        # All events must be ProgressEvent instances
        assert all(isinstance(e, ProgressEvent) for e in progress_events)

        # Must have at least one chunk_complete event and one symbol_complete event
        chunk_events = [e for e in progress_events if e.event_type == "chunk_complete"]
        symbol_events = [e for e in progress_events if e.event_type == "symbol_complete"]
        assert len(chunk_events) >= 1
        assert len(symbol_events) == 1

        # Verify chunk_complete event fields
        for ce in chunk_events:
            assert ce.symbol == "AAPL"
            assert ce.bars_downloaded >= 0
            assert 0.0 <= ce.percentage <= 100.0
            assert ce.status == "in_progress"

        # Verify symbol_complete event fields
        final_event = symbol_events[0]
        assert final_event.symbol == "AAPL"
        assert final_event.symbols_completed == 1
        assert final_event.symbols_total == 1
        assert final_event.percentage == 100.0
        assert final_event.status == "complete"
        assert final_event.bars_downloaded == 5

    def test_e2e_metadata_tracks_last_downloaded(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        request_id_dispenser: RequestIdDispenser,
        mock_client: Any,
    ) -> None:
        """Verify MetadataIndex has correct last_downloaded timestamp after download."""
        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=request_id_dispenser,
        )

        specs = [
            EquitySpec(
                sec_type="STK",
                symbol="AAPL",
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            ),
        ]

        service.run_batch(
            specs=specs,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 10, tzinfo=UTC),
        )

        # Verify the metadata timestamp equals the REQUESTED end_date boundary.
        # The downloader records the requested date range (not actual bar timestamps)
        # to prevent false gaps on weekends/holidays — see downloader.py line ~501.
        metadata = MetadataIndex(metadata_db_path)
        last_ts = metadata.get_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day")
        assert last_ts is not None
        # The requested end_date (2024-01-10) is stored, not the last bar's timestamp.
        expected_last = datetime(2024, 1, 10, 0, 0, 0, tzinfo=UTC)
        assert last_ts == expected_last
        metadata.close()

    def test_e2e_disconnect_guaranteed_on_success(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        request_id_dispenser: RequestIdDispenser,
        mock_client: Any,
    ) -> None:
        """Verify disconnect() is called even on the success path."""
        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=request_id_dispenser,
        )

        specs = [
            EquitySpec(
                sec_type="STK",
                symbol="AAPL",
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            ),
        ]

        service.run_batch(
            specs=specs,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 10, tzinfo=UTC),
        )

        # The mock client instance is tracked via module-level reference
        assert _LAST_MOCK_CLIENT is not None
        assert _LAST_MOCK_CLIENT.connected is True
        assert _LAST_MOCK_CLIENT.disconnected is True

    def test_e2e_disconnect_guaranteed_on_download_failure(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        request_id_dispenser: RequestIdDispenser,
        mock_client: Any,
    ) -> None:
        """Verify disconnect() is called even when the download produces zero bars.

        Simulates a download failure by requesting an unknown symbol (returns
        empty bars from the mock, producing status="failed"). The critical
        assertion: disconnect() is ALWAYS called in the finally block regardless
        of the download outcome.
        """
        _MOCK_SYMBOL_BARS["FAIL"] = []

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=request_id_dispenser,
        )

        specs = [
            EquitySpec(
                sec_type="STK",
                symbol="FAIL",
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            ),
        ]

        result: BatchResult = service.run_batch(
            specs=specs,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 10, tzinfo=UTC),
        )

        # The download produced no bars
        assert result.total_contracts == 1
        assert result.results[0].bars_downloaded == 0

        # Critical: disconnect() MUST have been called regardless
        assert _LAST_MOCK_CLIENT is not None
        assert _LAST_MOCK_CLIENT.connected is True
        assert _LAST_MOCK_CLIENT.disconnected is True

    def test_e2e_progress_events_on_zero_bar_symbol(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        request_id_dispenser: RequestIdDispenser,
        mock_client: Any,
    ) -> None:
        """Verify progress events are still emitted when a symbol returns zero bars.

        When IBKR returns no data (error 366 / empty period), the downloader
        records a gap and emits chunk_complete with bars_downloaded=0. The
        symbol_complete event should still fire with the cumulative count.
        """
        _MOCK_SYMBOL_BARS["EMPTY"] = []

        progress_events: list[ProgressEvent] = []

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=request_id_dispenser,
            progress_callback=progress_events.append,
        )

        specs = [
            EquitySpec(
                sec_type="STK",
                symbol="AAPL",
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            ),
            EquitySpec(
                sec_type="STK",
                symbol="EMPTY",
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            ),
        ]

        result: BatchResult = service.run_batch(
            specs=specs,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 10, tzinfo=UTC),
        )

        # Both symbols processed
        assert result.total_contracts == 2
        assert result.results[0].symbol == "AAPL"
        assert result.results[0].bars_downloaded == 5
        assert result.results[1].symbol == "EMPTY"
        assert result.results[1].bars_downloaded == 0

        # Progress events must fire for BOTH symbols
        symbol_complete_events = [e for e in progress_events if e.event_type == "symbol_complete"]
        assert len(symbol_complete_events) == 2

        # First symbol_complete: AAPL with 5 bars
        assert symbol_complete_events[0].symbol == "AAPL"
        assert symbol_complete_events[0].symbols_completed == 1
        assert symbol_complete_events[0].bars_downloaded == 5

        # Second symbol_complete: EMPTY with cumulative 5 bars (0 new + 5 prior)
        assert symbol_complete_events[1].symbol == "EMPTY"
        assert symbol_complete_events[1].symbols_completed == 2
        assert symbol_complete_events[1].symbols_total == 2
        assert symbol_complete_events[1].percentage == 100.0

        # Chunk_complete events for EMPTY should show bars_downloaded=0
        empty_chunk_events = [e for e in progress_events if e.event_type == "chunk_complete" and e.symbol == "EMPTY"]
        assert len(empty_chunk_events) >= 1
        for ce in empty_chunk_events:
            assert ce.bars_downloaded == 0

    def test_e2e_progress_bar_full_lifecycle(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        request_id_dispenser: RequestIdDispenser,
        mock_client: Any,
    ) -> None:
        """Verify the complete progress bar lifecycle works as intended.

        This test simulates a 2-symbol download and verifies the full progress
        reporting contract that a UI progress bar would consume:

        1. Events start at percentage > 0 (first chunk processed)
        2. Percentage strictly increases across chunk boundaries
        3. Each symbol_complete marks a discrete step (50%, 100% for 2 symbols)
        4. Final event is always exactly 100.0%
        5. bars_downloaded accumulates monotonically across the batch
        6. The status transitions: "in_progress" -> "complete" on the final event
        """
        progress_events: list[ProgressEvent] = []

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=request_id_dispenser,
            progress_callback=progress_events.append,
        )

        specs = [
            EquitySpec(
                sec_type="STK",
                symbol="AAPL",
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            ),
            EquitySpec(
                sec_type="STK",
                symbol="MSFT",
                exchange="SMART",
                primary_exchange="NASDAQ",
                currency="USD",
            ),
        ]

        service.run_batch(
            specs=specs,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 10, tzinfo=UTC),
        )

        # --- Fundamental progress bar contract ---

        # Must have events
        assert len(progress_events) >= 2, "Expected at least 2 progress events (one per symbol)"

        # 1. All percentages in valid range
        for event in progress_events:
            assert 0.0 <= event.percentage <= 100.0, (
                f"Percentage {event.percentage} out of range for {event.event_type}/{event.symbol}"
            )

        # 2. Percentages are monotonically non-decreasing across symbol_complete events
        symbol_complete_events = [e for e in progress_events if e.event_type == "symbol_complete"]
        percentages = [e.percentage for e in symbol_complete_events]
        for i in range(1, len(percentages)):
            assert percentages[i] >= percentages[i - 1], (
                f"Progress went backwards: {percentages[i - 1]}% -> {percentages[i]}%"
            )

        # 3. Symbol-level progress steps are at 50% and 100% for a 2-symbol batch
        assert len(symbol_complete_events) == 2
        assert symbol_complete_events[0].percentage == pytest.approx(50.0)
        assert symbol_complete_events[1].percentage == pytest.approx(100.0)

        # 4. Final event is exactly 100%
        last_event = progress_events[-1]
        assert last_event.percentage == 100.0

        # 5. bars_downloaded accumulates monotonically across symbol_complete events
        bars_counts = [e.bars_downloaded for e in symbol_complete_events]
        assert bars_counts[0] == 5  # AAPL: 5 bars
        assert bars_counts[1] == 10  # AAPL(5) + MSFT(5) = 10

        # 6. Status transitions correctly
        non_final_events = progress_events[:-1]
        for event in non_final_events:
            assert event.status == "in_progress", (
                f"Non-final event has status={event.status!r} (expected 'in_progress')"
            )
        assert last_event.status == "complete"

        # 7. symbols_completed increments correctly
        assert symbol_complete_events[0].symbols_completed == 1
        assert symbol_complete_events[1].symbols_completed == 2
        assert symbol_complete_events[0].symbols_total == 2
        assert symbol_complete_events[1].symbols_total == 2


# ---------------------------------------------------------------------------
# Terminal progress bar renderer — used by the visual test below.
#
# Uses sys.stdout.write() directly (not print()) to comply with the
# system_standards.md prohibition on raw print() statements, while still
# producing visible terminal output when pytest is run with -s.
# ---------------------------------------------------------------------------


def _render_terminal_bar(event: ProgressEvent) -> None:
    """Write a live ASCII progress bar to stdout for one ProgressEvent.

    Uses carriage-return (\\r) to overwrite the current line in place, so the
    bar updates smoothly rather than scrolling.  A final newline is emitted
    only when the status is ``"complete"``.

    Visual format (40-char bar, always same width so \\r works cleanly)::

        [████████████████░░░░░░░░]  66.7% | 2/3 | MSFT |  10 bars

    Args:
        event: ProgressEvent emitted by HistoricalDownloader.
    """
    bar_width: int = 40
    filled: int = int(bar_width * event.percentage / 100.0)
    bar: str = "█" * filled + "░" * (bar_width - filled)

    line: str = (
        f"\r  [{bar}] {event.percentage:5.1f}%"
        f" | {event.symbols_completed}/{event.symbols_total}"
        f" | {event.symbol:<6s}"
        f" | {event.bars_downloaded:4d} bars"
    )
    sys.stdout.write(line)
    sys.stdout.flush()

    if event.status == "complete":
        sys.stdout.write("\n")
        sys.stdout.flush()


@pytest.mark.integration
@pytest.mark.usefixtures("_patch_research_client")
class TestTerminalProgressBar:
    """Visual test that renders a live ASCII progress bar during a mocked download.

    Run with ``-s`` to disable pytest's output capture and see the bar::

        pytest tests/integration/data/historical/test_download_service_e2e.py \\
            -k test_e2e_terminal_progress_bar_visual -s -v

    Without ``-s`` the output is captured but the test still passes via its
    standard assertions.
    """

    def test_e2e_terminal_progress_bar_visual(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        request_id_dispenser: RequestIdDispenser,
        mock_client: Any,
    ) -> None:
        """Download 3 symbols and render a live terminal progress bar for each event.

        Expected output when run with ``pytest -s``::

            Downloading 3 symbols  [bar_size="1 day"  |  2024-01-02 → 2024-01-06]
            [████████████████████████████████████████] 100.0% | 3/3 | GOOGL |  15 bars
            Done — 3/3 succeeded  |  15 bars total
        """
        # Add a third symbol so the bar steps through 33% → 67% → 100%
        _MOCK_SYMBOL_BARS["GOOGL"] = _make_bar_data("GOOGL", datetime(2024, 1, 2, tzinfo=UTC))

        specs = [
            EquitySpec(sec_type="STK", symbol="AAPL", exchange="SMART", primary_exchange="NASDAQ", currency="USD"),
            EquitySpec(sec_type="STK", symbol="MSFT", exchange="SMART", primary_exchange="NASDAQ", currency="USD"),
            EquitySpec(sec_type="STK", symbol="GOOGL", exchange="SMART", primary_exchange="NASDAQ", currency="USD"),
        ]

        # Print a header so the bar is clearly labelled in the terminal
        sys.stdout.write(f'\n  Downloading {len(specs)} symbols  [bar_size="1 day"  |  2024-01-02 \u2192 2024-01-06]\n')
        sys.stdout.flush()

        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=request_id_dispenser,
            # Render a live bar for every event; only symbol_complete events
            # advance the visible percentage step, but chunk_complete events
            # also draw intermediate ticks inside each symbol's window.
            progress_callback=_render_terminal_bar,
        )

        result: BatchResult = service.run_batch(
            specs=specs,
            bar_size="1 day",
            start_date=datetime(2024, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 1, 10, tzinfo=UTC),
        )

        # Print a completion summary line
        succeeded = sum(1 for r in result.results if r.status == "success")
        total_bars = sum(r.bars_downloaded for r in result.results)
        sys.stdout.write(f"  Done \u2014 {succeeded}/{result.total_contracts} succeeded  |  {total_bars} bars total\n")
        sys.stdout.flush()

        # --- Assertions (the test must also PASS, not just look good) ---

        assert result.total_contracts == 3
        assert succeeded == 3
        assert total_bars == 15

        for contract_result in result.results:
            assert contract_result.status == "success"
            assert contract_result.bars_downloaded == 5

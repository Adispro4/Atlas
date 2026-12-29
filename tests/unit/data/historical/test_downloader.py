"""Unit tests for src/data/historical/downloader.py — Task 6.1.

Feature: historical-data-downloader

Coverage targets per tasks.md §6.2:
- _build_contract() for STK, OPT, FUT
- _generate_chunks() duration limits and full coverage
- Error 162 / 321 (IBKRError transient after exhaustion) — gap + continue
- Error 354 (IBKRError fatal) — subscription_missing + abort contract
- Error 366 (empty list from client) — gap + continue
- Unclassified IBKRError — gap + continue
- IBKRConnectionError — abort contract, continue batch
- Resumability — MetadataIndex last_downloaded advances start
- Empty batch — returns immediately, zero downloads
- Pacing — time.sleep called with 11s between chunks
- Bar merge — dedup keeping last, sorted ascending
- Constructor TypeError on None / wrong-type dependencies

All tests use a mock ResearchClient — no live TWS connection required.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.core.const import MAX_DURATION_MAP
from src.core.errors import IBKRConnectionError, IBKRError
from src.data.historical.downloader import (
    _PACING_SLEEP_SECONDS,
    HistoricalDownloader,
)
from src.data.historical.metadata import MetadataIndex
from src.data.historical.models import (
    BatchResult,
    EquitySpec,
    FutureSpec,
    OptionSpec,
)
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from pathlib import Path


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_client() -> MagicMock:
    """Return a MagicMock standing in for ResearchClient.

    We patch the isinstance check inside HistoricalDownloader.__init__ so
    tests do not need a real ibapi connection.
    """
    from src.data.research_client import ResearchClient

    return MagicMock(spec=ResearchClient)


@pytest.fixture
def tmp_store(tmp_path: Path) -> ParquetStore:
    """Return a ParquetStore rooted in a temp directory."""
    return ParquetStore(storage_root=tmp_path)


@pytest.fixture
def tmp_metadata(tmp_path: Path) -> MetadataIndex:
    """Return a MetadataIndex backed by a temp SQLite file."""
    return MetadataIndex(db_path=tmp_path / "metadata.sqlite")


@pytest.fixture
def downloader(
    mock_client: MagicMock,
    tmp_store: ParquetStore,
    tmp_metadata: MetadataIndex,
) -> HistoricalDownloader:
    """Return a fully constructed HistoricalDownloader with mocked client."""
    return HistoricalDownloader(
        client=mock_client,
        store=tmp_store,
        metadata=tmp_metadata,
    )


@pytest.fixture
def equity_spec() -> EquitySpec:
    return EquitySpec(
        symbol="AAPL",
        exchange="SMART",
        primary_exchange="NASDAQ",
        currency="USD",
    )


@pytest.fixture
def option_spec() -> OptionSpec:
    return OptionSpec(
        symbol="AAPL",
        exchange="SMART",
        currency="USD",
        strike=150.0,
        right="C",
        last_trade_date="202512",
        multiplier="100",
        allow_expired=True,
    )


@pytest.fixture
def future_spec() -> FutureSpec:
    return FutureSpec(
        symbol="ES",
        exchange="CME",
        currency="USD",
        last_trade_date="202512",
        multiplier="50",
        allow_expired=True,
    )


def _make_bars(count: int, base_ts: datetime | None = None) -> list[dict[str, Any]]:
    """Generate *count* canonical bar dicts with sequential UTC timestamps."""
    if base_ts is None:
        base_ts = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    bars = []
    for i in range(count):
        ts = base_ts + timedelta(minutes=i * 5)
        bars.append(
            {
                "timestamp": ts,
                "open": 100.0 + i,
                "high": 101.0 + i,
                "low": 99.0 + i,
                "close": 100.5 + i,
                "volume": float(1000 + i),
            }
        )
    return bars


# ---------------------------------------------------------------------------
# Constructor validation
# ---------------------------------------------------------------------------


class TestConstructorValidation:
    """HistoricalDownloader.__init__ must reject bad dependency types eagerly."""

    def test_none_client_raises_type_error(self, tmp_store: ParquetStore, tmp_metadata: MetadataIndex) -> None:
        with pytest.raises(TypeError, match="client must not be None"):
            HistoricalDownloader(client=None, store=tmp_store, metadata=tmp_metadata)  # type: ignore[arg-type]

    def test_none_store_raises_type_error(self, mock_client: MagicMock, tmp_metadata: MetadataIndex) -> None:
        with pytest.raises(TypeError, match="store must not be None"):
            HistoricalDownloader(client=mock_client, store=None, metadata=tmp_metadata)  # type: ignore[arg-type]

    def test_none_metadata_raises_type_error(self, mock_client: MagicMock, tmp_store: ParquetStore) -> None:
        with pytest.raises(TypeError, match="metadata must not be None"):
            HistoricalDownloader(client=mock_client, store=tmp_store, metadata=None)  # type: ignore[arg-type]

    def test_wrong_type_client_raises_type_error(self, tmp_store: ParquetStore, tmp_metadata: MetadataIndex) -> None:
        with pytest.raises(TypeError, match="client must be a ResearchClient"):
            HistoricalDownloader(client="not-a-client", store=tmp_store, metadata=tmp_metadata)  # type: ignore[arg-type]

    def test_wrong_type_store_raises_type_error(self, mock_client: MagicMock, tmp_metadata: MetadataIndex) -> None:
        with pytest.raises(TypeError, match="store must be a ParquetStore"):
            HistoricalDownloader(client=mock_client, store="not-a-store", metadata=tmp_metadata)  # type: ignore[arg-type]

    def test_wrong_type_metadata_raises_type_error(self, mock_client: MagicMock, tmp_store: ParquetStore) -> None:
        with pytest.raises(TypeError, match="metadata must be a MetadataIndex"):
            HistoricalDownloader(client=mock_client, store=tmp_store, metadata=42)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# _build_contract
# ---------------------------------------------------------------------------


class TestBuildContract:
    """_build_contract maps every Pydantic field to the correct ibapi attribute."""

    def test_stk_fields_mapped_correctly(self, downloader: HistoricalDownloader, equity_spec: EquitySpec) -> None:
        c = downloader._build_contract(equity_spec)
        assert c.secType == "STK"
        assert c.symbol == "AAPL"
        assert c.exchange == "SMART"
        assert c.primaryExchange == "NASDAQ"
        assert c.currency == "USD"

    def test_opt_fields_mapped_correctly(self, downloader: HistoricalDownloader, option_spec: OptionSpec) -> None:
        c = downloader._build_contract(option_spec)
        assert c.secType == "OPT"
        assert c.symbol == "AAPL"
        assert c.exchange == "SMART"
        assert c.currency == "USD"
        assert c.strike == 150.0
        assert c.right == "C"
        assert c.lastTradeDateOrContractMonth == "202512"
        assert c.multiplier == "100"

    def test_fut_fields_mapped_correctly(self, downloader: HistoricalDownloader, future_spec: FutureSpec) -> None:
        c = downloader._build_contract(future_spec)
        assert c.secType == "FUT"
        assert c.symbol == "ES"
        assert c.exchange == "CME"
        assert c.currency == "USD"
        assert c.lastTradeDateOrContractMonth == "202512"
        assert c.multiplier == "50"

    def test_unsupported_type_raises_type_error(self, downloader: HistoricalDownloader) -> None:
        """An object that passes isinstance checks for none of the three types."""

        class _FakeSpec:
            symbol = "X"
            sec_type = "UNKNOWN"
            exchange = "E"
            currency = "USD"

        with pytest.raises(TypeError, match="Unsupported ContractSpec type"):
            downloader._build_contract(_FakeSpec())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# _generate_chunks
# ---------------------------------------------------------------------------


class TestGenerateChunks:
    """_generate_chunks must respect MAX_DURATION_MAP and cover the full range."""

    @pytest.mark.parametrize("bar_size", list(MAX_DURATION_MAP.keys()))
    def test_no_chunk_exceeds_max_duration(self, downloader: HistoricalDownloader, bar_size: str) -> None:
        end = datetime(2024, 3, 15, 16, 0, tzinfo=UTC)
        start = end - MAX_DURATION_MAP[bar_size] * 3  # 3x the max window
        chunks = downloader._generate_chunks(start, end, bar_size)

        max_delta = MAX_DURATION_MAP[bar_size]
        for chunk in chunks:
            actual_span = chunk.chunk_end - chunk.chunk_start
            assert actual_span <= max_delta, f"bar_size={bar_size!r}: chunk span {actual_span} exceeds max {max_delta}"

    def test_chunks_cover_full_range_single_window(self, downloader: HistoricalDownloader) -> None:
        """Range exactly fitting one window → exactly one chunk."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, 16, 0, tzinfo=UTC)
        start = end - timedelta(days=20)  # 20 days < 30-day max → single chunk
        chunks = downloader._generate_chunks(start, end, bar_size)
        assert len(chunks) == 1
        assert chunks[0].chunk_start <= start
        assert chunks[0].chunk_end == end

    def test_chunks_cover_full_range_multiple_windows(self, downloader: HistoricalDownloader) -> None:
        """Range requiring multiple windows: union of spans == full range."""
        bar_size = "5 mins"  # max = 1 week
        end = datetime(2024, 3, 15, 16, 0, tzinfo=UTC)
        # 3 full weeks + a partial → should produce ≥ 4 chunks
        start = end - timedelta(weeks=3, days=3)
        chunks = downloader._generate_chunks(start, end, bar_size)

        assert len(chunks) >= 4

        # Verify the union covers [start, end] with no gaps.
        # Chunks are returned in chronological ascending order.
        covered_start = chunks[0].chunk_start
        covered_end = chunks[-1].chunk_end

        assert covered_start <= start, "First chunk does not reach start"
        assert covered_end == end, "Last chunk does not reach end"

        # Adjacent chunks must be contiguous (no overlap, no gap).
        for i in range(1, len(chunks)):
            assert chunks[i].chunk_start == chunks[i - 1].chunk_end, (
                f"Gap between chunk {i - 1} and {i}: {chunks[i - 1].chunk_end} → {chunks[i].chunk_start}"
            )

    def test_chunks_returned_in_ascending_order(self, downloader: HistoricalDownloader) -> None:
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=400)
        chunks = downloader._generate_chunks(start, end, bar_size)
        for i in range(1, len(chunks)):
            assert chunks[i].chunk_start >= chunks[i - 1].chunk_start

    def test_invalid_bar_size_raises_value_error(self, downloader: HistoricalDownloader) -> None:
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=1)
        with pytest.raises(ValueError, match="not a valid IBKR barSizeSetting"):
            downloader._generate_chunks(start, end, "99 years")

    def test_single_chunk_duration_str_is_valid_ibkr_format(self, downloader: HistoricalDownloader) -> None:
        """The duration_str on each chunk must be a valid IBKR durationStr format."""
        import re

        # Valid format: "<integer> <unit>" where unit is S, D, W, M, or Y
        valid_pattern = re.compile(r"^\d+ [SDWMY]$")

        bar_size = "1 hour"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=10)
        chunks = downloader._generate_chunks(start, end, bar_size)
        for chunk in chunks:
            assert valid_pattern.match(chunk.duration_str), (
                f"duration_str {chunk.duration_str!r} does not match valid IBKR format '<int> <S|D|W|M|Y>'"
            )


class TestTightDurationStr:
    """_tight_duration_str() — boundary transition correctness.

    Validates the internal arithmetic of the helper that computes the
    tightest valid IBKR durationStr for a given time span.  Focus is on
    the four boundary transitions: sub-day→days, 6→7 days (days→weeks),
    28→29 days (weeks→months), and max-window fall-through.
    """

    def test_sub_day_span_uses_seconds_format(self) -> None:
        """Spans < 1 day must produce '<N> S' format with buffer."""
        span = timedelta(hours=3)
        result = HistoricalDownloader._tight_duration_str(span, "5 mins")
        assert result.endswith(" S"), f"Expected seconds format, got {result!r}"
        seconds_val = int(result.split()[0])
        # Must cover the span (3h = 10800s) plus the 60s buffer
        assert seconds_val >= 10800 + 60

    def test_exactly_6_days_uses_days_format(self) -> None:
        """6-day span must produce days format (not weeks)."""
        span = timedelta(days=6)
        result = HistoricalDownloader._tight_duration_str(span, "1 hour")
        assert result.endswith(" D"), f"6-day span should use days format, got {result!r}"
        # Days value must be 7 (6+1 safety margin)
        assert result == "7 D"

    def test_exactly_7_days_uses_weeks_format(self) -> None:
        """7-day span crosses the days→weeks threshold."""
        span = timedelta(days=7)
        result = HistoricalDownloader._tight_duration_str(span, "1 hour")
        assert result.endswith(" W"), f"7-day span should use weeks format, got {result!r}"

    def test_boundary_transition_6_to_7_days(self) -> None:
        """Verify the 6/7 day boundary: 6 days → D format, 7 days → W format."""
        result_6 = HistoricalDownloader._tight_duration_str(timedelta(days=6), "1 hour")
        result_7 = HistoricalDownloader._tight_duration_str(timedelta(days=7), "1 hour")
        assert "D" in result_6, f"6-day span must use D format, got {result_6!r}"
        assert "W" in result_7, f"7-day span must use W format, got {result_7!r}"

    def test_exactly_28_days_uses_weeks_format(self) -> None:
        """28-day span stays in weeks (28 <= 28)."""
        span = timedelta(days=28)
        result = HistoricalDownloader._tight_duration_str(span, "1 hour")
        assert result.endswith(" W"), f"28-day span should use weeks format, got {result!r}"
        weeks_val = int(result.split()[0])
        assert weeks_val == 4  # ceil(28/7) = 4

    def test_exactly_29_days_uses_months_format(self) -> None:
        """29-day span crosses the weeks→months threshold."""
        span = timedelta(days=29)
        result = HistoricalDownloader._tight_duration_str(span, "1 day")
        assert result.endswith(" M"), f"29-day span should use months format, got {result!r}"

    def test_boundary_transition_28_to_29_days(self) -> None:
        """Verify the 28/29 day boundary: 28 days → W format, 29 days → M format."""
        result_28 = HistoricalDownloader._tight_duration_str(timedelta(days=28), "1 day")
        result_29 = HistoricalDownloader._tight_duration_str(timedelta(days=29), "1 day")
        assert "W" in result_28, f"28-day span must use W format, got {result_28!r}"
        assert "M" in result_29, f"29-day span must use M format, got {result_29!r}"

    def test_large_span_equal_to_max_uses_max_map(self) -> None:
        """Span >= MAX_DURATION_MAP falls back to DURATION_STR_MAP maximum."""
        from src.core.const import DURATION_STR_MAP

        bar_size = "1 day"
        span = MAX_DURATION_MAP[bar_size]  # exactly 365 days
        result = HistoricalDownloader._tight_duration_str(span, bar_size)
        assert result == DURATION_STR_MAP[bar_size], (
            f"Span equal to max should return DURATION_STR_MAP value, got {result!r}"
        )

    def test_all_valid_bar_sizes_return_valid_format(self) -> None:
        """Every bar size must produce a valid IBKR durationStr for a 1-day span."""
        import re

        valid_pattern = re.compile(r"^\d+ [SDWMY]$")
        span = timedelta(days=1)
        for bar_size in MAX_DURATION_MAP:
            result = HistoricalDownloader._tight_duration_str(span, bar_size)
            assert valid_pattern.match(result), f"bar_size={bar_size!r}: got invalid format {result!r}"


# ---------------------------------------------------------------------------
# Pacing
# ---------------------------------------------------------------------------


class TestPacing:
    """_pace() must call time.sleep with exactly 11 seconds."""

    def test_pace_sleeps_correct_duration(self, downloader: HistoricalDownloader) -> None:
        with patch("src.data.historical.downloader.time.sleep") as mock_sleep:
            downloader._pace()
        mock_sleep.assert_called_once_with(_PACING_SLEEP_SECONDS)

    def test_pacing_called_between_chunks_not_after_last(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
    ) -> None:
        """For N chunks, time.sleep must be called exactly N-1 times."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        # 3x max window -> 3 chunks -> 2 pacing sleeps
        start = end - MAX_DURATION_MAP[bar_size] * 3

        bars_per_chunk = _make_bars(5)
        mock_client.fetch_historical_data.return_value = bars_per_chunk

        with patch("src.data.historical.downloader.time.sleep") as mock_sleep:
            result = downloader.download(equity_spec, bar_size, start, end)

        n_chunks = len(downloader._generate_chunks(start, end, bar_size))
        assert mock_sleep.call_count == n_chunks - 1
        assert result.status in ("success", "partial")


# ---------------------------------------------------------------------------
# Bar merge
# ---------------------------------------------------------------------------


class TestBarMerge:
    """_build_dataframe deduplicates and sorts correctly."""

    def test_merge_deduplicates_keeping_last_occurrence(self) -> None:
        """Duplicate timestamps: bar from the *later* list wins (keep='last')."""
        ts1 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
        ts2 = datetime(2024, 1, 2, 14, 35, tzinfo=UTC)

        # First chunk provides ts1 and ts2 with close=10.
        bars_early = [
            {"timestamp": ts1, "open": 1.0, "high": 2.0, "low": 0.5, "close": 10.0, "volume": 100.0},
            {"timestamp": ts2, "open": 1.0, "high": 2.0, "low": 0.5, "close": 10.0, "volume": 100.0},
        ]
        # Second (later) chunk provides ts2 with close=99 — should win.
        bars_late = [
            {"timestamp": ts2, "open": 9.0, "high": 9.5, "low": 8.5, "close": 99.0, "volume": 200.0},
        ]

        all_bars = bars_early + bars_late
        df = HistoricalDownloader._build_dataframe(all_bars)

        assert len(df) == 2  # ts1 + ts2, no duplicate
        assert df.loc[ts2, "close"] == pytest.approx(99.0)

    def test_merge_result_is_sorted_ascending(self) -> None:
        ts_a = datetime(2024, 1, 2, 15, 0, tzinfo=UTC)
        ts_b = datetime(2024, 1, 2, 14, 0, tzinfo=UTC)  # earlier, added second

        bars = [
            {"timestamp": ts_a, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10.0},
            {"timestamp": ts_b, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10.0},
        ]
        df = HistoricalDownloader._build_dataframe(bars)

        assert list(df.index) == sorted(df.index), "Index is not sorted ascending"

    def test_merge_index_is_utc_datetimeindex(self) -> None:
        bars = _make_bars(3)
        df = HistoricalDownloader._build_dataframe(bars)

        assert isinstance(df.index, pd.DatetimeIndex)
        assert str(df.index.tz) in {"UTC", "utc"}

    def test_merge_columns_are_float64(self) -> None:
        bars = _make_bars(3)
        df = HistoricalDownloader._build_dataframe(bars)

        for col in ("open", "high", "low", "close", "volume"):
            assert df[col].dtype == "float64", f"Column {col!r} dtype mismatch"


# ---------------------------------------------------------------------------
# Error handling in _execute_chunk / download
# ---------------------------------------------------------------------------


class TestErrorHandling:
    """Error-routing per the design error matrix."""

    def test_error_366_records_gap_and_continues(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """Empty list (error 366) → gap recorded, next chunk processed."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        # 2 chunks: first returns [], second returns real bars.
        start = end - MAX_DURATION_MAP[bar_size] * 2
        real_bars = _make_bars(5, base_ts=end - timedelta(days=10))

        mock_client.fetch_historical_data.side_effect = [[], real_bars]

        result = downloader.download(equity_spec, bar_size, start, end)

        # Real bars from the second chunk were written.
        assert result.bars_downloaded == 5
        assert result.status in ("success", "partial")

        # A gap was recorded for the first (empty) chunk.
        cursor = tmp_metadata._conn.execute("SELECT reason FROM download_gaps")
        rows = cursor.fetchall()
        assert any(row["reason"] == "no_data" for row in rows)

    def test_error_354_marks_subscription_missing_and_returns_skipped(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """Error 354 → contract marked subscription_missing, status=skipped."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        mock_client.fetch_historical_data.side_effect = IBKRError(
            error_code=354, severity="fatal", message="Not subscribed"
        )

        result = downloader.download(equity_spec, bar_size, start, end)

        assert result.status == "skipped"
        assert result.bars_downloaded == 0
        assert "354" in (result.error_message or "")

        # MetadataIndex must record contract as inactive.
        assert tmp_metadata.get_active_status("AAPL", "STK") is False

    def test_ibkr_error_other_records_server_error_gap_and_continues(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """IBKRError with any other code → server_error gap, continue to next chunk."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - MAX_DURATION_MAP[bar_size] * 2

        real_bars = _make_bars(5, base_ts=end - timedelta(days=10))
        mock_client.fetch_historical_data.side_effect = [
            IBKRError(error_code=321, severity="transient", message="Server error"),
            real_bars,
        ]

        result = downloader.download(equity_spec, bar_size, start, end)

        assert result.bars_downloaded == 5

        cursor = tmp_metadata._conn.execute("SELECT reason FROM download_gaps")
        rows = cursor.fetchall()
        assert any(row["reason"] == "server_error" for row in rows)

    def test_network_error_aborts_contract_returns_failed(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """IBKRConnectionError → abort contract, status=failed."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        mock_client.fetch_historical_data.side_effect = IBKRConnectionError("Socket disconnected")

        result = downloader.download(equity_spec, bar_size, start, end)

        assert result.status == "failed"
        assert result.bars_downloaded == 0

        cursor = tmp_metadata._conn.execute("SELECT reason FROM download_gaps")
        rows = cursor.fetchall()
        assert any(row["reason"] == "network_error" for row in rows)

    def test_network_error_does_not_abort_batch(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
    ) -> None:
        """A network error on contract 1 must not prevent contract 2 from running."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        spec_b = EquitySpec(symbol="MSFT", exchange="SMART", primary_exchange="NASDAQ", currency="USD")
        real_bars = _make_bars(3)

        # First call (AAPL) → network error; second call (MSFT) → bars.
        mock_client.fetch_historical_data.side_effect = [
            IBKRConnectionError("Socket disconnected"),
            real_bars,
        ]

        specs = [
            (equity_spec, bar_size, start, end),
            (spec_b, bar_size, start, end),
        ]
        batch = downloader.download_batch(specs)

        assert batch.total_contracts == 2
        assert batch.results[0].status == "failed"
        assert batch.results[1].status in ("success", "partial")
        assert batch.results[1].bars_downloaded == 3


# ---------------------------------------------------------------------------
# Resumability
# ---------------------------------------------------------------------------


class TestResumability:
    """_resume_start advances start_date past last_downloaded."""

    def test_start_advances_past_last_downloaded(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """If MetadataIndex has a last_downloaded later than requested start,
        only chunks after that timestamp are requested."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        original_start = end - timedelta(days=90)  # Would be 3 chunks without resumability

        # Simulate a prior download that covered up to 15 days ago.
        prior_last = end - timedelta(days=15)
        tmp_metadata.update_last_downloaded(
            symbol="AAPL",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            bar_size=bar_size,
            timestamp=prior_last,
        )

        real_bars = _make_bars(10, base_ts=prior_last + timedelta(days=1))
        mock_client.fetch_historical_data.return_value = real_bars

        with patch("src.data.historical.downloader.time.sleep"):
            result = downloader.download(equity_spec, bar_size, original_start, end)

        # Without resumability: 90 days / 30 days max = 3 chunks.
        # With resumability: residual ~15 days < 30 days max = only 1 chunk.
        assert mock_client.fetch_historical_data.call_count == 1
        assert result.bars_downloaded > 0

    def test_already_up_to_date_skips_all_fetches(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """If last_downloaded >= end_date, no fetch calls are made."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        # Record last downloaded *at* end — nothing left to fetch.
        tmp_metadata.update_last_downloaded(
            symbol="AAPL",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            bar_size=bar_size,
            timestamp=end,
        )

        result = downloader.download(equity_spec, bar_size, start, end)

        mock_client.fetch_historical_data.assert_not_called()
        assert result.status == "success"
        assert result.bars_downloaded == 0


# ---------------------------------------------------------------------------
# Empty batch
# ---------------------------------------------------------------------------


class TestEmptyBatch:
    def test_empty_spec_list_returns_immediately(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
    ) -> None:
        """Empty list must return BatchResult(total=0, results=[]) with no fetches."""
        result = downloader.download_batch([])

        mock_client.fetch_historical_data.assert_not_called()
        assert isinstance(result, BatchResult)
        assert result.total_contracts == 0
        assert result.results == []


# ---------------------------------------------------------------------------
# Batch result count
# ---------------------------------------------------------------------------


class TestBatchResultCount:
    def test_batch_result_has_one_entry_per_spec(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
    ) -> None:
        """download_batch must always return len(specs) ContractResult entries."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        specs_b = [
            EquitySpec(symbol=f"SYM{i}", exchange="SMART", primary_exchange="NYSE", currency="USD") for i in range(5)
        ]
        real_bars = _make_bars(3)
        mock_client.fetch_historical_data.return_value = real_bars

        batch_specs = [(s, bar_size, start, end) for s in specs_b]
        result = downloader.download_batch(batch_specs)

        assert result.total_contracts == 5
        assert len(result.results) == 5

    def test_batch_result_count_preserved_despite_errors(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
    ) -> None:
        """Errors on K contracts must not reduce the result count below N."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        specs = [
            EquitySpec(symbol=f"E{i}", exchange="SMART", primary_exchange="NYSE", currency="USD") for i in range(4)
        ]
        # Alternate: network error / real bars / network error / real bars
        real_bars = _make_bars(3)
        network_err = IBKRConnectionError("Connection lost")
        mock_client.fetch_historical_data.side_effect = [
            network_err,
            real_bars,
            network_err,
            real_bars,
        ]

        batch_specs = [(s, bar_size, start, end) for s in specs]
        result = downloader.download_batch(batch_specs)

        assert result.total_contracts == 4
        assert len(result.results) == 4


# ---------------------------------------------------------------------------
# Successful end-to-end download
# ---------------------------------------------------------------------------


class TestSuccessfulDownload:
    """Sunny-path: all chunks succeed → Parquet written, metadata updated."""

    def test_download_writes_parquet_and_updates_metadata(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
        tmp_store: ParquetStore,
        tmp_metadata: MetadataIndex,
    ) -> None:
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        real_bars = _make_bars(10, base_ts=start)
        mock_client.fetch_historical_data.return_value = real_bars

        result = downloader.download(equity_spec, bar_size, start, end)

        assert result.status == "success"
        assert result.bars_downloaded == 10

        # Parquet file was written.
        df = tmp_store.read("AAPL", "STK", bar_size)
        assert df is not None
        assert len(df) == 10

        # MetadataIndex was updated.
        last_ts = tmp_metadata.get_last_downloaded(
            symbol="AAPL",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            bar_size=bar_size,
        )
        assert last_ts is not None

    def test_download_deduplicates_overlapping_bars_across_chunks(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
        tmp_store: ParquetStore,
    ) -> None:
        """If two chunks return the same timestamp, the result must deduplicate."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - MAX_DURATION_MAP[bar_size] * 2  # forces 2 chunks

        overlap_ts = datetime(2024, 2, 14, tzinfo=UTC)

        bars_chunk1 = _make_bars(5, base_ts=datetime(2024, 1, 10, tzinfo=UTC))
        bars_chunk2 = [
            # Duplicate of last bar in chunk1 — close value differs (newer wins).
            {"timestamp": overlap_ts, "open": 50.0, "high": 55.0, "low": 49.0, "close": 999.0, "volume": 500.0},
        ]
        bars_chunk1.append(
            {"timestamp": overlap_ts, "open": 50.0, "high": 55.0, "low": 49.0, "close": 111.0, "volume": 500.0}
        )

        mock_client.fetch_historical_data.side_effect = [bars_chunk1, bars_chunk2]

        downloader.download(equity_spec, bar_size, start, end)

        df = tmp_store.read("AAPL", "STK", bar_size)
        assert df is not None

        # No duplicate timestamps.
        assert df.index.is_unique

        # Newer chunk (bars_chunk2) value wins for overlap_ts.
        assert df.loc[overlap_ts, "close"] == pytest.approx(999.0)

    def test_partial_status_when_some_chunks_fail(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
    ) -> None:
        """If some chunks fail but at least one succeeds → status=partial."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - MAX_DURATION_MAP[bar_size] * 2  # 2 chunks

        real_bars = _make_bars(5, base_ts=end - timedelta(days=10))
        mock_client.fetch_historical_data.side_effect = [
            IBKRError(error_code=321, severity="transient", message="Server error"),
            real_bars,
        ]

        result = downloader.download(equity_spec, bar_size, start, end)

        assert result.status == "partial"
        assert result.bars_downloaded == 5


# ---------------------------------------------------------------------------
# Property-Based Tests
# Feature: historical-data-downloader
# ---------------------------------------------------------------------------
# Property 4: Chunk generation respects duration limits
# Property 5: Chunks cover full requested date range
# Property 6: Bar merge produces sorted, deduplicated output
# Property 11: Batch resilience — errors never abort processing
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Shared strategies
# ---------------------------------------------------------------------------

# Use a fixed sorted list so parametric indexing is stable.
_VALID_BAR_SIZES_LIST: list[str] = sorted(MAX_DURATION_MAP.keys())

_st_bar_size = st.sampled_from(_VALID_BAR_SIZES_LIST)

# Base epoch for all property-test datetime arithmetic — far from DST edges.
_BASE_EPOCH = datetime(2020, 6, 1, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Property 4: Chunk generation respects duration limits
# ---------------------------------------------------------------------------


class TestProperty4ChunkDurationLimits:
    """Feature: historical-data-downloader, Property 4: Chunk generation respects duration limits.

    For any (start_date, end_date, bar_size) triple where start < end,
    every _ChunkSpec produced by _generate_chunks() SHALL have
    (chunk_end - chunk_start) <= MAX_DURATION_MAP[bar_size].
    """

    @given(bar_size=_st_bar_size)
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property4_no_chunk_exceeds_max_duration(
        self,
        bar_size: str,
        mock_client: MagicMock,
        tmp_store: ParquetStore,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """Property 4 — universal: all chunks respect their bar-size ceiling."""
        downloader = HistoricalDownloader(client=mock_client, store=tmp_store, metadata=tmp_metadata)
        max_delta = MAX_DURATION_MAP[bar_size]
        # Generate a range that spans exactly 3x the max window.
        end = _BASE_EPOCH + max_delta * 3
        start = _BASE_EPOCH

        chunks = downloader._generate_chunks(start, end, bar_size)

        assert len(chunks) >= 1, "Must produce at least one chunk"
        for chunk in chunks:
            actual_span = chunk.chunk_end - chunk.chunk_start
            assert actual_span <= max_delta, (
                f"bar_size={bar_size!r}: chunk span {actual_span} exceeds ceiling {max_delta}. "
                f"Chunk: end={chunk.chunk_end}, start={chunk.chunk_start}"
            )

    @given(
        bar_size=_st_bar_size,
        delta_seconds=st.integers(min_value=1, max_value=365 * 24 * 3600),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property4_random_ranges_all_chunks_within_limit(
        self,
        bar_size: str,
        delta_seconds: int,
        mock_client: MagicMock,
        tmp_store: ParquetStore,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """Property 4 — random ranges: ceiling always respected."""
        downloader = HistoricalDownloader(client=mock_client, store=tmp_store, metadata=tmp_metadata)
        max_delta = MAX_DURATION_MAP[bar_size]
        start = _BASE_EPOCH
        end = start + timedelta(seconds=delta_seconds)

        chunks = downloader._generate_chunks(start, end, bar_size)

        for chunk in chunks:
            actual_span = chunk.chunk_end - chunk.chunk_start
            assert actual_span <= max_delta, (
                f"Ceiling violated for bar_size={bar_size!r}: span={actual_span}, max={max_delta}"
            )


# ---------------------------------------------------------------------------
# Property 5: Chunks cover full requested date range
# ---------------------------------------------------------------------------


class TestProperty5ChunkCoverageCompleteness:
    """Feature: historical-data-downloader, Property 5: Chunks cover full requested date range.

    The union of all chunk time ranges SHALL cover [start_date, end_date]
    with no uncovered gaps between adjacent chunks.
    """

    @given(bar_size=_st_bar_size)
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property5_union_covers_full_range(
        self,
        bar_size: str,
        mock_client: MagicMock,
        tmp_store: ParquetStore,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """Property 5 — coverage: chunk union == [start, end]."""
        downloader = HistoricalDownloader(client=mock_client, store=tmp_store, metadata=tmp_metadata)
        max_delta = MAX_DURATION_MAP[bar_size]
        end = _BASE_EPOCH + max_delta * 3
        start = _BASE_EPOCH

        chunks = downloader._generate_chunks(start, end, bar_size)

        assert len(chunks) >= 1

        # Chunks are returned in ascending chronological order.
        # Verify first chunk reaches back to (at least) start.
        assert chunks[0].chunk_start <= start, f"First chunk.chunk_start={chunks[0].chunk_start} > start={start}"
        # Verify last chunk ends exactly at end.
        assert chunks[-1].chunk_end == end, f"Last chunk.chunk_end={chunks[-1].chunk_end} != end={end}"
        # Verify no gap between adjacent chunks.
        for i in range(1, len(chunks)):
            assert chunks[i].chunk_start == chunks[i - 1].chunk_end, (
                f"Gap detected between chunk {i - 1} and {i}: {chunks[i - 1].chunk_end} != {chunks[i].chunk_start}"
            )

    @given(
        bar_size=_st_bar_size,
        delta_seconds=st.integers(min_value=1, max_value=365 * 24 * 3600),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property5_random_ranges_no_coverage_gaps(
        self,
        bar_size: str,
        delta_seconds: int,
        mock_client: MagicMock,
        tmp_store: ParquetStore,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """Property 5 — random ranges: contiguous coverage guaranteed."""
        downloader = HistoricalDownloader(client=mock_client, store=tmp_store, metadata=tmp_metadata)
        start = _BASE_EPOCH
        end = start + timedelta(seconds=delta_seconds)

        chunks = downloader._generate_chunks(start, end, bar_size)

        assert chunks[-1].chunk_end == end
        assert chunks[0].chunk_start <= start
        for i in range(1, len(chunks)):
            assert chunks[i].chunk_start == chunks[i - 1].chunk_end


# ---------------------------------------------------------------------------
# Property 6: Bar merge produces sorted, deduplicated output
# ---------------------------------------------------------------------------


def _make_bar_dict(ts: datetime, close: float) -> dict:
    """Produce a minimal canonical bar dict for merge testing."""
    return {
        "timestamp": ts,
        "open": close - 0.5,
        "high": close + 1.0,
        "low": close - 1.0,
        "close": close,
        "volume": 1000.0,
    }


class TestProperty6BarMergeSortAndDedup:
    """Feature: historical-data-downloader, Property 6: Bar merge produces sorted, deduplicated output.

    For any collection of bar lists with possibly overlapping timestamps,
    _build_dataframe() SHALL produce a DataFrame that is:
    (a) sorted by timestamp ascending, and
    (b) contains no duplicate timestamps,
    with the bar from the latest position in the input list retained for
    each duplicate timestamp.
    """

    @given(
        n_unique=st.integers(min_value=1, max_value=50),
        n_overlap=st.integers(min_value=0, max_value=20),
        close_early=st.floats(min_value=1.0, max_value=500.0, allow_nan=False, allow_infinity=False),
        close_late=st.floats(min_value=1.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=200)
    def test_property6_sorted_and_unique(
        self,
        n_unique: int,
        n_overlap: int,
        close_early: float,
        close_late: float,
    ) -> None:
        """Property 6 — universal: output is always sorted and has unique index."""
        base = datetime(2024, 1, 2, tzinfo=UTC)

        # Build two bar sequences with n_overlap shared timestamps.
        early_bars: list[dict] = [_make_bar_dict(base + timedelta(minutes=i * 5), close_early) for i in range(n_unique)]
        overlap_bars: list[dict] = [
            _make_bar_dict(base + timedelta(minutes=i * 5), close_late) for i in range(n_overlap)
        ]
        all_bars = early_bars + overlap_bars

        df = HistoricalDownloader._build_dataframe(all_bars)

        # (a) Sorted ascending.
        assert df.index.is_monotonic_increasing, "Index is not sorted ascending"

        # (b) No duplicate timestamps.
        assert df.index.is_unique, "Index contains duplicate timestamps"

    @given(
        n_unique=st.integers(min_value=1, max_value=30),
        n_overlap=st.integers(min_value=1, max_value=15),
        close_early=st.floats(min_value=1.0, max_value=500.0, allow_nan=False, allow_infinity=False),
        close_late=st.floats(min_value=1.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=200)
    def test_property6_later_bar_wins_on_duplicate(
        self,
        n_unique: int,
        n_overlap: int,
        close_early: float,
        close_late: float,
    ) -> None:
        """Property 6 — later occurrence wins: for every overlapping timestamp
        the bar from the later chunk (appended after) must be retained."""
        base = datetime(2024, 1, 2, tzinfo=UTC)

        # early_bars contains timestamps 0..n_unique-1
        # overlap_bars contains timestamps 0..n_overlap-1 (overlapping the start)
        early_bars: list[dict] = [_make_bar_dict(base + timedelta(minutes=i * 5), close_early) for i in range(n_unique)]
        overlap_bars: list[dict] = [
            _make_bar_dict(base + timedelta(minutes=i * 5), close_late) for i in range(n_overlap)
        ]
        all_bars = early_bars + overlap_bars

        df = HistoricalDownloader._build_dataframe(all_bars)

        # For every timestamp that appeared in overlap_bars, close_late must win.
        for i in range(n_overlap):
            ts = base + timedelta(minutes=i * 5)
            assert df.loc[ts, "close"] == pytest.approx(close_late), (
                f"Timestamp {ts}: expected close={close_late} (later bar) but got {df.loc[ts, 'close']}"
            )


# ---------------------------------------------------------------------------
# Property 11: Batch resilience — errors never abort processing
# ---------------------------------------------------------------------------


class TestProperty11BatchResilience:
    """Feature: historical-data-downloader, Property 11: Batch resilience.

    For any batch of N contract specifications where K (0 <= K <= N) contracts
    encounter errors during download, download_batch() SHALL still attempt all
    N contracts and return a BatchResult containing exactly N ContractResult
    entries.
    """

    @given(
        n_total=st.integers(min_value=1, max_value=20),
        k_fail=st.integers(min_value=0, max_value=20),
        error_type=st.sampled_from(["network", "ibkr_fatal", "ibkr_transient"]),
    )
    @settings(max_examples=200, suppress_health_check=[HealthCheck.function_scoped_fixture], database=None)
    def test_property11_result_count_equals_spec_count(
        self,
        n_total: int,
        k_fail: int,
        error_type: str,
        mock_client: MagicMock,
        tmp_store: ParquetStore,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """Property 11 — universal: BatchResult always has exactly N entries."""
        # Reset mock state to prevent accumulation across Hypothesis examples
        # sharing function-scoped fixtures.
        mock_client.reset_mock()

        downloader = HistoricalDownloader(client=mock_client, store=tmp_store, metadata=tmp_metadata)

        # k_fail is capped to n_total — can't fail more contracts than exist.
        k_actual = min(k_fail, n_total)
        n_success = n_total - k_actual

        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        real_bars = _make_bars(3, base_ts=start)

        if error_type == "network":
            err: Exception = IBKRConnectionError("Socket lost")
        elif error_type == "ibkr_fatal":
            err = IBKRError(error_code=354, severity="fatal", message="Not subscribed")
        else:
            err = IBKRError(error_code=321, severity="transient", message="Server error")

        # Build side_effect: first k_actual calls error, remaining succeed.
        side_effects: list = [err] * k_actual + [real_bars] * n_success
        mock_client.fetch_historical_data.side_effect = side_effects

        # Force _compute_download_segments to always return the full range,
        # bypassing metadata cache hits that would skip fetch_historical_data
        # and desynchronize the mock side_effect list across Hypothesis examples
        # sharing function-scoped fixtures (where metadata accumulates).
        downloader._compute_download_segments = lambda *_args, **_kwargs: [(start, end)]

        specs = [
            (
                EquitySpec(
                    symbol=f"SY{i:02d}",
                    exchange="SMART",
                    primary_exchange="NYSE",
                    currency="USD",
                ),
                bar_size,
                start,
                end,
            )
            for i in range(n_total)
        ]

        result = downloader.download_batch(specs)

        assert result.total_contracts == n_total, f"total_contracts={result.total_contracts} != n_total={n_total}"
        assert len(result.results) == n_total, f"len(results)={len(result.results)} != n_total={n_total}"

    @given(n_total=st.integers(min_value=1, max_value=15))
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture], database=None)
    def test_property11_all_results_have_valid_status(
        self,
        n_total: int,
        mock_client: MagicMock,
        tmp_store: ParquetStore,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """Property 11 — status completeness: every result has a valid status field."""
        mock_client.reset_mock()

        downloader = HistoricalDownloader(client=mock_client, store=tmp_store, metadata=tmp_metadata)

        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        real_bars = _make_bars(3, base_ts=start)
        mock_client.fetch_historical_data.return_value = real_bars

        # Force _compute_download_segments to always return the full range,
        # bypassing metadata cache hits across Hypothesis examples.
        downloader._compute_download_segments = lambda *_args, **_kwargs: [(start, end)]

        specs = [
            (
                EquitySpec(
                    symbol=f"SV{i:02d}",
                    exchange="SMART",
                    primary_exchange="NYSE",
                    currency="USD",
                ),
                bar_size,
                start,
                end,
            )
            for i in range(n_total)
        ]

        result = downloader.download_batch(specs)

        valid_statuses = {"success", "partial", "failed", "skipped"}
        for r in result.results:
            assert r.status in valid_statuses, f"ContractResult for {r.symbol} has invalid status={r.status!r}"


# ---------------------------------------------------------------------------
# Progress callback integration tests (Task 3.2)
# ---------------------------------------------------------------------------


class TestProgressCallback:
    """Unit tests for progress_callback parameter in download() and download_batch()."""

    def test_progress_callback_receives_progress_events(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
    ) -> None:
        """progress_callback receives ProgressEvent instances with event_type='chunk_complete'."""
        from src.data.historical.progress import ProgressEvent

        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        mock_client.fetch_historical_data.return_value = _make_bars(5, base_ts=start)
        callback = MagicMock()

        with patch("src.data.historical.downloader.time.sleep"):
            downloader.download(equity_spec, bar_size, start, end, progress_callback=callback)

        assert callback.call_count >= 1
        for call_args in callback.call_args_list:
            event = call_args[0][0]
            assert isinstance(event, ProgressEvent)
            assert event.event_type == "chunk_complete"

    def test_progress_callback_not_called_when_none(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
    ) -> None:
        """download() succeeds when progress_callback is None (no crash)."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        mock_client.fetch_historical_data.return_value = _make_bars(5, base_ts=start)

        with patch("src.data.historical.downloader.time.sleep"):
            result = downloader.download(equity_spec, bar_size, start, end, progress_callback=None)

        assert result.status == "success"
        assert result.bars_downloaded == 5

    def test_chunk_complete_events_contain_correct_bars_downloaded(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
    ) -> None:
        """chunk_complete events carry cumulative bars_downloaded count."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - MAX_DURATION_MAP[bar_size] * 2  # 2 chunks

        bars_chunk1 = _make_bars(5, base_ts=datetime(2024, 1, 2, tzinfo=UTC))
        bars_chunk2 = _make_bars(3, base_ts=datetime(2024, 2, 15, tzinfo=UTC))
        mock_client.fetch_historical_data.side_effect = [bars_chunk1, bars_chunk2]
        callback = MagicMock()

        with patch("src.data.historical.downloader.time.sleep"):
            downloader.download(equity_spec, bar_size, start, end, progress_callback=callback)

        events = [c[0][0] for c in callback.call_args_list]
        assert len(events) == 2
        assert events[0].bars_downloaded == 5
        assert events[1].bars_downloaded == 8

    def test_symbol_complete_events_fire_after_each_symbol_in_batch(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
    ) -> None:
        """download_batch emits symbol_complete events with incrementing symbols_completed."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        specs = [
            EquitySpec(symbol=f"SYM{i}", exchange="SMART", primary_exchange="NYSE", currency="USD") for i in range(3)
        ]
        mock_client.fetch_historical_data.return_value = _make_bars(4, base_ts=start)
        callback = MagicMock()

        with patch("src.data.historical.downloader.time.sleep"):
            downloader.download_batch(
                [(s, bar_size, start, end) for s in specs],
                progress_callback=callback,
            )

        # Filter for symbol_complete events only
        symbol_events = [c[0][0] for c in callback.call_args_list if c[0][0].event_type == "symbol_complete"]
        assert len(symbol_events) == 3

        # symbols_completed increments: 1, 2, 3
        assert symbol_events[0].symbols_completed == 1
        assert symbol_events[1].symbols_completed == 2
        assert symbol_events[2].symbols_completed == 3

        # symbols_total is always 3
        for ev in symbol_events:
            assert ev.symbols_total == 3

        # Last event has status="complete", others "in_progress"
        assert symbol_events[0].status == "in_progress"
        assert symbol_events[1].status == "in_progress"
        assert symbol_events[2].status == "complete"

    def test_chunk_complete_percentage_values(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
    ) -> None:
        """chunk_complete percentage values match (idx+1)/total_chunks * 100."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        # 4 chunks
        start = end - MAX_DURATION_MAP[bar_size] * 4

        mock_client.fetch_historical_data.return_value = _make_bars(3)
        callback = MagicMock()

        with patch("src.data.historical.downloader.time.sleep"):
            downloader.download(equity_spec, bar_size, start, end, progress_callback=callback)

        events = [c[0][0] for c in callback.call_args_list]
        assert len(events) == 4
        assert events[0].percentage == pytest.approx(25.0)
        assert events[1].percentage == pytest.approx(50.0)
        assert events[2].percentage == pytest.approx(75.0)
        assert events[3].percentage == pytest.approx(100.0)

    def test_symbol_complete_percentage_values(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
    ) -> None:
        """symbol_complete percentage values match (idx+1)/total_symbols * 100."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - timedelta(days=30)

        specs = [
            EquitySpec(symbol=f"P{i}", exchange="SMART", primary_exchange="NYSE", currency="USD") for i in range(3)
        ]
        mock_client.fetch_historical_data.return_value = _make_bars(2, base_ts=start)
        callback = MagicMock()

        with patch("src.data.historical.downloader.time.sleep"):
            downloader.download_batch(
                [(s, bar_size, start, end) for s in specs],
                progress_callback=callback,
            )

        symbol_events = [c[0][0] for c in callback.call_args_list if c[0][0].event_type == "symbol_complete"]
        assert len(symbol_events) == 3
        assert symbol_events[0].percentage == pytest.approx(100.0 / 3, abs=0.01)
        assert symbol_events[1].percentage == pytest.approx(200.0 / 3, abs=0.01)
        assert symbol_events[2].percentage == pytest.approx(100.0)

    def test_progress_callback_fires_before_abort_on_subscription_missing(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
    ) -> None:
        """callback fires one chunk_complete event even when error 354 aborts."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - MAX_DURATION_MAP[bar_size] * 2  # 2 chunks

        mock_client.fetch_historical_data.side_effect = IBKRError(
            error_code=354, severity="fatal", message="Not subscribed"
        )
        callback = MagicMock()

        with patch("src.data.historical.downloader.time.sleep"):
            result = downloader.download(equity_spec, bar_size, start, end, progress_callback=callback)

        assert result.status == "skipped"
        # Callback was called at least once before abort
        chunk_events = [c[0][0] for c in callback.call_args_list if c[0][0].event_type == "chunk_complete"]
        assert len(chunk_events) >= 1

    def test_progress_callback_fires_before_abort_on_network_error(
        self,
        downloader: HistoricalDownloader,
        mock_client: MagicMock,
        equity_spec: EquitySpec,
    ) -> None:
        """callback fires one chunk_complete event even when network error aborts."""
        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        start = end - MAX_DURATION_MAP[bar_size] * 2  # 2 chunks

        mock_client.fetch_historical_data.side_effect = IBKRConnectionError("Socket disconnected")
        callback = MagicMock()

        with patch("src.data.historical.downloader.time.sleep"):
            result = downloader.download(equity_spec, bar_size, start, end, progress_callback=callback)

        assert result.status == "failed"
        # Callback was called at least once before abort
        chunk_events = [c[0][0] for c in callback.call_args_list if c[0][0].event_type == "chunk_complete"]
        assert len(chunk_events) >= 1


# ---------------------------------------------------------------------------
# Property 11 (Progress variant): Percentage monotonically non-decreasing
# (Task 3.3)
# ---------------------------------------------------------------------------


class TestProperty11ProgressMonotonicity:
    """Feature: historical-data-downloader, Property 11 — progress variant.

    **Property 11: Progress percentage is monotonically non-decreasing**

    For any batch of 1-10 symbols with 2-5 chunks per symbol (multi-chunk),
    the sequence of ProgressEvent.percentage values within chunk_complete
    events for each symbol is monotonically non-decreasing, and the sequence
    across symbol_complete events is monotonically non-decreasing.

    **Validates: Requirements 6.1, 6.2, 6.5**
    """

    @given(
        n_symbols=st.integers(min_value=1, max_value=10),
        n_chunks_per_symbol=st.integers(min_value=2, max_value=5),
        bar_counts=st.lists(st.integers(min_value=1, max_value=20), min_size=1, max_size=10),
    )
    @settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_11_batch_percentage_monotonically_nondecreasing(
        self,
        n_symbols: int,
        n_chunks_per_symbol: int,
        bar_counts: list[int],
        mock_client: MagicMock,
        tmp_store: ParquetStore,
        tmp_metadata: MetadataIndex,
    ) -> None:
        """Property 11 — progress percentage never decreases across events."""
        downloader = HistoricalDownloader(client=mock_client, store=tmp_store, metadata=tmp_metadata)

        bar_size = "1 day"
        end = datetime(2024, 3, 15, tzinfo=UTC)
        # Force multi-chunk: span = n_chunks_per_symbol * max_duration
        start = end - MAX_DURATION_MAP[bar_size] * n_chunks_per_symbol

        # Pad bar_counts to match n_symbols * n_chunks_per_symbol (one per chunk)
        total_chunks_needed = n_symbols * n_chunks_per_symbol
        while len(bar_counts) < total_chunks_needed:
            bar_counts.append(1)
        bar_counts = bar_counts[:total_chunks_needed]

        # Generate side_effects: each chunk gets bar_counts[i] bars
        side_effects: list = []
        for idx, count in enumerate(bar_counts):
            # Generate bars with unique timestamps to avoid dedup issues
            chunk_base = start + timedelta(days=idx)
            side_effects.append(_make_bars(count, base_ts=chunk_base))

        mock_client.fetch_historical_data.side_effect = side_effects

        specs = [
            (
                EquitySpec(
                    symbol=f"M{i:02d}",
                    exchange="SMART",
                    primary_exchange="NYSE",
                    currency="USD",
                ),
                bar_size,
                start,
                end,
            )
            for i in range(n_symbols)
        ]

        callback = MagicMock()

        with patch("src.data.historical.downloader.time.sleep"):
            downloader.download_batch(specs, progress_callback=callback)

        # Collect all events
        all_events = [c[0][0] for c in callback.call_args_list]

        # Check chunk_complete percentages per symbol are non-decreasing
        chunk_events_by_symbol: dict[str, list[float]] = {}
        for ev in all_events:
            if ev.event_type == "chunk_complete":
                chunk_events_by_symbol.setdefault(ev.symbol, []).append(ev.percentage)

        for symbol, pcts in chunk_events_by_symbol.items():
            # Monotonicity check applies only when a symbol produced 2+ chunk events.
            # Symbols that failed mid-download (e.g. StopIteration from mock side_effect
            # exhaustion) legitimately produce fewer events — that's not a bug, it's
            # download_batch's error isolation working correctly.
            if len(pcts) >= 2:
                for i in range(1, len(pcts)):
                    assert pcts[i] >= pcts[i - 1], (
                        f"chunk_complete percentage decreased for symbol={symbol}: {pcts[i - 1]} → {pcts[i]}"
                    )

        # Check symbol_complete percentages are non-decreasing
        symbol_pcts = [ev.percentage for ev in all_events if ev.event_type == "symbol_complete"]
        for i in range(1, len(symbol_pcts)):
            assert symbol_pcts[i] >= symbol_pcts[i - 1], (
                f"symbol_complete percentage decreased: {symbol_pcts[i - 1]} → {symbol_pcts[i]}"
            )

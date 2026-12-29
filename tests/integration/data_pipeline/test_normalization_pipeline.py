"""Integration tests for the data normalization & gap detection pipeline.

Validates the full end-to-end flow:
  ParquetStore (synthetic data with known gaps)
    → MetadataIndex (trading schedule setup)
    → DataNormalizer.normalize()
    → ParquetStore (read back)
    → Verify contiguous DatetimeIndex, placeholder values, gap records, idempotency

All tests use real ParquetStore and MetadataIndex instances against temp directories.
No TWS connection required — fully offline using locally-constructed trading schedules.

Requirement Trace: Req 3, 4, 5, 9
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pandas as pd
import pytest

from src.data.historical.metadata import MetadataIndex
from src.data.historical.normalizer import DataNormalizer
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from pathlib import Path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _utc_dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    """Create a UTC-aware datetime."""
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def _build_5min_dataframe(
    sessions: list[tuple[datetime, datetime]],
    gaps_to_remove: list[datetime] | None = None,
) -> pd.DataFrame:
    """Build a 5-min OHLCV DataFrame spanning given sessions with optional gaps.

    Bars are generated at 5-minute intervals within each session (start inclusive,
    end exclusive). Timestamps in *gaps_to_remove* are excluded from the result
    to create known structural gaps.
    """
    bar_period = timedelta(minutes=5)
    timestamps: list[datetime] = []

    for start, end in sessions:
        current = start
        while current < end:
            timestamps.append(current)
            current += bar_period

    # Remove specified gap timestamps
    if gaps_to_remove:
        gap_set = set(gaps_to_remove)
        timestamps = [ts for ts in timestamps if ts not in gap_set]

    timestamps.sort()

    # Generate deterministic OHLCV data
    data = {
        "open": [100.0 + i * 0.1 for i in range(len(timestamps))],
        "high": [100.5 + i * 0.1 for i in range(len(timestamps))],
        "low": [99.5 + i * 0.1 for i in range(len(timestamps))],
        "close": [100.2 + i * 0.1 for i in range(len(timestamps))],
        "volume": [1000.0 + i for i in range(len(timestamps))],
    }

    index = pd.DatetimeIndex(timestamps, tz="UTC")
    index.name = "timestamp"

    return pd.DataFrame(data, index=index)


def _build_trading_hours_str(sessions: list[tuple[datetime, datetime]], timezone_id: str) -> str:
    """Build an IBKR-format trading hours string from UTC session tuples.

    Converts UTC sessions back to the local timezone format that
    parse_trading_hours expects: 'YYYYMMDD:HHMM-HHMM;...'

    This is the inverse of parse_trading_hours for test setup purposes.
    """
    import zoneinfo

    tz = zoneinfo.ZoneInfo(timezone_id)
    segments: list[str] = []

    for start_utc, end_utc in sessions:
        start_local = start_utc.astimezone(tz)
        end_local = end_utc.astimezone(tz)

        date_str = start_local.strftime("%Y%m%d")
        start_time = start_local.strftime("%H%M")
        end_time = end_local.strftime("%H%M")

        segments.append(f"{date_str}:{start_time}-{end_time}")

    return ";".join(segments)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    """Absolute path for ParquetStore storage root."""
    return tmp_path / "data"


@pytest.fixture
def store(storage_root: Path) -> ParquetStore:
    """Real ParquetStore writing to a temp directory."""
    storage_root.mkdir(parents=True, exist_ok=True)
    return ParquetStore(storage_root=storage_root)


@pytest.fixture
def metadata(tmp_path: Path) -> MetadataIndex:
    """Real MetadataIndex backed by a temp SQLite file."""
    db_path = tmp_path / "metadata.sqlite"
    idx = MetadataIndex(db_path=db_path)
    yield idx
    idx.close()


@pytest.fixture
def normalizer(store: ParquetStore, metadata: MetadataIndex) -> DataNormalizer:
    """DataNormalizer wired to real store and metadata."""
    return DataNormalizer(store=store, metadata=metadata)


# ---------------------------------------------------------------------------
# Constants for test scenarios
# ---------------------------------------------------------------------------

_SYMBOL = "TEST"
_SEC_TYPE = "STK"
_EXCHANGE = "SMART"
_CURRENCY = "USD"
_BAR_SIZE = "5 mins"
_TIMEZONE = "US/Eastern"

# Two trading sessions (US equity RTH: 09:30-16:00 ET = 14:30-21:00 UTC in summer)
# Using January dates to avoid DST complexity (EST = UTC-5)
# 09:30 ET = 14:30 UTC, 16:00 ET = 21:00 UTC
_SESSION_1_START = _utc_dt(2024, 1, 2, 14, 30)
_SESSION_1_END = _utc_dt(2024, 1, 2, 21, 0)
_SESSION_2_START = _utc_dt(2024, 1, 3, 14, 30)
_SESSION_2_END = _utc_dt(2024, 1, 3, 21, 0)

_SESSIONS = [
    (_SESSION_1_START, _SESSION_1_END),
    (_SESSION_2_START, _SESSION_2_END),
]


# ---------------------------------------------------------------------------
# End-to-end integration tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestEndToEndNormalization:
    """End-to-end normalization pipeline integration tests.

    Validates: synthetic data → ParquetStore → normalize → read back → assertions.

    Verify offline:
        pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "end_to_end"
    """

    def _setup_trading_schedule(self, metadata: MetadataIndex) -> None:
        """Persist a known trading schedule for the test contract."""
        trading_hours_str = _build_trading_hours_str(_SESSIONS, _TIMEZONE)
        metadata.upsert_trading_schedule(
            symbol=_SYMBOL,
            sec_type=_SEC_TYPE,
            exchange=_EXCHANGE,
            currency=_CURRENCY,
            trading_hours=trading_hours_str,
            liquid_hours=trading_hours_str,
            timezone_id=_TIMEZONE,
        )

    def test_end_to_end_normalization_fills_gaps_and_produces_contiguous_index(
        self,
        store: ParquetStore,
        metadata: MetadataIndex,
        normalizer: DataNormalizer,
    ) -> None:
        """Full pipeline: store data with gaps → normalize → verify contiguous index.

        Requirement Trace: Req 3.1, 4.1, 4.6, 4.7
        """
        # -- Arrange: create DataFrame with known gaps --
        gaps = [
            _utc_dt(2024, 1, 2, 15, 0),  # gap in middle of session 1
            _utc_dt(2024, 1, 2, 15, 5),  # consecutive gap
            _utc_dt(2024, 1, 3, 16, 30),  # gap in session 2
        ]
        df = _build_5min_dataframe(_SESSIONS, gaps_to_remove=gaps)
        store.write(df, _SYMBOL, _SEC_TYPE, _BAR_SIZE)
        self._setup_trading_schedule(metadata)

        # -- Act --
        result = normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)

        # -- Assert: result is successful --
        assert result.success is True
        assert result.gaps_detected == 3
        assert result.placeholders_inserted == 3

        # -- Assert: read back and verify contiguous index --
        normalized_df = store.read(_SYMBOL, _SEC_TYPE, _BAR_SIZE)
        assert normalized_df is not None

        # Generate all expected timestamps for verification
        bar_period = timedelta(minutes=5)
        expected_timestamps: list[datetime] = []
        for start, end in _SESSIONS:
            current = start
            while current < end:
                expected_timestamps.append(current)
                current += bar_period

        expected_index = pd.DatetimeIndex(sorted(expected_timestamps), tz="UTC")

        # Verify contiguity: normalized index contains ALL expected timestamps
        missing = expected_index.difference(normalized_df.index)
        assert len(missing) == 0, f"Missing timestamps after normalization: {missing.tolist()}"

    def test_end_to_end_placeholder_bars_have_correct_values(
        self,
        store: ParquetStore,
        metadata: MetadataIndex,
        normalizer: DataNormalizer,
    ) -> None:
        """Placeholder bars use forward-fill: OHLC = prev close, volume = 0.0.

        Requirement Trace: Req 4.2, 4.4
        """
        # -- Arrange: single gap with known preceding bar --
        gap_ts = _utc_dt(2024, 1, 2, 15, 0)
        gaps = [gap_ts]
        df = _build_5min_dataframe(_SESSIONS, gaps_to_remove=gaps)
        store.write(df, _SYMBOL, _SEC_TYPE, _BAR_SIZE)
        self._setup_trading_schedule(metadata)

        # Find the bar immediately before the gap (14:55 UTC)
        prev_ts = gap_ts - timedelta(minutes=5)
        prev_close = df.loc[pd.Timestamp(prev_ts), "close"]

        # -- Act --
        normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)

        # -- Assert: placeholder bar has correct values --
        normalized_df = store.read(_SYMBOL, _SEC_TYPE, _BAR_SIZE)
        gap_row = normalized_df.loc[pd.Timestamp(gap_ts)]

        assert gap_row["open"] == prev_close
        assert gap_row["high"] == prev_close
        assert gap_row["low"] == prev_close
        assert gap_row["close"] == prev_close
        assert gap_row["volume"] == 0.0

    def test_end_to_end_original_bars_preserved_unchanged(
        self,
        store: ParquetStore,
        metadata: MetadataIndex,
        normalizer: DataNormalizer,
    ) -> None:
        """Original (non-placeholder) bars retain exact OHLCV values after normalization.

        Requirement Trace: Req 9.3
        """
        # -- Arrange --
        gaps = [_utc_dt(2024, 1, 2, 16, 0)]
        df = _build_5min_dataframe(_SESSIONS, gaps_to_remove=gaps)
        original_df = df.copy()
        store.write(df, _SYMBOL, _SEC_TYPE, _BAR_SIZE)
        self._setup_trading_schedule(metadata)

        # -- Act --
        normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)

        # -- Assert: all original bars unchanged --
        normalized_df = store.read(_SYMBOL, _SEC_TYPE, _BAR_SIZE)
        for ts in original_df.index:
            for col in ("open", "high", "low", "close", "volume"):
                assert normalized_df.loc[ts, col] == original_df.loc[ts, col], (
                    f"Original bar at {ts} column '{col}' was modified"
                )

    def test_end_to_end_gap_records_written_to_data_gaps_table(
        self,
        store: ParquetStore,
        metadata: MetadataIndex,
        normalizer: DataNormalizer,
    ) -> None:
        """Detected gaps are persisted to the data_gaps SQLite table with correct types.

        Requirement Trace: Req 5.1, 5.2, 5.3
        """
        # -- Arrange: create gaps --
        gaps = [
            _utc_dt(2024, 1, 2, 15, 0),
            _utc_dt(2024, 1, 2, 15, 5),
            _utc_dt(2024, 1, 3, 17, 0),
        ]
        df = _build_5min_dataframe(_SESSIONS, gaps_to_remove=gaps)
        store.write(df, _SYMBOL, _SEC_TYPE, _BAR_SIZE)
        self._setup_trading_schedule(metadata)

        # -- Act --
        normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)

        # -- Assert: gap records exist in data_gaps table --
        gap_records = metadata.get_data_gaps(_SYMBOL, _SEC_TYPE, _BAR_SIZE)
        assert len(gap_records) >= 3

        # Verify gap_type values are valid
        valid_types = {"missing_bar", "missing_session"}
        for record in gap_records:
            assert record["gap_type"] in valid_types
            assert record["symbol"] == _SYMBOL
            assert record["sec_type"] == _SEC_TYPE
            assert record["bar_size"] == _BAR_SIZE
            # expected_timestamp should be a non-empty string (ISO format)
            assert record["expected_timestamp"]
            # detected_at should be a non-empty string (ISO format)
            assert record["detected_at"]

    def test_end_to_end_missing_session_classification(
        self,
        store: ParquetStore,
        metadata: MetadataIndex,
        normalizer: DataNormalizer,
    ) -> None:
        """When ALL bars of a session are missing, gaps are classified as 'missing_session'.

        The normalizer only classifies a session as missing_session when the
        session falls fully within [df_min, df_max]. So we need 3 sessions
        where the middle session is entirely absent but data exists beyond it.

        Requirement Trace: Req 3.4
        """
        # -- Arrange: 3 sessions, middle one entirely missing --
        session_3_start = _utc_dt(2024, 1, 4, 14, 30)
        session_3_end = _utc_dt(2024, 1, 4, 21, 0)
        three_sessions = [
            (_SESSION_1_START, _SESSION_1_END),
            (_SESSION_2_START, _SESSION_2_END),
            (session_3_start, session_3_end),
        ]

        # Remove ALL bars from session 2
        bar_period = timedelta(minutes=5)
        session_2_bars: list[datetime] = []
        current = _SESSION_2_START
        while current < _SESSION_2_END:
            session_2_bars.append(current)
            current += bar_period

        df = _build_5min_dataframe(three_sessions, gaps_to_remove=session_2_bars)
        store.write(df, _SYMBOL, _SEC_TYPE, _BAR_SIZE)

        # Set up trading schedule spanning all 3 sessions
        trading_hours_str = _build_trading_hours_str(three_sessions, _TIMEZONE)
        metadata.upsert_trading_schedule(
            symbol=_SYMBOL,
            sec_type=_SEC_TYPE,
            exchange=_EXCHANGE,
            currency=_CURRENCY,
            trading_hours=trading_hours_str,
            liquid_hours=trading_hours_str,
            timezone_id=_TIMEZONE,
        )

        # -- Act --
        result = normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)

        # -- Assert: session 2 classified as missing_session --
        assert result.success is True
        gap_records = metadata.get_data_gaps(_SYMBOL, _SEC_TYPE, _BAR_SIZE)

        # There should be at least one missing_session record
        session_gaps = [r for r in gap_records if r["gap_type"] == "missing_session"]
        assert len(session_gaps) >= 1

    def test_end_to_end_idempotent_normalization_second_run_identical(
        self,
        store: ParquetStore,
        metadata: MetadataIndex,
        normalizer: DataNormalizer,
    ) -> None:
        """Running normalize() twice produces identical results (idempotency).

        Requirement Trace: Req 9.1, 9.4
        """
        # -- Arrange --
        gaps = [
            _utc_dt(2024, 1, 2, 15, 30),
            _utc_dt(2024, 1, 2, 15, 35),
            _utc_dt(2024, 1, 3, 18, 0),
        ]
        df = _build_5min_dataframe(_SESSIONS, gaps_to_remove=gaps)
        store.write(df, _SYMBOL, _SEC_TYPE, _BAR_SIZE)
        self._setup_trading_schedule(metadata)

        # -- Act: first normalize --
        result_1 = normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)
        df_after_first = store.read(_SYMBOL, _SEC_TYPE, _BAR_SIZE)

        # -- Act: second normalize (idempotent) --
        result_2 = normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)
        df_after_second = store.read(_SYMBOL, _SEC_TYPE, _BAR_SIZE)

        # -- Assert: first run detected gaps and filled them --
        assert result_1.success is True
        assert result_1.gaps_detected == 3
        assert result_1.placeholders_inserted == 3

        # -- Assert: second run finds no gaps (already filled) --
        assert result_2.success is True
        assert result_2.gaps_detected == 0
        assert result_2.placeholders_inserted == 0

        # -- Assert: DataFrames are identical --
        assert df_after_first is not None
        assert df_after_second is not None
        assert len(df_after_first) == len(df_after_second)
        assert df_after_first.index.equals(df_after_second.index)
        pd.testing.assert_frame_equal(df_after_first, df_after_second)

    def test_end_to_end_no_gaps_no_write(
        self,
        store: ParquetStore,
        metadata: MetadataIndex,
        normalizer: DataNormalizer,
    ) -> None:
        """When no gaps exist, Parquet file is not rewritten (Req 4.9).

        Requirement Trace: Req 4.9
        """
        # -- Arrange: full data with no gaps --
        df = _build_5min_dataframe(_SESSIONS, gaps_to_remove=None)
        written_path = store.write(df, _SYMBOL, _SEC_TYPE, _BAR_SIZE)
        self._setup_trading_schedule(metadata)

        # Record modification time of the Parquet file
        mtime_before = written_path.stat().st_mtime_ns

        # -- Act --
        result = normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)

        # -- Assert: no gaps, no write --
        assert result.success is True
        assert result.gaps_detected == 0
        assert result.placeholders_inserted == 0

        # File should NOT have been rewritten
        mtime_after = written_path.stat().st_mtime_ns
        assert mtime_before == mtime_after

    def test_end_to_end_multiple_consecutive_gaps_all_filled(
        self,
        store: ParquetStore,
        metadata: MetadataIndex,
        normalizer: DataNormalizer,
    ) -> None:
        """Multiple consecutive missing bars are all filled with correct forward-fill.

        Requirement Trace: Req 4.1, 4.2
        """
        # -- Arrange: 5 consecutive gaps --
        gaps = [
            _utc_dt(2024, 1, 2, 16, 0),
            _utc_dt(2024, 1, 2, 16, 5),
            _utc_dt(2024, 1, 2, 16, 10),
            _utc_dt(2024, 1, 2, 16, 15),
            _utc_dt(2024, 1, 2, 16, 20),
        ]
        df = _build_5min_dataframe(_SESSIONS, gaps_to_remove=gaps)
        store.write(df, _SYMBOL, _SEC_TYPE, _BAR_SIZE)
        self._setup_trading_schedule(metadata)

        # The bar at 15:55 UTC is the last bar before the gap
        prev_ts = _utc_dt(2024, 1, 2, 15, 55)
        prev_close = df.loc[pd.Timestamp(prev_ts), "close"]

        # -- Act --
        result = normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)

        # -- Assert --
        assert result.success is True
        assert result.gaps_detected == 5
        assert result.placeholders_inserted == 5

        normalized_df = store.read(_SYMBOL, _SEC_TYPE, _BAR_SIZE)
        # Each placeholder should forward-fill from the SAME preceding close
        # (since placeholders themselves have close == prev_close, each
        # subsequent placeholder still fills from that value)
        for gap_ts in gaps:
            row = normalized_df.loc[pd.Timestamp(gap_ts)]
            assert row["open"] == prev_close
            assert row["high"] == prev_close
            assert row["low"] == prev_close
            assert row["close"] == prev_close
            assert row["volume"] == 0.0

    def test_end_to_end_gap_records_ordered_by_timestamp(
        self,
        store: ParquetStore,
        metadata: MetadataIndex,
        normalizer: DataNormalizer,
    ) -> None:
        """Gap records in data_gaps table are ordered by expected_timestamp ASC.

        Requirement Trace: Req 5.5
        """
        # -- Arrange: gaps across both sessions --
        gaps = [
            _utc_dt(2024, 1, 3, 19, 0),  # session 2 (later)
            _utc_dt(2024, 1, 2, 15, 0),  # session 1 (earlier)
            _utc_dt(2024, 1, 2, 18, 0),  # session 1 (middle)
        ]
        df = _build_5min_dataframe(_SESSIONS, gaps_to_remove=gaps)
        store.write(df, _SYMBOL, _SEC_TYPE, _BAR_SIZE)
        self._setup_trading_schedule(metadata)

        # -- Act --
        normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)

        # -- Assert: records ordered by expected_timestamp --
        gap_records = metadata.get_data_gaps(_SYMBOL, _SEC_TYPE, _BAR_SIZE)
        timestamps = [r["expected_timestamp"] for r in gap_records]
        assert timestamps == sorted(timestamps)

    def test_end_to_end_dataframe_row_count_equals_original_plus_placeholders(
        self,
        store: ParquetStore,
        metadata: MetadataIndex,
        normalizer: DataNormalizer,
    ) -> None:
        """Post-normalization row count = original rows + placeholders inserted.

        Requirement Trace: Req 4.1
        """
        # -- Arrange --
        gaps = [
            _utc_dt(2024, 1, 2, 17, 0),
            _utc_dt(2024, 1, 2, 17, 5),
            _utc_dt(2024, 1, 3, 15, 30),
            _utc_dt(2024, 1, 3, 15, 35),
        ]
        df = _build_5min_dataframe(_SESSIONS, gaps_to_remove=gaps)
        original_row_count = len(df)
        store.write(df, _SYMBOL, _SEC_TYPE, _BAR_SIZE)
        self._setup_trading_schedule(metadata)

        # -- Act --
        result = normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)

        # -- Assert --
        normalized_df = store.read(_SYMBOL, _SEC_TYPE, _BAR_SIZE)
        assert len(normalized_df) == original_row_count + result.placeholders_inserted


# ---------------------------------------------------------------------------
# Post-download normalization flow integration tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestPostDownloadNormalizationFlow:
    """Integration test for the download_service → normalizer pipeline.

    Validates that StandaloneDownloadService._post_download_normalize():
    1. Persists the trading schedule to a REAL MetadataIndex (SQLite)
    2. Invokes DataNormalizer with correct parameters on REAL store + metadata
    3. Normalization result is propagated correctly

    Uses real ParquetStore and MetadataIndex with mocked TWS client only.

    Verify offline:
        pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "post_download"

    Requirement Trace: Req 1, 7
    """

    def test_post_download_trading_schedule_persisted_to_real_db(
        self,
        tmp_path: Path,
    ) -> None:
        """Trading schedule from ContractDetails is written to real MetadataIndex.

        Verifies the full path: mock client returns ContractDetails →
        _persist_trading_schedule writes to real SQLite → get_trading_schedule
        reads it back correctly.

        Requirement Trace: Req 1.1, 1.2
        """
        from unittest.mock import MagicMock, patch

        from src.core.config import IBKRConfig
        from src.core.request_ids import RequestIdDispenser
        from src.data.historical.download_service import StandaloneDownloadService
        from src.data.historical.models import BatchResult, ContractResult

        # Setup real infrastructure
        storage_root = tmp_path / "data"
        storage_root.mkdir()
        metadata_path = tmp_path / "metadata.sqlite"
        live_state_path = tmp_path / "live_state.sqlite"
        live_state_path.touch()

        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            heartbeat_timeout_sec=10,
            outbound_msg_rate_limit=50,
            trading_mode="paper",
        )
        dispenser = RequestIdDispenser()
        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_path,
            live_state_db_path=live_state_path,
            request_id_dispenser=dispenser,
        )

        # Mock spec
        spec = MagicMock()
        spec.symbol = "AAPL"
        spec.sec_type = "STK"
        spec.exchange = "SMART"
        spec.currency = "USD"
        spec.primary_exchange = "NASDAQ"

        # Mock ContractDetails with real trading hours
        mock_details = MagicMock()
        mock_details.tradingHours = "20240102:0930-1600;20240103:0930-1600"
        mock_details.liquidHours = "20240102:0930-1600;20240103:0930-1600"
        mock_details.timeZoneId = "US/Eastern"

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = [mock_details]

        # Real MetadataIndex and ParquetStore
        real_metadata = MetadataIndex(db_path=metadata_path)
        real_store = ParquetStore(storage_root=storage_root)

        batch_result = BatchResult(
            total_contracts=1,
            results=[
                ContractResult(symbol="AAPL", sec_type="STK", bar_size="5 mins", status="success", bars_downloaded=78)
            ],
        )

        # Act: invoke the real _post_download_normalize with real metadata/store
        with patch("src.data.historical.download_service.DataNormalizer") as mock_norm_cls:
            mock_normalizer = MagicMock()
            from src.data.historical.normalizer import NormalizationResult

            mock_normalizer.normalize.return_value = NormalizationResult(True, 0, 0)
            mock_norm_cls.return_value = mock_normalizer

            service._post_download_normalize(
                client=mock_client,
                specs=[spec],
                bar_size="5 mins",
                metadata=real_metadata,
                store=real_store,
                result=batch_result,
            )

        # Assert: trading schedule persisted in REAL SQLite
        schedule = real_metadata.get_trading_schedule("AAPL", "STK", "SMART", "USD")
        assert schedule is not None

        trading_hours, liquid_hours, timezone_id = schedule
        assert trading_hours == "20240102:0930-1600;20240103:0930-1600"
        assert liquid_hours == "20240102:0930-1600;20240103:0930-1600"
        assert timezone_id == "US/Eastern"

        real_metadata.close()

    def test_post_download_normalizer_invoked_with_correct_params(
        self,
        tmp_path: Path,
    ) -> None:
        """DataNormalizer.normalize() is called with the correct contract parameters.

        Requirement Trace: Req 7.1
        """
        from unittest.mock import MagicMock, patch

        from src.core.config import IBKRConfig
        from src.core.request_ids import RequestIdDispenser
        from src.data.historical.download_service import StandaloneDownloadService
        from src.data.historical.models import BatchResult, ContractResult
        from src.data.historical.normalizer import NormalizationResult

        # Setup real infrastructure
        storage_root = tmp_path / "data"
        storage_root.mkdir()
        metadata_path = tmp_path / "metadata.sqlite"
        live_state_path = tmp_path / "live_state.sqlite"
        live_state_path.touch()

        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            heartbeat_timeout_sec=10,
            outbound_msg_rate_limit=50,
            trading_mode="paper",
        )
        dispenser = RequestIdDispenser()
        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_path,
            live_state_db_path=live_state_path,
            request_id_dispenser=dispenser,
        )

        # Mock spec
        spec = MagicMock()
        spec.symbol = "MSFT"
        spec.sec_type = "STK"
        spec.exchange = "SMART"
        spec.currency = "USD"
        spec.primary_exchange = "NASDAQ"

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []

        real_metadata = MetadataIndex(db_path=metadata_path)
        real_store = ParquetStore(storage_root=storage_root)

        batch_result = BatchResult(
            total_contracts=1,
            results=[
                ContractResult(symbol="MSFT", sec_type="STK", bar_size="1 day", status="success", bars_downloaded=252)
            ],
        )

        # Act
        with patch("src.data.historical.download_service.DataNormalizer") as mock_norm_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.return_value = NormalizationResult(True, 0, 0)
            mock_norm_cls.return_value = mock_normalizer

            service._post_download_normalize(
                client=mock_client,
                specs=[spec],
                bar_size="1 day",
                metadata=real_metadata,
                store=real_store,
                result=batch_result,
            )

            # Assert: normalizer invoked with correct params
            mock_normalizer.normalize.assert_called_once_with("MSFT", "STK", "SMART", "USD", "1 day")

        real_metadata.close()

    def test_post_download_normalizer_skipped_for_failed_contracts(
        self,
        tmp_path: Path,
    ) -> None:
        """Normalizer is NOT invoked for contracts with status 'failed' or 'skipped'.

        Requirement Trace: Req 7.2
        """
        from unittest.mock import MagicMock, patch

        from src.core.config import IBKRConfig
        from src.core.request_ids import RequestIdDispenser
        from src.data.historical.download_service import StandaloneDownloadService
        from src.data.historical.models import BatchResult, ContractResult
        from src.data.historical.normalizer import NormalizationResult

        # Setup
        storage_root = tmp_path / "data"
        storage_root.mkdir()
        metadata_path = tmp_path / "metadata.sqlite"
        live_state_path = tmp_path / "live_state.sqlite"
        live_state_path.touch()

        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            heartbeat_timeout_sec=10,
            outbound_msg_rate_limit=50,
            trading_mode="paper",
        )
        dispenser = RequestIdDispenser()
        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_path,
            live_state_db_path=live_state_path,
            request_id_dispenser=dispenser,
        )

        # Two contracts: one failed, one skipped
        spec_failed = MagicMock()
        spec_failed.symbol = "FAIL"
        spec_failed.sec_type = "STK"
        spec_failed.exchange = "SMART"
        spec_failed.currency = "USD"

        spec_skipped = MagicMock()
        spec_skipped.symbol = "SKIP"
        spec_skipped.sec_type = "STK"
        spec_skipped.exchange = "SMART"
        spec_skipped.currency = "USD"

        mock_client = MagicMock()
        real_metadata = MetadataIndex(db_path=metadata_path)
        real_store = ParquetStore(storage_root=storage_root)

        batch_result = BatchResult(
            total_contracts=2,
            results=[
                ContractResult(
                    symbol="FAIL", sec_type="STK", bar_size="5 mins", status="failed", error_message="Error"
                ),
                ContractResult(
                    symbol="SKIP", sec_type="STK", bar_size="5 mins", status="skipped", error_message="No data"
                ),
            ],
        )

        # Act
        with patch("src.data.historical.download_service.DataNormalizer") as mock_norm_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.return_value = NormalizationResult(True, 0, 0)
            mock_norm_cls.return_value = mock_normalizer

            service._post_download_normalize(
                client=mock_client,
                specs=[spec_failed, spec_skipped],
                bar_size="5 mins",
                metadata=real_metadata,
                store=real_store,
                result=batch_result,
            )

            # Assert: normalizer never invoked
            mock_normalizer.normalize.assert_not_called()

        real_metadata.close()

    def test_post_download_normalizer_exception_non_fatal(
        self,
        tmp_path: Path,
    ) -> None:
        """Normalizer exception does NOT crash the batch — continues processing.

        Requirement Trace: Req 7.3
        """
        from unittest.mock import MagicMock, patch

        from src.core.config import IBKRConfig
        from src.core.request_ids import RequestIdDispenser
        from src.data.historical.download_service import StandaloneDownloadService
        from src.data.historical.models import BatchResult, ContractResult
        from src.data.historical.normalizer import NormalizationResult

        # Setup
        storage_root = tmp_path / "data"
        storage_root.mkdir()
        metadata_path = tmp_path / "metadata.sqlite"
        live_state_path = tmp_path / "live_state.sqlite"
        live_state_path.touch()

        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            heartbeat_timeout_sec=10,
            outbound_msg_rate_limit=50,
            trading_mode="paper",
        )
        dispenser = RequestIdDispenser()
        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_path,
            live_state_db_path=live_state_path,
            request_id_dispenser=dispenser,
        )

        # Two successful contracts — first one's normalizer raises
        spec_a = MagicMock()
        spec_a.symbol = "AAPL"
        spec_a.sec_type = "STK"
        spec_a.exchange = "SMART"
        spec_a.currency = "USD"

        spec_b = MagicMock()
        spec_b.symbol = "GOOG"
        spec_b.sec_type = "STK"
        spec_b.exchange = "SMART"
        spec_b.currency = "USD"

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []
        real_metadata = MetadataIndex(db_path=metadata_path)
        real_store = ParquetStore(storage_root=storage_root)

        batch_result = BatchResult(
            total_contracts=2,
            results=[
                ContractResult(symbol="AAPL", sec_type="STK", bar_size="5 mins", status="success", bars_downloaded=78),
                ContractResult(symbol="GOOG", sec_type="STK", bar_size="5 mins", status="success", bars_downloaded=78),
            ],
        )

        # Act: first normalize raises, second succeeds
        with patch("src.data.historical.download_service.DataNormalizer") as mock_norm_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.side_effect = [
                RuntimeError("contiguity verification failed"),
                NormalizationResult(True, 2, 2),
            ]
            mock_norm_cls.return_value = mock_normalizer

            # Should NOT raise — exception is caught internally
            service._post_download_normalize(
                client=mock_client,
                specs=[spec_a, spec_b],
                bar_size="5 mins",
                metadata=real_metadata,
                store=real_store,
                result=batch_result,
            )

            # Assert: both normalize calls were attempted
            assert mock_normalizer.normalize.call_count == 2

        real_metadata.close()

    def test_post_download_full_pipeline_with_real_normalization(
        self,
        tmp_path: Path,
    ) -> None:
        """Full integration: mock client → real schedule persist → real normalizer → real Parquet.

        Stores synthetic data with gaps, mocks ContractDetails to provide
        trading schedule, then verifies the real normalizer fills gaps and
        persists gap records.

        Requirement Trace: Req 1.1, 7.1, 7.5
        """
        from unittest.mock import MagicMock

        from src.core.config import IBKRConfig
        from src.core.request_ids import RequestIdDispenser
        from src.data.historical.download_service import StandaloneDownloadService
        from src.data.historical.models import BatchResult, ContractResult

        # Setup real infrastructure
        storage_root = tmp_path / "data"
        storage_root.mkdir()
        metadata_path = tmp_path / "metadata.sqlite"
        live_state_path = tmp_path / "live_state.sqlite"
        live_state_path.touch()

        ibkr_config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            heartbeat_timeout_sec=10,
            outbound_msg_rate_limit=50,
            trading_mode="paper",
        )
        dispenser = RequestIdDispenser()
        service = StandaloneDownloadService(
            ibkr_config=ibkr_config,
            storage_root=storage_root,
            metadata_db_path=metadata_path,
            live_state_db_path=live_state_path,
            request_id_dispenser=dispenser,
        )

        # Pre-populate Parquet with synthetic data that has gaps
        real_store = ParquetStore(storage_root=storage_root)
        real_metadata = MetadataIndex(db_path=metadata_path)

        gaps = [_utc_dt(2024, 1, 2, 15, 30), _utc_dt(2024, 1, 2, 15, 35)]
        df = _build_5min_dataframe(_SESSIONS, gaps_to_remove=gaps)
        real_store.write(df, "AAPL", "STK", "5 mins")

        # Mock spec
        spec = MagicMock()
        spec.symbol = "AAPL"
        spec.sec_type = "STK"
        spec.exchange = "SMART"
        spec.currency = "USD"
        spec.primary_exchange = "NASDAQ"

        # Mock ContractDetails — provides realistic trading hours
        trading_hours_str = _build_trading_hours_str(_SESSIONS, _TIMEZONE)
        mock_details = MagicMock()
        mock_details.tradingHours = trading_hours_str
        mock_details.liquidHours = trading_hours_str
        mock_details.timeZoneId = "US/Eastern"

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = [mock_details]

        batch_result = BatchResult(
            total_contracts=1,
            results=[
                ContractResult(
                    symbol="AAPL", sec_type="STK", bar_size="5 mins", status="success", bars_downloaded=len(df)
                )
            ],
        )

        # Act: invoke with REAL normalizer (no patching DataNormalizer)
        service._post_download_normalize(
            client=mock_client,
            specs=[spec],
            bar_size="5 mins",
            metadata=real_metadata,
            store=real_store,
            result=batch_result,
        )

        # Assert: trading schedule persisted
        schedule = real_metadata.get_trading_schedule("AAPL", "STK", "SMART", "USD")
        assert schedule is not None
        assert schedule[2] == "US/Eastern"

        # Assert: normalization occurred — gaps filled in Parquet
        normalized_df = real_store.read("AAPL", "STK", "5 mins")
        assert normalized_df is not None
        assert len(normalized_df) == len(df) + 2  # 2 placeholders inserted

        # Assert: gap records written to MetadataIndex
        gap_records = real_metadata.get_data_gaps("AAPL", "STK", "5 mins")
        assert len(gap_records) == 2

        # Assert: placeholder bars have correct values
        for gap_ts in gaps:
            row = normalized_df.loc[pd.Timestamp(gap_ts)]
            assert row["volume"] == 0.0

        real_metadata.close()


# ---------------------------------------------------------------------------
# CLI normalize integration tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestCLINormalize:
    """Integration tests for `research.py normalize` CLI invocation via subprocess.

    Tests invoke the actual research.py script as a subprocess with pre-populated
    Parquet data and MetadataIndex to verify the full CLI pipeline end-to-end.

    Verify offline:
        pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "cli_normalize"

    Requirement Trace: Req 8
    """

    @staticmethod
    def _write_config(config_dir: Path, storage_root: Path) -> Path:
        """Write a minimal config.yaml pointing to the given storage_root."""
        config_data = {
            "ibkr": {
                "host": "127.0.0.1",
                "port": 7497,
                "client_id_live": 1,
                "client_id_paper": 2,
                "heartbeat_timeout_sec": 10,
                "outbound_msg_rate_limit": 50,
                "trading_mode": "paper",
            },
            "storage": {
                "historical_data_path": str(storage_root),
                "strategy_registry_db": str(config_dir / "registry.sqlite"),
                "live_state_db": str(config_dir / "live_state.sqlite"),
                "audit_db": str(config_dir / "audit.sqlite"),
                "log_dir": str(config_dir / "logs"),
            },
            "risk": {
                "kill_switch_max_drawdown_pct": 5.0,
                "drawdown_reference": "high_water_mark",
                "daily_drawdown_reference": "session_start",
                "max_position_size_usd": 50000,
                "daily_loss_limit_usd": 10000,
                "per_strategy_max_notional_usd": 25000,
                "per_strategy_max_contracts": 100,
                "concentration_limit_pct": 30.0,
                "margin_excess_liquidity_floor_usd": 5000,
                "gap_scenario_action": "flatten_and_halt",
                "reconciliation_policy": "halt_and_alert",
            },
            "capital": {
                "allocation_model": "weighted",
                "strategy_weights": {},
                "reservation_mode": "hard",
            },
            "backtest": {
                "default_slippage_bps": 2,
                "transaction_cost_model": "tiered",
                "oos_split_ratio": 0.3,
                "data_split_method": "temporal",
                "transaction_costs": {},
            },
            "llm": {
                "provider": "generic",
                "model": "",
                "api_key_env_var": "LLM_API_KEY",
                "max_refinement_iterations": 3,
            },
            "strategy": {
                "computation_time_budget_ms": 100,
                "budget_violation_warn_threshold": 1,
                "budget_violation_disable_threshold": 3,
            },
            "drift": {
                "rolling_window_days": 30,
                "evaluation_frequency": "end_of_session",
                "sigma_warn": 1.5,
                "sigma_pause": 2.0,
                "sigma_flatten": 3.0,
            },
            "logging": {
                "level": "DEBUG",
                "retention_days": 90,
                "rotate_max_mb": 50,
            },
            "notifications": {
                "telegram_bot_token_env_var": "TELEGRAM_BOT_TOKEN",
                "telegram_chat_id": "",
                "critical_events": [],
            },
            "shutdown": {
                "mode": "full",
                "leave_orders_on_exchange": True,
            },
            "execution": {
                "lifecycle_policy": "market_close",
                "time_bound_default_seconds": 30,
            },
            "data": {
                "base_bar_interval": "5 mins",
                "aggregation_targets": [],
            },
        }
        config_path = config_dir / "config.yaml"
        config_path.write_text(
            __import__("yaml").dump(config_data, default_flow_style=False),
            encoding="utf-8",
        )
        return config_path

    @staticmethod
    def _setup_test_data(
        storage_root: Path,
        symbol: str = "AAPL",
        with_gaps: bool = True,
    ) -> None:
        """Pre-populate Parquet and MetadataIndex with test data.

        Creates a 5-min bar dataset spanning 2 sessions. If with_gaps=True,
        removes 3 bars to create known structural gaps.
        """
        store = ParquetStore(storage_root=storage_root)
        metadata = MetadataIndex(db_path=storage_root / "metadata.sqlite")

        sessions = [
            (_utc_dt(2024, 1, 2, 14, 30), _utc_dt(2024, 1, 2, 21, 0)),
            (_utc_dt(2024, 1, 3, 14, 30), _utc_dt(2024, 1, 3, 21, 0)),
        ]

        gaps = None
        if with_gaps:
            gaps = [
                _utc_dt(2024, 1, 2, 15, 0),
                _utc_dt(2024, 1, 2, 15, 5),
                _utc_dt(2024, 1, 3, 17, 0),
            ]

        df = _build_5min_dataframe(sessions, gaps_to_remove=gaps)
        store.write(df, symbol, "STK", "5 mins")

        # Persist trading schedule
        trading_hours_str = _build_trading_hours_str(sessions, "US/Eastern")
        metadata.upsert_trading_schedule(
            symbol=symbol,
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            trading_hours=trading_hours_str,
            liquid_hours=trading_hours_str,
            timezone_id="US/Eastern",
        )
        metadata.close()

    def test_cli_normalize_exit_code_0_on_success(self, tmp_path: Path) -> None:
        """research.py normalize exits with code 0 when normalization succeeds.

        Requirement Trace: Req 8.2, 8.5
        """
        import subprocess
        import sys

        storage_root = tmp_path / "data"
        storage_root.mkdir()
        config_path = self._write_config(tmp_path, storage_root)
        self._setup_test_data(storage_root, "AAPL", with_gaps=True)

        result = subprocess.run(
            [
                sys.executable,
                "research.py",
                "--config",
                str(config_path),
                "normalize",
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        assert result.returncode == 0, f"stdout: {result.stdout}\nstderr: {result.stderr}"

    def test_cli_normalize_parquet_modified_with_contiguous_index(self, tmp_path: Path) -> None:
        """After CLI normalize, Parquet file has contiguous DatetimeIndex.

        Requirement Trace: Req 4.6, 4.7
        """
        import subprocess
        import sys

        storage_root = tmp_path / "data"
        storage_root.mkdir()
        config_path = self._write_config(tmp_path, storage_root)
        self._setup_test_data(storage_root, "AAPL", with_gaps=True)

        subprocess.run(
            [
                sys.executable,
                "research.py",
                "--config",
                str(config_path),
                "normalize",
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        # Read the normalized Parquet
        store = ParquetStore(storage_root=storage_root)
        df = store.read("AAPL", "STK", "5 mins")
        assert df is not None

        # Verify contiguity: generate expected timestamps and check
        sessions = [
            (_utc_dt(2024, 1, 2, 14, 30), _utc_dt(2024, 1, 2, 21, 0)),
            (_utc_dt(2024, 1, 3, 14, 30), _utc_dt(2024, 1, 3, 21, 0)),
        ]
        bar_period = timedelta(minutes=5)
        expected: list[datetime] = []
        for start, end in sessions:
            current = start
            while current < end:
                expected.append(current)
                current += bar_period

        expected_index = pd.DatetimeIndex(sorted(expected), tz="UTC")
        missing = expected_index.difference(df.index)
        assert len(missing) == 0, f"Missing timestamps: {missing.tolist()}"

    def test_cli_normalize_gap_records_in_metadata(self, tmp_path: Path) -> None:
        """After CLI normalize, data_gaps table contains detected gap records.

        Requirement Trace: Req 5.1
        """
        import subprocess
        import sys

        storage_root = tmp_path / "data"
        storage_root.mkdir()
        config_path = self._write_config(tmp_path, storage_root)
        self._setup_test_data(storage_root, "AAPL", with_gaps=True)

        subprocess.run(
            [
                sys.executable,
                "research.py",
                "--config",
                str(config_path),
                "normalize",
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        # Query gap records from MetadataIndex
        metadata = MetadataIndex(db_path=storage_root / "metadata.sqlite")
        gap_records = metadata.get_data_gaps("AAPL", "STK", "5 mins")
        assert len(gap_records) == 3
        metadata.close()

    def test_cli_normalize_exit_code_1_when_start_after_end(self, tmp_path: Path) -> None:
        """research.py normalize exits with code 1 when --start > --end.

        Requirement Trace: Req 8.6
        """
        import subprocess
        import sys

        storage_root = tmp_path / "data"
        storage_root.mkdir()
        config_path = self._write_config(tmp_path, storage_root)
        self._setup_test_data(storage_root, "AAPL", with_gaps=True)

        result = subprocess.run(
            [
                sys.executable,
                "research.py",
                "--config",
                str(config_path),
                "normalize",
                "--symbols",
                "AAPL",
                "--bar-size",
                "5 mins",
                "--start",
                "20240201",
                "--end",
                "20240101",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        assert result.returncode == 1

    def test_cli_normalize_missing_data_logs_warning_continues(self, tmp_path: Path) -> None:
        """Symbols with no Parquet data are skipped (exit 0), not errored.

        Requirement Trace: Req 8.4
        """
        import subprocess
        import sys

        storage_root = tmp_path / "data"
        storage_root.mkdir()
        config_path = self._write_config(tmp_path, storage_root)
        # Only set up AAPL data — MSFT has no Parquet
        self._setup_test_data(storage_root, "AAPL", with_gaps=True)

        result = subprocess.run(
            [
                sys.executable,
                "research.py",
                "--config",
                str(config_path),
                "normalize",
                "--symbols",
                "AAPL,MSFT",
                "--bar-size",
                "5 mins",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        # MSFT has no data → gracefully skipped, AAPL succeeds → exit 0
        assert result.returncode == 0

    def test_cli_normalize_multiple_symbols_independent_processing(self, tmp_path: Path) -> None:
        """Each symbol is processed independently — one failure does not block others.

        Requirement Trace: Req 8.5
        """
        import subprocess
        import sys

        storage_root = tmp_path / "data"
        storage_root.mkdir()
        config_path = self._write_config(tmp_path, storage_root)
        # Set up both symbols with gaps
        self._setup_test_data(storage_root, "AAPL", with_gaps=True)
        self._setup_test_data(storage_root, "GOOG", with_gaps=True)

        result = subprocess.run(
            [
                sys.executable,
                "research.py",
                "--config",
                str(config_path),
                "normalize",
                "--symbols",
                "AAPL,GOOG",
                "--bar-size",
                "5 mins",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        assert result.returncode == 0

        # Both should be normalized
        store = ParquetStore(storage_root=storage_root)
        df_aapl = store.read("AAPL", "STK", "5 mins")
        df_goog = store.read("GOOG", "STK", "5 mins")
        assert df_aapl is not None
        assert df_goog is not None
        # Original had 156-3=153 bars, now should have 156 (78 bars per session x 2)
        assert len(df_aapl) == 156
        assert len(df_goog) == 156


# ---------------------------------------------------------------------------
# Performance benchmark tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.slow
class TestPerformanceBenchmark:
    """Performance benchmark for DataNormalizer on large datasets.

    Generates a ~500,000-row synthetic DataFrame (approximately 5 years of
    5-minute bars) with ~5% randomly removed bars, then times the full
    normalize() execution.

    NFR-1 requirement: normalization of 500K rows must complete in < 10 seconds.

    Verify offline:
        pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "performance"

    Requirement Trace: NFR-1
    """

    @staticmethod
    def _generate_large_dataset(
        num_sessions: int,
        gap_pct: float = 0.05,
        seed: int = 42,
    ) -> tuple[pd.DataFrame, list[tuple[datetime, datetime]]]:
        """Generate a large OHLCV dataset with controlled random gaps.

        Parameters
        ----------
        num_sessions : int
            Number of trading sessions to generate (each is 6.5h = 78 bars).
        gap_pct : float
            Fraction of bars to randomly remove as gaps (0.0 to 1.0).
        seed : int
            Random seed for reproducibility.

        Returns
        -------
        tuple[pd.DataFrame, list[tuple[datetime, datetime]]]
            The DataFrame with gaps removed, and the sessions used.
        """
        import numpy as np

        rng = np.random.default_rng(seed)

        bar_period = timedelta(minutes=5)
        session_duration = timedelta(hours=6, minutes=30)

        # Generate sessions starting from 2019-01-02 (skip weekends naively
        # by just generating consecutive trading days — precision not critical
        # for a performance test, just need the volume of data)
        sessions: list[tuple[datetime, datetime]] = []
        base_date = _utc_dt(2019, 1, 2, 14, 30)  # 09:30 ET = 14:30 UTC (EST)

        day_offset = 0
        for _ in range(num_sessions):
            # Skip weekends (Saturday=5, Sunday=6)
            while True:
                candidate = base_date + timedelta(days=day_offset)
                if candidate.weekday() < 5:
                    break
                day_offset += 1

            session_start = base_date + timedelta(days=day_offset)
            session_end = session_start + session_duration
            sessions.append((session_start, session_end))
            day_offset += 1

        # Generate all timestamps
        all_timestamps: list[datetime] = []
        for start, end in sessions:
            current = start
            while current < end:
                all_timestamps.append(current)
                current += bar_period

        total_bars = len(all_timestamps)

        # Remove ~gap_pct of bars randomly (but never the first or last bar
        # to keep df_min/df_max spanning the full range)
        num_to_remove = int(total_bars * gap_pct)
        # Indices to remove: exclude first and last
        removable_indices = rng.choice(
            range(1, total_bars - 1),
            size=min(num_to_remove, total_bars - 2),
            replace=False,
        )
        remove_set = set(removable_indices)

        kept_timestamps = [ts for i, ts in enumerate(all_timestamps) if i not in remove_set]

        # Generate deterministic OHLCV data
        n = len(kept_timestamps)
        base_prices = 150.0 + np.cumsum(rng.normal(0, 0.1, size=n))

        data = {
            "open": base_prices.tolist(),
            "high": (base_prices + rng.uniform(0, 2, size=n)).tolist(),
            "low": (base_prices - rng.uniform(0, 2, size=n)).tolist(),
            "close": (base_prices + rng.normal(0, 0.5, size=n)).tolist(),
            "volume": rng.uniform(100, 10000, size=n).tolist(),
        }

        index = pd.DatetimeIndex(kept_timestamps, tz="UTC")
        index.name = "timestamp"
        df = pd.DataFrame(data, index=index)

        return df, sessions

    def test_performance_500k_rows_under_10_seconds(self, tmp_path: Path) -> None:
        """Normalization of ~500K rows with ~5% gaps completes in < 10 seconds.

        Generates approximately 500,000 bars (6,410 sessions x 78 bars/session)
        with ~5% randomly removed, then times the full normalize() call.

        Requirement Trace: NFR-1
        """
        import time

        # 500,000 / 78 bars per session = ~6,410 sessions needed
        num_sessions = 6410
        df, sessions = self._generate_large_dataset(num_sessions, gap_pct=0.05, seed=42)

        # Verify we have approximately the right scale
        assert len(df) > 450_000, f"Expected ~475K rows, got {len(df)}"

        # Setup storage
        storage_root = tmp_path / "data"
        storage_root.mkdir()
        store = ParquetStore(storage_root=storage_root)
        metadata = MetadataIndex(db_path=tmp_path / "metadata.sqlite")

        # Write data to Parquet
        store.write(df, "PERF", "STK", "5 mins")

        # Persist trading schedule
        trading_hours_str = _build_trading_hours_str(sessions, "US/Eastern")
        metadata.upsert_trading_schedule(
            symbol="PERF",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            trading_hours=trading_hours_str,
            liquid_hours=trading_hours_str,
            timezone_id="US/Eastern",
        )

        # Create normalizer
        normalizer = DataNormalizer(store=store, metadata=metadata)

        # Time the normalization
        start_time = time.perf_counter()
        result = normalizer.normalize("PERF", "STK", "SMART", "USD", "5 mins")
        elapsed = time.perf_counter() - start_time

        # Assert performance requirement
        assert elapsed < 10.0, (
            f"Normalization took {elapsed:.2f}s — exceeds 10s NFR-1 budget. "
            f"gaps_detected={result.gaps_detected}, placeholders_inserted={result.placeholders_inserted}"
        )

        # Assert correctness
        assert result.success is True
        assert result.gaps_detected > 0
        assert result.placeholders_inserted > 0

        metadata.close()

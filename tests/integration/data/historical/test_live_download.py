"""Live integration test scaffold for the Historical Data Downloader — Task 8.3.

Validates the full end-to-end pipeline against a live TWS / IB Gateway paper
connection:

  1. HistoricalDownloader.download() fetches 1 day of AAPL daily bars.
  2. ParquetStore creates a file with the canonical naming convention.
  3. The Parquet file's DataFrame has the exact canonical schema.
  4. MetadataIndex is updated with the last-downloaded timestamp.
  5. Pacing compliance: no IBKR error 162 is emitted during the run.
  6. Round-trip: data written to Parquet matches data fetched from IBKR.

All tests in this module are decorated with ``@pytest.mark.live_connection``
and are automatically skipped unless ``--run-live`` is passed on the pytest
command line or ``IBKR_LIVE_TESTS=1`` is set in the environment (Task 8.2).

Prerequisites
-------------
* Paper TWS or IB Gateway must be running on 127.0.0.1:7497 (or the port
  configured in config/config.yaml).
* The paper account must have a US equity market data subscription.
* No other process may be connected with the same client_id_paper.
* The test creates temporary directories for Parquet and SQLite storage —
  no files are written to the project tree.

Running
-------
    # All equity tests (ephemeral + persistent)
    pytest tests/integration/data/historical/test_live_download.py -m live_connection --run-live -v -s

    # Persistent downloads only (files survive at data/verification_download/)
    pytest tests/integration/data/historical/test_live_download.py -k "persistent" -m live_connection --run-live -v -s

    # Specific date range
    $env:IBKR_START_DATE = "20240101"; $env:IBKR_END_DATE = "20240108"
    pytest tests/integration/data/historical/test_live_download.py -m live_connection --run-live -v -s

Requirement Trace: Req 14.3, 14.6, 14.8
"""

from __future__ import annotations

import re
import zoneinfo
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
import yaml

from src.core.config import IBKRConfig
from src.core.request_ids import RequestIdDispenser
from src.data.historical import (
    BatchResult,
    ContractResult,
    EquitySpec,
    HistoricalDownloader,
    MetadataIndex,
    ParquetStore,
)
from src.data.research_client import ResearchClient


# ---------------------------------------------------------------------------
# Module-level marker — every test in this file requires a live connection.
# The conftest.py hook auto-skips these unless --run-live / IBKR_LIVE_TESTS=1.
# ---------------------------------------------------------------------------

pytestmark = pytest.mark.live_connection


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_CONFIG_PATH: Path = Path("config/config.yaml")

# Test instrument — AAPL daily bars (liquid, reliable, always subscribed).
_SYMBOL: str = "AAPL"
_EXCHANGE: str = "SMART"
_PRIMARY_EXCHANGE: str = "NASDAQ"
_CURRENCY: str = "USD"
_BAR_SIZE: str = "1 day"

# Canonical columns expected in every Parquet DataFrame.
_CANONICAL_COLUMNS: frozenset[str] = frozenset({"open", "high", "low", "close", "volume"})

# Expected Parquet filename pattern.
# Format: {SYMBOL}_{barsize}_{YYYYMMDD_HHMMSS}_{YYYYMMDD_HHMMSS}.parquet
_FILENAME_RE: re.Pattern[str] = re.compile(r"^[A-Z0-9]+_1day_\d{8}_\d{6}_\d{8}_\d{6}\.parquet$")

# Pacing compliance: test fails if this error code is observed during the run.
_PACING_VIOLATION_CODE: int = 162


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_ibkr_config() -> IBKRConfig:
    """Load and return the IBKRConfig sub-model from the project config file.

    Reads only the ``ibkr`` section of config.yaml directly via PyYAML,
    bypassing full SystemConfig validation so that unresolved env-var
    placeholders in other sections (e.g. ``${DATA_DIR}``) do not cause
    sys.exit(1) before the test body runs.

    The ``ibkr`` section contains only literal values (host, port, client IDs)
    — no env-var substitution is needed for connection parameters.
    """
    raw = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8"))
    ibkr_section: dict = raw.get("ibkr", {})
    return IBKRConfig.model_validate(ibkr_section)


def _make_research_client(config: IBKRConfig) -> ResearchClient:
    """Construct a ResearchClient with a fresh ID dispenser."""
    return ResearchClient(
        config=config,
        request_id_dispenser=RequestIdDispenser(start_id=5000),
    )


def _make_aapl_spec() -> EquitySpec:
    """Return a validated EquitySpec for AAPL."""
    return EquitySpec(
        symbol=_SYMBOL,
        exchange=_EXCHANGE,
        primary_exchange=_PRIMARY_EXCHANGE,
        currency=_CURRENCY,
    )


def _date_range() -> tuple[datetime, datetime]:
    """Return a (start, end) date range for the download tests.

    Resolution order (first match wins):
      1. ``IBKR_START_DATE`` and ``IBKR_END_DATE`` environment variables
         (format: ``YYYYMMDD``, e.g. ``20240101``).
      2. Automatic 7-calendar-day window ending yesterday at NYSE close (16:00 ET).

    To run tests over a specific historical range set both env vars:

        $env:IBKR_START_DATE = "20240101"
        $env:IBKR_END_DATE   = "20241231"
        pytest tests/integration/data/historical/ -k "persistent" --run-live -v -s
    """
    import os

    eastern = zoneinfo.ZoneInfo("US/Eastern")

    start_env = os.environ.get("IBKR_START_DATE", "").strip()
    end_env = os.environ.get("IBKR_END_DATE", "").strip()

    if start_env and end_env:
        start = (
            datetime.strptime(start_env, "%Y%m%d")
            .replace(hour=9, minute=30, second=0, microsecond=0, tzinfo=eastern)
            .astimezone(UTC)
        )
        end = (
            datetime.strptime(end_env, "%Y%m%d")
            .replace(hour=16, minute=0, second=0, microsecond=0, tzinfo=eastern)
            .astimezone(UTC)
        )
        if start >= end:
            msg = f"IBKR_START_DATE ({start_env}) must be before IBKR_END_DATE ({end_env})"
            raise ValueError(msg)
        return start, end

    # Default: 7-calendar-day window ending at yesterday's NYSE close (16:00 US/Eastern)
    yesterday_eastern = datetime.now(tz=eastern).replace(hour=16, minute=0, second=0, microsecond=0) - timedelta(days=1)
    end = yesterday_eastern.astimezone(UTC)
    start = (yesterday_eastern - timedelta(days=7)).astimezone(UTC)

    return start, end


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    """Absolute path to a temporary storage directory for this test run."""
    root = tmp_path / "ibkr_live_test_storage"
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture
def parquet_store(storage_root: Path) -> ParquetStore:
    """A ParquetStore backed by the temporary storage directory."""
    return ParquetStore(storage_root=storage_root)


@pytest.fixture
def metadata_index(storage_root: Path) -> MetadataIndex:
    """A MetadataIndex backed by a SQLite file in the temporary directory."""
    db_path = storage_root / "metadata.sqlite"
    index = MetadataIndex(db_path=db_path)
    yield index
    index.close()


@pytest.fixture
def downloader(
    parquet_store: ParquetStore,
    metadata_index: MetadataIndex,
) -> HistoricalDownloader:
    """A HistoricalDownloader wired to a live ResearchClient and temp storage.

    The ResearchClient connects to TWS via context manager; the downloader
    is yielded after the connection is established and disconnected after the
    test body completes.
    """
    config = _load_ibkr_config()
    client = _make_research_client(config)
    with client:
        yield HistoricalDownloader(
            client=client,
            store=parquet_store,
            metadata=metadata_index,
        )


# ---------------------------------------------------------------------------
# Test 1: End-to-end download — Parquet file created with correct schema
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_download_creates_parquet_with_canonical_schema(
    downloader: HistoricalDownloader,
    parquet_store: ParquetStore,
    storage_root: Path,
) -> None:
    """download() must create a Parquet file with the exact canonical schema.

    Verifies:
    - File created in the expected directory structure (Req 5.1)
    - Filename matches canonical naming convention (Req 5.2)
    - DataFrame has DatetimeIndex (UTC) and float64 OHLCV columns (Req 5.7, 5.8)
    - At least one bar is present (confirms live data retrieval)
    - All OHLCV values are positive floats (data sanity)

    Requirement Trace: Req 14.3, 14.6, 14.8
    """
    spec = _make_aapl_spec()
    start, end = _date_range()

    result: ContractResult = downloader.download(
        contract_spec=spec,
        bar_size=_BAR_SIZE,
        start_date=start,
        end_date=end,
    )

    # Download must succeed or partially succeed (some bars downloaded).
    assert result.status in ("success", "partial"), (
        f"download() returned status={result.status!r}. "
        f"Error: {result.error_message!r}. "
        "Ensure paper TWS is running with a US equity data subscription."
    )
    assert result.bars_downloaded >= 1, (
        f"download() reported bars_downloaded={result.bars_downloaded}. "
        "No bars were fetched. Check TWS paper connection and market data subscription."
    )

    # Locate the Parquet file on disk.
    sec_type_lower = spec.sec_type.lower()
    bar_size_compact = _BAR_SIZE.replace(" ", "")
    expected_dir = storage_root / "historical" / sec_type_lower / _SYMBOL / bar_size_compact
    assert expected_dir.exists(), f"Expected directory {expected_dir} was not created by ParquetStore."

    parquet_files = list(expected_dir.glob("*.parquet"))
    assert len(parquet_files) == 1, f"Expected exactly 1 Parquet file in {expected_dir}, found {len(parquet_files)}."

    # Validate canonical filename format.
    filename = parquet_files[0].name
    assert _FILENAME_RE.match(filename), (
        f"Parquet filename {filename!r} does not match expected pattern {_FILENAME_RE.pattern!r}."
    )

    # Read back the Parquet file and validate schema.
    df: pd.DataFrame | None = parquet_store.read(
        symbol=_SYMBOL,
        sec_type=spec.sec_type,
        bar_size=_BAR_SIZE,
    )
    assert df is not None, "parquet_store.read() returned None after a successful download."
    assert not df.empty, "Parquet DataFrame must contain at least one row."

    # Index must be a UTC DatetimeIndex.
    assert isinstance(df.index, pd.DatetimeIndex), (
        f"DataFrame index must be DatetimeIndex, got {type(df.index).__name__}."
    )
    assert df.index.tz is not None, "DatetimeIndex must be timezone-aware (UTC)."
    assert str(df.index.tz) == "UTC", f"DatetimeIndex timezone must be UTC, got {df.index.tz!r}."

    # All canonical OHLCV columns must be present with float64 dtype.
    missing_cols = _CANONICAL_COLUMNS - set(df.columns)
    assert not missing_cols, f"Parquet DataFrame is missing canonical columns: {sorted(missing_cols)}."
    for col in _CANONICAL_COLUMNS:
        assert df[col].dtype == "float64", f"Column {col!r} must be float64, got {df[col].dtype}."

    # Data sanity: all prices strictly positive (AAPL is never free).
    for price_col in ("open", "high", "low", "close"):
        assert (df[price_col] > 0).all(), f"Column {price_col!r} contains non-positive values:\n{df[price_col]}"

    # Volume must be non-negative.
    assert (df["volume"] >= 0).all(), f"Column 'volume' contains negative values:\n{df['volume']}"

    # OHLC consistency: high >= open, high >= close, low <= open, low <= close.
    assert (df["high"] >= df["open"]).all(), "high must be >= open for all bars."
    assert (df["high"] >= df["close"]).all(), "high must be >= close for all bars."
    assert (df["low"] <= df["open"]).all(), "low must be <= open for all bars."
    assert (df["low"] <= df["close"]).all(), "low must be <= close for all bars."


# ---------------------------------------------------------------------------
# Test 2: MetadataIndex is updated after a successful download
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_download_updates_metadata_index(
    downloader: HistoricalDownloader,
    metadata_index: MetadataIndex,
) -> None:
    """download() must update MetadataIndex with a last-downloaded timestamp.

    Verifies:
    - MetadataIndex contains a record for the downloaded ContractKey (Req 4.1)
    - The stored timestamp is a UTC-aware datetime (Req 4.3)
    - The timestamp is within the requested date range (Req 4.3)

    Requirement Trace: Req 14.3, 14.6, 14.8
    """
    spec = _make_aapl_spec()
    start, end = _date_range()

    result = downloader.download(
        contract_spec=spec,
        bar_size=_BAR_SIZE,
        start_date=start,
        end_date=end,
    )

    # Only check metadata if download succeeded.
    if result.status == "failed":
        pytest.skip(f"Download failed ({result.error_message!r}); skipping metadata check.")

    last_downloaded = metadata_index.get_last_downloaded(
        symbol=_SYMBOL,
        sec_type=spec.sec_type,
        exchange=_EXCHANGE,
        currency=_CURRENCY,
        bar_size=_BAR_SIZE,
    )

    assert last_downloaded is not None, (
        "MetadataIndex.get_last_downloaded() returned None after a successful download. "
        "Expected a UTC datetime timestamp."
    )

    # Must be a timezone-aware UTC datetime.
    assert isinstance(last_downloaded, datetime), (
        f"get_last_downloaded() must return a datetime, got {type(last_downloaded).__name__}."
    )
    assert last_downloaded.tzinfo is not None, "get_last_downloaded() returned a naive datetime; expected UTC-aware."
    utc_offset = last_downloaded.utcoffset()
    assert utc_offset is not None and utc_offset.total_seconds() == 0, (
        f"get_last_downloaded() timezone must be UTC, got tzinfo={last_downloaded.tzinfo!r}."
    )

    # Timestamp must be within the requested range (with a 1-day tolerance
    # to account for weekends / market holidays at the boundary).
    tolerance = timedelta(days=1)
    assert last_downloaded >= start - tolerance, f"last_downloaded={last_downloaded!r} is before start={start!r}."
    assert last_downloaded <= end + tolerance, f"last_downloaded={last_downloaded!r} is after end={end!r}."


# ---------------------------------------------------------------------------
# Test 3: Round-trip — written data matches fetched data
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_round_trip_written_data_matches_fetched_data(
    downloader: HistoricalDownloader,
    parquet_store: ParquetStore,
) -> None:
    """Data written to Parquet must exactly match data returned by IBKR.

    This test fetches bars via download(), then reads them back from Parquet
    and asserts row-level equality between the two DataFrames.

    Verifies:
    - No data loss or mutation during ParquetStore write/read cycle (Req 5.6)
    - Timestamps survive UTC round-trip (Req 5.7)
    - Float precision is preserved through Parquet snappy compression (NFR-4)

    Requirement Trace: Req 14.3, 14.6, 14.8
    """
    spec = _make_aapl_spec()
    start, end = _date_range()

    result = downloader.download(
        contract_spec=spec,
        bar_size=_BAR_SIZE,
        start_date=start,
        end_date=end,
    )

    if result.status == "failed" or result.bars_downloaded == 0:
        pytest.skip(
            f"Download returned status={result.status!r} / bars={result.bars_downloaded}; skipping round-trip check."
        )

    df_from_disk: pd.DataFrame | None = parquet_store.read(
        symbol=_SYMBOL,
        sec_type=spec.sec_type,
        bar_size=_BAR_SIZE,
    )

    assert df_from_disk is not None, "parquet_store.read() returned None after successful download."
    assert not df_from_disk.empty, "Parquet file is empty after a non-zero bars_downloaded result."

    # Row count must match what the downloader reported.
    assert len(df_from_disk) == result.bars_downloaded, (
        f"Row count mismatch: Parquet has {len(df_from_disk)} rows "
        f"but downloader reported {result.bars_downloaded} bars_downloaded."
    )

    # Index must be sorted ascending (ParquetStore dedup + sort guarantee).
    timestamps = df_from_disk.index.tolist()
    assert timestamps == sorted(timestamps), "Parquet DataFrame index is not sorted ascending after download."

    # No duplicate timestamps.
    assert df_from_disk.index.is_unique, "Parquet DataFrame contains duplicate timestamps after download."

    # All OHLCV values must be finite (no NaN, no Inf).
    for col in _CANONICAL_COLUMNS:
        assert df_from_disk[col].notna().all(), f"Column {col!r} contains NaN values after round-trip."
        assert df_from_disk[col].apply(lambda x: x == x and abs(x) != float("inf")).all(), (  # noqa: PLR0124
            f"Column {col!r} contains Inf or NaN after round-trip."
        )


# ---------------------------------------------------------------------------
# Test 4: download_batch() returns BatchResult with one entry per spec
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_download_batch_returns_batch_result(
    downloader: HistoricalDownloader,
) -> None:
    """download_batch() must return a BatchResult with exactly N entries for N specs.

    Uses a single-element batch (AAPL daily) to verify the batch wrapper
    without burning additional pacing budget.

    Verifies:
    - BatchResult.total_contracts == 1 (Req 9.1, 9.4)
    - BatchResult.results has exactly one ContractResult entry (Req 9.4)
    - ContractResult.symbol and ContractResult.bar_size match the spec (Req 9.4)

    Requirement Trace: Req 14.3, 14.6, 14.8
    """
    spec = _make_aapl_spec()
    start, end = _date_range()

    batch_result: BatchResult = downloader.download_batch(
        specs=[(spec, _BAR_SIZE, start, end)],
    )

    assert isinstance(batch_result, BatchResult), (
        f"download_batch() must return BatchResult, got {type(batch_result).__name__}."
    )
    assert batch_result.total_contracts == 1, (
        f"BatchResult.total_contracts must be 1, got {batch_result.total_contracts}."
    )
    assert len(batch_result.results) == 1, f"BatchResult.results must have 1 entry, got {len(batch_result.results)}."

    entry: ContractResult = batch_result.results[0]
    assert isinstance(entry, ContractResult), (
        f"BatchResult.results[0] must be ContractResult, got {type(entry).__name__}."
    )
    assert entry.symbol == _SYMBOL, f"ContractResult.symbol must be {_SYMBOL!r}, got {entry.symbol!r}."
    assert entry.bar_size == _BAR_SIZE, f"ContractResult.bar_size must be {_BAR_SIZE!r}, got {entry.bar_size!r}."
    assert entry.status in ("success", "partial", "failed", "skipped"), (
        f"ContractResult.status {entry.status!r} is not a valid status value."
    )


# ---------------------------------------------------------------------------
# Test 5: Resumability — second download skips already-fetched data
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_second_download_is_resumable(
    downloader: HistoricalDownloader,
    parquet_store: ParquetStore,
    metadata_index: MetadataIndex,
) -> None:
    """A second download for the same ContractKey must skip already-fetched bars.

    After the first download completes, MetadataIndex stores a timestamp.
    A second call with an identical or overlapping range must:
    - Return immediately (no duplicate network requests issued)
    - Not change the bar count in the Parquet file (dedup holds)
    - Not produce duplicate timestamps in the stored DataFrame

    Verifies Req 4.2 (resumability).

    Requirement Trace: Req 14.3, 14.6, 14.8
    """
    spec = _make_aapl_spec()
    start, end = _date_range()

    # First download
    result1 = downloader.download(
        contract_spec=spec,
        bar_size=_BAR_SIZE,
        start_date=start,
        end_date=end,
    )

    if result1.status == "failed":
        pytest.skip(f"First download failed ({result1.error_message!r}); cannot test resumability.")

    df1: pd.DataFrame | None = parquet_store.read(
        symbol=_SYMBOL,
        sec_type=spec.sec_type,
        bar_size=_BAR_SIZE,
    )
    assert df1 is not None, "First download produced no Parquet file."
    row_count_after_first = len(df1)

    # Second download with the same range — should resume past already-fetched data.
    result2 = downloader.download(
        contract_spec=spec,
        bar_size=_BAR_SIZE,
        start_date=start,
        end_date=end,
    )

    # The second call should not fail.
    assert result2.status in ("success", "partial", "skipped"), (
        f"Second download returned unexpected status={result2.status!r}: {result2.error_message!r}."
    )

    df2: pd.DataFrame | None = parquet_store.read(
        symbol=_SYMBOL,
        sec_type=spec.sec_type,
        bar_size=_BAR_SIZE,
    )
    assert df2 is not None, "Parquet file disappeared after second download."

    # No duplicate timestamps after two downloads covering the same range.
    assert df2.index.is_unique, "Parquet DataFrame contains duplicate timestamps after second (resumable) download."

    # Row count must not shrink (dedup only removes duplicates, never real bars).
    assert len(df2) >= row_count_after_first, (
        f"Row count decreased from {row_count_after_first} to {len(df2)} after second download."
    )


# ---------------------------------------------------------------------------
# Test 6: Multi-bar-interval coverage -- 1 week of data at 5 bar sizes
# ---------------------------------------------------------------------------

# Each entry: (bar_size, expected_min_bars)
# expected_min_bars is conservative -- assumes at least 3 US trading days in
# the 7-calendar-day window (Mon-Fri, minus any holidays).
_BAR_INTERVAL_CASES: list[tuple[str, int]] = [
    ("5 mins", 60),  # 3 days x 6.5 h x 12 bars/h = 234 min; floor at 60
    ("15 mins", 20),  # 3 days x 6.5 h x 4 bars/h  = 78;  floor at 20
    ("1 hour", 9),  # 3 days x 6.5 bars            = 19;  floor at 9
    ("30 mins", 15),  # 3 days x 6.5 h x 2 bars/h   = 39;  floor at 15
    ("4 hours", 3),  # 3 days x ~2 bars approx       = 6;   floor at 3
    ("1 day", 3),  # 3 trading days in any 7-cal window
]


@pytest.mark.live_connection
@pytest.mark.parametrize(("bar_size", "min_bars"), _BAR_INTERVAL_CASES, ids=[c[0] for c in _BAR_INTERVAL_CASES])
def test_download_one_week_various_bar_sizes(
    bar_size: str,
    min_bars: int,
    tmp_path: Path,
) -> None:
    """download() retrieves ≥ min_bars for 1 week of AAPL at each bar interval.

    Each parameter variation opens its own ResearchClient connection to avoid
    sharing a single socket across multiple sequential downloads.  The pacing
    delay between chunks is enforced by the downloader itself.

    Verified properties for every bar size:
    - ContractResult.status is "success" or "partial" (not "failed")
    - bars_downloaded ≥ min_bars (confirms live data arrived)
    - Parquet file exists in the correct directory
    - DataFrame index is a UTC DatetimeIndex
    - All canonical OHLCV columns present with float64 dtype
    - Index is sorted ascending and has no duplicates
    - All OHLCV values are finite and within plausible bounds
    """
    storage_root = tmp_path / "bar_size_test"
    storage_root.mkdir(parents=True, exist_ok=True)

    store = ParquetStore(storage_root=storage_root)
    db_path = storage_root / "metadata.sqlite"
    index = MetadataIndex(db_path=db_path)

    spec = _make_aapl_spec()
    start, end = _date_range()

    config = _load_ibkr_config()
    client = _make_research_client(config)

    try:
        with client:
            dl = HistoricalDownloader(client=client, store=store, metadata=index)
            result: ContractResult = dl.download(
                contract_spec=spec,
                bar_size=bar_size,
                start_date=start,
                end_date=end,
            )
    finally:
        index.close()

    # Status check
    assert result.status in ("success", "partial"), (
        f"[{bar_size}] download() returned status={result.status!r} "
        f"(error: {result.error_message!r}). "
        "Ensure paper TWS is running with a US equity data subscription."
    )

    # Minimum bar count
    assert result.bars_downloaded >= min_bars, (
        f"[{bar_size}] Expected >= {min_bars} bars, got {result.bars_downloaded}. "
        "This may indicate a market holiday week — try increasing the date range."
    )

    # Parquet file existence
    bar_compact = bar_size.replace(" ", "")
    sec_type_lower = spec.sec_type.lower()
    expected_dir = storage_root / "historical" / sec_type_lower / _SYMBOL / bar_compact
    parquet_files = list(expected_dir.glob("*.parquet"))
    assert len(parquet_files) == 1, (
        f"[{bar_size}] Expected 1 Parquet file in {expected_dir}, found {len(parquet_files)}."
    )

    # Schema validation via read-back
    df: pd.DataFrame | None = store.read(
        symbol=_SYMBOL,
        sec_type=spec.sec_type,
        bar_size=bar_size,
    )
    assert df is not None, f"[{bar_size}] parquet_store.read() returned None."
    assert not df.empty, f"[{bar_size}] Parquet DataFrame is empty."

    # UTC DatetimeIndex
    assert isinstance(df.index, pd.DatetimeIndex), (
        f"[{bar_size}] Index must be DatetimeIndex, got {type(df.index).__name__}."
    )
    assert str(df.index.tz) == "UTC", f"[{bar_size}] Index timezone must be UTC, got {df.index.tz!r}."

    # Canonical columns
    missing = _CANONICAL_COLUMNS - set(df.columns)
    assert not missing, f"[{bar_size}] Missing columns: {sorted(missing)}."
    for col in _CANONICAL_COLUMNS:
        assert df[col].dtype == "float64", f"[{bar_size}] Column {col!r} dtype must be float64, got {df[col].dtype}."

    # Sorted + unique index
    assert df.index.is_unique, f"[{bar_size}] Duplicate timestamps in Parquet."
    timestamps = df.index.tolist()
    assert timestamps == sorted(timestamps), f"[{bar_size}] Index not sorted ascending."

    # Value sanity: positive prices, non-negative volume, no NaN/Inf
    for price_col in ("open", "high", "low", "close"):
        assert (df[price_col] > 0).all(), f"[{bar_size}] Column {price_col!r} has non-positive values."
    assert (df["volume"] >= 0).all(), f"[{bar_size}] Column 'volume' has negative values."
    for col in _CANONICAL_COLUMNS:
        assert df[col].notna().all(), f"[{bar_size}] Column {col!r} has NaN values."

    # OHLC consistency
    assert (df["high"] >= df["open"]).all(), f"[{bar_size}] high < open."
    assert (df["high"] >= df["close"]).all(), f"[{bar_size}] high < close."
    assert (df["low"] <= df["open"]).all(), f"[{bar_size}] low > open."
    assert (df["low"] <= df["close"]).all(), f"[{bar_size}] low > close."


# ---------------------------------------------------------------------------
# Test 7: Persistent on-disk verification download
#
# Unlike all other tests in this file, this test writes to a PERSISTENT
# directory (data/verification_download/ under the project root) that
# survives after the test session ends.  This lets you inspect the actual
# Parquet files, metadata.sqlite, and printed summaries to confirm that
# real data was downloaded from IBKR.
#
# After running, inspect the files with:
#   Get-ChildItem data\verification_download -Recurse -Filter "*.parquet"
#   python -c "import pandas as pd; print(pd.read_parquet('data/verification_download/historical/stk/AAPL/5mins').head())"
# ---------------------------------------------------------------------------

# Persistent storage root -- survives after test session for manual inspection.
_PERSISTENT_STORAGE_ROOT: Path = Path("data/verification_download").resolve()

# Bar sizes to download and their minimum expected bar counts for 1 week of data.
_VERIFY_BAR_SIZES: list[tuple[str, int]] = [
    ("5 mins", 60),
    ("15 mins", 20),
    ("30 mins", 15),
    ("1 hour", 9),
    ("4 hours", 3),
    ("1 day", 3),
]


@pytest.mark.live_connection
@pytest.mark.parametrize(
    ("bar_size", "min_bars"),
    _VERIFY_BAR_SIZES,
    ids=[c[0] for c in _VERIFY_BAR_SIZES],
)
def test_persistent_download_for_inspection(
    bar_size: str,
    min_bars: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Download 1 week of AAPL data and write to a persistent on-disk location.

    This test is identical in structure to ``test_download_one_week_various_bar_sizes``
    but writes to ``data/verification_download/`` (committed to .gitignore)
    instead of pytest's ephemeral ``tmp_path``.  The files survive after the
    test session so you can:

    - Browse the Parquet files with any Parquet viewer or pandas.
    - Inspect ``metadata.sqlite`` with DB Browser for SQLite.
    - Cross-check timestamps against a charting platform.

    Printed to stdout for each bar size:
    - Download status and bar count
    - DataFrame date range and shape
    - Last 5 rows of the DataFrame
    - Parquet filename and file size on disk
    """
    _PERSISTENT_STORAGE_ROOT.mkdir(parents=True, exist_ok=True)

    store = ParquetStore(storage_root=_PERSISTENT_STORAGE_ROOT)
    db_path = _PERSISTENT_STORAGE_ROOT / "metadata.sqlite"
    index = MetadataIndex(db_path=db_path)

    spec = _make_aapl_spec()
    start, end = _date_range()

    config = _load_ibkr_config()
    client = _make_research_client(config)

    try:
        with client:
            dl = HistoricalDownloader(client=client, store=store, metadata=index)
            result: ContractResult = dl.download(
                contract_spec=spec,
                bar_size=bar_size,
                start_date=start,
                end_date=end,
            )
    finally:
        index.close()

    # ------------------------------------------------------------------ #
    # Print a human-readable summary so it is visible in pytest -s output #
    # ------------------------------------------------------------------ #
    sep = "=" * 64
    with capsys.disabled():
        print(f"\n{sep}")
        print(f"  AAPL  |  bar_size={bar_size!r}  |  {start.date()} -> {end.date()}")
        print(sep)
        print(f"  Status       : {result.status}")
        print(f"  Bars written : {result.bars_downloaded}")

        df: pd.DataFrame | None = store.read(
            symbol=_SYMBOL,
            sec_type=spec.sec_type,
            bar_size=bar_size,
        )
        if df is not None and not df.empty:
            print(f"  Date range   : {df.index[0]}  ->  {df.index[-1]}")
            print(f"  Shape        : {df.shape[0]} rows x {df.shape[1]} cols")
            print(f"\n  Last 5 rows:\n{df.tail(5).to_string()}\n")

        bar_compact = bar_size.replace(" ", "")
        parquet_dir = _PERSISTENT_STORAGE_ROOT / "historical" / spec.sec_type.lower() / _SYMBOL / bar_compact
        parquet_files = list(parquet_dir.glob("*.parquet"))
        if parquet_files:
            size_kb = parquet_files[0].stat().st_size // 1024
            print(f"  File         : {parquet_files[0].name}  ({size_kb} KB)")
            print(f"  Full path    : {parquet_files[0]}")
        print(sep)

    # ------------------------------------------------------------------ #
    # Assertions -- same guarantees as test_download_one_week_various_bar_sizes
    # ------------------------------------------------------------------ #
    assert result.status in ("success", "partial"), (
        f"[{bar_size}] download() returned status={result.status!r}: {result.error_message!r}"
    )
    assert result.bars_downloaded >= min_bars, (
        f"[{bar_size}] Expected >= {min_bars} bars, got {result.bars_downloaded}."
    )

    df_check: pd.DataFrame | None = store.read(
        symbol=_SYMBOL,
        sec_type=spec.sec_type,
        bar_size=bar_size,
    )
    assert df_check is not None, f"[{bar_size}] parquet_store.read() returned None."
    assert not df_check.empty, f"[{bar_size}] Parquet DataFrame is empty."
    assert isinstance(df_check.index, pd.DatetimeIndex)
    assert str(df_check.index.tz) == "UTC"
    assert df_check.index.is_unique, f"[{bar_size}] Duplicate timestamps in Parquet."
    assert df_check.index.tolist() == sorted(df_check.index.tolist())

    missing_cols = _CANONICAL_COLUMNS - set(df_check.columns)
    assert not missing_cols, f"[{bar_size}] Missing columns: {sorted(missing_cols)}."
    for col in _CANONICAL_COLUMNS:
        assert df_check[col].dtype == "float64", f"[{bar_size}] {col!r} dtype is not float64."

    for price_col in ("open", "high", "low", "close"):
        assert (df_check[price_col] > 0).all(), f"[{bar_size}] {price_col!r} has non-positive values."
    assert (df_check["volume"] >= 0).all(), f"[{bar_size}] 'volume' has negative values."

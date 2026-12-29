"""Live integration test for StandaloneDownloadService — Task 12.3.

Validates the full StandaloneDownloadService pipeline against a live
TWS / IB Gateway paper connection:

  1. StandaloneDownloadService.run_batch() connects to TWS, downloads 1 symbol
     (AAPL daily bars, 7-day window), and disconnects atomically.
  2. The returned BatchResult has correct metadata (total_contracts, status).
  3. A Parquet file is created with the canonical schema (UTC DatetimeIndex,
     float64 OHLCV columns, positive prices).
  4. Progress callbacks fire with monotonically increasing percentages.

The ``check_download_safety()`` gate is patched to a no-op since we cannot
control when these tests run (market may be open with live positions).
The goal is to exercise the *service pipeline*, not the safety gate (already
tested in unit tests).

All tests are decorated with ``@pytest.mark.live_connection`` and are
automatically skipped unless ``--run-live`` is passed or ``IBKR_LIVE_TESTS=1``
is set (Task 8.2 conftest hook).

Prerequisites
-------------
* Paper TWS or IB Gateway running on 127.0.0.1:7497 (or configured port).
* Paper account has a US equity market data subscription.
* No other process connected with the same client_id_paper.

Running
-------
    pytest tests/integration/data/historical/test_download_service_live.py \\
        -m live_connection --run-live -v -s

Requirement Trace: AC-01, NFR-4
"""

from __future__ import annotations

import zoneinfo
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pandas as pd
import pytest
import yaml

from src.core.config import IBKRConfig
from src.core.request_ids import RequestIdDispenser
from src.data.historical.download_service import StandaloneDownloadService
from src.data.historical.models import BatchResult, EquitySpec


if TYPE_CHECKING:
    from src.data.historical.progress import ProgressEvent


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

# Patch target for the safety gate (bypass market hours check).
_SAFETY_GATE_PATCH: str = "src.data.historical.download_service.check_download_safety"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_ibkr_config() -> IBKRConfig:
    """Load IBKRConfig from the project config file.

    Reads only the ``ibkr`` section of config.yaml directly via PyYAML,
    bypassing full SystemConfig validation so that unresolved env-var
    placeholders in other sections do not cause failures.
    """
    raw = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8"))
    ibkr_section: dict[str, Any] = raw.get("ibkr", {})
    return IBKRConfig.model_validate(ibkr_section)


def _make_aapl_spec() -> EquitySpec:
    """Return a validated EquitySpec for AAPL."""
    return EquitySpec(
        symbol=_SYMBOL,
        exchange=_EXCHANGE,
        primary_exchange=_PRIMARY_EXCHANGE,
        currency=_CURRENCY,
    )


def _date_range() -> tuple[datetime, datetime]:
    """Return a 7-calendar-day (start, end) date range ending yesterday.

    Uses US/Eastern to align with NYSE close (16:00 ET). The resulting
    datetimes are converted to UTC for the service call.
    """
    eastern = zoneinfo.ZoneInfo("US/Eastern")

    yesterday_eastern = datetime.now(tz=eastern).replace(hour=16, minute=0, second=0, microsecond=0) - timedelta(days=1)
    end: datetime = yesterday_eastern.astimezone(UTC)
    start: datetime = (yesterday_eastern - timedelta(days=7)).astimezone(UTC)

    return start, end


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def ibkr_config() -> IBKRConfig:
    """Validated IBKRConfig from the project config file."""
    return _load_ibkr_config()


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    """Absolute path to a temporary storage directory for this test run."""
    root = tmp_path / "service_live_test"
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture
def metadata_db_path(tmp_path: Path) -> Path:
    """Absolute path to a temporary metadata SQLite file."""
    return tmp_path / "metadata.sqlite"


@pytest.fixture
def live_state_db_path(tmp_path: Path) -> Path:
    """Absolute path to a temporary live_state SQLite file."""
    return tmp_path / "live_state.sqlite"


@pytest.fixture
def request_id_dispenser() -> RequestIdDispenser:
    """A fresh RequestIdDispenser starting at a test-safe offset."""
    return RequestIdDispenser(start_id=8000)


# ---------------------------------------------------------------------------
# Test 1: Full pipeline — single symbol download creates valid Parquet
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_service_single_symbol_download(
    ibkr_config: IBKRConfig,
    storage_root: Path,
    metadata_db_path: Path,
    live_state_db_path: Path,
    request_id_dispenser: RequestIdDispenser,
) -> None:
    """StandaloneDownloadService.run_batch() downloads data and creates Parquet.

    Exercises the complete service lifecycle:
      1. Construct service with real config + tmp storage.
      2. Patch check_download_safety to no-op (market hours irrelevant).
      3. Call run_batch() with 1 AAPL EquitySpec, bar_size="1 day", 7 days.
      4. Assert BatchResult metadata is correct.
      5. Assert Parquet file exists with canonical schema.

    Requirement Trace: AC-01, NFR-4
    """
    service = StandaloneDownloadService(
        ibkr_config=ibkr_config,
        storage_root=storage_root,
        metadata_db_path=metadata_db_path,
        live_state_db_path=live_state_db_path,
        request_id_dispenser=request_id_dispenser,
    )

    spec: EquitySpec = _make_aapl_spec()
    start, end = _date_range()

    with patch(_SAFETY_GATE_PATCH):
        result: BatchResult = service.run_batch(
            specs=[spec],
            bar_size=_BAR_SIZE,
            start_date=start,
            end_date=end,
        )

    # --- BatchResult assertions ---
    assert result.total_contracts == 1, (
        f"Expected total_contracts=1, got {result.total_contracts}. "
        "Ensure paper TWS is running with a US equity data subscription."
    )
    assert len(result.results) == 1

    contract_result = result.results[0]
    assert contract_result.status in ("success", "partial"), (
        f"Expected status 'success' or 'partial', got {contract_result.status!r}. "
        f"Error: {contract_result.error_message!r}"
    )
    assert contract_result.bars_downloaded >= 1, (
        f"Expected at least 1 bar downloaded, got {contract_result.bars_downloaded}. "
        "Check TWS paper connection and market data subscription."
    )
    assert contract_result.symbol == _SYMBOL
    assert contract_result.bar_size == _BAR_SIZE

    # --- Parquet file existence ---
    bar_size_compact = _BAR_SIZE.replace(" ", "")
    parquet_dir = storage_root / "historical" / "STK" / _SYMBOL / bar_size_compact
    assert parquet_dir.exists(), f"Expected directory {parquet_dir} was not created."

    parquet_files = list(parquet_dir.glob("*.parquet"))
    assert len(parquet_files) == 1, f"Expected exactly 1 Parquet file in {parquet_dir}, found {len(parquet_files)}."

    # --- Parquet schema validation ---
    df: pd.DataFrame = pd.read_parquet(parquet_files[0])
    assert not df.empty, "Parquet file must contain at least one row."

    # Index must be UTC DatetimeIndex.
    assert isinstance(df.index, pd.DatetimeIndex), (
        f"DataFrame index must be DatetimeIndex, got {type(df.index).__name__}."
    )
    assert df.index.tz is not None, "DatetimeIndex must be timezone-aware (UTC)."
    assert str(df.index.tz) == "UTC", f"DatetimeIndex timezone must be UTC, got {df.index.tz!r}."

    # All canonical OHLCV columns must be present with float64 dtype.
    missing_cols = _CANONICAL_COLUMNS - set(df.columns)
    assert not missing_cols, f"Missing canonical columns: {sorted(missing_cols)}."
    for col in _CANONICAL_COLUMNS:
        assert df[col].dtype == "float64", f"Column {col!r} must be float64, got {df[col].dtype}."

    # Data sanity: prices strictly positive.
    for price_col in ("open", "high", "low", "close"):
        assert (df[price_col] > 0).all(), f"Column {price_col!r} contains non-positive values."

    # Volume non-negative.
    assert (df["volume"] >= 0).all(), "Column 'volume' contains negative values."


# ---------------------------------------------------------------------------
# Test 2: Progress callback fires during live download
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_service_progress_events_fired(
    ibkr_config: IBKRConfig,
    storage_root: Path,
    metadata_db_path: Path,
    live_state_db_path: Path,
    request_id_dispenser: RequestIdDispenser,
) -> None:
    """StandaloneDownloadService emits ProgressEvent callbacks during download.

    Verifies:
      - At least one ProgressEvent is received.
      - A ``symbol_complete`` event is present with the correct symbol.
      - Event percentages are monotonically non-decreasing.

    Requirement Trace: AC-01, NFR-4
    """
    collected_events: list[ProgressEvent] = []

    def _collect_progress(event: ProgressEvent) -> None:
        collected_events.append(event)

    service = StandaloneDownloadService(
        ibkr_config=ibkr_config,
        storage_root=storage_root,
        metadata_db_path=metadata_db_path,
        live_state_db_path=live_state_db_path,
        request_id_dispenser=request_id_dispenser,
        progress_callback=_collect_progress,
    )

    spec: EquitySpec = _make_aapl_spec()
    start, end = _date_range()

    with patch(_SAFETY_GATE_PATCH):
        result: BatchResult = service.run_batch(
            specs=[spec],
            bar_size=_BAR_SIZE,
            start_date=start,
            end_date=end,
        )

    # The download must succeed for progress assertions to be meaningful.
    assert result.total_contracts == 1
    assert result.results[0].status in ("success", "partial"), (
        f"Download did not succeed: {result.results[0].error_message!r}"
    )

    # --- Progress event assertions ---
    assert len(collected_events) >= 1, "Expected at least one ProgressEvent from progress_callback, got none."

    # There must be a symbol_complete event for AAPL.
    symbol_complete_events = [e for e in collected_events if e.event_type == "symbol_complete"]
    assert len(symbol_complete_events) >= 1, (
        f"Expected at least one 'symbol_complete' event. Got event types: {[e.event_type for e in collected_events]}"
    )
    assert symbol_complete_events[0].symbol == _SYMBOL

    # Percentages must be monotonically non-decreasing.
    percentages = [e.percentage for e in collected_events]
    for i in range(1, len(percentages)):
        assert percentages[i] >= percentages[i - 1], (
            f"Progress percentage decreased: {percentages[i - 1]} → {percentages[i]} (events {i - 1} → {i})"
        )


# ---------------------------------------------------------------------------
# Test 3: Multi-symbol 4-hour batch — AAPL, MSFT, GOOGL
# ---------------------------------------------------------------------------

# Symbols and their primary exchanges for the 3-ticker batch test.
_BATCH_SYMBOLS: list[tuple[str, str]] = [
    ("AAPL", "NASDAQ"),
    ("MSFT", "NASDAQ"),
    ("GOOGL", "NASDAQ"),
]
_FOUR_HOUR_BAR_SIZE: str = "4 hours"


@pytest.mark.live_connection
def test_service_multi_symbol_four_hour_batch(
    ibkr_config: IBKRConfig,
    storage_root: Path,
    metadata_db_path: Path,
    live_state_db_path: Path,
    request_id_dispenser: RequestIdDispenser,
) -> None:
    """StandaloneDownloadService downloads 3 tickers with 4-hour bars in one batch.

    Exercises the multi-symbol batch path with AAPL, MSFT, GOOGL over a
    7-calendar-day window ending yesterday. Verifies that each symbol gets
    its own Parquet file with the canonical schema and at least one bar.

    A 7-day window at 4-hour resolution returns roughly 8-10 bars per symbol
    (2 IBKR 4-hour bars per trading day over ~5 trading days).

    Requirement Trace: AC-01, NFR-4
    """
    specs: list[EquitySpec] = [
        EquitySpec(
            symbol=symbol,
            exchange="SMART",
            primary_exchange=primary,
            currency="USD",
        )
        for symbol, primary in _BATCH_SYMBOLS
    ]

    progress_events: list[ProgressEvent] = []

    service = StandaloneDownloadService(
        ibkr_config=ibkr_config,
        storage_root=storage_root,
        metadata_db_path=metadata_db_path,
        live_state_db_path=live_state_db_path,
        request_id_dispenser=request_id_dispenser,
        progress_callback=progress_events.append,
    )

    start, end = _date_range()

    with patch(_SAFETY_GATE_PATCH):
        result: BatchResult = service.run_batch(
            specs=specs,
            bar_size=_FOUR_HOUR_BAR_SIZE,
            start_date=start,
            end_date=end,
        )

    # --- BatchResult top-level assertions ---
    assert result.total_contracts == len(_BATCH_SYMBOLS), (
        f"Expected total_contracts={len(_BATCH_SYMBOLS)}, got {result.total_contracts}."
    )
    assert len(result.results) == len(_BATCH_SYMBOLS)

    # --- Per-symbol assertions ---
    bar_size_compact = _FOUR_HOUR_BAR_SIZE.replace(" ", "")

    for contract_result in result.results:
        symbol = contract_result.symbol

        assert contract_result.status in ("success", "partial"), (
            f"[{symbol}] Expected status 'success' or 'partial', "
            f"got {contract_result.status!r}. Error: {contract_result.error_message!r}"
        )
        assert contract_result.bars_downloaded >= 1, (
            f"[{symbol}] Expected at least 1 bar, got {contract_result.bars_downloaded}. "
            "Check TWS paper connection and market data subscription."
        )
        assert contract_result.bar_size == _FOUR_HOUR_BAR_SIZE, (
            f"[{symbol}] bar_size must be {_FOUR_HOUR_BAR_SIZE!r}, got {contract_result.bar_size!r}."
        )

        # Parquet file must exist for this symbol.
        parquet_dir = storage_root / "historical" / "STK" / symbol / bar_size_compact
        assert parquet_dir.exists(), f"[{symbol}] Expected Parquet directory {parquet_dir} was not created."
        parquet_files = list(parquet_dir.glob("*.parquet"))
        assert len(parquet_files) == 1, (
            f"[{symbol}] Expected exactly 1 Parquet file in {parquet_dir}, found {len(parquet_files)}."
        )

        # Read back and validate schema.
        df: pd.DataFrame = pd.read_parquet(parquet_files[0])
        assert not df.empty, f"[{symbol}] Parquet file is empty."

        assert isinstance(df.index, pd.DatetimeIndex), (
            f"[{symbol}] Index must be DatetimeIndex, got {type(df.index).__name__}."
        )
        assert str(df.index.tz) == "UTC", f"[{symbol}] Index timezone must be UTC, got {df.index.tz!r}."

        missing_cols = _CANONICAL_COLUMNS - set(df.columns)
        assert not missing_cols, f"[{symbol}] Missing columns: {sorted(missing_cols)}."
        for col in _CANONICAL_COLUMNS:
            assert df[col].dtype == "float64", f"[{symbol}] Column {col!r} must be float64, got {df[col].dtype}."

        for price_col in ("open", "high", "low", "close"):
            assert (df[price_col] > 0).all(), f"[{symbol}] Column {price_col!r} contains non-positive values."
        assert (df["volume"] >= 0).all(), f"[{symbol}] Column 'volume' contains negative values."

    # --- Progress events: one symbol_complete per symbol in order ---
    symbol_complete_events = [e for e in progress_events if e.event_type == "symbol_complete"]
    assert len(symbol_complete_events) == len(_BATCH_SYMBOLS), (
        f"Expected {len(_BATCH_SYMBOLS)} 'symbol_complete' events, got {len(symbol_complete_events)}."
    )
    completed_symbols = [e.symbol for e in symbol_complete_events]
    assert completed_symbols == [s for s, _ in _BATCH_SYMBOLS], (
        f"symbol_complete events out of order or wrong symbols: {completed_symbols}"
    )

    # Final event must report 100% and 3/3.
    final = symbol_complete_events[-1]
    assert final.symbols_completed == len(_BATCH_SYMBOLS)
    assert final.symbols_total == len(_BATCH_SYMBOLS)
    assert final.percentage == 100.0

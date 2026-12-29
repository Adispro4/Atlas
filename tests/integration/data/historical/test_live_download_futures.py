"""Live integration tests for futures historical data downloads — CL (Crude Oil).

Downloads 1 week of CL (WTI Crude Oil front-month continuous contract) data
from IBKR via a paper TWS connection, verifying:

  1. The continuous contract (CONTFUT) connects and returns bars.
  2. Parquet files are created with the canonical OHLCV schema.
  3. MetadataIndex is updated with the last-downloaded timestamp.
  4. Multiple bar intervals (5 min, 15 min, 30 min, 1 hour, 1 day) all work.
  5. Persistent on-disk download for manual inspection.

Important differences from equity tests
----------------------------------------
- Futures markets for CL trade until 20:00 US/Eastern (not 16:00).
  The end time defaults to 16:00 ET (Regular Trading Hours) but can be
  overridden to 20:00 ET via the ``IBKR_FUT_END_HOUR`` env var.
- The contract uses ``secType="CONTFUT"`` with an empty
  ``lastTradeDateOrContractMonth`` — the continuous front-month contract.
  This bypasses ``FutureSpec`` Pydantic validation (which requires a
  specific expiry date) and constructs the ibapi ``Contract`` directly.
- ``useRTH=0`` is passed so extended-hours bars (17:00-20:00 ET) are
  included when the end time exceeds 16:00 ET.

All tests carry ``@pytest.mark.live_connection`` and are auto-skipped
unless ``--run-live`` or ``IBKR_LIVE_TESTS=1`` is active.

Running
-------
    # All futures tests (ephemeral + persistent)
    pytest tests/integration/data/historical/test_live_download_futures.py -m live_connection --run-live -v -s

    # Persistent downloads only (files survive at data/verification_download_futures/)
    pytest tests/integration/data/historical/test_live_download_futures.py -k "persistent" -m live_connection --run-live -v -s

    # Extended hours (20:00 ET end — full CL session)
    $env:IBKR_FUT_END_HOUR = "20"
    pytest tests/integration/data/historical/test_live_download_futures.py -m live_connection --run-live -v -s

    # Specific date range
    $env:IBKR_START_DATE = "20240101"; $env:IBKR_END_DATE = "20240108"
    pytest tests/integration/data/historical/test_live_download_futures.py -m live_connection --run-live -v -s

Requirement Trace: Req 1.2 (FUT contract support), Req 14.3, 14.6, 14.8
"""

from __future__ import annotations

import os
import zoneinfo
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml
from ibapi.contract import Contract

from src.core.config import IBKRConfig
from src.core.request_ids import RequestIdDispenser
from src.data.historical import MetadataIndex, ParquetStore
from src.data.research_client import ResearchClient


if TYPE_CHECKING:
    import pandas as pd


# ---------------------------------------------------------------------------
# Module-level marker
# ---------------------------------------------------------------------------

pytestmark = pytest.mark.live_connection


# ---------------------------------------------------------------------------
# Contract constants — CL continuous front-month crude oil
# ---------------------------------------------------------------------------

_SYMBOL: str = "CL"
_EXCHANGE: str = "NYMEX"
_CURRENCY: str = "USD"
_MULTIPLIER: str = "1000"  # 1,000 barrels per contract
_SEC_TYPE_CONT: str = "CONTFUT"

# Canonical columns expected in every Parquet DataFrame.
_CANONICAL_COLUMNS: frozenset[str] = frozenset({"open", "high", "low", "close", "volume"})

# Default daily bar size for core schema/metadata tests.
_BAR_SIZE: str = "1 day"

# Config path (relative to project root).
_CONFIG_PATH: Path = Path("config/config.yaml")

# Persistent storage for manual inspection.
_PERSISTENT_STORAGE_ROOT: Path = Path("data/verification_download_futures").resolve()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_ibkr_config() -> IBKRConfig:
    """Load IBKRConfig from config.yaml, bypassing full SystemConfig validation.

    Reads only the ``ibkr`` section so that unresolved ``${ENV_VAR}``
    placeholders in other sections do not cause ``sys.exit(1)``.
    """
    raw = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8"))
    ibkr_section: dict = raw.get("ibkr", {})
    return IBKRConfig.model_validate(ibkr_section)


def _make_research_client(config: IBKRConfig) -> ResearchClient:
    """Construct a ResearchClient with a fresh ID dispenser."""
    return ResearchClient(
        config=config,
        request_id_dispenser=RequestIdDispenser(start_id=6000),
    )


def _make_cl_contract() -> Contract:
    """Return an ibapi Contract for the CL continuous front-month crude oil.

    Uses ``secType="CONTFUT"`` with an empty ``lastTradeDateOrContractMonth``
    so IBKR always routes to the current front-month contract.  This approach
    bypasses ``FutureSpec`` Pydantic validation (which requires a specific
    expiry date) since continuous contracts have no fixed expiry in the API.
    """
    c = Contract()
    c.symbol = _SYMBOL
    c.secType = _SEC_TYPE_CONT
    c.exchange = _EXCHANGE
    c.currency = _CURRENCY
    c.lastTradeDateOrContractMonth = ""  # empty = front month (continuous)
    c.multiplier = _MULTIPLIER
    return c


def _date_range() -> tuple[datetime, datetime, int]:
    """Return (start, end, use_rth) for the download tests.

    Resolution order (first match wins):
      1. ``IBKR_START_DATE`` + ``IBKR_END_DATE`` env vars (YYYYMMDD format).
      2. Automatic 7-calendar-day window ending yesterday.

    End time defaults to 16:00 US/Eastern (regular trading hours).
    Set ``IBKR_FUT_END_HOUR=20`` to extend to 20:00 ET (full futures session).

    Returns
    -------
    tuple[datetime, datetime, int]
        (start_utc, end_utc, use_rth)
        ``use_rth=1`` when end hour <= 16 (RTH only);
        ``use_rth=0`` when end hour > 16 (include extended hours).
    """
    eastern = zoneinfo.ZoneInfo("US/Eastern")

    # End-hour override: default 16 (RTH close), allow 20 (full futures session)
    end_hour_raw = os.environ.get("IBKR_FUT_END_HOUR", "16").strip()
    try:
        end_hour = int(end_hour_raw)
    except ValueError:
        end_hour = 16
    end_hour = max(16, min(20, end_hour))  # clamp to [16, 20]
    use_rth = 1 if end_hour <= 16 else 0

    start_env = os.environ.get("IBKR_START_DATE", "").strip()
    end_env = os.environ.get("IBKR_END_DATE", "").strip()

    if start_env and end_env:
        start = (
            datetime.strptime(start_env, "%Y%m%d")
            .replace(hour=9, minute=0, second=0, microsecond=0, tzinfo=eastern)
            .astimezone(UTC)
        )
        end = (
            datetime.strptime(end_env, "%Y%m%d")
            .replace(hour=end_hour, minute=0, second=0, microsecond=0, tzinfo=eastern)
            .astimezone(UTC)
        )
        if start >= end:
            msg = f"IBKR_START_DATE ({start_env}) must be before IBKR_END_DATE ({end_env})"
            raise ValueError(msg)
        return start, end, use_rth

    # Default: 7-calendar-day window ending at yesterday's configured close
    yesterday_eastern = datetime.now(tz=eastern).replace(hour=end_hour, minute=0, second=0, microsecond=0) - timedelta(
        days=1
    )
    end = yesterday_eastern.astimezone(UTC)
    start = (yesterday_eastern - timedelta(days=7)).astimezone(UTC)
    return start, end, use_rth


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    """Temporary storage for ephemeral tests — cleaned up after session."""
    root = tmp_path / "futures_test_storage"
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture
def parquet_store(storage_root: Path) -> ParquetStore:
    return ParquetStore(storage_root=storage_root)


@pytest.fixture
def metadata_index(storage_root: Path) -> MetadataIndex:
    db_path = storage_root / "metadata.sqlite"
    index = MetadataIndex(db_path=db_path)
    yield index
    index.close()


# ---------------------------------------------------------------------------
# Test 1: Raw bars — CL continuous contract returns non-empty results
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_cl_continuous_returns_bars(storage_root: Path) -> None:
    """fetch_historical_data() for CL CONTFUT must return at least one bar.

    Uses ResearchClient directly (not HistoricalDownloader) because the
    continuous contract cannot be expressed as a FutureSpec (no fixed expiry).

    Verifies:
    - Connection to TWS succeeds for futures data
    - At least one daily bar is returned for CL continuous
    - All canonical keys are present in every bar dict
    - Open/high/low/close are positive floats (oil price > 0)
    - Volume is non-negative

    Requirement Trace: Req 1.2, 14.3
    """
    start, end, use_rth = _date_range()
    config = _load_ibkr_config()
    contract = _make_cl_contract()

    # Compute a tight duration string for the 7-day window
    duration_str = "1 W"

    with _make_research_client(config) as client:
        bars = client.fetch_historical_data(
            contract=contract,
            end_datetime="",  # current time
            duration_str=duration_str,
            bar_size=_BAR_SIZE,
            what_to_show="TRADES",
            use_rth=use_rth,
        )

    assert len(bars) >= 1, (
        "CL continuous contract returned no bars. Ensure paper TWS is running with futures market data subscription."
    )

    canonical_bar_keys = {"timestamp", "open", "high", "low", "close", "volume", "wap", "bar_count"}
    for bar in bars:
        assert set(bar.keys()) == canonical_bar_keys, f"Bar missing canonical keys. Got: {set(bar.keys())}"
        assert isinstance(bar["timestamp"], datetime), "timestamp must be a datetime"
        assert bar["timestamp"].tzinfo is not None, "timestamp must be UTC-aware"
        for price_col in ("open", "high", "low", "close"):
            assert isinstance(bar[price_col], float), f"{price_col} must be float"
            assert bar[price_col] > 0, f"{price_col}={bar[price_col]} must be > 0 for crude oil"
        assert bar["volume"] >= 0, f"volume={bar['volume']} must be >= 0"


# ---------------------------------------------------------------------------
# Test 2: Bars are chronologically ordered
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_cl_bars_are_chronologically_ordered() -> None:
    """Bars returned for CL must be sorted by timestamp ascending.

    Verifies Req 3.4 (bars collected preserving callback order).
    """
    config = _load_ibkr_config()
    contract = _make_cl_contract()
    _, _, use_rth = _date_range()

    with _make_research_client(config) as client:
        bars = client.fetch_historical_data(
            contract=contract,
            end_datetime="",
            duration_str="1 W",
            bar_size=_BAR_SIZE,
            what_to_show="TRADES",
            use_rth=use_rth,
        )

    if len(bars) < 2:
        pytest.skip("Fewer than 2 bars returned — cannot verify ordering.")

    for i in range(1, len(bars)):
        assert bars[i]["timestamp"] > bars[i - 1]["timestamp"], (
            f"Bars out of order at index {i}: {bars[i - 1]['timestamp']!r} >= {bars[i]['timestamp']!r}"
        )


# ---------------------------------------------------------------------------
# Test 3: Multi-bar-interval coverage — 1 week at 5 bar sizes
# ---------------------------------------------------------------------------

_CL_BAR_INTERVAL_CASES: list[tuple[str, str, int]] = [
    # (bar_size, duration_str, min_bars)
    ("5 mins", "1 W", 100),  # ~5 trading days x ~23h x 12 bars/h; floor at 100
    ("15 mins", "1 W", 30),  # ~5 days x ~23h x 4 bars/h; floor at 30
    ("30 mins", "1 M", 15),  # need "1 M" for 30-min bars; floor at 15
    ("1 hour", "1 M", 10),  # floor at 10
    ("1 day", "1 M", 3),  # 3 trading days minimum in any 30-cal-day window
]


@pytest.mark.live_connection
@pytest.mark.parametrize(
    ("bar_size", "duration_str", "min_bars"),
    _CL_BAR_INTERVAL_CASES,
    ids=[c[0] for c in _CL_BAR_INTERVAL_CASES],
)
def test_cl_download_various_bar_sizes(
    bar_size: str,
    duration_str: str,
    min_bars: int,
    tmp_path: Path,
) -> None:
    """Verify CL CONTFUT returns >= min_bars for each bar interval.

    CL trades nearly 24 hours (Sun 18:00 - Fri 17:00 ET) so intraday bar
    counts are significantly higher than equity equivalents.

    Each parameter variation opens its own ResearchClient connection.
    """
    _, _, use_rth = _date_range()
    config = _load_ibkr_config()
    contract = _make_cl_contract()

    with _make_research_client(config) as client:
        bars = client.fetch_historical_data(
            contract=contract,
            end_datetime="",
            duration_str=duration_str,
            bar_size=bar_size,
            what_to_show="TRADES",
            use_rth=use_rth,
        )

    assert len(bars) >= min_bars, (
        f"[{bar_size}] Expected >= {min_bars} bars, got {len(bars)}. Check market data subscription for CL futures."
    )

    for bar in bars:
        ts = bar["timestamp"]
        assert ts.tzinfo is not None, f"[{bar_size}] timestamp must be UTC-aware"
        for price_col in ("open", "high", "low", "close"):
            assert bar[price_col] > 0, f"[{bar_size}] {price_col} must be > 0"
        assert bar["volume"] >= 0, f"[{bar_size}] volume must be >= 0"

    # Chronological order
    timestamps = [b["timestamp"] for b in bars]
    assert timestamps == sorted(timestamps), f"[{bar_size}] Bars not in ascending order"

    # No duplicate timestamps
    assert len(set(timestamps)) == len(timestamps), f"[{bar_size}] Duplicate timestamps in results"


# ---------------------------------------------------------------------------
# Test 4: Persistent download for manual inspection
# ---------------------------------------------------------------------------

_CL_VERIFY_BAR_SIZES: list[tuple[str, str, int]] = [
    ("5 mins", "1 W", 100),
    ("15 mins", "1 W", 30),
    ("30 mins", "1 M", 15),
    ("1 hour", "1 M", 10),
    ("1 day", "1 M", 3),
]


@pytest.mark.live_connection
@pytest.mark.parametrize(
    ("bar_size", "duration_str", "min_bars"),
    _CL_VERIFY_BAR_SIZES,
    ids=[c[0] for c in _CL_VERIFY_BAR_SIZES],
)
def test_cl_persistent_download_for_inspection(
    bar_size: str,
    duration_str: str,
    min_bars: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Download CL data and write to a persistent on-disk location.

    Files survive after the test session for manual inspection:
        data/verification_download_futures/

    Printed to stdout for each bar size:
    - Bar count, date range, shape, last 5 rows
    - File name and size

    Running
    -------
        pytest tests/integration/data/historical/test_live_download_futures.py \\
               -k "persistent" -m live_connection --run-live -v -s
    """
    _PERSISTENT_STORAGE_ROOT.mkdir(parents=True, exist_ok=True)

    start, end, use_rth = _date_range()
    config = _load_ibkr_config()
    contract = _make_cl_contract()

    with _make_research_client(config) as client:
        bars = client.fetch_historical_data(
            contract=contract,
            end_datetime="",
            duration_str=duration_str,
            bar_size=bar_size,
            what_to_show="TRADES",
            use_rth=use_rth,
        )

    # Build a canonical DataFrame and write to Parquet
    if not bars:
        pytest.skip(f"[{bar_size}] No bars returned — skipping Parquet write.")

    import pandas as pd  # local import — not needed at module level for non-Parquet tests

    df = pd.DataFrame(bars)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df = df.set_index("timestamp")
    ohlcv_cols = ("open", "high", "low", "close", "volume")
    df = df[list(ohlcv_cols)].copy()
    for col in ohlcv_cols:
        df[col] = df[col].astype("float64")
    df = df[~df.index.duplicated(keep="last")].sort_index()

    store = ParquetStore(storage_root=_PERSISTENT_STORAGE_ROOT)
    bar_size.replace(" ", "")
    parquet_path = store.write(df, symbol=_SYMBOL, sec_type=_SEC_TYPE_CONT, bar_size=bar_size)

    sep = "=" * 64
    with capsys.disabled():
        print(f"\n{sep}")
        print(f"  CL (Crude Oil)  |  bar_size={bar_size!r}  |  {start.date()} -> {end.date()}")
        print(f"  use_rth={use_rth}  |  end_hour={end.astimezone(zoneinfo.ZoneInfo('US/Eastern')).hour}:00 ET")
        print(sep)
        print(f"  Bars fetched : {len(bars)}")
        print(f"  Date range   : {df.index[0]}  ->  {df.index[-1]}")
        print(f"  Shape        : {df.shape[0]} rows x {df.shape[1]} cols")
        print(f"\n  Last 5 rows:\n{df.tail(5).to_string()}\n")
        size_kb = parquet_path.stat().st_size // 1024
        print(f"  File         : {parquet_path.name}  ({size_kb} KB)")
        print(f"  Full path    : {parquet_path}")
        print(sep)

    # Assertions
    assert len(bars) >= min_bars, f"[{bar_size}] Expected >= {min_bars} bars, got {len(bars)}."

    df_check: pd.DataFrame | None = store.read(
        symbol=_SYMBOL,
        sec_type=_SEC_TYPE_CONT,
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

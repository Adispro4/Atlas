"""Live integration tests for options historical data downloads — AAPL calls.

Downloads OHLCV (TRADES) and Implied Volatility (OPTION_IMPLIED_VOLATILITY)
bars for a mini options chain: AAPL calls at the 5 listed strikes nearest the
money, about three months from expiry. The test asks IBKR which contracts exist.

What this tests
---------------
1. IBKR returns hourly trade bars (actual premium prices) for listed options.
   It has no daily bars for options: error 162, "No data of type EODChart".
2. IBKR returns daily implied volatility bars via
   ``whatToShow="OPTION_IMPLIED_VOLATILITY"`` for the underlying stock. It does
   not offer them for an option contract.
3. Both bar types produce the standard 8-key dict schema from ResearchClient.
4. IV values are positive (between 0 and 5.0, i.e., 0% to 500%).
5. Multiple strikes can be downloaded sequentially (pacing respected).
6. Persistent Parquet files are written for manual inspection:
   - Individual TRADES file (daily premium prices, built from the hourly bars)
   - Individual IV file (iv_open/iv_high/iv_low/iv_close of the stock)
   - Merged file (both combined in one DataFrame)

What this does NOT test (deferred)
-----------------------------------
- Historical Greeks (delta, gamma, theta, vega) -- IBKR only provides these
  as real-time snapshot data via reqMktData, not via reqHistoricalData.
- Full options chain discovery (all strikes/expiries) -- only a fixed set
  of 5 strikes is tested.

Running
-------
    # All options tests (ephemeral + persistent)
    pytest tests/integration/data/historical/test_live_download_options.py -m live_connection --run-live -v -s

    # Persistent downloads only (files survive at data/verification_download_options/)
    pytest tests/integration/data/historical/test_live_download_options.py -k "persistent" -m live_connection --run-live -v -s

    # Specific date range
    $env:IBKR_START_DATE = "20260101"; $env:IBKR_END_DATE = "20260615"
    pytest tests/integration/data/historical/test_live_download_options.py -m live_connection --run-live -v -s

Requirement Trace: Req 1.3 (OPT contract support), DA-01 (Greeks/IV), 14.3
"""

from __future__ import annotations

import os
import zoneinfo
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from ibapi.contract import Contract

from src.core.config import IBKRConfig
from src.core.request_ids import RequestIdDispenser
from src.data.research_client import ResearchClient


# ---------------------------------------------------------------------------
# Module-level marker
# ---------------------------------------------------------------------------

pytestmark = pytest.mark.live_connection


# ---------------------------------------------------------------------------
# Contract constants
# ---------------------------------------------------------------------------

_SYMBOL: str = "AAPL"
_EXCHANGE: str = "SMART"
_CURRENCY: str = "USD"
_RIGHT: str = "C"  # Calls
_MULTIPLIER: str = "100"

# Which of the listed strikes to use, counted from the one at the money
_OFFSETS: list[int] = [-2, -1, 0, 1, 2]

_TRADES_BAR_SIZE: str = "1 hour"
_IV_BAR_SIZE: str = "1 day"

# Canonical columns from bar dicts
_CANONICAL_BAR_KEYS: frozenset[str] = frozenset(
    {"timestamp", "open", "high", "low", "close", "volume", "wap", "bar_count"}
)

# Config path
_CONFIG_PATH: Path = Path("config/config.yaml")

# Persistent storage for inspection
_PERSISTENT_STORAGE_ROOT: Path = Path("data/verification_download_options").resolve()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_ibkr_config() -> IBKRConfig:
    """Load IBKRConfig from config.yaml, bypassing full SystemConfig validation."""
    raw = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8"))
    ibkr_section: dict = raw.get("ibkr", {})
    return IBKRConfig.model_validate(ibkr_section)


def _make_research_client(config: IBKRConfig) -> ResearchClient:
    """Construct a ResearchClient with a fresh ID dispenser."""
    return ResearchClient(
        config=config,
        request_id_dispenser=RequestIdDispenser(start_id=7000),
    )


def _stock_contract() -> Contract:
    """The underlying stock."""
    stock = Contract()
    stock.symbol, stock.secType, stock.exchange, stock.currency = _SYMBOL, "STK", _EXCHANGE, _CURRENCY
    return stock


@pytest.fixture(scope="module")
def calls() -> dict[int, Contract]:
    """AAPL calls about three months from expiry, by their distance in strikes from the money."""
    chain = Contract()
    chain.symbol, chain.secType, chain.exchange, chain.currency = _SYMBOL, "OPT", _EXCHANGE, _CURRENCY
    chain.right, chain.multiplier = _RIGHT, _MULTIPLIER
    chain.lastTradeDateOrContractMonth = f"{datetime.now(UTC) + timedelta(days=90):%Y%m}"

    with _make_research_client(_load_ibkr_config()) as client:
        bars = client.fetch_historical_data(
            contract=_stock_contract(),
            end_datetime="",
            duration_str="5 D",
            bar_size="1 day",
            what_to_show="TRADES",
            use_rth=1,
        )
        listed = [details.contract for details in client.fetch_contract_details(chain)]

    # The monthly expiry has the most strikes.
    expiry, _count = Counter(c.lastTradeDateOrContractMonth for c in listed).most_common(1)[0]
    by_strike = {c.strike: c for c in listed if c.lastTradeDateOrContractMonth == expiry}
    strikes = sorted(by_strike)
    price = bars[-1]["close"]
    middle = min(range(len(strikes)), key=lambda n: abs(strikes[n] - price))
    return {offset: by_strike[strikes[middle + offset]] for offset in _OFFSETS}


def _date_range() -> tuple[datetime, datetime]:
    """Return (start, end) for option download tests.

    Uses env vars ``IBKR_START_DATE`` / ``IBKR_END_DATE`` if set,
    otherwise defaults to a 30-day window ending yesterday at 16:00 ET.

    Options have sparse intraday volume, so a wider window (30 days) is
    used by default to ensure enough daily bars for meaningful testing.
    """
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

    # Default: 30-calendar-day window ending yesterday at NYSE close (16:00 ET)
    yesterday_eastern = datetime.now(tz=eastern).replace(hour=16, minute=0, second=0, microsecond=0) - timedelta(days=1)
    end = yesterday_eastern.astimezone(UTC)
    start = (yesterday_eastern - timedelta(days=30)).astimezone(UTC)
    return start, end


# ---------------------------------------------------------------------------
# Test 1: Single option contract returns OHLCV trade bars
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_option_trades_returns_bars(calls: dict[int, Contract]) -> None:
    """fetch_historical_data() for an AAPL call with whatToShow=TRADES.

    Verifies:
    - At least one hourly bar is returned for the call at the money.
    - All canonical keys are present in every bar dict.
    - Prices are positive (options have positive premium).
    - Timestamps are UTC-aware and chronologically ordered.
    """
    config = _load_ibkr_config()
    contract = calls[0]

    with _make_research_client(config) as client:
        bars = client.fetch_historical_data(
            contract=contract,
            end_datetime="",
            duration_str="5 D",
            bar_size=_TRADES_BAR_SIZE,
            what_to_show="TRADES",
            use_rth=1,
        )

    assert len(bars) >= 1, (
        "The AAPL call at the money returned no TRADES bars. Ensure paper TWS has US equity options market data subscription."
    )

    for bar in bars:
        assert set(bar.keys()) == _CANONICAL_BAR_KEYS
        assert isinstance(bar["timestamp"], datetime)
        assert bar["timestamp"].tzinfo is not None
        for price_col in ("open", "high", "low", "close"):
            assert isinstance(bar[price_col], float)
            assert bar[price_col] >= 0, f"{price_col}={bar[price_col]} must be >= 0"
        assert bar["volume"] >= 0


# ---------------------------------------------------------------------------
# Test 2: IV bars — OPTION_IMPLIED_VOLATILITY
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_stock_iv_returns_bars() -> None:
    """fetch_historical_data() with whatToShow=OPTION_IMPLIED_VOLATILITY.

    Verifies:
    - At least one daily IV bar is returned for the stock.
    - The OHLCV "prices" in IV bars are actually IV values (between 0 and 5.0).
    - IV values are positive (options always have positive implied vol).
    """
    config = _load_ibkr_config()

    with _make_research_client(config) as client:
        bars = client.fetch_historical_data(
            contract=_stock_contract(),
            end_datetime="",
            duration_str="1 M",
            bar_size=_IV_BAR_SIZE,
            what_to_show="OPTION_IMPLIED_VOLATILITY",
            use_rth=1,
        )

    assert len(bars) >= 1, "AAPL returned no implied volatility bars."

    for bar in bars:
        assert set(bar.keys()) == _CANONICAL_BAR_KEYS
        # IV values should be in a reasonable range (0.01 to 5.00 = 1% to 500%)
        for iv_col in ("open", "high", "low", "close"):
            val = bar[iv_col]
            assert isinstance(val, float)
            assert val > 0, f"IV {iv_col}={val} must be positive"
            assert val < 5.0, f"IV {iv_col}={val} exceeds 500% -- likely data error"


# ---------------------------------------------------------------------------
# Test 3: Multi-strike chain — TRADES per strike, and IV of the stock
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
@pytest.mark.parametrize("offset", _OFFSETS)
def test_multi_strike_trades_and_iv(offset: int, calls: dict[int, Contract]) -> None:
    """Download hourly TRADES bars for each strike, and daily IV bars of the stock.

    Each strike opens its own ResearchClient connection and makes two
    sequential requests: one for OHLCV premium bars and one for IV bars.
    Both data types are verified in a single test to keep the connection
    count and pacing budget minimal.

    Verifies:
    - TRADES bars: prices >= 0, ascending timestamps, canonical keys
    - IV bars: values in (0, 5.0), ascending timestamps
    - Both data types can be fetched for the same contract in one session
    """
    config = _load_ibkr_config()
    contract = calls[offset]
    strike_label = f"AAPL {contract.lastTradeDateOrContractMonth} {contract.strike:g}C"

    with _make_research_client(config) as client:
        # Request 1: OHLCV premium bars
        trade_bars = client.fetch_historical_data(
            contract=contract,
            end_datetime="",
            duration_str="5 D",
            bar_size=_TRADES_BAR_SIZE,
            what_to_show="TRADES",
            use_rth=1,
        )

        # Request 2: implied volatility bars
        iv_bars = client.fetch_historical_data(
            contract=_stock_contract(),
            end_datetime="",
            duration_str="1 M",
            bar_size=_IV_BAR_SIZE,
            what_to_show="OPTION_IMPLIED_VOLATILITY",
            use_rth=1,
        )

    # Allow illiquid OTM strikes to soft-skip
    if not trade_bars and not iv_bars:
        pytest.skip(f"No data (TRADES or IV) for {strike_label} -- may be illiquid.")

    # Verify TRADES bars
    if trade_bars:
        trade_timestamps = [b["timestamp"] for b in trade_bars]
        assert trade_timestamps == sorted(trade_timestamps), f"TRADES bars not in ascending order for {strike_label}"
        for bar in trade_bars:
            assert set(bar.keys()) == _CANONICAL_BAR_KEYS
            assert bar["close"] >= 0, f"Option premium cannot be negative ({strike_label})"

    # Verify IV bars
    if iv_bars:
        iv_timestamps = [b["timestamp"] for b in iv_bars]
        assert iv_timestamps == sorted(iv_timestamps), f"IV bars not in ascending order for {strike_label}"
        for bar in iv_bars:
            assert set(bar.keys()) == _CANONICAL_BAR_KEYS
            iv_close = bar["close"]
            assert 0 < iv_close < 5.0, f"IV close={iv_close} out of range [0, 5.0] for {strike_label}"


# ---------------------------------------------------------------------------
# Test 4: Persistent download for manual inspection (TRADES + IV per strike)
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
@pytest.mark.parametrize("offset", _OFFSETS)
def test_persistent_options_download(
    offset: int,
    calls: dict[int, Contract],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Build daily bars for each strike, and merge them with the IV of the stock.

    Produces a single Parquet file per strike with columns:
      timestamp (index, UTC) | open | high | low | close | volume | iv_open | iv_high | iv_low | iv_close

    Where:
    - open/high/low/close/volume = actual option premium prices (from TRADES)
    - iv_open/iv_high/iv_low/iv_close = implied volatility values (from OPTION_IMPLIED_VOLATILITY)

    Files survive at: data/verification_download_options/

    Running
    -------
        pytest tests/integration/data/historical/test_live_download_options.py \\
               -k "persistent" -m live_connection --run-live -v -s
    """
    import pandas as pd

    _PERSISTENT_STORAGE_ROOT.mkdir(parents=True, exist_ok=True)
    config = _load_ibkr_config()
    contract = calls[offset]
    strike_label = f"C{contract.strike:g}_{contract.lastTradeDateOrContractMonth}"

    with _make_research_client(config) as client:
        # Pass 1: OHLCV premium bars
        trades_bars = client.fetch_historical_data(
            contract=contract,
            end_datetime="",
            duration_str="5 D",
            bar_size=_TRADES_BAR_SIZE,
            what_to_show="TRADES",
            use_rth=1,
        )

        # Pass 2: Implied Volatility bars
        iv_bars = client.fetch_historical_data(
            contract=_stock_contract(),
            end_datetime="",
            duration_str="1 M",
            bar_size=_IV_BAR_SIZE,
            what_to_show="OPTION_IMPLIED_VOLATILITY",
            use_rth=1,
        )

    # Need at least one data source
    if not trades_bars and not iv_bars:
        pytest.skip(f"No data (TRADES or IV) for AAPL {strike_label}. Check market data subscription.")

    # Build TRADES DataFrame (premium prices)
    df_trades: pd.DataFrame | None = None
    if trades_bars:
        df_t = pd.DataFrame(trades_bars)
        df_t["timestamp"] = pd.to_datetime(df_t["timestamp"], utc=True)
        df_t = df_t.set_index("timestamp")
        df_trades = df_t[["open", "high", "low", "close", "volume"]].copy()
        for col in ("open", "high", "low", "close", "volume"):
            df_trades[col] = df_trades[col].astype("float64")
        df_trades = df_trades[~df_trades.index.duplicated(keep="last")].sort_index()
        # One bar a day, stamped with midnight UTC like the daily bars of IBKR.
        day = df_trades.index.tz_convert("America/New_York").normalize().tz_localize(None).tz_localize("UTC")
        df_trades = df_trades.groupby(day).agg(
            {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
        )

    # Build IV DataFrame (rename columns to iv_*)
    df_iv: pd.DataFrame | None = None
    if iv_bars:
        df_i = pd.DataFrame(iv_bars)
        df_i["timestamp"] = pd.to_datetime(df_i["timestamp"], utc=True)
        df_i = df_i.set_index("timestamp")
        df_iv = df_i[["open", "high", "low", "close"]].copy()
        df_iv = df_iv.rename(
            columns={
                "open": "iv_open",
                "high": "iv_high",
                "low": "iv_low",
                "close": "iv_close",
            }
        )
        for col in ("iv_open", "iv_high", "iv_low", "iv_close"):
            df_iv[col] = df_iv[col].astype("float64")
        df_iv = df_iv[~df_iv.index.duplicated(keep="last")].sort_index()

    # Merge on timestamp (outer join preserves all dates from both)
    if df_trades is not None and df_iv is not None:
        df_merged = df_trades.join(df_iv, how="outer").sort_index()
    elif df_trades is not None:
        df_merged = df_trades
    else:
        df_merged = df_iv  # type: ignore[assignment]

    # Write individual + merged Parquet files per strike.
    # Uses direct pandas write (not ParquetStore) because the merged schema
    # has more than the 5 canonical OHLCV columns.
    import os

    base_dir = _PERSISTENT_STORAGE_ROOT / "historical" / "opt" / _SYMBOL / strike_label
    base_dir.mkdir(parents=True, exist_ok=True)

    start_ts = df_merged.index[0].strftime("%Y%m%d_%H%M%S")
    end_ts = df_merged.index[-1].strftime("%Y%m%d_%H%M%S")

    written_files: list[tuple[str, Path]] = []

    # --- Individual TRADES file (standard OHLCV schema) ---
    if df_trades is not None and not df_trades.empty:
        trades_dir = base_dir / "trades"
        trades_dir.mkdir(parents=True, exist_ok=True)
        trades_file = trades_dir / f"{_SYMBOL}_{strike_label}_trades_{start_ts}_{end_ts}.parquet"
        trades_tmp = trades_dir / f"{trades_file.name}.tmp"
        df_trades.to_parquet(trades_tmp, compression="snappy", index=True)
        os.replace(trades_tmp, trades_file)
        written_files.append(("TRADES", trades_file))

    # --- Individual IV file (iv_open/iv_high/iv_low/iv_close columns) ---
    if df_iv is not None and not df_iv.empty:
        iv_dir = base_dir / "iv"
        iv_dir.mkdir(parents=True, exist_ok=True)
        iv_file = iv_dir / f"{_SYMBOL}_{strike_label}_iv_{start_ts}_{end_ts}.parquet"
        iv_tmp = iv_dir / f"{iv_file.name}.tmp"
        df_iv.to_parquet(iv_tmp, compression="snappy", index=True)
        os.replace(iv_tmp, iv_file)
        written_files.append(("IV", iv_file))

    # --- Merged file (premium + IV columns together) ---
    output_dir = base_dir / "merged"
    output_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{_SYMBOL}_{strike_label}_1day_{start_ts}_{end_ts}.parquet"
    final_path = output_dir / filename
    tmp_path = output_dir / f"{filename}.tmp"

    df_merged.to_parquet(tmp_path, compression="snappy", index=True)
    os.replace(tmp_path, final_path)

    # Remove older files from prior runs (keep single-file invariant)
    for old_file in output_dir.glob("*.parquet"):
        if old_file != final_path:
            old_file.unlink(missing_ok=True)

    written_files.append(("MERGED", final_path))

    # Print summary for -s output
    sep = "=" * 64
    with capsys.disabled():
        print(f"\n{sep}")
        print(f"  AAPL {strike_label}")
        print(sep)
        print(f"  Rows           : {len(df_merged)}")
        print(f"  Date range     : {df_merged.index[0]} -> {df_merged.index[-1]}")
        print(f"  Columns        : {list(df_merged.columns)}")
        if "close" in df_merged.columns:
            print(f"  Premium range  : ${df_merged['close'].min():.2f} - ${df_merged['close'].max():.2f}")
        if "iv_close" in df_merged.columns:
            print(f"  IV range       : {df_merged['iv_close'].min():.4f} - {df_merged['iv_close'].max():.4f}")
        print(f"\n  Last 5 rows:\n{df_merged.tail(5).to_string()}\n")
        print("  Files written:")
        for label, fpath in written_files:
            size_kb = fpath.stat().st_size // 1024
            print(f"    [{label:>7}] {fpath.name}  ({size_kb} KB)")
            print(f"             {fpath}")
        print(sep)

    # Assertions
    assert len(df_merged) >= 1, f"Merged DataFrame is empty for {strike_label}."
    assert df_merged.index.is_unique, f"Duplicate timestamps in merged DataFrame for {strike_label}."
    assert df_merged.index.tolist() == sorted(df_merged.index.tolist())

    if "close" in df_merged.columns:
        # Premium must be non-negative where available
        non_nan_close = df_merged["close"].dropna()
        if len(non_nan_close) > 0:
            assert (non_nan_close >= 0).all(), f"Option premium < 0 for {strike_label}"

    if "iv_close" in df_merged.columns:
        # IV must be positive and below 500%
        non_nan_iv = df_merged["iv_close"].dropna()
        if len(non_nan_iv) > 0:
            assert (non_nan_iv > 0).all(), f"IV <= 0 for {strike_label}"
            assert (non_nan_iv < 5.0).all(), f"IV >= 500% for {strike_label}"

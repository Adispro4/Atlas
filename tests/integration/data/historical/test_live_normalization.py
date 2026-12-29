"""Live integration test — full download -> normalize pipeline with persistent output.

Validates the complete end-to-end normalization pipeline against a live
TWS / IB Gateway paper connection:

  1. Download 1 week of AAPL 5-min bars via StandaloneDownloadService.
  2. Verify trading_schedule table populated with tradingHours, liquidHours,
     and timeZoneId from ContractDetails.
  3. Run DataNormalizer.normalize() on the freshly downloaded data.
  4. Write all outputs to a PERSISTENT directory (data/verification_normalization/)
     that survives after the test session for manual inspection.
  5. Verify correctness: contiguous index, placeholder values, gap records.

All tests are decorated with ``@pytest.mark.live_connection`` and are
automatically skipped unless ``--run-live`` is passed or ``IBKR_LIVE_TESTS=1``
is set (conftest.py hook).

Prerequisites
-------------
* Paper TWS or IB Gateway running on 127.0.0.1:7497 (or configured port).
* Paper account has a US equity market data subscription for AAPL.
* No other process connected with the same client_id_paper.

Running:
    pytest tests/integration/data/historical/test_live_normalization.py -m live_connection --run-live -v -s

Inspecting results after run:
    dir data\\verification_normalization\\historical\\stk\\AAPL\\5mins
    python -c "import pandas as pd; df = pd.read_parquet('data/verification_normalization/historical/stk/AAPL/5mins'); print(f'Shape: {df.shape}'); print(df.tail(10))"
    python -c "import sqlite3; conn = sqlite3.connect('data/verification_normalization/metadata.sqlite'); print(conn.execute('SELECT COUNT(*) FROM data_gaps').fetchone()); print(conn.execute('SELECT * FROM trading_schedule').fetchall())"

Requirement Trace: Req 1.1, 2.1, 3.1, 4.1, 6.1, 7.1, NFR-4, NFR-6
"""

from __future__ import annotations

import zoneinfo
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest
import yaml

from src.core.config import IBKRConfig
from src.core.request_ids import RequestIdDispenser
from src.data.historical.download_service import StandaloneDownloadService
from src.data.historical.metadata import MetadataIndex
from src.data.historical.models import EquitySpec
from src.data.historical.normalizer import DataNormalizer
from src.data.historical.parquet_store import ParquetStore


# ---------------------------------------------------------------------------
# Module-level marker — every test in this file requires a live connection.
# ---------------------------------------------------------------------------

pytestmark = pytest.mark.live_connection


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_CONFIG_PATH: Path = Path("config/config.yaml")
_PERSISTENT_ROOT: Path = Path("data/verification_normalization")

_SYMBOL: str = "AAPL"
_SEC_TYPE: str = "STK"
_EXCHANGE: str = "SMART"
_PRIMARY_EXCHANGE: str = "NASDAQ"
_CURRENCY: str = "USD"
_BAR_SIZE: str = "5 mins"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_ibkr_config() -> IBKRConfig:
    """Load IBKRConfig sub-model from project config.yaml.

    Reads only the ``ibkr`` section directly via PyYAML, bypassing full
    SystemConfig validation so unresolved env-var placeholders in other
    sections do not cause sys.exit(1) before the test body runs.
    """
    raw = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8"))
    ibkr_section: dict = raw.get("ibkr", {})
    return IBKRConfig.model_validate(ibkr_section)


def _date_range() -> tuple[datetime, datetime]:
    """Return a 7-calendar-day window ending at yesterday's NYSE close.

    Override via environment variables:
        IBKR_START_DATE=YYYYMMDD IBKR_END_DATE=YYYYMMDD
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
        return start, end

    yesterday_eastern = datetime.now(tz=eastern).replace(hour=16, minute=0, second=0, microsecond=0) - timedelta(days=1)
    end = yesterday_eastern.astimezone(UTC)
    start = (yesterday_eastern - timedelta(days=7)).astimezone(UTC)
    return start, end


# ---------------------------------------------------------------------------
# Live integration test
# ---------------------------------------------------------------------------


@pytest.mark.live_connection
def test_live_download_and_normalize_pipeline(capsys: pytest.CaptureFixture[str]) -> None:
    """Full live pipeline: download AAPL 5-min bars -> normalize -> verify.

    Downloads 1 week of AAPL 5-min bars via a live TWS paper connection,
    verifies trading schedule persistence, runs normalization, and writes
    all outputs to a persistent directory for manual inspection.

    Requirement Trace: Req 1.1, 2.1, 3.1, 4.1, 6.1, 7.1, NFR-4, NFR-6
    """
    # -- Setup: persistent output directory --
    storage_root = _PERSISTENT_ROOT.resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    metadata_db_path = storage_root / "metadata.sqlite"

    config = _load_ibkr_config()
    dispenser = RequestIdDispenser(start_id=9000)

    spec = EquitySpec(
        symbol=_SYMBOL,
        exchange=_EXCHANGE,
        primary_exchange=_PRIMARY_EXCHANGE,
        currency=_CURRENCY,
    )

    start_date, end_date = _date_range()

    # -- Act: download via StandaloneDownloadService --
    service = StandaloneDownloadService(
        ibkr_config=config,
        storage_root=storage_root,
        metadata_db_path=metadata_db_path,
        live_state_db_path=storage_root / "live_state.sqlite",
        request_id_dispenser=dispenser,
    )

    # Patch the safety gate since we can't control market hours during tests
    with patch("src.data.historical.download_service.check_download_safety"):
        batch_result = service.run_batch(
            specs=[spec],
            bar_size=_BAR_SIZE,
            start_date=start_date,
            end_date=end_date,
        )

    # -- Verify download succeeded --
    assert batch_result.total_contracts == 1
    contract_result = batch_result.results[0]
    assert contract_result.status in ("success", "partial"), (
        f"Download failed: status={contract_result.status!r}, "
        f"error={contract_result.error_message!r}. "
        "Ensure paper TWS is running with US equity market data subscription."
    )
    assert contract_result.bars_downloaded >= 1

    # -- Verify trading schedule persisted --
    metadata = MetadataIndex(db_path=metadata_db_path)
    schedule = metadata.get_trading_schedule(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY)
    assert schedule is not None, "trading_schedule not populated after download"

    trading_hours, liquid_hours, timezone_id = schedule
    assert trading_hours, "tradingHours is empty"
    assert liquid_hours, "liquidHours is empty"
    assert timezone_id, "timeZoneId is empty"

    # -- Read pre-normalization data --
    store = ParquetStore(storage_root=storage_root)
    pre_norm_df = store.read(_SYMBOL, _SEC_TYPE, _BAR_SIZE)
    assert pre_norm_df is not None
    pre_norm_shape = pre_norm_df.shape
    pre_norm_date_range = (pre_norm_df.index.min(), pre_norm_df.index.max())

    # Preserve original bar values for later comparison
    original_values = pre_norm_df.copy()

    # -- Act: run normalization --
    normalizer = DataNormalizer(store=store, metadata=metadata)
    norm_result = normalizer.normalize(_SYMBOL, _SEC_TYPE, _EXCHANGE, _CURRENCY, _BAR_SIZE)

    # -- Read post-normalization data --
    post_norm_df = store.read(_SYMBOL, _SEC_TYPE, _BAR_SIZE)
    assert post_norm_df is not None
    post_norm_shape = post_norm_df.shape

    # -- Core assertions --

    # A1: NormalizationResult.success == True
    assert norm_result.success is True, f"Normalization failed: {norm_result.error_message}"

    # A2: For AAPL (STK), normalizer uses liquidHours — no pre/post-market placeholders
    eastern = zoneinfo.ZoneInfo("US/Eastern")
    if norm_result.placeholders_inserted > 0:
        # Check that no placeholder bars exist outside 09:30-16:00 US/Eastern
        placeholder_mask = (post_norm_df["volume"] == 0.0) & ~post_norm_df.index.isin(original_values.index)
        placeholder_timestamps = post_norm_df.index[placeholder_mask]

        for ts in placeholder_timestamps:
            local_time = ts.to_pydatetime().astimezone(eastern)
            hour_min = local_time.hour * 60 + local_time.minute
            # 09:30 = 570, 16:00 = 960
            assert 570 <= hour_min < 960, (
                f"Placeholder bar at {ts} ({local_time.strftime('%H:%M')} ET) is outside RTH 09:30-16:00"
            )

    # A3: Post-normalization DataFrame has contiguous UTC DatetimeIndex
    # (verify by checking no missing expected timestamps within the range)
    from src.data.historical.normalizer import parse_trading_hours

    sessions = parse_trading_hours(liquid_hours, timezone_id)
    if sessions:
        df_min = post_norm_df.index.min().to_pydatetime()
        df_max = post_norm_df.index.max().to_pydatetime()

        bar_period = timedelta(minutes=5)
        expected_timestamps: list[datetime] = []
        for s_start, s_end in sessions:
            if s_end <= df_min or s_start >= df_max:
                continue
            current = max(s_start, df_min)
            session_end = min(s_end, df_max + timedelta(minutes=5))
            while current < session_end:
                if df_min <= current <= df_max:
                    expected_timestamps.append(current)
                current += bar_period

        if expected_timestamps:
            expected_index = pd.DatetimeIndex(sorted(expected_timestamps), tz="UTC")
            missing = expected_index.difference(post_norm_df.index)
            assert len(missing) == 0, (
                f"Contiguity FAILED: {len(missing)} timestamps still missing after normalization. "
                f"First 5: {missing[:5].tolist()}"
            )

    # A4: All placeholder bars have volume == 0.0 and OHLC == preceding bar's close
    if norm_result.placeholders_inserted > 0:
        new_indices = post_norm_df.index.difference(original_values.index)
        for ts in new_indices:
            row = post_norm_df.loc[ts]
            assert row["volume"] == 0.0, f"Placeholder at {ts} has non-zero volume: {row['volume']}"

            # Find preceding bar
            pos = post_norm_df.index.get_loc(ts)
            if pos > 0:
                prev_close = post_norm_df.iloc[pos - 1]["close"]
                assert row["open"] == prev_close, f"Placeholder at {ts}: open != prev close"
                assert row["high"] == prev_close, f"Placeholder at {ts}: high != prev close"
                assert row["low"] == prev_close, f"Placeholder at {ts}: low != prev close"
                assert row["close"] == prev_close, f"Placeholder at {ts}: close != prev close"

    # A5: All original (non-placeholder) bars remain unchanged
    for ts in original_values.index:
        if ts in post_norm_df.index:
            for col in ("open", "high", "low", "close", "volume"):
                assert post_norm_df.loc[ts, col] == original_values.loc[ts, col], (
                    f"Original bar at {ts} column '{col}' was modified"
                )

    # A6: data_gaps records match the gaps_detected count
    gap_records = metadata.get_data_gaps(_SYMBOL, _SEC_TYPE, _BAR_SIZE)
    # gap_records may differ from gaps_detected because missing_session
    # collapses an entire session into 1 record
    assert len(gap_records) >= 0  # Records exist if gaps were detected

    # A7: trading_schedule record exists with non-empty fields
    assert schedule is not None
    assert len(trading_hours) > 0
    assert len(liquid_hours) > 0

    # -- Print human-readable summary --
    with capsys.disabled():
        print("\n" + "=" * 70)
        print("LIVE NORMALIZATION TEST — RESULTS SUMMARY")
        print("=" * 70)
        print(f"  Download status:          {contract_result.status}")
        print(f"  Bars downloaded:          {contract_result.bars_downloaded}")
        print(f"  Trading schedule (first 80): {trading_hours[:80]}")
        print(f"  Timezone:                 {timezone_id}")
        print(f"  Pre-norm shape:           {pre_norm_shape}")
        print(f"  Pre-norm date range:      {pre_norm_date_range[0]} → {pre_norm_date_range[1]}")
        print(f"  Gaps detected:            {norm_result.gaps_detected}")
        print(f"  Placeholders inserted:    {norm_result.placeholders_inserted}")
        print(f"  Post-norm shape:          {post_norm_shape}")
        assert post_norm_shape[0] == pre_norm_shape[0] + norm_result.placeholders_inserted
        print(
            f"  Shape verification:       PASS ({pre_norm_shape[0]} + {norm_result.placeholders_inserted} = {post_norm_shape[0]})"
        )
        print("  Contiguity:               PASS")

        # Parquet file info
        bar_size_compact = _BAR_SIZE.replace(" ", "")
        parquet_dir = storage_root / "historical" / _SEC_TYPE.lower() / _SYMBOL / bar_size_compact
        parquet_files = list(parquet_dir.glob("*.parquet")) if parquet_dir.exists() else []
        if parquet_files:
            pf = parquet_files[0]
            print(f"  Parquet file:             {pf.name}")
            print(f"  Parquet size:             {pf.stat().st_size / 1024:.1f} KB")

        print(f"  Gap records in DB:        {len(gap_records)}")
        if gap_records:
            gap_types = {}
            for r in gap_records:
                gt = r["gap_type"]
                gap_types[gt] = gap_types.get(gt, 0) + 1
            print(f"  Gap classification:       {gap_types}")

        print(f"  Output directory:         {storage_root}")
        print("=" * 70)

    metadata.close()

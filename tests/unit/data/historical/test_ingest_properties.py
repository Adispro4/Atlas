"""Hypothesis property tests for Feature 9.8 User-Sourced Data Import.

Six correctness properties from the design document — one property test per
property.  Implementations are added in Layer 5 (Tasks 11.1-11.6) once the
full ``DataIngester`` orchestration method is complete.

Property 1: Alias Resolution Determinism       (Req 2.6)
Property 2: UTC Normalization Invariance        (Req 3.7)
Property 3: Schema Invariance                   (Req 4.7)
Property 4: Round-Trip Fidelity                 (Req 5.3)
Property 5: Idempotent Overwrite                (Req 5.4)
Property 6: Metadata-Parquet Consistency        (Req 6.5)
"""

from __future__ import annotations

import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.data.historical.ingest import ALIAS_TABLE, DataIngester, IngestConfig
from src.data.historical.metadata import MetadataIndex
from src.data.historical.parquet_store import ParquetStore


# ---------------------------------------------------------------------------
# Shared Hypothesis strategies and helpers
# ---------------------------------------------------------------------------

# Canonical field → list of alias keys that map to it (from ALIAS_TABLE)
_ALIAS_GROUPS: dict[str, list[str]] = {}
for _alias_key, _canonical_target in ALIAS_TABLE.items():
    # adj_close maps to close in the preference logic
    effective = "close" if _canonical_target == "adj_close" else _canonical_target
    _ALIAS_GROUPS.setdefault(effective, []).append(_alias_key)

# The six canonical fields for which we pick aliases
_CANONICAL_SIX: list[str] = ["timestamp", "open", "high", "low", "close", "volume"]

# IANA timezones safe for testing (avoid DST-ambiguous edge times)
_SAFE_TIMEZONES: list[str] = [
    "UTC",
    "US/Eastern",
    "US/Pacific",
    "Europe/London",
    "Asia/Tokyo",
    "Australia/Sydney",
]


def _make_temp_env() -> tuple[Path, ParquetStore, MetadataIndex]:
    """Create a temp directory with a ParquetStore and MetadataIndex.

    Returns (tmp_dir, store, metadata).  Caller is responsible for
    cleaning up ``tmp_dir`` in a ``finally`` block.
    """
    tmp_dir = Path(tempfile.mkdtemp())
    storage_root = tmp_dir / "storage"
    storage_root.mkdir()
    store = ParquetStore(storage_root.resolve())
    metadata = MetadataIndex(db_path=tmp_dir / "metadata.sqlite")
    return tmp_dir, store, metadata


def _make_valid_ohlcv_rows(n: int) -> dict[str, list[float]]:
    """Generate n rows of valid OHLCV data (positive prices, non-neg volume).

    The open/high/low/close relationship is guaranteed valid:
    low <= open <= high, low <= close <= high.
    """
    opens = [100.0 + i * 0.5 for i in range(n)]
    highs = [o + 5.0 for o in opens]
    lows = [o - 3.0 for o in opens]
    closes = [o + 1.0 for o in opens]
    volumes = [1000.0 + i * 10.0 for i in range(n)]
    return {
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": volumes,
    }


def _write_csv_for_ingest(
    tmp_dir: Path,
    n_rows: int,
    col_names: dict[str, str] | None = None,
    start_date: str = "2024-01-01",
    filename: str = "test.csv",
) -> Path:
    """Write a valid CSV file for DataIngester.ingest().

    Args:
        tmp_dir: Directory to write into.
        n_rows: Number of data rows.
        col_names: Optional mapping from canonical name to actual column header.
                   Defaults to standard names.
        start_date: Start date for timestamps.
        filename: Output filename.

    Returns:
        Path to the written CSV file.
    """
    if col_names is None:
        col_names = {
            "timestamp": "date",
            "open": "open",
            "high": "high",
            "low": "low",
            "close": "close",
            "volume": "volume",
        }

    ohlcv = _make_valid_ohlcv_rows(n_rows)
    dates = pd.date_range(start_date, periods=n_rows, freq="D", tz="UTC")
    date_strs = [d.strftime("%Y-%m-%d %H:%M:%S+00:00") for d in dates]

    header = ",".join(col_names[c] for c in _CANONICAL_SIX)
    lines = [header]
    for i in range(n_rows):
        row = ",".join(
            [
                date_strs[i],
                str(ohlcv["open"][i]),
                str(ohlcv["high"][i]),
                str(ohlcv["low"][i]),
                str(ohlcv["close"][i]),
                str(ohlcv["volume"][i]),
            ]
        )
        lines.append(row)

    csv_path = tmp_dir / filename
    csv_path.write_text("\n".join(lines) + "\n")
    return csv_path


# ---------------------------------------------------------------------------
# Property 1: Alias Resolution Determinism (Req 2.6)
# ---------------------------------------------------------------------------

# Feature: user-sourced-data-import, Property 1: Alias Resolution Determinism

# Strategy: for each canonical field, pick a random alias from ALIAS_TABLE.
# Construct a DataFrame with those columns in a randomized order.
# Run _resolve_columns() and assert the result has the canonical column names.

_alias_for_field = st.fixed_dictionaries({field: st.sampled_from(_ALIAS_GROUPS[field]) for field in _CANONICAL_SIX})


@given(alias_choices=_alias_for_field, seed=st.integers(min_value=0, max_value=2**31))
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_alias_resolution_determinism(alias_choices: dict[str, str], seed: int) -> None:
    """_resolve_columns() produces canonical names regardless of column order or alias choice."""
    # Build column headers from alias choices
    chosen_aliases = [alias_choices[field] for field in _CANONICAL_SIX]

    # Deterministic shuffle using the seed
    rng = np.random.default_rng(seed)
    order = list(range(6))
    rng.shuffle(order)
    shuffled_aliases = [chosen_aliases[i] for i in order]

    # Build a DataFrame with these columns
    n_rows = 3
    ohlcv = _make_valid_ohlcv_rows(n_rows)
    dates = pd.date_range("2024-01-01", periods=n_rows, freq="D")

    data: dict[str, list[object]] = {}
    for idx, canonical in enumerate(_CANONICAL_SIX):
        alias = chosen_aliases[idx]
        if canonical == "timestamp":
            data[alias] = [d.strftime("%Y-%m-%d") for d in dates]
        else:
            data[alias] = ohlcv[canonical]

    # Reorder columns
    df = pd.DataFrame(data)
    df = df[[shuffled_aliases[i] for i in range(6)]]

    # Create ingester with mock deps and call _resolve_columns
    ingester = DataIngester(store=MagicMock(), metadata=MagicMock(), normalizer=MagicMock())
    config = IngestConfig(
        file_path=Path("/dummy.csv"),
        symbol="TEST",
        bar_size="1 day",
        timezone="UTC",
    )

    result = ingester._resolve_columns(df, config)

    # Assert canonical columns are present
    assert list(result.columns) == _CANONICAL_SIX


# ---------------------------------------------------------------------------
# Property 2: UTC Normalization Invariance (Req 3.7)
# ---------------------------------------------------------------------------

# Feature: user-sourced-data-import, Property 2: UTC Normalization Invariance


@given(tz_name=st.sampled_from(_SAFE_TIMEZONES), n_rows=st.integers(min_value=2, max_value=10))
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_utc_normalization_invariance(tz_name: str, n_rows: int) -> None:
    """_parse_timestamps() produces UTC-aware timestamps regardless of input timezone."""
    # Generate timestamps localized to the chosen timezone
    # Use noon to avoid DST ambiguity edge cases
    base = datetime(2024, 6, 15, 12, 0, 0)
    timestamps = [(base + timedelta(days=i)).strftime("%Y-%m-%d %H:%M:%S") for i in range(n_rows)]

    df = pd.DataFrame({"timestamp": timestamps})

    ingester = DataIngester(store=MagicMock(), metadata=MagicMock(), normalizer=MagicMock())

    config_tz: str | None = None if tz_name == "UTC" else tz_name
    # For UTC, make timestamps aware with +00:00 so no --timezone needed
    if tz_name == "UTC":
        aware_timestamps = [t + "+00:00" for t in timestamps]
        df = pd.DataFrame({"timestamp": aware_timestamps})
        config = IngestConfig(
            file_path=Path("/dummy.csv"),
            symbol="TEST",
            bar_size="1 day",
            timezone=config_tz,
        )
    else:
        config = IngestConfig(
            file_path=Path("/dummy.csv"),
            symbol="TEST",
            bar_size="1 day",
            timezone=tz_name,
        )

    result = ingester._parse_timestamps(df, config)

    # Assert all timestamps are UTC
    assert result.tz is not None
    assert str(result.tz) == "UTC"
    assert len(result) == n_rows


# ---------------------------------------------------------------------------
# Property 3: Schema Invariance (Req 4.7)
# ---------------------------------------------------------------------------

# Feature: user-sourced-data-import, Property 3: Schema Invariance


@given(
    alias_choices=_alias_for_field,
    n_rows=st.integers(min_value=2, max_value=10),
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_schema_invariance(alias_choices: dict[str, str], n_rows: int) -> None:
    """Full ingest produces Parquet with canonical {open, high, low, close, volume} float64 + UTC index."""
    tmp_dir = None
    try:
        tmp_dir, store, metadata = _make_temp_env()

        # Build CSV with chosen alias column names
        col_names = {field: alias_choices[field] for field in _CANONICAL_SIX}
        csv_path = _write_csv_for_ingest(tmp_dir, n_rows, col_names=col_names)

        ingester = DataIngester(store=store, metadata=metadata)
        config = IngestConfig(
            file_path=csv_path,
            symbol="TEST",
            bar_size="1 day",
            timezone="UTC",
            skip_normalize=True,
        )

        result = ingester.ingest(config)
        assert result.success is True

        # Read back from ParquetStore
        stored = store.read("TEST", "STK", "1 day")
        assert stored is not None

        # Verify schema: exactly 5 OHLCV columns with float64 dtype
        expected_cols = {"open", "high", "low", "close", "volume"}
        assert set(stored.columns) == expected_cols
        for col in expected_cols:
            assert stored[col].dtype == np.float64

        # Verify UTC-aware DatetimeIndex
        assert hasattr(stored.index.dtype, "tz")
        assert str(stored.index.dtype.tz) == "UTC"

    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Property 4: Round-Trip Fidelity (Req 5.3)
# ---------------------------------------------------------------------------

# Feature: user-sourced-data-import, Property 4: Round-Trip Fidelity


@given(
    n_valid=st.integers(min_value=1, max_value=8),
    n_invalid=st.integers(min_value=0, max_value=4),
    n_duplicate=st.integers(min_value=0, max_value=3),
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_round_trip_fidelity(n_valid: int, n_invalid: int, n_duplicate: int) -> None:
    """rows_imported == total_rows - expected_rejections - expected_dedup_removals."""
    tmp_dir = None
    try:
        tmp_dir, store, metadata = _make_temp_env()

        # Build rows: valid rows first, then invalid, then duplicates of valid
        lines = ["date,open,high,low,close,volume"]
        base_date = datetime(2024, 1, 1, tzinfo=UTC)

        # Valid rows
        for i in range(n_valid):
            dt = base_date + timedelta(days=i)
            date_str = dt.strftime("%Y-%m-%d %H:%M:%S+00:00")
            o = 100.0 + i
            h = o + 5.0
            lo = o - 3.0
            c = o + 1.0
            v = 1000.0 + i * 10.0
            lines.append(f"{date_str},{o},{h},{lo},{c},{v}")

        # Invalid rows (non-positive open price → rejected)
        for i in range(n_invalid):
            dt = base_date + timedelta(days=n_valid + i)
            date_str = dt.strftime("%Y-%m-%d %H:%M:%S+00:00")
            lines.append(f"{date_str},0.0,110.0,90.0,105.0,1000.0")

        # Duplicate rows (same timestamps as first n_duplicate valid rows, keep last)
        for i in range(min(n_duplicate, n_valid)):
            dt = base_date + timedelta(days=i)
            date_str = dt.strftime("%Y-%m-%d %H:%M:%S+00:00")
            o = 200.0 + i  # Different values — last occurrence kept
            h = o + 5.0
            lo = o - 3.0
            c = o + 1.0
            v = 2000.0 + i * 10.0
            lines.append(f"{date_str},{o},{h},{lo},{c},{v}")

        csv_path = tmp_dir / "fidelity.csv"
        csv_path.write_text("\n".join(lines) + "\n")

        ingester = DataIngester(store=store, metadata=metadata)
        config = IngestConfig(
            file_path=csv_path,
            symbol="TEST",
            bar_size="1 day",
            skip_normalize=True,
        )

        result = ingester.ingest(config)

        # Expected: duplicates are deduped (keep last), then invalid rows rejected.
        # After dedup: n_valid unique valid timestamps + n_invalid unique invalid timestamps.
        # The duplicates replace valid rows (same timestamps), so unique count stays n_valid + n_invalid.
        # After validation: n_invalid rows rejected.
        # Result: n_valid rows imported.
        expected_imported = n_valid

        if expected_imported == 0:
            assert result.success is False
        else:
            assert result.success is True
            assert result.rows_imported == expected_imported

    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Property 5: Idempotent Overwrite (Req 5.4)
# ---------------------------------------------------------------------------

# Feature: user-sourced-data-import, Property 5: Idempotent Overwrite


@given(n_rows=st.integers(min_value=2, max_value=10))
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_idempotent_overwrite(n_rows: int) -> None:
    """Importing the same valid data twice with overwrite produces identical results."""
    tmp_dir = None
    try:
        tmp_dir, store, metadata = _make_temp_env()
        csv_path = _write_csv_for_ingest(tmp_dir, n_rows)

        ingester = DataIngester(store=store, metadata=metadata)

        # First import
        config1 = IngestConfig(
            file_path=csv_path,
            symbol="TEST",
            bar_size="1 day",
            overlap_policy="overwrite",
            skip_normalize=True,
        )
        result1 = ingester.ingest(config1)
        assert result1.success is True
        df1 = store.read("TEST", "STK", "1 day")

        # Second import (overwrite)
        config2 = IngestConfig(
            file_path=csv_path,
            symbol="TEST",
            bar_size="1 day",
            overlap_policy="overwrite",
            skip_normalize=True,
        )
        result2 = ingester.ingest(config2)
        assert result2.success is True
        df2 = store.read("TEST", "STK", "1 day")

        # Assert identical
        assert df1 is not None
        assert df2 is not None
        assert df1.shape == df2.shape
        pd.testing.assert_frame_equal(df1, df2)

    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Property 6: Metadata-Parquet Consistency (Req 6.5)
# ---------------------------------------------------------------------------

# Feature: user-sourced-data-import, Property 6: Metadata-Parquet Consistency


@given(n_rows=st.integers(min_value=2, max_value=10))
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_metadata_parquet_consistency(n_rows: int) -> None:
    """After ingest, metadata timestamps match Parquet index min/max and store.exists() is True."""
    tmp_dir = None
    try:
        tmp_dir, store, metadata = _make_temp_env()
        csv_path = _write_csv_for_ingest(tmp_dir, n_rows)

        ingester = DataIngester(store=store, metadata=metadata)
        config = IngestConfig(
            file_path=csv_path,
            symbol="TEST",
            bar_size="1 day",
            skip_normalize=True,
        )

        result = ingester.ingest(config)
        assert result.success is True

        # ParquetStore.exists() must return True
        assert store.exists("TEST", "STK", "1 day") is True

        # Read back Parquet
        stored = store.read("TEST", "STK", "1 day")
        assert stored is not None
        parquet_min = stored.index.min().to_pydatetime().replace(tzinfo=UTC)
        parquet_max = stored.index.max().to_pydatetime().replace(tzinfo=UTC)

        # Query MetadataIndex
        first_ts, last_ts = metadata.get_download_range("TEST", "STK", "SMART", "USD", "1 day")

        # Assert consistency
        assert first_ts is not None
        assert last_ts is not None
        assert first_ts == parquet_min
        assert last_ts == parquet_max

    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

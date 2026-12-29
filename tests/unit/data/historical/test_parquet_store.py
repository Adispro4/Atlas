"""Unit and property tests for ParquetStore (src/data/historical/parquet_store.py).

Coverage targets per tasks.md §4.2, §4.3, §4.4, §4.5:

Unit tests (example-based)
───────────────────────────
* write() creates correct directory structure and file with expected name
* Filename format matches {symbol}_{barsize}_{start}_{end}.parquet
* read() returns None for non-existent symbol
* read() returns correct DataFrame for existing file (round-trip equality)
* Append deduplicates overlapping timestamps (keeps last occurrence)
* Append produces sorted result (ascending timestamps)
* Append renames file to reflect updated start/end timestamps
* Single-file invariant: only one .parquet file after multiple writes
* _validate_schema() rejects DataFrame with missing columns
* _validate_schema() rejects DataFrame with extra columns
* _validate_schema() rejects DataFrame with wrong dtypes
* _validate_schema() rejects DataFrame with naive (tz-unaware) DatetimeIndex
* _validate_schema() rejects DataFrame with non-DatetimeIndex
* Constructor raises ValueError on relative path
* OSError propagates on directory creation failure

Property tests (Hypothesis)
────────────────────────────
* Property 8: Single-file invariant — exactly one Parquet file after N writes
* Property 9: Append produces deduplicated, sorted result
* Property 10: Schema validation rejects non-canonical DataFrames

All tests use pytest's ``tmp_path`` fixture for ephemeral storage.
No live TWS connection is required.
"""

from __future__ import annotations

import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.data.historical.parquet_store import (
    _CANONICAL_COLUMNS,
    _FILENAME_TS_FORMAT,
    ParquetStore,
)


# ---------------------------------------------------------------------------
# DataFrame factory helpers
# ---------------------------------------------------------------------------

_FILENAME_PATTERN = re.compile(
    r"^(?P<symbol>[^_]+)_(?P<barsize>[^_]+)_"
    r"(?P<start>\d{8}_\d{6})_(?P<end>\d{8}_\d{6})\.parquet$"
)


def _make_ohlcv(
    start: datetime,
    n_bars: int,
    freq: str = "5min",
    seed: int = 42,
) -> pd.DataFrame:
    """Return a minimal valid OHLCV DataFrame with a UTC DatetimeIndex.

    Args:
        start:  First bar timestamp (UTC-aware).
        n_bars: Number of bars to generate.
        freq:   Pandas frequency string for the DatetimeIndex.
        seed:   NumPy RNG seed for reproducibility.

    Returns:
        DataFrame with columns (open, high, low, close, volume), all float64,
        indexed by a UTC DatetimeIndex.
    """
    rng = np.random.default_rng(seed)
    index = pd.date_range(start=start, periods=n_bars, freq=freq, tz=UTC)
    base = rng.uniform(100.0, 200.0, n_bars)
    data = {
        "open": base.astype(np.float64),
        "high": (base + rng.uniform(0.0, 2.0, n_bars)).astype(np.float64),
        "low": (base - rng.uniform(0.0, 2.0, n_bars)).astype(np.float64),
        "close": (base + rng.uniform(-1.0, 1.0, n_bars)).astype(np.float64),
        "volume": rng.uniform(1000.0, 50000.0, n_bars).astype(np.float64),
    }
    df = pd.DataFrame(data, index=index)
    df.index.name = "timestamp"
    return df


def _make_store(tmp_path: Path) -> ParquetStore:
    return ParquetStore(storage_root=tmp_path)


# ---------------------------------------------------------------------------
# Constructor validation
# ---------------------------------------------------------------------------


class TestConstructor:
    def test_absolute_path_succeeds(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        assert store is not None

    def test_relative_path_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="absolute"):
            ParquetStore(storage_root=Path("relative/path"))

    def test_dot_relative_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="absolute"):
            ParquetStore(storage_root=Path("./data"))


# ---------------------------------------------------------------------------
# _compact_bar_size
# ---------------------------------------------------------------------------


class TestCompactBarSize:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("5 mins", "5mins"),
            ("1 day", "1day"),
            ("1 hour", "1hour"),
            ("15 mins", "15mins"),
            ("30 secs", "30secs"),
            ("1 min", "1min"),
        ],
    )
    def test_strips_spaces(self, tmp_path: Path, raw: str, expected: str) -> None:
        store = _make_store(tmp_path)
        assert store._compact_bar_size(raw) == expected


# ---------------------------------------------------------------------------
# _resolve_dir
# ---------------------------------------------------------------------------


class TestResolveDir:
    def test_path_structure(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        result = store._resolve_dir("STK", "AAPL", "5 mins")
        assert result == tmp_path / "STK" / "AAPL" / "5mins"

    def test_bar_size_compacted_in_path(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        result = store._resolve_dir("FUT", "ES", "1 day")
        assert "1day" in str(result)
        assert " " not in str(result)


# ---------------------------------------------------------------------------
# _build_filename
# ---------------------------------------------------------------------------


class TestBuildFilename:
    def test_format_matches_pattern(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        start = datetime(2024, 1, 1, 9, 30, tzinfo=UTC)
        df = _make_ohlcv(start, 10)
        name = store._build_filename("AAPL", "5 mins", df)
        assert _FILENAME_PATTERN.match(name), f"Filename {name!r} does not match pattern"

    def test_symbol_in_filename(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        name = store._build_filename("MSFT", "1 day", df)
        assert name.startswith("MSFT_")

    def test_compacted_barsize_in_filename(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        name = store._build_filename("AAPL", "5 mins", df)
        assert "_5mins_" in name

    def test_start_and_end_timestamps_embedded(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        start = datetime(2024, 3, 15, 9, 30, 0, tzinfo=UTC)
        df = _make_ohlcv(start, 5, freq="5min")
        name = store._build_filename("AAPL", "5 mins", df)
        m = _FILENAME_PATTERN.match(name)
        assert m is not None
        assert m.group("start") == start.strftime(_FILENAME_TS_FORMAT)


# ---------------------------------------------------------------------------
# _validate_schema
# ---------------------------------------------------------------------------


class TestValidateSchema:
    def test_valid_dataframe_passes(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        store._validate_schema(df)  # Must not raise.

    def test_missing_column_raises(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5).drop(columns=["volume"])
        with pytest.raises(ValueError, match="missing canonical columns"):
            store._validate_schema(df)

    def test_extra_column_raises(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        df["extra"] = 0.0
        with pytest.raises(ValueError, match="unexpected"):
            store._validate_schema(df)

    def test_wrong_dtype_raises(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        df["close"] = df["close"].astype(int)  # int, not float64
        with pytest.raises(ValueError, match="dtype"):
            store._validate_schema(df)

    def test_naive_index_raises(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        df.index = df.index.tz_localize(None)  # strip timezone
        with pytest.raises(ValueError, match="timezone"):
            store._validate_schema(df)

    def test_non_datetimeindex_raises(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        df.index = range(len(df))  # type: ignore[assignment]
        with pytest.raises(ValueError, match="DatetimeIndex"):
            store._validate_schema(df)

    def test_non_utc_timezone_raises(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        df.index = df.index.tz_convert("US/Eastern")
        with pytest.raises(ValueError, match="UTC"):
            store._validate_schema(df)

    def test_empty_dataframe_raises(self, tmp_path: Path) -> None:
        """Zero-row DataFrames must be rejected — no 0-row Parquet files allowed."""
        store = _make_store(tmp_path)
        # Build a valid schema but with 0 rows.
        empty_df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5).iloc[0:0]
        with pytest.raises(ValueError, match="empty"):
            store._validate_schema(empty_df)

    def test_empty_dataframe_write_raises(self, tmp_path: Path) -> None:
        """write() must reject an empty DataFrame before touching the filesystem."""
        store = _make_store(tmp_path)
        empty_df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5).iloc[0:0]
        with pytest.raises(ValueError, match="empty"):
            store.write(empty_df, "AAPL", "STK", "5 mins")
        target_dir = tmp_path / "STK" / "AAPL" / "5mins"
        assert not any(target_dir.glob("*.parquet"))


# ---------------------------------------------------------------------------
# read() — absence
# ---------------------------------------------------------------------------


class TestReadAbsent:
    def test_returns_none_for_nonexistent_symbol(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        result = store.read("AAPL", "STK", "1 day")
        assert result is None

    def test_returns_none_for_different_bar_size(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        store.write(df, "AAPL", "STK", "5 mins")
        result = store.read("AAPL", "STK", "1 day")
        assert result is None


# ---------------------------------------------------------------------------
# write() and read() — round-trip
# ---------------------------------------------------------------------------


class TestWriteRead:
    def test_write_creates_parquet_file(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 10)
        path = store.write(df, "AAPL", "STK", "5 mins")
        assert path.exists()
        assert path.suffix == ".parquet"

    def test_directory_structure_correct(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        path = store.write(df, "AAPL", "STK", "5 mins")
        expected_dir = tmp_path / "STK" / "AAPL" / "5mins"
        assert path.parent == expected_dir

    def test_filename_matches_canonical_format(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 3, 15, 9, 30, tzinfo=UTC), 10)
        path = store.write(df, "AAPL", "STK", "5 mins")
        assert _FILENAME_PATTERN.match(path.name), f"Filename {path.name!r} does not match expected pattern"

    def test_round_trip_data_equality(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        start = datetime(2024, 1, 1, tzinfo=UTC)
        df = _make_ohlcv(start, 20)
        store.write(df, "AAPL", "STK", "5 mins")
        result = store.read("AAPL", "STK", "5 mins")
        assert result is not None
        # Parquet round-trips do not preserve DatetimeIndex.freq metadata.
        # Compare data content only, ignoring the freq attribute.
        pd.testing.assert_frame_equal(
            result,
            df,
            check_freq=False,
        )

    def test_returns_path_to_written_file(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        path = store.write(df, "AAPL", "STK", "1 day")
        assert path.is_file()

    def test_invalid_schema_raises_before_write(self, tmp_path: Path) -> None:
        """write() must validate before touching the filesystem."""
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5).drop(columns=["close"])
        with pytest.raises(ValueError, match="missing canonical columns"):
            store.write(df, "AAPL", "STK", "5 mins")
        target_dir = tmp_path / "STK" / "AAPL" / "5mins"
        assert not any(target_dir.glob("*.parquet"))


# ---------------------------------------------------------------------------
# write() — single-file invariant and append semantics
# ---------------------------------------------------------------------------


class TestAppendAndSingleFileInvariant:
    def test_single_file_after_first_write(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        store.write(df, "AAPL", "STK", "5 mins")
        target_dir = tmp_path / "STK" / "AAPL" / "5mins"
        assert len(list(target_dir.glob("*.parquet"))) == 1

    def test_single_file_after_second_write(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df1 = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        df2 = _make_ohlcv(datetime(2024, 1, 6, tzinfo=UTC), 5)
        store.write(df1, "AAPL", "STK", "5 mins")
        store.write(df2, "AAPL", "STK", "5 mins")
        target_dir = tmp_path / "STK" / "AAPL" / "5mins"
        parquet_files = list(target_dir.glob("*.parquet"))
        assert len(parquet_files) == 1

    def test_single_file_after_five_writes(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        for week in range(5):
            start = datetime(2024, 1, 1, tzinfo=UTC) + timedelta(weeks=week)
            df = _make_ohlcv(start, 5, seed=week)
            store.write(df, "MSFT", "STK", "1 day")
        target_dir = tmp_path / "STK" / "MSFT" / "1day"
        assert len(list(target_dir.glob("*.parquet"))) == 1

    def test_append_merges_non_overlapping_ranges(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df1 = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5, freq="1D")
        df2 = _make_ohlcv(datetime(2024, 1, 6, tzinfo=UTC), 5, freq="1D")
        store.write(df1, "AAPL", "STK", "1 day")
        store.write(df2, "AAPL", "STK", "1 day")
        result = store.read("AAPL", "STK", "1 day")
        assert result is not None
        assert len(result) == 10

    def test_append_deduplicates_overlapping_timestamps(self, tmp_path: Path) -> None:
        """Overlapping timestamps: incoming bar wins (keep='last')."""
        store = _make_store(tmp_path)
        start = datetime(2024, 1, 1, tzinfo=UTC)
        df1 = _make_ohlcv(start, 5, freq="1D", seed=1)
        df2 = _make_ohlcv(start, 5, freq="1D", seed=2)  # same timestamps, different values

        store.write(df1, "AAPL", "STK", "1 day")
        store.write(df2, "AAPL", "STK", "1 day")
        result = store.read("AAPL", "STK", "1 day")

        assert result is not None
        assert len(result) == 5  # not 10 — duplicates removed

        # The close column must match df2 (the newer write), not df1.
        pd.testing.assert_series_equal(
            result["close"].reset_index(drop=True),
            df2["close"].reset_index(drop=True),
        )

    def test_append_result_is_sorted_ascending(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        # Write newer data first, then older data.
        df_later = _make_ohlcv(datetime(2024, 1, 6, tzinfo=UTC), 5, freq="1D")
        df_earlier = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5, freq="1D")
        store.write(df_later, "AAPL", "STK", "1 day")
        store.write(df_earlier, "AAPL", "STK", "1 day")
        result = store.read("AAPL", "STK", "1 day")
        assert result is not None
        assert result.index.is_monotonic_increasing

    def test_filename_updated_after_append(self, tmp_path: Path) -> None:
        """After appending older data, the filename end-date must expand."""
        store = _make_store(tmp_path)
        df1 = _make_ohlcv(datetime(2024, 6, 1, tzinfo=UTC), 5, freq="1D")
        df2 = _make_ohlcv(datetime(2024, 6, 10, tzinfo=UTC), 5, freq="1D")
        path1 = store.write(df1, "AAPL", "STK", "1 day")
        path2 = store.write(df2, "AAPL", "STK", "1 day")

        # The end-date in the new filename must be later than the first.
        m1 = _FILENAME_PATTERN.match(path1.name)
        m2 = _FILENAME_PATTERN.match(path2.name)
        assert m1 is not None
        assert m2 is not None
        # Path2 end timestamp must be > path1 end timestamp.
        assert m2.group("end") > m1.group("end")

    def test_no_tmp_file_left_after_write(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        store.write(df, "AAPL", "STK", "5 mins")
        target_dir = tmp_path / "STK" / "AAPL" / "5mins"
        tmp_files = list(target_dir.glob("*.tmp"))
        assert tmp_files == []


# ---------------------------------------------------------------------------
# get_existing_range()
# ---------------------------------------------------------------------------


class TestGetExistingRange:
    def test_returns_none_when_no_file(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        assert store.get_existing_range("AAPL", "STK", "1 day") is None

    def test_returns_correct_range(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        start = datetime(2024, 1, 1, tzinfo=UTC)
        df = _make_ohlcv(start, 5, freq="1D")
        store.write(df, "AAPL", "STK", "1 day")
        first, last = store.get_existing_range("AAPL", "STK", "1 day")  # type: ignore[misc]
        assert first == df.index[0].to_pydatetime().replace(tzinfo=UTC)
        assert last == df.index[-1].to_pydatetime().replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# _temp_path()
# ---------------------------------------------------------------------------


class TestTempPath:
    def test_in_same_directory(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        final = tmp_path / "some" / "file.parquet"
        tmp = store._temp_path(final)
        assert tmp.parent == final.parent

    def test_has_tmp_suffix(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        final = tmp_path / "file.parquet"
        tmp = store._temp_path(final)
        assert tmp.name == "file.parquet.tmp"


# ---------------------------------------------------------------------------
# Property 8: Single-file invariant
# Feature: historical-data-downloader, Property 8: ParquetStore single-file invariant
# ---------------------------------------------------------------------------

_st_n_bars = st.integers(min_value=1, max_value=20)
_st_start_offset_days = st.integers(min_value=0, max_value=365)


@given(
    write_count=st.integers(min_value=1, max_value=8),
    seed=st.integers(min_value=0, max_value=9999),
)
@settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_property_8_single_file_invariant(write_count: int, seed: int) -> None:
    """Property 8: Exactly one Parquet file exists after N writes to same key.

    For any sequence of write operations to the same (symbol, sec_type,
    bar_size) combination, exactly one Parquet file SHALL exist in the
    target directory and its filename SHALL encode timestamps matching
    the first and last row of the stored data.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        store = ParquetStore(storage_root=Path(tmpdir))
        rng = np.random.default_rng(seed)

        cumulative_df: pd.DataFrame | None = None

        for i in range(write_count):
            # Each write covers a non-overlapping week to keep the logic simple.
            start = datetime(2024, 1, 1, tzinfo=UTC) + timedelta(weeks=i)
            df = _make_ohlcv(start, 5, freq="1D", seed=int(rng.integers(0, 9999)))
            store.write(df, "AAPL", "STK", "1 day")

            if cumulative_df is None:  # noqa: SIM108 — ternary would exceed line length
                cumulative_df = df.copy()
            else:
                cumulative_df = pd.concat([cumulative_df, df]).sort_index()

        # Invariant 1: exactly one Parquet file.
        target_dir = Path(tmpdir) / "STK" / "AAPL" / "1day"
        parquet_files = list(target_dir.glob("*.parquet"))
        assert len(parquet_files) == 1, (
            f"Expected 1 Parquet file after {write_count} writes, "
            f"found {len(parquet_files)}: {[f.name for f in parquet_files]}"
        )

        # Invariant 2: filename timestamps match stored data extremes.
        m = _FILENAME_PATTERN.match(parquet_files[0].name)
        assert m is not None, f"Filename {parquet_files[0].name!r} does not match pattern"

        assert cumulative_df is not None
        expected_start = cumulative_df.index.min().strftime(_FILENAME_TS_FORMAT)
        expected_end = cumulative_df.index.max().strftime(_FILENAME_TS_FORMAT)
        assert m.group("start") == expected_start
        assert m.group("end") == expected_end


# ---------------------------------------------------------------------------
# Property 9: Append deduplication and sort
# Feature: historical-data-downloader, Property 9: ParquetStore append dedup
# ---------------------------------------------------------------------------


@given(
    n_existing=st.integers(min_value=1, max_value=15),
    n_incoming=st.integers(min_value=1, max_value=15),
    overlap=st.integers(min_value=0, max_value=5),
    seed=st.integers(min_value=0, max_value=9999),
)
@settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_property_9_append_dedup_and_sort(n_existing: int, n_incoming: int, overlap: int, seed: int) -> None:
    """Property 9: Append produces deduplicated, ascending-sorted result.

    For any existing DataFrame and incoming DataFrame with potential
    timestamp overlaps, the result SHALL:
    * be sorted ascending by timestamp,
    * contain no duplicate timestamps,
    * retain the incoming bar for any duplicate timestamp (newer wins).
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        store = ParquetStore(storage_root=Path(tmpdir))

        base = datetime(2024, 1, 1, tzinfo=UTC)
        df_existing = _make_ohlcv(base, n_existing, freq="1D", seed=seed)

        # Overlap: incoming starts `overlap` days before the end of existing.
        overlap_days = min(overlap, n_existing - 1)
        incoming_start = base + timedelta(days=(n_existing - 1 - overlap_days))
        df_incoming = _make_ohlcv(incoming_start, n_incoming, freq="1D", seed=seed + 1)

        # First write: existing data.
        store.write(df_existing, "AAPL", "STK", "1 day")
        # Second write: incoming data (with potential overlaps).
        store.write(df_incoming, "AAPL", "STK", "1 day")

        result = store.read("AAPL", "STK", "1 day")
        assert result is not None

        # Sorted ascending.
        assert result.index.is_monotonic_increasing, "Result must be sorted ascending"

        # No duplicate timestamps.
        assert result.index.nunique() == len(result), "Result must have no duplicate timestamps"

        # Incoming data wins for overlapping timestamps.
        overlap_idx = df_existing.index.intersection(df_incoming.index)
        for ts in overlap_idx:
            assert result.loc[ts, "close"] == pytest.approx(df_incoming.loc[ts, "close"]), (
                f"At {ts}: expected incoming close {df_incoming.loc[ts, 'close']}, got {result.loc[ts, 'close']}"
            )


# ---------------------------------------------------------------------------
# Property 10: Schema validation rejects non-canonical DataFrames
# Feature: historical-data-downloader, Property 10: Schema validation rejection
# ---------------------------------------------------------------------------

_all_columns = list(_CANONICAL_COLUMNS)


@given(
    drop_cols=st.lists(
        st.sampled_from(_all_columns),
        min_size=1,
        max_size=len(_all_columns),
        unique=True,
    )
)
@settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_property_10a_missing_columns_rejected(drop_cols: list[str]) -> None:
    """Property 10a: Missing any canonical column raises ValueError."""
    with tempfile.TemporaryDirectory() as tmpdir:
        store = ParquetStore(storage_root=Path(tmpdir))
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5).drop(columns=drop_cols)
        with pytest.raises(ValueError, match="missing|extra|dtype|DatetimeIndex|timezone"):
            store._validate_schema(df)
        # Confirm nothing was written.
        assert not any(Path(tmpdir).glob("**/*.parquet"))


@given(
    extra_col_name=st.text(
        alphabet=st.characters(whitelist_categories=("Ll",)),
        min_size=1,
        max_size=10,
    ).filter(lambda s: s not in _CANONICAL_COLUMNS and s != "synthetic")
)
@settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_property_10b_extra_columns_rejected(extra_col_name: str) -> None:
    """Property 10b: Any extra column raises ValueError."""
    with tempfile.TemporaryDirectory() as tmpdir:
        store = ParquetStore(storage_root=Path(tmpdir))
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        df[extra_col_name] = 0.0
        with pytest.raises(ValueError, match="unexpected"):
            store._validate_schema(df)


@given(
    col=st.sampled_from(list(_CANONICAL_COLUMNS)),
    bad_dtype=st.sampled_from(["int32", "int64", "object", "bool"]),
)
@settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_property_10c_wrong_dtype_rejected(col: str, bad_dtype: str) -> None:
    """Property 10c: Non-float64 dtype on any canonical column raises ValueError."""
    with tempfile.TemporaryDirectory() as tmpdir:
        store = ParquetStore(storage_root=Path(tmpdir))
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        try:
            df[col] = df[col].astype(bad_dtype)
        except (ValueError, TypeError):
            # If the cast itself is impossible, skip — we only care that the
            # schema validator fires for castable non-float64 types.
            return
        with pytest.raises(ValueError, match="dtype"):
            store._validate_schema(df)


# ---------------------------------------------------------------------------
# Property 10 — named alias so tasks.md selector ``-k "schema_reject"`` resolves
# Feature: historical-data-downloader, Property 10: Schema validation rejection
# ---------------------------------------------------------------------------


def test_property_10_schema_reject_missing_column() -> None:
    """Property 10 (alias): Missing columns trigger schema rejection.

    Delegates to the full Hypothesis-driven property_10a test.
    Named so the tasks.md verification command ``-k "schema_reject"`` resolves.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        store = ParquetStore(storage_root=Path(tmpdir))
        # Drop one required column — must always raise.
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5).drop(columns=["close"])
        with pytest.raises(ValueError, match="missing canonical columns"):
            store._validate_schema(df)
        # No file must have been written.
        assert not any(Path(tmpdir).glob("**/*.parquet"))


def test_property_10_schema_reject_extra_column() -> None:
    """Property 10 (alias): Unknown extra columns trigger schema rejection.

    Named so the tasks.md verification command ``-k "schema_reject"`` resolves.
    The ``synthetic`` column is an allowed optional column (C-14) — only truly
    unknown columns are rejected.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        store = ParquetStore(storage_root=Path(tmpdir))
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        df["synthetic"] = False  # allowed optional column — must NOT raise
        store._validate_schema(df)  # should pass

        df2 = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        df2["bogus"] = 0.0  # truly unknown column — must raise
        with pytest.raises(ValueError, match="unexpected"):
            store._validate_schema(df2)


def test_property_10_schema_reject_wrong_dtype() -> None:
    """Property 10 (alias): Wrong dtype on any canonical column triggers rejection.

    Named so the tasks.md verification command ``-k "schema_reject"`` resolves.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        store = ParquetStore(storage_root=Path(tmpdir))
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        df["volume"] = df["volume"].astype("int64")  # int, not float64
        with pytest.raises(ValueError, match="dtype"):
            store._validate_schema(df)
        assert not any(Path(tmpdir).glob("**/*.parquet"))


# ---------------------------------------------------------------------------
# get_file_path() — public file path accessor
# ---------------------------------------------------------------------------


class TestGetFilePath:
    """Tests for ParquetStore.get_file_path() (T2-1 encapsulation fix)."""

    def test_returns_none_when_no_file_exists(self, tmp_path: Path) -> None:
        """Returns None for a contract with no stored data."""
        store = _make_store(tmp_path)
        assert store.get_file_path("AAPL", "STK", "5 mins") is None

    def test_returns_path_after_write(self, tmp_path: Path) -> None:
        """Returns the correct Path after a write."""
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        written_path = store.write(df, "AAPL", "STK", "5 mins")
        result = store.get_file_path("AAPL", "STK", "5 mins")
        assert result is not None
        assert result == written_path
        assert result.exists()

    def test_returns_none_for_different_bar_size(self, tmp_path: Path) -> None:
        """Returns None when data exists for a different bar size only."""
        store = _make_store(tmp_path)
        df = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        store.write(df, "AAPL", "STK", "5 mins")
        assert store.get_file_path("AAPL", "STK", "1 day") is None

    def test_returns_updated_path_after_append(self, tmp_path: Path) -> None:
        """Returns the updated path after an append (filename changes)."""
        store = _make_store(tmp_path)
        df1 = _make_ohlcv(datetime(2024, 1, 1, tzinfo=UTC), 5)
        path1 = store.write(df1, "AAPL", "STK", "1 day")
        df2 = _make_ohlcv(datetime(2024, 1, 10, tzinfo=UTC), 5)
        path2 = store.write(df2, "AAPL", "STK", "1 day")
        result = store.get_file_path("AAPL", "STK", "1 day")
        assert result is not None
        assert result == path2
        assert result != path1


# ---------------------------------------------------------------------------
# get_storage_dir() — public storage directory accessor
# ---------------------------------------------------------------------------


class TestGetStorageDir:
    """Tests for ParquetStore.get_storage_dir() (T2-1 encapsulation fix)."""

    def test_returns_correct_path_structure(self, tmp_path: Path) -> None:
        """Returns the correct directory layout."""
        store = _make_store(tmp_path)
        result = store.get_storage_dir("AAPL", "STK", "5 mins")
        assert result == tmp_path / "STK" / "AAPL" / "5mins"

    def test_bar_size_compacted(self, tmp_path: Path) -> None:
        """Bar size spaces are stripped in directory name."""
        store = _make_store(tmp_path)
        result = store.get_storage_dir("ES", "FUT", "1 day")
        assert "1day" in str(result)
        assert " " not in str(result)

    def test_directory_may_not_exist(self, tmp_path: Path) -> None:
        """Returned path may not exist on disk (no auto-creation)."""
        store = _make_store(tmp_path)
        result = store.get_storage_dir("AAPL", "STK", "5 mins")
        assert not result.exists()

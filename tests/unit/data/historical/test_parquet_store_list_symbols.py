"""Unit tests for ParquetStore.list_symbols() — Task 1.4 (zipline-bundle-ingest).

Validates Requirement 4.1 (symbol discovery) and Requirement 5.1 (minute data discovery)
from the Zipline Bundle Ingest spec.

Directory layout expected by list_symbols():
    {root}/{sec_type}/{symbol}/{compact_bar_size}/{symbol}_{compact}_{start}_{end}.parquet

Note: ParquetStore._root already IS the ``historical/`` directory
(config.yaml → storage.historical_data_path = "./data/historical").
"""

from __future__ import annotations

import logging
import string
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.data.historical.parquet_store import ParquetStore


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    """Provide an absolute temporary storage root directory."""
    return tmp_path


@pytest.fixture
def store(storage_root: Path) -> ParquetStore:
    """Provide a ParquetStore instance rooted at the temp directory."""
    return ParquetStore(storage_root)


def _create_parquet_file(root: Path, sec_type: str, symbol: str, bar_size_compact: str) -> Path:
    """Create a minimal fake Parquet file in the correct directory layout.

    Creates the directory structure and a zero-byte file with the canonical
    naming pattern. The file content doesn't matter for list_symbols() —
    only its existence and name pattern are checked.

    Layout: ``{root}/{sec_type}/{symbol}/{bar_size_compact}/``
    (ParquetStore._root already IS the ``historical/`` directory.)
    """
    target_dir = root / sec_type / symbol / bar_size_compact
    target_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{symbol}_{bar_size_compact}_20240101_000000_20240601_000000.parquet"
    parquet_file = target_dir / filename
    parquet_file.write_bytes(b"")  # Empty file — content irrelevant for discovery
    return parquet_file


class TestListSymbolsEmptyDirectory:
    """Tests for list_symbols() when no data exists."""

    def test_missing_sec_type_directory_returns_empty_list(self, store: ParquetStore, storage_root: Path) -> None:
        """Sec_type directory does not exist at all — should return empty, not raise."""
        result = store.list_symbols("STK", "1 day")
        assert result == []

    def test_empty_sec_type_directory_returns_empty_list(self, store: ParquetStore, storage_root: Path) -> None:
        """Sec_type directory exists but contains nothing."""
        (storage_root / "STK").mkdir(parents=True)
        result = store.list_symbols("STK", "1 day")
        assert result == []

    def test_sec_type_with_only_files_returns_empty_list(self, store: ParquetStore, storage_root: Path) -> None:
        """Sec_type directory contains files but no symbol subdirectories."""
        stk_dir = storage_root / "STK"
        stk_dir.mkdir(parents=True)
        (stk_dir / "stray_file.txt").write_text("noise")
        result = store.list_symbols("STK", "1 day")
        assert result == []


class TestListSymbolsPopulatedDirectory:
    """Tests for list_symbols() with actual symbol data present."""

    def test_single_symbol_returned(self, store: ParquetStore, storage_root: Path) -> None:
        """One symbol with matching data returns a single-element list."""
        _create_parquet_file(storage_root, "STK", "AAPL", "1day")
        result = store.list_symbols("STK", "1 day")
        assert result == ["AAPL"]

    def test_multiple_symbols_returned_sorted(self, store: ParquetStore, storage_root: Path) -> None:
        """Multiple symbols returned in alphabetical order regardless of creation order."""
        _create_parquet_file(storage_root, "STK", "MSFT", "1day")
        _create_parquet_file(storage_root, "STK", "AAPL", "1day")
        _create_parquet_file(storage_root, "STK", "GOOG", "1day")
        result = store.list_symbols("STK", "1 day")
        assert result == ["AAPL", "GOOG", "MSFT"]

    def test_symbols_with_dots_in_name(self, store: ParquetStore, storage_root: Path) -> None:
        """Symbols like BRK.B are valid and discovered correctly."""
        _create_parquet_file(storage_root, "STK", "BRK.B", "1day")
        _create_parquet_file(storage_root, "STK", "BRK.A", "1day")
        result = store.list_symbols("STK", "1 day")
        assert result == ["BRK.A", "BRK.B"]

    def test_numeric_symbols(self, store: ParquetStore, storage_root: Path) -> None:
        """Numeric symbol names (e.g. Chinese tickers) are discovered."""
        _create_parquet_file(storage_root, "STK", "600519", "1day")
        _create_parquet_file(storage_root, "STK", "000001", "1day")
        result = store.list_symbols("STK", "1 day")
        assert result == ["000001", "600519"]


class TestListSymbolsSecTypeIsolation:
    """Tests for isolation between security types."""

    def test_stk_and_opt_are_isolated(self, store: ParquetStore, storage_root: Path) -> None:
        """STK symbols do not appear in OPT queries and vice versa."""
        _create_parquet_file(storage_root, "STK", "AAPL", "1day")
        _create_parquet_file(storage_root, "OPT", "SPY", "1day")

        stk_result = store.list_symbols("STK", "1 day")
        opt_result = store.list_symbols("OPT", "1 day")

        assert stk_result == ["AAPL"]
        assert opt_result == ["SPY"]

    def test_stk_and_fut_are_isolated(self, store: ParquetStore, storage_root: Path) -> None:
        """STK and FUT results are completely independent."""
        _create_parquet_file(storage_root, "STK", "MSFT", "5mins")
        _create_parquet_file(storage_root, "FUT", "ES", "5mins")
        _create_parquet_file(storage_root, "FUT", "NQ", "5mins")

        stk_result = store.list_symbols("STK", "5 mins")
        fut_result = store.list_symbols("FUT", "5 mins")

        assert stk_result == ["MSFT"]
        assert fut_result == ["ES", "NQ"]

    def test_querying_nonexistent_sec_type_returns_empty(self, store: ParquetStore, storage_root: Path) -> None:
        """Querying a sec_type with no directory returns empty (not error)."""
        _create_parquet_file(storage_root, "STK", "AAPL", "1day")
        result = store.list_symbols("FX", "1 day")
        assert result == []


class TestListSymbolsBarSizeFiltering:
    """Tests for bar_size-based filtering."""

    def test_only_matching_bar_size_returned(self, store: ParquetStore, storage_root: Path) -> None:
        """Symbol with 1day data is not returned when querying 5mins."""
        _create_parquet_file(storage_root, "STK", "AAPL", "1day")
        result = store.list_symbols("STK", "5 mins")
        assert result == []

    def test_symbol_with_multiple_bar_sizes(self, store: ParquetStore, storage_root: Path) -> None:
        """Symbol with both 1day and 5mins data appears in both queries."""
        _create_parquet_file(storage_root, "STK", "AAPL", "1day")
        _create_parquet_file(storage_root, "STK", "AAPL", "5mins")

        daily_result = store.list_symbols("STK", "1 day")
        minute_result = store.list_symbols("STK", "5 mins")

        assert daily_result == ["AAPL"]
        assert minute_result == ["AAPL"]

    def test_mixed_bar_sizes_filter_correctly(self, store: ParquetStore, storage_root: Path) -> None:
        """Only symbols with the requested bar_size are included."""
        _create_parquet_file(storage_root, "STK", "AAPL", "1day")
        _create_parquet_file(storage_root, "STK", "MSFT", "5mins")
        _create_parquet_file(storage_root, "STK", "GOOG", "1day")

        daily_result = store.list_symbols("STK", "1 day")
        minute_result = store.list_symbols("STK", "5 mins")

        assert daily_result == ["AAPL", "GOOG"]
        assert minute_result == ["MSFT"]

    def test_various_bar_sizes(self, store: ParquetStore, storage_root: Path) -> None:
        """Verify all supported bar sizes are correctly compacted and matched."""
        _create_parquet_file(storage_root, "STK", "A", "1min")
        _create_parquet_file(storage_root, "STK", "B", "5mins")
        _create_parquet_file(storage_root, "STK", "C", "15mins")
        _create_parquet_file(storage_root, "STK", "D", "1hour")
        _create_parquet_file(storage_root, "STK", "E", "4hours")
        _create_parquet_file(storage_root, "STK", "F", "1day")

        assert store.list_symbols("STK", "1 min") == ["A"]
        assert store.list_symbols("STK", "5 mins") == ["B"]
        assert store.list_symbols("STK", "15 mins") == ["C"]
        assert store.list_symbols("STK", "1 hour") == ["D"]
        assert store.list_symbols("STK", "4 hours") == ["E"]
        assert store.list_symbols("STK", "1 day") == ["F"]


class TestListSymbolsDeduplication:
    """Tests for deduplication — same symbol never repeated."""

    def test_symbol_not_duplicated_with_multiple_parquet_files(self, store: ParquetStore, storage_root: Path) -> None:
        """Even if directory has multiple parquet files, symbol appears once."""
        target_dir = storage_root / "STK" / "AAPL" / "1day"
        target_dir.mkdir(parents=True)
        # Create two parquet files (simulating a leftover from interrupted write)
        (target_dir / "AAPL_1day_20240101_000000_20240301_000000.parquet").write_bytes(b"")
        (target_dir / "AAPL_1day_20240301_000000_20240601_000000.parquet").write_bytes(b"")

        result = store.list_symbols("STK", "1 day")
        assert result == ["AAPL"]

    def test_no_duplicate_from_same_symbol_different_paths(self, store: ParquetStore, storage_root: Path) -> None:
        """Same symbol name in one sec_type directory never produces duplicates."""
        _create_parquet_file(storage_root, "STK", "MSFT", "1day")
        result = store.list_symbols("STK", "1 day")
        assert result == ["MSFT"]
        assert len(result) == len(set(result))


class TestListSymbolsEdgeCases:
    """Edge cases and boundary conditions."""

    def test_symbol_dir_exists_but_no_parquet_files(self, store: ParquetStore, storage_root: Path) -> None:
        """Symbol directory and bar_size subdir exist but contain no .parquet files."""
        target_dir = storage_root / "STK" / "AAPL" / "1day"
        target_dir.mkdir(parents=True)
        # Create a non-parquet file
        (target_dir / "readme.txt").write_text("not a parquet file")
        result = store.list_symbols("STK", "1 day")
        assert result == []

    def test_parquet_file_with_wrong_naming_pattern_ignored(self, store: ParquetStore, storage_root: Path) -> None:
        """Parquet file not matching {symbol}_{barsize}_*.parquet is ignored."""
        target_dir = storage_root / "STK" / "AAPL" / "1day"
        target_dir.mkdir(parents=True)
        # Wrong prefix — doesn't start with "AAPL_1day_"
        (target_dir / "wrong_name.parquet").write_bytes(b"")
        result = store.list_symbols("STK", "1 day")
        assert result == []

    def test_symbol_dir_with_bar_size_file_not_directory(self, store: ParquetStore, storage_root: Path) -> None:
        """If the bar_size path is a file (not directory), symbol is not discovered."""
        symbol_dir = storage_root / "STK" / "AAPL"
        symbol_dir.mkdir(parents=True)
        # Create a file where we'd expect a directory
        (symbol_dir / "1day").write_text("I am a file, not a directory")
        result = store.list_symbols("STK", "1 day")
        assert result == []

    def test_large_symbol_count(self, store: ParquetStore, storage_root: Path) -> None:
        """Verify correct behavior with many symbols (ordering + completeness)."""
        symbols = [f"SYM{i:03d}" for i in range(50)]
        for sym in symbols:
            _create_parquet_file(storage_root, "STK", sym, "1day")
        result = store.list_symbols("STK", "1 day")
        assert result == sorted(symbols)
        assert len(result) == 50


class TestListSymbolsLogging:
    """Tests for structured logging behavior."""

    def test_debug_log_emitted_on_missing_directory(
        self, store: ParquetStore, caplog: pytest.LogCaptureFixture
    ) -> None:
        """DEBUG log with [SYSTEM.DATA] tag on missing sec_type directory."""
        with caplog.at_level(logging.DEBUG):
            store.list_symbols("NONEXISTENT", "1 day")
        assert any("does not exist" in record.message and record.levelno == logging.DEBUG for record in caplog.records)

    def test_debug_log_emitted_on_successful_discovery(
        self, store: ParquetStore, storage_root: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """DEBUG log reports count of discovered symbols."""
        _create_parquet_file(storage_root, "STK", "AAPL", "1day")
        _create_parquet_file(storage_root, "STK", "MSFT", "1day")
        with caplog.at_level(logging.DEBUG):
            store.list_symbols("STK", "1 day")
        assert any("found 2 symbols" in record.message and record.levelno == logging.DEBUG for record in caplog.records)


# ---------------------------------------------------------------------------
# Property-based tests (Hypothesis)
# ---------------------------------------------------------------------------


# Strategy: generate unique symbol names of 1-10 chars using safe characters
# (uppercase letters, digits, and dot — matching real ticker patterns)
_SAFE_SYMBOL_CHARS = string.ascii_uppercase + string.digits + "."

# Windows reserved device names — cannot be used as directory names
_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    }
)

_symbol_strategy = st.text(alphabet=_SAFE_SYMBOL_CHARS, min_size=1, max_size=10).filter(
    lambda s: (not s.startswith(".") and not s.endswith(".") and s.split(".")[0].upper() not in _WINDOWS_RESERVED_NAMES)
)


class TestListSymbolsProperty:
    """Property-based tests for list_symbols() — Task 1.5 (zipline-bundle-ingest).

    Property 1 (partial): Deterministic SID Assignment — discovery invariant.
    For any set of symbol directories created on disk, list_symbols() always
    returns them in sorted order regardless of filesystem creation order.

    Validates: Req 4.5 (deterministic SID assignment via alphabetical sort),
    Req 9.2 (stable SID mapping across rebuilds).
    """

    @given(
        symbols=st.lists(
            _symbol_strategy,
            unique=True,
            min_size=0,
            max_size=30,
        )
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_list_symbols_always_returns_sorted(self, symbols: list[str], tmp_path: Path) -> None:
        """For any set of unique symbol names, list_symbols() returns sorted output.

        # Feature: zipline-bundle-ingest, Property 1: Deterministic SID Assignment (discovery invariant)
        """
        import tempfile

        # Create isolated directory per hypothesis example
        root = Path(tempfile.mkdtemp(dir=tmp_path))
        store = ParquetStore(root)
        sec_type = "STK"
        bar_size = "1 day"
        bar_size_compact = "1day"

        for sym in symbols:
            target_dir = root / sec_type / sym / bar_size_compact
            target_dir.mkdir(parents=True, exist_ok=True)
            parquet_file = target_dir / f"{sym}_{bar_size_compact}_20240101_000000_20240601_000000.parquet"
            parquet_file.write_bytes(b"")

        result = store.list_symbols(sec_type, bar_size)

        # Property: output is always sorted
        assert result == sorted(result)

        # Property: output contains exactly the created symbols
        assert set(result) == set(symbols)

        # Property: no duplicates
        assert len(result) == len(set(result))

    @given(
        symbols=st.lists(
            _symbol_strategy,
            unique=True,
            min_size=1,
            max_size=20,
        )
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_list_symbols_idempotent(self, symbols: list[str], tmp_path: Path) -> None:
        """Calling list_symbols() twice on same filesystem produces identical results.

        # Feature: zipline-bundle-ingest, Property 1: Deterministic SID Assignment (idempotency)
        """
        import tempfile

        root = Path(tempfile.mkdtemp(dir=tmp_path))
        store = ParquetStore(root)
        sec_type = "STK"
        bar_size = "5 mins"
        bar_size_compact = "5mins"

        for sym in symbols:
            target_dir = root / sec_type / sym / bar_size_compact
            target_dir.mkdir(parents=True, exist_ok=True)
            parquet_file = target_dir / f"{sym}_{bar_size_compact}_20240101_000000_20240601_000000.parquet"
            parquet_file.write_bytes(b"")

        first_call = store.list_symbols(sec_type, bar_size)
        second_call = store.list_symbols(sec_type, bar_size)

        # Property: identical results across calls (deterministic)
        assert first_call == second_call

    @given(
        symbols=st.lists(
            _symbol_strategy,
            unique=True,
            min_size=2,
            max_size=20,
        )
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_list_symbols_order_independent_of_creation_order(
        self, symbols: list[str], tmp_path: Path
    ) -> None:
        """Result is identical regardless of which order symbols are created on disk.

        # Feature: zipline-bundle-ingest, Property 1: Deterministic SID Assignment (order independence)
        """
        import random
        import tempfile

        root = Path(tempfile.mkdtemp(dir=tmp_path))
        store = ParquetStore(root)
        sec_type = "FUT"
        bar_size = "1 hour"
        bar_size_compact = "1hour"

        # Create in shuffled order
        shuffled = list(symbols)
        random.shuffle(shuffled)

        for sym in shuffled:
            target_dir = root / sec_type / sym / bar_size_compact
            target_dir.mkdir(parents=True, exist_ok=True)
            parquet_file = target_dir / f"{sym}_{bar_size_compact}_20240101_000000_20240601_000000.parquet"
            parquet_file.write_bytes(b"")

        result = store.list_symbols(sec_type, bar_size)

        # Property: result is sorted regardless of creation order
        assert result == sorted(symbols)

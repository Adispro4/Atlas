"""Unit tests for Feature 9.8 User-Sourced Data Import — Layer 0.

Tests MetadataIndex provenance extensions (Tasks 1.1-1.2), IngestConfig
validation, IngestResult construction, and ALIAS_TABLE completeness
(Task 1.3).

All tests use pytest's ``tmp_path`` fixture for ephemeral SQLite files.
No live TWS connection required.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pandas as pd
import pytest
from pydantic import ValidationError

from src.data.historical.ingest import ALIAS_TABLE, DataIngester, IngestConfig, IngestResult
from src.data.historical.metadata import MetadataIndex


if TYPE_CHECKING:
    from src.core.config import SystemConfig
    from src.data.historical.parquet_store import ParquetStore


# ---------------------------------------------------------------------------
# Shared factory helpers
# ---------------------------------------------------------------------------


def _make_index(tmp_path: Path) -> MetadataIndex:
    """Return a fresh MetadataIndex backed by an ephemeral SQLite file."""
    return MetadataIndex(db_path=tmp_path / "metadata.sqlite")


# ---------------------------------------------------------------------------
# Task 1.1 — Provenance column migration
# ---------------------------------------------------------------------------


class TestProvenanceColumnMigration:
    """Tests for MetadataIndex provenance column migration (Task 1.1)."""

    def test_migration_runs_idempotently(self, tmp_path: Path) -> None:
        """Calling _initialise_schema() twice does not raise."""
        idx = _make_index(tmp_path)
        # Constructor calls _initialise_schema() once.  Call it again.
        idx._initialise_schema()
        idx.close()

    def test_provenance_columns_exist_after_construction(self, tmp_path: Path) -> None:
        """All three provenance columns exist in download_state after construction."""
        idx = _make_index(tmp_path)
        cursor = idx._conn.execute("PRAGMA table_info(download_state);")
        columns = {row["name"] for row in cursor.fetchall()}
        idx.close()
        assert "source" in columns
        assert "import_source_label" in columns
        assert "import_filename" in columns

    def test_existing_ibkr_rows_retain_defaults(self, tmp_path: Path) -> None:
        """Rows inserted via the IBKR path retain source='ibkr' and NULL provenance."""
        idx = _make_index(tmp_path)
        ts = datetime(2024, 1, 15, tzinfo=UTC)
        # Insert via existing IBKR code path (no provenance columns specified).
        idx.update_download_range("AAPL", "STK", "SMART", "USD", "1 day", ts, ts)

        cursor = idx._conn.execute(
            "SELECT source, import_source_label, import_filename FROM download_state WHERE symbol = ? AND sec_type = ?",
            ("AAPL", "STK"),
        )
        row = cursor.fetchone()
        idx.close()
        assert row["source"] == "ibkr"
        assert row["import_source_label"] is None
        assert row["import_filename"] is None

    def test_legacy_db_migration_adds_all_provenance_columns(self, tmp_path: Path) -> None:
        """Opening a legacy DB missing provenance columns triggers migration."""
        db_path = tmp_path / "legacy.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS download_state ("
            "symbol TEXT NOT NULL, sec_type TEXT NOT NULL, exchange TEXT NOT NULL, "
            "currency TEXT NOT NULL, bar_size TEXT NOT NULL, "
            "last_downloaded_ts TEXT NOT NULL, updated_at TEXT NOT NULL, "
            "PRIMARY KEY (symbol, sec_type, exchange, currency, bar_size));"
        )
        conn.commit()
        conn.close()

        idx = MetadataIndex(db_path=db_path)
        cursor = idx._conn.execute("PRAGMA table_info(download_state);")
        columns = {row["name"] for row in cursor.fetchall()}
        idx.close()
        # Provenance columns added by migration
        assert "source" in columns
        assert "import_source_label" in columns
        assert "import_filename" in columns
        # first_downloaded_ts migration also runs
        assert "first_downloaded_ts" in columns

    def test_partial_migration_adds_only_missing_columns(self, tmp_path: Path) -> None:
        """If only 'source' exists and the other two do not, only the missing ones are added."""
        db_path = tmp_path / "partial.sqlite"
        conn = sqlite3.connect(str(db_path))
        # Create table with source column already present
        conn.execute(
            "CREATE TABLE IF NOT EXISTS download_state ("
            "symbol TEXT NOT NULL, sec_type TEXT NOT NULL, exchange TEXT NOT NULL, "
            "currency TEXT NOT NULL, bar_size TEXT NOT NULL, "
            "first_downloaded_ts TEXT, "
            "last_downloaded_ts TEXT NOT NULL, updated_at TEXT NOT NULL, "
            "source TEXT DEFAULT 'ibkr', "
            "PRIMARY KEY (symbol, sec_type, exchange, currency, bar_size));"
        )
        conn.commit()
        conn.close()

        idx = MetadataIndex(db_path=db_path)
        cursor = idx._conn.execute("PRAGMA table_info(download_state);")
        columns = {row["name"] for row in cursor.fetchall()}
        idx.close()
        assert "source" in columns
        assert "import_source_label" in columns
        assert "import_filename" in columns


# ---------------------------------------------------------------------------
# Task 1.2 — upsert_import_metadata()
# ---------------------------------------------------------------------------


class TestUpsertImportMetadata:
    """Tests for MetadataIndex.upsert_import_metadata() (Task 1.2)."""

    def test_creates_new_row_when_no_prior_row(self, tmp_path: Path) -> None:
        """upsert_import_metadata() creates a new row for an unknown key."""
        idx = _make_index(tmp_path)
        first_ts = datetime(2024, 1, 1, tzinfo=UTC)
        last_ts = datetime(2024, 6, 30, tzinfo=UTC)
        idx.upsert_import_metadata(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "1 day",
            first_ts,
            last_ts,
            "user_import",
            "yahoo_finance",
            "AAPL_daily.csv",
        )
        cursor = idx._conn.execute(
            "SELECT source, import_source_label, import_filename "
            "FROM download_state "
            "WHERE symbol = ? AND sec_type = ? AND bar_size = ?",
            ("AAPL", "STK", "1 day"),
        )
        row = cursor.fetchone()
        idx.close()
        assert row is not None
        assert row["source"] == "user_import"
        assert row["import_source_label"] == "yahoo_finance"
        assert row["import_filename"] == "AAPL_daily.csv"

    def test_updates_existing_row_provenance(self, tmp_path: Path) -> None:
        """upsert_import_metadata() updates all three provenance columns on conflict."""
        idx = _make_index(tmp_path)
        ts_first = datetime(2024, 1, 1, tzinfo=UTC)
        ts_last = datetime(2024, 6, 30, tzinfo=UTC)
        # Initial insert via standard IBKR path
        idx.update_download_range("AAPL", "STK", "SMART", "USD", "1 day", ts_first, ts_last)

        # Overwrite with import metadata
        new_first = datetime(2023, 1, 1, tzinfo=UTC)
        new_last = datetime(2024, 12, 31, tzinfo=UTC)
        idx.upsert_import_metadata(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "1 day",
            new_first,
            new_last,
            "user_import",
            "alpha_vantage",
            "AAPL_2023_2024.csv",
        )

        cursor = idx._conn.execute(
            "SELECT source, import_source_label, import_filename "
            "FROM download_state "
            "WHERE symbol = ? AND sec_type = ? AND bar_size = ?",
            ("AAPL", "STK", "1 day"),
        )
        row = cursor.fetchone()
        idx.close()
        assert row["source"] == "user_import"
        assert row["import_source_label"] == "alpha_vantage"
        assert row["import_filename"] == "AAPL_2023_2024.csv"

    def test_get_download_range_returns_correct_timestamps_after_upsert(
        self,
        tmp_path: Path,
    ) -> None:
        """get_download_range() returns the timestamps written by upsert."""
        idx = _make_index(tmp_path)
        first_ts = datetime(2024, 1, 1, 9, 30, tzinfo=UTC)
        last_ts = datetime(2024, 6, 30, 16, 0, tzinfo=UTC)
        idx.upsert_import_metadata(
            "MSFT",
            "STK",
            "SMART",
            "USD",
            "5 mins",
            first_ts,
            last_ts,
            "user_import",
            None,
            "MSFT_5min.csv",
        )
        first_out, last_out = idx.get_download_range(
            "MSFT",
            "STK",
            "SMART",
            "USD",
            "5 mins",
        )
        idx.close()
        assert first_out == first_ts
        assert last_out == last_ts

    def test_upsert_with_none_label_and_filename(self, tmp_path: Path) -> None:
        """import_source_label=None and import_filename=None are stored as SQL NULL."""
        idx = _make_index(tmp_path)
        first_ts = datetime(2024, 1, 1, tzinfo=UTC)
        last_ts = datetime(2024, 6, 30, tzinfo=UTC)
        idx.upsert_import_metadata(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "1 day",
            first_ts,
            last_ts,
            "user_import",
            None,
            None,
        )
        cursor = idx._conn.execute(
            "SELECT import_source_label, import_filename FROM download_state WHERE symbol = ?",
            ("AAPL",),
        )
        row = cursor.fetchone()
        idx.close()
        assert row["import_source_label"] is None
        assert row["import_filename"] is None

    def test_upsert_updates_timestamps_on_conflict(self, tmp_path: Path) -> None:
        """On conflict, first_downloaded_ts and last_downloaded_ts are updated."""
        idx = _make_index(tmp_path)
        old_first = datetime(2024, 3, 1, tzinfo=UTC)
        old_last = datetime(2024, 6, 30, tzinfo=UTC)
        idx.upsert_import_metadata(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "1 day",
            old_first,
            old_last,
            "user_import",
            "v1",
            "file_v1.csv",
        )

        # Second upsert with different timestamps
        new_first = datetime(2023, 1, 1, tzinfo=UTC)
        new_last = datetime(2024, 12, 31, tzinfo=UTC)
        idx.upsert_import_metadata(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "1 day",
            new_first,
            new_last,
            "user_import",
            "v2",
            "file_v2.csv",
        )

        first_out, last_out = idx.get_download_range(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "1 day",
        )
        idx.close()
        assert first_out == new_first
        assert last_out == new_last


# ---------------------------------------------------------------------------
# Task 1.3 — IngestConfig validation
# ---------------------------------------------------------------------------


def _minimal_config(**overrides: object) -> dict[str, object]:
    """Return a minimal valid IngestConfig input dict with optional overrides."""
    base: dict[str, object] = {
        "file_path": Path("dummy/test.csv"),
        "symbol": "AAPL",
        "bar_size": "1 day",
    }
    base.update(overrides)
    return base


class TestIngestConfigValidation:
    """Tests for IngestConfig Pydantic model validators (Task 1.3)."""

    def test_valid_defaults(self) -> None:
        """IngestConfig with only required fields produces valid defaults."""
        cfg = IngestConfig(**_minimal_config())
        assert cfg.sec_type == "STK"
        assert cfg.exchange == "SMART"
        assert cfg.currency is None
        assert cfg.overlap_policy == "reject"
        assert cfg.skip_normalize is False
        assert cfg.timezone is None
        assert cfg.delimiter is None
        assert cfg.provider is None
        assert cfg.timestamp_col is None
        assert cfg.open_col is None
        assert cfg.high_col is None
        assert cfg.low_col is None
        assert cfg.close_col is None
        assert cfg.volume_col is None

    def test_symbol_rejects_filesystem_unsafe_characters(self) -> None:
        """Symbols with path separators, null byte, and OS-reserved chars are rejected."""
        for bad_symbol in ["A/B", "A\\B", "A<B", "A>B", 'A"B', "A|B", "A?B", "A*B"]:
            with pytest.raises(ValidationError, match="unsafe characters"):
                IngestConfig(**_minimal_config(symbol=bad_symbol))

    def test_symbol_rejects_null_byte(self) -> None:
        """Null byte in symbol is rejected."""
        with pytest.raises(ValidationError, match="unsafe characters"):
            IngestConfig(**_minimal_config(symbol="A\x00B"))

    def test_bar_size_rejects_invalid_value(self) -> None:
        """bar_size not in VALID_BAR_SIZES is rejected with a descriptive error."""
        with pytest.raises(ValidationError, match="VALID_BAR_SIZES"):
            IngestConfig(**_minimal_config(bar_size="7 mins"))

    def test_bar_size_accepts_valid_values(self) -> None:
        """A selection of known-valid bar sizes are accepted."""
        for bar_size in ("1 day", "5 mins", "1 min", "1 hour", "15 mins"):
            cfg = IngestConfig(**_minimal_config(bar_size=bar_size))
            assert cfg.bar_size == bar_size

    def test_delimiter_accepts_single_char(self) -> None:
        """A single-character delimiter is accepted."""
        cfg = IngestConfig(**_minimal_config(delimiter=","))
        assert cfg.delimiter == ","

    def test_delimiter_accepts_auto(self) -> None:
        """The special value 'auto' is accepted."""
        cfg = IngestConfig(**_minimal_config(delimiter="auto"))
        assert cfg.delimiter == "auto"

    def test_delimiter_accepts_none(self) -> None:
        """None delimiter (default) is accepted."""
        cfg = IngestConfig(**_minimal_config())
        assert cfg.delimiter is None

    def test_delimiter_rejects_multi_char_string(self) -> None:
        """Multi-character delimiters (other than 'auto') are rejected."""
        with pytest.raises(ValidationError, match="single character"):
            IngestConfig(**_minimal_config(delimiter=",,"))

    def test_sec_type_rejects_invalid_value(self) -> None:
        """Unsupported security types are rejected."""
        with pytest.raises(ValidationError, match="sec_type"):
            IngestConfig(**_minimal_config(sec_type="BOND"))

    def test_sec_type_accepts_all_valid_values(self) -> None:
        """All five supported security types are accepted."""
        for sec in ("STK", "OPT", "FUT", "CASH", "IDX"):
            cfg = IngestConfig(**_minimal_config(sec_type=sec))
            assert cfg.sec_type == sec

    def test_overlap_policy_rejects_invalid_value(self) -> None:
        """Unsupported overlap policies are rejected by the Literal type."""
        with pytest.raises(ValidationError):
            IngestConfig(**_minimal_config(overlap_policy="append"))

    def test_overlap_policy_accepts_all_valid_values(self) -> None:
        """All three overlap policies are accepted."""
        for policy in ("reject", "merge", "overwrite"):
            cfg = IngestConfig(**_minimal_config(overlap_policy=policy))
            assert cfg.overlap_policy == policy

    def test_currency_rejects_lowercase(self) -> None:
        """Lowercase currency code is rejected (strict mode + pattern)."""
        with pytest.raises(ValidationError):
            IngestConfig(**_minimal_config(currency="usd"))

    def test_currency_rejects_wrong_length(self) -> None:
        """Currency code with wrong length is rejected."""
        with pytest.raises(ValidationError):
            IngestConfig(**_minimal_config(currency="US"))

    def test_column_overrides_accepted(self) -> None:
        """Column override fields accept arbitrary strings."""
        cfg = IngestConfig(
            **_minimal_config(
                timestamp_col="my_date",
                open_col="open_px",
                high_col="high_px",
                low_col="low_px",
                close_col="adj_close_px",
                volume_col="vol_traded",
            )
        )
        assert cfg.timestamp_col == "my_date"
        assert cfg.volume_col == "vol_traded"


# ---------------------------------------------------------------------------
# Task 1.3 — IngestResult construction
# ---------------------------------------------------------------------------


class TestIngestResult:
    """Tests for IngestResult frozen dataclass (Task 1.3)."""

    def test_frozen_attribute_assignment_raises(self) -> None:
        """IngestResult is frozen — attribute assignment raises."""
        result = IngestResult(success=True)
        with pytest.raises(dataclasses.FrozenInstanceError):
            result.success = False  # type: ignore[misc]

    def test_default_field_values(self) -> None:
        """Default field values are correct when only 'success' is provided."""
        result = IngestResult(success=False)
        assert result.rows_imported == 0
        assert result.rows_rejected == 0
        assert result.parquet_path is None
        assert result.normalization_result is None
        assert result.warnings == []
        assert result.error_message is None

    def test_warnings_default_factory_independent(self) -> None:
        """Each IngestResult instance gets an independent warnings list."""
        r1 = IngestResult(success=True)
        r2 = IngestResult(success=True)
        assert r1.warnings is not r2.warnings

    def test_all_fields_populated(self) -> None:
        """IngestResult can be constructed with all fields specified."""
        result = IngestResult(
            success=True,
            rows_imported=100,
            rows_rejected=5,
            parquet_path=Path("/data/test.parquet"),
            normalization_result=None,
            warnings=["5 rows rejected"],
            error_message=None,
        )
        assert result.rows_imported == 100
        assert result.rows_rejected == 5
        assert result.parquet_path == Path("/data/test.parquet")
        assert result.warnings == ["5 rows rejected"]


# ---------------------------------------------------------------------------
# Task 1.3 — ALIAS_TABLE completeness
# ---------------------------------------------------------------------------


class TestAliasTable:
    """Tests for ALIAS_TABLE vendor column-name mapping (Task 1.3)."""

    def test_all_six_canonical_fields_covered(self) -> None:
        """ALIAS_TABLE maps to all six canonical target names."""
        canonical_targets = set(ALIAS_TABLE.values())
        expected = {"timestamp", "open", "high", "low", "close", "adj_close", "volume"}
        assert expected == canonical_targets

    def test_exhaustive_alias_coverage_from_req_2_ac1(self) -> None:
        """Every alias from Req 2 AC1 is present via case-insensitive lookup.

        Cross-checks all vendor-specific variants listed in the requirements.
        """
        required_aliases_lowered: set[str] = {
            # timestamp
            "date",
            "datetime",
            "time",
            "timestamp",
            # open
            "open",
            "o",
            "open_price",
            # high
            "high",
            "h",
            "high_price",
            # low
            "low",
            "l",
            "low_price",
            # close (non-adjusted)
            "close",
            "c",
            "close_price",
            # close (adjusted → sentinel)
            "adj close",
            "adj_close",
            "adjusted_close",
            # volume
            "volume",
            "vol",
            "v",
        }
        for alias in required_aliases_lowered:
            assert alias in ALIAS_TABLE, f"Alias {alias!r} missing from ALIAS_TABLE"

    def test_vendor_specific_case_variants_resolve(self) -> None:
        """Vendor-specific mixed-case variants resolve correctly via lowering."""
        cases: list[tuple[str, str]] = [
            ("Date", "timestamp"),
            ("Datetime", "timestamp"),
            ("TIME", "timestamp"),
            ("DATE", "timestamp"),
            ("DATETIME", "timestamp"),
            ("Open", "open"),
            ("OPEN", "open"),
            ("High", "high"),
            ("HIGH", "high"),
            ("Low", "low"),
            ("LOW", "low"),
            ("Close", "close"),
            ("CLOSE", "close"),
            ("Adj Close", "adj_close"),
            ("Adj_Close", "adj_close"),
            ("Volume", "volume"),
            ("VOLUME", "volume"),
            ("Vol", "volume"),
        ]
        for variant, expected_canonical in cases:
            key = variant.lower()
            assert key in ALIAS_TABLE, f"Lowered variant {key!r} (from {variant!r}) not in ALIAS_TABLE"
            assert ALIAS_TABLE[key] == expected_canonical, (
                f"ALIAS_TABLE[{key!r}] = {ALIAS_TABLE[key]!r}, expected {expected_canonical!r}"
            )

    def test_adjusted_close_aliases_map_to_sentinel(self) -> None:
        """Adjusted-close aliases map to 'adj_close' sentinel, not 'close'."""
        for adj_alias in ("adj close", "adj_close", "adjusted_close"):
            assert ALIAS_TABLE[adj_alias] == "adj_close"

    def test_non_adjusted_close_aliases_map_to_close(self) -> None:
        """Non-adjusted close aliases map directly to 'close'."""
        for close_alias in ("close", "c", "close_price"):
            assert ALIAS_TABLE[close_alias] == "close"


# ---------------------------------------------------------------------------
# Shared helper for Layer 1 parsing tests
# ---------------------------------------------------------------------------


def _make_ingester() -> DataIngester:
    """Return a DataIngester with mock deps (unused by parsing methods)."""
    return DataIngester(
        store=MagicMock(),
        metadata=MagicMock(),
        normalizer=MagicMock(),
    )


_CSV_HEADER: str = "date,open,high,low,close,volume"
_CSV_ROW_1: str = "2024-01-01,100.0,105.0,99.0,103.0,1000"
_CSV_ROW_2: str = "2024-01-02,103.0,107.0,102.0,106.0,1200"


# ---------------------------------------------------------------------------
# Task 3.2 — _detect_delimiter tests
# ---------------------------------------------------------------------------


class TestDetectDelimiter:
    """Tests for DataIngester._detect_delimiter() (Task 3.2)."""

    def test_detect_comma_delimiter(self, tmp_path: Path) -> None:
        """CSV content with commas is detected correctly."""
        csv_path = tmp_path / "test.csv"
        csv_path.write_text(f"{_CSV_HEADER}\n{_CSV_ROW_1}\n{_CSV_ROW_2}\n")
        ingester = _make_ingester()
        assert ingester._detect_delimiter(csv_path) == ","

    def test_detect_tab_delimiter(self, tmp_path: Path) -> None:
        """TSV content with tabs is detected correctly."""
        tsv_path = tmp_path / "test.tsv"
        header = _CSV_HEADER.replace(",", "\t")
        row1 = _CSV_ROW_1.replace(",", "\t")
        row2 = _CSV_ROW_2.replace(",", "\t")
        tsv_path.write_text(f"{header}\n{row1}\n{row2}\n")
        ingester = _make_ingester()
        assert ingester._detect_delimiter(tsv_path) == "\t"

    def test_detect_semicolon_delimiter(self, tmp_path: Path) -> None:
        """Content with semicolons is detected correctly."""
        csv_path = tmp_path / "test.csv"
        header = _CSV_HEADER.replace(",", ";")
        row1 = _CSV_ROW_1.replace(",", ";")
        csv_path.write_text(f"{header}\n{row1}\n")
        ingester = _make_ingester()
        assert ingester._detect_delimiter(csv_path) == ";"

    def test_detect_pipe_delimiter(self, tmp_path: Path) -> None:
        """Content with pipes is detected correctly."""
        csv_path = tmp_path / "test.csv"
        header = _CSV_HEADER.replace(",", "|")
        row1 = _CSV_ROW_1.replace(",", "|")
        csv_path.write_text(f"{header}\n{row1}\n")
        ingester = _make_ingester()
        assert ingester._detect_delimiter(csv_path) == "|"

    def test_priority_comma_over_tab(self, tmp_path: Path) -> None:
        """When both comma and tab produce consistent columns, comma wins."""
        # Each line has 2 comma-separated fields AND 2 tab-separated fields.
        csv_path = tmp_path / "mixed.csv"
        csv_path.write_text("a,b\tc\nd,e\tf\n")
        ingester = _make_ingester()
        # Comma split: ["a", "b\tc"] → 2 cols, consistent ✓
        # Tab split:   ["a,b", "c"] → 2 cols, consistent ✓
        # Comma has higher priority → wins.
        assert ingester._detect_delimiter(csv_path) == ","

    def test_no_reliable_delimiter(self, tmp_path: Path) -> None:
        """Single-column data raises ValueError."""
        csv_path = tmp_path / "single.csv"
        csv_path.write_text("hello\nworld\nfoo\n")
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="No reliable delimiter"):
            ingester._detect_delimiter(csv_path)

    def test_auto_delimiter_inconsistent_columns(self, tmp_path: Path) -> None:
        """Ragged content where no delimiter gives consistent columns raises ValueError."""
        csv_path = tmp_path / "ragged.csv"
        # Comma gives 3 then 2 cols → inconsistent; other delimiters give 1 col
        csv_path.write_text("a,b,c\nd,e\n")
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="No reliable delimiter"):
            ingester._detect_delimiter(csv_path)


# ---------------------------------------------------------------------------
# Task 3.2 — _parse_file tests
# ---------------------------------------------------------------------------


class TestParseFile:
    """Tests for DataIngester._parse_file() (Task 3.2)."""

    def test_csv_happy_path(self, tmp_path: Path) -> None:
        """Valid CSV with OHLCV columns parses into DataFrame."""
        csv_path = tmp_path / "test.csv"
        csv_path.write_text(f"{_CSV_HEADER}\n{_CSV_ROW_1}\n{_CSV_ROW_2}\n")
        config = IngestConfig(**_minimal_config(file_path=csv_path))
        ingester = _make_ingester()
        df = ingester._parse_file(config)
        assert len(df) == 2
        assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]

    def test_tsv_happy_path(self, tmp_path: Path) -> None:
        """Valid TSV file parses correctly with tab delimiter."""
        tsv_path = tmp_path / "test.tsv"
        header = _CSV_HEADER.replace(",", "\t")
        row1 = _CSV_ROW_1.replace(",", "\t")
        tsv_path.write_text(f"{header}\n{row1}\n")
        config = IngestConfig(**_minimal_config(file_path=tsv_path))
        ingester = _make_ingester()
        df = ingester._parse_file(config)
        assert len(df) == 1
        assert "date" in df.columns

    def test_xlsx_happy_path(self, tmp_path: Path) -> None:
        """Valid Excel file parses into DataFrame."""
        import openpyxl

        xlsx_path = tmp_path / "test.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["date", "open", "high", "low", "close", "volume"])
        ws.append(["2024-01-01", 100, 105, 99, 103, 1000])
        ws.append(["2024-01-02", 103, 107, 102, 106, 1200])
        wb.save(xlsx_path)
        wb.close()

        config = IngestConfig(**_minimal_config(file_path=xlsx_path))
        ingester = _make_ingester()
        df = ingester._parse_file(config)
        assert len(df) == 2
        assert "date" in df.columns

    def test_encoding_utf8_sig_bom(self, tmp_path: Path) -> None:
        """File with UTF-8 BOM (byte order mark) parses correctly."""
        csv_path = tmp_path / "bom.csv"
        content = f"{_CSV_HEADER}\n{_CSV_ROW_1}\n"
        csv_path.write_bytes(b"\xef\xbb\xbf" + content.encode("utf-8"))
        config = IngestConfig(**_minimal_config(file_path=csv_path))
        ingester = _make_ingester()
        df = ingester._parse_file(config)
        assert len(df) == 1
        # BOM must not corrupt the first column name
        assert "date" in df.columns

    def test_encoding_latin1_fallback(self, tmp_path: Path) -> None:
        """Latin-1 encoded file with special chars falls back successfully."""
        csv_path = tmp_path / "latin1.csv"
        # 0xE9 = é in Latin-1, invalid as a standalone UTF-8 byte
        csv_path.write_bytes(
            b"date,open,high,low,close,volume\n"
            b"2024-01-01,100.0,105.0,99.0,103.0,1000\n"
            b"2024-01-02,103.0,107.0,102.0,caf\xe9,1200\n"
        )
        config = IngestConfig(**_minimal_config(file_path=csv_path))
        ingester = _make_ingester()
        df = ingester._parse_file(config)
        assert len(df) == 2

    def test_encoding_double_failure(self, tmp_path: Path) -> None:
        """Both UTF-8-sig and Latin-1 decoding fail → ValueError with descriptive message.

        Latin-1 maps all bytes 0x00-0xFF so it never raises UnicodeDecodeError
        naturally.  We mock ``pd.read_csv`` to force both encodings to fail,
        verifying the specific error path in ``_read_text_file()``.
        """
        csv_path = tmp_path / "bad_encoding.csv"
        csv_path.write_bytes(b"date,open,high,low,close,volume\n1,2,3,4,5,6\n")
        config = IngestConfig(**_minimal_config(file_path=csv_path))
        ingester = _make_ingester()

        import unittest.mock

        def _always_fail(*args: object, **kwargs: object) -> None:
            raise UnicodeDecodeError("utf-8", b"", 0, 1, "forced test failure")

        with (
            unittest.mock.patch("src.data.historical.ingest.pd.read_csv", side_effect=_always_fail),
            pytest.raises(ValueError, match="Cannot decode file as UTF-8 or Latin-1"),
        ):
            ingester._parse_file(config)

    def test_auto_delimiter_csv(self, tmp_path: Path) -> None:
        """Config with delimiter='auto' on CSV content auto-detects comma."""
        csv_path = tmp_path / "auto.csv"
        csv_path.write_text(f"{_CSV_HEADER}\n{_CSV_ROW_1}\n")
        config = IngestConfig(**_minimal_config(file_path=csv_path, delimiter="auto"))
        ingester = _make_ingester()
        df = ingester._parse_file(config)
        assert len(df) == 1
        assert "date" in df.columns

    def test_empty_file_rejection(self, tmp_path: Path) -> None:
        """0-byte file raises ValueError."""
        csv_path = tmp_path / "empty.csv"
        csv_path.write_text("")
        config = IngestConfig(**_minimal_config(file_path=csv_path))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="no data rows"):
            ingester._parse_file(config)

    def test_headers_only_rejection(self, tmp_path: Path) -> None:
        """File with header row but no data rows raises ValueError."""
        csv_path = tmp_path / "headers_only.csv"
        csv_path.write_text(f"{_CSV_HEADER}\n")
        config = IngestConfig(**_minimal_config(file_path=csv_path))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="no data rows"):
            ingester._parse_file(config)

    def test_unsupported_extension(self, tmp_path: Path) -> None:
        """Unsupported file extension raises ValueError listing supported formats."""
        json_path = tmp_path / "data.json"
        json_path.write_text('{"key": "value"}')
        config = IngestConfig(**_minimal_config(file_path=json_path))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match=r"Unsupported file extension.*\.csv.*\.tsv.*\.xlsx"):
            ingester._parse_file(config)

    def test_ragged_rows_error(self, tmp_path: Path) -> None:
        """CSV with inconsistent column count wraps ParserError."""
        csv_path = tmp_path / "ragged.csv"
        csv_path.write_text("a,b,c\n1,2,3\n4,5,6,7\n")
        config = IngestConfig(**_minimal_config(file_path=csv_path))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="CSV parsing error"):
            ingester._parse_file(config)

    def test_delimiter_with_excel_rejection(self, tmp_path: Path) -> None:
        """Explicit delimiter on .xlsx raises ValueError."""
        xlsx_path = tmp_path / "test.xlsx"
        xlsx_path.write_bytes(b"dummy non-empty content")
        config = IngestConfig(**_minimal_config(file_path=xlsx_path, delimiter=","))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="not applicable to Excel"):
            ingester._parse_file(config)

    def test_auto_delimiter_with_excel_rejection(self, tmp_path: Path) -> None:
        """delimiter='auto' on .xlsx raises ValueError."""
        xlsx_path = tmp_path / "test.xlsx"
        xlsx_path.write_bytes(b"dummy non-empty content")
        config = IngestConfig(**_minimal_config(file_path=xlsx_path, delimiter="auto"))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="not applicable to Excel"):
            ingester._parse_file(config)

    def test_multi_sheet_excel_logs_info(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Excel with 2+ sheets logs INFO with first sheet name."""
        import openpyxl

        xlsx_path = tmp_path / "multi.xlsx"
        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "PriceData"
        ws1.append(["date", "open", "high", "low", "close", "volume"])
        ws1.append(["2024-01-01", 100, 105, 99, 103, 1000])
        wb.create_sheet("OtherSheet")
        wb.save(xlsx_path)
        wb.close()

        config = IngestConfig(**_minimal_config(file_path=xlsx_path))
        ingester = _make_ingester()
        with caplog.at_level(logging.INFO):
            df = ingester._parse_file(config)
        assert len(df) == 1
        assert "PriceData" in caplog.text

    def test_invalid_excel_file(self, tmp_path: Path) -> None:
        """CSV content renamed to .xlsx wraps openpyxl error with detail."""
        xlsx_path = tmp_path / "fake.xlsx"
        xlsx_path.write_text("this,is,not,an,excel,file\n1,2,3,4,5,6\n")
        config = IngestConfig(**_minimal_config(file_path=xlsx_path))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="Invalid Excel file"):
            ingester._parse_file(config)

    def test_file_path_with_spaces(self, tmp_path: Path) -> None:
        """File path containing spaces works correctly."""
        dir_with_spaces = tmp_path / "my data dir"
        dir_with_spaces.mkdir()
        csv_path = dir_with_spaces / "my file.csv"
        csv_path.write_text(f"{_CSV_HEADER}\n{_CSV_ROW_1}\n")
        config = IngestConfig(**_minimal_config(file_path=csv_path))
        ingester = _make_ingester()
        df = ingester._parse_file(config)
        assert len(df) == 1

    def test_trailing_commas(self, tmp_path: Path) -> None:
        """CSV with trailing commas on all rows parses without error."""
        csv_path = tmp_path / "trailing.csv"
        # Trailing commas create a consistent extra unnamed column
        csv_path.write_text(
            "date,open,high,low,close,volume,\n2024-01-01,100,105,99,103,1000,\n2024-01-02,103,107,102,106,1200,\n"
        )
        config = IngestConfig(**_minimal_config(file_path=csv_path))
        ingester = _make_ingester()
        df = ingester._parse_file(config)
        assert len(df) == 2
        assert "date" in df.columns


# ---------------------------------------------------------------------------
# Shared helpers for column resolution tests
# ---------------------------------------------------------------------------


def _make_ohlcv_df(columns: list[str], rows: int = 2) -> pd.DataFrame:
    """Build a minimal DataFrame with the given column names and dummy data.

    Six columns required; order must match the caller's column list.
    """
    data: dict[str, list[object]] = {}
    # Default data values for each positional slot
    defaults: list[list[object]] = [
        ["2024-01-01", "2024-01-02"],  # timestamp-like
        [100.0, 103.0],  # open
        [105.0, 107.0],  # high
        [99.0, 102.0],  # low
        [103.0, 106.0],  # close
        [1000.0, 1200.0],  # volume
    ]
    for idx, col in enumerate(columns):
        slot = idx if idx < len(defaults) else 0
        data[col] = defaults[slot][:rows]
    return pd.DataFrame(data)


# ---------------------------------------------------------------------------
# Task 3.4 — _resolve_columns tests
# ---------------------------------------------------------------------------


class TestResolveColumns:
    """Tests for DataIngester._resolve_columns() (Task 3.4)."""

    def test_standard_column_names(self) -> None:
        """DataFrame with (date, open, high, low, close, volume) resolves correctly."""
        df = _make_ohlcv_df(["date", "open", "high", "low", "close", "volume"])
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._resolve_columns(df, config)
        assert list(result.columns) == ["timestamp", "open", "high", "low", "close", "volume"]
        assert len(result) == 2

    def test_vendor_aliases_yahoo(self) -> None:
        """Yahoo Finance columns (Date, Open, High, Low, Adj Close, Volume) resolve."""
        df = _make_ohlcv_df(["Date", "Open", "High", "Low", "Adj Close", "Volume"])
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._resolve_columns(df, config)
        assert list(result.columns) == ["timestamp", "open", "high", "low", "close", "volume"]
        # Adj Close becomes canonical close
        assert result["close"].iloc[0] == 103.0

    def test_vendor_aliases_tradingview(self) -> None:
        """TradingView columns (timestamp, open, high, low, close, vol) resolve."""
        df = _make_ohlcv_df(["timestamp", "open", "high", "low", "close", "vol"])
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._resolve_columns(df, config)
        assert list(result.columns) == ["timestamp", "open", "high", "low", "close", "volume"]

    def test_case_insensitive_matching(self) -> None:
        """UPPER CASE headers resolve via lowering (OPEN, HIGH, etc.)."""
        df = _make_ohlcv_df(["DATE", "OPEN", "HIGH", "LOW", "CLOSE", "VOLUME"])
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._resolve_columns(df, config)
        assert list(result.columns) == ["timestamp", "open", "high", "low", "close", "volume"]

    def test_whitespace_stripping(self) -> None:
        """Headers with leading/trailing spaces are stripped before lookup."""
        df = pd.DataFrame(
            {
                "  date  ": ["2024-01-01"],
                " open": [100.0],
                "high ": [105.0],
                " low ": [99.0],
                "close": [103.0],
                "volume": [1000.0],
            }
        )
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._resolve_columns(df, config)
        assert list(result.columns) == ["timestamp", "open", "high", "low", "close", "volume"]

    def test_adjusted_close_preference(self, caplog: pytest.LogCaptureFixture) -> None:
        """Both Close and Adj Close present → Adj Close wins, log emitted."""
        df = pd.DataFrame(
            {
                "date": ["2024-01-01"],
                "open": [100.0],
                "high": [105.0],
                "low": [99.0],
                "close": [103.0],
                "Adj Close": [104.5],
                "volume": [1000.0],
            }
        )
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        with caplog.at_level(logging.INFO):
            result = ingester._resolve_columns(df, config)
        assert result["close"].iloc[0] == 104.5
        assert "Adjusted close" in caplog.text or "preferred" in caplog.text

    def test_cli_override_bypasses_alias(self) -> None:
        """Override timestamp_col='my_ts' uses that column directly."""
        df = pd.DataFrame(
            {
                "my_ts": ["2024-01-01"],
                "open": [100.0],
                "high": [105.0],
                "low": [99.0],
                "close": [103.0],
                "volume": [1000.0],
            }
        )
        config = IngestConfig(**_minimal_config(timestamp_col="my_ts"))
        ingester = _make_ingester()
        result = ingester._resolve_columns(df, config)
        assert list(result.columns) == ["timestamp", "open", "high", "low", "close", "volume"]
        assert result["timestamp"].iloc[0] == "2024-01-01"

    def test_cli_override_column_not_found(self) -> None:
        """Override names a nonexistent column → ValueError with available headers."""
        df = _make_ohlcv_df(["date", "open", "high", "low", "close", "volume"])
        config = IngestConfig(**_minimal_config(timestamp_col="nonexistent"))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="nonexistent.*not found") as exc_info:
            ingester._resolve_columns(df, config)
        # Error message should list available columns
        assert "Available" in str(exc_info.value)

    def test_overrides_suppress_ambiguity(self) -> None:
        """Override close_col='raw_close', another column 'c' exists → no ambiguity."""
        df = pd.DataFrame(
            {
                "date": ["2024-01-01"],
                "open": [100.0],
                "high": [105.0],
                "low": [99.0],
                "raw_close": [103.0],
                "c": [102.0],
                "volume": [1000.0],
            }
        )
        config = IngestConfig(**_minimal_config(close_col="raw_close"))
        ingester = _make_ingester()
        # Should NOT raise — 'c' (alias for close) is silently dropped
        result = ingester._resolve_columns(df, config)
        assert result["close"].iloc[0] == 103.0
        assert "c" not in result.columns

    def test_unresolved_fields_error(self) -> None:
        """DataFrame missing volume-like column → ValueError lists missing fields + headers."""
        df = pd.DataFrame(
            {
                "date": ["2024-01-01"],
                "open": [100.0],
                "high": [105.0],
                "low": [99.0],
                "close": [103.0],
                # No volume column at all
                "other": [42.0],
            }
        )
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="Cannot resolve columns") as exc_info:
            ingester._resolve_columns(df, config)
        err = str(exc_info.value)
        assert "volume" in err
        assert "Available" in err

    def test_ambiguous_mapping(self) -> None:
        """Two columns both map to 'open' (e.g. 'open' and 'o') → ValueError."""
        df = pd.DataFrame(
            {
                "date": ["2024-01-01"],
                "open": [100.0],
                "o": [101.0],
                "high": [105.0],
                "low": [99.0],
                "close": [103.0],
                "volume": [1000.0],
            }
        )
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="Multiple columns map to 'open'"):
            ingester._resolve_columns(df, config)

    def test_column_ordering_independence(self) -> None:
        """Different column orderings produce same canonical mapping."""
        data_a = {
            "volume": [1000.0],
            "close": [103.0],
            "low": [99.0],
            "high": [105.0],
            "open": [100.0],
            "date": ["2024-01-01"],
        }
        data_b = {
            "date": ["2024-01-01"],
            "open": [100.0],
            "high": [105.0],
            "low": [99.0],
            "close": [103.0],
            "volume": [1000.0],
        }
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result_a = ingester._resolve_columns(pd.DataFrame(data_a), config)
        result_b = ingester._resolve_columns(pd.DataFrame(data_b), config)
        # Both produce identical canonical DataFrames
        assert list(result_a.columns) == list(result_b.columns)
        assert result_a["open"].iloc[0] == result_b["open"].iloc[0]
        assert result_a["close"].iloc[0] == result_b["close"].iloc[0]
        assert result_a["timestamp"].iloc[0] == result_b["timestamp"].iloc[0]

    def test_extra_columns_dropped(self) -> None:
        """Columns not mapping to any canonical name are silently dropped."""
        df = pd.DataFrame(
            {
                "date": ["2024-01-01"],
                "open": [100.0],
                "high": [105.0],
                "low": [99.0],
                "close": [103.0],
                "volume": [1000.0],
                "dividend": [0.5],
                "split_ratio": [1.0],
                "source_id": ["ABC"],
            }
        )
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._resolve_columns(df, config)
        assert list(result.columns) == ["timestamp", "open", "high", "low", "close", "volume"]
        assert "dividend" not in result.columns
        assert "split_ratio" not in result.columns
        assert "source_id" not in result.columns


# ---------------------------------------------------------------------------
# Task 3.6 — _parse_timestamps and timezone handling tests
# ---------------------------------------------------------------------------


def _ts_df(values: list[object]) -> pd.DataFrame:
    """Build a DataFrame with a ``timestamp`` column from *values*."""
    return pd.DataFrame({"timestamp": values})


class TestParseTimestamps:
    """Tests for DataIngester._parse_timestamps() (Task 3.6)."""

    def test_iso8601_with_utc_offset(self) -> None:
        """Timestamps like '2024-01-15T09:30:00+00:00' convert to UTC."""
        df = _ts_df(["2024-01-15T09:30:00+00:00", "2024-01-15T10:00:00+00:00"])
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._parse_timestamps(df, config)
        assert str(result.tz) == "UTC"
        assert result[0] == pd.Timestamp("2024-01-15 09:30:00", tz="UTC")
        assert result[1] == pd.Timestamp("2024-01-15 10:00:00", tz="UTC")

    def test_iso8601_with_nonzero_offset(self) -> None:
        """'2024-01-15T09:30:00-05:00' converts correctly to 14:30 UTC."""
        df = _ts_df(["2024-01-15T09:30:00-05:00"])
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._parse_timestamps(df, config)
        assert result[0] == pd.Timestamp("2024-01-15 14:30:00", tz="UTC")

    def test_iso8601_no_offset_with_timezone_flag(self) -> None:
        """Naive ISO timestamps + timezone='US/Eastern' -> localized then UTC."""
        df = _ts_df(["2024-06-15T09:30:00", "2024-06-15T10:00:00"])
        config = IngestConfig(**_minimal_config(timezone="US/Eastern"))
        ingester = _make_ingester()
        result = ingester._parse_timestamps(df, config)
        assert str(result.tz) == "UTC"
        # June → EDT (UTC-4), so 09:30 ET = 13:30 UTC
        assert result[0] == pd.Timestamp("2024-06-15 13:30:00", tz="UTC")

    def test_yyyy_mm_dd_hh_mm_ss_format(self) -> None:
        """'2024-01-15 09:30:00' with timezone flag parses correctly."""
        df = _ts_df(["2024-01-15 09:30:00", "2024-01-15 10:00:00"])
        config = IngestConfig(**_minimal_config(timezone="UTC"))
        ingester = _make_ingester()
        result = ingester._parse_timestamps(df, config)
        assert result[0] == pd.Timestamp("2024-01-15 09:30:00", tz="UTC")

    def test_yyyymmdd_format(self) -> None:
        """'20240115' -> midnight in specified timezone, then UTC."""
        df = _ts_df(["20240115", "20240116"])
        config = IngestConfig(**_minimal_config(timezone="US/Eastern"))
        ingester = _make_ingester()
        result = ingester._parse_timestamps(df, config)
        # Jan → EST (UTC-5), so midnight EST = 05:00 UTC
        assert result[0] == pd.Timestamp("2024-01-15 05:00:00", tz="UTC")

    def test_mm_dd_yyyy_format(self) -> None:
        """'01/15/2024' US month-first format."""
        df = _ts_df(["01/15/2024", "02/20/2024"])
        config = IngestConfig(**_minimal_config(timezone="UTC"))
        ingester = _make_ingester()
        result = ingester._parse_timestamps(df, config)
        # Month=01, Day=15
        assert result[0] == pd.Timestamp("2024-01-15", tz="UTC")
        assert result[1] == pd.Timestamp("2024-02-20", tz="UTC")

    def test_unix_epoch_seconds_integer(self) -> None:
        """Numeric integer values like 1705311000 -> correct UTC datetime."""
        # 1705311000 = 2024-01-15 09:30:00 UTC
        df = _ts_df([1705311000, 1705314600])
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._parse_timestamps(df, config)
        assert result[0] == pd.Timestamp("2024-01-15 09:30:00", tz="UTC")
        assert result[1] == pd.Timestamp("2024-01-15 10:30:00", tz="UTC")
        assert str(result.tz) == "UTC"

    def test_unix_epoch_seconds_float(self) -> None:
        """Float values like 1705311000.5 -> truncated to whole second."""
        df = _ts_df([1705311000.5, 1705314600.999])
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._parse_timestamps(df, config)
        # Truncated to whole seconds
        assert result[0] == pd.Timestamp("2024-01-15 09:30:00", tz="UTC")
        assert result[1] == pd.Timestamp("2024-01-15 10:30:00", tz="UTC")

    def test_mixed_offsets_same_file(self) -> None:
        """+00:00 and -05:00 in same file -> all converted to UTC correctly."""
        df = _ts_df(
            [
                "2024-01-15T09:30:00+00:00",
                "2024-01-15T09:30:00-05:00",
            ]
        )
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._parse_timestamps(df, config)
        assert result[0] == pd.Timestamp("2024-01-15 09:30:00", tz="UTC")
        assert result[1] == pd.Timestamp("2024-01-15 14:30:00", tz="UTC")

    def test_naive_without_timezone_flag_rejected(self) -> None:
        """Naive timestamps + timezone=None -> ValueError."""
        df = _ts_df(["2024-01-15 09:30:00", "2024-01-15 10:00:00"])
        config = IngestConfig(**_minimal_config(timezone=None))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="timezone-naive.*--timezone"):
            ingester._parse_timestamps(df, config)

    def test_dst_ambiguity_rejected(self) -> None:
        """Timestamps during US/Eastern fall-back (Nov first Sunday 1:30 AM) -> ValueError."""
        # 2024-11-03 01:30:00 is ambiguous in US/Eastern (DST fall-back)
        df = _ts_df(["2024-11-03 01:30:00"])
        config = IngestConfig(**_minimal_config(timezone="US/Eastern"))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="[Aa]mbiguous.*DST"):
            ingester._parse_timestamps(df, config)

    def test_invalid_timezone_rejected(self) -> None:
        """timezone='Invalid/Zone' -> ValueError."""
        df = _ts_df(["2024-01-15 09:30:00"])
        config = IngestConfig(**_minimal_config(timezone="Invalid/Zone"))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="Invalid timezone.*Invalid/Zone"):
            ingester._parse_timestamps(df, config)

    def test_mixed_aware_naive_rejected(self) -> None:
        """Some rows with offset, some without -> ValueError."""
        df = _ts_df(
            [
                "2024-01-15T09:30:00+00:00",
                "2024-01-15T10:00:00",
            ]
        )
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="[Mm]ixed timezone-aware and timezone-naive"):
            ingester._parse_timestamps(df, config)

    def test_timezone_flag_ignored_when_offsets_present(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """All rows have offsets + timezone set -> WARNING log, offsets used."""
        df = _ts_df(
            [
                "2024-01-15T09:30:00-05:00",
                "2024-01-15T10:00:00-05:00",
            ]
        )
        config = IngestConfig(**_minimal_config(timezone="Asia/Tokyo"))
        ingester = _make_ingester()
        with caplog.at_level(logging.WARNING):
            result = ingester._parse_timestamps(df, config)
        # Offsets should be used (not Tokyo), -05:00 → +5h = 14:30 UTC
        assert result[0] == pd.Timestamp("2024-01-15 14:30:00", tz="UTC")
        assert "--timezone flag ignored" in caplog.text

    def test_unparseable_timestamps_rejection(self) -> None:
        """Garbage strings -> ValueError with count and sample of up to 10."""
        df = _ts_df(["not-a-date", "also-invalid", "garbage"])
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="3 unparseable timestamps") as exc_info:
            ingester._parse_timestamps(df, config)
        err = str(exc_info.value)
        assert "not-a-date" in err
        assert "also-invalid" in err

    def test_subsecond_truncation(self) -> None:
        """'2024-01-15T09:30:00.123456+00:00' -> truncated to 09:30:00."""
        df = _ts_df(["2024-01-15T09:30:00.123456+00:00"])
        config = IngestConfig(**_minimal_config())
        ingester = _make_ingester()
        result = ingester._parse_timestamps(df, config)
        assert result[0] == pd.Timestamp("2024-01-15 09:30:00", tz="UTC")
        # Verify no sub-second component
        assert result[0].nanosecond == 0
        assert result[0].microsecond == 0

    def test_all_outputs_utc_aware(self) -> None:
        """Result DatetimeIndex has tz=UTC for every format path."""
        # ISO with offset
        df1 = _ts_df(["2024-01-15T09:30:00+00:00"])
        # Naive + timezone flag
        df2 = _ts_df(["2024-01-15 09:30:00"])
        # Unix epoch
        df3 = _ts_df([1705312200])

        ingester = _make_ingester()
        cfg_no_tz = IngestConfig(**_minimal_config())
        cfg_with_tz = IngestConfig(**_minimal_config(timezone="UTC"))

        r1 = ingester._parse_timestamps(df1, cfg_no_tz)
        r2 = ingester._parse_timestamps(df2, cfg_with_tz)
        r3 = ingester._parse_timestamps(df3, cfg_no_tz)

        for r in (r1, r2, r3):
            assert str(r.tz) == "UTC"


# ---------------------------------------------------------------------------
# Shared helper for validation tests
# ---------------------------------------------------------------------------


def _make_valid_ohlcv_df(
    n: int = 3,
    start: str = "2024-01-01",
) -> pd.DataFrame:
    """Build a valid OHLCV DataFrame with a UTC DatetimeIndex.

    All rows satisfy OHLC relationship constraints and have positive
    volume.  Suitable as a baseline for mutation-based tests.
    """
    idx = pd.date_range(start, periods=n, freq="D", tz="UTC")
    return pd.DataFrame(
        {
            "open": [100.0 + i for i in range(n)],
            "high": [110.0 + i for i in range(n)],
            "low": [90.0 + i for i in range(n)],
            "close": [105.0 + i for i in range(n)],
            "volume": [1000.0 + i for i in range(n)],
        },
        index=idx,
    )


# ---------------------------------------------------------------------------
# Task 5.2 — _validate_ohlcv tests
# ---------------------------------------------------------------------------


class TestValidateOhlcv:
    """Tests for DataIngester._validate_ohlcv() (Task 5.2)."""

    def test_string_values_coerced_to_float64(self) -> None:
        """String numeric values in OHLCV columns are coerced to float64."""
        idx = pd.date_range("2024-01-01", periods=2, freq="D", tz="UTC")
        df = pd.DataFrame(
            {
                "open": ["100.0", "101.0"],
                "high": ["110.0", "111.0"],
                "low": ["90.0", "91.0"],
                "close": ["105.0", "106.0"],
                "volume": ["1000", "1100"],
            },
            index=idx,
        )
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)
        assert len(result_df) == 2
        for col in ("open", "high", "low", "close", "volume"):
            assert result_df[col].dtype == "float64"

    def test_duplicate_timestamps_deduped_keeping_last(self) -> None:
        """Duplicate timestamps are deduped keeping last occurrence."""
        idx = pd.DatetimeIndex(
            ["2024-01-01", "2024-01-01", "2024-01-02"],
            tz="UTC",
        )
        df = pd.DataFrame(
            {
                "open": [100.0, 200.0, 103.0],
                "high": [110.0, 210.0, 113.0],
                "low": [90.0, 190.0, 93.0],
                "close": [105.0, 205.0, 108.0],
                "volume": [1000.0, 2000.0, 1200.0],
            },
            index=idx,
        )
        ingester = _make_ingester()
        result_df, _ = ingester._validate_ohlcv(df)
        assert len(result_df) == 2
        # The second occurrence (open=200) should be kept, not the first (open=100)
        jan1_row = result_df.loc[result_df.index == pd.Timestamp("2024-01-01", tz="UTC")]
        assert jan1_row["open"].iloc[0] == 200.0

    def test_100_pct_nan_column_raises_valueerror(self) -> None:
        """Column that is 100% NaN after coercion raises ValueError with column name and samples."""
        idx = pd.date_range("2024-01-01", periods=3, freq="D", tz="UTC")
        df = pd.DataFrame(
            {
                "open": ["abc", "def", "ghi"],
                "high": [110.0, 111.0, 112.0],
                "low": [90.0, 91.0, 92.0],
                "close": [105.0, 106.0, 107.0],
                "volume": [1000.0, 1100.0, 1200.0],
            },
            index=idx,
        )
        ingester = _make_ingester()
        with pytest.raises(ValueError, match=r"Column 'open'.*100% non-numeric") as exc_info:
            ingester._validate_ohlcv(df)
        err = str(exc_info.value)
        assert "abc" in err

    def test_nan_ohlc_rows_rejected(self) -> None:
        """Rows with NaN in OHLC columns are rejected."""
        df = _make_valid_ohlcv_df(3)
        df.iloc[1, df.columns.get_loc("high")] = float("nan")
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)
        assert len(result_df) == 2
        assert any("NaN" in w for w in warnings)

    def test_inf_ohlc_rows_rejected(self) -> None:
        """Rows with Inf in OHLC columns are rejected."""
        df = _make_valid_ohlcv_df(3)
        df.iloc[0, df.columns.get_loc("open")] = float("inf")
        df.iloc[2, df.columns.get_loc("close")] = float("-inf")
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)
        assert len(result_df) == 1
        assert any("Inf" in w for w in warnings)

    def test_non_positive_ohlc_rows_rejected(self) -> None:
        """Rows where OHLC values are zero or negative are rejected."""
        df = _make_valid_ohlcv_df(3)
        df.iloc[0, df.columns.get_loc("open")] = 0.0
        df.iloc[1, df.columns.get_loc("close")] = -5.0
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)
        assert len(result_df) == 1
        assert any("non-positive" in w for w in warnings)

    def test_negative_volume_rows_rejected(self) -> None:
        """Rows with negative volume are rejected."""
        df = _make_valid_ohlcv_df(3)
        df.iloc[1, df.columns.get_loc("volume")] = -100.0
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)
        assert len(result_df) == 2
        assert any("negative" in w for w in warnings)

    def test_zero_volume_permitted(self) -> None:
        """Zero volume is valid and not rejected."""
        df = _make_valid_ohlcv_df(3)
        df.iloc[0, df.columns.get_loc("volume")] = 0.0
        df.iloc[1, df.columns.get_loc("volume")] = 0.0
        df.iloc[2, df.columns.get_loc("volume")] = 0.0
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)
        assert len(result_df) == 3

    def test_ohlc_relationship_high_less_than_max_open_close(self) -> None:
        """Row where high < max(open, close) is rejected."""
        df = _make_valid_ohlcv_df(2)
        # Make high less than close: open=100, high=104, close=105 → high < close
        df.iloc[0, df.columns.get_loc("open")] = 100.0
        df.iloc[0, df.columns.get_loc("high")] = 104.0
        df.iloc[0, df.columns.get_loc("close")] = 105.0
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)
        assert len(result_df) == 1
        assert any("high" in w and "max(open, close)" in w for w in warnings)

    def test_ohlc_relationship_low_greater_than_min_open_close(self) -> None:
        """Row where low > min(open, close) is rejected."""
        df = _make_valid_ohlcv_df(2)
        # Make low > open: open=100, low=101, close=105 → low > min(open, close)=100
        df.iloc[0, df.columns.get_loc("open")] = 100.0
        df.iloc[0, df.columns.get_loc("low")] = 101.0
        df.iloc[0, df.columns.get_loc("close")] = 105.0
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)
        assert len(result_df) == 1
        assert any("low" in w and "min(open, close)" in w for w in warnings)

    def test_output_sorted_ascending(self) -> None:
        """Valid rows are sorted ascending by timestamp regardless of input order."""
        idx = pd.DatetimeIndex(
            ["2024-01-03", "2024-01-01", "2024-01-02"],
            tz="UTC",
        )
        df = pd.DataFrame(
            {
                "open": [103.0, 100.0, 101.0],
                "high": [113.0, 110.0, 111.0],
                "low": [93.0, 90.0, 91.0],
                "close": [108.0, 105.0, 106.0],
                "volume": [1300.0, 1000.0, 1100.0],
            },
            index=idx,
        )
        ingester = _make_ingester()
        result_df, _ = ingester._validate_ohlcv(df)
        assert len(result_df) == 3
        assert result_df.index.is_monotonic_increasing

    def test_warnings_capped_at_10_samples(self) -> None:
        """Warnings list contains at most 10 sample violation descriptions."""
        # Create 15 invalid rows (NaN in open) + 1 valid row
        idx = pd.date_range("2024-01-01", periods=16, freq="D", tz="UTC")
        data = {
            "open": [float("nan")] * 15 + [100.0],
            "high": [110.0] * 15 + [110.0],
            "low": [90.0] * 15 + [90.0],
            "close": [105.0] * 15 + [105.0],
            "volume": [1000.0] * 15 + [1000.0],
        }
        df = pd.DataFrame(data, index=idx)
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)
        assert len(result_df) == 1
        # Warnings: up to 10 sample lines + 1 aggregate line
        sample_warnings = [w for w in warnings if w.startswith("Row ")]
        assert len(sample_warnings) <= 10

    def test_all_rows_rejected_returns_empty_dataframe(self) -> None:
        """When all rows fail validation, returns empty DataFrame + warnings."""
        df = _make_valid_ohlcv_df(3)
        df["open"] = [0.0, -1.0, float("nan")]
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)
        assert len(result_df) == 0
        assert len(warnings) > 0
        # Verify columns and dtypes preserved
        assert list(result_df.columns) == ["open", "high", "low", "close", "volume"]

    def test_mixed_valid_invalid_only_valid_returned(self) -> None:
        """Mixed valid/invalid rows: only valid rows returned."""
        df = _make_valid_ohlcv_df(4)
        # Row 1: NaN in close → rejected
        df.iloc[1, df.columns.get_loc("close")] = float("nan")
        # Row 3: negative volume → rejected
        df.iloc[3, df.columns.get_loc("volume")] = -10.0
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)
        assert len(result_df) == 2
        # Rows 0 and 2 should survive
        assert result_df["open"].iloc[0] == 100.0
        assert result_df["open"].iloc[1] == 102.0


# ---------------------------------------------------------------------------
# Shared helpers for overlap policy tests
# ---------------------------------------------------------------------------


def _make_real_ingester(tmp_path: Path) -> tuple[DataIngester, ParquetStore, MetadataIndex]:
    """Return a DataIngester with real ParquetStore and MetadataIndex.

    Needed for overlap policy tests that exercise actual file I/O.
    """
    from src.data.historical.parquet_store import ParquetStore

    storage_root = tmp_path / "storage"
    storage_root.mkdir()
    store = ParquetStore(storage_root.resolve())
    metadata = _make_index(tmp_path)
    ingester = DataIngester(store=store, metadata=metadata, normalizer=MagicMock())
    return ingester, store, metadata


def _write_existing_data(
    store: ParquetStore,
    symbol: str = "AAPL",
    sec_type: str = "STK",
    bar_size: str = "1 day",
    start: str = "2024-01-01",
    periods: int = 5,
) -> pd.DataFrame:
    """Write a valid OHLCV DataFrame to the store and return it."""
    idx = pd.date_range(start, periods=periods, freq="D", tz="UTC")
    df = pd.DataFrame(
        {
            "open": [100.0 + i for i in range(periods)],
            "high": [110.0 + i for i in range(periods)],
            "low": [90.0 + i for i in range(periods)],
            "close": [105.0 + i for i in range(periods)],
            "volume": [1000.0 + i for i in range(periods)],
        },
        index=idx,
    )
    store.write(df, symbol, sec_type, bar_size)
    return df


def _make_incoming_df(
    start: str = "2024-01-10",
    periods: int = 3,
) -> pd.DataFrame:
    """Build a valid incoming OHLCV DataFrame with a UTC DatetimeIndex."""
    idx = pd.date_range(start, periods=periods, freq="D", tz="UTC")
    return pd.DataFrame(
        {
            "open": [200.0 + i for i in range(periods)],
            "high": [210.0 + i for i in range(periods)],
            "low": [190.0 + i for i in range(periods)],
            "close": [205.0 + i for i in range(periods)],
            "volume": [2000.0 + i for i in range(periods)],
        },
        index=idx,
    )


# ---------------------------------------------------------------------------
# Task 5.4 — Overlap policy tests
# ---------------------------------------------------------------------------


class TestOverlapPolicies:
    """Tests for _apply_overlap_policy() and _overwrite_with_backup() (Task 5.4)."""

    def test_reject_policy_existing_data_returns_error(self, tmp_path: Path) -> None:
        """Reject policy: existing data present → rejection with ISO 8601 UTC time ranges."""
        ingester, store, _ = _make_real_ingester(tmp_path)
        _write_existing_data(store)
        incoming = _make_incoming_df()
        config = IngestConfig(**_minimal_config(overlap_policy="reject"))
        result, error = ingester._apply_overlap_policy(config, incoming)
        assert result is None
        assert error is not None
        assert "already exists" in error
        # Verify ISO 8601 UTC timestamps in error message
        assert "2024-01-01" in error
        assert "2024-01-05" in error

    def test_reject_policy_no_existing_data_passes(self, tmp_path: Path) -> None:
        """Reject policy: no existing data → passes through incoming DataFrame."""
        ingester, _, _ = _make_real_ingester(tmp_path)
        incoming = _make_incoming_df()
        config = IngestConfig(**_minimal_config(overlap_policy="reject"))
        result, error = ingester._apply_overlap_policy(config, incoming)
        assert error is None
        assert result is not None
        assert len(result) == len(incoming)

    def test_merge_policy_disjoint_timestamps_succeeds(self, tmp_path: Path) -> None:
        """Merge policy: disjoint timestamps → concatenated and sorted."""
        ingester, store, _ = _make_real_ingester(tmp_path)
        _write_existing_data(store, start="2024-01-01", periods=3)  # Jan 1-3
        incoming = _make_incoming_df(start="2024-01-10", periods=2)  # Jan 10-11
        config = IngestConfig(**_minimal_config(overlap_policy="merge"))
        result, error = ingester._apply_overlap_policy(config, incoming)
        assert error is None
        assert result is not None
        assert len(result) == 5  # 3 existing + 2 incoming
        assert result.index.is_monotonic_increasing

    def test_merge_policy_overlapping_timestamps_rejected(self, tmp_path: Path) -> None:
        """Merge policy: overlapping timestamps → rejection with overlapping range."""
        ingester, store, _ = _make_real_ingester(tmp_path)
        _write_existing_data(store, start="2024-01-01", periods=5)  # Jan 1-5
        incoming = _make_incoming_df(start="2024-01-03", periods=3)  # Jan 3-5 overlap
        config = IngestConfig(**_minimal_config(overlap_policy="merge"))
        result, error = ingester._apply_overlap_policy(config, incoming)
        assert result is None
        assert error is not None
        assert "Overlapping" in error
        assert "2024-01-03" in error

    def test_overwrite_policy_replaces_existing_data(self, tmp_path: Path) -> None:
        """Overwrite policy: replaces existing data entirely."""
        ingester, store, _ = _make_real_ingester(tmp_path)
        _write_existing_data(store, start="2024-01-01", periods=5)
        incoming = _make_incoming_df(start="2024-06-01", periods=2)
        config = IngestConfig(**_minimal_config(overlap_policy="overwrite"))
        result, error = ingester._apply_overlap_policy(config, incoming)
        assert error is None
        assert result is not None
        # Simulate Step 8 — the caller writes the returned DataFrame
        store.write(result, config.symbol, config.sec_type, config.bar_size)
        # Clean up overwrite backup
        bak = getattr(ingester, "_overwrite_backup_path", None)
        if bak is not None and bak.exists():
            bak.unlink()
        # Verify existing data was replaced — read from store
        stored = store.read("AAPL", "STK", "1 day")
        assert stored is not None
        assert len(stored) == 2
        assert stored["open"].iloc[0] == 200.0

    def test_overwrite_policy_restores_bak_on_failure(self, tmp_path: Path) -> None:
        """Overwrite policy: restores .bak on write failure."""
        ingester, store, _ = _make_real_ingester(tmp_path)
        existing_df = _write_existing_data(store, start="2024-01-01", periods=3)

        # Create a bad DataFrame that will fail ParquetStore._validate_schema
        bad_df = pd.DataFrame({"bad_col": [1, 2]})
        with pytest.raises(ValueError, match="DataFrame"):
            ingester._overwrite_with_backup(bad_df, "AAPL", "STK", "1 day")

        # Verify original data is still readable
        restored = store.read("AAPL", "STK", "1 day")
        assert restored is not None
        assert len(restored) == len(existing_df)

    def test_overwrite_policy_no_existing_data(self, tmp_path: Path) -> None:
        """Overwrite policy: no existing data → writes normally via _overwrite_with_backup."""
        ingester, store, _ = _make_real_ingester(tmp_path)
        incoming = _make_incoming_df(start="2024-01-01", periods=3)
        config = IngestConfig(**_minimal_config(overlap_policy="overwrite"))
        result, error = ingester._apply_overlap_policy(config, incoming)
        assert error is None
        assert result is not None
        assert len(result) == 3
        # When no existing data, df is returned for the caller to write.
        # The _overwrite_with_backup path is not triggered for non-existing data.

    def test_merge_result_sorted_by_timestamp(self, tmp_path: Path) -> None:
        """Merge policy: result is sorted ascending by timestamp."""
        ingester, store, _ = _make_real_ingester(tmp_path)
        # Existing: Jan 10-12
        _write_existing_data(store, start="2024-01-10", periods=3)
        # Incoming: Jan 1-3 (before existing)
        incoming = _make_incoming_df(start="2024-01-01", periods=3)
        config = IngestConfig(**_minimal_config(overlap_policy="merge"))
        result, error = ingester._apply_overlap_policy(config, incoming)
        assert error is None
        assert result is not None
        assert result.index.is_monotonic_increasing
        # First row should be Jan 1 (incoming), not Jan 10 (existing)
        assert result.index[0].day == 1

    def test_overwrite_bak_deleted_on_success(self, tmp_path: Path) -> None:
        """Overwrite: .bak file is deleted after successful write."""
        ingester, store, _ = _make_real_ingester(tmp_path)
        _write_existing_data(store, start="2024-01-01", periods=3)

        # Find the existing file path before overwrite
        existing_path = store.get_file_path("AAPL", "STK", "1 day")
        assert existing_path is not None
        bak_path = existing_path.with_suffix(existing_path.suffix + ".bak")

        incoming = _make_incoming_df(start="2024-06-01", periods=2)
        ingester._overwrite_with_backup(incoming, "AAPL", "STK", "1 day")

        # .bak must not exist
        assert not bak_path.exists()
        # New file must exist and be readable
        stored = store.read("AAPL", "STK", "1 day")
        assert stored is not None
        assert len(stored) == 2


# ---------------------------------------------------------------------------
# Shared helpers for end-to-end orchestration tests
# ---------------------------------------------------------------------------


def _write_test_csv(tmp_path: Path, filename: str = "test.csv", rows: int = 3) -> Path:
    """Create a valid CSV file with OHLCV data and naive date strings."""
    csv_path = tmp_path / filename
    lines = ["date,open,high,low,close,volume"]
    lines.extend(
        f"2024-01-{i + 1:02d},{100.0 + i},{110.0 + i},{90.0 + i},{105.0 + i},{1000.0 + i}" for i in range(rows)
    )
    csv_path.write_text("\n".join(lines) + "\n")
    return csv_path


def _make_e2e_ingester(
    tmp_path: Path,
    normalizer: object = None,
) -> tuple:
    """Return a (DataIngester, ParquetStore, MetadataIndex) tuple with real deps.

    Optionally accepts a normalizer (``None`` or mock/real instance).
    """
    from src.data.historical.parquet_store import ParquetStore

    storage_root = tmp_path / "storage"
    storage_root.mkdir()
    store = ParquetStore(storage_root.resolve())
    metadata = _make_index(tmp_path)
    ingester = DataIngester(store=store, metadata=metadata, normalizer=normalizer)
    return ingester, store, metadata


def _ingest_config(csv_path: Path, **overrides: object) -> IngestConfig:
    """Build an IngestConfig for the given CSV file with defaults."""
    base: dict[str, object] = {
        "file_path": csv_path,
        "symbol": "AAPL",
        "bar_size": "1 day",
        "timezone": "UTC",
        "currency": "USD",
    }
    base.update(overrides)
    return IngestConfig(**base)


# ---------------------------------------------------------------------------
# Task 7.3 — End-to-end orchestration tests
# ---------------------------------------------------------------------------


class TestIngestEndToEnd:
    """Tests for DataIngester.ingest() end-to-end flow (Task 7.3)."""

    def test_successful_full_import(self, tmp_path: Path) -> None:
        """Happy path: valid CSV → IngestResult with success=True, data readable."""
        ingester, store, _metadata = _make_e2e_ingester(tmp_path)
        csv_path = _write_test_csv(tmp_path)
        config = _ingest_config(csv_path)

        result = ingester.ingest(config)

        assert result.success is True
        assert result.rows_imported == 3
        assert result.rows_rejected == 0
        assert result.parquet_path is not None
        assert result.parquet_path.exists()
        assert result.error_message is None

        # Readback verification
        stored = store.read("AAPL", "STK", "1 day")
        assert stored is not None
        assert len(stored) == 3
        assert stored["open"].iloc[0] == 100.0
        assert stored["close"].iloc[2] == 107.0

    def test_partial_rejection(self, tmp_path: Path) -> None:
        """One bad bar -> nothing is imported, and the message names its line (R89)."""
        ingester, store, _metadata = _make_e2e_ingester(tmp_path)
        csv_path = tmp_path / "partial.csv"
        csv_path.write_text(
            "date,open,high,low,close,volume\n"
            "2024-01-01,100.0,110.0,90.0,105.0,1000\n"
            "2024-01-02,NaN,111.0,91.0,106.0,1100\n"
            "2024-01-03,102.0,112.0,92.0,107.0,1200\n"
        )
        config = _ingest_config(csv_path)

        result = ingester.ingest(config)

        assert result.success is False
        assert result.rows_imported == 0
        assert result.rows_rejected == 1
        assert "line 3: open NaN" in result.error_message
        assert len(result.warnings) > 0
        assert result.parquet_path is None
        assert not store.exists("AAPL", "STK", "1 day")

    def test_all_rows_rejected(self, tmp_path: Path) -> None:
        """All rows invalid → success=False, no Parquet written."""
        ingester, store, _metadata = _make_e2e_ingester(tmp_path)
        csv_path = tmp_path / "all_bad.csv"
        csv_path.write_text(
            "date,open,high,low,close,volume\n"
            "2024-01-01,0.0,110.0,90.0,105.0,1000\n"
            "2024-01-02,-5.0,111.0,91.0,106.0,1100\n"
        )
        config = _ingest_config(csv_path)

        result = ingester.ingest(config)

        assert result.success is False
        assert result.rows_imported == 0
        assert result.rows_rejected == 2
        assert result.parquet_path is None
        assert "All" in result.error_message
        assert not store.exists("AAPL", "STK", "1 day")

    def test_no_normalizer_injected(self, tmp_path: Path) -> None:
        """normalizer=None → normalization_result=None, import still succeeds."""
        ingester, store, _metadata = _make_e2e_ingester(tmp_path, normalizer=None)
        csv_path = _write_test_csv(tmp_path)
        config = _ingest_config(csv_path)

        result = ingester.ingest(config)

        assert result.success is True
        assert result.normalization_result is None
        assert result.rows_imported == 3

    def test_skip_normalize_flag(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """skip_normalize=True → normalization skipped, INFO logged."""
        mock_normalizer = MagicMock()
        ingester, _store, _metadata = _make_e2e_ingester(tmp_path, normalizer=mock_normalizer)
        csv_path = _write_test_csv(tmp_path)
        config = _ingest_config(csv_path, skip_normalize=True)

        with caplog.at_level(logging.INFO):
            result = ingester.ingest(config)

        assert result.success is True
        assert result.normalization_result is None
        mock_normalizer.normalize.assert_not_called()
        assert "skip_normalize" in caplog.text

    def test_normalization_raises_exception(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Normalization raises → success=True, Parquet preserved, WARNING logged."""
        mock_normalizer = MagicMock()
        mock_normalizer.normalize.side_effect = RuntimeError("normalizer boom")
        ingester, store, _metadata = _make_e2e_ingester(tmp_path, normalizer=mock_normalizer)
        csv_path = _write_test_csv(tmp_path)
        config = _ingest_config(csv_path)

        with caplog.at_level(logging.WARNING):
            result = ingester.ingest(config)

        assert result.success is True
        assert result.normalization_result is None
        assert result.parquet_path is not None
        assert store.exists("AAPL", "STK", "1 day")
        assert "normalization failed" in caplog.text

    def test_no_trading_schedule_graceful(self, tmp_path: Path) -> None:
        """No trading schedule in metadata → normalization returns success with 0 gaps."""
        from src.data.historical.normalizer import DataNormalizer
        from src.data.historical.parquet_store import ParquetStore

        storage_root = tmp_path / "storage"
        storage_root.mkdir()
        store = ParquetStore(storage_root.resolve())
        metadata = _make_index(tmp_path)
        normalizer = DataNormalizer(store=store, metadata=metadata)
        ingester = DataIngester(store=store, metadata=metadata, normalizer=normalizer)

        csv_path = _write_test_csv(tmp_path)
        config = _ingest_config(csv_path)

        result = ingester.ingest(config)

        assert result.success is True
        assert result.rows_imported == 3
        # No trading schedule → normalizer returns success with 0/0
        if result.normalization_result is not None:
            assert result.normalization_result.success is True
            assert result.normalization_result.gaps_detected == 0

    def test_orphan_cleanup_on_metadata_failure(self, tmp_path: Path) -> None:
        """Metadata upsert failure → Parquet file deleted as orphan cleanup."""
        ingester, store, metadata = _make_e2e_ingester(tmp_path)
        csv_path = _write_test_csv(tmp_path)
        config = _ingest_config(csv_path)

        # Mock metadata upsert to fail
        metadata.upsert_import_metadata = MagicMock(side_effect=sqlite3.OperationalError("db locked"))

        with pytest.raises(sqlite3.OperationalError, match="db locked"):
            ingester.ingest(config)

        # Orphan cleanup should have deleted the Parquet file
        assert not store.exists("AAPL", "STK", "1 day")

    def test_orphan_cleanup_failure_logs_critical(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Metadata upsert + Parquet delete both fail → CRITICAL logged."""
        from unittest.mock import patch

        ingester, _store, metadata = _make_e2e_ingester(tmp_path)
        csv_path = _write_test_csv(tmp_path)
        config = _ingest_config(csv_path)

        metadata.upsert_import_metadata = MagicMock(side_effect=sqlite3.OperationalError("db locked"))

        with (
            caplog.at_level(logging.CRITICAL),
            patch.object(Path, "unlink", side_effect=OSError("permission denied")),
            pytest.raises(sqlite3.OperationalError, match="db locked"),
        ):
            ingester.ingest(config)

        assert "Orphan" in caplog.text

    def test_oserror_propagation_file_not_found(self, tmp_path: Path) -> None:
        """File not found → OSError propagates (not caught by ingest)."""
        ingester, _store, _metadata = _make_e2e_ingester(tmp_path)
        nonexistent = tmp_path / "no_such_file.csv"
        config = _ingest_config(nonexistent)

        with pytest.raises(OSError, match="not found"):
            ingester.ingest(config)

    def test_import_filename_uses_basename_only(self, tmp_path: Path) -> None:
        """import_filename passed to metadata is the basename, not full path."""
        ingester, _store, metadata = _make_e2e_ingester(tmp_path)
        subdir = tmp_path / "deep" / "nested"
        subdir.mkdir(parents=True)
        csv_path = _write_test_csv(subdir, "my_data.csv")
        config = _ingest_config(csv_path)

        # Spy on upsert_import_metadata to capture the import_filename argument
        original_upsert = metadata.upsert_import_metadata
        captured_calls: list[dict[str, object]] = []

        def spy_upsert(*args: object, **kwargs: object) -> None:
            captured_calls.append(kwargs)
            return original_upsert(**kwargs)

        metadata.upsert_import_metadata = spy_upsert

        result = ingester.ingest(config)
        assert result.success is True

        assert len(captured_calls) == 1
        assert captured_calls[0]["import_filename"] == "my_data.csv"

    def test_merge_policy_metadata_combined_ranges(self, tmp_path: Path) -> None:
        """Merge policy: metadata uses min/max of combined existing + imported ranges."""
        ingester, store, metadata = _make_e2e_ingester(tmp_path)

        # First import: Jan 8-10
        csv1 = tmp_path / "first.csv"
        csv1.write_text(
            "date,open,high,low,close,volume\n"
            "2024-01-08,100.0,110.0,90.0,105.0,1000\n"
            "2024-01-09,101.0,111.0,91.0,106.0,1100\n"
            "2024-01-10,102.0,112.0,92.0,107.0,1200\n"
        )
        config1 = _ingest_config(csv1)
        result1 = ingester.ingest(config1)
        assert result1.success is True

        # Second import with merge: Jan 1-3 (disjoint, earlier)
        csv2 = tmp_path / "second.csv"
        csv2.write_text(
            "date,open,high,low,close,volume\n"
            "2024-01-01,200.0,210.0,190.0,205.0,2000\n"
            "2024-01-02,201.0,211.0,191.0,206.0,2100\n"
            "2024-01-03,202.0,212.0,192.0,207.0,2200\n"
        )
        config2 = _ingest_config(csv2, overlap_policy="merge")
        result2 = ingester.ingest(config2)
        assert result2.success is True

        # Metadata should span combined range: Jan 1 to Jan 10
        first_ts, last_ts = metadata.get_download_range("AAPL", "STK", "SMART", "USD", "1 day")
        assert first_ts is not None
        assert last_ts is not None
        assert first_ts.day == 1
        assert last_ts.day == 10

    def test_overwrite_policy_updates_source_to_user_import(self, tmp_path: Path) -> None:
        """Overwrite: metadata source updated to 'user_import'."""
        ingester, store, metadata = _make_e2e_ingester(tmp_path)

        # Seed existing IBKR data via the standard download path
        ts_first = datetime(2024, 1, 1, tzinfo=UTC)
        ts_last = datetime(2024, 1, 5, tzinfo=UTC)
        metadata.update_download_range("AAPL", "STK", "SMART", "USD", "1 day", ts_first, ts_last)

        # Write actual Parquet data so the store has existing data
        idx = pd.date_range("2024-01-01", periods=5, freq="D", tz="UTC")
        existing_df = pd.DataFrame(
            {
                "open": [100.0 + i for i in range(5)],
                "high": [110.0 + i for i in range(5)],
                "low": [90.0 + i for i in range(5)],
                "close": [105.0 + i for i in range(5)],
                "volume": [1000.0 + i for i in range(5)],
            },
            index=idx,
        )
        store.write(existing_df, "AAPL", "STK", "1 day")

        # Verify source is 'ibkr' initially
        cursor = metadata._conn.execute(
            "SELECT source FROM download_state WHERE symbol = ? AND sec_type = ?",
            ("AAPL", "STK"),
        )
        row = cursor.fetchone()
        assert row["source"] == "ibkr"

        # Overwrite with user import
        csv_path = _write_test_csv(tmp_path)
        config = _ingest_config(csv_path, overlap_policy="overwrite")
        result = ingester.ingest(config)
        assert result.success is True

        # Verify source updated to 'user_import'
        cursor = metadata._conn.execute(
            "SELECT source FROM download_state WHERE symbol = ? AND sec_type = ?",
            ("AAPL", "STK"),
        )
        row = cursor.fetchone()
        assert row["source"] == "user_import"


# ---------------------------------------------------------------------------
# Task 9.3 — CLI handler unit tests
# ---------------------------------------------------------------------------


def _make_ingest_args(**overrides: object) -> argparse.Namespace:
    """Build an argparse.Namespace mimicking parsed ingest CLI arguments."""
    defaults: dict[str, object] = {
        "file": "test.csv",
        "symbol": "AAPL",
        "bar_size": "1 day",
        "sec_type": "STK",
        "exchange": "SMART",
        "currency": "USD",
        "timezone": "UTC",
        "delimiter": None,
        "provider": "yahoo",
        "preset": "auto",
        "file_symbol": None,
        "date_order": None,
        "split": None,
        "splits": None,
        "official_daily": False,
        "preview": False,
        "json": False,
        "timestamp_col": None,
        "open_col": None,
        "high_col": None,
        "low_col": None,
        "close_col": None,
        "volume_col": None,
        "merge": False,
        "overwrite": False,
        "skip_normalize": True,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _make_test_config(tmp_path: Path) -> SystemConfig:
    """Build a minimal SystemConfig with storage paths pointing at tmp_path."""
    from src.core.config import SystemConfig

    storage_root = tmp_path / "storage"
    storage_root.mkdir(exist_ok=True)

    return SystemConfig(
        storage={"historical_data_path": str(storage_root.resolve()), "log_dir": str(tmp_path / "logs")},
    )


class TestCmdIngest:
    """Tests for _cmd_ingest() CLI handler (Task 9.3)."""

    def test_successful_ingest_returns_zero(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Happy path: valid CSV → exit code 0 and structured INFO log."""
        from src.cli.research.commands import _cmd_ingest

        csv_path = _write_test_csv(tmp_path, "good.csv")
        args = _make_ingest_args(file=str(csv_path), skip_normalize=True)
        config = _make_test_config(tmp_path)

        with caplog.at_level(logging.INFO):
            exit_code = _cmd_ingest(args, config)

        assert exit_code == 0
        assert "Ingest complete" in caplog.text
        assert "AAPL" in caplog.text
        assert "rows_imported=3" in caplog.text

    def test_file_not_found_returns_one(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Non-existent file → exit code 1 with resolved path in error."""
        from src.cli.research.commands import _cmd_ingest

        nonexistent = tmp_path / "no_such_file.csv"
        args = _make_ingest_args(file=str(nonexistent))
        config = _make_test_config(tmp_path)

        with caplog.at_level(logging.ERROR):
            exit_code = _cmd_ingest(args, config)

        assert exit_code == 1
        assert "not found" in caplog.text.lower() or "File not found" in caplog.text

    def test_directory_path_returns_one(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Directory path (not a file) → exit code 1."""
        from src.cli.research.commands import _cmd_ingest

        dir_path = tmp_path / "somedir"
        dir_path.mkdir()
        args = _make_ingest_args(file=str(dir_path))
        config = _make_test_config(tmp_path)

        with caplog.at_level(logging.ERROR):
            exit_code = _cmd_ingest(args, config)

        assert exit_code == 1
        assert "Not a file" in caplog.text

    def test_merge_and_overwrite_mutual_exclusion(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """--merge and --overwrite both set → exit code 1."""
        from src.cli.research.commands import _cmd_ingest

        csv_path = _write_test_csv(tmp_path)
        args = _make_ingest_args(file=str(csv_path), merge=True, overwrite=True)
        config = _make_test_config(tmp_path)

        with caplog.at_level(logging.ERROR):
            exit_code = _cmd_ingest(args, config)

        assert exit_code == 1
        assert "mutually exclusive" in caplog.text

    def test_invalid_symbol_returns_one(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Invalid symbol with unsafe chars → Pydantic ValidationError → exit code 1."""
        from src.cli.research.commands import _cmd_ingest

        csv_path = _write_test_csv(tmp_path)
        args = _make_ingest_args(file=str(csv_path), symbol="BAD/SYM")
        config = _make_test_config(tmp_path)

        with caplog.at_level(logging.ERROR):
            exit_code = _cmd_ingest(args, config)

        assert exit_code == 1
        assert "Invalid ingest configuration" in caplog.text

    def test_invalid_bar_size_returns_one(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Invalid bar_size not in VALID_BAR_SIZES → exit code 1."""
        from src.cli.research.commands import _cmd_ingest

        csv_path = _write_test_csv(tmp_path)
        args = _make_ingest_args(file=str(csv_path), bar_size="42 mins")
        config = _make_test_config(tmp_path)

        with caplog.at_level(logging.ERROR):
            exit_code = _cmd_ingest(args, config)

        assert exit_code == 1
        assert "Invalid ingest configuration" in caplog.text

    def test_file_validation_before_pydantic(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """File path validation runs BEFORE IngestConfig Pydantic validation."""
        from src.cli.research.commands import _cmd_ingest

        # Provide a non-existent file AND an invalid symbol.
        # If file check runs first, we get the file error, not pydantic.
        nonexistent = tmp_path / "missing.csv"
        args = _make_ingest_args(file=str(nonexistent), symbol="BAD/SYM")
        config = _make_test_config(tmp_path)

        with caplog.at_level(logging.ERROR):
            exit_code = _cmd_ingest(args, config)

        assert exit_code == 1
        # File-not-found should appear, not pydantic validation error
        assert "not found" in caplog.text.lower() or "File not found" in caplog.text
        assert "Invalid ingest configuration" not in caplog.text

    def test_failure_result_logs_error(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Ingest failure (all rows invalid) → ERROR log with [SYSTEM.DATA] and exit code 1."""
        from src.cli.research.commands import _cmd_ingest

        # CSV with all non-positive prices → all rows rejected
        csv_path = tmp_path / "bad_data.csv"
        csv_path.write_text(
            "date,open,high,low,close,volume\n"
            "2024-01-01,0.0,110.0,90.0,105.0,1000\n"
            "2024-01-02,-5.0,111.0,91.0,106.0,1100\n"
        )
        args = _make_ingest_args(file=str(csv_path))
        config = _make_test_config(tmp_path)

        with caplog.at_level(logging.ERROR):
            exit_code = _cmd_ingest(args, config)

        assert exit_code == 1
        assert "Ingest failed" in caplog.text


# ---------------------------------------------------------------------------
# Phase 9B T2 — Edge-case tests for parsing and validation
# ---------------------------------------------------------------------------


class TestAmbiguousDateFormat:
    """Dates that can be day/month or month/day, such as ``"03/04/2024"``, are not guessed (R89)."""

    def test_ambiguous_dates_are_refused(self) -> None:
        df = _ts_df(["03/04/2024", "06/07/2024"])
        config = IngestConfig(**_minimal_config(timezone="UTC"))
        with pytest.raises(ValueError, match="--date-order"):
            _make_ingester()._parse_timestamps(df, config)

    @pytest.mark.parametrize(("order", "month", "day"), [("mdy", 3, 4), ("dmy", 4, 3)])
    def test_date_order_decides(self, order: str, month: int, day: int) -> None:
        df = _ts_df(["03/04/2024", "06/07/2024"])
        config = IngestConfig(**_minimal_config(timezone="UTC", date_order=order))
        result = _make_ingester()._parse_timestamps(df, config)
        assert (result[0].month, result[0].day) == (month, day)

    def test_unambiguous_dates_with_day_greater_than_12(self) -> None:
        """'15/01/2024' is unambiguous (day=15 > 12) — still parsed via mixed fallback."""
        df = _ts_df(["15/01/2024", "28/02/2024"])
        config = IngestConfig(**_minimal_config(timezone="UTC"))
        ingester = _make_ingester()
        result = ingester._parse_timestamps(df, config)

        # Day > 12 forces day-first interpretation in pandas mixed fallback
        assert result[0].day == 15
        assert result[0].month == 1
        assert result[1].day == 28
        assert result[1].month == 2


class TestStringTypedEpochTimestamps:
    """Test that epoch timestamps stored as strings in a CSV column are
    correctly detected and handled.

    String-valued epoch columns (e.g. ``"1704067200"``) have ``object``
    dtype in pandas, so they do NOT pass ``_is_numeric_column()`` and
    instead go through the string format detection path.  The string
    parser cannot interpret bare epoch-second values, so they are
    rejected with a ValueError listing the unparseable samples.

    This is a known limitation — the T3 backlog tracks optional
    numeric string detection as a future enhancement.
    """

    def test_string_epoch_rejected_with_unparseable_error(self) -> None:
        """String epoch values like '1705311000' are rejected as unparseable."""
        # 1705311000 = 2024-01-15 09:30:00 UTC — but stored as string
        df = _ts_df(["1705311000", "1705314600"])
        config = IngestConfig(**_minimal_config(timezone="UTC"))
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="unparseable timestamps"):
            ingester._parse_timestamps(df, config)

    def test_string_epoch_column_dtype_is_object(self) -> None:
        """Confirm string epoch values have object dtype (not numeric)."""
        df = _ts_df(["1705311000", "1705314600"])
        # dtype should be 'object', not int/float
        assert df["timestamp"].dtype == object
        # _is_numeric_column must return False for this
        assert not DataIngester._is_numeric_column(df["timestamp"])


class TestCommaFormattedNumbers:
    """Test behavior when OHLCV columns contain comma-formatted numbers
    like ``"1,234.56"``.

    The ingester's ``_coerce_ohlcv_columns()`` uses ``pd.to_numeric(errors="coerce")``,
    which treats comma-formatted values as non-numeric (NaN after coercion).
    Rows with NaN in OHLC columns are then rejected by ``_validate_rows()``.
    """

    def test_comma_formatted_ohlcv_coerced_to_nan_and_rejected(self) -> None:
        """Comma-formatted numbers are coerced to NaN and their rows rejected."""
        idx = pd.date_range("2024-01-01", periods=3, freq="D", tz="UTC")
        df = pd.DataFrame(
            {
                "open": ["1,000.00", "2,500.50", "100.0"],
                "high": ["1,100.00", "2,600.00", "110.0"],
                "low": ["900.00", "2,400.00", "90.0"],
                "close": ["1,050.00", "2,550.00", "105.0"],
                "volume": ["10,000", "20,000", "1000"],
            },
            index=idx,
        )
        ingester = _make_ingester()
        result_df, warnings = ingester._validate_ohlcv(df)

        # Only the third row (no commas) should survive
        assert len(result_df) == 1
        assert result_df["open"].iloc[0] == pytest.approx(100.0)
        # Warnings should indicate rejected rows
        assert any("Rejected" in w for w in warnings)

    def test_all_comma_formatted_raises_100_pct_non_numeric(self) -> None:
        """If every value in an OHLCV column has commas, it's 100% NaN → ValueError."""
        idx = pd.date_range("2024-01-01", periods=2, freq="D", tz="UTC")
        df = pd.DataFrame(
            {
                "open": ["1,000.00", "2,000.00"],
                "high": ["1,100.00", "2,100.00"],
                "low": ["900.00", "1,900.00"],
                "close": ["1,050.00", "2,050.00"],
                "volume": ["10,000", "20,000"],
            },
            index=idx,
        )
        ingester = _make_ingester()
        with pytest.raises(ValueError, match="100% non-numeric"):
            ingester._validate_ohlcv(df)

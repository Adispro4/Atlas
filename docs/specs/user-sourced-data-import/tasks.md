# Implementation Plan: User-Sourced Data Import (Feature 9.8)

## Overview

Leaf-first implementation of the User-Sourced Data Import feature, a single-class composition layer in `src/data/historical/ingest.py` that parses external OHLCV files (CSV, TSV, Excel), validates them against the project's canonical schema, and writes them via the existing `ParquetStore` API. A CLI subcommand (`research.py ingest`) wraps the programmatic API. Layer 0 adds zero-dependency leaf modules (MetadataIndex provenance migration, `IngestConfig` Pydantic model, `IngestResult` frozen dataclass, `ALIAS_TABLE` static mapping, openpyxl optional dependency, and empty test infrastructure). Layer 1 implements core file parsing, column name resolution with vendor alias support, and timestamp parsing with full timezone handling. Layer 2 adds OHLCV data validation with the canonical ordering (coerce → dedup → validate → sort) and overlap policy enforcement with atomic backup-restore for overwrites. Layer 3 composes all pieces into the `DataIngester.ingest()` orchestration method with metadata provenance tracking, normalization delegation, and orphan cleanup on failure. Layer 4 wires the `research.py ingest` CLI subcommand and package `__init__.py` exports. Layer 5 adds the six Hypothesis property tests from the design document — one property test per correctness property.

## Tasks

- [x] 1. Layer 0 — Leaf modules (zero internal dependencies)
  - [x] 1.1 Extend MetadataIndex with provenance column migration
    - Add three `ALTER TABLE ADD COLUMN` DDL constants for the `download_state` table: `source TEXT DEFAULT 'ibkr'`, `import_source_label TEXT`, `import_filename TEXT`
    - Add migration logic in `_initialise_schema()` using the existing `PRAGMA table_info(download_state)` column-existence check pattern (same approach as `_DDL_MIGRATE_FIRST_DOWNLOADED`)
    - Each column migrated independently — if one exists and another does not, only the missing one is added
    - Existing rows retain defaults: `source='ibkr'`, other two columns `NULL`
    - _Requirements: Req 6.2, 6.6_
    - **Files Modified**: `src/data/historical/metadata.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/data/historical/metadata.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add `upsert_import_metadata()` method to MetadataIndex
    - Add `_SQL_UPSERT_IMPORT_METADATA` SQL constant with `INSERT INTO download_state ... ON CONFLICT ... DO UPDATE SET` covering all 10 columns (symbol, sec_type, exchange, currency, bar_size, first_downloaded_ts, last_downloaded_ts, updated_at, source, import_source_label, import_filename)
    - Implement `upsert_import_metadata()` method accepting 10 parameters matching the SQL — handles both INSERT (new key) and UPDATE (existing key) atomically
    - Uses existing `_to_iso()` helper for timestamp serialisation and `self._conn` for direct connection access (matching the existing MetadataIndex pattern)
    - This method is additive — existing `update_last_downloaded()` and `update_download_range()` remain untouched
    - _Requirements: Req 6.1, 6.3, 6.7_
    - **Files Modified**: `src/data/historical/metadata.py`
    - **Dependencies**: Task 1.1 must be complete (migration columns must exist)
    - **Testing Criteria**: `ruff check src/data/historical/metadata.py`
    - **Estimated Complexity**: Medium

  - [x] 1.3 Create `src/data/historical/ingest.py` scaffold with data models and ALIAS_TABLE
    - Create the module with `from __future__ import annotations`, module docstring (stating no imports from `src/live/`, `src/backtest/`, `src/dashboard/`), stdlib imports, and `TYPE_CHECKING`-guarded imports for `ParquetStore`, `MetadataIndex`, `DataNormalizer`, `NormalizationResult`
    - Define `logger = logging.getLogger(__name__)` and `_DOMAIN` extra dict for `[SYSTEM.DATA]` domain tag
    - Implement `IngestConfig(BaseModel)` with `model_config = {"strict": True}`, all fields from the design (file_path, symbol, bar_size, sec_type, exchange, currency, timezone, delimiter, source_label, overlap_policy as `Literal["reject", "merge", "overwrite"]`, skip_normalize, six column override fields), and four `@field_validator` methods: symbol safety via `_UNSAFE_PATTERN` from `src/data/historical/models.py`, bar_size against `VALID_BAR_SIZES` from `src/core/const.py`, delimiter single-char-or-auto, sec_type against allowed set
    - Implement `IngestResult` as a frozen dataclass with fields: `success`, `rows_imported`, `rows_rejected`, `parquet_path`, `normalization_result`, `warnings`, `error_message`
    - Implement `ALIAS_TABLE` static dict with all vendor column name mappings from the design: timestamp aliases (date, datetime, time, timestamp), open aliases (open, o, open_price), high aliases, low aliases, close aliases (non-adjusted), adjusted close aliases mapping to `"adj_close"` sentinel, volume aliases — all lowercase keys for case-insensitive lookup
    - Populate `__all__` with `"ALIAS_TABLE"`, `"DataIngester"`, `"IngestConfig"`, `"IngestResult"` (alphabetical)
    - Empty `DataIngester` class stub with docstring (constructor and method bodies added in later layers)
    - _Requirements: Req 1, 2.1, 9.1, 9.2, 10.1, 10.3, 10.5, NFR-4, NFR-5_
    - **Files Modified**: `src/data/historical/ingest.py`
    - **Dependencies**: None (imports from existing `src/core/const.py` and `src/data/historical/models.py`)
    - **Testing Criteria**: `ruff check src/data/historical/ingest.py`
    - **Estimated Complexity**: Medium

  - [x] 1.4 Add `openpyxl` optional dependency to `pyproject.toml`
    - Add `excel = ["openpyxl>=3.1.0,<4.0"]` entry under `[project.optional-dependencies]`
    - If the section already exists, add the `excel` key to it
    - Pin per `tech_constraints.md` §4 dependency management rules
    - _Requirements: NFR-6_
    - **Files Modified**: `pyproject.toml`
    - **Dependencies**: None
    - **Testing Criteria**: `ruff check pyproject.toml` and verify `excel` key present in optional-dependencies
    - **Estimated Complexity**: Low

  - [x] 1.5 Create empty test modules for ingest feature
    - Create `tests/unit/data/historical/test_ingest.py` with module docstring
    - Create `tests/unit/data/historical/test_ingest_properties.py` with module docstring
    - Ensure `__init__.py` files exist in any intermediate test directories if needed
    - _Requirements: NFR-7_
    - **Files Modified**: `tests/unit/data/historical/test_ingest.py`, `tests/unit/data/historical/test_ingest_properties.py`
    - **Dependencies**: None
    - **Testing Criteria**: `python -c "import tests.unit.data.historical.test_ingest; import tests.unit.data.historical.test_ingest_properties"`
    - **Estimated Complexity**: Low

  - [x]* 1.6 Write unit tests for MetadataIndex provenance extensions
    - Test that migration runs idempotently (calling `_initialise_schema()` twice does not raise)
    - Test that `upsert_import_metadata()` creates a new row when no row exists for the key
    - Test that `upsert_import_metadata()` updates an existing row when a row already exists for the key (verify all three provenance columns are updated)
    - Test that existing rows from prior IBKR downloads retain `source='ibkr'` and `NULL` for `import_source_label` and `import_filename` after migration
    - Test that `get_download_range()` returns correct timestamps after `upsert_import_metadata()` call
    - _Requirements: Req 6.1, 6.2, 6.5, 6.6_
    - **Files Modified**: `tests/unit/data/historical/test_ingest.py`
    - **Dependencies**: Tasks 1.1, 1.2, 1.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest.py -v -k "metadata"`
    - **Estimated Complexity**: Medium

  - [x]* 1.7 Write unit tests for IngestConfig validation and IngestResult construction
    - Test `IngestConfig` symbol validator rejects filesystem-unsafe characters
    - Test `IngestConfig` bar_size validator rejects values not in `VALID_BAR_SIZES`
    - Test `IngestConfig` delimiter validator accepts single character, `"auto"`, and `None`; rejects multi-character strings
    - Test `IngestConfig` sec_type validator rejects invalid types
    - Test `IngestConfig` with all defaults produces a valid model
    - Test `IngestConfig` overlap_policy `Literal` type rejects invalid values
    - Test `IngestResult` is frozen (attribute assignment raises)
    - Test `IngestResult` default field values (success default, empty warnings list)
    - Test `ALIAS_TABLE` contains entries for all six canonical fields AND exhaustively verify every alias listed in Req 2 AC1 is present (cross-check all vendor-specific variants: Date, Datetime, Time, Open, OPEN, o, open_price, High, HIGH, h, high_price, Low, LOW, l, low_price, Close, CLOSE, c, close_price, Adj Close, Adj_Close, adj_close, adjusted_close, Volume, VOLUME, vol, Vol, v)
    - _Requirements: Req 9.1, 9.2, 9.5, 9.6, 10.1_
    - **Files Modified**: `tests/unit/data/historical/test_ingest.py`
    - **Dependencies**: Tasks 1.3, 1.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest.py -v -k "config or result or alias"`
    - **Estimated Complexity**: Medium

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/data/historical/metadata.py src/data/historical/ingest.py` (zero violations), `python -c "import tests.unit.data.historical.test_ingest; import tests.unit.data.historical.test_ingest_properties"`, and `pytest tests/unit/data/historical/test_ingest.py -v` (all passing).

- [x] 3. Layer 1 — Core parsing and validation methods
  - [x] 3.1 Implement `_parse_file()` and `_detect_delimiter()` on DataIngester
    - Implement `_parse_file(config: IngestConfig) -> pd.DataFrame` dispatching by file extension (case-insensitive): `.csv`/`.tsv` → `pd.read_csv()` with appropriate delimiter, `.xlsx` → `pd.read_excel()` with lazy `openpyxl` import and clear error message if missing
    - For text files: encoding fallback chain `utf-8-sig` → `latin-1`, with validation error if both fail including file path and encoding name (Req 1.6)
    - For Excel: use first sheet only, log multi-sheet INFO with sheet name (EC-05), reject delimiter flag including `"auto"` with validation error (Req 1.3)
    - Reject unsupported extensions with error listing the three supported formats (Req 1.8)
    - Reject empty files and headers-only files with "Input file contains no data rows" (Req 1.5)
    - Drop extra columns beyond the six resolved fields, log dropped column names at DEBUG with `[SYSTEM.DATA]` (Req 1.7)
    - Wrap `pd.errors.ParserError` for ragged CSV rows with line number context (EC-04)
    - Wrap `openpyxl` errors for invalid Excel files with original error detail (EC-09)
    - Implement `_detect_delimiter(file_path: Path) -> str` for auto-detection: read first 10 non-empty lines, test comma/tab/semicolon/pipe candidates, require identical column count ≥ 2 across all lines, prefer in fixed priority order, reject if no candidate works with error listing the four candidates (Req 1.4)
    - _Requirements: Req 1.1–1.8, NFR-3, NFR-4, NFR-5_
    - **Files Modified**: `src/data/historical/ingest.py`
    - **Dependencies**: Task 1.3 must be complete (scaffold exists), Task 1.4 must be complete (openpyxl configured)
    - **Testing Criteria**: `ruff check src/data/historical/ingest.py`
    - **Estimated Complexity**: High

  - [x]* 3.2 Write unit tests for file parsing and delimiter detection
    - Test CSV parsing with comma delimiter (happy path)
    - Test TSV parsing with tab delimiter (happy path)
    - Test Excel parsing with `.xlsx` extension (requires openpyxl installed)
    - Test encoding fallback: UTF-8-sig BOM file (EC-06), Latin-1 file (EC-07)
    - Test encoding rejection when both UTF-8 and Latin-1 fail
    - Test auto-delimiter detection with comma, tab, semicolon, pipe files
    - Test auto-delimiter priority order when multiple candidates have equal consistency
    - Test auto-delimiter rejection when no candidate produces consistent column count
    - Test delimiter-with-Excel rejection including `"auto"` value (Req 1.3)
    - Test empty file rejection (EC-01), headers-only rejection (EC-02)
    - Test unsupported extension rejection (Req 1.8)
    - Test trailing commas handling (EC-03)
    - Test ragged row error wrapping (EC-04)
    - Test multi-sheet Excel logs first sheet name (EC-05)
    - Test invalid Excel file (CSV content with .xlsx extension) wraps openpyxl error with original detail (EC-09)
    - Test file path with spaces (EC-08)
    - _Requirements: Req 1.1–1.8_
    - **Files Modified**: `tests/unit/data/historical/test_ingest.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest.py -v -k "parse_file or delimiter"`
    - **Estimated Complexity**: High

  - [x] 3.3 Implement `_resolve_columns()` on DataIngester
    - Implement `_resolve_columns(df: pd.DataFrame, config: IngestConfig) -> pd.DataFrame` returning a DataFrame with canonical column names
    - Strip leading/trailing whitespace from all input headers
    - Apply ASCII case-insensitive matching against `ALIAS_TABLE` (lowercase the header, look up in table)
    - Adjusted-close preference (Req 2 AC2): when both a non-adjusted close alias and an adjusted close alias are present, map adjusted close to canonical `close`, discard the non-adjusted close column, log preference at INFO with `[SYSTEM.DATA]`
    - CLI override application (Req 2 AC3): use override values directly, skip alias table lookup for overridden fields, validate override column exists in file headers with error listing available columns if not found, treat other columns that would have mapped to the same canonical name as extra columns (not ambiguity triggers)
    - Reject with validation error listing all unresolved fields and available file headers if any of the six required fields cannot be resolved (Req 2 AC4)
    - Reject with validation error identifying conflicting columns and the canonical name they collide on if two or more input columns resolve to the same canonical name after preference and override processing (Req 2 AC5)
    - _Requirements: Req 2.1–2.6, Req 11.1_
    - **Files Modified**: `src/data/historical/ingest.py`
    - **Dependencies**: Task 1.3 must be complete (ALIAS_TABLE defined)
    - **Testing Criteria**: `ruff check src/data/historical/ingest.py`
    - **Estimated Complexity**: High

  - [x]* 3.4 Write unit tests for column resolution
    - Test standard column names (open, high, low, close, volume, date) resolve correctly
    - Test vendor-specific aliases (Yahoo Finance `Adj Close`, TradingView `Vol`, Alpha Vantage `timestamp`)
    - Test case-insensitive matching (OPEN, Open, open all resolve to `open`)
    - Test whitespace stripping on headers
    - Test adjusted-close preference: file with both `Close` and `Adj Close` columns uses adjusted
    - Test CLI column overrides bypass alias table
    - Test CLI override column not found in file headers → error with available columns
    - Test overrides suppress ambiguity for the overridden canonical name
    - Test unresolved fields error message includes all missing fields and available headers
    - Test ambiguous mapping detection (two columns → same canonical name)
    - Test column ordering independence (deterministic mapping regardless of column order)
    - _Requirements: Req 2.1–2.6_
    - **Files Modified**: `tests/unit/data/historical/test_ingest.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest.py -v -k "resolve_column"`
    - **Estimated Complexity**: High

  - [x] 3.5 Implement `_parse_timestamps()` on DataIngester
    - Implement `_parse_timestamps(df: pd.DataFrame, config: IngestConfig) -> pd.DatetimeIndex` returning a UTC-aware `DatetimeIndex`
    - Support format detection: ISO 8601 with/without timezone offset, `YYYY-MM-DD HH:MM:SS`, `YYYYMMDD`, `MM/DD/YYYY` (US month-first ordering for ambiguous dates where day and month are both ≤ 12), numeric Unix epoch seconds (integer or float)
    - For timezone-aware inputs (explicit offsets): parse each row's offset individually, convert to UTC (Req 3.2)
    - For timezone-naive inputs with `--timezone` flag: localize via `zoneinfo.ZoneInfo`, convert to UTC (Req 3.3)
    - DST fall-back ambiguity detection: reject file with error identifying the ambiguous row index and the DST transition (Req 3.3)
    - Reject timezone-naive timestamps without `--timezone` flag with specific error message (Req 3.4)
    - Reject invalid IANA timezone identifier not resolvable by `zoneinfo.ZoneInfo` (Req 3.5)
    - Reject mixed timezone-aware and timezone-naive timestamps in the same file (Req 3.9)
    - Ignore `--timezone` flag when all timestamps have explicit offsets, log WARNING with `[SYSTEM.DATA]` (Req 3.10)
    - Reject file with unparseable timestamps: report total count and sample of up to 10 failures with row index and unparseable value (Req 3.8)
    - Truncate all parsed timestamps to whole-second precision (Req 3.1)
    - Output as `pd.DatetimeIndex` with `tz=UTC` (Req 3.6)
    - _Requirements: Req 3.1–3.10, NFR-4_
    - **Files Modified**: `src/data/historical/ingest.py`
    - **Dependencies**: Task 1.3 must be complete
    - **Testing Criteria**: `ruff check src/data/historical/ingest.py`
    - **Estimated Complexity**: High

  - [x]* 3.6 Write unit tests for timestamp parsing and timezone handling
    - Test ISO 8601 with timezone offset converts to UTC (Req 3.2)
    - Test ISO 8601 without timezone offset + `--timezone` flag localizes then converts (Req 3.3)
    - Test `YYYY-MM-DD HH:MM:SS` format parses correctly
    - Test `YYYYMMDD` date-only format → midnight in specified timezone (EC-23)
    - Test `MM/DD/YYYY` format with US month-first ordering for ambiguous dates
    - Test Unix epoch seconds (integer and float) (EC-22)
    - Test mixed timezone offsets within the same file all convert to UTC (EC-20)
    - Test naive timestamps without `--timezone` flag → rejection (EC-21)
    - Test DST fall-back ambiguity rejection with row index and transition info (EC-24)
    - Test invalid IANA timezone rejection (Req 3.5)
    - Test mixed tz-aware and tz-naive rejection (Req 3.9)
    - Test `--timezone` flag ignored when offsets present with WARNING (Req 3.10)
    - Test unparseable timestamp rejection with sample of up to 10 (Req 3.8)
    - Test sub-second precision truncation (EC-17)
    - Test all outputs are UTC-aware `DatetimeIndex` (Req 3.6)
    - _Requirements: Req 3.1–3.10_
    - **Files Modified**: `tests/unit/data/historical/test_ingest.py`
    - **Dependencies**: Task 3.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest.py -v -k "timestamp or timezone"`
    - **Estimated Complexity**: High

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/data/historical/ingest.py` (zero violations) and `pytest tests/unit/data/historical/test_ingest.py -v -k "parse_file or delimiter or resolve_column or timestamp or timezone"` (all passing).

- [x] 5. Layer 2 — Data validation and overlap policy
  - [x] 5.1 Implement `_validate_ohlcv()` on DataIngester
    - Implement `_validate_ohlcv(df: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]` returning (valid DataFrame, warning list)
    - Apply validation in the canonical order per Req 4 AC9: (1) column-level coercion to float64 via `pd.to_numeric(errors="coerce")`, (2) duplicate timestamp deduplication keeping last occurrence, (3) row-level validation on deduplicated rows only, (4) ascending timestamp sort
    - Column-level coercion: if any OHLCV column is 100% NaN after coercion, reject the file with error identifying the column and its first three raw sample values (Req 4 AC1)
    - Duplicate timestamp deduplication: keep last occurrence matching `ParquetStore._merge()` semantics, log count at WARNING with `[SYSTEM.DATA]` (Req 4 AC5)
    - Row-level OHLC validation: reject rows where open/high/low/close contain NaN, Inf, -Inf, or non-positive values (value must be > 0.0) (Req 4 AC2)
    - Row-level volume validation: reject rows where volume contains NaN, Inf, -Inf, or strictly negative values; zero volume is permitted (Req 4 AC3)
    - OHLC relationship validation: reject rows where `high < max(open, close)` or `low > min(open, close)` (Req 4 AC4)
    - Log each rejected row at WARNING with source file row index (0-based), column name, offending value, and `[SYSTEM.DATA]` domain tag
    - Collect warnings: up to 10 sample violations (row index, column, value, reason) plus aggregate count of rejected rows and surviving valid rows (Req 4 AC8, Req 11.2)
    - Sort valid rows by timestamp ascending (Req 4 AC6)
    - If all rows rejected (zero valid): return empty DataFrame and full warning list — caller handles `success=False` (Req 4 AC8, Req 10 AC6)
    - _Requirements: Req 4.1–4.9, Req 11.2, Req 11.4_
    - **Files Modified**: `src/data/historical/ingest.py`
    - **Dependencies**: Tasks 3.1, 3.3, 3.5 must be complete (DataFrame will have canonical columns and UTC timestamps when called from `ingest()`)
    - **Testing Criteria**: `ruff check src/data/historical/ingest.py`
    - **Estimated Complexity**: High

  - [x]* 5.2 Write unit tests for OHLCV validation
    - Test float64 coercion of string numeric values
    - Test 100% NaN column rejection with first three sample values in error (Req 4 AC1)
    - Test duplicate timestamp deduplication keeps last occurrence (EC-10)
    - Test unsorted timestamps are sorted ascending (EC-11)
    - Test NaN in single OHLC cell → row rejected, remaining rows imported (EC-12)
    - Test all-NaN volume column → all rows rejected (EC-13)
    - Test negative price rejection (EC-14)
    - Test zero volume acceptance for all rows (EC-15)
    - Test `high < low` single-row rejection with OHLC relationship violation (EC-16)
    - Test Inf and -Inf rejection in OHLC and volume columns
    - Test non-positive price rejection (price = 0.0)
    - Test validation ordering: dedup runs before row-level validation so only surviving duplicate is checked
    - Test warning list contains up to 10 sample violations
    - Test all-rows-rejected returns empty DataFrame with `success=False` path
    - _Requirements: Req 4.1–4.9_
    - **Files Modified**: `tests/unit/data/historical/test_ingest.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest.py -v -k "validate_ohlcv or validation"`
    - **Estimated Complexity**: High

  - [x] 5.3 Implement `_apply_overlap_policy()` and `_overwrite_with_backup()` on DataIngester
    - Implement `_apply_overlap_policy(config: IngestConfig, incoming_df: pd.DataFrame) -> pd.DataFrame | None` that checks the overlap policy and returns the DataFrame to write (or `None` to signal rejection with error set)
    - Reject policy (default): if `ParquetStore.exists()` returns `True`, signal rejection with error including both existing and imported time ranges as ISO 8601 UTC timestamps (Req 7 AC1, Req 11 AC3)
    - Merge policy: read existing data via `ParquetStore.read()`, compute intersection of existing and incoming timestamp index sets, reject if intersection is non-empty with error identifying the overlapping range, otherwise write combined data via `ParquetStore.write()` (Req 7 AC2)
    - Overwrite policy: delegate to `_overwrite_with_backup()` for atomic replacement (Req 7 AC3)
    - Mutual exclusion of merge and overwrite enforced by `IngestConfig.overlap_policy` being a `Literal` type — no runtime check needed (Req 7 AC4)
    - Implement `_overwrite_with_backup(df, symbol, sec_type, bar_size) -> Path` using backup-restore atomicity: rename existing Parquet file to `.bak` suffix, write new file via `ParquetStore.write()`, delete `.bak` on success; if write fails, restore `.bak` to original name to preserve the original file (Req 7 AC3)
    - _Requirements: Req 7.1–7.5, Req 11.3_
    - **Files Modified**: `src/data/historical/ingest.py`
    - **Dependencies**: Task 1.3 must be complete (IngestConfig with overlap_policy defined)
    - **Testing Criteria**: `ruff check src/data/historical/ingest.py`
    - **Estimated Complexity**: High

  - [x]* 5.4 Write unit tests for overlap policies
    - Test reject policy: existing data present → error with both time ranges as ISO 8601 UTC (EC-25)
    - Test reject policy: no existing data → proceeds without error (first import)
    - Test merge policy: disjoint timestamps strictly before existing range → merge succeeds (EC-27)
    - Test merge policy: disjoint timestamps strictly after existing range → merge succeeds
    - Test merge policy: overlapping timestamps → rejection with overlapping range info (EC-26)
    - Test overwrite policy: replaces existing data entirely, provenance updated (EC-28)
    - Test overwrite policy: no existing data → writes normally (equivalent to first import)
    - Test overwrite atomicity: if write fails, original file is restored from `.bak`
    - Test overwrite with existing IBKR-sourced data → provenance updated to `user_import` (EC-25 with overwrite)
    - _Requirements: Req 7.1–7.5_
    - **Files Modified**: `tests/unit/data/historical/test_ingest.py`
    - **Dependencies**: Task 5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest.py -v -k "overlap"`
    - **Estimated Complexity**: Medium

- [x] 6. Verify Layer 2
  - Ensure all checks pass: `ruff check src/data/historical/ingest.py` (zero violations) and `pytest tests/unit/data/historical/test_ingest.py -v -k "validate_ohlcv or validation or overlap"` (all passing).

- [x] 7. Layer 3 — DataIngester orchestration
  - [x] 7.1 Implement `DataIngester.__init__()` and `ingest()` orchestration method
    - Implement `DataIngester.__init__(store, metadata, normalizer=None)` accepting `ParquetStore`, `MetadataIndex`, and optional `DataNormalizer` via constructor injection; log WARNING with `[SYSTEM.DATA]` if normalizer is `None` and record in warnings (Req 10 AC2)
    - Implement `ingest(config: IngestConfig) -> IngestResult` orchestrating the full data flow: (1) validate file existence and extension, (2) call `_parse_file()`, (3) call `_resolve_columns()`, (4) call `_parse_timestamps()` and set as UTC DatetimeIndex, (5) call `_validate_ohlcv()` with the canonical coerce→dedup→validate→sort ordering, (6) if zero valid rows remain return `IngestResult(success=False, rows_imported=0, parquet_path=None)` with no Parquet write and no metadata entry (Req 10 AC6), (7) call `_apply_overlap_policy()` and handle rejection, (8) write via `ParquetStore.write()`, (9) delegate to `_update_metadata()` and normalization (Task 7.2), (10) construct and return `IngestResult`
    - Catch all validation errors internally and return via `IngestResult(success=False, error_message=...)` — only `OSError` and `sqlite3.DatabaseError` subclasses may propagate (Req 10 AC4)
    - Include resolved absolute path of input file in all file-level error messages (Req 11 AC6)
    - _Requirements: Req 5.1–5.4, Req 10.1–10.6, Req 11.1–11.6, NFR-2, NFR-3_
    - **Files Modified**: `src/data/historical/ingest.py`
    - **Dependencies**: Tasks 5.1, 5.3 must be complete (all private methods exist)
    - **Testing Criteria**: `ruff check src/data/historical/ingest.py`
    - **Estimated Complexity**: High

  - [x] 7.2 Implement `_update_metadata()` and normalization delegation with orphan cleanup
    - Implement `_update_metadata(config: IngestConfig, df: pd.DataFrame) -> None` calling `MetadataIndex.upsert_import_metadata()` with `source="user_import"`, `import_filename` as the original file's basename (filename + extension, excluding parent directory), and `import_source_label` from config (or `None`)
    - For merge policy: pre-compute min/max of (existing range, imported range) for `first_downloaded_ts` and `last_downloaded_ts` before calling upsert (Req 6 AC1 merge semantics)
    - For overwrite policy: pass imported data's index extremes directly, update `source` to `"user_import"` even if previous row had `source='ibkr'` (Req 6 AC7)
    - Orphan cleanup: if `upsert_import_metadata()` raises, delete the newly written Parquet file; if cleanup also fails, log at CRITICAL with `[SYSTEM.DATA]` identifying both failures and the orphaned path (Req 11 AC5)
    - Post-import normalization: if `skip_normalize` is `False` and normalizer is not `None`, invoke `DataNormalizer.normalize()` on the full stored dataset for the contract; if `get_trading_schedule()` returns `None`, skip normalization with WARNING and set `normalization_result` to `None` (Req 8 AC2); if normalization raises, keep the Parquet file intact, log at WARNING, report in `IngestResult` with `success=True` but `normalization_result=None` (Req 8 AC5)
    - If `skip_normalize` is `True`, log at INFO with `[SYSTEM.DATA]` (Req 8 AC3)
    - When normalization completes successfully, populate `gaps_detected` and `placeholders_inserted` counts from `NormalizationResult` into `IngestResult` (Req 8 AC4)
    - _Requirements: Req 6.1–6.7, Req 8.1–8.5, Req 11.5_
    - **Files Modified**: `src/data/historical/ingest.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/data/historical/ingest.py`
    - **Estimated Complexity**: High

  - [x]* 7.3 Write unit tests for DataIngester end-to-end flow
    - Test successful import of a valid CSV file: verify `IngestResult` fields (success, rows_imported, parquet_path non-None), readback via `ParquetStore.read()` matches expected data, metadata entry created
    - Test successful import with partial row rejection: verify `rows_rejected > 0`, `rows_imported > 0`, warnings populated
    - Test all-rows-rejected import: verify `success=False`, `rows_imported=0`, `parquet_path=None`, no Parquet file written, no metadata entry created (Req 10 AC6)
    - Test import with `DataNormalizer` set to `None`: verify `normalization_result` is `None` and warning recorded
    - Test import with `skip_normalize=True`: verify normalization skipped and INFO logged
    - Test normalization failure after successful Parquet write: verify `success=True`, Parquet file intact, `normalization_result=None` (EC-31)
    - Test normalization skipped when no trading schedule available (Req 8 AC2)
    - Test orphan cleanup: mock metadata UPSERT failure → verify Parquet file deleted (EC-30)
    - Test orphan cleanup failure: mock both metadata UPSERT and Parquet delete failure → verify CRITICAL log (Req 11 AC5)
    - Test that only `OSError` and `sqlite3.DatabaseError` propagate; all validation failures return via `IngestResult`
    - Test `import_filename` stores basename only (no directory components)
    - Test merge policy pre-computes min/max of existing and imported ranges (Req 6 AC1)
    - Test overwrite updates source from `ibkr` to `user_import` (Req 6 AC7)
    - _Requirements: Req 5.1–5.4, Req 6.1–6.7, Req 8.1–8.5, Req 10.1–10.6, Req 11.5_
    - **Files Modified**: `tests/unit/data/historical/test_ingest.py`
    - **Dependencies**: Tasks 7.1, 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest.py -v -k "ingest_end_to_end or orchestration"`
    - **Estimated Complexity**: High

- [x] 8. Verify Layer 3
  - Ensure all checks pass: `ruff check src/data/historical/ingest.py` (zero violations) and `pytest tests/unit/data/historical/test_ingest.py -v` (all tests passing).

- [x] 9. Layer 4 — CLI and integration wiring
  - [x] 9.1 Add `_cmd_ingest()` handler and parser registration to `commands.py`
    - Add `ingest` subparser to `_build_parser()` with all arguments from the design: `--file` (required), `--symbol` (required, 1-10 chars), `--bar-size` (required), `--sec-type` (default STK), `--exchange` (default SMART), `--currency` (default USD), `--timezone`, `--delimiter` (single char or `"auto"`), `--source-label` (max 128 chars), six column override flags (`--timestamp-col`, `--open-col`, `--high-col`, `--low-col`, `--close-col`, `--volume-col`), `--merge` and `--overwrite` as `store_true` flags, `--skip-normalize`
    - Implement `_cmd_ingest(args: argparse.Namespace, config: SystemConfig) -> int`
    - File path validation FIRST (Req 9 AC7): resolve path via `pathlib.Path`, check exists/is_file/readable BEFORE constructing `IngestConfig`; if invalid, log ERROR and return exit code 1 immediately
    - Map `--merge`/`--overwrite` boolean flags to `overlap_policy` literal: both True → validation error, `--merge` → `"merge"`, `--overwrite` → `"overwrite"`, neither → `"reject"` (Req 7 AC4)
    - Build `IngestConfig` from argparse Namespace; validation errors caught and reported (Req 9 AC5)
    - Construct `DataIngester` with `ParquetStore(Path(config.storage.historical_data_path).resolve())`, `MetadataIndex`, and optionally `DataNormalizer` from config
    - Call `ingest()`, log structured summary at INFO with `[SYSTEM.DATA]`: symbol, bar size, rows imported, rows rejected, Parquet path, normalization status, elapsed time with 1 decimal (Req 9 AC3)
    - On failure, log at ERROR with `[SYSTEM.DATA]` and return exit code 1 (Req 9 AC4)
    - Add `_cmd_ingest` to the command dispatch mechanism in the module
    - Add `_cmd_ingest` to the backward-compatible re-export list in `research.py` (matching the existing pattern for all other `_cmd_*` functions per spec_phase_issues #28)
    - _Requirements: Req 9.1–9.7, Req 7 AC4_
    - **Files Modified**: `src/cli/research/commands.py`, `research.py`
    - **Dependencies**: Task 7.2 must be complete (DataIngester fully functional)
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: Medium

  - [x] 9.2 Update `src/data/historical/__init__.py` with new exports
    - Add direct import of `DataIngester`, `IngestConfig`, `IngestResult` from `src.data.historical.ingest`
    - Add all three names to the `__all__` list in alphabetical position
    - No lazy import needed — `ingest.py` has no ibapi dependency
    - _Requirements: Req 10 AC5_
    - **Files Modified**: `src/data/historical/__init__.py`
    - **Dependencies**: Task 1.3 must be complete (module exists with classes defined)
    - **Testing Criteria**: `python -c "from src.data.historical import DataIngester, IngestConfig, IngestResult"` and `ruff check src/data/historical/__init__.py`
    - **Estimated Complexity**: Low

  - [x]* 9.3 Write unit tests for CLI handler
    - Test successful ingest via CLI arguments produces exit code 0 and structured INFO log
    - Test file-not-found produces exit code 1 with resolved path in error (Req 9 AC7)
    - Test not-a-file (directory path) produces exit code 1 (Req 9 AC7)
    - Test `--merge` and `--overwrite` both provided → mutual exclusion error (Req 7 AC4)
    - Test `--symbol` validation against `IngestConfig` constraints (Req 9 AC6)
    - Test `--bar-size` validation against `VALID_BAR_SIZES` (Req 9 AC6)
    - Test file path validation runs BEFORE IngestConfig Pydantic validation (Req 9 AC7)
    - Test failure logging at ERROR with `[SYSTEM.DATA]` and exit code 1 (Req 9 AC4)
    - _Requirements: Req 9.1–9.7_
    - **Files Modified**: `tests/unit/data/historical/test_ingest.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest.py -v -k "cmd_ingest or cli"`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 4
  - Ensure all checks pass: `ruff check src/data/historical/ingest.py src/data/historical/__init__.py src/cli/research/commands.py` (zero violations), `python -c "from src.data.historical import DataIngester, IngestConfig, IngestResult"`, and `pytest tests/unit/data/historical/test_ingest.py -v` (all passing).

- [x] 11. Layer 5 — Property tests and final verification
  - [x]* 11.1 Write property test for alias resolution determinism (Property 1)
    - **Property 1: Alias Resolution Determinism** — for any valid permutation of known alias names for the six required fields, the alias resolution logic produces identical canonical column mappings regardless of column ordering in the input file
    - Tag test exactly: `# Feature: user-sourced-data-import, Property 1: Alias Resolution Determinism`
    - Hypothesis strategy: generate random permutations of column names drawn from ALIAS_TABLE entries for all six canonical fields, construct DataFrames with those columns in randomized order, assert that `_resolve_columns()` produces the same canonical mapping every time
    - `@settings(max_examples=100)`
    - **Validates: Requirements 2.6**
    - _Requirements: Req 2.6_
    - **Files Modified**: `tests/unit/data/historical/test_ingest_properties.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest_properties.py -v -k "property_1_"`
    - **Estimated Complexity**: Medium

  - [x]* 11.2 Write property test for UTC normalization invariance (Property 2)
    - **Property 2: UTC Normalization Invariance** — for any valid timezone-aware input timestamps (with explicit UTC offsets or localized via `--timezone`), every stored timestamp is in UTC regardless of the input timezone
    - Tag test exactly: `# Feature: user-sourced-data-import, Property 2: UTC Normalization Invariance`
    - Hypothesis strategy: generate random OHLCV DataFrames with timestamps in randomly selected IANA timezones, run through `_parse_timestamps()`, assert all output timestamps have `tzinfo=UTC`
    - `@settings(max_examples=100)`
    - **Validates: Requirements 3.7**
    - _Requirements: Req 3.7_
    - **Files Modified**: `tests/unit/data/historical/test_ingest_properties.py`
    - **Dependencies**: Task 3.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest_properties.py -v -k "property_2_"`
    - **Estimated Complexity**: Medium

  - [x]* 11.3 Write property test for schema invariance (Property 3)
    - **Property 3: Schema Invariance** — for any valid input file accepted by the DataIngester, the output DataFrame contains exactly the five canonical columns (open, high, low, close, volume) with float64 dtype and a UTC-aware DatetimeIndex, and passes `ParquetStore._validate_schema()` without error
    - Tag test exactly: `# Feature: user-sourced-data-import, Property 3: Schema Invariance`
    - Hypothesis strategy: generate random valid OHLCV DataFrames with various column name aliases and valid numeric values, run full `DataIngester.ingest()`, read back via `ParquetStore.read()`, assert `ParquetStore._validate_schema()` passes
    - `@settings(max_examples=100)`
    - **Validates: Requirements 4.7**
    - _Requirements: Req 4.7_
    - **Files Modified**: `tests/unit/data/historical/test_ingest_properties.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest_properties.py -v -k "property_3_"`
    - **Estimated Complexity**: High

  - [x]* 11.4 Write property test for round-trip fidelity (Property 4)
    - **Property 4: Round-Trip Fidelity (No Silent Data Loss)** — for any successfully imported dataset, `ParquetStore.read()` after import returns a DataFrame where the row count equals the input row count minus rows removed by deduplication and validation rejection
    - Tag test exactly: `# Feature: user-sourced-data-import, Property 4: Round-Trip Fidelity`
    - Hypothesis strategy: generate random OHLCV DataFrames with a mix of valid and invalid rows (NaN, negative, OHLC violations), count expected rejections and duplicates, run `DataIngester.ingest()`, verify `rows_imported == len(input) - expected_rejections - expected_dedup`
    - `@settings(max_examples=100)`
    - **Validates: Requirements 5.3**
    - _Requirements: Req 5.3_
    - **Files Modified**: `tests/unit/data/historical/test_ingest_properties.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest_properties.py -v -k "property_4_"`
    - **Estimated Complexity**: High

  - [x]* 11.5 Write property test for idempotent overwrite (Property 5)
    - **Property 5: Idempotent Overwrite** — for any successfully imported dataset, importing the same file twice with the overwrite overlap policy produces Parquet files with identical row count, identical OHLCV values, and identical UTC timestamps at every row position
    - Tag test exactly: `# Feature: user-sourced-data-import, Property 5: Idempotent Overwrite`
    - Hypothesis strategy: generate random valid OHLCV DataFrames, write to temp CSV, import with `overlap_policy="overwrite"` twice, read back both results via `ParquetStore.read()`, assert DataFrames are identical
    - `@settings(max_examples=100)`
    - **Validates: Requirements 5.4**
    - _Requirements: Req 5.4_
    - **Files Modified**: `tests/unit/data/historical/test_ingest_properties.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest_properties.py -v -k "property_5_"`
    - **Estimated Complexity**: Medium

  - [x]* 11.6 Write property test for metadata-Parquet consistency (Property 6)
    - **Property 6: Metadata-Parquet Consistency** — for any successful import, `MetadataIndex.get_download_range()` returns a `(first, last)` tuple where both values are non-None UTC-aware datetimes matching the Parquet file's index extremes, and `ParquetStore.exists()` returns `True`
    - Tag test exactly: `# Feature: user-sourced-data-import, Property 6: Metadata-Parquet Consistency`
    - Hypothesis strategy: generate random valid OHLCV DataFrames, import via `DataIngester.ingest()`, query metadata via `get_download_range()`, read Parquet via `ParquetStore.read()`, assert metadata timestamps match DataFrame index min/max and `ParquetStore.exists()` is `True`
    - `@settings(max_examples=100)`
    - **Validates: Requirements 6.5**
    - _Requirements: Req 6.5_
    - **Files Modified**: `tests/unit/data/historical/test_ingest_properties.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_ingest_properties.py -v -k "property_6_"`
    - **Estimated Complexity**: Medium

- [x] 12. Final verification gate
  - Run full lint and test suite: `ruff check src/data/historical/ingest.py src/data/historical/metadata.py src/data/historical/__init__.py src/cli/research/commands.py` (zero violations), `ruff format --check src/data/historical/ingest.py` (no formatting changes), and `pytest tests/unit/data/historical/test_ingest.py tests/unit/data/historical/test_ingest_properties.py -v --tb=short` (all passing). Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Verification gates between layers ensure incremental validation
- Property tests (Layer 5) validate the six universal correctness properties from the design document using Hypothesis — the project's existing PBT library
- Unit tests validate specific edge cases from the requirements document (EC-01 through EC-31)
- All implementation tasks modify `src/data/historical/ingest.py` sequentially (Layers 1-3); test tasks can run in parallel with the next layer's implementation since they write to a separate file
- The `openpyxl` dependency is optional — Excel support degrades gracefully with a clear install instruction when the package is missing
- `MetadataIndex` extensions (Tasks 1.1, 1.2) are purely additive — existing IBKR download code paths are untouched
- The DataIngester is offline and synchronous — no async, no janus, no thread safety concerns
- NFR-1 (1M rows in under 60 seconds) is not enforced by an automated benchmark test due to hardware variability. Implementers should manually verify with a 1M-row CSV on target hardware during Layer 3 verification. If the budget is exceeded, profile `_parse_file()` and `_validate_ohlcv()` for optimization opportunities.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.3", "1.4", "1.5"] },
    { "id": 1, "tasks": ["1.2", "1.7"] },
    { "id": 2, "tasks": ["1.6"] },
    { "id": 3, "tasks": ["3.1"] },
    { "id": 4, "tasks": ["3.2", "3.3"] },
    { "id": 5, "tasks": ["3.4", "3.5"] },
    { "id": 6, "tasks": ["3.6", "5.1"] },
    { "id": 7, "tasks": ["5.2", "5.3"] },
    { "id": 8, "tasks": ["5.4", "7.1"] },
    { "id": 9, "tasks": ["7.2"] },
    { "id": 10, "tasks": ["7.3", "9.1", "9.2"] },
    { "id": 11, "tasks": ["9.3", "11.1", "11.2", "11.3", "11.4", "11.5", "11.6"] }
  ]
}
```

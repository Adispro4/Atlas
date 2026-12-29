# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `data_pipeline.md` | PRIMARY | §5 canonical DataFrame schema (OHLCV float64, UTC DatetimeIndex, optional `synthetic` bool), §5 Parquet filename convention `{symbol}_{barsize}_{start}_{end}.parquet`, §9 configurable base bar interval, §10 bar completeness and placeholder generation, §4 gap detection and logging |
| `tech_constraints.md` | PRIMARY | §1 numeric precision (float64 for data layer), §3 import security denylist (no `eval`/`exec` on user input), §4 dependency management (`uv` with locked hashes, audit new deps), §7 cross-platform (`pathlib.Path` for all paths, no hardcoded OS strings), §8 Ruff and import-linter compliance |
| `architecture.md` | PRIMARY | §2 project layout (`src/data/historical/`), §3 `src/data/` module responsibilities, §4 cross-contamination prevention (data layer CANNOT import from gateway/execution/backtest/dashboard), §9 `__all__` exports |
| `contracts.md` | SECONDARY | §1 OOP principles (composition over inheritance, dependency injection, single responsibility), §5 Pydantic validation boundaries (strict=True for trust-boundary models) |
| `product_requirements.md` | SECONDARY | §2 config schema (`storage.historical_data_path`), §3 logging domain tags (`[SYSTEM.DATA]`), §4 requirement IDs (DI-01 through DI-08) |
| `execution_live.md` | NOT APPLICABLE | No live execution path involved in data import |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution |
|---|---|---|---|
| #5 | `synthetic` flag storage | Evaluated — **Resolved per Track C C-14** | Imported raw data will NOT have a `synthetic` column. `ParquetStore._validate_schema()` already accepts DataFrames without it (synthetic is in `_OPTIONAL_COLUMNS`). After post-import normalization, the `DataNormalizer` inserts placeholder bars with `synthetic=True`. No special handling needed in the ingest module. |
| #20 | Universe/Factor Strategy Support | Evaluated — **No conflict** | Universe strategies consume EOD data from `ParquetStore.read()`. Imported data stored via the same `ParquetStore.write()` API produces identical output. Universe strategies cannot distinguish imported data from IBKR-downloaded data. |
| #1–#4, #6–#19, #21–#30 | Remaining issues | Evaluated — **Not applicable** | Feature 9.8 is purely offline data import infrastructure. No live execution, gateway, strategy dispatch, capital allocation, kill switch, threading, or computation budget involvement. |

---

## Audit & Backlog Cross-Reference

### audit_notes.md

- **Track C C-14 (synthetic column in Parquet)**: Directly relevant. `ParquetStore._validate_schema()` now accepts the optional `synthetic` bool column. The ingest module writes raw OHLCV only (no synthetic column). Post-import normalization adds `synthetic=True` on placeholder bars. No conflict.
- **Track A A-012 (mypy)**: The open mypy T2 backlog item notes 371 errors project-wide. New module `ingest.py` SHOULD include complete type annotations from the start to avoid adding to the backlog.
- **Track B B-009 (SignalDict TypedDict)**: Not relevant — data layer, not strategy layer.

### review_backlog.md

- **No directly relevant open T2 items.** The data pipeline review items (download_service.py T2s) are all resolved. The open "mypy strict mode" T2 is the only tangentially relevant item — addressed by requiring full type annotations in the new module.
- **Feature 4.1 Environment Migration T2**: Notes the `uv` migration. The new `openpyxl` dependency must be added to `pyproject.toml` via the same mechanism.

---

## RealTest Investigation — Exemption

Per `spec_generation_framework.md` §9B, Phase 9B features require a pre-spec RealTest documentation investigation. This feature is **exempted** by user decision: data import is generic infrastructure (CSV/Excel → canonical Parquet), not a trading algorithm or simulation capability. The spec is governed by `data_pipeline.md` §5 schema contract and the existing `ParquetStore`/`MetadataIndex` APIs, not by RealTest's data format.

---

## Introduction

Feature 9.8 adds a user-sourced data import capability that ingests OHLCV market data from external files (CSV, TSV, Excel) into the project's canonical Parquet storage format. The output is byte-for-byte indistinguishable from IBKR-downloaded data when consumed by downstream modules (vectorbt screener, Zipline bundle ingest, portfolio simulator, correlation analyzer, strategies).

The feature creates `src/data/historical/ingest.py` containing a `DataIngester` class with a clean programmatic API. A CLI subcommand `research.py ingest` wraps this API. The module composes existing infrastructure: `ParquetStore` for atomic Parquet writes, `MetadataIndex` for download state tracking, and `DataNormalizer` for post-import gap detection and placeholder insertion.

Data source provenance is tracked via new columns on the `download_state` table (`source`, `import_source_label`, `import_filename`), enabling downstream queries that distinguish IBKR-sourced data from user imports.

This is a Phase 9B feature — additive only. No existing module's behavior is modified.

---

## Glossary

- **Data_Ingester**: The `DataIngester` class in `src/data/historical/ingest.py` responsible for parsing, validating, transforming, and storing user-sourced market data.
- **Ingest_Config**: A Pydantic model (`strict=True`) encapsulating all import parameters (file path, symbol, bar size, sec type, timezone, delimiter, column overrides, overlap policy, source label, normalization flag).
- **Canonical_Schema**: The five mandatory OHLCV float64 columns (`open`, `high`, `low`, `close`, `volume`) with a UTC-aware `DatetimeIndex`, as defined in `data_pipeline.md` §5.
- **Alias_Table**: A static mapping from common vendor-specific column names (e.g., Yahoo Finance `Adj Close`, Alpha Vantage `timestamp`, TradingView `Volume`) to canonical column names.
- **ParquetStore**: Existing atomic Parquet read/write store (`src/data/historical/parquet_store.py`).
- **MetadataIndex**: Existing SQLite-backed metadata tracker (`src/data/historical/metadata.py`), extended with provenance columns for this feature.
- **DataNormalizer**: Existing gap detection and placeholder insertion engine (`src/data/historical/normalizer.py`).
- **Overlap_Policy**: One of three behaviors when imported data's time range intersects existing Parquet data: `reject` (default), `merge`, or `overwrite`.
- **Source_Provenance**: Metadata tracking the origin of stored data — whether it came from IBKR download or user import, the original filename, and an optional source label.
- **Ingest_Result**: A frozen dataclass returned by `DataIngester.ingest()` summarizing the outcome (rows imported, path written, normalization result, warnings).

---

## Requirements

### Requirement 1: File Format Parsing

**User Story:** As a quantitative researcher, I want to import OHLCV data from CSV, TSV, and Excel files, so that I can backtest strategies on data sourced independently of IBKR.

#### Acceptance Criteria

1. WHEN a file path with a `.csv` or `.tsv` extension (matched case-insensitively) is provided, THE Data_Ingester SHALL parse the file as a delimited text file using the configured delimiter (default: comma for `.csv`, tab for `.tsv`).
2. WHEN a file path with a `.xlsx` extension (matched case-insensitively) is provided, THE Data_Ingester SHALL parse the first sheet of the Excel workbook using `openpyxl` as the engine and treat the first row as column headers.
3. WHERE the `--delimiter` CLI flag is provided with a single-character value AND the input file is a text-delimited format (`.csv` or `.tsv`), THE Data_Ingester SHALL use the specified delimiter instead of the file-extension default. IF the `--delimiter` flag (including `auto`) is provided AND the input file has a `.xlsx` extension, THEN THE Data_Ingester SHALL reject the request with a validation error stating that delimiter configuration is not applicable to Excel files.
4. WHERE the `--delimiter auto` flag is provided AND the input file is a text-delimited format (`.csv` or `.tsv`), THE Data_Ingester SHALL inspect the first 10 non-empty lines of the file (or all non-empty lines if fewer than 10 exist) and select the delimiter that produces an identical column count across all inspected lines, choosing from comma, tab, semicolon, and pipe. IF multiple candidate delimiters produce equal consistency, THE Data_Ingester SHALL prefer them in fixed priority order: comma, tab, semicolon, pipe. IF no candidate delimiter produces a column count of at least 2 consistently across all inspected lines, THEN THE Data_Ingester SHALL reject the file with a validation error stating that no reliable delimiter could be detected and listing the four candidates attempted.
5. IF the input file contains zero data rows (headers only or completely empty), THEN THE Data_Ingester SHALL reject the file with a validation error stating "Input file contains no data rows."
6. IF the input file cannot be decoded as UTF-8 (including BOM detection via `utf-8-sig`), THEN THE Data_Ingester SHALL fall back to `latin-1` encoding. IF `latin-1` also fails, THEN THE Data_Ingester SHALL reject the file with a validation error that includes the file path and the name of the encoding where decoding failed.
7. THE Data_Ingester SHALL silently drop any columns beyond the six required fields (timestamp + OHLCV) and log the names of dropped columns at DEBUG level with the `[SYSTEM.DATA]` domain tag.
8. IF the input file's extension (matched case-insensitively) is not one of `.csv`, `.tsv`, or `.xlsx`, THEN THE Data_Ingester SHALL reject the file with a validation error identifying the unsupported extension and listing the three supported formats.

### Requirement 2: Column Name Resolution

**User Story:** As a quantitative researcher, I want the import tool to automatically recognize column names from common data vendors, so that I do not need to manually rename columns before importing.

#### Acceptance Criteria

1. THE Data_Ingester SHALL strip leading/trailing whitespace from all input column headers, then apply ASCII case-insensitive matching against a static Alias_Table that maps the following vendor-specific column name variants to canonical names:
   - **timestamp**: `Date`, `Datetime`, `Time`, `time`, `timestamp`, `DATE`, `DATETIME`
   - **open**: `Open`, `OPEN`, `o`, `open_price`
   - **high**: `High`, `HIGH`, `h`, `high_price`
   - **low**: `Low`, `LOW`, `l`, `low_price`
   - **close**: `Close`, `CLOSE`, `c`, `close_price`, `Adj Close`, `Adj_Close`, `adj_close`, `adjusted_close`
   - **volume**: `Volume`, `VOLUME`, `vol`, `Vol`, `v`
2. WHEN both a non-adjusted close alias (`Close`, `CLOSE`, `c`, `close_price`) and an adjusted close alias (`Adj Close`, `Adj_Close`, `adj_close`, `adjusted_close`) are present in the input, THE Data_Ingester SHALL map the adjusted close alias to the canonical `close` column, discard the non-adjusted close column (excluding it from alias resolution entirely), and log this preference at INFO level with the `[SYSTEM.DATA]` domain tag. This preference runs before the ambiguity check (AC5).
3. WHERE explicit column override flags are provided (`--timestamp-col`, `--open-col`, `--high-col`, `--low-col`, `--close-col`, `--volume-col`), THE Data_Ingester SHALL use the override values and skip alias table lookup for those fields. IF the specified override column name does not exist in the file header, THEN THE Data_Ingester SHALL reject with a validation error stating that the override column was not found and listing the available columns. Overrides suppress ambiguity detection for the overridden field — other input columns that would have mapped to the same canonical name are treated as extra columns, not ambiguity triggers.
4. IF any of the six required fields (timestamp + OHLCV) cannot be resolved after alias table lookup and CLI overrides, THEN THE Data_Ingester SHALL reject the file with a validation error listing all unresolved fields and the available column names from the file header.
5. IF two or more input columns resolve to the same canonical name via the alias table after the adjusted-close preference (AC2) and override exclusion (AC3) have been applied, THEN THE Data_Ingester SHALL reject the file with a validation error identifying the conflicting columns and the canonical name they collide on.
6. FOR ALL valid permutations of known alias names for the six required fields, the Alias_Table SHALL produce deterministic canonical column mappings regardless of column ordering in the input file (property: alias resolution determinism).

### Requirement 3: Timestamp Parsing and Timezone Handling

**User Story:** As a quantitative researcher, I want the import tool to handle timestamps from different sources and timezones, so that all imported data is stored in UTC per the project's canonical schema.

#### Acceptance Criteria

1. THE Data_Ingester SHALL parse timestamp values in the following supported formats: ISO 8601 (with or without timezone offset), `YYYY-MM-DD HH:MM:SS`, `YYYYMMDD`, `MM/DD/YYYY`, and numeric Unix epoch seconds (integer or float values representing seconds since 1970-01-01 00:00:00 UTC). For date strings where day and month fields are both ≤ 12 (e.g., `01/02/2024`), THE Data_Ingester SHALL interpret the first numeric field as the month (US date ordering). All parsed timestamps SHALL be truncated to whole-second precision before further processing.
2. WHEN input timestamps contain explicit timezone offsets (e.g., `2024-01-15T09:30:00-05:00`), THE Data_Ingester SHALL parse each row's offset individually and convert every timestamp to UTC. Rows within the same file MAY have different timezone offsets.
3. WHEN all input timestamps are timezone-naive (no offset information) AND the `--timezone` CLI flag is provided, THE Data_Ingester SHALL localize the naive timestamps to the specified IANA timezone and then convert to UTC. IF any timestamp falls within a DST fall-back ambiguity window where the same wall-clock time occurs twice, THEN THE Data_Ingester SHALL reject the file with a validation error identifying the ambiguous timestamp row index and the DST transition.
4. IF input timestamps are timezone-naive AND no `--timezone` flag is provided, THEN THE Data_Ingester SHALL reject the file with a validation error stating "Timestamps are timezone-naive. Provide --timezone flag with IANA timezone identifier (e.g., US/Eastern)."
5. IF the specified `--timezone` value is not a valid IANA timezone identifier (not resolvable by `zoneinfo.ZoneInfo`), THEN THE Data_Ingester SHALL reject with a validation error listing the invalid value.
6. THE Data_Ingester SHALL store all output timestamps as a `pandas.DatetimeIndex` with `tz=UTC`, matching `data_pipeline.md` §5.
7. FOR ALL valid timezone-aware inputs, every stored timestamp SHALL be in UTC regardless of the input timezone (property: UTC normalization invariance).
8. IF any timestamp in the input cannot be parsed, THEN THE Data_Ingester SHALL reject the entire file with a validation error reporting the total count of unparseable timestamps and a sample of up to 10 specific failures (each identifying the row index and the unparseable value).
9. IF the input file contains a mix of timezone-aware timestamps (with explicit UTC offsets) and timezone-naive timestamps (without offsets), THEN THE Data_Ingester SHALL reject the file with a validation error stating that mixed timezone-aware and timezone-naive timestamps are not supported.
10. IF the `--timezone` flag is provided AND all input timestamps already contain explicit timezone offsets, THEN THE Data_Ingester SHALL ignore the `--timezone` flag, convert timestamps using their embedded offsets, and log a WARNING with `[SYSTEM.DATA]` domain tag stating that the flag was ignored because timestamps contain explicit offsets.

### Requirement 4: Data Validation and Schema Enforcement

**User Story:** As a quantitative researcher, I want the import tool to validate my data thoroughly before writing to Parquet, so that corrupt or invalid data cannot enter the pipeline and silently break downstream analysis.

#### Acceptance Criteria

1. THE Data_Ingester SHALL convert all five OHLCV columns to `numpy.float64` via numeric coercion (`pandas.to_numeric(errors="coerce")`), where non-numeric text cells become `NaN`. IF any OHLCV column consists entirely of non-coercible values (100% `NaN` after coercion), THEN THE Data_Ingester SHALL reject the file with a validation error identifying the unconvertible column and its first three raw sample values. Individual cells that coerce to `NaN` in an otherwise numeric column SHALL be handled as row-level `NaN` rejections per criteria 2 and 3.
2. THE Data_Ingester SHALL reject any row where `open`, `high`, `low`, or `close` contains `NaN`, `Inf`, `-Inf`, or a non-positive value (all four price columns must satisfy value > 0.0), logging each rejected row's source file row index (0-based), column name, and offending value at WARNING level with the `[SYSTEM.DATA]` domain tag.
3. THE Data_Ingester SHALL reject any row where `volume` contains `NaN`, `Inf`, `-Inf`, or a strictly negative value (< 0.0). Zero volume is permitted (valid for low-liquidity or index bars).
4. THE Data_Ingester SHALL validate the OHLC relationship: `high >= max(open, close)` and `low <= min(open, close)` for every row, rejecting rows that violate this constraint with a WARNING log identifying the row index and the offending values.
5. WHEN the input contains duplicate timestamps, THE Data_Ingester SHALL keep only the last occurrence (matching `ParquetStore._merge()` semantics) and log the count of deduplicated rows at WARNING level.
6. THE Data_Ingester SHALL sort all rows by timestamp in ascending order before writing, regardless of the input ordering.
7. FOR ALL valid input files accepted by the Data_Ingester, the output DataFrame SHALL contain exactly the five canonical columns (`open`, `high`, `low`, `close`, `volume`) with `float64` dtype and a UTC-aware `DatetimeIndex`, and SHALL pass `ParquetStore._validate_schema()` without error (property: schema invariance).
8. IF validation rejects one or more rows but at least one valid row remains, THEN THE Data_Ingester SHALL exclude the rejected rows, import the remaining valid rows, and report ALL validation errors in a single pass — including the total count of rejected rows, the count of surviving valid rows, and a sample of up to 10 specific violations (source file row index, column, value, reason). IF validation rejects ALL rows (zero valid rows remain), THEN THE Data_Ingester SHALL fail the import entirely with `success=False` and an error message stating the total row count and that no rows passed validation.
9. THE Data_Ingester SHALL apply validation in the following order: (1) column-level type coercion to `float64` per criterion 1, (2) duplicate timestamp deduplication per criterion 5, (3) row-level value validation (criteria 2, 3, and 4) on the deduplicated rows only, (4) ascending timestamp sort per criterion 6. Deduplication SHALL operate on the raw parsed values before row-level validation, so that only the surviving occurrence of each duplicate timestamp is subject to value checks.

### Requirement 5: Canonical Parquet Output

**User Story:** As a quantitative researcher, I want imported data to be stored in the exact same format as IBKR-downloaded data, so that all existing backtesting tools, screeners, and analysis modules work without modification.

#### Acceptance Criteria

1. THE Data_Ingester SHALL write validated data via `ParquetStore.write()`, producing a Parquet file at `{storage_root}/{sec_type}/{symbol}/{compact_bar_size}/{symbol}_{barsize}_{start}_{end}.parquet` — identical to the directory structure and filename convention used by the Historical Data Downloader (DI-04). The written DataFrame SHALL contain exactly the five canonical OHLCV columns (`open`, `high`, `low`, `close`, `volume`) with no additional columns (the `synthetic` column is absent — it is added later by post-import normalization, not by the ingest module).
2. THE Data_Ingester SHALL produce output where `ParquetStore.read(symbol, sec_type, bar_size)` returns a DataFrame with all of the following properties matching IBKR-downloaded data: column names are exactly `open`, `high`, `low`, `close`, `volume`; all five columns have `float64` dtype; the index is a `pandas.DatetimeIndex` with `tz=UTC`; and rows are sorted in ascending chronological order. These properties are verified by `ParquetStore._validate_schema()` passing without error.
3. FOR ALL successfully imported datasets, `ParquetStore.read(symbol, sec_type, bar_size)` after import SHALL return a DataFrame where every input row's OHLCV values are preserved with `float64` precision, and the row count equals the input row count minus rows removed by deduplication (Req 4 AC5) and validation rejection (Req 4 AC2-AC4) — property: round-trip fidelity / no silent data loss.
4. FOR ALL successfully imported datasets, importing the same file twice with the `overwrite` overlap policy SHALL produce Parquet files with identical row count, identical OHLCV values, and identical UTC timestamps at every row position — property: idempotent overwrite.

### Requirement 6: Metadata Registration and Data Source Provenance

**User Story:** As a quantitative researcher, I want to know which data came from user imports versus IBKR downloads, so that I can assess data quality per source and trace the origin of any dataset.

#### Acceptance Criteria

1. WHEN data is successfully imported and no existing `download_state` row exists for the `(symbol, sec_type, exchange, currency, bar_size)` key, THE Data_Ingester SHALL insert a new row with `first_downloaded_ts` set to the earliest bar timestamp and `last_downloaded_ts` set to the latest bar timestamp. WHEN the overlap policy is `merge`, THE Data_Ingester SHALL update the existing row so that `first_downloaded_ts` reflects the earlier of the existing value and the imported data's earliest bar, and `last_downloaded_ts` reflects the later of the existing value and the imported data's latest bar. WHEN the overlap policy is `overwrite`, THE Data_Ingester SHALL update the existing row with both timestamps set to the imported data's index extremes.
2. THE MetadataIndex SHALL be extended with three new columns on the `download_state` table via forward-compatible migration (same `ALTER TABLE ADD COLUMN` pattern as `first_downloaded_ts`):
   - `source TEXT DEFAULT 'ibkr'` — data origin identifier (`"ibkr"` for existing downloads, `"user_import"` for ingested data)
   - `import_source_label TEXT` — optional user-provided label (e.g., `"yahoo_finance"`, `"alpha_vantage"`)
   - `import_filename TEXT` — the original filename that was imported
3. WHEN data is imported, THE Data_Ingester SHALL set `source` to `"user_import"`, `import_filename` to the original file's basename (filename plus extension, excluding parent directory components, for cross-platform portability), and `import_source_label` to the value of `--source-label` if provided (otherwise `NULL`).
4. THE Data_Ingester SHALL accept `--exchange` (default `"SMART"`) and `--currency` (default `"USD"`) CLI flags for the MetadataIndex key.
5. FOR ALL successful imports, `MetadataIndex.get_download_range(symbol, sec_type, exchange, currency, bar_size)` SHALL return a `(first, last)` tuple where both values are non-None UTC-aware datetimes matching the Parquet file's index extremes, and `ParquetStore.exists(symbol, sec_type, bar_size)` SHALL return `True` — property: metadata-Parquet consistency.
6. WHEN the `download_state` table is opened for the first time after migration, existing rows SHALL retain `source='ibkr'` and `NULL` for `import_source_label` and `import_filename`, with no behavior change for existing code paths.
7. WHEN `--overwrite` replaces data for a key whose existing `download_state` row has `source='ibkr'`, THE Data_Ingester SHALL update the `source` column to `"user_import"` and populate `import_filename` and `import_source_label` with the new import's values.

### Requirement 7: Data Overlap Handling

**User Story:** As a quantitative researcher, I want explicit control over what happens when I import data that overlaps with existing data, so that I never accidentally overwrite good data.

#### Acceptance Criteria

1. THE Data_Ingester SHALL default to the `reject` overlap policy: if `ParquetStore.exists(symbol, sec_type, bar_size)` returns `True`, the import SHALL be rejected with an error message including both time ranges as ISO 8601 UTC timestamps.
2. WHERE the `--merge` flag is provided, THE Data_Ingester SHALL compute the intersection of existing and imported timestamp sets. IF the intersection is non-empty, THEN reject the entire import with an error identifying the overlapping range. IF the intersection is empty, THEN write the combined data via `ParquetStore.write()` and update MetadataIndex per Req 6 AC1.
3. WHERE the `--overwrite` flag is provided, THE Data_Ingester SHALL replace existing Parquet data entirely. IF the replacement write fails, the original file must be preserved (atomic replacement). MetadataIndex updated per Req 6 AC7.
4. IF both `--merge` and `--overwrite` flags are provided simultaneously, THEN reject with a mutual exclusion validation error.
5. WHERE `--merge` is provided and imported data is strictly disjoint from existing data, the merge SHALL succeed without error — property: disjoint merge always succeeds.

### Requirement 8: Post-Import Normalization

**User Story:** As a quantitative researcher, I want imported data to be automatically normalized so that it is ready for strategy consumption without a separate manual step.

#### Acceptance Criteria

1. WHEN normalization is not skipped, THE Data_Ingester SHALL invoke `DataNormalizer.normalize()` on the full stored dataset for the contract after successful Parquet write.
2. WHEN `MetadataIndex.get_trading_schedule()` returns `None` for the imported symbol, THE Data_Ingester SHALL skip normalization, log `[SYSTEM.DATA] WARNING`, and set `normalization_result` to `None` in `Ingest_Result`.
3. WHERE `--skip-normalize` is provided, skip normalization and log at INFO level with `[SYSTEM.DATA]` domain tag.
4. WHEN normalization completes successfully, include `gaps_detected` and `placeholders_inserted` counts in `Ingest_Result`.
5. IF `DataNormalizer.normalize()` raises an exception, THE Data_Ingester SHALL keep the Parquet file intact, log at WARNING level, and report in `Ingest_Result` with `success=True` but `normalization_result=None` and a descriptive warning.

### Requirement 9: CLI Entry Point

**User Story:** As a quantitative researcher, I want a simple CLI command to import data files, so that I can ingest external data without writing Python code.

#### Acceptance Criteria

1. THE CLI SHALL expose a `research.py ingest` subcommand with required arguments: `--file`, `--symbol` (1-10 chars), `--bar-size` (from `VALID_BAR_SIZES`).
2. THE CLI SHALL expose optional arguments: `--sec-type` (default `"STK"`, valid: `"STK"`, `"FUT"`, `"OPT"`, `"CASH"`, `"IDX"`), `--exchange` (default `"SMART"`), `--currency` (default `"USD"`), `--timezone`, `--delimiter` (single char or `"auto"`), `--source-label` (max 128 chars), `--timestamp-col`/`--open-col`/etc., `--merge`, `--overwrite`, `--skip-normalize`.
3. WHEN import succeeds, log structured summary at INFO with `[SYSTEM.DATA]`: symbol, bar size, rows imported, rows rejected, Parquet path, normalization status, elapsed time (1 decimal).
4. IF import fails, log at ERROR with `[SYSTEM.DATA]` and exit with return code 1.
5. Validate all arguments via `Ingest_Config` Pydantic model before file I/O (fail-fast).
6. Validate `--symbol` per EquitySpec safety constraints. Validate `--bar-size` against `VALID_BAR_SIZES`.
7. THE CLI SHALL validate the `--file` path as the FIRST pre-validation step, before Pydantic `Ingest_Config` validation (AC5) or any file I/O. IF the path does not exist, is not a regular file, or is not readable by the current process, THEN THE CLI SHALL reject the import immediately with a validation error identifying the resolved absolute path and the specific reason (not found, not a file, or not readable), and exit with return code 1. No other argument validation shall be performed after this check fails.

### Requirement 10: Programmatic API

**User Story:** As a developer building the dashboard upload page (Feature 6.2b), I want a clean class-based API for data import.

#### Acceptance Criteria

1. Accept all parameters via `Ingest_Config` Pydantic model passed to `ingest()`.
2. Accept `ParquetStore`, `MetadataIndex`, and optionally `DataNormalizer` as constructor-injected dependencies. WHEN `DataNormalizer` is `None`, skip normalization and record in warnings.
3. Return frozen `Ingest_Result` dataclass with: `success`, `rows_imported`, `rows_rejected`, `parquet_path`, `normalization_result`, `warnings`, `error_message`.
4. No exceptions for validation failures — return via `Ingest_Result`. Only `OSError`/`sqlite3.DatabaseError` subclasses may propagate.
5. `DataIngester`, `IngestConfig`, `IngestResult` importable from `src.data.historical.ingest` and in `__all__`.
6. IF all rows rejected (zero valid), return `success=False`, `rows_imported=0`, `parquet_path=None`. No Parquet file written, no metadata entry created.

### Requirement 11: Error Handling and Reporting

**User Story:** As a quantitative researcher, I want clear, actionable error messages when import fails.

#### Acceptance Criteria

1. List ALL unresolved columns AND all available file header columns in error message.
2. Report total rejected row count AND sample of up to 10 violations (row index, column, value, reason).
3. Include both existing and imported data ranges as ISO 8601 UTC in overlap rejection errors.
4. NEVER silently drop rows. Row-level rejections produce entries in `warnings` (up to 10 sample). Aggregate operations produce single summary entries.
5. No orphaned Parquet files. Failed metadata update triggers Parquet cleanup. IF cleanup fails, log at CRITICAL with `[SYSTEM.DATA]` identifying both failures and the orphaned path.
6. Include resolved absolute path of input file in all file-level error messages.

---

## Non-Functional Requirements

### NFR-1: Performance

THE Data_Ingester SHALL import a 1-million-row CSV file in under 60 seconds on a machine with a 4-core CPU and SSD storage, including validation, schema conversion, and Parquet write (excluding post-import normalization time).

### NFR-2: Memory Efficiency

THE Data_Ingester SHALL process the entire file in a single pandas `read_csv()` / `read_excel()` call (no streaming required at current scale) but SHALL NOT hold more than 2 copies of the data in memory simultaneously (raw parse + validated output).

### NFR-3: Cross-Platform Compatibility

THE Data_Ingester SHALL use `pathlib.Path` for all file path construction and resolution. No hardcoded OS-specific path separators. The module SHALL work identically on Windows and Linux per `tech_constraints.md` §7.

### NFR-4: Logging Compliance

All log calls in `src/data/historical/ingest.py` SHALL use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}` per `product_requirements.md` §3. No `print()` statements.

### NFR-5: Import Security

THE Data_Ingester SHALL NOT use `eval()`, `exec()`, or `compile()` on any user-provided file content. Column name matching SHALL use dictionary lookup, not dynamic code evaluation. Per `tech_constraints.md` §3.

### NFR-6: Dependency Approval

The `openpyxl` package SHALL be added to `pyproject.toml` as an optional dependency for Excel support (`pip install .[excel]` or equivalent). This dependency addition is approved per user decision (Q2). Pin to exact version per `tech_constraints.md` §4.

### NFR-7: Test Coverage

Unit tests for `src/data/historical/ingest.py` SHALL achieve 100% line coverage per `tech_constraints.md` §5 (data ingestion layer is a critical path). Property-based tests (Hypothesis) SHALL cover the six correctness properties defined in the acceptance criteria.

---

## Edge Cases & Failure Modes

### File Parsing Edge Cases

| # | Scenario | Expected Behavior |
|---|---|---|
| EC-01 | Empty file (0 bytes) | Reject: "Input file contains no data rows." |
| EC-02 | File with headers only (1 row, 0 data rows) | Reject: "Input file contains no data rows." |
| EC-03 | CSV with trailing commas on every line | Parse successfully; trailing empty columns dropped as extra columns. |
| EC-04 | CSV with ragged rows (inconsistent column count) | pandas raises `ParserError`; Data_Ingester wraps as validation error with line number. |
| EC-05 | Excel file with multiple sheets | Parse first sheet only. Log INFO: "Multiple sheets found, using first sheet '{name}'." |
| EC-06 | File with UTF-8 BOM (byte order mark) | Parse successfully via `encoding='utf-8-sig'` detection. |
| EC-07 | File encoded as Latin-1/ISO-8859-1 | Parse successfully via encoding fallback chain (UTF-8 → Latin-1). |
| EC-08 | File path containing spaces or special characters | Handle correctly via `pathlib.Path`. |
| EC-09 | Excel file that is actually a CSV with `.xlsx` extension | `openpyxl` raises error; Data_Ingester wraps as "Invalid Excel file" with original error detail. |

### Data Validation Edge Cases

| # | Scenario | Expected Behavior |
|---|---|---|
| EC-10 | Duplicate timestamps in input | Keep last occurrence, log WARNING with dedup count. |
| EC-11 | Non-monotonic timestamps (unsorted) | Sort ascending before write. No error. |
| EC-12 | NaN in a single OHLC cell (e.g., one missing `high`) | Reject that row; report in validation summary. Import remaining valid rows. |
| EC-13 | All NaN in volume column | Reject all rows (volume is required, NaN is not permitted). |
| EC-14 | Negative price in one row | Reject that row; import remaining valid rows. |
| EC-15 | Volume = 0 for all rows (e.g., index data without volume) | Accept. Zero volume is valid (same as synthetic placeholder bars). |
| EC-16 | `high < low` for a single row | Reject that row; report OHLC relationship violation. |
| EC-17 | Timestamps with sub-second precision (milliseconds) | Truncate to second precision (Parquet DatetimeIndex resolution). |
| EC-18 | Weekend/holiday timestamps in data (outside RTH) | Accept as-is during import. Post-import normalization handles gap detection against the trading schedule if available. |
| EC-19 | Extremely large file (5M+ rows) | Process successfully within memory limits (pandas single-pass). Performance may exceed NFR-1 threshold for files this large. |

### Timestamp & Timezone Edge Cases

| # | Scenario | Expected Behavior |
|---|---|---|
| EC-20 | Mixed timezone offsets within the same file | Parse each row's offset individually; all converted to UTC. |
| EC-21 | Naive timestamps with no --timezone flag | Reject: require --timezone flag. |
| EC-22 | Unix epoch seconds as timestamp column | Parse via `pandas.to_datetime(unit='s')` detection. |
| EC-23 | Date-only timestamps (no time component, e.g., `2024-01-15`) | Parse as midnight UTC (or midnight in the specified timezone if --timezone provided). Valid for daily bar data. |
| EC-24 | Timestamps spanning a DST transition | Handle correctly via `zoneinfo.ZoneInfo` localization before UTC conversion. |

### Overlap & Metadata Edge Cases

| # | Scenario | Expected Behavior |
|---|---|---|
| EC-25 | Import to a symbol that has existing IBKR data (`source='ibkr'`) | Default: reject (overlap policy). With `--overwrite`: replace. Provenance updated to `source='user_import'`. |
| EC-26 | `--merge` with timestamps that overlap existing data | Reject: "Overlapping timestamps detected in range [X, Y]. Use --overwrite to replace entirely." |
| EC-27 | `--merge` with data strictly before or after existing range | Merge successfully via `ParquetStore.write()`. Metadata range updated. |
| EC-28 | Import with `--overwrite` when no existing data exists | Write normally (no file to delete). Equivalent to first import. |
| EC-29 | MetadataIndex migration failure (ALTER TABLE fails) | Log ERROR, raise infrastructure exception. No partial state left. |
| EC-30 | Parquet write succeeds but MetadataIndex update fails | Clean up: delete newly written Parquet file. Report infrastructure error. |
| EC-31 | Normalization failure after successful Parquet write | Parquet file is kept (data is valid). Normalization failure logged as WARNING in `Ingest_Result`. Data is usable but may have gaps. |

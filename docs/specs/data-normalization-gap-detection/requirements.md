# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| data_integrity.md | PRIMARY | §3 Temporal Standardization & Gap-Filling (contiguous index, placeholder bars, forward-fill rules), §4 Staleness Guard, §1 MTF bar aggregation baseline |
| ibkr_market_data.md | PRIMARY | §4 Survivorship & Bias Controls (gap detection, delisted symbol retention), §5 Canonical DataFrame schema, §11 zero-volume placeholder bars |
| system_standards.md | PRIMARY | §6 Structured logging (domain tags, no print), §4 Config validation, §2 OOP (single responsibility, composition over inheritance) |
| structure.md | PRIMARY | §2 src/data/ module boundaries, test directory mirroring, database isolation |
| tech.md | SECONDARY | §1 Numeric precision (float64 for signal layer), §7 Ruff config, §8 import-linter boundaries |
| product.md | SECONDARY | DI-07 (gap detection & logging), DI-08 (survivorship bias mitigation) |
| spec_generation_framework.md | SECONDARY | §9 Build order (Feature 2.4 depends on 2.2, 2.3), §5 MTF/Risk/Data guardrails checklist |
| risk_management.md | NOT APPLICABLE | Feature operates on offline stored data only — no live risk gates |
| execution_safety.md | NOT APPLICABLE | No order lifecycle involvement |
| strategy_generation.md | NOT APPLICABLE | No strategy execution involvement |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution |
|---|---|---|---|
| #5 | `synthetic` flag storage | Evaluated — **Pre-decided** | Synthetic column is NOT written to Parquet. Normalizer operates on raw OHLCV data only. Placeholder bars are inserted into Parquet with volume=0.0 but no `synthetic` column is persisted (ParquetStore enforces exactly 5 canonical columns). |
| #8 | Reconnection gap-fill ordering | Evaluated — **No conflict** | Normalizer operates on already-downloaded Parquet data at rest, not live backfill. No ordering interaction. |
| #1–#4, #6–#7, #9–#15 | Remaining issues | Evaluated — **Not applicable** | Feature 2.4 is purely offline data processing. No live execution, gateway, strategy dispatch, or capital allocation involvement. |

---

## Introduction

Feature 2.4 implements the data normalization and structural gap detection layer for the Historical Data Downloader pipeline. It creates `src/data/historical/normalizer.py` which:

1. Detects missing bars within stored Parquet files by comparing bar timestamps against the contract's known trading schedule.
2. Fills detected gaps with forward-filled placeholder bars (previous close as OHLC, volume=0.0) to ensure a contiguous DatetimeIndex.
3. Logs all structural anomalies to a dedicated `data_gaps` table in MetadataIndex SQLite (separate from the transport-level `download_gaps` table).

The normalizer is invoked in two contexts:
- **Automatic**: `download_service.py` triggers normalization after every successful asset download.
- **Manual**: `research.py` exposes a command flag for localized re-normalization of existing disk partitions.

---

## Glossary

- **Normalizer**: The `DataNormalizer` class in `src/data/historical/normalizer.py` responsible for gap detection and placeholder bar insertion.
- **MetadataIndex**: Existing SQLite-backed metadata tracker (`src/data/historical/metadata.py`) extended with a new `data_gaps` table.
- **ParquetStore**: Existing atomic Parquet read/write store (`src/data/historical/parquet_store.py`) consuming and producing canonical OHLCV DataFrames.
- **Trading_Schedule**: The parsed representation of a contract's `tradingHours`/`liquidHours`/`timeZoneId` strings from IBKR ContractDetails, stored locally in the MetadataIndex database (including the `timezone_id` required for UTC conversion).
- **Structural_Gap**: A missing bar within the expected trading schedule of a contract — detected by comparing stored bar timestamps against the Trading_Schedule.
- **Placeholder_Bar**: A synthetic OHLCV bar with OHLC = previous close and volume = 0.0, inserted to maintain contiguous index.
- **data_gaps**: A dedicated SQLite table in MetadataIndex recording structural bar continuity failures (distinct from `download_gaps` which records transport-level delivery drops).

---

## Requirements

### Requirement 1: Trading Schedule Persistence

**User Story:** As a data pipeline operator, I want contract trading schedules stored locally in the MetadataIndex database, so that the normalizer can determine expected bar windows without any network calls.

#### Acceptance Criteria

1. WHEN `download_service.py` fetches ContractDetails during an active download loop, THE Download_Service SHALL persist both the `tradingHours` string and the `liquidHours` string as two separate TEXT columns in the MetadataIndex SQLite database, keyed by (symbol, sec_type, exchange, currency), overwriting any previously stored values for the same key on each successful fetch.
2. IF ContractDetails returns an empty string or None for either the `tradingHours` or `liquidHours` field, THEN THE Download_Service SHALL store the empty/None value as SQL NULL in the corresponding column and log a `[SYSTEM.DATA] WARNING` identifying the contract and the missing field.
3. THE MetadataIndex SHALL provide a method to retrieve both the stored `tradingHours` and `liquidHours` strings for a given (symbol, sec_type, exchange, currency) tuple, returning None when no record exists for that key.
4. IF the trading schedule is not available in the local database for a contract (retrieval returns None), THEN THE Normalizer SHALL skip gap detection and placeholder bar insertion for that contract and log a `[SYSTEM.DATA] WARNING` identifying the contract for which schedule data is missing.
5. THE Normalizer SHALL NEVER make dynamic network calls to TWS during normalization (complete offline isolation).
6. WHEN `download_service.py` persists download metadata, THE Download_Service SHALL also record the `useRTH` flag (0 or 1) used for each download in the MetadataIndex, so that the Normalizer can verify session boundary consistency.

### Requirement 2: Trading Schedule Parsing

**User Story:** As a data pipeline operator, I want the normalizer to parse IBKR trading hours strings into structured session windows, so that expected bar timestamps can be computed for Futures (overnight sessions) and Options.

#### Acceptance Criteria

1. WHEN a valid `tradingHours` or `liquidHours` string and a `timezone_id` string (matching IBKR's `ContractDetails.timeZoneId` format, e.g., "US/Eastern", "US/Central") are provided, THE Schedule_Parser SHALL parse the trading hours string into a list of (start_datetime_utc, end_datetime_utc) session tuples sorted in chronological order by start time.
2. WHEN a date segment contains multiple time ranges that form a contiguous overnight session spanning midnight (e.g., Futures "18:00-23:59" on day N followed by "00:00-17:00" on day N+1), THE Schedule_Parser SHALL merge them into a single session tuple where start_datetime_utc is on calendar day N and end_datetime_utc is on calendar day N+1.
3. WHEN a date segment in the trading hours string contains the `CLOSED` marker, THE Schedule_Parser SHALL produce zero session tuples for that date segment and continue parsing subsequent segments.
4. IF a `tradingHours` string is malformed (does not match the expected semicolon-delimited date segments with colon-separated time ranges), OR the `timezone_id` is empty, None, or not resolvable to a valid IANA timezone, THEN THE Schedule_Parser SHALL return an empty session list and log a `[SYSTEM.DATA] WARNING` including both the raw string and the timezone_id value for debugging.
5. THE Schedule_Parser SHALL convert all parsed local exchange times to UTC using the provided `timezone_id` before constructing session tuples, regardless of the original timezone encoding.
6. THE Schedule_Parser SHALL be a stateless pure function: given identical `tradingHours` string and `timezone_id` inputs, it SHALL always produce an identical ordered list of session tuples.

### Requirement 3: Structural Gap Detection

**User Story:** As a data pipeline operator, I want the normalizer to identify all bars missing from stored Parquet data relative to the contract's trading schedule, so that data quality issues are visible and actionable.

#### Acceptance Criteria

1. WHEN a stored DataFrame is loaded for a contract, THE Normalizer SHALL compute the set of expected bar timestamps by generating all bar-period-aligned timestamps within each trading session window for the stored date range (bounded by the minimum and maximum timestamps present in the DataFrame index).
2. THE Normalizer SHALL compare expected timestamps against actual DataFrame index timestamps to identify missing bars as the set difference: expected minus actual.
3. WHEN one or more missing bars are detected, THE Normalizer SHALL write records to the `data_gaps` table: one record per individual missing bar timestamp for `missing_bar` gaps, and one record per missing session for `missing_session` gaps (with `expected_timestamp` set to the session's first expected bar timestamp).
4. THE Normalizer SHALL classify gaps into types: `missing_bar` (one or more individual bars absent within a session that has at least one bar present), `missing_session` (ALL expected bars within a single trading session are absent from the DataFrame — no bar from that session exists).
5. IF one or more gaps are detected, THE Normalizer SHALL log at INFO level a per-contract summary indicating the total number of gaps detected and their classification breakdown using the `[SYSTEM.DATA]` domain tag. IF zero gaps are detected, THE Normalizer SHALL NOT emit a gap summary log for that contract. THE Normalizer SHALL log individual gap timestamps at DEBUG level using the `[SYSTEM.DATA]` domain tag.
6. THE Normalizer SHALL NOT silently interpolate or average values to fill gaps — only forward-fill is permitted (Requirement 4).
7. WHEN gap detection is re-run for a contract, THE Normalizer SHALL delete existing `data_gaps` records for the same (symbol, sec_type, bar_size) combination before writing newly detected gap records, ensuring repeated runs do not accumulate duplicate entries.
8. THE Normalizer SHALL select the session boundary source for expected timestamp generation based on the contract's security type:
   - FOR sec_type "STK" or "OPT": THE Normalizer SHALL always use the stored `liquidHours` string, ensuring gap detection scope matches Regular Trading Hours only. Placeholders are never generated for pre-market, post-market, or extended hours periods.
   - FOR sec_type "FUT": THE Normalizer SHALL use `liquidHours` by default (RTH). IF the download was performed with `useRTH=0` (all trading hours), THE Normalizer SHALL use `tradingHours` instead to match the scope of the downloaded data.
9. THE Normalizer SHALL verify that the session source used for gap detection is consistent with the `use_rth` flag recorded in the download metadata. IF a mismatch is detected (e.g., data was downloaded with useRTH=0 but normalizer is using liquidHours), THEN THE Normalizer SHALL log a `[SYSTEM.DATA] WARNING` and skip gap detection for that contract.

### Requirement 4: Placeholder Bar Insertion (Contiguous Index)

**User Story:** As a strategy developer, I want stored Parquet data to have a contiguous DatetimeIndex with no gaps during trading hours, so that indicator warmup and signal generation operate on complete time-series without NaN holes.

#### Acceptance Criteria

1. WHEN structural gaps are detected, THE Normalizer SHALL insert placeholder bars at each missing timestamp.
2. THE Normalizer SHALL construct placeholder bars using forward-fill of the immediately preceding bar's close price: open = high = low = close = previous_close, volume = 0.0.
3. IF a gap occurs before the first actual bar in the sorted DataFrame (no preceding bar exists), THEN THE Normalizer SHALL skip placeholder insertion for all contiguous missing timestamps preceding that first actual bar, and log a `[SYSTEM.DATA] WARNING` that includes the symbol, bar_size, and the count of skipped timestamps.
4. THE Normalizer SHALL NOT use interpolation, averaging, or any method other than forward-fill for placeholder bar construction.
5. THE Normalizer SHALL NOT add a `synthetic` column to the output DataFrame (ParquetStore enforces exactly 5 canonical float64 columns: open, high, low, close, volume).
6. WHEN placeholder bars are inserted, THE Normalizer SHALL write the modified DataFrame back to Parquet via the existing `ParquetStore.write()` method (atomic write-and-swap via `os.replace()`).
7. THE Normalizer SHALL verify that the resulting DataFrame has a contiguous DatetimeIndex (no missing expected timestamps within the first-to-last actual bar range) before writing to disk.
8. IF contiguity verification fails after placeholder insertion (unexpected missing timestamps remain), THEN THE Normalizer SHALL NOT write the DataFrame to disk, SHALL log a `[SYSTEM.DATA]` ERROR with the symbol, bar_size, and count of remaining gaps, and SHALL raise an exception to signal the failure to the caller.
9. IF no structural gaps are detected for a contract, THEN THE Normalizer SHALL leave the existing Parquet file unmodified and SHALL NOT perform a rewrite.

### Requirement 5: Data Gaps Table Schema

**User Story:** As a data pipeline operator, I want structural data health issues recorded in a dedicated table separate from transport-level download gaps, so that I can independently query and monitor data quality.

#### Acceptance Criteria

1. THE MetadataIndex SHALL create a `data_gaps` table using `CREATE TABLE IF NOT EXISTS` with columns: id (INTEGER PRIMARY KEY AUTOINCREMENT), symbol (TEXT NOT NULL), sec_type (TEXT NOT NULL), bar_size (TEXT NOT NULL), expected_timestamp (TEXT NOT NULL, ISO 8601 UTC), gap_type (TEXT NOT NULL), detected_at (TEXT NOT NULL, ISO 8601 UTC).
2. THE MetadataIndex SHALL create an index using `CREATE INDEX IF NOT EXISTS` on `data_gaps(symbol, sec_type, bar_size)` to support filtered queries by contract identity.
3. THE `data_gaps` table SHALL be a separate table in the same MetadataIndex SQLite database, with no foreign key relationships to the existing `download_gaps` table (which records transport-level delivery drops only).
4. THE MetadataIndex SHALL expose a public method to insert a data gap record accepting parameters (symbol, sec_type, bar_size, expected_timestamp, gap_type) with parameterised SQL (no string interpolation), committing once after all gap records for a single normalization run have been inserted (batch commit pattern for performance per NFR-1). THE MetadataIndex SHALL also expose a batch method accepting a list of gap records for a contract and committing in a single transaction. IF a record with the same (symbol, sec_type, bar_size, expected_timestamp, gap_type) combination already exists, THEN the insert method SHALL skip the duplicate without error (idempotent behavior supporting repeated normalization runs per Requirement 9). IF the duplicate detection query itself fails due to a database error (e.g., locked database, I/O error), THEN THE MetadataIndex SHALL raise the database exception immediately rather than silently proceeding with or skipping the insert.
5. THE MetadataIndex SHALL expose a public method to query data gaps for a given (symbol, sec_type, bar_size) combination, returning a list of `sqlite3.Row` objects ordered by `expected_timestamp` ascending. IF no gaps exist for the given combination, THEN the method SHALL return an empty list.
6. THE gap_type field SHALL accept exactly two values: `missing_bar`, `missing_session`. IF the insert method receives a gap_type value not in this set, THEN THE MetadataIndex SHALL raise a `ValueError` before executing the SQL statement.

### Requirement 6: Trading Schedule Column in MetadataIndex

**User Story:** As a data pipeline developer, I want a dedicated column in the MetadataIndex to store IBKR trading hours metadata, so that the normalizer can access schedule information without network calls.

#### Acceptance Criteria

1. THE MetadataIndex SHALL create a dedicated `trading_schedule` table with columns: symbol (TEXT NOT NULL), sec_type (TEXT NOT NULL), exchange (TEXT NOT NULL), currency (TEXT NOT NULL), trading_hours (TEXT NOT NULL), liquid_hours (TEXT NOT NULL), timezone_id (TEXT NOT NULL), updated_at (TEXT NOT NULL), with PRIMARY KEY (symbol, sec_type, exchange, currency).
2. THE MetadataIndex SHALL create the `trading_schedule` table within `_initialise_schema()` using `CREATE TABLE IF NOT EXISTS` so that repeated application is idempotent and does not alter existing data.
3. THE MetadataIndex SHALL expose a public method to upsert trading schedule strings for a given (symbol, sec_type, exchange, currency) key, where a subsequent call with the same key overwrites both `trading_hours` and `liquid_hours` values atomically via `ON CONFLICT ... DO UPDATE`.
4. THE MetadataIndex SHALL expose a public method to retrieve the stored trading schedule for a given (symbol, sec_type, exchange, currency) key, returning a tuple of (trading_hours: str, liquid_hours: str, timezone_id: str) when a record exists.
5. IF no trading schedule has been stored for a contract, THEN the retrieval method SHALL return None.
6. THE MetadataIndex SHALL use parameterised SQL (placeholder `?` parameters) for all `trading_schedule` table operations — no string interpolation.

### Requirement 7: Automatic Pipeline Integration

**User Story:** As a data pipeline operator, I want normalization to run automatically after every successful download, so that stored data is always in a normalized state without manual intervention.

#### Acceptance Criteria

1. WHEN `download_service.py` completes a download for a contract with status "success" or "partial" (meaning bars were written to Parquet), THE Download_Service SHALL invoke the Normalizer for that contract after the Parquet write and MetadataIndex update complete but before processing the next contract in the batch loop.
2. IF the download for a contract completes with status "failed" or "skipped", THEN THE Download_Service SHALL NOT invoke the Normalizer for that contract.
3. IF the Normalizer raises any exception during execution for a contract, THEN THE Download_Service SHALL catch the exception, log a `[SYSTEM.DATA] WARNING` including the symbol, sec_type, bar_size, and exception message, and continue processing the next contract in the batch (normalization failure is non-fatal to the download pipeline).
4. WHEN normalization completes (either successfully or via caught exception), THE Download_Service SHALL include the normalization outcome (success or failure with error message) in the per-contract result reported via the progress callback.
5. THE Normalizer SHALL accept the same (symbol, sec_type, exchange, currency, bar_size) identification parameters used by ParquetStore and MetadataIndex, matching the values from the ContractResult that triggered it.
6. THE Normalizer SHALL return a structured result (e.g., a dataclass or named tuple) indicating success/failure status, gap count, and placeholders inserted. THE Download_Service SHALL check this return value in addition to catching exceptions, logging a `[SYSTEM.DATA] WARNING` if the result indicates failure even without an exception being raised.

### Requirement 8: Manual Re-Normalization via research.py

**User Story:** As a researcher, I want to trigger re-normalization of existing stored data from the CLI, so that I can fix data quality issues or re-run gap detection after schedule updates.

#### Acceptance Criteria

1. THE research.py CLI SHALL expose a `normalize` subcommand that accepts: `--symbols` (comma-separated list of ticker symbols, required), `--sec-type` (security type, default "STK"), `--bar-size` (IBKR bar size string, required), `--exchange` (IBKR exchange string, default "SMART"), `--currency` (ISO 4217 currency code, default "USD"), and optional `--start` and `--end` date range filters in YYYYMMDD format.
2. WHEN triggered manually, THE Normalizer SHALL read the existing Parquet data via `ParquetStore.read()`, perform gap detection and placeholder insertion using the same logic as the automatic pipeline (Requirement 7), write the normalized result back to disk via `ParquetStore.write()` (atomic write-and-swap), and log a completion summary at INFO level with the `[SYSTEM.DATA]` domain tag including: symbol, number of gaps detected, and number of placeholder bars inserted.
3. THE manual normalization path SHALL NOT require a TWS connection (fully offline using locally stored trading schedules).
4. IF the requested contract has no stored Parquet data, THEN THE Normalizer SHALL log a `[SYSTEM.DATA] WARNING` identifying the missing contract and continue processing remaining symbols without terminating the batch.
5. WHEN multiple symbols are specified, THE Normalizer SHALL process each symbol independently — a normalization failure for one symbol SHALL NOT prevent processing of subsequent symbols. After all symbols are processed, the command SHALL exit with code 0 if all symbols succeeded or were gracefully skipped (no data), and exit with code 1 if one or more symbols encountered an unrecoverable normalization error.
6. IF `--start` is provided and is after `--end`, THEN THE CLI SHALL reject the request with an ERROR log and exit with code 1 before processing any symbols. IF the specified date range extends beyond the stored data boundaries, THEN THE Normalizer SHALL normalize only the intersection of the requested range and the stored data range without error.

### Requirement 9: Normalization Idempotency

**User Story:** As a data pipeline operator, I want normalization to be safely re-runnable without corrupting data, so that I can invoke it multiple times without side effects.

#### Acceptance Criteria

1. WHEN the Normalizer is applied two or more consecutive times to the same input DataFrame, THE Normalizer SHALL produce a DataFrame with identical row count, identical index values, and identical OHLCV cell values (within float64 representation) on each application after the first.
2. WHEN placeholder bars already exist in the DataFrame (identifiable by volume = 0.0 AND all four OHLC values equal to the preceding bar's close price at a timestamp matching an expected gap period), THE Normalizer SHALL NOT insert duplicate placeholder bars at those timestamps and SHALL NOT modify the existing placeholder bar values.
3. THE Normalizer SHALL NOT remove, reorder, or alter any existing non-placeholder bars during normalization — all original timestamp, open, high, low, close, and volume values SHALL remain unchanged.
4. THE Normalizer SHALL produce byte-identical Parquet output files when applied consecutively to the same input, provided the Parquet writer configuration (compression codec, row group size, column encoding) remains constant between invocations.
5. WHEN normalization detects gaps that have already been recorded in the data_gaps table (matched by the composite key of symbol, bar_size, and expected_timestamp), THE Normalizer SHALL NOT insert duplicate gap records and SHALL leave existing records unmodified.

### Requirement 10: Logging and Observability

**User Story:** As a system operator, I want comprehensive structured logging from the normalizer, so that I can diagnose data quality issues and monitor normalization outcomes.

#### Acceptance Criteria

1. THE Normalizer SHALL use the `[SYSTEM.DATA]` domain tag with `extra={"domain": "[SYSTEM.DATA]"}` for all log messages.
2. WHEN normalization of a contract completes, THE Normalizer SHALL emit a single INFO-level summary message containing: the contract identifier (symbol, sec_type, bar_size), total number of structural gaps detected, and total number of placeholder bars inserted.
3. WHEN a structural gap is detected, THE Normalizer SHALL log at DEBUG level: the missing bar's expected UTC timestamp, gap_type classification, and the contract identifier. WHEN a placeholder bar is inserted, THE Normalizer SHALL log at DEBUG level: the placeholder's UTC timestamp, the forward-fill source price used for OHLC, and the contract identifier.
4. IF the trading schedule is not found for a contract being normalized, or a trading hours string is unparseable, or a gap occurs at the start of stored data with no preceding bar available for forward-fill, or the post-normalization contiguous index verification fails, THEN THE Normalizer SHALL log at WARNING level including the contract identifier and a description of the specific condition encountered.
5. THE Normalizer SHALL NOT use `print()` statements.

---

## Non-Functional Requirements

### NFR-1: Performance

THE Normalizer SHALL process a single contract's historical data (up to 5 years of 5-minute bars, approximately 500,000 rows) within 10 seconds on commodity hardware.

### NFR-2: Memory Efficiency

THE Normalizer SHALL operate on one contract at a time, loading a single DataFrame into memory. It SHALL NOT load multiple contracts simultaneously.

### NFR-3: Data Safety

THE Normalizer SHALL use the existing `ParquetStore.write()` atomic write-and-swap pattern (`os.replace()`) to ensure no partial file is ever visible to concurrent readers.

### NFR-4: Offline Isolation

THE Normalizer SHALL NEVER make network calls of any kind during execution. All inputs come from local Parquet files and the local MetadataIndex SQLite database.

### NFR-5: Import Boundaries

THE Normalizer SHALL NOT import from `src/live/`, `src/backtest/`, or `src/dashboard/`. It resides within `src/data/historical/` and may only import from `src/core/` and sibling modules within `src/data/historical/`.

### NFR-6: Schema Compliance

THE Normalizer SHALL produce DataFrames that pass `ParquetStore._validate_schema()`: UTC DatetimeIndex, exactly 5 float64 columns (open, high, low, close, volume), no extra columns, at least one row.

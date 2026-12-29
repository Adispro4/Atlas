# Implementation Plan: Feature 2.4 — Data Normalization & Gap Detection

## Overview

Bottom-up implementation of the data normalization and structural gap detection layer. Tasks progress from independent leaf modules (database schema, pure parser function) through core normalizer logic to integration hooks and CLI wiring. The implementation follows a leaf-first dependency chain: zero-dependency modules first (MetadataIndex schema extensions, parse_trading_hours pure function), then the core DataNormalizer class, download_service integration, CLI entry point, package wiring, and finally integration tests. Every task includes verification commands. Property-based tests validate universal correctness guarantees from the design document.

## Tasks

- [ ] 1. Layer 0 — Leaf modules (no internal dependencies)
  - [x] 1.1 Add `trading_schedule` table DDL and public methods to `src/data/historical/metadata.py`
    - Add `CREATE TABLE IF NOT EXISTS trading_schedule` with columns: symbol, sec_type, exchange, currency, trading_hours, liquid_hours, timezone_id, updated_at, PRIMARY KEY (symbol, sec_type, exchange, currency)
    - Implement `upsert_trading_schedule()` using `ON CONFLICT ... DO UPDATE` for atomic overwrite
    - Implement `get_trading_schedule()` returning `tuple[str, str, str] | None` (trading_hours, liquid_hours, timezone_id)
    - Add DDL call within `_initialise_schema()` for idempotent creation
    - Use parameterised SQL (placeholder `?`) for all operations — no string interpolation
    - **Requirement Trace**: Req 6.1, 6.2, 6.3, 6.4, 6.5, 6.6
    - **Files Modified**: `src/data/historical/metadata.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "from src.data.historical.metadata import MetadataIndex"`
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_metadata_gaps.py -v -k "trading_schedule"`
    - **Verify live:** N/A

  - [x]* 1.2 Write property test for trading schedule round-trip (Property 9)
    - **Property 9: Trading schedule upsert round-trip**
    - Generate random valid trading schedule data (symbol, sec_type, exchange, currency, trading_hours, liquid_hours, timezone_id)
    - Assert: `upsert_trading_schedule()` followed by `get_trading_schedule()` returns identical values
    - Assert: second upsert with same key overwrites previous values atomically
    - **Validates: Requirements 6.3, 6.4**
    - **Requirement Trace**: Req 6.3, 6.4
    - **Files Modified**: `tests/unit/data/historical/test_metadata_gaps.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_metadata_gaps.py -v -k "property_9"` passes
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_metadata_gaps.py -v -k "property_9"`
    - **Verify live:** N/A

  - [x]* 1.3 Write unit tests for `trading_schedule` edge cases
    - Test `get_trading_schedule` returns None for non-existent key (Req 6.5)
    - Test upsert with None/empty fields stores NULL with WARNING log (Req 1.2)
    - Test idempotent table creation on repeated `_initialise_schema()` calls (Req 6.2)
    - Test parameterised SQL used (no string interpolation) (Req 6.6)
    - **Requirement Trace**: Req 6.2, 6.5, 1.2
    - **Files Modified**: `tests/unit/data/historical/test_metadata_gaps.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_metadata_gaps.py -v -k "trading_schedule and not property"` passes 100%
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_metadata_gaps.py -v -k "trading_schedule and not property"`
    - **Verify live:** N/A

  - [x] 1.4 Add `data_gaps` table DDL, index, and public methods to `src/data/historical/metadata.py`
    - Add `CREATE TABLE IF NOT EXISTS data_gaps` with columns: id (AUTOINCREMENT), symbol, sec_type, bar_size, expected_timestamp, gap_type, detected_at, UNIQUE constraint on (symbol, sec_type, bar_size, expected_timestamp, gap_type)
    - Add `CREATE INDEX IF NOT EXISTS idx_data_gaps_contract ON data_gaps(symbol, sec_type, bar_size)`
    - Implement `record_data_gap()` using `INSERT OR IGNORE` for idempotent single-record inserts (does NOT auto-commit — caller controls transaction)
    - Implement `record_data_gaps_batch(symbol, sec_type, bar_size, gaps: list[tuple[datetime, str]])` that validates all gap_types upfront, executes all INSERT OR IGNORE statements, then commits ONCE (batch commit pattern for NFR-1 performance)
    - Implement `delete_data_gaps()` to clear all records for a (symbol, sec_type, bar_size) combination (commits immediately)
    - Implement `get_data_gaps()` returning `list[sqlite3.Row]` ordered by `expected_timestamp` ASC
    - Validate `gap_type` against `{"missing_bar", "missing_session"}` — raise `ValueError` before SQL if invalid
    - Propagate database errors immediately (no silent swallowing)
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 5.6
    - **Files Modified**: `src/data/historical/metadata.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `python -c "from pathlib import Path; import tempfile; from src.data.historical.metadata import MetadataIndex; m = MetadataIndex(Path(tempfile.mkdtemp()) / 'test.sqlite'); m.get_data_gaps('X','STK','1 day')"`
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_metadata_gaps.py -v -k "data_gaps"`
    - **Verify live:** N/A

  - [x]* 1.5 Write property tests for `data_gaps` methods (Properties 6, 7, 8)
    - **Property 6: data_gaps insert idempotency**
    - Generate random gap records, insert each twice via `record_data_gap()`
    - Assert: count per composite key is always 1
    - **Property 7: data_gaps query ordering**
    - Insert gaps with random expected_timestamp values
    - Assert: `get_data_gaps()` result is sorted by expected_timestamp ascending
    - **Property 8: Invalid gap_type rejection**
    - Generate random strings excluding `{"missing_bar", "missing_session"}`
    - Assert: `ValueError` raised before any SQL execution
    - **Validates: Requirements 5.4, 5.5, 5.6, 9.5**
    - **Requirement Trace**: Req 5.4, 5.5, 5.6, 9.5
    - **Files Modified**: `tests/unit/data/historical/test_metadata_gaps.py`
    - **Dependencies**: Task 1.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_metadata_gaps.py -v -k "property_6 or property_7 or property_8"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_metadata_gaps.py -v -k "property_6 or property_7 or property_8"`
    - **Verify live:** N/A

  - [x]* 1.6 Write unit tests for `data_gaps` edge cases
    - Test `delete_data_gaps` removes all records for a contract
    - Test `record_data_gaps_batch` commits once after all inserts (batch commit pattern)
    - Test `record_data_gap` does not auto-commit (caller controls transaction)
    - Test database error propagation (Req 5.4 second clause — locked DB raises immediately)
    - Test empty result from `get_data_gaps` returns empty list
    - Test full delete-then-reinsert cycle: insert N records → `delete_data_gaps()` → insert M new records → verify exactly M records exist (atomicity of idempotent re-run pattern)
    - **Requirement Trace**: Req 5.4, 5.5
    - **Files Modified**: `tests/unit/data/historical/test_metadata_gaps.py`
    - **Dependencies**: Task 1.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_metadata_gaps.py -v -k "data_gaps and not property"` passes 100%
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_metadata_gaps.py -v -k "data_gaps and not property"`
    - **Verify live:** N/A

  - [x] 1.7 Create `parse_trading_hours()` pure function in `src/data/historical/normalizer.py`
    - Implement module-level `parse_trading_hours(trading_hours_str: str, timezone_id: str) -> list[tuple[datetime, datetime]]`
    - Parse semicolon-delimited date segments with colon-separated time ranges
    - Handle `CLOSED` marker segments (produce zero tuples)
    - Merge overnight sessions spanning midnight into single session tuples (start on day N, end on day N+1)
    - Convert all local exchange times to UTC using provided `timezone_id` via `zoneinfo.ZoneInfo`
    - Return sorted list of `(start_utc, end_utc)` tuples where `start_utc < end_utc`
    - Return empty list on malformed input or invalid timezone — log `[SYSTEM.DATA] WARNING`
    - Stateless pure function: identical inputs always produce identical output
    - Use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}`
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 2.5, 2.6
    - **Files Modified**: `src/data/historical/normalizer.py`
    - **Dependencies**: None (leaf module — pure function, no internal dependencies)
    - **Testing Criteria**: `python -c "from src.data.historical.normalizer import parse_trading_hours; result = parse_trading_hours('20090507:0700-1830;20090508:CLOSED', 'US/Eastern'); assert len(result) == 1"`
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_schedule_parser.py -v`
    - **Verify live:** N/A

  - [x]* 1.8 Write property tests for parser correctness (Properties 1, 2)
    - **Property 1: Trading hours parser produces valid UTC session tuples**
    - Generate valid IBKR format strings with random dates, times, CLOSED markers, overnight ranges; pick from known IANA timezones
    - Assert: output sorted, start < end for every tuple, all datetimes are UTC-aware
    - Assert: CLOSED segments contribute zero tuples
    - Assert: overnight sessions (end < start in local) produce single tuple spanning two calendar days
    - **Property 2: Malformed parser input returns empty list**
    - Generate strings missing colons, invalid dates, random garbage; generate invalid timezone strings
    - Assert: output is empty list, no exception raised
    - **Validates: Requirements 2.1, 2.2, 2.3, 2.4, 2.5**
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 2.5
    - **Files Modified**: `tests/unit/data/historical/test_schedule_parser.py`
    - **Dependencies**: Task 1.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_schedule_parser.py -v -k "property_1 or property_2"` passes
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_schedule_parser.py -v -k "property_1 or property_2"`
    - **Verify live:** N/A

  - [x]* 1.9 Write unit tests for parser edge cases
    - Test overnight session merging (e.g., Futures "1800-2330" on day N + "0000-1700" on day N+1)
    - Test multiple CLOSED segments interspersed with valid sessions
    - Test single-day string with multiple comma-separated time ranges
    - Test empty string input returns empty list
    - Test None timezone_id returns empty list with WARNING log
    - Test US/Eastern DST transitions produce correct UTC boundaries
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4
    - **Files Modified**: `tests/unit/data/historical/test_schedule_parser.py`
    - **Dependencies**: Task 1.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_schedule_parser.py -v -k "not property"` passes 100%
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_schedule_parser.py -v -k "not property"`
    - **Verify live:** N/A

- [x] 2. Checkpoint — Layer 0 complete
  - **Verify:** `pytest tests/unit/data/historical/test_metadata_gaps.py tests/unit/data/historical/test_schedule_parser.py -v --tb=short`
  - **Lint:** `ruff check src/data/historical/metadata.py src/data/historical/normalizer.py`
  - **Format:** `ruff format --check src/data/historical/metadata.py src/data/historical/normalizer.py`

- [x] 3. Layer 1 — DataNormalizer core (gap detection, placeholder insertion, contiguity)
  - [x] 3.1 Define `NormalizationResult` frozen dataclass and `DataNormalizer.__init__`
    - Implement `NormalizationResult` as `@dataclass(frozen=True)` with fields: success (bool), gaps_detected (int), placeholders_inserted (int), error_message (str | None)
    - Implement `DataNormalizer.__init__(self, store: ParquetStore, metadata: MetadataIndex)`
    - Use composition: store injected ParquetStore and MetadataIndex as private attributes
    - Use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}`
    - Declare `__all__` with `"DataNormalizer"`, `"NormalizationResult"`, `"parse_trading_hours"`
    - **Requirement Trace**: Req 7.5, 7.6, 10.1
    - **Files Modified**: `src/data/historical/normalizer.py`
    - **Dependencies**: Tasks 1.1, 1.4 must be complete (MetadataIndex API), Task 1.7 must be complete (parser exists)
    - **Testing Criteria**: `python -c "from src.data.historical.normalizer import DataNormalizer, NormalizationResult; r = NormalizationResult(True, 0, 0)"`
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_normalizer.py -v -k "test_init or test_result"`
    - **Verify live:** N/A

  - [x] 3.2 Implement expected timestamp generation helper
    - Create private method `_generate_expected_timestamps(sessions, bar_size, df_min, df_max) -> pd.DatetimeIndex`
    - Use `BAR_PERIOD_SECONDS` constant from `src/core/const.py` for bar_size → seconds mapping (avoid fragile string parsing)
    - Compute `bar_period_seconds` from bar_size string via the constant (e.g., "5 mins" → 300s, "1 day" → one per session)
    - Generate timestamps at bar_period intervals within each session window from start_utc up to (not including) end_utc
    - Filter to only timestamps within the DataFrame's stored date range (df_min to df_max)
    - Return as sorted `pd.DatetimeIndex` (UTC-aware)
    - Handle "1 day" bar_size: one timestamp per trading day (session start)
    - **Requirement Trace**: Req 3.1, 3.2
    - **Files Modified**: `src/data/historical/normalizer.py`, `src/core/const.py`
    - **Dependencies**: Tasks 3.1, 1.7 must be complete (parser provides sessions)
    - **Testing Criteria**: Unit test verifies correct timestamp count for known session + bar_size combination
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_normalizer.py -v -k "expected_timestamps"`
    - **Verify live:** N/A

  - [x] 3.3 Implement structural gap detection and classification in `DataNormalizer.normalize()`
    - Look up trading schedule via `metadata.get_trading_schedule(symbol, sec_type, exchange, currency)` using the exchange and currency params passed to `normalize()`
    - Select session source based on sec_type: STK/OPT → always parse `liquid_hours`; FUT → check `use_rth` from download_state (default=1 → `liquid_hours`, if 0 → `trading_hours`)
    - Verify session source consistency with download metadata `use_rth` flag — if mismatch, log WARNING and skip gap detection
    - NEVER generate expected timestamps for pre/post-market or extended hours when sec_type is STK or OPT
    - Compute set difference: expected timestamps minus actual DataFrame index timestamps
    - Classify gaps: `missing_session` (ALL expected bars in a session absent), `missing_bar` (some bars present)
    - Delete existing `data_gaps` records for same (symbol, sec_type, bar_size) before writing new ones (idempotent re-run)
    - Write one record per missing bar timestamp for `missing_bar` gaps
    - Write one record per missing session for `missing_session` gaps (expected_timestamp = session's first bar)
    - Log INFO-level per-contract summary when gaps found (total count + classification breakdown) with `[SYSTEM.DATA]`
    - Log individual gap timestamps at DEBUG level with `[SYSTEM.DATA]`
    - Do NOT emit summary log when zero gaps detected
    - Skip gap detection entirely if trading schedule not found — log WARNING, continue
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 3.5, 3.7, 1.4, 9.5
    - **Files Modified**: `src/data/historical/normalizer.py`
    - **Dependencies**: Tasks 3.2, 1.4 must be complete (expected timestamps + data_gaps recording)
    - **Testing Criteria**: Unit test with known gaps verifies correct detection count and classification
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_normalizer.py -v -k "gap_detection"`
    - **Verify live:** N/A

  - [x]* 3.4 Write property test for gap detection correctness (Property 3)
    - **Property 3: Gap detection correctness**
    - Generate random sessions + bar_size, build DataFrames with random rows removed
    - Assert: detected gaps == set difference of expected minus actual timestamps
    - Assert: gaps where ALL expected bars in session absent classified as `missing_session`
    - Assert: gaps where some bars present classified as `missing_bar`
    - **Validates: Requirements 3.1, 3.2, 3.4**
    - **Requirement Trace**: Req 3.1, 3.2, 3.4
    - **Files Modified**: `tests/unit/data/historical/test_normalizer.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_normalizer.py -v -k "property_3"` passes
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_normalizer.py -v -k "property_3"`
    - **Verify live:** N/A

  - [x] 3.5 Implement forward-fill placeholder bar insertion with leading-gap skip
    - For each detected gap timestamp, insert placeholder bar: open = high = low = close = previous bar's close, volume = 0.0
    - Skip placeholder insertion for gaps before first actual bar (no preceding bar available) — log `[SYSTEM.DATA] WARNING` with symbol, bar_size, and count of skipped timestamps
    - Do NOT add a `synthetic` column (ParquetStore enforces exactly 5 canonical columns)
    - Do NOT modify existing non-placeholder bars — all original OHLCV values preserved unchanged
    - Handle idempotency: existing placeholders (volume=0.0, OHLC == prev close) not duplicated
    - Do NOT use interpolation, averaging, or any method other than forward-fill
    - Skip entire insertion when zero gaps detected (Req 4.9)
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5, 4.9, 9.2, 9.3
    - **Files Modified**: `src/data/historical/normalizer.py`
    - **Dependencies**: Task 3.3 must be complete (gap detection identifies where to insert)
    - **Testing Criteria**: Unit test verifies placeholder OHLC equals prev close and volume equals 0.0
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_normalizer.py -v -k "placeholder"`
    - **Verify live:** N/A

  - [x]* 3.6 Write property tests for placeholder construction and original bar preservation (Properties 5, 11)
    - **Property 5: Placeholder bars use forward-fill construction**
    - Generate DataFrames with gaps preceded by known bars
    - Assert: each placeholder OHLC == immediately preceding bar's close, volume == 0.0
    - **Property 11: Original bars preserved unchanged**
    - Generate DataFrames, normalize
    - Assert: all original index timestamps retain exact open, high, low, close, volume values
    - Assert: no original bar removed, reordered, or altered
    - **Validates: Requirements 4.2, 4.4, 9.3**
    - **Requirement Trace**: Req 4.2, 4.4, 9.3
    - **Files Modified**: `tests/unit/data/historical/test_normalizer.py`
    - **Dependencies**: Task 3.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_normalizer.py -v -k "property_5 or property_11"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_normalizer.py -v -k "property_5 or property_11"`
    - **Verify live:** N/A

  - [x] 3.7 Implement contiguity verification and atomic Parquet write
    - After placeholder insertion, verify resulting DataFrame has contiguous DatetimeIndex (no missing expected timestamps within first-to-last actual bar range)
    - If contiguity fails: do NOT write to disk, log `[SYSTEM.DATA] ERROR` with symbol, bar_size, and count of remaining gaps, raise `RuntimeError`
    - If contiguity passes and gaps were filled: write via `ParquetStore.write()` (atomic write-and-swap via `os.replace()`)
    - If no gaps were detected: leave existing Parquet file unmodified, do NOT perform a rewrite (Req 4.9)
    - Ensure second normalize() produces identical output (idempotency — Req 9.1, 9.4)
    - Return populated `NormalizationResult` with success status, gap count, placeholders inserted
    - **Requirement Trace**: Req 4.6, 4.7, 4.8, 4.9, 9.1, 9.4
    - **Files Modified**: `src/data/historical/normalizer.py`
    - **Dependencies**: Task 3.5 must be complete (insertion complete before verification)
    - **Testing Criteria**: Unit test verifies RuntimeError raised on contiguity failure; no write when no gaps
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_normalizer.py -v -k "contiguity or write"`
    - **Verify live:** N/A

  - [x]* 3.8 Write property tests for contiguous index and normalization idempotency (Properties 4, 10)
    - **Property 4: Normalization produces contiguous index**
    - Generate DataFrames with random gaps within trading sessions
    - Assert: post-normalization index has no missing expected timestamps within first-to-last range
    - **Property 10: Normalization idempotency**
    - Generate random DataFrames with gaps, normalize twice consecutively
    - Assert: second output identical row count, index values, and OHLCV cell values as first output
    - **Validates: Requirements 4.1, 4.7, 9.1, 9.2, 9.4**
    - **Requirement Trace**: Req 4.1, 4.7, 9.1, 9.2, 9.4
    - **Files Modified**: `tests/unit/data/historical/test_normalizer.py`
    - **Dependencies**: Task 3.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_normalizer.py -v -k "property_4 or property_10"` passes
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_normalizer.py -v -k "property_4 or property_10"`
    - **Verify live:** N/A

  - [x]* 3.9 Write unit tests for normalizer edge cases
    - Test normalize with no Parquet data returns success with 0 gaps (Req 8.4)
    - Test normalize with no trading schedule skips gap detection, logs WARNING (Req 1.4)
    - Test contiguity failure raises RuntimeError without writing to disk (Req 4.8)
    - Test no write when no gaps detected — ParquetStore.write() not called (Req 4.9)
    - Test leading gaps skipped with WARNING log including symbol, bar_size, and skip count (Req 4.3)
    - **Requirement Trace**: Req 1.4, 4.3, 4.8, 4.9, 8.4
    - **Files Modified**: `tests/unit/data/historical/test_normalizer.py`
    - **Dependencies**: Task 3.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_normalizer.py -v -k "edge"` passes 100%
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_normalizer.py -v -k "edge"`
    - **Verify live:** N/A

- [x] 4. Checkpoint — Layer 1 complete
  - **Verify:** `pytest tests/unit/data/historical/test_normalizer.py -v --tb=short`
  - **Lint:** `ruff check src/data/historical/normalizer.py`
  - **Format:** `ruff format --check src/data/historical/normalizer.py`

- [x] 5. Layer 2 — download_service.py integration
  - [x] 5.1 Persist `tradingHours`, `liquidHours`, `timezone_id` during download loop
    - In `download_service.py`, after fetching ContractDetails for each contract, call `metadata.upsert_trading_schedule()` with tradingHours, liquidHours, and timeZoneId strings
    - Call `ResearchClient.req_contract_details()` (or use the ContractDetails already fetched by the resolver during contract resolution) to obtain `tradingHours`, `liquidHours`, and `timeZoneId` strings for each contract before the download loop begins
    - If ContractDetails is already available from the resolver's contract validation step (Feature 2.3), pass it through rather than re-fetching to avoid redundant network calls
    - Store empty/None values as SQL NULL with `[SYSTEM.DATA] WARNING` log identifying the contract and missing field (Req 1.2)
    - Record the `useRTH` flag (0 or 1) used for each contract download in the MetadataIndex `download_state` table (new column or existing field) so the normalizer can verify session boundary consistency
    - Overwrite any previously stored values for the same (symbol, sec_type, exchange, currency) key
    - No network calls during normalization — schedule is pre-persisted at download time
    - **Requirement Trace**: Req 1.1, 1.2, 1.5
    - **Files Modified**: `src/data/historical/download_service.py`
    - **Dependencies**: Task 1.1 must be complete (trading_schedule API exists)
    - **Testing Criteria**: Mock ContractDetails → verify `upsert_trading_schedule` called with correct parameters
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_download_service_normalization.py -v -k "trading_schedule"`
    - **Verify live:** N/A

  - [x] 5.2 Invoke `DataNormalizer` after successful Parquet write in download loop
    - After ParquetStore.write() and MetadataIndex update complete, invoke `normalizer.normalize(symbol, sec_type, exchange, currency, bar_size)` for contracts with status "success" or "partial"
    - Do NOT invoke normalizer for contracts with status "failed" or "skipped"
    - Catch any exception from normalizer: log `[SYSTEM.DATA] WARNING` with symbol, sec_type, bar_size, exception message, continue batch (non-fatal)
    - Check `NormalizationResult` for failure status even without exception — log WARNING if result indicates failure
    - Include normalization outcome (success/failure + error message) in per-contract progress callback result
    - Normalizer accepts same (symbol, sec_type, exchange, currency, bar_size) parameters as ParquetStore/MetadataIndex
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6
    - **Files Modified**: `src/data/historical/download_service.py`
    - **Dependencies**: Tasks 3.7, 5.1 must be complete (normalize() fully operational + schedule persisted)
    - **Testing Criteria**: Mock normalizer → verify called on success/partial, NOT called on failed/skipped
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_download_service_normalization.py -v -k "post_download"`
    - **Verify live:** N/A

  - [x]* 5.3 Write unit tests for download_service normalization integration
    - Test download_service calls normalizer on success/partial status (Req 7.1)
    - Test download_service skips normalizer on failed/skipped status (Req 7.2)
    - Test normalizer exception is caught, logged as WARNING, batch continues (Req 7.3)
    - Test NormalizationResult failure without exception logged as WARNING (Req 7.6)
    - Test trading schedule persisted during download loop (Req 1.1)
    - **Requirement Trace**: Req 1.1, 7.1, 7.2, 7.3, 7.6
    - **Files Modified**: `tests/unit/data/historical/test_download_service_normalization.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_download_service_normalization.py -v` passes 100%
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_download_service_normalization.py -v`
    - **Verify live:** N/A

- [x] 6. Checkpoint — Layer 2 complete
  - **Verify:** `pytest tests/unit/data/historical/test_download_service_normalization.py -v --tb=short`
  - **Lint:** `ruff check src/data/historical/download_service.py`
  - **Format:** `ruff format --check src/data/historical/download_service.py`

- [x] 7. Layer 3 — CLI entry point (`research.py normalize` subcommand)
  - [x] 7.1 Add `normalize` subcommand to `research.py` with argument parsing and batch execution
    - Add `normalize` subcommand to existing argument parser with args: `--symbols` (comma-separated, required), `--bar-size` (IBKR bar size string, required), `--sec-type` (default "STK"), `--exchange` (IBKR exchange string, default "SMART"), `--currency` (ISO 4217 currency code, default "USD"), `--start` (optional, YYYYMMDD), `--end` (optional, YYYYMMDD)
    - Validate `--start` < `--end` if both provided — reject with ERROR log and exit code 1 if violated
    - If date range extends beyond stored data boundaries, normalize only intersection without error
    - For each symbol: read Parquet via `ParquetStore.read()`, invoke `DataNormalizer.normalize(symbol, sec_type, exchange, currency, bar_size)`, write back via `ParquetStore.write()`
    - Process each symbol independently — failure for one does not prevent processing of subsequent symbols
    - Log INFO-level completion summary per symbol: gaps detected + placeholders inserted
    - Exit code 0: all symbols succeeded or gracefully skipped (no data)
    - Exit code 1: one or more unrecoverable normalization errors, or `--start > --end`
    - If requested contract has no stored Parquet data: log WARNING, continue remaining symbols
    - No TWS connection required (fully offline using locally stored trading schedules)
    - Use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}`
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 3.7 must be complete (normalize() operational)
    - **Testing Criteria**: `python research.py normalize --help` shows normalize subcommand args
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_cli_normalize.py -v`
    - **Verify live:** N/A

  - [x]* 7.2 Write unit tests for CLI normalize subcommand
    - Test argument parsing correctness — all args produce correct namespace (Req 8.1)
    - Test `--start` after `--end` exits with code 1 and ERROR log (Req 8.6)
    - Test missing Parquet data logs WARNING and continues remaining symbols (Req 8.4)
    - Test multiple symbols processed independently — failure isolation (Req 8.5)
    - Test date range intersection with stored data boundaries (Req 8.6 second clause)
    - Test exit code 0 when all symbols succeed or are gracefully skipped
    - Test exit code 1 when one or more unrecoverable errors occur
    - **Requirement Trace**: Req 8.1, 8.4, 8.5, 8.6
    - **Files Modified**: `tests/unit/data/historical/test_cli_normalize.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_cli_normalize.py -v` passes 100%
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_cli_normalize.py -v`
    - **Verify live:** N/A

- [x] 8. Checkpoint — Layer 3 complete
  - **Verify:** `pytest tests/unit/data/historical/test_cli_normalize.py -v --tb=short`
  - **Lint:** `ruff check research.py`
  - **Format:** `ruff format --check research.py`

- [x] 9. Layer 4 — Package wiring
  - [x] 9.1 Update `src/data/historical/__init__.py` exports
    - Add imports for `DataNormalizer`, `NormalizationResult`, `parse_trading_hours`
    - Update `__all__` list with new public symbols (maintain alphabetical order)
    - Verify no forbidden imports from `src/live/` or `src/backtest/`
    - **Requirement Trace**: Req 7.5, NFR-5
    - **Files Modified**: `src/data/historical/__init__.py`
    - **Dependencies**: Tasks 3.1, 1.7 must be complete
    - **Testing Criteria**: `python -c "from src.data.historical import DataNormalizer, NormalizationResult, parse_trading_hours"`
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_historical_package_init.py -v`
    - **Verify live:** N/A

  - [x]* 9.2 Write import smoke test for updated package API
    - Verify all new symbols are importable from `src.data.historical`
    - Verify `__all__` matches actual public API (alphabetically sorted)
    - Verify no forbidden imports from `src/live/` or `src/backtest/`
    - **Requirement Trace**: NFR-5
    - **Files Modified**: `tests/unit/data/historical/test_historical_package_init.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_historical_package_init.py -v` passes 100%
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_historical_package_init.py -v`
    - **Verify live:** N/A

- [x] 10. Checkpoint — Layer 4 complete
  - **Verify:** `pytest tests/unit/data/historical/test_historical_package_init.py -v --tb=short`
  - **Lint:** `ruff check src/data/historical/__init__.py`
  - **Format:** `ruff format --check src/data/historical/__init__.py`

- [x] 11. Layer 5 — Integration tests
  - [x]* 11.1 End-to-end normalization pipeline integration test
    - Store synthetic data with known gaps via ParquetStore → normalize → read back
    - Verify contiguous DatetimeIndex after normalization
    - Verify placeholder bar values (OHLC = prev close, volume = 0.0)
    - Verify gap records written to `data_gaps` table with correct types
    - Verify idempotent re-run produces identical result
    - Mark with `@pytest.mark.integration`
    - **Requirement Trace**: Req 3, 4, 5, 9
    - **Files Modified**: `tests/integration/data_pipeline/test_normalization_pipeline.py`
    - **Dependencies**: Tasks 3.7, 1.4 must be complete
    - **Testing Criteria**: `pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "end_to_end"` passes
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "end_to_end"`
    - **Verify live:** N/A

  - [x]* 11.2 Post-download normalization flow integration test
    - Mock download service flow → verify trading schedule persisted to MetadataIndex
    - Verify normalizer invoked after Parquet write with correct parameters
    - Verify normalization result propagated via progress callback
    - Mark with `@pytest.mark.integration`
    - **Requirement Trace**: Req 1, 7
    - **Files Modified**: `tests/integration/data_pipeline/test_normalization_pipeline.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "post_download"` passes
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "post_download"`
    - **Verify live:** N/A

  - [x]* 11.3 CLI normalize integration test
    - Invoke `research.py normalize` via subprocess with test fixtures (pre-populated Parquet + MetadataIndex)
    - Verify exit code 0 on successful normalization
    - Verify Parquet file modified with contiguous index
    - Verify gap records in MetadataIndex database
    - Verify exit code 1 when --start > --end
    - Mark with `@pytest.mark.integration`
    - **Requirement Trace**: Req 8
    - **Files Modified**: `tests/integration/data_pipeline/test_normalization_pipeline.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "cli_normalize"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "cli_normalize"`
    - **Verify live:** N/A

  - [x]* 11.4 Performance benchmark test for NFR-1 compliance
    - Generate a synthetic 500,000-row DataFrame (5 years of 5-minute bars) with ~5% randomly removed bars
    - Store via ParquetStore, set up trading_schedule in MetadataIndex
    - Time `DataNormalizer.normalize()` execution via `time.perf_counter()`
    - Assert: total normalization time < 10 seconds on test hardware
    - Mark with `@pytest.mark.integration` and `@pytest.mark.slow`
    - **Requirement Trace**: NFR-1
    - **Files Modified**: `tests/integration/data_pipeline/test_normalization_pipeline.py`
    - **Dependencies**: Task 3.7 must be complete
    - **Testing Criteria**: `pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "performance"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/integration/data_pipeline/test_normalization_pipeline.py -v -k "performance"`
    - **Verify live:** N/A

  - [x] 11.5 Live connection integration test — full download → normalize pipeline with persistent output
    - Download 1 week of AAPL 5-min bars via live TWS paper connection (same pattern as `test_live_download.py` Test 7)
    - Verify `trading_schedule` table populated with `tradingHours`, `liquidHours`, and `timeZoneId` from ContractDetails
    - Run `DataNormalizer.normalize()` on the freshly downloaded data
    - Write all outputs to a PERSISTENT directory (`data/verification_normalization/`) that survives after the test session for manual inspection
    - Print human-readable summary to stdout via `capsys.disabled()` block containing:
      - Download status and bar count
      - Trading schedule string preview (first 80 chars)
      - Pre-normalization DataFrame shape and date range
      - Gaps detected (count and classification breakdown)
      - Placeholders inserted count
      - Post-normalization DataFrame shape (must equal pre + placeholders)
      - Contiguity verification result (PASS/FAIL)
      - Parquet filename and file size on disk
      - MetadataIndex data_gaps table row count for this contract
    - Assert: NormalizationResult.success == True
    - Assert: for AAPL (STK), normalizer used `liquidHours` for session boundaries (no pre/post-market placeholders generated)
    - Assert: no placeholder bars exist at timestamps outside 09:30-16:00 US/Eastern on any trading day
    - Assert: post-normalization DataFrame has contiguous UTC DatetimeIndex (no missing expected timestamps)
    - Assert: all placeholder bars have volume == 0.0 and OHLC == preceding bar's close
    - Assert: all original (non-placeholder) bars remain unchanged after normalization
    - Assert: data_gaps records written to MetadataIndex match the gaps detected count
    - Assert: trading_schedule record exists with non-empty tradingHours and liquidHours
    - Mark with `@pytest.mark.live_connection` (auto-skipped unless `--run-live` or `IBKR_LIVE_TESTS=1`)
    - Use `_load_ibkr_config()` pattern from existing live tests (read only ibkr section to avoid env-var issues)
    - Provide instructions in test docstring for running and inspecting results:
      ```
      Running:
          pytest tests/integration/data/historical/test_live_normalization.py -m live_connection --run-live -v -s

      Inspecting results after run:
          dir data\verification_normalization\historical\stk\AAPL\5mins
          python -c "import pandas as pd; df = pd.read_parquet('data/verification_normalization/historical/stk/AAPL/5mins'); print(f'Shape: {df.shape}'); print(df.tail(10))"
          python -c "import sqlite3; conn = sqlite3.connect('data/verification_normalization/metadata.sqlite'); print(conn.execute('SELECT COUNT(*) FROM data_gaps').fetchone()); print(conn.execute('SELECT * FROM trading_schedule').fetchall())"
      ```
    - **Requirement Trace**: Req 1.1, 2.1, 3.1, 4.1, 6.1, 7.1, NFR-4, NFR-6
    - **Files Modified**: `tests/integration/data/historical/test_live_normalization.py`
    - **Dependencies**: Tasks 3.7, 5.1, 5.2 must be complete (full pipeline operational)
    - **Testing Criteria**: `pytest tests/integration/data/historical/test_live_normalization.py -m live_connection --run-live -v -s` passes with TWS paper running
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/integration/data/historical/ -v` (live tests auto-skipped without --run-live)
    - **Verify live:** `pytest tests/integration/data/historical/test_live_normalization.py -m live_connection --run-live -v -s`

- [x] 12. Final Checkpoint — All tests pass
  - **Verify:** `pytest tests/unit/data/historical/test_metadata_gaps.py tests/unit/data/historical/test_schedule_parser.py tests/unit/data/historical/test_normalizer.py tests/unit/data/historical/test_download_service_normalization.py tests/unit/data/historical/test_cli_normalize.py tests/integration/data_pipeline/test_normalization_pipeline.py tests/integration/data/historical/test_live_normalization.py -v --tb=short`
  - **Lint:** `ruff check src/data/historical/normalizer.py src/data/historical/metadata.py src/data/historical/download_service.py src/data/historical/__init__.py research.py`
  - **Format:** `ruff format --check src/data/historical/normalizer.py src/data/historical/metadata.py src/data/historical/download_service.py src/data/historical/__init__.py research.py`
  - **Import boundaries:** `lint-imports`
  - **Note:** `tests/integration/data/historical/test_live_normalization.py` requires `--run-live` flag and active TWS paper connection

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation before progression
- Property tests validate universal correctness properties from the design document (Properties 1–11)
- Property tests use Hypothesis with `@settings(max_examples=100)` minimum
- Unit tests validate specific examples and edge cases
- All timestamps in tests must use UTC-aware datetimes
- ParquetStore and MetadataIndex are injected via constructor (composition pattern)
- Logging uses `[SYSTEM.DATA]` domain tag throughout with `extra={"domain": "[SYSTEM.DATA]"}`
- No `print()` statements anywhere — structured logging only
- All SQL uses parameterised queries (placeholder `?`) — no string interpolation
- `pathlib.Path` for all file path construction
- No imports from `src/live/` or `src/backtest/` permitted in any new module
- The dependency chain is strictly leaf-first: metadata schema → parser → normalizer core → download_service → CLI → package wiring → integration tests
- Integration tests (Task 11.3) use subprocess invocation of `research.py normalize` — no live TWS required
- Live integration test (Task 11.5) writes to `data/verification_normalization/` for manual inspection after test run. This directory is gitignored.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.7"] },
    { "id": 1, "tasks": ["1.2", "1.3", "1.4", "1.8", "1.9"] },
    { "id": 2, "tasks": ["1.5", "1.6", "3.1"] },
    { "id": 3, "tasks": ["3.2"] },
    { "id": 4, "tasks": ["3.3"] },
    { "id": 5, "tasks": ["3.4", "3.5"] },
    { "id": 6, "tasks": ["3.6", "3.7", "5.1"] },
    { "id": 7, "tasks": ["3.8", "3.9", "5.2"] },
    { "id": 8, "tasks": ["5.3", "7.1", "9.1"] },
    { "id": 9, "tasks": ["7.2", "9.2"] },
    { "id": 10, "tasks": ["11.1", "11.2", "11.3", "11.4", "11.5"] }
  ]
}
```

# Implementation Plan: Historical Data Downloader

## Overview

Leaf-first implementation of the Historical Data Downloader pipeline. Tasks proceed from zero-dependency foundation modules (constants, Pydantic models) through storage layer (MetadataIndex, ParquetStore), to the orchestration layer (HistoricalDownloader), and finally test infrastructure and package wiring. Every task includes dual verification commands (offline + live integration). Property-based tests validate universal correctness guarantees from the design document.

## Tasks

- [x] 1. Foundation Layer — Constants and Data Models (zero dependencies)
  - [x] 1.1 Add IBKR duration/bar-size constants to `src/core/const.py`
    - Add `MAX_DURATION_MAP`, `DURATION_STR_MAP`, and `VALID_BAR_SIZES` to the existing constants module
    - Use `typing.Final` annotations and `frozenset` for the closed bar-size set
    - All values per the Duration/BarSize compatibility matrix in the design document
    - **Requirement Trace**: Req 3.3, 2.1
    - **Files Modified**: `src/core/const.py`
    - **Dependencies**: None (leaf module, zero internal dependencies)
    - **Testing Criteria**: `python -c "from src.core.const import MAX_DURATION_MAP, DURATION_STR_MAP, VALID_BAR_SIZES; assert len(VALID_BAR_SIZES) == 12"`
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_models.py -v -k "bar_size or duration"`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x] 1.2 Create Pydantic contract models in `src/data/historical/models.py`
    - Implement `EquitySpec`, `OptionSpec`, `FutureSpec` Pydantic models with strict mode
    - Implement discriminated union `ContractSpec` using `Annotated[..., Field(discriminator="sec_type")]`
    - Implement `ContractResult` and `BatchResult` Pydantic models
    - Add `_UNSAFE_PATTERN` regex for symbol sanitization with `field_validator`
    - Use `Literal` types for `sec_type`, `right`, and bar size validation
    - OptionSpec strike uses `Field(ge=0.01, le=99999.99)` — no sub-penny fractions allowed
    - Add `allow_expired: bool = True` field to OptionSpec and FutureSpec for context-aware expiry validation
    - Add `@field_validator("last_trade_date")` that parses YYYYMM/YYYYMMDD, logs INFO for past dates when `allow_expired=True`, raises ValidationError when `allow_expired=False`
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.9
    - **Files Modified**: `src/data/historical/models.py`
    - **Dependencies**: Task 1.1 must be complete (imports VALID_BAR_SIZES from const.py)
    - **Testing Criteria**: `python -c "from src.data.historical.models import ContractSpec, EquitySpec, BatchResult"`
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_models.py -v`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 1.3 Write unit tests for constants and models (`tests/unit/data/historical/test_models.py`)
    - Create `tests/unit/data/historical/__init__.py`
    - Test valid EquitySpec, OptionSpec, FutureSpec construction
    - Test ValidationError on invalid symbol characters (path separators, null bytes, OS-reserved)
    - Test ValidationError on invalid bar_size values
    - Test discriminated union dispatching by `sec_type`
    - Test edge cases: empty symbol, max-length symbol, boundary strike values (0.01, 99999.99)
    - Test currency must be exactly 3 uppercase letters
    - Test lastTradeDateOrContractMonth format validation (YYYYMM and YYYYMMDD)
    - **Requirement Trace**: Req 1.4, 1.5, 1.6, 1.7, 1.8, 1.9
    - **Files Modified**: `tests/unit/data/historical/__init__.py`, `tests/unit/data/historical/test_models.py`
    - **Dependencies**: Tasks 1.1 and 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_models.py -v` passes 100%
    - **Estimated Complexity**: Medium

  - [x]* 1.4 Write property test for contract construction correctness
    - **Property 1: Contract construction correctness**
    - **Property 3: ContractSpec discriminated union validation**
    - Use `hypothesis` with `st.builds()` to generate random valid ContractSpec instances
    - Verify all fields are correctly propagated and typed
    - Verify invalid inputs always raise ValidationError (never silently pass)
    - **Validates: Requirements 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.8, 1.9**
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.8, 1.9
    - **Files Modified**: `tests/unit/data/historical/test_models.py`
    - **Dependencies**: Tasks 1.1 and 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_models.py -v -k "property"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_models.py -v -k "property"`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 1.5 Write property test for symbol sanitization rejection
    - **Property 2: Symbol sanitization rejection**
    - Use `hypothesis` to generate strings containing at least one unsafe character (`/`, `\\`, `\x00`, `<`, `>`, `:`, `"`, `|`, `?`, `*`)
    - Assert ValidationError is raised for every such string used as a symbol
    - **Validates: Requirements 1.7**
    - **Requirement Trace**: Req 1.7
    - **Files Modified**: `tests/unit/data/historical/test_models.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_models.py -v -k "sanitization"` passes
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_models.py -v -k "sanitization"`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

- [x] 2. Checkpoint — Foundation layer complete
  - Ensure all tests pass, ask the user if questions arise.
  - **Verify offline:** `pytest tests/unit/data/historical/test_models.py -v`
  - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`
  - **Lint:** `ruff check src/core/const.py src/data/historical/models.py`
  - **Format:** `ruff format --check src/core/const.py src/data/historical/models.py`

- [x] 3. Storage Layer — MetadataIndex (depends on models + const)
  - [x] 3.1 Implement `src/data/historical/metadata.py` — MetadataIndex class
    - Constructor accepts `db_path: Path`, validates absolute path (ValueError on relative), creates SQLite DB if not present
    - Apply `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL` on connection
    - Create `download_state`, `download_gaps`, and `contract_status` tables with `CREATE TABLE IF NOT EXISTS`
    - The `download_gaps` table must include `exchange TEXT NOT NULL` and `currency TEXT NOT NULL` columns for full ContractKey traceability
    - Implement `get_last_downloaded()` — parameterized SELECT returning `datetime | None`
    - Implement `update_last_downloaded()` — UPSERT with `?`-binding (no f-strings)
    - Implement `record_gap()` — INSERT into `download_gaps` with reason enum
    - Implement `get_active_status()` and `set_active_status()` — query/update `contract_status`
    - Implement `close()` — close the SQLite connection
    - Use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}`
    - **Requirement Trace**: Req 4.1, 4.3, 4.5, 4.6, 4.7, 8.1, 8.2, 8.3, 10.5, 12.1, 12.2, 13.3
    - **Files Modified**: `src/data/historical/metadata.py`
    - **Dependencies**: None (standalone SQLite module)
    - **Testing Criteria**: `python -c "from src.data.historical.metadata import MetadataIndex"`
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_metadata.py -v`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 3.2 Write unit tests for MetadataIndex (`tests/unit/data/historical/test_metadata.py`)
    - Test round-trip: write timestamp → read timestamp → assert equal
    - Test UPSERT behavior: update existing key → verify latest value returned
    - Test `record_gap()` inserts and retrieval via SQL query
    - Test `get_active_status()` default (True when first seen via implicit behavior)
    - Test `set_active_status()` transitions active → inactive and back
    - Test WAL journal mode is active after connection (`PRAGMA journal_mode` query)
    - Test parameterized queries: verify no SQL injection surface by inserting symbols with SQL metacharacters
    - Test ValueError raised on relative path construction
    - Use `tmp_path` fixture for ephemeral SQLite files
    - **Requirement Trace**: Req 4.1, 4.3, 4.5, 4.6, 4.7, 8.1, 8.2
    - **Files Modified**: `tests/unit/data/historical/test_metadata.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_metadata.py -v` passes 100%
    - **Estimated Complexity**: Medium

  - [x]* 3.3 Write property test for MetadataIndex state persistence round-trip
    - **Property 7: MetadataIndex state persistence round-trip**
    - Use `hypothesis` to generate random ContractKey tuples and timestamps
    - Assert `update_last_downloaded()` → `get_last_downloaded()` returns identical value
    - **Validates: Requirements 4.1**
    - **Requirement Trace**: Req 4.1
    - **Files Modified**: `tests/unit/data/historical/test_metadata.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_metadata.py -v -k "property"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_metadata.py -v -k "property"`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

- [x] 4. Storage Layer — ParquetStore (depends on models + const)
  - [x] 4.1 Implement `src/data/historical/parquet_store.py` — ParquetStore class
    - Constructor accepts `storage_root: Path`, validates absolute path (ValueError on relative)
    - Implement `_resolve_dir()` — builds `{root}/historical/{sec_type}/{symbol}/{bar_size}/` path
    - Implement `_validate_schema()` — checks exactly 6 canonical columns, correct dtypes (DatetimeIndex UTC, float64 OHLCV). Raises descriptive exception on failure.
    - Implement `_compact_bar_size()` — converts "5 mins" → "5mins", "1 day" → "1day" (strip spaces)
    - Implement `_build_filename()` — `{symbol}_{barsize}_{YYYYMMDD_HHMMSS_start}_{YYYYMMDD_HHMMSS_end}.parquet` format
    - Implement `_find_existing_file()` — glob for existing Parquet in target directory
    - Implement `write()` — validate schema, create directory (propagate permission errors), write Parquet with snappy compression to temp file (`{filename}.parquet.tmp` in same directory), atomic `os.replace()` to final path
    - Implement `read()` — find existing file, read Parquet, return DataFrame or None
    - Implement `get_existing_range()` — read min/max timestamps from existing file metadata
    - Append logic: read existing → concat → deduplicate by timestamp keeping last → sort ascending → write with updated filename
    - Use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}`
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, 6.1, 6.4, 6.5, 10.2, 10.4, 12.1, 12.2, 13.2
    - **Files Modified**: `src/data/historical/parquet_store.py`
    - **Dependencies**: Task 1.1 must be complete (uses compact bar size notation)
    - **Testing Criteria**: `python -c "from src.data.historical.parquet_store import ParquetStore"`
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_parquet_store.py -v`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 4.2 Write unit tests for ParquetStore (`tests/unit/data/historical/test_parquet_store.py`)
    - Test `write()` creates correct directory structure and file with expected name
    - Test filename format matches `{symbol}_{barsize}_{start}_{end}.parquet` pattern
    - Test `read()` returns None for non-existent symbol
    - Test `read()` returns correct DataFrame for existing file (round-trip equality)
    - Test append deduplicates overlapping timestamps (keeps last occurrence)
    - Test append produces sorted result (ascending timestamps)
    - Test append renames file to reflect updated start/end timestamps
    - Test single-file invariant: after multiple writes, only one `.parquet` file exists in directory
    - Test `_validate_schema()` rejects DataFrame with missing columns
    - Test `_validate_schema()` rejects DataFrame with extra columns
    - Test `_validate_schema()` rejects DataFrame with wrong dtypes (int instead of float64)
    - Test constructor raises ValueError on relative path
    - Test directory creation failure propagates OSError
    - Use `tmp_path` fixture for ephemeral storage
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, 10.2
    - **Files Modified**: `tests/unit/data/historical/test_parquet_store.py`
    - **Dependencies**: Task 4.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_parquet_store.py -v` passes 100%
    - **Estimated Complexity**: High

  - [x]* 4.3 Write property test for ParquetStore single-file invariant
    - **Property 8: ParquetStore single-file invariant**
    - Use `hypothesis` to generate sequences of write operations to same (symbol, asset_class, bar_size)
    - Assert exactly one Parquet file exists in target directory after each operation
    - Assert filename timestamps match first/last row of stored data
    - **Validates: Requirements 5.1, 5.2, 5.4**
    - **Requirement Trace**: Req 5.1, 5.2, 5.4
    - **Files Modified**: `tests/unit/data/historical/test_parquet_store.py`
    - **Dependencies**: Task 4.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_parquet_store.py -v -k "single_file"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_parquet_store.py -v -k "single_file"`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 4.4 Write property test for ParquetStore append deduplication
    - **Property 9: ParquetStore append produces deduplicated sorted result**
    - Use `hypothesis` to generate existing DataFrames and new DataFrames with overlapping timestamps
    - Assert merged result contains all unique timestamps, sorted ascending, newer data retained for duplicates
    - **Validates: Requirements 5.3**
    - **Requirement Trace**: Req 5.3
    - **Files Modified**: `tests/unit/data/historical/test_parquet_store.py`
    - **Dependencies**: Task 4.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_parquet_store.py -v -k "append_dedup"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_parquet_store.py -v -k "append_dedup"`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 4.5 Write property test for schema validation rejection
    - **Property 10: Schema validation rejects non-canonical DataFrames**
    - Use `hypothesis` to generate DataFrames missing columns, with extra columns, or wrong dtypes
    - Assert `_validate_schema()` raises an exception and no file is written
    - **Validates: Requirements 5.8, 5.9**
    - **Requirement Trace**: Req 5.8, 5.9
    - **Files Modified**: `tests/unit/data/historical/test_parquet_store.py`
    - **Dependencies**: Task 4.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_parquet_store.py -v -k "schema_reject"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_parquet_store.py -v -k "schema_reject"`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

- [x] 5. Checkpoint — Storage layer complete
  - Ensure all tests pass, ask the user if questions arise.
  - **Verify offline:** `pytest tests/unit/data/historical/ -v`
  - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`
  - **Lint:** `ruff check src/data/historical/metadata.py src/data/historical/parquet_store.py`
  - **Format:** `ruff format --check src/data/historical/metadata.py src/data/historical/parquet_store.py`

- [x] 6. Orchestration Layer — HistoricalDownloader (depends on all above)
  - [x] 6.1 Implement `src/data/historical/downloader.py` — HistoricalDownloader class
    - Constructor accepts `client: ResearchClient`, `store: ParquetStore`, `metadata: MetadataIndex`
    - Validate constructor dependencies (TypeError if None or wrong type)
    - Implement `_build_contract()` — converts ContractSpec → ibapi Contract object mapping all fields
    - Implement `_generate_chunks()` — segments (start, end, bar_size) into ChunkSpec list walking backwards in time
    - Implement `_execute_chunk()` — calls `client.fetch_historical_data()`, handles response/errors
    - Implement `_pace()` — `time.sleep(11)` with DEBUG logging including completed reqId
    - Implement `download()` — full single-contract download: resume check, chunking, fetching, merging, writing, metadata update
    - Implement `download_batch()` — iterate specs, call `download()` per contract, collect ContractResults into BatchResult. Empty list returns immediately with empty result.
    - Implement error handling: Error 162 (retry 2×, 60s wait), Error 321 (retry 3×, 30s wait), Error 354 (mark subscription_missing, skip), Error 366 (record gap, continue), unclassified (log WARNING, skip chunk), network exception (abort contract)
    - Implement resumability: check MetadataIndex for last_downloaded, adjust start date accordingly
    - Implement bar merge: concat chunks, deduplicate by timestamp (keep last), sort ascending
    - Use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}` at all levels
    - Use `formatDate=2` (Unix epoch) and `whatToShow="TRADES"` for all requests
    - **Requirement Trace**: Req 1.1–1.9, 2.1–2.8, 3.1–3.8, 4.1–4.4, 6.1–6.5, 7.1–7.8, 8.1–8.5, 9.1–9.5, 10.1–10.3, 11.1–11.6, 12.1–12.7, 13.1, 13.4, 13.5, 13.6
    - **Files Modified**: `src/data/historical/downloader.py`
    - **Dependencies**: Tasks 1.1, 1.2, 3.1, 4.1 must be complete
    - **Testing Criteria**: `python -c "from src.data.historical.downloader import HistoricalDownloader"`
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_downloader.py -v`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 6.2 Write unit tests for HistoricalDownloader (`tests/unit/data/historical/test_downloader.py`)
    - Test `_build_contract()` for STK — verify secType, symbol, exchange, primaryExchange, currency on ibapi Contract
    - Test `_build_contract()` for OPT — verify secType, symbol, exchange, currency, strike, right, lastTradeDateOrContractMonth, multiplier
    - Test `_build_contract()` for FUT — verify secType, symbol, exchange, currency, lastTradeDateOrContractMonth, multiplier
    - Test `_generate_chunks()` — verify no chunk exceeds MAX_DURATION_MAP for various bar sizes
    - Test `_generate_chunks()` — verify chunks cover full requested range with no gaps
    - Test error 162 handling: mock client raises, verify 60s sleep + retry once + skip
    - Test error 321 handling: mock client raises, verify 30s sleep + retry 3× + mark failed
    - Test error 354 handling: skip symbol, mark subscription_missing in metadata
    - Test error 366 handling: record gap in metadata, continue to next chunk
    - Test unclassified error: log WARNING, skip chunk, continue
    - Test network exception: abort contract, proceed to next in batch
    - Test resumability: mock existing metadata with timestamp, verify only new chunks requested
    - Test empty batch returns immediately with empty BatchResult (no downloads attempted)
    - Test pacing: mock `time.sleep`, verify 11s delay between successive calls
    - Test bar merge: overlapping timestamps deduplicated keeping last, sorted ascending
    - Test constructor rejects None dependencies (TypeError)
    - Test constructor rejects wrong-type dependencies (TypeError)
    - Use mock ResearchClient throughout (no live connection)
    - **Requirement Trace**: Req 2.1–2.8, 3.1–3.8, 7.1–7.8, 9.1–9.5, 13.5, 13.6, 14.2, 14.7
    - **Files Modified**: `tests/unit/data/historical/test_downloader.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_downloader.py -v` passes 100%
    - **Estimated Complexity**: High

  - [x]* 6.3 Write property test for chunk generation duration limits
    - **Property 4: Chunk generation respects duration limits**
    - Use `hypothesis` to generate random (start_date, end_date, bar_size) triples where start < end
    - Assert every generated chunk has duration ≤ MAX_DURATION_MAP[bar_size]
    - **Validates: Requirements 3.1, 3.3**
    - **Requirement Trace**: Req 3.1, 3.3
    - **Files Modified**: `tests/unit/data/historical/test_downloader.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_downloader.py -v -k "chunk_duration"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_downloader.py -v -k "chunk_duration"`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 6.4 Write property test for chunk coverage completeness
    - **Property 5: Chunks cover full requested date range**
    - Use `hypothesis` to generate random (start_date, end_date, bar_size) triples where start < end
    - Assert union of all chunk time ranges covers [start_date, end_date] with no uncovered intervals
    - **Validates: Requirements 3.2**
    - **Requirement Trace**: Req 3.2
    - **Files Modified**: `tests/unit/data/historical/test_downloader.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_downloader.py -v -k "chunk_coverage"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_downloader.py -v -k "chunk_coverage"`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 6.5 Write property test for bar merge sort and dedup
    - **Property 6: Bar merge produces sorted, deduplicated output**
    - Use `hypothesis` to generate multiple bar lists with controlled overlapping timestamps
    - Assert merged result is sorted ascending and contains no duplicate timestamps
    - Assert for duplicate timestamps, the bar from the latest-issued chunk is retained
    - **Validates: Requirements 3.5, 3.6**
    - **Requirement Trace**: Req 3.5, 3.6
    - **Files Modified**: `tests/unit/data/historical/test_downloader.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_downloader.py -v -k "bar_merge"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_downloader.py -v -k "bar_merge"`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 6.6 Write property test for batch resilience
    - **Property 11: Batch resilience — errors never abort processing**
    - Use `hypothesis` to generate batches of N specs (1–20) where K (0–N) raise various errors
    - Assert `download_batch()` returns BatchResult with exactly N ContractResult entries regardless of K failures
    - **Validates: Requirements 7.7, 9.3**
    - **Requirement Trace**: Req 7.7, 9.3
    - **Files Modified**: `tests/unit/data/historical/test_downloader.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_downloader.py -v -k "batch_resilience"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_downloader.py -v -k "batch_resilience"`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

- [x] 7. Checkpoint — Orchestration layer complete
  - Ensure all tests pass, ask the user if questions arise.
  - **Verify offline:** `pytest tests/unit/data/historical/ -v`
  - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`
  - **Lint:** `ruff check src/data/historical/downloader.py`
  - **Format:** `ruff format --check src/data/historical/downloader.py`

- [x] 8. Package Layer and Test Infrastructure
  - [x] 8.1 Create `src/data/historical/__init__.py` with `__all__` exports
    - Export `HistoricalDownloader`, `ParquetStore`, `MetadataIndex`, `ContractSpec`, `BatchResult`, `ContractResult`
    - Keep `__all__` alphabetically sorted
    - **Requirement Trace**: Req 13.1, 13.2, 13.3
    - **Files Modified**: `src/data/historical/__init__.py`
    - **Dependencies**: Tasks 1.2, 3.1, 4.1, 6.1 must be complete
    - **Testing Criteria**: `python -c "from src.data.historical import HistoricalDownloader, ParquetStore, MetadataIndex, ContractSpec, BatchResult, ContractResult"`
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/ -v`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x] 8.2 Modify `tests/conftest.py` — register `live_connection` marker and `--run-live` flag
    - Register `live_connection` as a custom pytest marker via `pytest.ini` or `conftest.py` to suppress unknown marker warnings
    - Add `--run-live` CLI flag via `pytest_addoption`
    - Implement `pytest_collection_modifyitems` hook to auto-skip tests marked `@pytest.mark.live_connection` unless `--run-live` flag is passed or `IBKR_LIVE_TESTS=1` env var is set
    - **Requirement Trace**: Req 14.3, 14.4, 14.5
    - **Files Modified**: `tests/conftest.py`
    - **Dependencies**: None (test infrastructure, independent)
    - **Testing Criteria**: `pytest tests/unit/data/historical/ -v` shows no marker warnings; `pytest tests/integration/data/historical/ -v` skips live tests without `--run-live`
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/ -v`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x] 8.3 Create live integration test scaffold (`tests/integration/data/historical/test_live_download.py`)
    - Create `tests/integration/data/historical/__init__.py`
    - Write one end-to-end test: download 1 day of AAPL daily bars via live TWS paper connection
    - Decorate with `@pytest.mark.live_connection`
    - Verify Parquet file is created with correct schema and canonical filename format
    - Verify MetadataIndex is updated with download timestamp
    - Verify pacing compliance (no error 162 received)
    - Verify round-trip: written data matches fetched data exactly
    - **Requirement Trace**: Req 14.3, 14.6, 14.8
    - **Files Modified**: `tests/integration/data/historical/__init__.py`, `tests/integration/data/historical/test_live_download.py`
    - **Dependencies**: Tasks 6.1, 8.1, 8.2 must be complete. Paper TWS/IB Gateway must be running on configured port.
    - **Testing Criteria**: `pytest tests/integration/data/historical/ -m live_connection --run-live -v` passes with paper TWS running
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/ -v` (live tests auto-skipped)
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

- [x] 9. Final Checkpoint — All tests pass
  - Ensure all tests pass, ask the user if questions arise.
  - **Verify offline:** `pytest tests/unit/data/historical/ -v --tb=short`
  - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`
  - **Type check:** `mypy src/data/historical/ --strict`
  - **Lint:** `ruff check src/data/historical/ tests/unit/data/historical/ tests/integration/data/historical/`
  - **Format:** `ruff format --check src/data/historical/ tests/unit/data/historical/ tests/integration/data/historical/`

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation before progression
- Property tests validate universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All verification sections include BOTH offline and live integration commands per Requirement 14.6
- The leaf-first ordering ensures no task depends on unbuilt code
- Mock `ResearchClient` is used for all offline tests — no TWS connection required
- No `print()` statements anywhere — all output via `logging` framework
- The dependency chain is strictly leaf-first: const.py → models.py → metadata.py + parquet_store.py → downloader.py → __init__.py → tests
- Integration tests (Task 8.3) MUST use a real TWS/IB Gateway paper connection — no mock TWS socket simulators

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["1.3", "1.4", "1.5"] },
    { "id": 2, "tasks": ["3.1", "4.1"] },
    { "id": 3, "tasks": ["3.2", "3.3", "4.2", "4.3", "4.4", "4.5"] },
    { "id": 4, "tasks": ["6.1"] },
    { "id": 5, "tasks": ["6.2", "6.3", "6.4", "6.5", "6.6"] },
    { "id": 6, "tasks": ["8.1", "8.2"] },
    { "id": 7, "tasks": ["8.3"] }
  ]
}
```

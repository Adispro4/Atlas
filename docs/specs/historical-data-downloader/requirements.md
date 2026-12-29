# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---------------|-----------|--------------------------|
| ibkr_market_data.md | PRIMARY | Pacing rules (§1), date formatting (§2), chunking (§3), survivorship (§4), canonical schema (§5), request ID management (§6), error classification (§8), reqHistoricalData pattern (§9) |
| system_standards.md | PRIMARY | OOP/DI contracts (§2), Pydantic validation (§4–§5), structured logging (§6), no print() |
| structure.md | PRIMARY | File placement in src/data/historical/, module boundaries, __all__ exports |
| tech.md | SECONDARY | Numeric precision (float64 for OHLCV), pathlib for paths, cross-platform, version pinning |
| product.md | SECONDARY | DI-01 through DI-08, DA-01, DA-02, storage config |
| data_integrity.md | SECONDARY | UTC normalization (§3), temporal standardization |
| spec_generation_framework.md | PRIMARY | Build order (2.2), three-file artifacts, EARS notation |
| spec_phase_issues.md | SECONDARY | Issue #5 (synthetic flag), Issue #8 (reconnection gap-fill ordering) |

## Spec Phase Issues Cross-Reference

| Issue # | Relevance | Resolution in This Feature |
|---------|-----------|---------------------------|
| #5 — Synthetic flag storage | Partially relevant | This feature stores canonical OHLCV only in Parquet. The `synthetic` column is NOT written to Parquet (per pre-decided resolution). Parquet files contain only: timestamp, open, high, low, close, volume. |
| #8 — Reconnection gap-fill ordering | Tangentially relevant | This feature is the OFFLINE downloader (research.py context). Gap-fill ordering during live reconnection is out of scope — handled by the live gateway feature (4.1). However, the metadata tracking schema defined here will be reused by live gap-fill logic. |
| #13 — Lock in ID dispensers | Tangentially relevant | The downloader uses the ResearchClient's RequestIdDispenser for reqId allocation. The threading.Lock exception is acknowledged per pre-decided resolution. |

All other spec_phase_issues items (#1, #2, #3, #4, #6, #7, #9, #10, #11, #12, #14, #15) are NOT APPLICABLE to this feature.

---

## Introduction

The Historical Data Downloader is the core offline ingestion pipeline that fetches OHLCV bar data from Interactive Brokers via the ResearchClient (Feature 2.1), stores it in Parquet format with time-period metadata filenames, and tracks download state in a SQLite metadata index. It supports Equities (STK), Options (OPT), and Futures (FUT) asset classes with strict IBKR pacing compliance, chunked resumable downloads, and survivorship bias mitigation.

This feature operates exclusively within the `research.py` entry point context (synchronous, blocking). It does NOT use asyncio, janus queues, or the live gateway.

---

## Glossary

- **Downloader**: The orchestrator class (`HistoricalDownloader`) that coordinates chunked bar retrieval from IBKR via the ResearchClient, enforcing pacing and error handling.
- **ParquetStore**: The storage manager class (`ParquetStore`) responsible for reading, writing, appending, deduplicating, and renaming Parquet files following the canonical naming convention.
- **MetadataIndex**: The SQLite-backed metadata tracker (`MetadataIndex`) that records per-contract download state, active/delisted status, and last-downloaded timestamps.
- **ResearchClient**: The synchronous ibapi connection client (Feature 2.1, frozen external dependency) injected into the Downloader via constructor.
- **ChunkSpec**: A frozen dataclass defining a single compliant historical data request chunk (end_datetime, duration_str, bar_size).
- **ContractKey**: The fully-qualified identifier tuple (symbol, sec_type, exchange, currency, bar_size) used as the metadata tracking granularity.
- **Canonical_Schema**: The mandatory lowercase OHLCV DataFrame schema: timestamp, open, high, low, close, volume.
- **Pacing_Delay**: The mandatory 11-second minimum delay between successive reqHistoricalData calls.

---

## Requirements

### Requirement 1: Multi-Asset Contract Construction

**User Story:** As a researcher, I want to download historical data for equities, options, and futures, so that I can backtest strategies across multiple asset classes.

#### Acceptance Criteria

1. THE Downloader SHALL construct ibapi `Contract` objects for Equities (secType="STK") with all required fields populated: symbol (non-empty string, 1–10 characters), exchange (non-empty string), primaryExchange (non-empty string), and currency (3-letter ISO 4217 code).
2. THE Downloader SHALL construct ibapi `Contract` objects for Options (secType="OPT") with all required fields populated: symbol (non-empty string, 1–10 characters), exchange (non-empty string), currency (3-letter ISO 4217 code), strike (positive number), right ("C" or "P"), lastTradeDateOrContractMonth (YYYYMM or YYYYMMDD format), and multiplier (positive integer as string).
3. THE Downloader SHALL construct ibapi `Contract` objects for Futures (secType="FUT") with all required fields populated: symbol (non-empty string, 1–10 characters), exchange (non-empty string), currency (3-letter ISO 4217 code), lastTradeDateOrContractMonth (YYYYMM or YYYYMMDD format), and multiplier (positive integer as string).
4. WHEN an Option contract is constructed, THE Downloader SHALL validate that strike is a positive number in the range 0.01 to 99999.99 and right is one of "C" or "P".
5. WHEN a Futures or Option contract is constructed, THE Downloader SHALL validate that lastTradeDateOrContractMonth conforms to YYYYMM or YYYYMMDD format. For research/archival downloads, past expiry dates SHALL pass validation but emit a structured INFO log under the `[SYSTEM.DATA]` domain tag denoting historical archive extraction. For live/execution contexts, past dates SHALL raise a ValidationError immediately. The validation mode is controlled by an `allow_expired: bool` parameter (defaulting to `True` in research context).
6. THE Downloader SHALL accept contract specifications via Pydantic models that enforce type safety and value constraints at runtime.
7. THE Pydantic contract model SHALL reject any symbol value containing path separators (`/`, `\\`), null bytes (`\x00`), or OS-reserved characters (`<`, `>`, `:`, `"`, `|`, `?`, `*`) by raising a ValidationError immediately.
8. THE Downloader SHALL validate `bar_size` against the closed set of IBKR-supported values (`"1 sec"`, `"5 secs"`, `"15 secs"`, `"30 secs"`, `"1 min"`, `"2 mins"`, `"3 mins"`, `"5 mins"`, `"15 mins"`, `"30 mins"`, `"1 hour"`, `"1 day"`) using a Pydantic `Literal` constraint. Unknown bar sizes SHALL raise a ValidationError at construction time.
9. IF a contract specification fails Pydantic validation, THEN THE Downloader SHALL raise a ValidationError indicating which fields failed and the specific constraint violated, without constructing the ibapi Contract object.

---

### Requirement 2: IBKR Pacing Compliance

**User Story:** As a researcher, I want the downloader to strictly respect IBKR rate limits, so that my account is never flagged for pacing violations.

#### Acceptance Criteria

1. THE Downloader SHALL enforce a minimum 11-second delay between successive reqHistoricalData calls using `time.sleep(11)`.
2. WHEN the historicalDataEnd callback fires for a completed reqHistoricalData call, THE Downloader SHALL insert the 11-second pacing delay before issuing the next reqHistoricalData call.
3. THE Downloader SHALL limit concurrent active historical requests to a maximum of 6 using a counting semaphore that blocks the calling thread when all 6 slots are occupied until a slot is released.
4. THE Downloader SHALL log every pacing sleep at DEBUG level with the `[SYSTEM.DATA]` domain tag including the reqId of the completed request.
5. THE Downloader SHALL use `formatDate=2` (Unix epoch) for all historical data requests to simplify timestamp parsing.
6. THE Downloader SHALL use `whatToShow="TRADES"` for all historical data requests to retrieve adjusted trade data.
7. IF a pacing violation error (Error Code 162) is received from IBKR, THEN THE Downloader SHALL log a WARNING with the `[SYSTEM.DATA]` domain tag, wait 60 seconds, and retry the same request a maximum of 2 times before skipping the chunk and recording the gap.
8. IF a server validation error (Error Code 321) is received from IBKR, THEN THE Downloader SHALL log a WARNING with the `[SYSTEM.DATA]` domain tag, release one semaphore slot, wait 30 seconds, and retry the request a maximum of 3 times before marking the chunk as failed.

---

### Requirement 3: Automatic Request Chunking

**User Story:** As a researcher, I want to download arbitrary date ranges without worrying about IBKR's per-request duration limits, so that large historical datasets can be fetched automatically.

#### Acceptance Criteria

1. THE Downloader SHALL automatically segment any historical data request exceeding the maximum duration for the given bar size into sequential compliant chunks, enforcing a minimum 11-second delay between successive reqHistoricalData calls.
2. THE Downloader SHALL walk backwards in time from the specified end date, issuing one chunk at a time, and assembling results in ascending chronological order.
3. THE Downloader SHALL use the Duration/BarSize compatibility matrix to determine the maximum duration per chunk (e.g., "1 Y" for daily bars, "1 W" for 5-minute bars).
4. THE Downloader SHALL validate all endDateTime strings against the IBKR format `YYYYMMDD HH:mm:ss {timezone}` before passing to reqHistoricalData.
5. THE Downloader SHALL deduplicate overlapping bars at chunk boundaries using timestamp as the dedup key, retaining the bar from the most recent (latest-issued) chunk request.
6. WHEN a chunk request returns data, THE Downloader SHALL merge results into a single contiguous DataFrame sorted by timestamp ascending before passing to the ParquetStore.
7. IF a chunk request fails with a transient error (error 162 or 321), THEN THE Downloader SHALL retry that chunk up to 3 times with exponential backoff (60 seconds, 120 seconds, 240 seconds) before skipping the chunk and recording the gap in the metadata store.
8. IF a chunk request returns no data (error 366), THEN THE Downloader SHALL skip that chunk without retry and continue processing the remaining chunks.

---

### Requirement 4: Resumable Download State

**User Story:** As a researcher, I want interrupted downloads to resume from where they left off, so that I do not waste time and pacing budget re-downloading existing data.

#### Acceptance Criteria

1. THE MetadataIndex SHALL track the last-downloaded timestamp per ContractKey tuple (symbol, sec_type, exchange, currency, bar_size).
2. WHEN a download is initiated for a ContractKey that has existing metadata, THE Downloader SHALL resume from the last-downloaded timestamp rather than starting from scratch.
3. WHEN a chunk completes successfully, THE MetadataIndex SHALL update the last-downloaded timestamp atomically.
4. IF a download is interrupted mid-chunk, THE MetadataIndex SHALL retain the previous last-downloaded timestamp (the incomplete chunk is discarded).
5. THE MetadataIndex SHALL store download state in a SQLite database file named `metadata.sqlite` within the configured storage path.
6. THE MetadataIndex SHALL use parameterized SQL statements (placeholder `?` binding) for ALL queries and mutations involving ContractKey fields. Dynamic string concatenation, f-string interpolation, or raw string formatting for SQL query generation is strictly forbidden.
7. THE MetadataIndex SHALL configure SQLite with `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL` immediately upon database connection creation.

---

### Requirement 5: Parquet Storage with Time-Period Metadata

**User Story:** As a researcher, I want historical data stored as Parquet files with descriptive filenames, so that I can visually identify date coverage and efficiently load data for backtesting.

#### Acceptance Criteria

1. THE ParquetStore SHALL store exactly one Parquet file per (symbol, bar_size) combination within the multi-tiered directory structure: `{DATA_DIR}/historical/{sec_type}/{symbol}/{bar_size}/`.
2. THE ParquetStore SHALL use the filename format: `{symbol}_{barsize}_{YYYYMMDD_HHMMSS_start}_{YYYYMMDD_HHMMSS_end}.parquet`, where `barsize` uses compact notation without spaces (e.g., `5mins`, `1day`, `1hour`), and start/end timestamps are derived from the first and last row of the stored DataFrame respectively.
3. WHEN new data is appended and an existing file is present, THE ParquetStore SHALL read the existing file, concatenate new bars, deduplicate by timestamp keeping the last occurrence for each duplicate timestamp, sort by timestamp ascending, and write the merged result.
4. WHEN new data is appended, THE ParquetStore SHALL rename the file to reflect both the updated start and end timestamps derived from the merged DataFrame's first and last rows.
5. WHEN new data is written and no existing file is present for the (symbol, bar_size) combination, THE ParquetStore SHALL create a new file with start and end timestamps derived from the DataFrame's first and last rows.
6. THE ParquetStore SHALL store only the canonical OHLCV columns (timestamp, open, high, low, close, volume) in Parquet files.
7. THE ParquetStore SHALL normalize all timestamps to UTC before writing to Parquet.
8. THE ParquetStore SHALL validate the DataFrame schema before writing, confirming exactly the six canonical column names are present and dtypes are datetime64[ns, UTC] for timestamp and float64 for open, high, low, close, and volume.
9. IF the DataFrame fails schema validation, THEN THE ParquetStore SHALL raise an exception indicating the specific validation failures (missing columns, extra columns, or dtype mismatches) and SHALL NOT write the file.

---

### Requirement 6: Canonical OHLCV Schema Compliance

**User Story:** As a system component, I want all historical data normalized to the canonical schema, so that downstream consumers (backtesting, indicators) receive consistent data formats.

#### Acceptance Criteria

1. THE Downloader SHALL convert all ibapi BarData objects to the canonical schema: timestamp (datetime64[ns, UTC]), open (float64), high (float64), low (float64), close (float64), volume (float64).
2. THE Downloader SHALL convert ibapi's Decimal volume to float64 at the ingestion boundary using `float(bar.volume)`.
3. THE Downloader SHALL normalize all timestamps to UTC regardless of the timezone used in the reqHistoricalData endDateTime parameter.
4. THE Downloader SHALL set timestamp as the DataFrame index (DatetimeIndex with tz="UTC") when constructing result DataFrames.
5. THE Downloader SHALL use lowercase column names exclusively for all DataFrames.

---

### Requirement 7: Error Handling and Recovery

**User Story:** As a researcher, I want the downloader to handle IBKR errors gracefully without crashing the batch, so that a single failed request does not abort the entire download session.

#### Acceptance Criteria

1. WHEN error code 162 (pacing violation) is received, THE Downloader SHALL log a WARNING with the `[SYSTEM.DATA]` domain tag, wait 60 seconds, and retry the same request once; if the retry also fails, THE Downloader SHALL skip the chunk and record a gap in the MetadataIndex.
2. WHEN error code 321 (server validation error) is received, THE Downloader SHALL log a WARNING with the `[SYSTEM.DATA]` domain tag, wait 30 seconds, and retry with same parameters up to 3 times before marking the chunk as failed and recording a gap.
3. WHEN error code 354 (market data not subscribed) is received, THE Downloader SHALL mark the symbol as `subscription_missing` in the MetadataIndex, log an ERROR with the `[SYSTEM.DATA]` domain tag, and skip the symbol entirely without retrying.
4. WHEN error code 366 (no data found) is received, THE Downloader SHALL log at INFO level with the `[SYSTEM.DATA]` domain tag, record as an expected gap in the MetadataIndex, and move to the next chunk.
5. WHEN any unclassified error code is received (not 162, 321, 354, or 366), THE Downloader SHALL log a WARNING with the error code and error string, skip the current chunk, and continue to the next chunk.
6. IF a network-level exception (socket error, timeout) occurs during a reqHistoricalData call, THEN THE Downloader SHALL log an ERROR, abort the current contract's download, and proceed to the next contract in the batch.
7. THE Downloader SHALL NOT crash the download loop on any single error; errors are handled per-request and the batch continues.
8. THE Downloader SHALL log all market data errors with the `[SYSTEM.DATA]` domain tag including the reqId, error code, and error string.

---

### Requirement 8: Survivorship Bias Mitigation

**User Story:** As a researcher, I want delisted symbols retained in the data store with proper flagging, so that my backtests do not suffer from survivorship bias.

#### Acceptance Criteria

1. THE MetadataIndex SHALL maintain an `active` boolean flag per ContractKey, defaulting to `True` when a symbol is first ingested.
2. WHEN a previously active symbol is absent from IBKR contract query results or returns error code 354 (not subscribed) on a data refresh attempt, THE MetadataIndex SHALL set `active=False` for that ContractKey without deleting the symbol's historical data files or metadata records.
3. WHEN a symbol's `active` flag transitions from `True` to `False`, THE MetadataIndex SHALL log a `[SYSTEM.DATA] WARNING` including the symbol name and the timestamp of the transition.
4. THE ParquetStore SHALL NOT delete Parquet files for delisted symbols under any automated maintenance, cleanup, or data refresh operation.
5. WHEN the backtest engine queries the historical data store for a symbol universe, THE ParquetStore SHALL return data for both active and inactive symbols unless the caller explicitly filters by `active=True`.

---

### Requirement 9: Batch Download Orchestration

**User Story:** As a researcher, I want to download data for multiple symbols in a single programmatic call, so that I can efficiently build a historical data universe.

#### Acceptance Criteria

1. THE Downloader SHALL expose a `download_batch()` method that accepts a `list[tuple[ContractSpec, bar_size, start_date, end_date]]` and downloads data for each sequentially, enabling independent time and frequency controls per contract.
2. IF an empty list is passed to `download_batch()`, THEN the method SHALL return immediately with an empty summary result and log an INFO message with the `[SYSTEM.DATA]` domain tag without entering any download or tracking logic.
3. THE Downloader SHALL process each contract in the batch independently, continuing to the next contract if one fails.
4. THE Downloader SHALL return a summary result indicating success/failure status per contract in the batch.
5. THE Downloader SHALL log the start and completion of each contract's download at INFO level with the `[SYSTEM.DATA]` domain tag.

---

### Requirement 10: Configurable Storage Path

**User Story:** As a researcher, I want the storage path to be configurable via the system config, so that I can direct data to different locations without code changes.

#### Acceptance Criteria

1. THE Downloader SHALL receive a fully resolved, absolute `pathlib.Path` for the storage root via constructor injection.
2. IF the storage path is not an absolute path (`path.is_absolute() == False`) or is not a `pathlib.Path` instance, THEN the component SHALL raise a ValueError at instantiation time before performing any I/O.
3. THE Downloader SHALL NOT perform environment variable expansion or string-to-path parsing internally.
4. THE ParquetStore SHALL create the multi-tiered directory structure (`{DATA_DIR}/historical/{sec_type}/{symbol}/{bar_size}/`) automatically if it does not exist, ensuring the complete directory path exists regardless of storage root state. IF directory creation fails due to insufficient permissions or disk space, THEN the ParquetStore SHALL halt operations and propagate the error immediately.
5. THE MetadataIndex SHALL create the `metadata.sqlite` database file within the storage root if it does not exist.

---

### Requirement 11: Request ID Management

**User Story:** As a system component, I want all historical data requests to use unique request IDs from the centralized dispenser, so that callbacks can be correctly routed and no ID collisions occur.

#### Acceptance Criteria

1. THE Downloader SHALL obtain request IDs exclusively from the shared RequestIdDispenser instance (injected at construction).
2. THE Downloader SHALL NOT hardcode reqId values in any call to reqHistoricalData.
3. WHEN the Downloader issues a reqHistoricalData call, THE Downloader SHALL record the mapping between the allocated reqId and the originating ContractKey before the call is transmitted.
4. WHEN a historicalData or historicalDataEnd callback arrives, THE Downloader SHALL resolve the reqId to the originating ContractKey via the recorded mapping and deliver the bar data to the corresponding collection buffer.
5. WHEN a historicalDataEnd or a terminal error callback is received for a reqId, THE Downloader SHALL remove that reqId from the active mapping within the same processing cycle.
6. IF a callback arrives with a reqId that has no entry in the active mapping, THEN THE Downloader SHALL discard the callback data and log a WARNING with the unrecognized reqId value.

---

### Requirement 12: Structured Logging Compliance

**User Story:** As an operator, I want all downloader operations logged with proper domain tags and structured formatting, so that I can diagnose issues through the centralized logging infrastructure.

#### Acceptance Criteria

1. THE Downloader SHALL use `logging.getLogger(__name__)` for all log output.
2. THE Downloader SHALL include `extra={"domain": "[SYSTEM.DATA]"}` in every log call.
3. THE Downloader SHALL NOT use raw `print()` statements anywhere in its implementation.
4. THE Downloader SHALL log at DEBUG level for pacing delays and per-bar ingestion details.
5. THE Downloader SHALL log at INFO level for download start/completion, chunk progress, and batch summaries.
6. THE Downloader SHALL log at WARNING level for pacing retries, truncated data, and delisting transitions.
7. THE Downloader SHALL log at ERROR level for fatal per-symbol errors (e.g., subscription missing).

---

### Requirement 13: Dependency Injection and Testability

**User Story:** As a developer, I want the downloader's dependencies injected via constructor, so that I can test each component in isolation with mock substitutes.

#### Acceptance Criteria

1. THE Downloader SHALL accept the ResearchClient, storage path (as a `pathlib.Path` instance), and MetadataIndex as constructor parameters.
2. THE ParquetStore SHALL accept the storage root path (as a `pathlib.Path` instance) as a constructor parameter.
3. THE MetadataIndex SHALL accept the database file path (as a `pathlib.Path` instance) as a constructor parameter.
4. THE Downloader SHALL NOT create global singletons or access module-level mutable state.
5. THE Downloader SHALL be testable by substituting a mock ResearchClient that returns pre-defined bar data without establishing a live TWS connection, enabling isolated unit tests covering download orchestration, chunking, and pacing logic.
6. IF any required constructor dependency is None or of an incompatible type, THEN the component SHALL raise a TypeError at instantiation time before performing any I/O.
7. THE ParquetStore and MetadataIndex SHALL NOT create global singletons or access module-level mutable state.

---

### Requirement 14: Testing Environment Isolation (Hardware Constraint)

**User Story:** As a developer, I want the test suite to run fully offline without a live TWS connection, so that my build pipeline never blocks on external broker infrastructure availability.

#### Acceptance Criteria

1. THE testing framework SHALL be split into two isolated domains: an Automated Offline Suite and an Isolated Live Integration Suite.
2. THE Automated Offline Suite SHALL use strict mocking of the `ResearchClient` boundary and synthetic file streams, requiring no active TWS/Gateway connection and achieving 100% pass rates locally without external network dependencies.
3. THE Isolated Live Integration Suite SHALL contain tests requiring an active TWS/Gateway socket, decorated with `@pytest.mark.live_connection` to enable explicit identification and selective execution.
4. WHEN tests are executed in the standard CI/local environment, THE test runner SHALL automatically skip all tests marked with `@pytest.mark.live_connection` unless a `--run-live` flag or `IBKR_LIVE_TESTS=1` environment variable is explicitly set.
5. THE pytest configuration SHALL register `live_connection` as a custom marker in `pyproject.toml` or `conftest.py` to prevent marker warnings.
6. WHEN a task is completed, THE task verification section SHALL include both the offline test command (e.g., `pytest tests/unit/data/ -v`) and the live integration test command (e.g., `pytest tests/integration/data/ -m live_connection --run-live`) so the operator can manually confirm integration on a dedicated workstation.
7. THE Automated Offline Suite SHALL cover all downloader logic (chunking, pacing, error handling, schema validation, metadata persistence, Parquet read/write) via mock ResearchClient injection without any network I/O.
8. THE Isolated Live Integration Suite SHALL verify end-to-end connectivity, real IBKR pacing behavior, and actual historical data retrieval against a live or paper TWS instance.

---

## Non-Functional Requirements

### NFR-1: Performance — Pacing Budget Efficiency

THE Downloader SHALL minimize wasted pacing budget by:
- Not retrying on error 354 (will never succeed).
- Not re-downloading data that already exists (resumability).
- Processing the maximum compliant duration per chunk to minimize total request count.

### NFR-2: Reliability — Crash Resilience

THE Downloader SHALL tolerate process crashes without data corruption:
- Metadata updates occur atomically after successful Parquet writes.
- Partially downloaded chunks are discarded on restart (resume from last committed state).
- SQLite uses WAL journal mode with `synchronous=NORMAL` for crash resilience per SR-06.

### NFR-3: Cross-Platform Compatibility

THE Downloader SHALL function identically on Windows and Linux:
- All file paths constructed via `pathlib.Path`.
- No OS-specific path separators or operations.
- SQLite database accessible on both platforms without modification.

### NFR-4: Storage Efficiency

THE ParquetStore SHALL use Parquet's native columnar compression (snappy by default) to minimize disk footprint while maintaining fast read performance for backtesting workloads.

### NFR-5: Ingestion Volume Boundary

THE full-file read-merge-rewrite pattern in the ParquetStore is bounded to the initial core scope (daily, hourly, and 5-minute bar resolutions). For extreme high-frequency bar configurations (sub-minute or 1-second historical slices) expected to yield more than 5,000,000 active rows per file, a partitioned chunk storage or direct raw append architecture is reserved as a documented future optimization. The initial implementation uses full-file merge which is acceptable for the launch scope.

---

## Edge Cases & Failure Modes

| Edge Case | Expected Behavior |
|-----------|-------------------|
| Download requested for a date range entirely pre-IPO | Error 366 for all chunks; recorded as expected gaps; no Parquet file created |
| Existing Parquet file covers a superset of the requested range | No new requests issued; download returns immediately (resumability check) |
| TWS connection drops mid-download | Current chunk lost; metadata not updated; next run resumes from last committed timestamp |
| Duplicate bars at chunk boundaries (overlap) | Deduplicated by timestamp; only the latest version retained |
| Symbol transitions from active to delisted between runs | MetadataIndex updates active flag; existing data preserved; future downloads for this symbol skip with INFO log |
| Option contract with invalid strike (negative or zero) | Pydantic validation raises ValidationError at contract construction time |
| Futures contract with malformed expiry date | Pydantic validation raises ValidationError at contract construction time |
| Empty DataFrame returned for a valid date range (zero-volume period) | Stored as-is (empty Parquet file not created; chunk skipped with INFO log) |
| Concurrent access to metadata.sqlite from multiple processes | Not supported; single-process access enforced by research.py entry point design |
| Storage path does not exist | ParquetStore creates the full directory tree on first write |
| Parquet file corrupted on disk | ParquetStore raises an error on read; operator must manually delete and re-download |

---

## Acceptance Criteria Summary

| ID | Criterion | Verification Method |
|----|-----------|-------------------|
| AC-01 | Downloader constructs valid Contract objects for STK, OPT, FUT | Unit test with Pydantic model validation |
| AC-02 | 11-second pacing delay enforced between requests | Unit test with time mocking; integration test with mock client |
| AC-03 | Chunking correctly segments multi-year requests into compliant pieces | Property test: for any (start_date, end_date, bar_size), generated chunks never exceed max duration |
| AC-04 | Resumability: interrupted download resumes from last committed timestamp | Integration test: simulate interruption, verify no redundant requests |
| AC-05 | Parquet files follow canonical naming convention with correct timestamps | Unit test: verify filename format against written DataFrame |
| AC-06 | Append-and-rename produces a single deduplicated file per (symbol, bar_size) | Integration test: multiple appends produce one file with no duplicate rows |
| AC-07 | Error 354 skips symbol without retry; Error 162 retries then skips | Unit test with mock error injection |
| AC-08 | Delisted symbols retain data and metadata with active=False | Unit test: mark delisted, verify data persists |
| AC-09 | download_batch() processes all symbols and returns per-symbol status | Integration test with mixed success/failure batch |
| AC-10 | All log output uses structured logging with [SYSTEM.DATA] domain tag | Static analysis: no print() calls; unit test for log output |
| AC-11 | Round-trip: download → store → read produces identical DataFrame | Property test: store then read any valid OHLCV DataFrame, assert equality |
| AC-12 | Offline test suite passes 100% without TWS connection | `pytest tests/unit/data/ -v` — must pass in CI with no network |
| AC-13 | Live integration tests skip automatically without explicit flag | `pytest tests/integration/data/ -m live_connection` skips unless `--run-live` or `IBKR_LIVE_TESTS=1` set |

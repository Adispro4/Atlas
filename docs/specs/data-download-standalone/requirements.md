# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---------------|-----------|--------------------------|
| system_standards.md | PRIMARY | OOP/DI contracts (§2), Pydantic validation (§4–§5), structured logging (§6), no print(), entry point isolation rules (§1) |
| structure.md | PRIMARY | Entry point contracts (§5), file placement rules (§2), module boundaries (§3), `src/dashboard/` responsibility |
| ibkr_market_data.md | PRIMARY | Pacing rules (§1), date formatting (§2), chunking (§3), canonical schema (§5), error classification (§8) |
| tech.md | PRIMARY | Pathlib paths (§9), cross-platform compatibility (§9), no print(), version pinning (§5) |
| product.md | PRIMARY | DI-01 through DI-08, storage config, entry point definitions, config.yaml schema |
| spec_generation_framework.md | PRIMARY | Build order (2.2 dependency), three-file artifacts, EARS notation |
| spec_phase_issues.md | SECONDARY | Issue #13 (Lock in ID dispensers — threading.Lock exception) |
| data_integrity.md | SECONDARY | UTC normalization (§3), temporal standardization |
| risk_management.md | NOT APPLICABLE | No orders, no risk gates, no strategy execution |
| execution_safety.md | NOT APPLICABLE | No order submission |
| strategy_generation.md | NOT APPLICABLE | No strategy logic |

## Spec Phase Issues Cross-Reference

| Issue # | Relevance | Resolution in This Feature |
|---------|-----------|---------------------------|
| #5 — Synthetic flag storage | NOT APPLICABLE | This feature downloads historical data to Parquet (canonical OHLCV only). No synthetic flag involved. |
| #8 — Reconnection gap-fill ordering | NOT APPLICABLE | This feature performs standalone offline downloads. No live reconnection scenario. |
| #13 — Lock in ID dispensers | Tangentially relevant | The download service uses the ResearchClient's RequestIdDispenser. The threading.Lock exception is acknowledged per pre-decided resolution. |

All other spec_phase_issues items (#1, #2, #3, #4, #6, #7, #9, #10, #11, #12, #14, #15) are NOT APPLICABLE to this feature.

---

## Introduction

The Data Download Standalone feature exposes the existing Historical Data Downloader pipeline (Feature 2.2) through three independent access paths — a dedicated dashboard panel in `live.py`, a CLI subcommand in `research.py`, and a "download-if-missing" integration mode for the backtesting pipeline. The core principle is **data-only connectivity**: the system connects to TWS, downloads OHLCV data, stores to Parquet, and disconnects — with no strategy activation, no risk gate involvement, and no live execution loop.

This feature depends on the completed `HistoricalDownloader`, `ParquetStore`, `MetadataIndex`, and `ResearchClient` from Feature 2.2 (historical-data-downloader). It introduces no new data storage formats, no new pacing logic, and no new IBKR interaction patterns — it orchestrates the existing components through new access surfaces.

**Deferred**: Automated/cron-like scheduled downloads ("keep data up to date") are explicitly deferred to future development.

---

## Glossary

- **Download_Service**: The orchestration class (`StandaloneDownloadService`) that coordinates multi-symbol batch downloads through the existing `HistoricalDownloader`, managing TWS connect/disconnect lifecycle independently of any trading context.
- **Dashboard_Download_Panel**: The FastAPI route and HTMX template within `src/dashboard/` that exposes standalone download functionality via the `live.py` web UI.
- **CLI_Download_Command**: The `download` subcommand added to `research.py` that performs standalone downloads from the terminal.
- **Download_If_Missing_Resolver**: The helper class integrated into the backtesting pipeline's data sourcing layer that checks Parquet storage first and triggers downloads only for missing data ranges.
- **Progress_Reporter**: An interface for reporting download progress (percentage, bars downloaded, ETA) to both SSE streams (dashboard) and terminal output (CLI).
- **HistoricalDownloader**: The existing orchestrator class (Feature 2.2) that coordinates chunked bar retrieval from IBKR.
- **ParquetStore**: The existing storage manager (Feature 2.2) responsible for reading/writing Parquet files.
- **MetadataIndex**: The existing SQLite-backed metadata tracker (Feature 2.2) for download state.
- **ResearchClient**: The existing synchronous ibapi connection client (Feature 2.1) for research.py context.

---

## Requirements

### Requirement 1: Standalone Download Service — Connect/Download/Disconnect Lifecycle

**User Story:** As an operator, I want to download historical data without activating any trading strategies or risk gates, so that I can populate my data store independently of live execution.

#### Acceptance Criteria

1. THE Download_Service SHALL connect to TWS using connection parameters from `config.yaml` (`ibkr.host`, `ibkr.port`), download the requested historical data via the existing `HistoricalDownloader`, and disconnect from TWS upon completion — all within a single atomic operation.
2. THE Download_Service SHALL NOT activate any trading strategies, risk gates, execution managers, or live event loop components during the download lifecycle.
3. THE Download_Service SHALL NOT import from `src/live/gateway.py`, `src/live/execution.py`, `src/live/risk.py`, or any module under `src/live/` except `src/dashboard/` (for the dashboard route integration only).
4. WHEN a download operation completes (success or failure), THE Download_Service SHALL disconnect the ResearchClient from TWS within the same call scope.
5. IF the TWS connection cannot be established within 30 seconds, THEN THE Download_Service SHALL raise a connection timeout error, log an ERROR with the `[SYSTEM.DATA]` domain tag, and report failure to the caller without retrying.
6. THE Download_Service SHALL accept its dependencies (ResearchClient factory, ParquetStore, MetadataIndex, storage path) via constructor injection.

---

### Requirement 2: CLI Download Subcommand

**User Story:** As a researcher, I want a CLI command to download historical data for specific symbols, so that I can populate my data store without using the full research pipeline or the dashboard.

#### Acceptance Criteria

1. THE CLI_Download_Command SHALL be accessible via `python research.py download` as a subcommand of the research entry point.
2. THE CLI_Download_Command SHALL accept the following arguments: `--symbols` (comma-separated list of ticker symbols, required), `--bar-size` (IBKR bar size string, default "1 day"), `--start` (start date in YYYYMMDD format, required), `--end` (end date in YYYYMMDD format, default today).
3. THE CLI_Download_Command SHALL accept an optional `--sec-type` argument (default "STK") to specify the security type for all symbols in the batch.
4. THE CLI_Download_Command SHALL accept optional `--exchange` (default "SMART") and `--currency` (default "USD") arguments.
5. WHEN invoked with valid arguments, THE CLI_Download_Command SHALL construct `EquitySpec` (or appropriate `ContractSpec` subtype based on `--sec-type`) instances for each symbol and delegate to the Download_Service.
6. IF any argument fails Pydantic validation, THEN THE CLI_Download_Command SHALL log an ERROR with the `[SYSTEM.DATA]` domain tag, display the validation failure details via structured logging, and exit with code 1.
7. THE CLI_Download_Command SHALL validate `--bar-size` against the closed set of IBKR-supported bar sizes and reject unknown values with a descriptive error message.
8. THE CLI_Download_Command SHALL validate that `--start` date is before `--end` date and that both conform to YYYYMMDD format.

---

### Requirement 3: Dashboard Download Panel

**User Story:** As an operator, I want a dedicated panel in the live dashboard to trigger data downloads for one or more symbols, so that I can populate data without leaving the monitoring interface or activating any trading logic.

#### Acceptance Criteria

1. THE Dashboard_Download_Panel SHALL be accessible as a dedicated route within the FastAPI dashboard application (`live.py` context).
2. THE Dashboard_Download_Panel SHALL present a form allowing the operator to specify: symbols (comma-separated or watchlist), bar size (dropdown of valid IBKR bar sizes), start date, and end date.
3. WHEN the operator submits the download form, THE Dashboard_Download_Panel SHALL initiate the download in a background task (not blocking the FastAPI event loop) and return an immediate acknowledgement response.
4. THE Dashboard_Download_Panel SHALL function independently of the live trading loop — downloads SHALL work even when no strategies are active and no live market data subscriptions exist.
5. THE Dashboard_Download_Panel SHALL NOT require the live gateway, execution manager, or risk gate to be initialized in order to function.
6. IF a download is already in progress, THEN THE Dashboard_Download_Panel SHALL reject new download requests with an informational message indicating the active download status.
7. THE Dashboard_Download_Panel SHALL enforce a minimum cooldown of 5 seconds between successive download request submissions — even if the previous download completed or was cancelled. Submissions within the cooldown window SHALL be rejected with a descriptive message ("Please wait before submitting another download").
8. THE Dashboard_Download_Panel SHALL display the current download status (idle, in-progress with progress details, completed, or failed) via HTMX partial updates.

---

### Requirement 4: Multi-Symbol Batch Download Support

**User Story:** As an operator, I want to download data for multiple symbols in a single operation, so that I can efficiently build a historical data universe without invoking the tool repeatedly.

#### Acceptance Criteria

1. THE Download_Service SHALL accept a list of symbol specifications and process them sequentially using the existing `HistoricalDownloader.download_batch()` method.
2. WHEN a comma-separated symbol list is provided (via CLI `--symbols AAPL,MSFT,GOOG` or dashboard form), THE Download_Service SHALL strip leading/trailing whitespace from each parsed symbol token, reject any empty strings after stripping, and pass each symbol individually through `ContractSpec` Pydantic validation BEFORE constructing the batch. IF any symbol token fails validation (empty after strip, contains unsafe characters, exceeds length limits), THEN THE Download_Service SHALL reject the entire batch with a descriptive ValidationError listing the offending token(s).
3. THE Download_Service SHALL enforce a maximum batch size of 100 symbols per request. IF the parsed symbol list exceeds 100 entries, THEN THE Download_Service SHALL raise a ValueError with a descriptive message and refuse to initiate the download.
4. THE Download_Service SHALL process each symbol independently — a failure on one symbol SHALL NOT abort the remaining symbols in the batch.
5. THE Download_Service SHALL return a summary result indicating per-symbol success/failure status, bars downloaded, and any error messages.
6. IF an empty symbol list is provided, THEN THE Download_Service SHALL return immediately with an empty result. In CLI and dashboard contexts, this SHALL be logged at WARNING level with the `[SYSTEM.DATA]` domain tag ("No symbols provided — nothing to download"). For programmatic callers, INFO level is acceptable.

---

### Requirement 5: Download-If-Missing Integration

**User Story:** As a researcher running backtests, I want the system to automatically download missing data when I request a dataset that isn't available locally, so that I can seamlessly run backtests without manually pre-downloading every dataset.

#### Acceptance Criteria

1. THE Download_If_Missing_Resolver SHALL check the ParquetStore for existing data coverage before initiating any TWS connection.
2. WHEN the ParquetStore contains data covering the entire requested date range for a given (symbol, bar_size) combination, THE Download_If_Missing_Resolver SHALL return the locally stored data without connecting to TWS.
3. WHEN the ParquetStore contains partial data (covers only part of the requested range), THE Download_If_Missing_Resolver SHALL download only the missing date ranges (gap-fill) and merge with existing data.
4. WHEN the ParquetStore contains no data for the requested (symbol, bar_size) combination, THE Download_If_Missing_Resolver SHALL download the full requested range from TWS.
5. THE Download_If_Missing_Resolver SHALL be invocable from the backtesting pipeline (via `research.py`) as a data source resolver — replacing direct `ParquetStore.read()` calls where configured.
6. THE Download_If_Missing_Resolver SHALL accept a `mode` parameter: `"local_only"` (never connect to TWS, return None if missing), `"download_if_missing"` (default — connect and download gaps), or `"force_download"` (re-download regardless of local state).
7. IF the TWS connection fails during a download-if-missing operation, THEN the behavior SHALL depend on the active `mode`:
   - `"download_if_missing"` mode: Return whatever local data is available (if any) as a `DataFrame` accompanied by a structured result object with `status="partial_local_only"` so the caller can make an informed decision about data staleness. Log a WARNING with the `[SYSTEM.DATA]` domain tag. The caller MUST NOT silently receive stale data without a signal.
   - `"force_download"` mode: RAISE an `IBKRConnectionError` immediately. Never fall back to local data in force mode (true fail-fast).
   - `"local_only"` mode: No TWS involvement; return local data or None. Connection failure is not applicable.

---

### Requirement 6: Real-Time Progress Feedback

**User Story:** As an operator, I want real-time progress updates during long downloads, so that I can monitor download health and estimate completion time.

#### Acceptance Criteria

1. THE Progress_Reporter SHALL emit progress events containing: current symbol being downloaded, percentage complete (of total batch), number of bars downloaded so far, total bars expected (estimated), and estimated time remaining (ETA).
2. WHEN operating in CLI context (`research.py`), THE Progress_Reporter SHALL emit progress updates via structured logging at INFO level with the `[SYSTEM.DATA]` domain tag at a maximum frequency of once per chunk completion.
3. WHEN operating in dashboard context (`live.py`), THE Progress_Reporter SHALL push progress updates to the client via Server-Sent Events (SSE) on a dedicated endpoint.
4. THE Progress_Reporter SHALL calculate ETA based on the average time per chunk observed so far (accounting for the 11-second pacing delay).
5. THE Progress_Reporter SHALL report per-symbol completion status as each symbol in a batch finishes.
6. IF a download encounters an error on a specific symbol, THEN THE Progress_Reporter SHALL emit an error event for that symbol and continue reporting progress for remaining symbols.

---

### Requirement 7: Configuration Integration

**User Story:** As an operator, I want the standalone download feature to use the existing system configuration, so that I do not need to maintain separate configuration for download operations.

#### Acceptance Criteria

1. THE Download_Service SHALL read TWS connection parameters from `config.yaml` (`ibkr.host`, `ibkr.port`) via the existing validated `SystemConfig` object.
2. THE Download_Service SHALL read the storage root path from `config.yaml` (`storage.historical_data_path`) and resolve it to an absolute `pathlib.Path`.
3. THE Download_Service SHALL use `client_id_paper` from `config.yaml` for TWS connectivity. Downloads during market hours are permitted when no live positions exist (see Requirement 11). Concurrent connection coexistence (download running while live trading is active) is deferred to future development.
4. THE Download_Service SHALL NOT require any new configuration keys beyond what is already defined in `config.yaml`. All necessary parameters are already present.

---

### Requirement 8: Structured Logging Compliance

**User Story:** As an operator, I want all download operations logged with proper domain tags and structured formatting, so that I can diagnose issues through the centralized logging infrastructure.

#### Acceptance Criteria

1. THE Download_Service SHALL use `logging.getLogger(__name__)` for all log output.
2. THE Download_Service SHALL include `extra={"domain": "[SYSTEM.DATA]"}` in every log call.
3. THE Download_Service SHALL NOT use raw `print()` statements anywhere in its implementation.
4. THE Download_Service SHALL log at INFO level for batch start, per-symbol start/completion, and batch summary.
5. THE Download_Service SHALL log at WARNING level for connection retries and partial failures.
6. THE Download_Service SHALL log at ERROR level for connection failures and unrecoverable symbol errors.

---

### Requirement 9: Architectural Independence from Live Trading

**User Story:** As a system architect, I want the download functionality to be architecturally independent of the live trading loop, so that it remains functional regardless of the live system's state.

#### Acceptance Criteria

1. THE Download_Service SHALL operate without requiring any component from `src/live/gateway.py`, `src/live/execution.py`, `src/live/risk.py`, `src/live/state.py`, `src/live/capital.py`, `src/live/drift.py`, or `src/live/shutdown.py`.
2. THE Download_Service SHALL use the synchronous `ResearchClient` (Feature 2.1) for TWS connectivity — not the async live gateway.
3. WHEN invoked from the dashboard context, THE Dashboard_Download_Panel SHALL instantiate its own ResearchClient connection independently of any live gateway connection that may or may not be active.
4. THE Download_Service SHALL be importable and usable from both `research.py` and `live.py` entry points without violating module isolation rules.
5. THE Download_Service SHALL reside in `src/data/historical/` (alongside the existing downloader components) to maintain module cohesion and avoid cross-boundary imports.

---

### Requirement 10: Deferred Feature — Scheduled Downloads

**User Story:** As an operator, I want the system to eventually support automated scheduled downloads to keep data up-to-date, but this is not needed for the initial release.

#### Acceptance Criteria

1. THE system SHALL NOT implement automated/cron-like scheduled downloads in this feature release.
2. THE Download_Service architecture SHALL NOT preclude future addition of a scheduling layer — the service's interface SHALL be callable programmatically (enabling a future scheduler to invoke it).
3. THE requirements document SHALL note this deferral explicitly for future planning.

**DEFERRED**: Scheduled/automated "keep data up to date" functionality (e.g., daily cron to download latest bars for all symbols in a watchlist) is out of scope for this feature and reserved for future development.

**DEFERRED**: Concurrent connection coexistence — running a standalone data download while the live or paper trading gateway is simultaneously connected on the same TWS instance (using distinct `client_id` values). The current design assumes downloads run during off-market hours when the live/paper gateways are idle. A dedicated `client_id_download` config key and connection conflict detection logic will be added in a future iteration when concurrent operation is required.

---

### Requirement 11: Market Hours Enforcement — Downloads Gated by Session Safety

**User Story:** As an operator, I want to be able to launch manual data downloads when it is safe to do so — either because the market is closed, or because there are no live positions in the portfolio — so that I have flexibility to run downloads without risking interference with active trading.

#### Acceptance Criteria

1. THE Download_Service SHALL evaluate the following two conditions before initiating any TWS connection:
   - **Condition A (Market Closed):** The current wall-clock time in US/Eastern is outside Regular Trading Hours (before 09:30:00 or at/after 16:00:00 ET, Monday–Friday) OR the current day is a weekend (Saturday or Sunday).
   - **Condition B (No Live Positions):** The `strategy_positions` table in `live_state.sqlite` (as configured at `storage.live_state_db`) contains zero rows with a non-zero quantity, indicating no active positions are currently held.
2. WHEN **either** Condition A **or** Condition B is satisfied, THE Download_Service SHALL permit the download to proceed.
3. WHEN **both** Condition A **and** Condition B are FALSE (i.e., market is open AND live positions exist), THE Download_Service SHALL refuse to start a new download and raise a `MarketHoursError` with a descriptive message: "Standalone downloads are blocked during US market hours while live positions are active. Close all positions or wait until market close (16:00 ET) before downloading."
4. THE Download_Service SHALL log the rejection at WARNING level with the `[SYSTEM.DATA]` domain tag.
5. THE Download_Service SHALL also check for an unclean shutdown flag before reading position data from `live_state.sqlite`:
   - WHEN `live_state.sqlite` contains a `session_state` table with `session_dirty = 1`, THE Download_Service SHALL automatically perform a lightweight reconciliation by connecting to TWS, calling `reqPositions()` to retrieve actual open positions, and comparing them against `strategy_positions`. If TWS confirms zero open positions, the Download_Service SHALL clear the dirty flag (`session_dirty = 0`) and proceed with the download. If TWS reports open positions, the Download_Service SHALL update `strategy_positions` to match TWS reality, set `session_dirty = 0`, and then re-evaluate the safety gate (Condition B) using the reconciled position data.
   - WHEN `session_dirty = 0` (or the `session_state` table does not exist), position data in `strategy_positions` is trusted as clean — no reconciliation needed.
   - IF the TWS connection cannot be established for reconciliation (e.g., TWS not running), THE Download_Service SHALL raise a `MarketHoursError` with message: "live.py exited without clean shutdown and TWS is not available for automatic reconciliation. Start TWS and retry, or manually clear the dirty flag after verifying positions."
   - This ensures a crashed `live.py` process is automatically corrected without requiring separate manual intervention from the operator.
6. IF `live_state.sqlite` does not exist or is not accessible (and no dirty flag can be read), THE Download_Service SHALL treat Condition B as satisfied (no positions to protect) and allow the download. This covers the case where `live.py` has never run.
7. The market hours check SHALL use UTC → US/Eastern conversion via `zoneinfo.ZoneInfo("US/Eastern")` to correctly handle EDT/EST transitions. No hardcoded UTC offsets.
8. The position check and dirty-flag check SHALL query `live_state.sqlite` directly (read-only) using a plain `sqlite3.connect()` call — no `live.py` process or TWS connection required for this check.
9. The safety gate applies to ALL access paths: CLI `research.py download`, dashboard Download Panel, and programmatic calls to Download_Service. No path bypasses this check.

---

### Deferred: Market Holiday Calendar

THE market hours enforcement does NOT check for US public holidays (e.g., Thanksgiving, Christmas) in this release. On holidays the market is closed but the enforcement window would still apply for the calendar weekday. This is acceptable — a download on a holiday weekday can still proceed if there are no live positions (Condition B is satisfied). A configurable holiday calendar is deferred to future development.

---

### Requirement 12: Crash Detection and Unclean Shutdown Logging

**User Story:** As an operator, I want the system to detect when `live.py` crashed without a clean shutdown, so that stale position data in `live_state.sqlite` does not falsely permit or block data downloads, and so I can be directed to run reconciliation before resuming operations.

#### Acceptance Criteria

1. WHEN `live.py` starts a trading session, it SHALL write `session_dirty = 1` to a `session_state` table in `live_state.sqlite` before activating any strategies or accepting any signals. This marks the session as "in progress".
2. WHEN `live.py` performs a clean shutdown (SD-02 full shutdown), it SHALL update `session_state` to `session_dirty = 0` after persisting all position state. This clears the dirty flag.
3. WHEN `live.py` exits abnormally (crash, unhandled exception, SIGKILL), the `session_dirty = 1` flag SHALL remain in `live_state.sqlite` — it is not cleared because the clean shutdown path was not executed.
4. WHEN `live.py` exits abnormally, it SHALL write a structured crash incident record to `logs/incidents/` via an `atexit` handler and/or `signal.signal()` handler for `SIGINT`/`SIGTERM`. The incident record SHALL include: event type (`"unclean_shutdown"`), timestamp (UTC ISO 8601), last known position snapshot, and the exception traceback if available.
5. WHEN `live.py` starts and detects `session_dirty = 1` (from a previous crash), it SHALL log a `[ORDER.MGMT] CRITICAL` entry, notify the operator via Telegram, and require boot reconciliation (SR-01, SR-02) to complete before activating any strategies. Boot reconciliation clears the dirty flag upon successful completion. Additionally, THE Download_Service SHALL perform automatic lightweight reconciliation when it encounters the dirty flag (see Requirement 11, AC-5) — this does NOT require `live.py` to be running, only TWS to be reachable.
6. THE `session_state` table SHALL contain: `session_dirty INTEGER NOT NULL DEFAULT 0`, `session_start_ts TEXT`, `session_end_ts TEXT`, `process_pid INTEGER`.

**Integration Note**: This requirement defines the dirty-flag schema consumed by Requirement 11 (download safety gate). It is implemented as part of **Feature 4.6 (Boot Reconciliation)** — not this feature. The `has_live_positions()` function in `market_hours.py` checks both `strategy_positions` AND `session_dirty` to determine whether position data can be trusted.

### NFR-1: Performance — Pacing Budget Efficiency

THE Download_Service SHALL inherit all pacing behavior from the existing `HistoricalDownloader` (Feature 2.2):
- 11-second minimum delay between successive `reqHistoricalData` calls.
- Maximum compliant chunk duration per bar size.
- No redundant re-downloads (resumability via MetadataIndex).

### NFR-2: Reliability — Graceful Error Handling

THE Download_Service SHALL tolerate individual symbol failures without aborting the batch:
- Connection failures result in clean error reporting, not crashes.
- Per-symbol errors are isolated and reported individually.
- The TWS connection is always properly disconnected on completion (success or failure).

### NFR-3: Cross-Platform Compatibility

THE Download_Service SHALL function identically on Windows and Linux:
- All file paths constructed via `pathlib.Path`.
- No OS-specific path separators or operations.
- CLI argument parsing uses standard library (`argparse`) with no platform-specific behavior.

### NFR-4: Testability — Offline Test Suite

THE Download_Service SHALL be testable without a live TWS connection:
- All TWS interaction is injected via the ResearchClient (mockable).
- Unit tests cover orchestration logic, progress calculation, and error handling.
- Integration tests with `@pytest.mark.live_connection` cover end-to-end TWS interaction.

### NFR-5: Dashboard Non-Blocking

THE Dashboard_Download_Panel SHALL NOT block the FastAPI event loop during download operations:
- Downloads run in a background thread (via `asyncio.to_thread()` or equivalent).
- The dashboard remains responsive to other operator interactions during downloads.
- SSE progress updates are pushed asynchronously.

---

## Edge Cases & Failure Modes

| Edge Case | Expected Behavior |
|-----------|-------------------|
| Download attempted during US market hours (09:30–16:00 ET Mon–Fri) with live positions | MarketHoursError raised; download refused; WARNING logged; no TWS connection attempted |
| Download attempted during US market hours with NO live positions | Condition B satisfied; download permitted; INFO logged |
| Download attempted on a weekend | Condition A satisfied; download proceeds normally at any time |
| Download attempted on a US public holiday (weekday) with no positions | Condition B satisfied; download permitted despite calendar weekday |
| live_state.sqlite has session_dirty = 1 (live.py crashed) and TWS available | Auto-reconciliation: connects to TWS, queries real positions, updates DB, clears dirty flag, then re-evaluates safety gate |
| live_state.sqlite has session_dirty = 1 (live.py crashed) and TWS NOT available | MarketHoursError raised with message directing operator to start TWS; download blocked until TWS accessible |
| live_state.sqlite does not exist | Treated as no live positions and no dirty flag (Condition B satisfied); download proceeds |
| live_state.sqlite is locked or inaccessible | Treated as no live positions (Condition B satisfied); WARNING logged; download proceeds |
| TWS not running when download initiated | Connection timeout after 30s; error reported to caller; no crash |
| Symbol not found in IBKR | Error 354 handled per existing downloader logic; symbol skipped; batch continues |
| Requested date range already fully covered locally | Download-if-missing returns local data immediately; no TWS connection made |
| Partially overlapping date range (some data exists) | Only missing ranges are downloaded; merged with existing via ParquetStore |
| Empty symbol list provided | Immediate return with empty result; INFO log; no connection attempt |
| Download in progress when new request arrives (dashboard) | Second request rejected with informational message |
| Network drop mid-download | Current chunk lost; metadata not updated; clean disconnect; error reported |
| Invalid bar size argument in CLI | Validation error with descriptive message; exit code 1; no connection attempt |
| Start date after end date | Validation error with descriptive message; exit code 1; no connection attempt |
| Single symbol in a multi-symbol batch fails | Failed symbol logged; remaining symbols continue; summary reports per-symbol status |
| Live gateway already connected when dashboard download starts | Dashboard download uses its own independent ResearchClient; no conflict with live gateway |
| Storage path does not exist | ParquetStore creates directory tree (per Feature 2.2 behavior) |
| Download-if-missing with TWS unavailable | Falls back to local-only data if available; logs WARNING; returns None if no local data |

---

## Acceptance Criteria Summary

| ID | Criterion | Verification Method |
|----|-----------|-------------------|
| AC-01 | Download connects to TWS, downloads data, and disconnects without activating any trading components | Integration test: verify no imports from src/live/ (except dashboard); mock TWS returns data |
| AC-02 | CLI `download` subcommand parses arguments and triggers download | Unit test: mock Download_Service; verify argument parsing and delegation |
| AC-03 | Dashboard panel triggers background download and reports progress via SSE | Integration test: FastAPI test client; verify SSE events emitted |
| AC-04 | Multi-symbol batch processes each symbol independently | Unit test: inject mock downloader; verify batch resilience on per-symbol failure |
| AC-05 | Download-if-missing checks local store first, downloads only gaps | Property test: for any existing coverage + requested range, only missing ranges are fetched |
| AC-06 | Progress reporter calculates accurate percentage and ETA | Unit test: feed known chunk completion times; verify calculation correctness |
| AC-07 | All logging uses structured format with [SYSTEM.DATA] domain tag | Unit test: verify log records contain domain field |
| AC-08 | Feature works identically on Windows and Linux | All paths use pathlib.Path; no platform-specific code |
| AC-09 | Dashboard download does not block FastAPI event loop | Integration test: verify concurrent request handling during download |
| AC-10 | Download-if-missing gracefully falls back when TWS unavailable | Unit test: mock connection failure; verify local-only fallback behavior |
| AC-11 | Downloads permitted when market closed OR no live positions; blocked when market open AND positions active; blocked when session_dirty=1 (crash detected) | Unit test: mock time, mock live_state.sqlite; verify all combinations |
| AC-12 | Crash event written to logs/incidents/ when live.py exits abnormally; session_dirty=1 set on startup, cleared on clean shutdown | Implemented in Feature 4.6 (Boot Reconciliation) |

---

## Integration Points with Existing Specs

| Existing Feature | Integration Description |
|-----------------|------------------------|
| Feature 2.1 — Research Connection Client | Download_Service uses ResearchClient for TWS connectivity |
| Feature 2.2 — Historical Data Downloader | Download_Service delegates to HistoricalDownloader, ParquetStore, MetadataIndex |
| Feature 6.2 — FastAPI + HTMX Dashboard | Dashboard_Download_Panel adds a new route/panel to the existing dashboard |
| Feature 3.1 — Vectorbt Screener | Download_If_Missing_Resolver integrates as data source resolver for backtest pipeline |

Changes to existing components are minimal — primarily adding a thin orchestration layer and new access points (CLI subcommand, dashboard route) that compose the existing Feature 2.2 classes.

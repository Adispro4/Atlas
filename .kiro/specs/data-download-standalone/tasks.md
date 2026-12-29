# Implementation Plan: Data Download Standalone

## Overview

This plan implements standalone data download access paths for the existing Historical Data Downloader (Feature 2.2). The implementation follows a leaf-first dependency chain: zero-dependency modules first (exception, progress model, market hours), then modified existing modules (downloader progress callback), then the service layer, resolver, CLI entry point, package wiring, and finally integration tests. Every task includes verification commands. Property-based tests validate universal correctness guarantees from the design document.

## Tasks

- [x] 1. Layer 0 — Leaf modules (no internal dependencies)
  - [x] 1.1 Add `MarketHoursError` exception to `src/core/errors.py`
    - Add the `MarketHoursError(Exception)` class with a `message: str` attribute
    - Add `"MarketHoursError"` to the module's `__all__` list (maintain alphabetical order)
    - **Requirement Trace**: Req 11.1, 11.2
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "from src.core.errors import MarketHoursError; e = MarketHoursError('test'); assert e.message == 'test'"`
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/core/test_errors.py -v`
    - **Verify live:** N/A (no TWS interaction)

  - [x]* 1.2 Write unit tests for `MarketHoursError`
    - Test instantiation with message string
    - Test inheritance from `Exception`
    - Test `message` attribute access
    - **Requirement Trace**: Req 11.1
    - **Files Modified**: `tests/unit/core/test_errors.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_errors.py -v -k "MarketHours"` passes 100%
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/core/test_errors.py -v -k "MarketHours"`
    - **Verify live:** N/A

  - [x] 1.3 Create `src/data/historical/progress.py` with `ProgressEvent` Pydantic model
    - Implement `ProgressEvent(BaseModel)` with strict mode
    - Fields: `event_type` (str), `symbol` (str), `symbols_completed` (int), `symbols_total` (int), `bars_downloaded` (int), `percentage` (float, Field ge=0.0 le=100.0), `eta_seconds` (float|None), `error_message` (str|None), `status` (str)
    - Declare `__all__` with `"ProgressEvent"`
    - **Requirement Trace**: Req 6.1, 6.5
    - **Files Modified**: `src/data/historical/progress.py`
    - **Dependencies**: None (leaf module, Pydantic only)
    - **Testing Criteria**: `python -c "from src.data.historical.progress import ProgressEvent; ProgressEvent(event_type='chunk_complete', symbol='AAPL')"`
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_progress.py -v`
    - **Verify live:** N/A

  - [x]* 1.4 Write unit tests for `ProgressEvent`
    - Test valid construction with all event_type variants ("chunk_complete", "symbol_complete", "batch_complete", "error")
    - Test percentage boundary validation (0.0, 100.0 pass; -1 and 101 raise ValidationError)
    - Test JSON serialization round-trip via `.model_dump_json()` and `.model_validate_json()`
    - Test strict mode rejects int for symbol field
    - **Requirement Trace**: Req 6.1
    - **Files Modified**: `tests/unit/data/historical/test_progress.py`
    - **Dependencies**: Task 1.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_progress.py -v` passes 100%
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_progress.py -v`
    - **Verify live:** N/A

  - [x] 1.5 Create `src/data/historical/market_hours.py` with safety gate functions
    - Implement `is_market_open(*, now: datetime | None = None) -> bool` — returns True when current time is within [09:30, 16:00) US/Eastern on Mon–Fri
    - Implement `has_live_positions(live_state_db_path: Path) -> bool` — queries `strategy_positions` table in `live_state.sqlite` for rows with `ABS(quantity) > 0`; returns False if DB does not exist or is inaccessible (log WARNING). Also checks `session_dirty` flag — if set, returns a sentinel triggering auto-reconciliation at the caller level.
    - Implement `auto_reconcile_positions(live_state_db_path: Path, ibkr_config: IBKRConfig, request_id_dispenser: RequestIdDispenser) -> bool` — connects to TWS, queries actual positions via `reqPositions()`, updates `strategy_positions` in `live_state.sqlite` to match reality, clears `session_dirty = 0`, returns True on success or False if TWS unreachable.
    - Implement `check_download_safety(live_state_db_path: Path, *, ibkr_config: IBKRConfig | None = None, request_id_dispenser: RequestIdDispenser | None = None, now: datetime | None = None) -> None` — performs dirty-flag check (auto-reconciles if needed), then evaluates Condition A (market closed) OR Condition B (no live positions). Raises `MarketHoursError` only when unsafe.
    - Use `zoneinfo.ZoneInfo("US/Eastern")` for timezone conversion
    - Use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}`
    - Declare `__all__` with `"check_download_safety"`, `"is_market_open"`, `"has_live_positions"`, `"auto_reconcile_positions"`
    - **Requirement Trace**: Req 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.7, 11.8, 11.9
    - **Files Modified**: `src/data/historical/market_hours.py`
    - **Dependencies**: Task 1.1 must be complete (imports MarketHoursError)
    - **Testing Criteria**: `python -c "from src.data.historical.market_hours import check_download_safety, is_market_open, has_live_positions, auto_reconcile_positions"`
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_market_hours.py -v`
    - **Verify live:** N/A

  - [x]* 1.6 Write unit tests for `check_download_safety()` and helpers
    - `is_market_open()`: Test weekday 09:30:00 ET returns True; 09:29:59 returns False; 16:00:00 returns False; Saturday returns False
    - `has_live_positions()`: Test returns True when DB has rows with quantity > 0; False when empty; False when DB does not exist; detects session_dirty=1
    - `auto_reconcile_positions()`: Test successful reconciliation clears dirty flag and updates positions; test TWS unreachable returns False
    - `check_download_safety()` — all combinations:
      1. Market closed + no positions → no exception (permitted)
      2. Market closed + positions active → no exception (permitted — Condition A satisfied)
      3. Market open + no positions → no exception (permitted — Condition B satisfied)
      4. Market open + positions active → raises MarketHoursError (both conditions False)
      5. session_dirty=1 + TWS available → auto-reconciles, then re-evaluates
      6. session_dirty=1 + TWS unreachable → raises MarketHoursError
    - Test DST transition dates (March, November) for correct boundary behavior
    - Test DB inaccessible treated as no positions (WARNING logged, no exception)
    - **Requirement Trace**: Req 11.1, 11.2, 11.3, 11.4, 11.5, 11.7, 11.8, 11.9
    - **Files Modified**: `tests/unit/data/historical/test_market_hours.py`
    - **Dependencies**: Task 1.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_market_hours.py -v` passes 100%
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_market_hours.py -v`
    - **Verify live:** N/A

  - [x]* 1.7 Write property test for download safety gate (Property 1)
    - **Property 1: Two-condition safety gate correctness**
    - Generate random (datetime, has_positions) pairs classifying by weekday + US/Eastern time
    - Assert: raises MarketHoursError if and only if market is open AND has_live_positions is True
    - Assert: all other combinations (closed+any, open+no_positions) do NOT raise
    - **Validates: Requirements 11.1, 11.2, 11.3, 11.4**
    - **Requirement Trace**: Req 11.1, 11.2, 11.3, 11.4
    - **Files Modified**: `tests/unit/data/historical/test_market_hours.py`
    - **Dependencies**: Task 1.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_market_hours.py -v -k "property"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_market_hours.py -v -k "property"`
    - **Verify live:** N/A

- [x] 2. Checkpoint — Layer 0 complete
  - **Verify:** `pytest tests/unit/core/test_errors.py tests/unit/data/historical/test_progress.py tests/unit/data/historical/test_market_hours.py -v --tb=short`
  - **Lint:** `ruff check src/core/errors.py src/data/historical/progress.py src/data/historical/market_hours.py`
  - **Format:** `ruff format --check src/core/errors.py src/data/historical/progress.py src/data/historical/market_hours.py`

- [x] 3. Layer 1 — Modify `HistoricalDownloader` for progress callback
  - [x] 3.1 Add `progress_callback` parameter to `download()` and `download_batch()`
    - Add `progress_callback: Callable[[ProgressEvent], None] | None = None` parameter to both methods
    - Import `ProgressEvent` from `src.data.historical.progress`
    - Import `Callable` from `collections.abc`
    - Emit `ProgressEvent` with `event_type="chunk_complete"` after each chunk in `download()`
    - Emit `ProgressEvent` with `event_type="symbol_complete"` after each symbol in `download_batch()`
    - If `progress_callback is None`, skip emission (no-op)
    - **Requirement Trace**: Req 6.1, 6.2, 6.5
    - **Files Modified**: `src/data/historical/downloader.py`
    - **Dependencies**: Task 1.3 must be complete (imports ProgressEvent)
    - **Testing Criteria**: `python -c "from src.data.historical.downloader import HistoricalDownloader; import inspect; sig = inspect.signature(HistoricalDownloader.download); assert 'progress_callback' in sig.parameters"`
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_downloader.py -v`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 3.2 Write unit tests for progress callback integration
    - Mock the progress_callback, verify it receives ProgressEvent instances
    - Verify callback is NOT called when progress_callback is None
    - Verify chunk_complete events contain correct bars_downloaded count
    - Verify symbol_complete events fire after each symbol in batch
    - **Requirement Trace**: Req 6.1, 6.2
    - **Files Modified**: `tests/unit/data/historical/test_downloader.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_downloader.py -v -k "progress"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_downloader.py -v -k "progress"`
    - **Verify live:** N/A

  - [x]* 3.3 Write property test for progress monotonicity (Property 11)
    - **Property 11: Progress percentage is monotonically non-decreasing**
    - Generate random sequences of chunk completion events for batches of 1–100 symbols
    - Assert: each successive ProgressEvent.percentage >= previous percentage
    - **Validates: Requirements 6.1, 6.4**
    - **Requirement Trace**: Req 6.1, 6.4
    - **Files Modified**: `tests/unit/data/historical/test_downloader.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_downloader.py -v -k "property_11"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_downloader.py -v -k "property_11"`
    - **Verify live:** N/A

- [x] 4. Checkpoint — Layer 1 complete
  - **Verify:** `pytest tests/unit/data/historical/test_downloader.py -v --tb=short`
  - **Lint:** `ruff check src/data/historical/downloader.py`
  - **Format:** `ruff format --check src/data/historical/downloader.py`

- [x] 5. Layer 2 — `StandaloneDownloadService`
  - [x] 5.1 Create `src/data/historical/download_service.py` with `StandaloneDownloadService`
    - Implement constructor accepting `ibkr_config: IBKRConfig`, `storage_root: Path`, `metadata_db_path: Path`, `live_state_db_path: Path`, `request_id_dispenser: RequestIdDispenser`, `progress_callback: Callable[[ProgressEvent], None] | None = None`
    - Implement `validate_symbols(raw_symbols: str) -> list[str]` static method (strip/split/reject-empty/regex-validate/length-check)
    - Implement `run_batch(specs, bar_size, start_date, end_date) -> BatchResult` (validate size ≤ 100, call `check_download_safety()` — permits if market closed OR no live positions, connect/download/disconnect lifecycle)
    - Handle empty specs list: return empty BatchResult with WARNING log
    - Use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}`
    - Declare `__all__` with `"StandaloneDownloadService"`
    - **Requirement Trace**: Req 1.1–1.6, 4.1–4.6, 7.1–7.3, 8.1–8.6, 9.1–9.5, 11.1, 11.6
    - **Files Modified**: `src/data/historical/download_service.py`
    - **Dependencies**: Tasks 1.1, 1.3, 1.5, 3.1 must be complete
    - **Testing Criteria**: `python -c "from src.data.historical.download_service import StandaloneDownloadService"`
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_download_service.py -v`
    - **Verify live:** `pytest tests/integration/data/historical/ -m live_connection --run-live`

  - [x]* 5.2 Write unit tests for `StandaloneDownloadService`
    - Test empty batch returns empty BatchResult without connecting
    - Test batch size > 100 raises ValueError without connecting
    - Test market hours block raises MarketHoursError without connecting
    - Test successful batch delegates to HistoricalDownloader and disconnects
    - Test connection failure raises IBKRConnectionError
    - Test disconnect guaranteed even on download failure (try/finally)
    - Test validate_symbols with valid input returns clean list
    - Test validate_symbols rejects empty tokens, unsafe chars, long symbols
    - **Requirement Trace**: Req 1.1, 1.4, 1.5, 4.2, 4.3, 4.6, 11.1
    - **Files Modified**: `tests/unit/data/historical/test_download_service.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_download_service.py -v` passes 100%
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_download_service.py -v`
    - **Verify live:** N/A

  - [x]* 5.3 Write property test for symbol validation (Property 2)
    - **Property 2: Symbol validation rejects all invalid tokens**
    - Generate random comma-separated strings with injected empty tokens, unsafe chars, and >10 char tokens
    - Assert: ValueError raised with offending token(s) identified in message
    - **Validates: Requirements 4.2, 2.6**
    - **Requirement Trace**: Req 4.2, 2.6
    - **Files Modified**: `tests/unit/data/historical/test_download_service.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_download_service.py -v -k "property_2"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_download_service.py -v -k "property_2"`
    - **Verify live:** N/A

  - [x]* 5.4 Write property test for batch size enforcement (Property 3)
    - **Property 3: Batch size enforcement (>100 raises ValueError)**
    - Generate random lists of ContractSpec with length 101–500
    - Assert: ValueError raised without TWS connection attempt
    - **Validates: Requirements 4.3**
    - **Requirement Trace**: Req 4.3
    - **Files Modified**: `tests/unit/data/historical/test_download_service.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_download_service.py -v -k "property_3"` passes
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_download_service.py -v -k "property_3"`
    - **Verify live:** N/A

  - [x]* 5.5 Write property test for guaranteed disconnect (Property 4)
    - **Property 4: Guaranteed disconnect on all exit paths**
    - Generate random batches with injected mock failures at various stages
    - Assert: ResearchClient disconnect called exactly once if connected
    - **Validates: Requirements 1.4**
    - **Requirement Trace**: Req 1.4
    - **Files Modified**: `tests/unit/data/historical/test_download_service.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_download_service.py -v -k "property_4"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_download_service.py -v -k "property_4"`
    - **Verify live:** N/A

  - [x]* 5.6 Write property test for result count equals input count (Property 5)
    - **Property 5: Result count equals input count**
    - Generate random valid batches of length 1–100
    - Assert: len(BatchResult.results) == N and BatchResult.total_contracts == N
    - **Validates: Requirements 4.4, 4.5**
    - **Requirement Trace**: Req 4.4, 4.5
    - **Files Modified**: `tests/unit/data/historical/test_download_service.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_download_service.py -v -k "property_5"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_download_service.py -v -k "property_5"`
    - **Verify live:** N/A

  - [x]* 5.7 Write property test for per-symbol failure isolation (Property 6)
    - **Property 6: Per-symbol failure isolation**
    - Generate random batches with random failure injection (error 354, connection error, server error)
    - Assert: non-failing symbols have status != "failed"
    - **Validates: Requirements 4.4**
    - **Requirement Trace**: Req 4.4
    - **Files Modified**: `tests/unit/data/historical/test_download_service.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_download_service.py -v -k "property_6"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_download_service.py -v -k "property_6"`
    - **Verify live:** N/A

- [x] 6. Checkpoint — Layer 2 complete
  - **Verify:** `pytest tests/unit/data/historical/test_download_service.py -v --tb=short`
  - **Lint:** `ruff check src/data/historical/download_service.py`
  - **Format:** `ruff format --check src/data/historical/download_service.py`
  - **Type check:** `mypy src/data/historical/download_service.py --strict`

- [x] 7. Layer 3 — `DownloadIfMissingResolver`
  - [x] 7.1 Create `src/data/historical/resolver.py` with `DownloadIfMissingResolver` and `ResolverResult`
    - Implement `ResolverResult` plain class with `data: pd.DataFrame | None`, `status: str`, `message: str` attributes
    - Implement `DownloadIfMissingResolver` with constructor accepting `store: ParquetStore`, `download_service: StandaloneDownloadService`
    - Implement `resolve(contract_spec, bar_size, start_date, end_date, mode)` with three modes: `"local_only"`, `"download_if_missing"`, `"force_download"`
    - For partial coverage: calculate gap range and download only missing portion
    - Use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}`
    - Declare `__all__` with `"DownloadIfMissingResolver"`, `"ResolverResult"`
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7
    - **Files Modified**: `src/data/historical/resolver.py`
    - **Dependencies**: Tasks 5.1, 4.1 (ParquetStore) must be complete
    - **Testing Criteria**: `python -c "from src.data.historical.resolver import DownloadIfMissingResolver, ResolverResult"`
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_resolver.py -v`
    - **Verify live:** N/A

  - [x]* 7.2 Write unit tests for `DownloadIfMissingResolver`
    - Test local_only mode returns local data without connecting
    - Test local_only mode returns None when no local data (status="not_found")
    - Test download_if_missing with full local coverage returns local data (no TWS call)
    - Test download_if_missing with partial coverage downloads only gap
    - Test download_if_missing with no local data downloads full range
    - Test download_if_missing with TWS failure falls back to local (status="partial_local_only")
    - Test force_download raises IBKRConnectionError on TWS failure
    - Test force_download re-downloads regardless of local state
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.6, 5.7
    - **Files Modified**: `tests/unit/data/historical/test_resolver.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_resolver.py -v` passes 100%
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/unit/data/historical/test_resolver.py -v`
    - **Verify live:** N/A

  - [x]* 7.3 Write property test for full local coverage skips TWS (Property 7)
    - **Property 7: Full local coverage skips TWS**
    - Generate random date ranges where mock ParquetStore reports full coverage
    - Assert: StandaloneDownloadService.run_batch() is never called
    - **Validates: Requirements 5.2**
    - **Requirement Trace**: Req 5.2
    - **Files Modified**: `tests/unit/data/historical/test_resolver.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_resolver.py -v -k "property_7"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_resolver.py -v -k "property_7"`
    - **Verify live:** N/A

  - [x]* 7.4 Write property test for partial coverage downloads only gaps (Property 8)
    - **Property 8: Partial coverage downloads only gaps**
    - Generate random date ranges with partial-overlap local data
    - Assert: download request covers only (local_end, end_date] — not full range
    - **Validates: Requirements 5.3**
    - **Requirement Trace**: Req 5.3
    - **Files Modified**: `tests/unit/data/historical/test_resolver.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_resolver.py -v -k "property_8"` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/data/historical/test_resolver.py -v -k "property_8"`
    - **Verify live:** N/A

- [x] 8. Checkpoint — Layer 3 complete
  - **Verify:** `pytest tests/unit/data/historical/test_resolver.py -v --tb=short`
  - **Lint:** `ruff check src/data/historical/resolver.py`
  - **Format:** `ruff format --check src/data/historical/resolver.py`
  - **Type check:** `mypy src/data/historical/resolver.py --strict`

- [x] 9. Layer 4 — CLI entry point `research.py`
  - [x] 9.1 Create `research.py` at project root with download subcommand
    - Implement `_build_parser()` with top-level `--config` arg and subcommands: `download`, `backtest` (stub), `generate` (stub), `registry` (stub)
    - Download subcommand args: `--symbols` (required), `--bar-size` (default "1 day"), `--start` (required, YYYYMMDD), `--end` (optional, default today), `--sec-type` (default "STK"), `--exchange` (default "SMART"), `--currency` (default "USD")
    - `--sec-type` accepts "STK", "OPT", "FUT" at parse time but OPT/FUT raise "Not yet implemented — use the programmatic API for options/futures downloads" with exit code 1. Only STK is wired end-to-end in this release.
    - Implement `_cmd_download(args, config) -> int` with validation, service invocation, error handling
    - Implement `main()`: parse args, load config, dispatch subcommand
    - Wire progress_callback to structured INFO logging
    - Use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}`
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 7.1, 7.2, 8.1, 8.2, 8.3
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `python research.py --help` shows download subcommand
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/test_research_cli.py -v`
    - **Verify live:** `python research.py download --symbols AAPL --bar-size "1 day" --start 20240101 --end 20240107` (requires TWS)

  - [x]* 9.2 Write unit tests for CLI argument parsing and dispatch
    - Test valid args produce correct namespace
    - Test missing --symbols causes SystemExit
    - Test invalid bar-size rejected with descriptive error
    - Test start >= end rejected with descriptive error
    - Test invalid date format rejected
    - Test --sec-type OPT raises "Not yet implemented" with exit code 1
    - Test _cmd_download calls service with correct parameters (mock service)
    - Test MarketHoursError handled gracefully (exit code 1, descriptive log)
    - Test IBKRConnectionError handled gracefully (exit code 1, descriptive log)
    - **Requirement Trace**: Req 2.1, 2.2, 2.6, 2.7, 2.8
    - **Files Modified**: `tests/unit/test_research_cli.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/test_research_cli.py -v` passes 100%
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/unit/test_research_cli.py -v`
    - **Verify live:** N/A

  - [x]* 9.3 Write property test for date validation (Property 9)
    - **Property 9: Date validation rejects start >= end**
    - Generate random date pairs where start >= end
    - Assert: CLI validation rejects with descriptive error and exit code 1
    - **Validates: Requirements 2.8**
    - **Requirement Trace**: Req 2.8
    - **Files Modified**: `tests/unit/test_research_cli.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/test_research_cli.py -v -k "property_9"` passes
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/test_research_cli.py -v -k "property_9"`
    - **Verify live:** N/A

  - [x]* 9.4 Write property test for bar-size validation (Property 10)
    - **Property 10: Bar-size validation rejects unknown values**
    - Generate random strings that are NOT in the valid bar sizes set
    - Assert: CLI validation rejects with descriptive error listing valid options
    - **Validates: Requirements 2.7**
    - **Requirement Trace**: Req 2.7
    - **Files Modified**: `tests/unit/test_research_cli.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/test_research_cli.py -v -k "property_10"` passes
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/test_research_cli.py -v -k "property_10"`
    - **Verify live:** N/A

- [x] 10. Checkpoint — Layer 4 complete
  - **Verify:** `pytest tests/unit/test_research_cli.py -v --tb=short`
  - **Lint:** `ruff check research.py`
  - **Format:** `ruff format --check research.py`

- [x] 11. Layer 5 — Package wiring
  - [x] 11.1 Update `src/data/historical/__init__.py` exports
    - Add imports for `ProgressEvent`, `StandaloneDownloadService`, `DownloadIfMissingResolver`, `ResolverResult`, `check_market_hours`
    - Update `__all__` list with new public symbols (maintain alphabetical order)
    - **Requirement Trace**: Req 9.4, 9.5
    - **Files Modified**: `src/data/historical/__init__.py`
    - **Dependencies**: Tasks 1.3, 1.5, 5.1, 7.1 must be complete
    - **Testing Criteria**: `python -c "from src.data.historical import StandaloneDownloadService, DownloadIfMissingResolver, ProgressEvent, ResolverResult, check_market_hours"`
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_historical_package_init.py -v`
    - **Verify live:** N/A

  - [x]* 11.2 Write import smoke test for updated package API
    - Verify all new symbols are importable from `src.data.historical`
    - Verify `__all__` matches actual public API (alphabetically sorted)
    - Verify no forbidden imports from `src/live/`
    - **Requirement Trace**: Req 9.4
    - **Files Modified**: `tests/unit/data/historical/test_historical_package_init.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/historical/test_historical_package_init.py -v` passes 100%
    - **Estimated Complexity**: Low
    - **Verify offline:** `pytest tests/unit/data/historical/test_historical_package_init.py -v`
    - **Verify live:** N/A

- [x] 12. Layer 6 — Integration tests
  - [x]* 12.1 Write end-to-end integration test with mocked ResearchClient
    - Test full CLI → StandaloneDownloadService → MockDownloader pipeline
    - Verify Parquet files written to tmp directory
    - Verify metadata updated
    - Verify progress events emitted
    - Mark with `@pytest.mark.integration`
    - **Requirement Trace**: AC-01, AC-02, AC-04, AC-06
    - **Files Modified**: `tests/integration/data/historical/test_download_service_e2e.py`
    - **Dependencies**: Tasks 5.1, 9.1, 11.1 must be complete
    - **Testing Criteria**: `pytest tests/integration/data/historical/test_download_service_e2e.py -v` passes
    - **Estimated Complexity**: High
    - **Verify offline:** `pytest tests/integration/data/historical/test_download_service_e2e.py -v`
    - **Verify live:** N/A (uses mocked client)

  - [x]* 12.2 Write resolver integration test with ParquetStore round-trip
    - Create local Parquet data via ParquetStore, call resolver, verify gap-only download
    - Verify merged DataFrame covers full requested range
    - Mark with `@pytest.mark.integration`
    - **Requirement Trace**: AC-05, AC-10
    - **Files Modified**: `tests/integration/data/historical/test_resolver_e2e.py`
    - **Dependencies**: Tasks 7.1, 11.1 must be complete
    - **Testing Criteria**: `pytest tests/integration/data/historical/test_resolver_e2e.py -v` passes
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/integration/data/historical/test_resolver_e2e.py -v`
    - **Verify live:** N/A (uses mocked client)

  - [x]* 12.3 Write live connection integration test (manual/CI-excluded)
    - Test real ResearchClient connect → StandaloneDownloadService.run_batch() → disconnect for 1 symbol, 1 day
    - Verify Parquet file created with canonical schema
    - Mark with `@pytest.mark.live_connection`
    - **Requirement Trace**: AC-01, NFR-4
    - **Files Modified**: `tests/integration/data/historical/test_download_service_live.py`
    - **Dependencies**: Tasks 5.1, 11.1, 8.2 (conftest --run-live) must be complete
    - **Testing Criteria**: `pytest tests/integration/data/historical/test_download_service_live.py -m live_connection --run-live -v` passes with paper TWS running
    - **Estimated Complexity**: Medium
    - **Verify offline:** `pytest tests/integration/data/historical/ -v` (live tests auto-skipped)
    - **Verify live:** `pytest tests/integration/data/historical/test_download_service_live.py -m live_connection --run-live -v`

- [x] 13. Final Checkpoint — All tests pass
  - **Verify offline:** `pytest tests/unit/data/historical/ tests/unit/core/test_errors.py tests/unit/test_research_cli.py -v --tb=short`
  - **Lint:** `ruff check src/data/historical/ src/core/errors.py research.py`
  - **Format:** `ruff format --check src/data/historical/ src/core/errors.py research.py`
  - **Type check:** `mypy src/data/historical/ --strict`
  - **Live (manual):** `pytest tests/integration/ -m live_connection --run-live -v`

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation before progression
- Property tests validate universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- The dashboard download panel (Requirement 3) is explicitly deferred to Phase 6.2 per the design document — no tasks for it here
- CLI OPT/FUT download support is deferred — `--sec-type OPT/FUT` is accepted but raises "Not yet implemented" in this release
- All file paths use `pathlib.Path` for cross-platform compatibility
- All logging uses structured format with `[SYSTEM.DATA]` domain tag
- No imports from `src/live/` permitted in any new module
- No `print()` statements anywhere — all output via `logging` framework
- The dependency chain is strictly leaf-first: errors.py → progress.py + market_hours.py → downloader.py → download_service.py → resolver.py + research.py → __init__.py → integration tests
- Integration tests (Task 12.3) MUST use a real TWS/IB Gateway paper connection — no mock TWS socket simulators

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.3", "1.5"] },
    { "id": 1, "tasks": ["1.2", "1.4", "1.6", "1.7"] },
    { "id": 2, "tasks": ["3.1"] },
    { "id": 3, "tasks": ["3.2", "3.3"] },
    { "id": 4, "tasks": ["5.1"] },
    { "id": 5, "tasks": ["5.2", "5.3", "5.4", "5.5", "5.6", "5.7"] },
    { "id": 6, "tasks": ["7.1", "9.1"] },
    { "id": 7, "tasks": ["7.2", "7.3", "7.4", "9.2", "9.3", "9.4"] },
    { "id": 8, "tasks": ["11.1"] },
    { "id": 9, "tasks": ["11.2", "12.1", "12.2", "12.3"] }
  ]
}
```

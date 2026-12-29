# Implementation Plan: Zipline Bundle Ingest (Feature 3.2)

## Overview

Implements `src/backtest/zipline_bundle_ingest.py` — a module that reads OHLCV data from the existing ParquetStore and compiles Zipline-compatible bcolz bundles (daily + minute resolution, per security type). Uses streaming generators for bounded memory, atomic writes for data safety, and deferred imports to avoid polluting the live path.

Build order follows a strict leaf-first, bottom-up approach: exceptions → ParquetStore extension → pure utility functions → calendar/compat → atomic write → generators → bundle compilation → orchestration → integration.

## Tasks

- [x] 1. Exception hierarchy and ParquetStore extension
  - [x] 1.1 Add BundleIngestError and ZiplineCompatibilityError to src/core/errors.py
    - Add `BundleIngestError(Exception)` with `message: str` constructor and instance attribute
    - Add `ZiplineCompatibilityError(BundleIngestError)` as subclass
    - Update `__all__` in `src/core/errors.py` to export both new classes
    - Update `src/core/__init__.py` if it re-exports from errors
    - **Requirement Trace**: Req 13.1, 13.2, 13.5
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `uv run ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x]* 1.2 Write unit tests for exception hierarchy
    - Test `BundleIngestError` stores message, is subclass of `Exception`
    - Test `ZiplineCompatibilityError` is subclass of `BundleIngestError`
    - Test `str()` representation includes the message
    - Test both exceptions propagate without being caught by generic handlers
    - **Requirement Trace**: Req 13.1, 13.2, 13.5
    - **Files Modified**: `tests/unit/core/test_errors.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/core/test_errors.py -v -k "BundleIngest or ZiplineCompat"`
    - **Estimated Complexity**: Low

  - [x] 1.3 Add `list_symbols()` method to ParquetStore
    - Implement `list_symbols(self, sec_type: str, bar_size: str) -> list[str]`
    - Glob directory names under `{root}/historical/{sec_type}/` that contain a file matching the compact bar_size pattern
    - Return sorted unique list of symbol names
    - Log at DEBUG level with `[SYSTEM.DATA]` domain tag
    - **Requirement Trace**: Req 4.1, 5.1, 14.1
    - **Files Modified**: `src/data/historical/parquet_store.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `uv run ruff check src/data/historical/parquet_store.py`
    - **Estimated Complexity**: Low

  - [x]* 1.4 Write unit tests for ParquetStore.list_symbols()
    - Test empty directory returns empty list
    - Test populated directory returns sorted symbols
    - Test multiple sec_types are isolated (STK vs OPT)
    - Test missing sec_type directory returns empty list (no exception)
    - Test deduplication — same symbol not repeated
    - Test only symbols with matching bar_size data are returned
    - **Requirement Trace**: Req 4.1, 5.1
    - **Files Modified**: `tests/unit/data/historical/test_parquet_store_list_symbols.py`
    - **Dependencies**: Task 1.3 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/data/historical/test_parquet_store_list_symbols.py -v`
    - **Estimated Complexity**: Medium

  - [x]* 1.5 Write property test for deterministic symbol discovery (Property 1 partial)
    - **Property 1: Deterministic SID Assignment (discovery invariant)**
    - For any set of symbol directories created on disk, `list_symbols()` always returns them in sorted order
    - Use Hypothesis to generate random sets of valid symbol names, create directories, assert sorted output
    - **Requirement Trace**: Req 4.5, 9.2
    - **Files Modified**: `tests/unit/data/historical/test_parquet_store_list_symbols.py`
    - **Dependencies**: Task 1.3 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/data/historical/test_parquet_store_list_symbols.py -v -k "property"`
    - **Estimated Complexity**: Medium

- [x] 2. Checkpoint — Validate Block 1
  - Ensure all tests pass, ask the user if questions arise.
  - Run: `uv run pytest tests/unit/core/test_errors.py tests/unit/data/historical/test_parquet_store_list_symbols.py -v`
  - Run: `uv run ruff check src/core/errors.py src/data/historical/parquet_store.py`

- [x] 3. Pure utility functions — symbol validation and SID assignment
  - [x] 3.1 Create src/backtest/zipline_bundle_ingest.py with module skeleton and utility functions
    - Create the module file with module-level constants: `_DOMAIN`, `_BUNDLE_CONFIG`, `_SYMBOL_MIN_LENGTH`, `_SYMBOL_MAX_LENGTH`, `_UNSAFE_SYMBOL_PATTERN`
    - Implement `_validate_symbol(self, symbol: str) -> bool` — reject symbols with unsafe chars or outside 1-10 length
    - Implement `_assign_sids(self, symbols: list[str]) -> dict[str, int]` — sort alphabetically, assign sequential ints from 0
    - All Zipline imports deferred (none at module level)
    - Include logger setup with `logging.getLogger(__name__)`
    - Include module docstring documenting the ZIPLINE_ROOT env var side-effect
    - **Requirement Trace**: Req 4.5, 4.6, 5.7, 8.1, 9.2, 10.1
    - **Files Modified**: `src/backtest/zipline_bundle_ingest.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_bundle_ingest.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.2 Write property test for deterministic SID assignment (Property 1)
    - **Property 1: Deterministic SID Assignment**
    - For any list of unique symbol strings (1-10 chars, safe chars), sorting alphabetically and assigning sequential SIDs from 0 produces the same mapping regardless of input order, and all SIDs are unique
    - Use `st.lists(st.text(alphabet=string.ascii_uppercase+string.digits, min_size=1, max_size=10), unique=True, min_size=1)`
    - **Requirement Trace**: Req 4.5, 9.2
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "property_1"`
    - **Estimated Complexity**: Medium

  - [x]* 3.3 Write property test for symbol validation correctness (Property 2)
    - **Property 2: Symbol Validation Correctness**
    - For any string with unsafe characters (`/\<>:"|?*\x00`) or outside 1-10 length: must reject
    - For any string of 1-10 safe characters: must accept
    - Use separate strategies for valid and invalid symbols
    - **Requirement Trace**: Req 4.6, 5.7
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "property_2"`
    - **Estimated Complexity**: Medium

  - [x]* 3.4 Write unit tests for _validate_symbol and _assign_sids
    - Test specific known-good symbols pass validation (AAPL, BRK.B, 600519)
    - Test empty string, too-long string, null byte, path separators, pipe, colon fail
    - Test _assign_sids with ["MSFT", "AAPL", "GOOG"] → {AAPL: 0, GOOG: 1, MSFT: 2}
    - Test _assign_sids with empty list returns empty dict
    - Test _assign_sids produces unique values (no collisions)
    - Test _assign_sids is idempotent (same input always same output)
    - **Requirement Trace**: Req 4.5, 4.6, 5.7, 9.2
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "validate_symbol or assign_sids"`
    - **Estimated Complexity**: Low

- [x] 4. Checkpoint — Validate Block 2
  - Ensure all tests pass, ask the user if questions arise.
  - Run: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v`
  - Run: `uv run ruff check src/backtest/zipline_bundle_ingest.py`

- [x] 5. Calendar resolution, compatibility check, and compat artifact
  - [x] 5.1 Implement _resolve_calendar_getter and _check_zipline_imports
    - `_resolve_calendar_getter(self) -> Callable[[str], Any]`: try `import exchange_calendars`, fall back to `import trading_calendars`; log INFO with resolved package name
    - `_get_calendar(self, calendar_name: str) -> Any`: use stored `self._calendar_getter` from constructor
    - `_check_zipline_imports(self) -> None`: deferred import of `zipline.data.bundles` and `zipline.data.bcolz_daily_bars`; raise `ZiplineCompatibilityError` on `ImportError`/`ModuleNotFoundError` with CRITICAL log
    - All zipline/calendar imports inside function bodies (deferred)
    - Raise `ZiplineCompatibilityError` if BOTH calendar libraries unavailable
    - **Requirement Trace**: Req 1.1, 1.2, 1.4, 3.2, 3.4, 8.1, 8.2
    - **Files Modified**: `src/backtest/zipline_bundle_ingest.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_bundle_ingest.py`
    - **Estimated Complexity**: Medium

  - [x] 5.2 Implement _write_compat_artifact and check_compatibility()
    - `_write_compat_artifact(self, result: dict[str, Any]) -> None`: write JSON to `{ZIPLINE_ROOT}/zipline_compat_check.json` with keys: python_version, zipline_version, timestamp, status
    - `check_compatibility(self) -> dict[str, Any]`: ensure ZIPLINE_ROOT exists first (R1.5), call `_check_zipline_imports()`, build result dict, write artifact, return on success or raise on failure
    - Artifact written AFTER directory creation (ordering dependency per R1.5)
    - **Requirement Trace**: Req 1.3, 1.5, 2.3, 10.5
    - **Files Modified**: `src/backtest/zipline_bundle_ingest.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_bundle_ingest.py`
    - **Estimated Complexity**: Medium

  - [x]* 5.3 Write property test for compatibility artifact completeness (Property 3)
    - **Property 3: Compatibility Artifact Completeness**
    - For any Python version string and zipline version (string or None), the artifact JSON must contain exactly keys: python_version, zipline_version, timestamp, status; with status in {"pass", "fail"}
    - **Requirement Trace**: Req 1.3
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "property_3"`
    - **Estimated Complexity**: Medium

  - [x]* 5.4 Write property test for deferred import isolation (Property 8)
    - **Property 8: Deferred Import Isolation**
    - Importing `src.backtest.zipline_bundle_ingest` must succeed without triggering Zipline code execution
    - Verify no `zipline` key in `sys.modules` after import
    - Verify module-level attributes (`_BUNDLE_CONFIG`, `_DOMAIN`, `ZiplineBundleIngest`) are accessible
    - **Requirement Trace**: Req 8.1, 8.2, 8.3
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "property_8"`
    - **Estimated Complexity**: Low

  - [x]* 5.5 Write unit tests for calendar resolution and compatibility check
    - Test exchange_calendars success path (mock import)
    - Test fallback to trading_calendars when exchange_calendars raises ImportError (mock)
    - Test both unavailable raises ZiplineCompatibilityError
    - Test check_compatibility writes artifact on success (verify JSON file contents)
    - Test check_compatibility writes fail artifact and raises on import failure
    - Test CRITICAL log emitted on compatibility failure (caplog fixture)
    - Test INFO log emitted with resolved calendar package name
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 1.5, 3.2, 3.4
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Tasks 5.1, 5.2 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "compat or calendar"`
    - **Estimated Complexity**: Medium

- [x] 6. Checkpoint — Validate Block 3
  - Ensure all tests pass, ask the user if questions arise.
  - Run: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "compat or calendar or import or artifact or property_3 or property_8"`
  - Run: `uv run ruff check src/backtest/zipline_bundle_ingest.py`

- [x] 7. Atomic write infrastructure
  - [x] 7.1 Implement _resolve_zipline_root and _atomic_bundle_write
    - `_resolve_zipline_root(self) -> Path`: resolve `{project_root}/data/zipline_bundles/` as absolute path, create dir (including parents) if needed, set `os.environ["ZIPLINE_ROOT"]` idempotently (only if not already set by this instance)
    - `_atomic_bundle_write(self, bundle_name: str, write_fn: Callable[[Path], None]) -> None`: create temp staging dir on same volume as ZIPLINE_ROOT, invoke write_fn(staging_path), on success `shutil.move()` staging → final; on any exception: delete staging dir if exists, preserve original bundle, raise `BundleIngestError` with context
    - Use `pathlib.Path` exclusively; `Path.resolve()` for absolute; handle Windows drive letters
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 2.5, 6.1, 6.2, 6.3, 6.4, 11.1, 11.2, 11.3, 11.4
    - **Files Modified**: `src/backtest/zipline_bundle_ingest.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_bundle_ingest.py`
    - **Estimated Complexity**: High

  - [x]* 7.2 Write property test for atomic rebuild preserves previous on failure (Property 4)
    - **Property 4: Atomic Rebuild Preserves Previous on Failure**
    - For any bundle name with existing valid directory, if write_fn raises any exception, the original directory content must remain byte-identical and no temp directory must remain on the filesystem
    - Parameterize with: `OSError`, `RuntimeError`, `BundleIngestError`, `KeyboardInterrupt`
    - **Requirement Trace**: Req 6.2, 6.3
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "property_4"`
    - **Estimated Complexity**: High

  - [x]* 7.3 Write unit tests for _resolve_zipline_root and _atomic_bundle_write
    - Test ZIPLINE_ROOT env var is set to correct resolved absolute path
    - Test directory is created if it doesn't exist (including parents)
    - Test idempotent — second call returns same path without modifying env var
    - Test successful atomic write replaces target directory with new content
    - Test failed write preserves original directory content unchanged
    - Test failed write cleans up temp staging directory
    - Test BundleIngestError raised on write failure with descriptive message
    - Test Path.resolve() handles relative project_root correctly
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.5, 6.2, 6.3, 11.3
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "zipline_root or atomic"`
    - **Estimated Complexity**: Medium

- [x] 8. Checkpoint — Validate Block 4
  - Ensure all tests pass, ask the user if questions arise.
  - Run: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "atomic or zipline_root or resolve or property_4"`
  - Run: `uv run ruff check src/backtest/zipline_bundle_ingest.py`

- [x] 9. Streaming data generators
  - [x] 9.1 Implement _daily_data_generator
    - `_daily_data_generator(self, symbols: list[str], sec_type: str, sid_map: dict[str, int]) -> Generator[tuple[int, pd.DataFrame], None, None]`
    - Yield `(sid, df)` tuples one at a time — load from `ParquetStore.read(symbol, sec_type, "1 day")`, yield, then proceed to next (streaming, no accumulation)
    - Skip symbols returning None with WARNING log including `[SYSTEM.DATA]` domain tag
    - Raise `BundleIngestError` immediately on `ParquetStore.read()` exceptions (fail-fast, no partial bundles)
    - Log per-symbol progress at DEBUG level: `Processing symbol 15/47: AAPL`
    - **Requirement Trace**: Req 4.1, 4.2, 4.4, 4.7, 7.5, 14.1, 14.2, 14.3
    - **Files Modified**: `src/backtest/zipline_bundle_ingest.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_bundle_ingest.py`
    - **Estimated Complexity**: Medium

  - [x] 9.2 Implement _minute_data_generator
    - `_minute_data_generator(self, symbols: list[str], sec_type: str, sid_map: dict[str, int], calendar: Any) -> Generator[tuple[int, pd.DataFrame], None, None]`
    - Same streaming pattern as daily, but reads with configured `self._base_bar_interval`
    - Filter minute bars: retain only timestamps that are valid trading minutes per exchange calendar
    - Log aggregate count of discarded out-of-session bars at WARNING level (once per symbol, not per bar)
    - Same fail-fast on `ParquetStore.read()` exceptions
    - Same per-symbol DEBUG progress logging
    - **Requirement Trace**: Req 5.1, 5.2, 5.4, 5.5, 5.6, 5.8, 7.5, 14.2, 14.3
    - **Files Modified**: `src/backtest/zipline_bundle_ingest.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_bundle_ingest.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.3 Write property test for minute data calendar alignment (Property 5)
    - **Property 5: Minute Data Calendar Alignment**
    - For any DataFrame with UTC minute timestamps and valid exchange calendar, after alignment filtering, all remaining timestamps correspond to valid trading minutes on that calendar
    - Use mock calendar with known session boundaries (09:30–16:00 ET weekdays)
    - Generate random minute timestamps spanning weekends and after-hours to verify filtering
    - **Requirement Trace**: Req 5.5
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 9.2 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "property_5"`
    - **Estimated Complexity**: High

  - [x]* 9.4 Write property test for streaming generator memory bound (Property 6)
    - **Property 6: Streaming Generator Memory Bound**
    - For any list of N symbols, the generator yields one (sid, df) at a time
    - Verify via mock ParquetStore that `read()` is called sequentially (call N observed only after yield N-1 consumed)
    - No pre-fetching or bulk loading
    - **Requirement Trace**: Req 14.2, 14.3, 5.6
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "property_6"`
    - **Estimated Complexity**: Medium

  - [x]* 9.5 Write property test for asset metadata date range accuracy (Property 7)
    - **Property 7: Asset Metadata Date Range Accuracy**
    - For any symbol's DataFrame with UTC DatetimeIndex, the start_date equals `df.index.min()` and end_date equals `df.index.max()`
    - Generate random OHLCV DataFrames with varying date ranges via Hypothesis
    - **Requirement Trace**: Req 9.3
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "property_7"`
    - **Estimated Complexity**: Medium

  - [x]* 9.6 Write unit tests for data generators
    - Test _daily_data_generator yields correct (sid, df) tuples in SID order
    - Test None symbols are skipped with WARNING log (verify via caplog)
    - Test ParquetStore.read() exception aborts with BundleIngestError (not caught)
    - Test _minute_data_generator filters out-of-session bars correctly
    - Test _minute_data_generator WARNING log includes discard count
    - Test streaming pattern — mock ParquetStore verifies sequential read() calls
    - Test DEBUG progress log emitted per symbol
    - **Requirement Trace**: Req 4.1, 4.4, 4.7, 5.5, 5.8, 7.5, 14.2
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Tasks 9.1, 9.2 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "generator or daily_data or minute_data"`
    - **Estimated Complexity**: Medium

- [x] 10. Checkpoint — Validate Block 5
  - Ensure all tests pass, ask the user if questions arise.
  - Run: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "generator or daily_data or minute_data or property_5 or property_6 or property_7"`
  - Run: `uv run ruff check src/backtest/zipline_bundle_ingest.py`

- [x] 11. Bundle compilation methods
  - [x] 11.1 Implement ingest_daily_bundle()
    - Orchestrates daily bundle write for one bundle_name (from `_BUNDLE_CONFIG`)
    - Calls `list_symbols()` → `_validate_symbol()` each → `_assign_sids()` → `_atomic_bundle_write()` with daily writer
    - Inside write_fn: deferred import of `BcolzDailyBarWriter` + `AssetDBWriter`, construct writer, feed `_daily_data_generator`
    - Register bundle with Zipline's bundle registry via deferred `zipline.data.bundles.register()` call (R3.1)
    - Write asset metadata via `AssetDBWriter` (exchange, currency, start/end dates per R9)
    - Raise `BundleIngestError` if zero valid symbols after filtering (R4.8)
    - Return summary dict: `symbols_processed`, `bars_written`, `date_range`, `elapsed_seconds`
    - Log INFO start/completion with `[SYSTEM.DATA]` domain tag; per-symbol DEBUG progress (R7.5)
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 4.1, 4.2, 4.3, 4.5, 4.6, 4.7, 4.8, 6.1, 6.4, 7.2, 9.1, 9.2, 9.3, 9.4, 10.1, 10.2, 10.5
    - **Files Modified**: `src/backtest/zipline_bundle_ingest.py`
    - **Dependencies**: Tasks 9.1, 7.1, 5.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_bundle_ingest.py`
    - **Estimated Complexity**: High

  - [x] 11.2 Implement ingest_minute_bundle()
    - Same pattern as daily but uses `BcolzMinuteBarWriter` and configured `self._base_bar_interval`
    - Passes resolved calendar (from `self._calendar_getter`) to `_minute_data_generator` for alignment filtering
    - Register bundle with Zipline's registry (same deferred registration pattern as daily)
    - Write asset metadata with accurate start/end dates from minute data
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 5.1, 5.2, 5.3, 5.5, 5.6, 5.7, 5.8, 5.9, 6.1, 6.4, 7.2, 9.1, 9.2, 9.3, 9.4, 10.1, 10.2, 10.3, 10.5
    - **Files Modified**: `src/backtest/zipline_bundle_ingest.py`
    - **Dependencies**: Tasks 9.2, 11.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_bundle_ingest.py`
    - **Estimated Complexity**: High

  - [x]* 11.3 Write unit tests for ingest_daily_bundle and ingest_minute_bundle
    - Test happy path with mocked Zipline writers and ParquetStore (verify writer.write() called with generator)
    - Test zero valid symbols raises BundleIngestError (R4.8, R5.9)
    - Test ParquetStore.read() exception aborts entire bundle — no partial write visible
    - Test symbols returning None are skipped (counted in summary, not in errors)
    - Test asset metadata written with correct exchange and date range per symbol
    - Test Zipline bundle registration called with correct bundle_name and calendar (R3.1)
    - Test INFO logs emitted at start/completion with `[SYSTEM.DATA]` domain tag
    - Test summary dict has correct keys and accurate counts
    - **Requirement Trace**: Req 3.1, 4.1, 4.7, 4.8, 5.8, 5.9, 9.1, 9.3, 10.2
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "ingest_daily or ingest_minute"`
    - **Estimated Complexity**: High

- [x] 12. Top-level orchestration
  - [x] 12.1 Implement ZiplineBundleIngest constructor and refresh()
    - Constructor: accept `parquet_store: ParquetStore`, `project_root: Path`, `base_bar_interval: str = "5 mins"`
    - Store as instance attrs; call `_resolve_calendar_getter()` at construction time and store result as `self._calendar_getter` (one-time init cost per architectural parameter #4)
    - `refresh(self, sec_type: str | None = None) -> dict[str, Any]`: call `_resolve_zipline_root()`, `_check_zipline_imports()`, then loop over `_BUNDLE_CONFIG` calling `ingest_daily_bundle()` + `ingest_minute_bundle()` for each matching sec_type; aggregate summary
    - Support `sec_type` filter: if provided, rebuild only bundles whose config `sec_type` matches
    - Return summary: `bundles_rebuilt`, `total_symbols`, `total_bars`, `elapsed_seconds`
    - Log INFO overall start/completion with `[SYSTEM.DATA]` domain tag
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 10.1, 10.2, 10.4, 12.4
    - **Files Modified**: `src/backtest/zipline_bundle_ingest.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_bundle_ingest.py`
    - **Estimated Complexity**: Medium

  - [x]* 12.2 Write unit tests for ZiplineBundleIngest constructor and refresh()
    - Test constructor stores injected dependencies correctly
    - Test constructor calls `_resolve_calendar_getter()` and stores result on self
    - Test refresh() with all bundles invokes ingest_daily + ingest_minute for each security type (mock)
    - Test refresh(sec_type="STK") only rebuilds ibkr_stk bundle (mock)
    - Test refresh(sec_type="FUT") only rebuilds ibkr_fut bundle
    - Test BundleIngestError raised inside `ingest_daily_bundle` propagates through `refresh()` uncaught (R13.4)
    - Test ZiplineCompatibilityError from `_check_zipline_imports()` propagates uncaught (R13.4)
    - Test summary dict has correct keys (`bundles_rebuilt`, `total_symbols`, `total_bars`, `elapsed_seconds`)
    - Test INFO logging at refresh start/completion with `[SYSTEM.DATA]` domain
    - Test no asyncio or threading imports used (R12.4 — verify via `sys.modules` inspection)
    - **Requirement Trace**: Req 7.1, 7.3, 7.4, 10.2, 10.4, 12.4, 13.4
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 12.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "constructor or refresh"`
    - **Estimated Complexity**: Medium

- [x] 13. Checkpoint — Validate Block 6
  - Ensure all tests pass, ask the user if questions arise.
  - Run: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v`
  - Run: `uv run ruff check src/backtest/zipline_bundle_ingest.py`

- [x] 14. Integration and exports
  - [x] 14.1 Update src/backtest/__init__.py with ZiplineBundleIngest export
    - Import `ZiplineBundleIngest` from `src.backtest.zipline_bundle_ingest`
    - Add to `__all__` list (keep alphabetically sorted)
    - Ensure import does NOT trigger Zipline loading (deferred imports guarantee this)
    - **Requirement Trace**: Req 8.3, 12.1, 12.2, 12.3
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Task 12.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/__init__.py`
    - **Estimated Complexity**: Low

  - [x]* 14.2 Write import isolation integration test
    - Verify `from src.backtest import ZiplineBundleIngest` succeeds without zipline installed
    - Verify no `src.live` modules imported transitively (inspect `sys.modules`)
    - Verify no `src.dashboard` or `src.notifications` modules imported
    - Verify no network connections established (no socket in sys.modules)
    - Verify no `asyncio` or `threading` event loops created (R12.4)
    - Verify no `print()` calls in module (R10.6 — AST scan or ruff enforcement)
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 10.6, 12.1, 12.2, 12.3, 12.4
    - **Files Modified**: `tests/unit/backtest/test_zipline_bundle_ingest.py`
    - **Dependencies**: Task 14.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_bundle_ingest.py -v -k "import_isolation"`
    - **Estimated Complexity**: Low

- [x] 15. Final checkpoint — Full lint, format, and test suite
  - Ensure all tests pass, ask the user if questions arise.
  - Run: `uv run ruff check src/core/errors.py src/data/historical/parquet_store.py src/backtest/zipline_bundle_ingest.py src/backtest/__init__.py`
  - Run: `uv run ruff format --check src/core/errors.py src/data/historical/parquet_store.py src/backtest/zipline_bundle_ingest.py src/backtest/__init__.py`
  - Run: `uv run pytest tests/unit/core/test_errors.py tests/unit/data/historical/test_parquet_store_list_symbols.py tests/unit/backtest/test_zipline_bundle_ingest.py -v`

## Notes

- Tasks marked with `*` are test tasks that pair with implementation tasks
- Each task has explicit Requirement Trace, Files Modified, Dependencies, Testing Criteria, and Estimated Complexity fields
- Checkpoints ensure incremental validation via `uv run pytest` and `uv run ruff check`
- Property tests use Hypothesis (already installed — `.hypothesis/` directory present)
- Unit tests use pytest with mocks for Zipline dependencies (avoids requiring zipline-reloaded installed during dev)
- All code uses `pathlib.Path`, deferred imports, structured logging with `[SYSTEM.DATA]` domain tag
- Calendar getter resolved ONCE at construction time (stored as `self._calendar_getter`)
- Bundle registration via `zipline.data.bundles.register()` is part of ingest methods (Tasks 11.1, 11.2)
- R13.4 (exception propagation) explicitly tested in Task 12.2

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.3"] },
    { "id": 1, "tasks": ["1.2", "1.4", "1.5", "3.1"] },
    { "id": 2, "tasks": ["3.2", "3.3", "3.4"] },
    { "id": 3, "tasks": ["5.1"] },
    { "id": 4, "tasks": ["5.2", "5.3", "5.4", "5.5"] },
    { "id": 5, "tasks": ["7.1"] },
    { "id": 6, "tasks": ["7.2", "7.3"] },
    { "id": 7, "tasks": ["9.1"] },
    { "id": 8, "tasks": ["9.2", "9.3", "9.4", "9.5", "9.6"] },
    { "id": 9, "tasks": ["11.1"] },
    { "id": 10, "tasks": ["11.2", "11.3"] },
    { "id": 11, "tasks": ["12.1"] },
    { "id": 12, "tasks": ["12.2", "14.1"] },
    { "id": 13, "tasks": ["14.2"] }
  ]
}
```

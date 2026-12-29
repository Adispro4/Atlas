# Implementation Plan: Cross-Dataset Strategy Stress Testing (Feature 3.6)

## Overview

Leaf-first implementation of the cross-dataset strategy stress testing feature. Layer 0 contains pure-leaf modules with no internal dependencies (error classes, config models, empty test file); Layer 1 builds Pydantic data models and validation helpers; Layer 2 implements the core `StressTestRunner` logic (parameter loading, data validation, simulation, persistence); Layer 3 provides CLI integration and public exports. Property-based tests (Hypothesis) validate the 13 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Leaf modules (no internal dependencies)
  - [x] 1.1 Add `StressTestError` and `DataNotAvailableError` to `src/core/errors.py`
    - Add `StressTestError(Exception)` with `message: str` field and `__init__(self, message: str)` constructor
    - Add `DataNotAvailableError(Exception)` with `message: str` and `missing_symbols: list[dict[str, str]]` fields
    - Each entry in `missing_symbols` contains: `symbol`, `bar_size`, `requested_start`, `requested_end`, `available_start` (nullable), `available_end` (nullable), `download_command`
    - Update `__all__` list to include both new exceptions (maintain alphabetical order)
    - **Requirement Trace**: Req 1.3, 1.4, 1.6, 2.7, 2.8, 2.9, 2.10, 4.2, 4.3
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add `StressTestScenarioConfig` and `StressTestConfig` to `src/core/config.py`
    - Add `StressTestScenarioConfig(BaseModel)` with `model_config = {"frozen": True}`: `name: str`, `start: str` (YYYYMMDD), `end: str` (YYYYMMDD)
    - Add `@field_validator("name")` validating against `^[a-zA-Z0-9_ -]{1,128}$`
    - Add `@model_validator(mode="after")` ensuring `start < end`
    - Add `StressTestConfig(BaseModel)` with `model_config = {"frozen": True}`: `scenarios: list[StressTestScenarioConfig] = Field(default_factory=list)`
    - Add `@field_validator("scenarios")` rejecting duplicate scenario names
    - **Requirement Trace**: Req 10.1, 10.2, 10.3, 10.4, 10.5, 10.6
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x] 1.3 Add `stress_test` field to `SystemConfig`
    - Add `stress_test: StressTestConfig = Field(default_factory=StressTestConfig)` to the `SystemConfig` model
    - Ensures backward compatibility: absent `stress_test` section in YAML defaults to empty scenario list
    - **Requirement Trace**: Req 10.5
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x] 1.4 Create empty test file `tests/unit/backtest/test_stress_test.py`
    - Empty test module to establish test infrastructure for stress testing
    - Add module docstring: `"""Unit and property tests for cross-dataset stress testing (Feature 3.6)."""`
    - **Requirement Trace**: N/A (test infrastructure)
    - **Files Modified**: `tests/unit/backtest/test_stress_test.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_stress_test"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all tests pass: `ruff check src/core/errors.py src/core/config.py` and verify zero violations.

- [x] 3. Layer 1 — Pydantic data models and validation helpers
  - [x] 3.1 Implement `StressScenario` input model in `src/backtest/stress_test.py`
    - Create `src/backtest/stress_test.py` module with module docstring
    - Import `re`, `VALID_BAR_SIZES` from `src/core/const`, `StressTestError` from `src/core/errors`
    - Define module-level constants: `_STRATEGY_NAME_PATTERN`, `_SYMBOL_PATTERN`, `_SCENARIO_NAME_PATTERN`, `_ALLOWED_STATUSES`, `_MAX_SCENARIOS`
    - Implement `StressScenario(BaseModel)` with `model_config = {"frozen": True}`: `name: str | None = None`, `symbol: str`, `bar_size: str`, `sec_type: str = "STK"`, `start_date: datetime`, `end_date: datetime`
    - Add `@field_validator("symbol")` validating against `_SYMBOL_PATTERN`
    - Add `@field_validator("bar_size")` validating against `VALID_BAR_SIZES`
    - Add `@model_validator(mode="after")` ensuring `start_date < end_date`
    - **Requirement Trace**: Req 2.7, 2.8, 2.10, 9.4
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement `StressTestResult` output model in `src/backtest/stress_test.py`
    - Implement `StressTestResult(BaseModel)` with `model_config = {"frozen": True}`: `strategy_name: str`, `run_id: str` (UUID4), `scenario_name: str | None = None`, `symbol: str`, `bar_size: str`, `sec_type: str`, `start_date: str` (ISO 8601 UTC), `end_date: str` (ISO 8601 UTC), `metrics: dict[str, float | None]`, `equity_curve_json: list[float]`, `num_trades: int`, `timestamp: str` (ISO 8601 UTC), `persisted: bool = False`
    - **Requirement Trace**: Req 6.5, 9.3
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Implement module-level validation functions in `src/backtest/stress_test.py`
    - Implement `validate_strategy_name(name: str) -> None` — raises `StressTestError` if name does not match `_STRATEGY_NAME_PATTERN`
    - Implement `validate_symbol(symbol: str) -> None` — raises `StressTestError` if symbol does not match `_SYMBOL_PATTERN`
    - Implement `validate_bar_size(bar_size: str) -> None` — raises `StressTestError` listing valid options if bar_size not in `VALID_BAR_SIZES`
    - Implement `validate_date_range(start_date: datetime, end_date: datetime) -> None` — raises `StressTestError` if start >= end
    - **Requirement Trace**: Req 1.6, 2.7, 2.8, 2.10
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Low

  - [x]* 3.4 Write property tests for input validation (Properties 1-4, 13)
    - **Property 1: Strategy Name Validation Accepts Only Canonical Pattern** — for any string, validator accepts iff it matches `^[a-z][a-z0-9_]{0,63}$`
    - **Validates: Requirements 1.6**
    - **Property 2: Symbol Validation Accepts Only Uppercase Alphanumeric + Dot + Underscore** — for any string, validator accepts iff it matches `^[A-Z0-9._]+$`
    - **Validates: Requirements 2.7**
    - **Property 3: Bar Size Validation Accepts Only VALID_BAR_SIZES Members** — for any string, validator accepts iff it is in `VALID_BAR_SIZES`
    - **Validates: Requirements 2.8**
    - **Property 4: Date Range Validation Rejects Non-Strict Ordering** — for any datetime pair where start >= end, both CLI validator and Pydantic model reject
    - **Validates: Requirements 2.10, 10.4**
    - **Property 13: Scenario Name Pattern Validation** — for any string, scenario name validator accepts iff it matches `^[a-zA-Z0-9_ -]{1,128}$`
    - **Validates: Requirements 10.6**
    - Use Hypothesis `st.text()` strategies for random string generation
    - **Files Modified**: `tests/unit/backtest/test_stress_test.py`
    - **Dependencies**: Tasks 3.1, 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_stress_test.py -v -k "property_1 or property_2 or property_3 or property_4 or property_13"`
    - **Estimated Complexity**: High

  - [x]* 3.5 Write unit tests for model construction and validation
    - Test `StressScenario` valid construction with all fields
    - Test `StressScenario` invalid symbol raises `ValidationError`
    - Test `StressScenario` invalid bar_size raises `ValidationError`
    - Test `StressScenario` start_date >= end_date raises `ValidationError`
    - Test `StressTestResult` valid construction with all required fields
    - Test `StressTestResult` frozen (immutable)
    - Test `StressTestScenarioConfig` valid construction, invalid name, start >= end
    - Test `StressTestConfig` duplicate scenario names raises `ValidationError`
    - Test `StressTestConfig` empty list defaults correctly
    - Test `validate_strategy_name` with valid, invalid, and SQL-injection-style inputs
    - Test `validate_symbol` with valid uppercase, invalid lowercase, empty string
    - Test `validate_bar_size` with valid IBKR sizes, invalid strings
    - Test `validate_date_range` with reversed dates, equal dates
    - **Requirement Trace**: Req 1.6, 2.7, 2.8, 2.10, 9.3, 9.4, 10.3, 10.4, 10.6
    - **Files Modified**: `tests/unit/backtest/test_stress_test.py`
    - **Dependencies**: Tasks 3.1, 3.2, 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_stress_test.py -v -k "not property"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/backtest/stress_test.py` & `pytest tests/unit/backtest/test_stress_test.py -v` and verify 100% pass rate.

- [x] 5. Checkpoint — Models and validation complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_stress_test.py -v`

- [x] 6. Layer 2 — Core runner logic (StressTestRunner)
  - [x] 6.1 Implement `StressTestRunner.__init__()` in `src/backtest/stress_test.py`
    - Constructor accepts: `system_config: SystemConfig`, `parquet_store: ParquetStore`, `registry_db_path: Path`
    - Validate `registry_db_path` exists and is a file — raise `StressTestError` if not
    - Construct `VectorbtAdapter` instance from `system_config.backtest` (reused across all scenarios)
    - Construct `MetricsCalculator` instance (reused across all scenarios)
    - Store `stress_test` config section for named scenario access
    - Set up `logging.getLogger(__name__)` with `_DOMAIN = {"domain": "[SYSTEM.DATA]"}`
    - **Requirement Trace**: Req 5.1, 5.3, NFR-3.1
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Medium

  - [x] 6.2 Implement `_load_strategy_params()` method
    - Accept `strategy_name: str`, validate against `_STRATEGY_NAME_PATTERN` before any DB access
    - Open SQLite connection to `registry_db_path`, query `strategies` table for matching row
    - Verify status is in `_ALLOWED_STATUSES` (`"evaluated"`, `"agent_review"`) — raise `StressTestError` listing allowed statuses if not
    - If strategy not found, raise `StressTestError` listing all available strategy names
    - Deserialize `optimized_parameters` JSON column — raise `StressTestError` if NULL or invalid JSON
    - Extract original `bar_size` from `metrics_json` metadata
    - Return `tuple[dict[str, float], str, str]` (parameters, original_bar_size, source_hash)
    - Close connection in `finally` block
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 1.5, 1.6
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Medium

  - [x] 6.3 Implement `_validate_data_availability()` method
    - Accept `scenarios: list[StressScenario]`
    - For each scenario, check ParquetStore has data for `(symbol, bar_size)` covering the full `start_date` to `end_date` range
    - Collect ALL missing entries (batch reporting, not fail-on-first)
    - If any missing, raise `DataNotAvailableError` with `missing_symbols` list containing: symbol, bar_size, requested range, available range (if partial), and the exact `research.py download` command
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Medium

  - [x] 6.4 Implement `_execute_simulation()` method
    - Accept `strategy_class: type`, `parameters: dict[str, float]`, `price_data: dict[str, np.ndarray]`, `bar_size: str`
    - Construct single-point parameter grid (one entry — the fixed optimal point, no search)
    - Call `VectorbtAdapter.execute_vectorized()` with the same call pattern as `SweepEngine`
    - Apply same transaction cost model and slippage configuration from `BacktestConfig`
    - Return `(equity_curve_1d, trade_pnls_1d, trade_records)`
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Medium

  - [x] 6.5 Implement `_compute_equity_curve_summary()` method
    - Accept `equity_curve: np.ndarray`, `bar_size: str`
    - Downsample equity curve to daily snapshots (last bar of each trading day)
    - For `"1 day"` bar data (one bar per trading day), return the equity curve as-is (1:1 mapping, no downsampling needed). Only downsample for intraday bar sizes.
    - Max ~500 values for a 2-year test
    - Return `list[float]`
    - **Requirement Trace**: Req 6.5
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Low

  - [x] 6.6 Implement `_persist_result()` method
    - Accept `result: StressTestResult`
    - Open SQLite connection, call `_ensure_table()` for lazy table creation
    - Cache a `_table_ensured: bool = False` instance flag. On first `_persist_result()` call, run `_ensure_table()` and set flag to `True`. Subsequent calls skip table creation (avoids redundant `CREATE TABLE IF NOT EXISTS` on every insert in multi-scenario runs)
    - INSERT result row within a single transaction using `with conn:` context manager
    - Return `True` on success; on `sqlite3.Error` log ERROR with `_DOMAIN`, return `False`
    - Close connection in `finally` block
    - **Requirement Trace**: Req 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, NFR-2.1
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Medium

  - [x] 6.7 Implement `run_single()` method
    - Core workhorse method: loads data from ParquetStore, runs simulation via `_execute_simulation()`, computes full metrics via `MetricsCalculator`, generates equity curve summary, optionally persists
    - Accept: `strategy_class`, `symbol`, `bar_size`, `sec_type`, `start_date`, `end_date`, `scenario_name`, `persist`
    - Validate symbol and bar_size via validation helpers
    - Generate `run_id` (UUID4) and `timestamp` (ISO 8601 UTC)
    - Handle zero-trades case: record result with `num_trades=0`, metrics as None, log WARNING
    - Handle simulation exceptions: log ERROR, raise `StressTestError`
    - If `persist=True`, call `_persist_result()` and set `persisted` flag on result
    - Log INFO at scenario start and completion with key metrics
    - Emit WARNING if bar_size differs from strategy's original bar_size
    - Return `StressTestResult`
    - **Requirement Trace**: Req 2.4, 2.5, 2.6, 5.4, 5.5, 6.4, NFR-4.1, NFR-4.2, NFR-4.3
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Tasks 6.2, 6.3, 6.4, 6.5, 6.6 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: High

  - [x] 6.8 Implement `run_scenarios()` method
    - Programmatic API: accept `strategy_class: type`, `scenarios: list[StressScenario]`, `persist: bool = True`
    - Validate scenarios list is not empty and does not exceed `_MAX_SCENARIOS` (50) — raise `StressTestError` if violated
    - Load strategy params via `_load_strategy_params()` using `strategy_class.name`
    - Call `_validate_data_availability()` for ALL scenarios before starting any simulation
    - Iterate scenarios, call `run_single()` for each
    - Wrap each `run_single()` call in a try/except for `StressTestError`. On failure: log ERROR with scenario details, produce a `StressTestResult` with `metrics={}`, `num_trades=0`, `persisted=False`, and continue to next scenario
    - The caller SHALL always receive exactly N results for N input scenarios (failed scenarios get empty-metrics results, not skipped)
    - No stdout, no sys.exit(), no interactive prompts (agent-compatible)
    - Return `list[StressTestResult]` in same order as input
    - **Requirement Trace**: Req 9.1, 9.2, 9.3, 9.4, 9.5, 3.6, NFR-2.3
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 6.7 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Medium

  - [x] 6.9 Implement `compare_results()` method
    - Accept `strategy_name: str`, `symbols: list[str] | None`, `scenario_names: list[str] | None`, `limit: int = 100`
    - Query `stress_test_results` table for all rows matching strategy_name
    - Apply optional symbol/scenario_name filters
    - Order by timestamp descending, limit results
    - Reconstruct `StressTestResult` models from DB rows
    - Return `list[StressTestResult]`
    - **Requirement Trace**: Req 8.1, 8.2, 8.5, 8.6
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 6.6 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Medium

  - [x] 6.10 Implement `_get_original_oos_metrics()` method
    - Accept `strategy_name: str`
    - Query `strategies` table, extract `metrics_json` → `oos_metrics` for comparison baseline
    - Return `dict[str, float | None]`
    - **Requirement Trace**: Req 8.4
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Low

  - [x]* 6.11 Write property tests for Properties 5-12
    - **Property 5: Status Gate Accepts Only Allowed Statuses** — for any status NOT in `{"evaluated", "agent_review"}`, `_load_strategy_params` raises `StressTestError`
    - **Validates: Requirements 1.4**
    - **Property 6: Batch Data Availability Reports All Missing Symbols** — for any set of scenarios where K have unavailable data, `DataNotAvailableError.missing_symbols` has exactly K entries
    - **Validates: Requirements 4.4**
    - **Property 7: Single-Point Parameter Grid** — for any valid parameters dict, the grid passed to VectorbtAdapter contains exactly one entry
    - **Validates: Requirements 5.2**
    - **Property 8: Full Date Range Used (No IS/OOS Split)** — for any start/end dates, data slice spans complete range with no temporal split
    - **Validates: Requirements 5.4**
    - **Property 9: Run ID Uniqueness** — for any N invocations, all generated run_id values are distinct UUID4 strings
    - **Validates: Requirements 6.4**
    - **Property 10: Result Model Completeness** — for any valid StressTestResult, required fields are non-None and num_trades >= 0
    - **Validates: Requirements 6.5**
    - **Property 11: Strategies Table Immutability** — for any stress test execution, the `strategies` table remains unchanged
    - **Validates: Requirements 6.6**
    - **Property 12: Scenario Name Uniqueness in Config** — for any config with duplicate scenario names, Pydantic validation fails
    - **Validates: Requirements 10.3**
    - Use Hypothesis for generating random status strings, scenario combinations, parameter dicts
    - **Files Modified**: `tests/unit/backtest/test_stress_test.py`
    - **Dependencies**: Tasks 6.2, 6.3, 6.4, 6.7, 6.8 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_stress_test.py -v -k "property_5 or property_6 or property_7 or property_8 or property_9 or property_10 or property_11 or property_12"`
    - **Estimated Complexity**: High

  - [x]* 6.12 Write unit tests for each StressTestRunner method
    - Test `__init__` with valid config, missing registry DB path
    - Test `_load_strategy_params` with: valid strategy, missing strategy (lists available), ineligible status per value, NULL optimized_parameters, invalid JSON parameters
    - Test `_validate_data_availability` with: all available, partial missing (batch report), single missing
    - Test `_execute_simulation` with: normal result, zero trades
    - Test `_compute_equity_curve_summary` with: 1-day data, multi-day data, different bar sizes, daily bars return full curve without downsampling
    - Test `_persist_result` with: successful insert, SQLite error (returns False, logs ERROR)
    - Test `run_single` with: normal execution, zero trades (WARNING logged), bar_size override (WARNING logged)
    - Test `run_scenarios` with: empty list (raises StressTestError), exceeds 50 (raises StressTestError), valid scenarios
    - Test `compare_results` with: no results (empty list), filtered results, limit applied
    - Test `_get_original_oos_metrics` with: valid strategy, missing strategy
    - **Requirement Trace**: Req 1.1-1.6, 2.4-2.10, 4.1-4.5, 5.1-5.5, 6.1-6.6, 9.1-9.5, NFR-2.1, NFR-2.2
    - **Files Modified**: `tests/unit/backtest/test_stress_test.py`
    - **Dependencies**: Tasks 6.1-6.10 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_stress_test.py -v -k "not property"`
    - **Estimated Complexity**: High

- [x] 7. Verify Layer 2
  - Ensure all tests pass: `ruff check src/backtest/stress_test.py` & `pytest tests/unit/backtest/test_stress_test.py -v` and verify 100% pass rate.

- [x] 8. Checkpoint — Core runner logic complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_stress_test.py -v`

- [x] 9. Layer 3 — CLI integration and public exports
  - [x] 9.1 Add `stress-test` subcommand to `research.py`
    - Add `stress-test` subparser with arguments: `--strategy` (required), `--symbols` (optional, comma-separated), `--bar-size` (optional), `--start` (optional, YYYYMMDD), `--end` (optional, YYYYMMDD), `--scenario` (optional), `--run-all-scenarios` (optional flag), `--compare` (optional flag), `--limit` (optional, default 100), `--sec-type` (optional, default "STK")
    - Validate `--strategy` argument against `^[a-z][a-z0-9_]{0,63}$` — reject with exit code 1 before any DB access
    - Validate mutual exclusivity: `--scenario` | `--start`/`--end` | `--compare` | `--run-all-scenarios`
    - When neither `--scenario` nor `--start`/`--end` provided (and not `--compare`/`--run-all-scenarios`), print usage error
    - Validate `--symbols` if provided: split on commas, strip whitespace, reject if empty after filtering
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.6
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 6.8 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Medium

  - [x] 9.2 Wire argument parsing, validation, and strategy class resolution
    - Load `SystemConfig`, resolve `registry_db_path`, construct `ParquetStore`
    - Resolve strategy class from `src/strategy/implementations/` by name
    - Construct `StressTestRunner` with injected dependencies
    - For ad-hoc mode: build `StressScenario` list from CLI args, call `run_scenarios()`
    - For `--scenario` mode: look up named scenario in config, resolve dates, build scenarios
    - Handle `StressTestError` and `DataNotAvailableError`: exit code 1 with formatted error message
    - Print progress summary after each symbol: strategy name, symbol, date range, Sharpe, MaxDD, Num Trades
    - Print final summary table when all complete
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 2.1, 2.2, 2.3, 3.1, 3.2, 3.3, 3.4
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: High

  - [x] 9.3 Implement `--compare` output formatting
    - Query `compare_results()` with strategy name and optional symbol/scenario filters
    - Load original OOS metrics via `_get_original_oos_metrics()` as baseline (first row labeled "Original OOS")
    - Format comparison table with columns: Scenario/Symbol, Date Range, Sharpe, Sortino, MaxDD, Calmar, Win Rate, Profit Factor, Num Trades, Total Return
    - Sort by scenario/symbol name for consistent display
    - Handle no prior results: print INFO message, exit code 0
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6
    - **Files Modified**: `research.py`
    - **Dependencies**: Tasks 6.9, 6.10, 9.1 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Medium

  - [x] 9.4 Implement `--run-all-scenarios` logic
    - Load all scenarios from `system_config.stress_test.scenarios`
    - If scenario list exceeds 50 entries, raise `StressTestError` stating ceiling
    - If scenario list is empty, print INFO "No scenarios configured. Add scenarios to config.yaml under stress_test.scenarios." and exit code 0
    - Build `StressScenario` list from config scenarios combined with `--symbols` (or strategy's original symbol)
    - Call `run_scenarios()` and print results
    - **Requirement Trace**: Req 3.5, 3.6
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 9.2 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Medium

  - [x] 9.5 Update `src/backtest/__init__.py` with new public exports
    - Add to `__all__`: `StressScenario`, `StressTestResult`, `StressTestRunner`
    - Add to `__all__`: `validate_strategy_name`, `validate_symbol`, `validate_bar_size`, `validate_date_range`
    - Import from `src/backtest/stress_test`
    - Keep `__all__` alphabetically sorted
    - **Requirement Trace**: Req 9.1 (programmatic API accessible)
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Task 6.8 must be complete
    - **Testing Criteria**: `python -c "from src.backtest import __all__; assert __all__ == sorted(__all__)"`
    - **Estimated Complexity**: Low

  - [x]* 9.6 Write CLI integration tests
    - Test `stress-test --strategy valid_name --symbols AAPL --start 20200201 --end 20200430` argument parsing
    - Test `stress-test --strategy INVALID` rejected with exit code 1 (pattern validation)
    - Test `stress-test --strategy name --scenario "COVID crash"` resolves dates from config
    - Test `stress-test --strategy name --compare` with no prior results prints INFO and exits 0
    - Test `--run-all-scenarios` with empty config prints INFO and exits 0
    - Test `--symbols` with empty/whitespace-only tokens stripped correctly
    - Test `--bar-size` with spaces handled correctly (e.g., `"5 mins"`)
    - Test mutual exclusivity enforcement: `--scenario` with `--start/--end` rejected
    - Test missing `--start/--end` without `--scenario` prints usage error
    - Test `--limit` flag applied to comparison output
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 8.1, 8.2
    - **Files Modified**: `tests/unit/backtest/test_stress_test_cli.py`
    - **Dependencies**: Tasks 9.1, 9.2, 9.3, 9.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_stress_test_cli.py -v`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 3
  - Ensure all tests pass: `ruff check src/backtest/stress_test.py src/backtest/__init__.py research.py` & `pytest tests/unit/backtest/test_stress_test.py tests/unit/backtest/test_stress_test_cli.py -v` and verify 100% pass rate.

- [x] 11. Final checkpoint — Full lint and test suite
  - Ensure all tests pass: `ruff check src/backtest/ src/core/errors.py src/core/config.py research.py` & `pytest tests/unit/backtest/test_stress_test.py tests/unit/backtest/test_stress_test_cli.py -v`
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate the 13 universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All logging uses `logging.getLogger(__name__)` with `domain="[SYSTEM.DATA]"` extra field
- SQLite operations use explicit transactions via `with conn:` context manager
- `StressTestRunner` is a plain class — no ABC, no inheritance, no plugin discovery
- `VectorbtAdapter` and `MetricsCalculator` initialized ONCE at construction, reused across all scenarios
- Registry DB connection opened and closed per-operation (not held open)
- Stress tests NEVER modify the `strategies` table — results stored in separate `stress_test_results` table
- Named scenarios loaded from `config.yaml → stress_test.scenarios` at config parse time
- `_MAX_SCENARIOS = 50` ceiling enforced for both `--run-all-scenarios` CLI and `run_scenarios()` API
- Zero-trade results recorded with `num_trades=0` and metrics as None (not discarded)
- SQLite persistence failures are non-fatal: log ERROR, set `persisted=False`, return result to caller
- `_ensure_table()` for `stress_test_results` table is called ONCE per `StressTestRunner` lifetime (cached via `_table_ensured` flag) — not on every `_persist_result()` invocation
- Per-scenario error isolation guarantees N results for N inputs — failed scenarios get empty-metrics `StressTestResult` objects, never skipped

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.4"] },
    { "id": 1, "tasks": ["1.3"] },
    { "id": 2, "tasks": ["3.1"] },
    { "id": 3, "tasks": ["3.2", "3.3"] },
    { "id": 4, "tasks": ["3.4", "3.5"] },
    { "id": 5, "tasks": ["6.1"] },
    { "id": 6, "tasks": ["6.2", "6.3", "6.4", "6.5", "6.6", "6.10"] },
    { "id": 7, "tasks": ["6.7"] },
    { "id": 8, "tasks": ["6.8", "6.9"] },
    { "id": 9, "tasks": ["6.11", "6.12"] },
    { "id": 10, "tasks": ["9.1", "9.5"] },
    { "id": 11, "tasks": ["9.2"] },
    { "id": 12, "tasks": ["9.3", "9.4"] },
    { "id": 13, "tasks": ["9.6"] }
  ]
}
```

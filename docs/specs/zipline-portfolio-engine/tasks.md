# Implementation Plan: Zipline Portfolio Engine (Feature 3.3)

## Overview

Implements the multi-strategy portfolio simulation engine in `src/backtest/zipline_portfolio_engine.py`. Build order is strictly leaf-first: error class → data models → DB schema init → VectorbtPortfolioAdapter → ZiplineAdapter → ZiplinePortfolioEngine orchestrator → module exports. Each task has a paired test task and concludes with an explicit verification safety gate.

## Tasks

- [x] 1. Add CapitalAllocationError to error hierarchy
  - [x] 1.1 Implement CapitalAllocationError in src/core/errors.py
    - Add `CapitalAllocationError(Exception)` with `message: str` attribute
    - Add to `__all__` list in alphabetical position
    - Follow existing exception pattern (see `SweepConfigurationError` for reference)
    - **Requirement Trace**: Req 2.3, 2.5, 2.7, 2.9, 2.10
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `uv run ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x]* 1.2 Write unit tests for CapitalAllocationError
    - Verify instantiation with message string
    - Verify `str(exc)` returns the message
    - Verify inheritance from `Exception`
    - Test file: `tests/unit/core/test_errors.py` (append to existing)
    - **Requirement Trace**: Req 2.3, 2.5, 2.7
    - **Files Modified**: `tests/unit/core/test_errors.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/core/test_errors.py -v -k "CapitalAllocation"`
    - **Estimated Complexity**: Low

- [x] 2. Checkpoint — Verify error class
  - Ensure all tests pass, ask the user if questions arise.
  - `uv run pytest tests/unit/core/test_errors.py -v -k "CapitalAllocation" ; uv run ruff check src/core/errors.py`

- [x] 3. Implement Pydantic data models and result dataclasses
  - [x] 3.1 Create PortfolioSimConfig validation model
    - Define in `src/backtest/zipline_portfolio_engine.py`
    - Fields: `initial_capital` (float, ge=1000, le=1e9), `start_date` (date), `end_date` (date), `tracking_error_threshold` (float, default=0.005), `allow_overallocation` (bool, default=False)
    - `model_validator(mode="after")` enforcing `start_date < end_date`
    - `model_config = {"strict": True, "frozen": True}`
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 8.5, 8.6, 8.7
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Low

  - [x] 3.2 Create AllocationWeightsModel validation model
    - Fields: `weights` (dict[str, float]), `allow_overallocation` (bool, default=False)
    - `model_validator(mode="after")`: reject negative, NaN, Inf weights; reject sum > 1.0+1e-9 when `allow_overallocation=False`
    - **Requirement Trace**: Req 2.4, 2.5, 2.6, 2.7
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Create TrackingErrorResult frozen dataclass
    - Fields: `aggregate_tracking_error` (float | None), `per_strategy` (dict[str, float]), `threshold_exceeded` (bool)
    - **Requirement Trace**: Req 5.1, 5.2, 5.6
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Low

  - [x] 3.4 Create ZiplineSimOutput frozen dataclass
    - Fields: `per_strategy_equity_curves` (dict[str, np.ndarray]), `signal_cache` (dict[str, list[int]]), `trade_records` (dict[str, np.ndarray]), `trade_pnls` (dict[str, np.ndarray])
    - **Requirement Trace**: Req 3.1, 4.8, 10.1
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Low

  - [x] 3.5 Create PortfolioSimResult frozen dataclass
    - Fields: `per_strategy_equity_curves`, `per_strategy_metrics`, `aggregate_metrics`, `tracking_error` (TrackingErrorResult | None), `vbt_portfolios` (dict[str, object] | None), `signal_cache`
    - **Requirement Trace**: Req 10.5, 4.5, 5.6
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Tasks 3.3, 3.4 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Low

  - [x]* 3.6 Write unit tests for data models
    - Test PortfolioSimConfig valid/invalid date ranges, capital bounds, default values
    - Test AllocationWeightsModel: negative weight → error, NaN → error, Inf → error, sum > 1.0 → error, allow_overallocation bypasses sum check
    - Test TrackingErrorResult frozen immutability
    - Test file: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Requirement Trace**: Req 8.1, 8.3, 8.7, 2.4, 2.5, 2.7
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Tasks 3.1, 3.2, 3.3, 3.4, 3.5 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "model or config or weight"`
    - **Estimated Complexity**: Medium

  - [x]* 3.7 Write property tests for weight validation and strategy name regex
    - **Property 1: Weight validation rejects invalid allocations**
    - **Validates: Requirements 2.4, 2.5, 2.7**
    - **Property 6: Strategy name validation regex**
    - **Validates: Requirements 9.8**
    - **Property 8: Strategy count bounds enforcement**
    - **Validates: Requirements 2.3**
    - Test file: `tests/unit/backtest/test_portfolio_engine_properties.py`
    - **Requirement Trace**: Req 2.3, 2.4, 2.5, 2.7, 9.8
    - **Files Modified**: `tests/unit/backtest/test_portfolio_engine_properties.py`
    - **Dependencies**: Tasks 3.1, 3.2 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_portfolio_engine_properties.py -v -k "weight or name or count"`
    - **Estimated Complexity**: Medium

- [x] 4. Checkpoint — Verify data models
  - Ensure all tests pass, ask the user if questions arise.
  - `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py tests/unit/backtest/test_portfolio_engine_properties.py -v -k "model or config or weight or name or count" ; uv run ruff check src/backtest/zipline_portfolio_engine.py`

- [x] 5. Implement Strategy Registry DB schema initialization
  - [x] 5.1 Implement _init_registry_db helper method
    - Private method on `ZiplinePortfolioEngine` (or module-level helper)
    - Create parent directories with `Path.mkdir(parents=True, exist_ok=True)`
    - `CREATE TABLE IF NOT EXISTS strategies(...)` with full column list from design
    - Apply PRAGMAs: `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`
    - Use `sqlite3.connect()` with context manager
    - Path from `SystemConfig.storage.strategy_registry_db`
    - **Requirement Trace**: Req 6.1, 6.2, 6.3, 6.4
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Tasks 3.1, 3.2, 3.3, 3.4, 3.5 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Medium

  - [x]* 5.2 Write unit tests for DB schema initialization
    - Verify table creation on fresh temp SQLite file
    - Verify idempotency (calling twice does not error)
    - Verify PRAGMAs applied (query `PRAGMA journal_mode` returns `wal`)
    - Verify parent directory creation
    - Test file: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Requirement Trace**: Req 6.1, 6.2, 6.3
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "db or schema or registry"`
    - **Estimated Complexity**: Low

- [x] 6. Checkpoint — Verify DB schema
  - Ensure all tests pass, ask the user if questions arise.
  - `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "db or schema or registry" ; uv run ruff check src/backtest/zipline_portfolio_engine.py`

- [x] 7. Implement VectorbtPortfolioAdapter
  - [x] 7.1 Implement VectorbtPortfolioAdapter class
    - Constructor: `strategies`, `allocation_weights`, `system_config`, `parquet_store`
    - `run_validation(signal_cache, initial_capital, start_date, end_date) -> dict[str, object] | None`
    - Deferred `import vectorbt as vbt` inside `run_validation()` — return `None` on `ImportError` with WARNING log
    - Per-strategy: load OHLCV from ParquetStore, shift signal array +1 (first element = False), discard signal on final bar
    - `vbt.Portfolio.from_signals()` per strategy with `init_cash = initial_capital * weight`
    - Configure friction: `slippage = default_slippage_bps / 10_000`, `fixed_fees = commission_minimum`
    - Return `dict[str, vbt.Portfolio]` mapping strategy name → portfolio object
    - If `ParquetStore.read()` returns None for a symbol, log WARNING, skip that strategy
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 7.3, 7.4, 11.2
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: High

  - [x]* 7.2 Write unit tests for VectorbtPortfolioAdapter
    - Test signal shift: verify +1 offset, first element False, final-bar discard
    - Test graceful degradation when vectorbt not importable (mock ImportError)
    - Test ParquetStore returning None → strategy excluded with WARNING
    - Test file: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Requirement Trace**: Req 4.3, 4.6, 4.8, 7.3, 7.4
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "vectorbt or signal_shift or parquet"`
    - **Estimated Complexity**: Medium

  - [x]* 7.3 Write property tests for signal shift and round-trip
    - **Property 4: Next-bar-open fill enforcement (signal shift)**
    - **Validates: Requirements 7.3, 7.4**
    - **Property 3: Signal cache round-trip consistency**
    - **Validates: Requirements 4.8**
    - Test file: `tests/unit/backtest/test_portfolio_engine_properties.py`
    - **Requirement Trace**: Req 4.8, 7.3, 7.4
    - **Files Modified**: `tests/unit/backtest/test_portfolio_engine_properties.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_portfolio_engine_properties.py -v -k "signal_shift or round_trip"`
    - **Estimated Complexity**: Medium

- [x] 8. Checkpoint — Verify VectorbtPortfolioAdapter
  - Ensure all tests pass, ask the user if questions arise.
  - `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py tests/unit/backtest/test_portfolio_engine_properties.py -v -k "vectorbt or signal_shift or round_trip or parquet" ; uv run ruff check src/backtest/zipline_portfolio_engine.py`

- [x] 9. Implement ZiplineAdapter with _MultiStrategyAlgorithm
  - [x] 9.1 Implement ZiplineAdapter class and inner _MultiStrategyAlgorithm
    - Constructor: `strategies`, `allocation_weights`, `system_config`, `bundle_ingest`
    - `run_simulation(initial_capital, start_date, end_date) -> ZiplineSimOutput`
    - Deferred `from zipline.api import ...` inside method body
    - Inner `_MultiStrategyAlgorithm(TradingAlgorithm)`:
      - `initialize()`: configure `set_slippage(FixedBasisPointsSlippage(default_slippage_bps))`, `set_commission(...)`, store strategy refs + weights
      - `handle_data(data)`: iterate strategies, construct DataFrame via `data.history()`, check warmup threshold, call `generate_signals()` with 5000ms timeout via `time.perf_counter()`, validate via `SignalOutput`, cache signal, submit `order_target_value()` for signal=1/-1, skip for signal=0
    - Signal caching: append to `dict[str, list[int]]` per bar
    - Exception handling: catch strategy exceptions + timeout, log, treat as signal=0, continue
    - Return `ZiplineSimOutput` with equity curves, signal_cache, trade records, trade PnLs
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8, 3.9, 3.10, 7.1, 7.2, 7.5, 11.1
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: High

  - [x]* 9.2 Write unit tests for ZiplineAdapter
    - Test warmup skipping: strategy not called until min_warmup_bars met
    - Test signal=1 → order_target_value sized to weight * portfolio_value
    - Test signal=-1 → order_target_value(0) to exit
    - Test signal=0 → no order submitted
    - Test strategy exception → logged, treated as signal=0, simulation continues
    - Test strategy timeout (>5000ms) → logged, treated as signal=0
    - Test SignalOutput validation failure → logged, skipped
    - Use mocked Zipline internals
    - Test file: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Requirement Trace**: Req 3.3, 3.4, 3.5, 3.6, 3.9, 3.10
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "zipline_adapter or handle_data or warmup or timeout"`
    - **Estimated Complexity**: High

- [x] 10. Checkpoint — Verify ZiplineAdapter
  - Ensure all tests pass, ask the user if questions arise.
  - `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "zipline_adapter or handle_data or warmup or timeout" ; uv run ruff check src/backtest/zipline_portfolio_engine.py`

- [x] 11. Implement ZiplinePortfolioEngine orchestrator
  - [x] 11.1 Implement ZiplinePortfolioEngine constructor and validation methods
    - Constructor: `system_config`, `parquet_store`, `bundle_ingest` (DI pattern)
    - Private validation helpers:
      - `_validate_allocation(strategies, weights, allow_overallocation)`: bijection check (orphaned keys, unallocated strategies), count bounds (1-25), weight constraints via AllocationWeightsModel
      - `_validate_strategies(strategies)`: name regex `[a-z][a-z0-9_]*` (1-64 chars), parameters dict existence + JSON-serializability, parameters size < 64KB
      - `_validate_config(initial_capital, start_date, end_date, ...)`: via PortfolioSimConfig
      - `_validate_bundle(strategies)`: bundle dir exists, all symbols present (aggregate errors)
    - All validation raises before simulation begins (fail-fast)
    - **Requirement Trace**: Req 1.1, 2.1, 2.2, 2.3, 2.4, 2.5, 2.7, 2.8, 2.9, 2.10, 2.12, 8.1, 8.2, 8.3, 8.7, 9.1, 9.2, 9.7, 9.8, 11.4, 11.5, 11.7, 11.8
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Tasks 9.1, 5.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: High

  - [x] 11.2 Implement ZiplinePortfolioEngine.run() orchestration flow
    - Execution sequence per design flowchart:
      1. Zipline compatibility gate: `bundle_ingest.check_compatibility()`, log version at INFO
      2. Validate allocation weights (fail-fast)
      3. Validate strategy parameters & names
      4. Validate simulation config
      5. Validate bundle availability
      6. Init Strategy Registry DB schema
      7. Run ZiplineAdapter simulation
      8. Conditionally run VectorbtPortfolioAdapter (if importable)
      9. Cross-verification gate: compute per-strategy tracking error, aggregate weighted sum, log WARNING if threshold exceeded, populate TrackingErrorResult
      10. Compute per-strategy metrics via `MetricsCalculator.compute_all()`
      11. Compute aggregate portfolio metrics (combined weighted equity curve)
      12. Persist to Strategy Registry DB in single transaction (INSERT OR REPLACE)
      13. Return PortfolioSimResult
    - NaN/Inf → null conversion in JSON serialization (consistent with SweepEngine)
    - Source hash via `hashlib.sha256(Path(inspect.getfile(strategy.__class__)).read_bytes()).hexdigest()`
    - `is_bar_count = floor(total_bar_count * (1 - oos_split_ratio))`, `oos_bar_count = total_bar_count - is_bar_count`
    - Transaction-wrapped DB writes; skip write for strategies with zero/negative bar count
    - Log all output via `logging.getLogger(__name__)` with `[SYSTEM.DATA]` domain tag
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 2.11, 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 6.5, 6.6, 6.7, 6.8, 6.9, 6.10, 8.4, 8.8, 9.3, 9.4, 9.5, 9.6, 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 12.3, 12.4, 12.6
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: High

  - [x]* 11.3 Write unit tests for ZiplinePortfolioEngine validation
    - Test zero strategies → CapitalAllocationError
    - Test 26 strategies → CapitalAllocationError with count
    - Test orphaned allocation key → CapitalAllocationError
    - Test unallocated strategy → CapitalAllocationError
    - Test weight sum > 1.0 → CapitalAllocationError
    - Test negative weight → CapitalAllocationError
    - Test NaN/Inf weight → CapitalAllocationError
    - Test allow_overallocation=True bypasses sum check
    - Test weight of 0.0 accepted (tracking-only)
    - Test invalid strategy name → validation error
    - Test parameters not dict → validation error
    - Test parameters > 64KB → validation error
    - Test start_date >= end_date → validation error
    - Test initial_capital out of range → validation error
    - Test missing bundle dir → BundleIngestError
    - Test missing symbols → aggregated BundleIngestError
    - Test ZiplineCompatibilityError propagation
    - Test file: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Requirement Trace**: Req 1.2, 2.3, 2.5, 2.7, 2.9, 2.10, 8.3, 8.7, 9.2, 9.7, 9.8, 11.5, 11.7
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "validation or allocation or capital"`
    - **Estimated Complexity**: High

  - [x]* 11.4 Write unit tests for run() orchestration and DB persistence
    - Test successful run with 2 mock strategies: metrics computed, DB rows written
    - Test INSERT OR REPLACE semantics (re-run updates existing)
    - Test NaN metrics → null in JSON serialization
    - Test single strategy → aggregate = per-strategy metrics
    - Test vectorbt unavailable → skip cross-verification, tracking_error=None
    - Test cross-verification: aggregate tracking error = weighted sum
    - Test tracking error exceeds threshold → WARNING logged, threshold_exceeded=True
    - Test DB write failure → ERROR logged, exception raised
    - Test weight=0.0 strategy: verify equity curve remains flat at initial capital throughout simulation (zero allocation = no position changes)
    - Test file: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Requirement Trace**: Req 5.2, 5.3, 5.4, 5.5, 6.5, 6.7, 6.9, 6.10, 10.3, 10.5, 10.6, 10.7
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 11.2 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "run or orchestration or persist or tracking"`
    - **Estimated Complexity**: High

  - [x]* 11.5 Write property tests for metrics serialization, tracking error, and strategy-weight bijection
    - **Property 5: Metrics JSON serialization round-trip**
    - **Validates: Requirements 6.9**
    - **Property 7: Aggregate tracking error computation**
    - **Validates: Requirements 5.2**
    - **Property 2: Strategy-weight bijection enforcement**
    - **Validates: Requirements 2.8, 2.9, 2.10**
    - Test file: `tests/unit/backtest/test_portfolio_engine_properties.py`
    - **Requirement Trace**: Req 2.8, 2.9, 2.10, 5.2, 6.9
    - **Files Modified**: `tests/unit/backtest/test_portfolio_engine_properties.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `uv run pytest tests/unit/backtest/test_portfolio_engine_properties.py -v -k "serialization or tracking_error or bijection"`
    - **Estimated Complexity**: Medium

- [x] 12. Checkpoint — Verify ZiplinePortfolioEngine
  - Ensure all tests pass, ask the user if questions arise.
  - `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py tests/unit/backtest/test_portfolio_engine_properties.py -v ; uv run ruff check src/backtest/zipline_portfolio_engine.py src/core/errors.py`

- [x] 13. Update module exports and wire integration
  - [x] 13.1 Update src/backtest/__init__.py exports
    - Add imports: `ZiplinePortfolioEngine`, `ZiplineAdapter`, `VectorbtPortfolioAdapter` from `src.backtest.zipline_portfolio_engine`
    - Add all three to `__all__` in alphabetical position
    - **Requirement Trace**: Req 12.1, 12.3
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Task 11.2 must be complete
    - **Testing Criteria**: `uv run ruff check src/backtest/__init__.py`
    - **Estimated Complexity**: Low

  - [x]* 13.2 Write integration tests for full simulation pipeline
    - End-to-end with 2 mock strategies on synthetic OHLCV data
    - Verify: strategy instantiation → ZiplineAdapter simulation → metrics → DB write → DB read back
    - Verify DB schema creation on fresh SQLite file
    - Verify INSERT OR REPLACE (re-run overwrites row)
    - Verify module import succeeds without Zipline/vectorbt installed (deferred imports)
    - Verify no imports from src/live/, src/dashboard/, src/notifications/
    - Test file: `tests/integration/backtest_pipeline/test_portfolio_engine_integration.py`
    - **Requirement Trace**: Req 12.1, 12.2, 12.3, 12.4, 12.5, 12.6
    - **Files Modified**: `tests/integration/backtest_pipeline/test_portfolio_engine_integration.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `uv run pytest tests/integration/backtest_pipeline/test_portfolio_engine_integration.py -v`
    - **Estimated Complexity**: High

- [x] 14. Final checkpoint — Full feature verification gate
  - Ensure all tests pass, ask the user if questions arise.
  - `uv run pytest tests/unit/backtest/test_zipline_portfolio_engine.py tests/unit/backtest/test_portfolio_engine_properties.py tests/integration/backtest_pipeline/test_portfolio_engine_integration.py -v ; uv run ruff check src/backtest/zipline_portfolio_engine.py src/core/errors.py src/backtest/__init__.py ; uv run ruff format --check src/backtest/zipline_portfolio_engine.py`

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation with explicit terminal commands
- Property tests validate universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All Zipline/vectorbt imports are deferred to method bodies — module imports cleanly without those libraries
- The implementation language is Python (matching the design document)
- Build order is strictly leaf-first: errors → models → DB → VectorbtAdapter → ZiplineAdapter → Orchestrator → exports

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2", "3.1", "3.2", "3.3", "3.4", "3.5"] },
    { "id": 2, "tasks": ["3.6", "3.7", "5.1"] },
    { "id": 3, "tasks": ["5.2", "7.1"] },
    { "id": 4, "tasks": ["7.2", "7.3", "9.1"] },
    { "id": 5, "tasks": ["9.2", "11.1"] },
    { "id": 6, "tasks": ["11.2"] },
    { "id": 7, "tasks": ["11.3", "11.4", "11.5"] },
    { "id": 8, "tasks": ["13.1"] },
    { "id": 9, "tasks": ["13.2"] }
  ]
}
```

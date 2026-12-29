# Implementation Plan: Execution Timing Choice — Research Only (Feature 9.9)

## Overview

Leaf-first implementation of per-strategy backtest execution timing configuration. Layer 0 adds the `BacktestAssumptions` Pydantic model to `src/strategy/models.py` (pure leaf — frozen, strict, `extra="ignore"` for forward-compatibility) and creates test infrastructure with Hypothesis property tests covering round-trip serialization, invalid value rejection, forward-compatible deserialization, and backward-compatible deserialization; Layer 1 adds the `backtest_assumptions TEXT DEFAULT NULL` schema migration to `src/backtest/zipline_portfolio_engine.py`, wires it into both `_init_registry_db()` and `ResearchPipeline._ensure_schema()`, extends `_persist_to_registry()` with an optional `backtest_assumptions` parameter, and adds `_read_backtest_assumptions()` to `src/backtest/pipeline.py` for validated registry reads with NULL/corrupt-blob fallback to defaults; Layer 2 adds the Zipline engine SAME_CLOSE warning (`_warn_same_close_strategies()` in `zipline_portfolio_engine.py`), the execution timing resolution method (`_resolve_execution_timing()` in `pipeline.py`), the close-fill simulation method (`_run_close_fill_for_candidate()` in `pipeline.py`), and modifies `run_full()` + `_run_post_sweep()` for engine routing with IS/OOS split and `MetricsCalculator` integration; Layer 3 adds the informational dispatcher warning (`_check_backtest_timing_warning()` in `src/execution/dispatcher.py`) importing `BacktestAssumptions` from `src.strategy.models` for validated parsing — this import direction is permitted by `architecture.md` §4 cross-contamination DAG; Layer 4 adds the `--execution-timing` CLI flag on the `pipeline` subparser and the new `set-timing` subparser with `_cmd_set_timing()` handler in `src/cli/research/commands.py`; Layer 5 updates package exports and runs full verification (ruff, pytest with coverage, import-linter). Property-based tests (Hypothesis) validate the 11 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — BacktestAssumptions Pydantic model and test infrastructure (no internal dependencies)
  - [x] 1.1 Add `BacktestAssumptions` model to `src/strategy/models.py`
    - Add `BacktestAssumptions(BaseModel)` with `model_config = {"strict": True, "frozen": True, "extra": "ignore"}` and single field `execution_timing: Literal["NEXT_OPEN", "SAME_CLOSE"] = "NEXT_OPEN"`
    - Import `Literal` from `typing` (if not already imported)
    - Add `"BacktestAssumptions"` to the module-level `__all__` list (maintain alphabetical order)
    - Add a docstring matching the design: per-strategy research configuration, `strict` rejects type coercion, `frozen` prevents mutation, `extra="ignore"` for forward-compatibility (Feature 6.2b)
    - _Requirements: Req 1.1, 1.2, 1.3, 1.5, 1.6, NFR-4_
    - **Files Modified**: `src/strategy/models.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/strategy/models.py` and `python -c "from src.strategy.models import BacktestAssumptions; a = BacktestAssumptions(); assert a.execution_timing == 'NEXT_OPEN'"`
    - **Estimated Complexity**: Low

  - [x] 1.2 Create empty test file `tests/unit/strategy/test_backtest_assumptions.py`
    - Create the test module with module docstring: `"""Unit and property tests for BacktestAssumptions model (Feature 9.9)."""`
    - Add standard imports: `from __future__ import annotations`, `pytest`, `hypothesis` (st, given, settings), `pydantic.ValidationError`, `src.strategy.models.BacktestAssumptions`
    - _Requirements: NFR-3_
    - **Files Modified**: `tests/unit/strategy/test_backtest_assumptions.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `python -c "import tests.unit.strategy.test_backtest_assumptions"`
    - **Estimated Complexity**: Low

  - [x]* 1.3 Write property test for Property 1 (round-trip serialization)
    - **Property 1: BacktestAssumptions serialization round-trip** — for any valid `BacktestAssumptions` instance, serializing via `model_dump_json()` and deserializing via `model_validate_json()` SHALL produce an object equal to the original
    - Generate valid instances via `st.sampled_from(["NEXT_OPEN", "SAME_CLOSE"])` for `execution_timing`
    - Minimum 100 iterations via `@settings(max_examples=100)`
    - **Validates: Requirements 1.4**
    - **Files Modified**: `tests/unit/strategy/test_backtest_assumptions.py`
    - **Dependencies**: Tasks 1.1, 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_backtest_assumptions.py -v -k "property_1"`
    - **Estimated Complexity**: Low

  - [x]* 1.4 Write property test for Property 2 (invalid execution_timing rejection)
    - **Property 2: BacktestAssumptions rejects invalid execution_timing values** — for any string value not in `{"NEXT_OPEN", "SAME_CLOSE"}` and for any non-string value (integer, None, boolean, float), constructing `BacktestAssumptions(execution_timing=value)` SHALL raise `ValidationError`
    - Generate invalid values via `st.one_of(st.integers(), st.none(), st.booleans(), st.floats(allow_nan=False), st.text().filter(lambda s: s.upper() not in {"NEXT_OPEN", "SAME_CLOSE"}))`
    - Minimum 100 iterations
    - **Validates: Requirements 1.3**
    - **Files Modified**: `tests/unit/strategy/test_backtest_assumptions.py`
    - **Dependencies**: Tasks 1.1, 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_backtest_assumptions.py -v -k "property_2"`
    - **Estimated Complexity**: Low

  - [x]* 1.5 Write property test for Property 3 (forward-compatible deserialization)
    - **Property 3: BacktestAssumptions forward-compatible deserialization** — for any valid JSON object containing `execution_timing` with a valid value plus zero or more additional keys with arbitrary JSON values, `BacktestAssumptions.model_validate_json()` SHALL succeed, returning an instance with the correct `execution_timing` and ignoring unrecognized keys
    - Generate dicts with valid `execution_timing` merged with `st.dictionaries(st.text(min_size=1).filter(lambda k: k != "execution_timing"), st.one_of(st.integers(), st.text(), st.booleans()))`
    - Serialize to JSON, deserialize, assert `execution_timing` matches input
    - Minimum 100 iterations
    - **Validates: Requirements 1.5**
    - **Files Modified**: `tests/unit/strategy/test_backtest_assumptions.py`
    - **Dependencies**: Tasks 1.1, 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_backtest_assumptions.py -v -k "property_3"`
    - **Estimated Complexity**: Low

  - [x]* 1.6 Write property test for Property 4 (backward-compatible deserialization)
    - **Property 4: BacktestAssumptions backward-compatible deserialization** — for any valid JSON object that is missing the `execution_timing` key (including the empty object `{}`), `BacktestAssumptions.model_validate_json()` SHALL succeed, returning an instance with `execution_timing == "NEXT_OPEN"`
    - Generate dicts via `st.dictionaries(st.text(min_size=1).filter(lambda k: k != "execution_timing"), st.one_of(st.integers(), st.text()))`, serialize to JSON, deserialize, assert default
    - Minimum 100 iterations
    - **Validates: Requirements 1.5**
    - **Files Modified**: `tests/unit/strategy/test_backtest_assumptions.py`
    - **Dependencies**: Tasks 1.1, 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_backtest_assumptions.py -v -k "property_4"`
    - **Estimated Complexity**: Low

  - [x]* 1.7 Write unit tests for BacktestAssumptions default construction, immutability, and strict mode
    - `test_default_construction`: `BacktestAssumptions()` produces `execution_timing == "NEXT_OPEN"` (AC-1.2)
    - `test_same_close_construction`: `BacktestAssumptions(execution_timing="SAME_CLOSE")` succeeds
    - `test_frozen_immutability`: Attribute assignment after construction raises error (AC-1.6)
    - `test_strict_rejects_int`: `BacktestAssumptions(execution_timing=1)` raises `ValidationError` (AC-1.3)
    - `test_strict_rejects_none`: `BacktestAssumptions(execution_timing=None)` raises `ValidationError`
    - `test_strict_rejects_lowercase`: `BacktestAssumptions(execution_timing="next_open")` raises `ValidationError` (strict Literal)
    - _Requirements: Req 1.1, 1.2, 1.3, 1.6_
    - **Files Modified**: `tests/unit/strategy/test_backtest_assumptions.py`
    - **Dependencies**: Tasks 1.1, 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_backtest_assumptions.py -v -k "test_default or test_same_close or test_frozen or test_strict"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure `ruff check src/strategy/models.py` passes with zero violations and `pytest tests/unit/strategy/test_backtest_assumptions.py -v` passes all tests.

- [x] 3. Layer 1 — Schema migration and registry read/write API (depends on Layer 0 model)
  - [x] 3.1 Add `_ensure_backtest_assumptions_column()` to `zipline_portfolio_engine.py` and wire from `_init_registry_db()`
    - Implement `_ensure_backtest_assumptions_column(conn: sqlite3.Connection) -> None` following the established `_ensure_strategy_type_column()` pattern: use `PRAGMA table_info(strategies)` to check for column existence, execute `ALTER TABLE strategies ADD COLUMN backtest_assumptions TEXT DEFAULT NULL` if absent, skip silently if already present (AC-2.6)
    - The function takes an open `sqlite3.Connection`, does NOT manage its own transaction (caller handles commit)
    - Propagate `sqlite3.Error` to caller without suppression (AC-2.7)
    - Call `_ensure_backtest_assumptions_column(conn)` from `_init_registry_db()` after the existing `_ensure_strategy_type_column(conn)` call
    - _Requirements: Req 2.1, 2.2, 2.3, 2.6, 2.7_
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Low

  - [x] 3.2 Wire migration call from `ResearchPipeline._ensure_schema()` in `pipeline.py`
    - Import `_ensure_backtest_assumptions_column` from `src.backtest.zipline_portfolio_engine`
    - Call `_ensure_backtest_assumptions_column(conn)` inside `_ensure_schema()` after the existing DDL scripts, within the same `sqlite3.connect(...)` context manager
    - _Requirements: Req 2.2_
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Extend `_persist_to_registry()` with optional `backtest_assumptions` parameter
    - Add `backtest_assumptions: BacktestAssumptions | None = None` parameter to `_persist_to_registry()` (after `data_end_date`)
    - Import `BacktestAssumptions` from `src.strategy.models`
    - **IMPORTANT**: Read the ACTUAL current INSERT OR REPLACE statement in `_persist_to_registry()` before modifying. The `strategies` table has 13+ columns (including `selected_sizing_rule`, `sizing_parameters`, `sizing_adjusted_metrics`, `strategy_type`, `source`). The INSERT may not list all columns. Add `backtest_assumptions` as an additional column to WHATEVER the current column list is — do NOT assume a fixed column count.
    - The parameter value: `backtest_assumptions.model_dump_json()` if not None, else `None` (AC-3.1, AC-3.3)
    - Verify the modified INSERT OR REPLACE column list and VALUES placeholders remain balanced after adding the new column
    - _Requirements: Req 3.1, 3.3_
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Medium

  - [x] 3.4 Add `_read_backtest_assumptions()` helper to `pipeline.py`
    - Import `BacktestAssumptions` from `src.strategy.models`
    - Implement `_read_backtest_assumptions(self, strategy_name: str) -> BacktestAssumptions` on `ResearchPipeline`
    - Open read-only connection to `self._registry_db_path` with `busy_timeout=1000`
    - Query: `SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?` with parameterized query (NFR-6)
    - No row found → raise `PipelineValidationError` with strategy name (AC-3.6)
    - Column is NULL → return `BacktestAssumptions()` defaults (AC-3.4)
    - Valid JSON → `BacktestAssumptions.model_validate_json(blob)` (AC-3.2)
    - Malformed JSON or validation failure → log WARNING with `[SYSTEM.DATA]` domain including strategy name and error, return `BacktestAssumptions()` defaults (AC-3.5)
    - _Requirements: Req 3.2, 3.4, 3.5, 3.6, NFR-6_
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Tasks 3.1, 3.2, 3.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.5 Write unit tests for schema migration and registry write
    - `test_ensure_column_added`: Call `_ensure_backtest_assumptions_column()` on a DB without the column, verify column exists via `PRAGMA table_info` (AC-2.1)
    - `test_ensure_column_idempotent`: Call migration twice without error (AC-2.6)
    - `test_ensure_column_db_error_propagates`: Call on a read-only DB, verify `sqlite3.Error` raised (AC-2.7)
    - `test_persist_writes_backtest_assumptions`: Call `_persist_to_registry()` with a `BacktestAssumptions(execution_timing="SAME_CLOSE")`, read back raw column, verify valid JSON with `execution_timing` field (AC-3.1)
    - `test_persist_null_when_no_assumptions`: Call `_persist_to_registry()` without `backtest_assumptions` param, verify column is NULL
    - `test_existing_rows_preserved`: Insert a strategy row, run migration, verify all original columns preserved (AC-2.3)
    - _Requirements: Req 2.1, 2.2, 2.3, 2.6, 2.7, 3.1, 3.3_
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Tasks 3.1, 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "backtest_assumptions"`
    - **Estimated Complexity**: Medium

  - [x]* 3.6 Write unit tests for registry read helper
    - `test_read_null_returns_default`: Insert strategy with NULL column, verify returns `BacktestAssumptions()` with `execution_timing == "NEXT_OPEN"` (AC-3.4)
    - `test_read_valid_json`: Insert strategy with valid JSON, verify returns correct `BacktestAssumptions` instance (AC-3.2)
    - `test_read_nonexistent_strategy_raises`: Query non-existent name, verify raises `PipelineValidationError` (AC-3.6)
    - `test_read_corrupt_json_returns_default`: Insert strategy with `"not valid json"`, verify returns defaults with WARNING logged (AC-3.5)
    - `test_read_invalid_schema_returns_default`: Insert strategy with `'{"execution_timing": "INVALID"}'`, verify returns defaults with WARNING (AC-3.5)
    - _Requirements: Req 3.2, 3.4, 3.5, 3.6_
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 3.2, 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "read_backtest_assumptions"`
    - **Estimated Complexity**: Medium

  - [x]* 3.7 Write property test for Property 5 (NULL backtest_assumptions always resolves to NEXT_OPEN)
    - **Property 5: NULL backtest_assumptions always resolves to NEXT_OPEN default** — for any registry read where the `backtest_assumptions` column is NULL, the system SHALL return a `BacktestAssumptions` instance with `execution_timing == "NEXT_OPEN"`
    - Create in-memory registry DB, insert N strategies (generated via `st.text(min_size=1, max_size=64, alphabet=st.characters(whitelist_categories=("Ll", "Nd")))`) with NULL column, verify each read returns default
    - Minimum 100 iterations
    - **Validates: Requirements 2.4, 3.4**
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 3.2, 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_5"`
    - **Estimated Complexity**: Low

  - [x]* 3.8 Write property test for Property 6 (malformed JSON falls back to defaults)
    - **Property 6: Malformed JSON falls back to defaults** — for any non-empty string stored in `backtest_assumptions` that is not valid JSON or that fails `BacktestAssumptions` validation, the system SHALL log a WARNING and return `BacktestAssumptions()` (defaults)
    - Generate malformed strings via `st.one_of(st.text(min_size=1).filter(lambda s: not _is_valid_json(s)), st.just('{"execution_timing": 42}'), st.just('{"execution_timing": "BOGUS"}'))`
    - Insert into registry, call `_read_backtest_assumptions()`, assert returns default, assert WARNING logged
    - Minimum 100 iterations
    - **Validates: Requirements 2.5, 3.5**
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 3.2, 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_6"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure `ruff check src/backtest/zipline_portfolio_engine.py src/backtest/pipeline.py` passes with zero violations and `pytest tests/unit/backtest/test_zipline_portfolio_engine.py tests/unit/backtest/test_pipeline.py -v -k "backtest_assumptions or read_backtest"` passes all tests.

- [x] 5. Layer 2 — Zipline engine guard and pipeline engine routing (depends on Layer 1)
  - [x] 5.1 Add `_warn_same_close_strategies()` to `zipline_portfolio_engine.py`
    - Implement `_warn_same_close_strategies(self, strategies: list[BaseStrategy], db_path: Path) -> None` on `ZiplinePortfolioEngine`
    - Open read-only connection to `db_path` with `busy_timeout=1000`
    - For each strategy: query `SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?`
    - If column non-NULL, parse with `json.loads()` (not `BacktestAssumptions` — avoid unnecessary coupling), check if `execution_timing == "SAME_CLOSE"` (AC-5.1)
    - Log one WARNING per SAME_CLOSE strategy: `"Strategy '%s' has execution_timing='SAME_CLOSE' but Zipline always fills at next-open. Use 'research.py simulate' with fill_model=SAME_CLOSE for close-price fills, or pass --execution-timing NEXT_OPEN to the pipeline."` (AC-5.3)
    - Silent on ALL DB errors (registry is optional for Zipline operation)
    - Call from `run()` after strategy instantiation and before simulation begins
    - No warning logged when no SAME_CLOSE strategies present (AC-5.4)
    - _Requirements: Req 5.1, 5.2, 5.3, 5.4_
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Task 3.1 must be complete (schema migration)
    - **Testing Criteria**: `ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Medium

  - [x] 5.2 Add `_resolve_execution_timing()` to `pipeline.py`
    - Implement `_resolve_execution_timing(self, strategy_name: str, cli_override: str | None) -> str` on `ResearchPipeline`
    - Priority: (1) CLI override if not None → use directly (AC-6.2), (2) registry `backtest_assumptions.execution_timing` via `_read_backtest_assumptions()` (AC-6.3), (3) default `"NEXT_OPEN"` (AC-6.4)
    - Log resolved value and source at INFO with `[SYSTEM.DATA]` domain: `"Execution timing for '%s': %s (source: %s)"` (AC-6.7)
    - On any registry read failure (PipelineValidationError, DB error), fall back to `"NEXT_OPEN"` with WARNING (EC-3)
    - Returns `"NEXT_OPEN"` or `"SAME_CLOSE"`
    - _Requirements: Req 6.2, 6.3, 6.4, 6.7, EC-3_
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 3.4 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: Medium

  - [x] 5.3 Add `_run_close_fill_for_candidate()` to `pipeline.py`
    - Implement `_run_close_fill_for_candidate(self, strategy_class: type, params: dict[str, float], strategy_name: str, symbol: str, sec_type: str, initial_capital: float, bar_size: str, start_date: datetime | None, end_date: datetime | None) -> tuple[dict[str, float], NDArray[np.float64]]`
    - Steps: (1) Instantiate strategy with params, (2) load OHLCV from `ParquetStore.read(symbol, sec_type, bar_size)`, (3) apply optional date filtering, (4) call `strategy.generate_signals(df)` to build signal arrays, (5) build `vbt.Portfolio.from_signals()` with `open=close_array` to force close-price fills (AC-4.4), (6) apply slippage/commission per existing pipeline patterns, (7) extract equity curve as 1-D `NDArray[np.float64]`, (8) compute full-period metrics via `MetricsCalculator.compute_all()` with `bar_duration_minutes` resolved from `BAR_SIZE_MINUTES.get(bar_size, 5.0)` imported from `src.core.const` (NOT `self._zipline_engine._bar_size_to_minutes()` which is a private method on another class)
    - Returns `(full_period_metrics, equity_curve)`
    - Propagate exceptions to caller (handled in `_run_post_sweep()` per AC-4.7)
    - _Requirements: Req 4.1, 4.4_
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Tasks 3.2, 5.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: High

  - [x] 5.4 Modify `run_full()` signature and `_run_post_sweep()` routing logic
    - Add `execution_timing: str | None = None` parameter to `run_full()` after `source` (AC-6.1)
    - Add `execution_timing: str | None = None` parameter to `_run_post_sweep()` as well — `run_full()` passes it through. Both signatures must include the parameter for the routing logic to access it.
    - In `_run_post_sweep()`, inside the per-candidate loop after the stress gate, add engine routing:
      - Call `_resolve_execution_timing(strategy_name, execution_timing)` to get effective timing
      - If `"SAME_CLOSE"` → route to `_run_close_fill_for_candidate()`, then split equity curve temporally using sweep's OOS ratio, compute IS/OOS metrics via `MetricsCalculator.compute_all()` with correct `bar_duration_minutes` (AC-9.1), persist via `_persist_to_registry()` passing `BacktestAssumptions(execution_timing="SAME_CLOSE")` (AC-4.5)
      - If `"NEXT_OPEN"` → existing Zipline path unchanged (AC-4.2)
      - If unrecognized value → set candidate status to `"error"`, log ERROR with strategy name and value, continue (AC-4.6)
    - On `_run_close_fill_for_candidate()` exception → set candidate status `"error"`, log ERROR, continue pipeline (AC-4.7)
    - IS/OOS equity curve < 2 bars → set candidate status `"error"`, log WARNING, continue (AC-9.5)
    - `metrics_json` written to registry uses same 5-key structured format as Zipline path: `is_metrics`, `oos_metrics`, `bar_size`, `data_start_date`, `data_end_date` — with NaN→null, sorted keys (AC-9.2)
    - `source` field in `pipeline_runs` records invocation origin, not engine type (AC-9.4)
    - Log routing decision at INFO with strategy name, timing value, and selected engine (AC-4.3)
    - _Requirements: Req 4.1, 4.2, 4.3, 4.5, 4.6, 4.7, 9.1, 9.2, 9.4, 9.5, NFR-1_
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Tasks 5.2, 5.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: High

  - [x]* 5.5 Write unit tests for Zipline engine SAME_CLOSE warning
    - `test_zipline_warns_same_close`: Insert strategy with SAME_CLOSE in registry, call `_warn_same_close_strategies()`, assert WARNING logged with strategy name and alternative suggestions (AC-5.1, AC-5.3)
    - `test_zipline_no_warn_when_all_next_open`: Insert strategy with NEXT_OPEN, verify no timing WARNING logged (AC-5.4)
    - `test_zipline_no_warn_when_null`: Insert strategy with NULL column, verify no WARNING
    - `test_zipline_silent_on_missing_db`: Pass non-existent DB path, verify no error raised
    - `test_zipline_run_completes_with_same_close`: Verify run() returns results using next-open fills even for SAME_CLOSE strategy (AC-5.2)
    - _Requirements: Req 5.1, 5.2, 5.3, 5.4_
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "same_close_warning or warn_same"`
    - **Estimated Complexity**: Medium

  - [x]* 5.6 Write unit tests for pipeline routing and close-fill simulation
    - `test_routing_same_close`: Mock `_run_close_fill_for_candidate`, set timing to SAME_CLOSE, verify it is called (AC-4.1)
    - `test_routing_next_open`: Set timing to NEXT_OPEN, verify Zipline path called (AC-4.2)
    - `test_routing_none_defaults_to_next_open`: Set timing to None, verify Zipline path (AC-4.2)
    - `test_routing_unrecognized_sets_error`: Set timing to "BOGUS", verify candidate status "error" (AC-4.6)
    - `test_close_fill_error_continues_pipeline`: Mock close-fill to raise, verify candidate status "error" and pipeline continues (AC-4.7)
    - `test_routing_logged_at_info`: Verify INFO log with strategy name, timing, engine (AC-4.3)
    - `test_close_fill_uses_close_as_open`: Verify close-fill path passes close prices as the open parameter to `vbt.Portfolio.from_signals()`, forcing close-price fills (AC-4.4)
    - `test_metrics_json_format_close_fill`: Verify close-fill path writes 5-key JSON with NaN→null (AC-9.2)
    - `test_is_oos_split_uses_sweep_ratio`: Verify split ratio matches config (AC-9.1)
    - `test_insufficient_equity_curve_sets_error`: Equity curve < 2 bars → candidate "error" (AC-9.5)
    - `test_source_field_not_engine_dependent`: Verify `source` in `pipeline_runs` is invocation origin (AC-9.4)
    - _Requirements: Req 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 9.1, 9.2, 9.4, 9.5_
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 5.2, 5.3, 5.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "routing or close_fill or execution_timing"`
    - **Estimated Complexity**: High

  - [x]* 5.7 Write property test for Property 7 (engine routing determinism)
    - **Property 7: Engine routing determinism** — for any candidate with resolved `execution_timing` of `"SAME_CLOSE"`, the pipeline SHALL route to the close-fill simulation path; for any candidate with `"NEXT_OPEN"`, absent, or None, the pipeline SHALL route to the Zipline path
    - Generate timing values via `st.sampled_from(["NEXT_OPEN", "SAME_CLOSE", None])`, mock both engine paths, verify the correct one is called
    - Minimum 100 iterations
    - **Validates: Requirements 4.1, 4.2**
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 5.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_7"`
    - **Estimated Complexity**: Medium

  - [x]* 5.8 Write property test for Property 10 (metrics format parity across engines)
    - **Property 10: Metrics format parity across engines** — for any strategy routed through the close-fill path, the `metrics_json` written to the registry SHALL have the same 5-key structure and the same metric key set as a strategy routed through the Zipline path
    - Generate mock equity curves via random walks (`st.integers(min_value=10, max_value=500)` for length), run `MetricsCalculator.compute_all()` on both paths (mock the portfolio simulation, use real MetricsCalculator), verify output key sets match
    - Minimum 100 iterations
    - **Validates: Requirements 9.2**
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 5.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_10"`
    - **Estimated Complexity**: Medium

- [x] 6. Verify Layer 2
  - Ensure `ruff check src/backtest/zipline_portfolio_engine.py src/backtest/pipeline.py` passes with zero violations and `pytest tests/unit/backtest/test_zipline_portfolio_engine.py tests/unit/backtest/test_pipeline.py -v -k "same_close or routing or close_fill or execution_timing or property_7 or property_10"` passes all tests.

- [x] 7. Layer 3 — Live dispatcher warning (depends on Layer 0 model, independent of pipeline routing)
  - [x] 7.1 Add `_check_backtest_timing_warning()` to `src/execution/dispatcher.py`
    - Implement `_check_backtest_timing_warning(self, strategy_name: str) -> None` on `StrategyDispatcher`
    - Import `BacktestAssumptions` from `src.strategy.models` — this import direction is PERMITTED by `architecture.md` §4 cross-contamination DAG (`src/strategy/` is imported by `src/execution/`). The import is for a read-only informational advisory, not a structural dependency on backtest configuration.
    - Open read-only connection to `self._config.storage.strategy_registry_db` with `busy_timeout=1000` (AC-8.5)
    - Query: `SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?` (parameterized, NFR-6)
    - If column non-NULL: parse via `BacktestAssumptions.model_validate_json(blob)` to get validated `execution_timing`
    - If `execution_timing == "SAME_CLOSE"`: log WARNING with `[STRATEGY.EXEC]` domain: `"Strategy '%s' was backtested with execution_timing='SAME_CLOSE' — live execution uses next-open fills regardless. Backtest metrics may not reflect live fill behavior."` (AC-8.2)
    - Silent on ALL failure modes: FileNotFoundError, sqlite3.OperationalError, busy_timeout exceeded, no row, NULL column, ValidationError from malformed JSON (AC-8.4)
    - Does NOT block activation (AC-8.3)
    - Insert call in `_activate_single_strategy()` between Step 7 (DB state check) and Step 8 (register + transition): `self._check_backtest_timing_warning(strat_name)` wrapped in a bare `try/except Exception` (permissible here because this is informational advisory, not live order path)
    - _Requirements: Req 8.1, 8.2, 8.3, 8.4, 8.5, NFR-6_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Task 3.1 must be complete (schema exists for query)
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Medium

  - [x]* 7.2 Write unit tests for dispatcher backtest timing warning
    - `test_dispatcher_warns_same_close`: Insert strategy with `SAME_CLOSE` in mock registry, call `_check_backtest_timing_warning()`, assert WARNING logged with `[STRATEGY.EXEC]` domain and strategy name (AC-8.2)
    - `test_dispatcher_no_warn_next_open`: Insert strategy with `NEXT_OPEN`, verify no timing WARNING
    - `test_dispatcher_silent_on_null_column`: NULL `backtest_assumptions` → no warning, no error (AC-8.4)
    - `test_dispatcher_silent_on_missing_db`: Non-existent registry path → no error (AC-8.4)
    - `test_dispatcher_silent_on_timeout`: Simulate busy_timeout by locking DB → no error (AC-8.4)
    - `test_dispatcher_silent_on_malformed_json`: Insert invalid JSON → no error (AC-8.4)
    - `test_dispatcher_silent_on_no_row`: Strategy not in registry → no error (AC-8.4)
    - `test_dispatcher_does_not_block_activation`: Mock registry to raise, verify `_activate_single_strategy()` completes (AC-8.3)
    - _Requirements: Req 8.1, 8.2, 8.3, 8.4, 8.5_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "backtest_timing"`
    - **Estimated Complexity**: Medium

  - [x]* 7.3 Write property test for Property 11 (dispatcher warning is non-blocking)
    - **Property 11: Dispatcher warning is non-blocking** — for any strategy activation in the dispatcher, regardless of `backtest_assumptions` value, registry lookup outcome, or DB connectivity status, the activation flow SHALL complete without being blocked or aborted by the timing check
    - Generate registry states via `st.one_of(st.just(None), st.just('{"execution_timing": "SAME_CLOSE"}'), st.just('{"execution_timing": "NEXT_OPEN"}'), st.text(min_size=0, max_size=50))` for column values, plus `st.booleans()` for DB-exists/missing
    - For each generated scenario: set up mock registry state, call `_check_backtest_timing_warning()`, assert no exception raised
    - Minimum 100 iterations
    - **Validates: Requirements 8.3, 8.4**
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "property_11"`
    - **Estimated Complexity**: Medium

- [x] 8. Verify Layer 3
  - Ensure `ruff check src/execution/dispatcher.py` passes with zero violations and `pytest tests/unit/execution/test_dispatcher.py -v -k "backtest_timing or property_11"` passes all tests.

- [x] 9. Layer 4 — CLI commands (depends on Layers 1 and 2 for read/write and routing)
  - [x] 9.1 Add `--execution-timing` flag to `pipeline` subparser and modify `_cmd_pipeline()`
    - In `src/cli/research/commands.py`, locate the pipeline subparser (`pl`) and add:
      ```python
      pl.add_argument("--execution-timing", default=None, type=str.upper, choices=["NEXT_OPEN", "SAME_CLOSE"], help="Override execution timing for all strategies in this run")
      ```
    - `type=str.upper` handles case-insensitive matching (AC-6.1). `argparse` rejects invalid values with a standard error listing valid choices (AC-6.6).
    - In `_cmd_pipeline()` (around line 2322), forward `args.execution_timing` to `pipeline.run_full(..., execution_timing=args.execution_timing)` (AC-6.2)
    - CLI override does NOT modify registry (AC-6.5) — `run_full()` uses the value for routing only
    - _Requirements: Req 6.1, 6.2, 6.5, 6.6_
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: Task 5.4 must be complete (run_full accepts execution_timing)
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: Low

  - [x] 9.2 Add `set-timing` subparser and `_cmd_set_timing()` handler
    - In `src/cli/research/commands.py`, add a new subparser:
      ```python
      st = subparsers.add_parser("set-timing", help="Set execution timing for a strategy")
      st.add_argument("--strategy", required=True, type=str, help="Strategy name in registry")
      st.add_argument("--timing", required=True, type=str.upper, choices=["NEXT_OPEN", "SAME_CLOSE"], help="Execution timing (NEXT_OPEN or SAME_CLOSE)")
      ```
    - Implement `_cmd_set_timing(args: argparse.Namespace, config: SystemConfig) -> int`:
      (1) Connect to registry DB at `config.storage.strategy_registry_db` with parameterized queries (NFR-6)
      (2) Verify strategy exists: `SELECT strategy_name FROM strategies WHERE strategy_name = ?` → not found → print error, return 1 (AC-7.3)
      (3) Read existing `backtest_assumptions` JSON (treat NULL as `"{}"`)
      (4) Parse with `json.loads()`, merge `execution_timing` value
      (5) Validate via `BacktestAssumptions.model_validate()` (AC-7.5) — drops unrecognized keys via `extra="ignore"` (AC-7.2)
      (6) Write back `model_dump_json()` to `backtest_assumptions` column
      (7) Print confirmation: `f"Updated '{args.strategy}' execution_timing to '{args.timing}'"`, return 0 (AC-7.4)
      On DB error → print error, return 1 (AC-7.7)
    - Import `BacktestAssumptions` from `src.strategy.models`
    - Register handler in the subparser dispatch logic
    - _Requirements: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, NFR-6_
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: Tasks 3.1, 3.3, 3.4 must be complete
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.3 Write unit tests for CLI commands
    - `test_cli_execution_timing_case_insensitive`: Parse `--execution-timing same_close`, verify `args.execution_timing == "SAME_CLOSE"` (AC-6.1)
    - `test_cli_execution_timing_invalid_exits`: Parse `--execution-timing BOGUS`, verify SystemExit raised (AC-6.6)
    - `test_cli_override_passed_to_pipeline`: Mock `run_full()`, verify `execution_timing` kwarg forwarded (AC-6.2)
    - `test_cmd_set_timing_success`: Create registry with strategy, call `_cmd_set_timing()`, verify returns 0 and column updated (AC-7.4)
    - `test_cmd_set_timing_nonexistent_strategy`: Call with non-existent name, verify returns 1 with error message (AC-7.3)
    - `test_cmd_set_timing_db_failure`: Mock DB to raise, verify returns 1 (AC-7.7)
    - `test_cmd_set_timing_invalid_timing_exits`: Parse `--timing BOGUS`, verify SystemExit (AC-7.6)
    - _Requirements: Req 6.1, 6.2, 6.6, 7.1, 7.3, 7.4, 7.6, 7.7_
    - **Files Modified**: `tests/unit/cli/test_research_commands.py` (or the existing CLI test file — verify actual project test layout before creating)
    - **Dependencies**: Tasks 9.1, 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/test_research_cli.py -v -k "set_timing or execution_timing"`
    - **Estimated Complexity**: Medium

  - [x]* 9.4 Write property test for Property 8 (CLI override does not mutate registry)
    - **Property 8: CLI override does not mutate registry** — for any pipeline invocation with `--execution-timing` provided, the effective timing used for engine routing SHALL match the CLI value, AND the strategy's `backtest_assumptions` in the registry SHALL remain unchanged after the run completes
    - Generate `st.sampled_from(["NEXT_OPEN", "SAME_CLOSE"])` for CLI override and for initial registry timing, run pipeline (mocked engines), verify registry column unchanged after run
    - Minimum 100 iterations
    - **Validates: Requirements 6.2, 6.5**
    - **Files Modified**: `tests/unit/backtest/test_pipeline_cli.py`
    - **Dependencies**: Tasks 5.4, 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline_cli.py -v -k "property_8"`
    - **Estimated Complexity**: Medium

  - [x]* 9.5 Write property test for Property 9 (set-timing merge preserves only model-recognized fields)
    - **Property 9: set-timing merge preserves only model-recognized fields** — for any existing `backtest_assumptions` JSON blob (including ones with unrecognized keys), the `set-timing` command SHALL round-trip through `BacktestAssumptions.model_validate()` → `model_dump_json()`, producing a blob containing only model-defined fields
    - Generate existing blobs with extra keys via `st.dictionaries(st.text(min_size=1, max_size=20), st.one_of(st.integers(), st.text(max_size=10), st.booleans()))` merged with valid `execution_timing`
    - Call `_cmd_set_timing()`, read back column, parse JSON, assert only `execution_timing` key present
    - Minimum 100 iterations
    - **Validates: Requirements 7.2**
    - **Files Modified**: `tests/unit/backtest/test_pipeline_cli.py`
    - **Dependencies**: Task 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline_cli.py -v -k "property_9"`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 4
  - Ensure `ruff check src/cli/research/commands.py` passes with zero violations and `pytest tests/unit/test_research_cli.py tests/unit/backtest/test_pipeline_cli.py -v -k "set_timing or execution_timing or property_8 or property_9"` passes all tests.

- [x] 11. Layer 5 — Package exports and final verification
  - [x] 11.1 Update package exports and run full verification suite
    - If `BacktestAssumptions` is consumed across package boundaries (e.g. `from src.strategy import BacktestAssumptions`), add it to `src/strategy/__init__.py`'s `__all__` list (maintain alphabetical order). Per `architecture.md` §9, add to package `__init__.py` only if external consumers need the `from src.strategy import X` path.
    - Verify no circular dependencies introduced: `lint-imports` must pass
    - Verify `ruff check . && ruff format --check .` passes with zero violations
    - Run full test suite: `pytest tests/ -x --tb=short` to confirm no regressions (NFR-1)
    - Verify test coverage for modified modules meets 80% target (NFR-3): `pytest tests/ --cov=src/strategy/models --cov=src/backtest/zipline_portfolio_engine --cov=src/backtest/pipeline --cov=src/execution/dispatcher --cov=src/cli/research/commands --cov-report=term-missing`
    - _Requirements: NFR-1, NFR-2, NFR-3, NFR-5_
    - **Files Modified**: `src/strategy/__init__.py` (conditional)
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: `ruff check . && ruff format --check . && pytest tests/ -x --tb=short`
    - **Estimated Complexity**: Low

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints (Verify Layer N) ensure incremental validation between layers
- Property tests validate universal correctness properties from the design document using Hypothesis with minimum 100 iterations each
- Unit tests validate specific examples and edge cases
- The dispatcher (Layer 3) imports `BacktestAssumptions` from `src.strategy.models` for validated parsing — this import direction is permitted by `architecture.md` §4 cross-contamination DAG (`src/strategy/` is in the allowed import set for `src/execution/`)
- Layer 3 (dispatcher) is independent of Layer 2 (pipeline routing) and can be developed in parallel after Layer 1 completes
- All SQL queries use parameterized `?` placeholders per NFR-6

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["1.3", "3.1"] },
    { "id": 2, "tasks": ["1.4", "3.2"] },
    { "id": 3, "tasks": ["1.5", "3.3"] },
    { "id": 4, "tasks": ["1.6", "3.4", "3.5"] },
    { "id": 5, "tasks": ["1.7", "3.6", "5.1", "7.1"] },
    { "id": 6, "tasks": ["3.7", "5.2", "7.2"] },
    { "id": 7, "tasks": ["3.8", "5.3", "5.5", "7.3"] },
    { "id": 8, "tasks": ["5.4"] },
    { "id": 9, "tasks": ["5.6", "9.1"] },
    { "id": 10, "tasks": ["5.7", "9.2"] },
    { "id": 11, "tasks": ["5.8", "9.3"] },
    { "id": 12, "tasks": ["9.4", "11.1"] },
    { "id": 13, "tasks": ["9.5"] }
  ]
}
```

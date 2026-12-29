# Implementation Plan: Evaluation Pipeline & Discard Engine (Feature 3.4)

## Overview

Leaf-first implementation of the evaluation pipeline and discard engine, preceded by a prerequisite retrofit of date-range persistence into SweepMetadata (Feature 3.1 backfill). Each layer builds strictly on predecessors — no forward references. Layer 0 contains pure-leaf modules with no internal dependencies; Layer 1 builds the ABC, evaluator implementations, and result models; Layer 2 adds the discard engine and registry update logic; Layer 3 orchestrates the evaluation pipeline; Layer 4 provides CLI wiring and integration with the existing sweep pipeline. Property-based tests (Hypothesis) validate the 12 correctness properties from the design document.

## Tasks

- [x] 0. Pre-Task — Retrofit date range persistence into SweepEngine (Feature 3.1 backfill)
  - [x] 0.1 Add `data_start_date` and `data_end_date` fields to `SweepMetadata`
    - Add `data_start_date: str | None = None` field (ISO 8601 UTC string, or None = earliest available)
    - Add `data_end_date: str | None = None` field (ISO 8601 UTC string, or None = latest available)
    - These are optional fields with None defaults for backward compatibility with existing JSON outputs
    - **Requirement Trace**: Req 5.3 (is_period/oos_period in discard metadata)
    - **Files Modified**: `src/backtest/vectorbt_screener.py`
    - **Dependencies**: None (extends existing model)
    - **Testing Criteria**: `ruff check src/backtest/vectorbt_screener.py`
    - **Estimated Complexity**: Low

  - [x] 0.2 Thread `start_date` and `end_date` through `_process_symbol()` → `_write_results()`
    - Add `start_date: datetime | None` and `end_date: datetime | None` parameters to `_write_results()`
    - Pass `start_date.isoformat()` and `end_date.isoformat()` (or None) to the `SweepMetadata` constructor
    - Thread the dates from `run_sweep()` → `_process_symbol()` → `_write_results()` (they're already available in `run_sweep()`)
    - **Requirement Trace**: Req 5.3 (is_period/oos_period in discard metadata)
    - **Files Modified**: `src/backtest/vectorbt_screener.py`
    - **Dependencies**: Task 0.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/vectorbt_screener.py`
    - **Estimated Complexity**: Low

  - [x] 0.3 Persist `data_start_date` and `data_end_date` to Strategy Registry DB
    - In `ZiplinePortfolioEngine._persist_to_registry()`, add `data_start_date` and `data_end_date` to the `metrics_json` JSON blob (alongside existing `is_metrics`/`oos_metrics` keys)
    - When reading from registry in the evaluation pipeline, these fields provide the screening period for `is_period`/`oos_period` in discard metadata
    - **Requirement Trace**: Req 5.3, Req 8.3
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Task 0.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Low

  - [x] 0.4 Write unit tests for date range persistence
    - Test `SweepMetadata` serializes/deserializes with date fields present
    - Test `SweepMetadata` serializes/deserializes with date fields as None (backward compat)
    - Test `_write_results()` includes dates in output JSON
    - Test registry DB row includes `data_start_date`/`data_end_date` in `metrics_json`
    - **Requirement Trace**: Req 5.3
    - **Files Modified**: `tests/unit/backtest/test_vectorbt_screener.py`
    - **Dependencies**: Tasks 0.1, 0.2, 0.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_vectorbt_screener.py -v -k "date_range"`
    - **Estimated Complexity**: Medium

  - [x] 0.5 Add intelligent date defaults to `sweep` CLI subcommand
    - Change `--start` default from `None` to a computed value: 3 years (1095 days) before today in `YYYYMMDD` format
    - Change `--end` default from `None` (today) to the last closed business day via `pd.Timestamp.today().normalize() - BDay(1)`. This automatically handles all cases: Monday → Friday, Tuesday → Monday, Saturday → Friday, Sunday → Friday. No manual day-of-week branching — `BDay` subtraction skips weekends natively.
    - Update help text: `--start` → "Start date (YYYYMMDD, default: 3 years ago)", `--end` → "End date (YYYYMMDD, default: last closed business day)"
    - When user explicitly passes `--start` or `--end`, their value overrides the computed default
    - Implement as a helper function `_compute_default_sweep_dates() -> tuple[str, str]` called at the top of the sweep command handler (not at argparse definition time — argparse defaults remain None, computation happens in the handler)
    - Log the resolved date range at INFO with `domain="[SYSTEM.DATA]"`: "Sweep date range: {start} to {end} (default)" or "Sweep date range: {start} to {end} (user-specified)"
    - **Requirement Trace**: Req 5.3 (data period traceability)
    - **Files Modified**: `research.py`
    - **Dependencies**: None (extends existing CLI)
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Low

- [x] 0.6. Verify Pre-Task
  - Ensure all tests pass: `ruff check src/backtest/vectorbt_screener.py src/backtest/zipline_portfolio_engine.py` & `pytest tests/unit/backtest/test_vectorbt_screener.py -v -k "date_range"` and verify 100% pass rate.

- [x] 1. Layer 0 — Leaf modules (no internal dependencies)
  - [x] 1.1 Add `EvaluationError` to `src/core/errors.py`
    - Add `EvaluationError(Exception)` with structured diagnostic fields: `message: str`, `available_metrics: dict[str, float | None] | None = None`, `missing_metrics: list[str] | None = None`, `strategy_name: str | None = None`, `metrics_timestamp: str | None = None`. All optional fields default to None for simple error cases (e.g., DB unreachable). Structured fields used when metrics are insufficient for evaluation.
    - Covers: unreachable registry DB, metric reconstruction failures, invalid pipeline configuration
    - **Requirement Trace**: Req 13.1, 13.2
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Extend `BacktestConfig` in `src/core/config.py` with evaluation fields
    - Add `evaluation_metrics: list[str]` field with default `["zero_sharpe", "sharpe", "max_drawdown"]`
    - Add `evaluator_thresholds: dict[str, float]` field with default `{"sharpe_degradation_limit": 0.35, "max_drawdown_ratio_limit": 1.5}`
    - Add `@field_validator("evaluation_metrics")` rejecting empty list with descriptive error message
    - Validate via Pydantic at startup — empty list raises `ValueError` mentioning at least one evaluator required
    - **Requirement Trace**: Req 9.1, 9.2, 9.3, 9.4
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x] 1.3 Create `tests/unit/backtest/test_evaluation.py` (empty test file)
    - Empty test module to establish test infrastructure for evaluation pipeline
    - **Requirement Trace**: N/A (test infrastructure)
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_evaluation"`
    - **Estimated Complexity**: Low

  - [x] 1.4 Add `.failed_strategies/` to `.gitignore`
    - Append `src/strategy/.failed_strategies/` to the project `.gitignore` file
    - **Requirement Trace**: Req 5.5
    - **Files Modified**: `.gitignore`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `Select-String -Path .gitignore -Pattern "failed_strategies"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all tests pass: `ruff check src/core/errors.py src/core/config.py` and verify zero violations.

- [x] 3. Layer 1 — ABC, evaluator implementations, and result models
  - [x] 3.1 Implement `AbstractStrategyEvaluator` ABC and `EVALUATOR_REGISTRY` in `src/backtest/evaluation.py`
    - Create `src/backtest/evaluation.py` module
    - Implement `AbstractStrategyEvaluator(abc.ABC)` with `metric_name` abstract property and `evaluate(in_sample_metrics, out_of_sample_metrics) -> bool` abstract method
    - Two-method ABC only — no additional lifecycle hooks
    - Define `EVALUATOR_REGISTRY: dict[str, type[AbstractStrategyEvaluator]]` as a plain dict literal (populated after all evaluator classes are defined)
    - **Requirement Trace**: Req 2.2, 14.1, 14.4
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: Low

  - [x] 3.2 Implement `ZeroSharpeEvaluator` in `src/backtest/evaluation.py`
    - Implement `ZeroSharpeEvaluator(AbstractStrategyEvaluator)` with `metric_name` returning `"zero_sharpe"`
    - `evaluate()` returns `True` (discard) when OOS Sharpe is `<= 0`, `NaN`, or `None`
    - `evaluate()` returns `False` (pass) when OOS Sharpe is `> 0` and finite
    - NaN classification is NOT on this evaluator — it lives on the pipeline orchestrator (`_classify_nan_reason()` method implemented in Task 8.2). The ZeroSharpeEvaluator only returns `True` when Sharpe is NaN/None/<=0.
    - NaN classification logic is owned by the pipeline orchestrator (not the evaluator). The evaluator only returns True for NaN. The pipeline's `_classify_nan_reason()` checks `oos_metrics["num_trades"]` == 0 → `"ZERO_TRADES"`, equity curve length < 2 → `"DIV_BY_ZERO"`, otherwise → `"ZERO_VARIANCE"`
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 1.5, 1.6
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: Medium

  - [x] 3.3 Implement `SharpeRatioEvaluator` in `src/backtest/evaluation.py`
    - Implement `SharpeRatioEvaluator(AbstractStrategyEvaluator)` with `__init__(self, threshold: float = 0.35)`
    - `metric_name` returns `"sharpe_degradation"`
    - Read-only `threshold` property
    - `evaluate()` computes `(IS_Sharpe - OOS_Sharpe) / IS_Sharpe`; returns `True` if exceeds threshold
    - Guard: if `IS_Sharpe <= 0` → return `False` (avoid division-by-zero, defer to other evaluators)
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: Medium

  - [x] 3.4 Implement `MaxDrawdownEvaluator` in `src/backtest/evaluation.py`
    - Implement `MaxDrawdownEvaluator(AbstractStrategyEvaluator)` with `__init__(self, threshold: float = 1.5)`
    - `metric_name` returns `"max_drawdown_ratio"`
    - Read-only `threshold` property
    - `evaluate()` computes `abs(OOS_MaxDD) > threshold * abs(IS_MaxDD)`; returns `True` if exceeded
    - Guard: if `IS_MaxDD == 0` → return `False` (avoid edge case)
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: Medium

  - [x] 3.5 Implement Pydantic result models in `src/backtest/evaluation.py`
    - Implement `EvaluatorOutcome(BaseModel)` with `model_config = {"frozen": True}`: `metric_name`, `passed` (bool), `computed_value` (float | None), `threshold` (float | None), `nan_reason` (str | None), `error` (str | None)
    - Implement `EvaluationResult(BaseModel)` with `model_config = {"frozen": True}`: `strategy_name`, `decision` (str), `discard_reason` (str | None), `nan_reason` (str | None), `evaluator_results` (dict[str, EvaluatorOutcome]), `persisted` (bool)
    - Implement `BatchEvaluationResult(BaseModel)` with `model_config = {"frozen": True}`: `results` (list[EvaluationResult]), `total_evaluated`, `total_passed`, `total_discarded`, `sweep_metadata` (optional)
    - Implement `DiscardMetadata(BaseModel)` with `model_config = {"frozen": True}`: `source_hash`, `parameters`, `is_metrics`, `oos_metrics`, `evaluation_results`, `discard_reason`, `nan_reason` (optional), `discard_timestamp`, `is_period`, `oos_period`
    - **Requirement Trace**: Req 11.1, 11.2, 11.3, 5.3, 5.6
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: Medium

  - [x] 3.6 Populate `EVALUATOR_REGISTRY` dict literal
    - Set `EVALUATOR_REGISTRY = {"zero_sharpe": ZeroSharpeEvaluator, "sharpe": SharpeRatioEvaluator, "max_drawdown": MaxDrawdownEvaluator}`
    - Plain dict literal — no plugin discovery, no `importlib`, no metaclass
    - **Requirement Trace**: Req 2.2, 14.1
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Tasks 3.2, 3.3, 3.4 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: Low

  - [x]* 3.7 Write property tests for evaluator classification logic
    - **Property 1: ZeroSharpe Binary Classification** — for any OOS sharpe value (float, NaN, None), ZeroSharpeEvaluator returns True iff sharpe <= 0, NaN, or None
    - **Validates: Requirements 1.2, 1.3, 1.4**
    - **Property 4: Sharpe Degradation Formula** — for any IS/OOS sharpe pair where IS > 0 and both finite, returns True iff `(IS - OOS) / IS > threshold`; when IS <= 0, always returns False
    - **Validates: Requirements 3.1, 3.2**
    - **Property 5: Max Drawdown Ratio Formula** — for any IS/OOS max_drawdown where IS != 0 and both finite, returns True iff `abs(OOS) > threshold * abs(IS)`; when IS == 0, always returns False
    - **Validates: Requirements 4.1, 4.2**
    - Use Hypothesis strategies for generating random float values, NaN, None, boundary values
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Tasks 3.2, 3.3, 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "property"` 
    - **Estimated Complexity**: High

  - [x]* 3.8 Write unit tests for evaluators and result models
    - Test ZeroSharpeEvaluator: NaN with zero trades, NaN with insufficient data, NaN with degenerate edge, exactly 0.0 sharpe, negative sharpe, positive sharpe
    - Test SharpeRatioEvaluator: threshold boundary (0.35 exactly), IS=0 guard, IS negative guard
    - Test MaxDrawdownEvaluator: threshold boundary (1.5 exactly), IS=0 guard, both negative values
    - Test EvaluatorOutcome, EvaluationResult, BatchEvaluationResult, DiscardMetadata model validation and immutability
    - Test EVALUATOR_REGISTRY contains exactly 3 entries with correct keys
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 3.1, 3.2, 4.1, 4.2, 11.1, 11.2, 11.3
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Tasks 3.2, 3.3, 3.4, 3.5, 3.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "not property"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/backtest/evaluation.py` & `pytest tests/unit/backtest/test_evaluation.py -v` and verify 100% pass rate.

- [x] 5. Layer 2 — Processing modules (DiscardEngine, registry updates)
  - [x] 5.1 Implement `DiscardEngine` class in `src/backtest/evaluation.py`
    - Implement `DiscardEngine.__init__(self, strategy_dir: Path, archive_dir: Path)` — creates `archive_dir` if not exists
    - Implement `archive_strategy()` method with all parameters from design
    - File move via `shutil.move()` (cross-filesystem safe)
    - Handle missing source file: log WARNING with `domain="[SYSTEM.DATA]"`, write metadata JSON only
    - Handle name collisions: append `_{unix_epoch_seconds}` suffix before file extension
    - Handle `FileNotFoundError` during move: log WARNING, proceed to metadata generation
    - Handle permission errors during move: log ERROR, write metadata JSON anyway
    - Validate metadata via `DiscardMetadata` Pydantic model before writing
    - If Pydantic validation fails: log ERROR with details, skip metadata write, continue
    - Never delete strategy files — movement only
    - Use `logging.getLogger(__name__)` with `domain="[SYSTEM.DATA]"` extra field
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, 5.10
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 3.5 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: High

  - [x] 5.2 Implement registry DB update logic in `src/backtest/evaluation.py`
    - Implement `_update_registry(self, strategy_name, result) -> bool` as method on `EvaluationPipeline` (forward reference — will be wired in Layer 3)
    - Single SQLite transaction: SELECT existing `metrics_json`, deserialize, merge `"evaluation"` key, UPDATE `status` and `metrics_json`
    - Status update: `"evaluated"` if pass, `"discarded"` if discard
    - Handle strategy not in registry: log WARNING, return `False`
    - Handle SQLite errors: rollback (automatic with context manager), log ERROR, return `False`
    - WAL mode for SQLite connection
    - Use explicit `sqlite3.connect()` with `with conn:` context manager for transactions
    - **Requirement Trace**: Req 6.1, 6.2, 6.3, 6.4, 13.4
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 3.5 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: Medium

  - [x]* 5.3 Write property tests for DiscardEngine and registry updates
    - **Property 6: Discard Metadata Completeness** — for any discarded strategy, the generated DiscardMetadata model passes Pydantic validation with all required fields present
    - **Validates: Requirements 5.3, 5.6**
    - **Property 7: Metrics JSON Merge Roundtrip** — for any valid existing metrics_json and EvaluationResult, merging evaluation key preserves original metrics AND evaluation results
    - **Validates: Requirements 6.3, 8.2**
    - Use Hypothesis to generate random metrics dicts and evaluation results
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Tasks 5.1, 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "property_6 or property_7"`
    - **Estimated Complexity**: High

  - [x]* 5.4 Write unit tests for DiscardEngine
    - Test missing source file: metadata-only path, WARNING logged
    - Test name collision: suffix `_{unix_epoch}` appended to both .py and _metadata.json
    - Test Pydantic validation failure: ERROR logged, metadata write skipped
    - Test permission error during move: ERROR logged, metadata written anyway
    - Test `FileNotFoundError` during move: WARNING logged, metadata generation continues
    - Test archive directory auto-creation
    - Test normal archival: .py moved and _metadata.json written with correct content
    - **Requirement Trace**: Req 5.1, 5.2, 5.4, 5.5, 5.7, 5.8, 5.9, 5.10
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "discard_engine"`
    - **Estimated Complexity**: Medium

  - [x]* 5.5 Write unit tests for registry DB updates
    - Test successful update: status changed, metrics_json merged with evaluation key
    - Test strategy not in registry: WARNING logged, returns False
    - Test SQLite error: rollback, ERROR logged, returns False
    - Test transaction atomicity: partial failure does not leave inconsistent state
    - **Requirement Trace**: Req 6.1, 6.2, 6.3, 6.4
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "registry"`
    - **Estimated Complexity**: Medium

- [x] 6. Verify Layer 2
  - Ensure all tests pass: `ruff check src/backtest/evaluation.py` & `pytest tests/unit/backtest/test_evaluation.py -v` and verify 100% pass rate.

- [x] 7. Checkpoint — Core evaluation logic complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_evaluation.py -v`

- [x] 8. Layer 3 — Pipeline orchestrator (EvaluationPipeline)
  - [x] 8.1 Implement `EvaluationPipeline.__init__()` with config validation
    - Implement `EvaluationPipeline.__init__(self, config, registry_db_path, strategy_dir, archive_dir, parquet_store=None)`
    - Validate `evaluation_metrics` against `EVALUATOR_REGISTRY` keys — raise `ConfigurationError` for unknown names
    - Validate required thresholds present for configured evaluators — raise `ConfigurationError` if missing
    - Instantiate evaluators from config (pass thresholds to constructors where applicable)
    - Instantiate `DiscardEngine`
    - Open SQLite connection to registry DB — raise `EvaluationError` if unreachable
    - Log pipeline initialization at INFO with evaluator count and names, `domain="[SYSTEM.DATA]"`
    - **Requirement Trace**: Req 2.1, 2.2, 9.3, 9.4, 13.2
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Tasks 5.1, 5.2, 3.6 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: Medium

  - [x] 8.2 Implement `_run_evaluator_chain()` method
    - Execute ALL configured evaluators for every candidate — no short-circuit
    - Catch exceptions per evaluator: log ERROR, mark as `"error"` in results, continue
    - Collect `EvaluatorOutcome` per evaluator into dict
    - Apply OR-gate: any `passed == False` (discard) → decision = `"discard"`
    - If all pass → decision = `"pass"`
    - Classify NaN reason before chain if OOS Sharpe is NaN
    - Build and return `EvaluationResult` model
    - Log each evaluator result at INFO (pass) or WARNING (discard) with `domain="[SYSTEM.DATA]"`
    - **Requirement Trace**: Req 2.3, 2.4, 2.5, 2.6, 13.1, 12.2
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 8.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: High

  - [x] 8.3 Implement `evaluate_sweep()` method (quick path)
    - Accept `SweepOutput` instance, iterate `results` list of `PerformanceProfile` objects
    - Extract `is_metrics` and `oos_metrics` from each `PerformanceProfile`
    - Use `metadata.strategy_name` and `metadata.source_hash` for registry lookups
    - Call `_run_evaluator_chain()` for each candidate
    - For discarded candidates: invoke `DiscardEngine.archive_strategy()`
    - For all candidates: call `_update_registry()`
    - Build and return `BatchEvaluationResult` with counts and sweep_metadata
    - Log batch summary at INFO: N evaluated, M passed, K discarded
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 12.1, 12.3
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 8.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: High

  - [x] 8.4 Implement `evaluate_strategy()` method (standalone path)
    - Query Strategy Registry DB for strategy by name
    - Reconstruct IS and OOS metrics from stored `metrics_json`
    - Validate deserialized metrics against `MetricsProfile` Pydantic model — raise `EvaluationError` if validation fails
    - If stored metrics insufficient (missing fields required by evaluator chain): raise structured `EvaluationError` with `available_metrics` (dict of present metric keys → values), `missing_metrics` (list of required but absent keys), `strategy_name`, and `metrics_timestamp` from the registry row. Do NOT dynamically import, instantiate, or re-execute the strategy.
    - CLI catches the structured `EvaluationError` and prints a diagnostic table showing available metrics, missing metrics, and the instruction: `research.py sweep --strategy <name>` to regenerate
    - Call `_run_evaluator_chain()` then archive/update as appropriate
    - Return `EvaluationResult`
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 8.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: High

  - [x] 8.5 Implement `evaluate_all_screened()` method
    - Query registry for all strategies with `status = "screened"`
    - Iterate and call `evaluate_strategy()` for each
    - Collect results into `BatchEvaluationResult`
    - Per-candidate error handling: log ERROR, skip candidate, continue
    - **Requirement Trace**: Req 10.2
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 8.4 must be complete
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: Medium

  - [x]* 8.6 Write property tests for pipeline orchestration
    - **Property 2: OR-Gate Composition** — for any list of evaluator boolean results, pipeline decision is "discard" iff at least one returns True
    - **Validates: Requirements 2.3, 2.4**
    - **Property 3: Complete Evaluator Execution** — for any candidate and N evaluators, evaluator_results dict has exactly N entries regardless of intermediate discards
    - **Validates: Requirements 2.5**
    - **Property 8: Batch Result Cardinality Invariant** — for any SweepOutput with N results, BatchEvaluationResult has total_evaluated == N and total_passed + total_discarded == N and len(results) == N
    - **Validates: Requirements 7.4, 11.1, 11.2**
    - **Property 9: Config Validation Rejects Unknown Evaluators** — for any evaluation_metrics list containing a string not in EVALUATOR_REGISTRY, initialization raises ConfigurationError
    - **Validates: Requirements 9.3**
    - **Property 11: Exception Isolation** — for any evaluator that raises during evaluate(), pipeline catches exception, records error status, and still produces results for all remaining evaluators and candidates
    - **Validates: Requirements 13.1**
    - Use Hypothesis to generate random evaluator result combinations and config lists
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Tasks 8.1, 8.2, 8.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "property_2 or property_3 or property_8 or property_9 or property_11"`
    - **Estimated Complexity**: High

  - [x]* 8.7 Write unit tests for pipeline methods
    - Test `evaluate_sweep()` with mocked SweepOutput: correct pass/discard counts
    - Test `evaluate_strategy()` with existing registry entry: metrics deserialized and evaluated
    - Test `evaluate_strategy()` with missing strategy: raises EvaluationError
    - Test `evaluate_all_screened()`: iterates all screened, handles per-candidate errors
    - Test `_run_evaluator_chain()` with one evaluator raising: error status recorded, others run
    - Test pipeline initialization with unknown evaluator name: raises ConfigurationError
    - Test pipeline initialization with empty metrics list: raises ConfigurationError (via Pydantic)
    - Test DB unreachable at init: raises EvaluationError
    - **Requirement Trace**: Req 2.1, 2.3, 2.5, 7.4, 8.1, 9.3, 13.1, 13.2
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Tasks 8.1, 8.2, 8.3, 8.4, 8.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "pipeline"`
    - **Estimated Complexity**: High

- [x] 9. Verify Layer 3
  - Ensure all tests pass: `ruff check src/backtest/evaluation.py` & `pytest tests/unit/backtest/test_evaluation.py -v` and verify 100% pass rate.

- [x] 10. Checkpoint — Full evaluation pipeline complete
  - Ensure all tests pass, ask the user if questions arise.
  - `ruff check src/backtest/` & `pytest tests/unit/backtest/test_evaluation.py -v`

- [x] 11. Layer 4 — Integration and CLI wiring
  - [x] 11.1 Add `evaluate` subcommand to `research.py`
    - Add `evaluate` subparser with `--strategy <name>` argument for single strategy evaluation
    - Add `--all-screened` flag for batch evaluation of all screened strategies
    - Validate `--strategy` argument against `^[a-z][a-z0-9_]{0,63}$` regex — reject with exit code 1 and descriptive error before any DB/filesystem operation
    - `--strategy` and `--all-screened` are mutually exclusive
    - Load `SystemConfig`, construct `EvaluationPipeline`
    - Route to `evaluate_strategy()` or `evaluate_all_screened()` based on arguments
    - Print summary table to stdout: strategy name, pass/discard, triggering evaluator (if discarded)
    - Handle `ConfigurationError` and `EvaluationError`: exit code 1 with error message
    - **Requirement Trace**: Req 10.1, 10.2, 10.4, 10.5
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 8.5 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Medium

  - [x] 11.2 Wire auto-evaluate after sweep in `research.py`
    - After `_run_sweep_command()` returns successfully, call `EvaluationPipeline.evaluate_sweep()` on the `SweepOutput`
    - Construct `EvaluationPipeline` using same config and paths
    - Log auto-evaluation start at INFO with `domain="[SYSTEM.DATA]"`
    - Handle evaluation failures gracefully: log ERROR, do not abort CLI (sweep already completed successfully)
    - **Design note**: This auto-evaluate hook is intentionally minimal (evaluate-only, no Zipline step). Feature 3.8 (Research Pipeline Orchestrator) will provide the full sweep→zipline→evaluate chain via `ResearchPipeline.run_full()`. This hook remains as the lightweight fast-feedback path for operators who don't need portfolio-level validation on every sweep.
    - **Requirement Trace**: Req 10.3
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Medium

  - [x] 11.3 Update `src/backtest/__init__.py` with new public exports
    - Add to `__all__`: `AbstractStrategyEvaluator`, `BatchEvaluationResult`, `DiscardEngine`, `EvaluationPipeline`, `EvaluationResult`, `EvaluatorOutcome`, `EVALUATOR_REGISTRY`, `MaxDrawdownEvaluator`, `SharpeRatioEvaluator`, `ZeroSharpeEvaluator`
    - Keep `__all__` alphabetically sorted
    - Import from `src/backtest/evaluation`
    - **Requirement Trace**: Req 14.1
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Task 8.5 must be complete
    - **Testing Criteria**: `python -c "from src.backtest import __all__; assert __all__ == sorted(__all__)"`
    - **Estimated Complexity**: Low

  - [x]* 11.4 Write property test for strategy name validation
    - **Property 10: Strategy Name Validation** — for any string, the CLI validator accepts iff it matches `^[a-z][a-z0-9_]{0,63}$`
    - **Validates: Requirements 10.5**
    - Use Hypothesis `text()` strategy for random strings
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "property_10"`
    - **Estimated Complexity**: Medium

  - [x]* 11.5 Write property test for OOS bar count ceiling
    - **Property 12: OOS Bar Count Ceiling** — for any stored oos_bar_count and ParquetStore dataset with more bars, reconstructed OOS slice contains at most oos_bar_count bars
    - **Validates: Requirements 8.4**
    - Use Hypothesis to generate varying bar counts and oos_bar_count values
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Task 8.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "property_12"`
    - **Estimated Complexity**: Medium

  - [x]* 11.6 Write unit tests for CLI integration
    - Test `evaluate --strategy valid_name` argument parsing
    - Test `evaluate --strategy INVALID` rejected with exit code 1
    - Test `evaluate --all-screened` flag parsing
    - Test mutual exclusivity of `--strategy` and `--all-screened`
    - Test summary table output format
    - Test auto-evaluate hook called after successful sweep
    - **Requirement Trace**: Req 10.1, 10.2, 10.3, 10.4, 10.5
    - **Files Modified**: `tests/unit/backtest/test_evaluation_cli.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation_cli.py -v`
    - **Estimated Complexity**: Medium

- [x] 12. Verify Layer 4
  - Ensure all tests pass: `ruff check src/backtest/evaluation.py src/backtest/__init__.py research.py` & `pytest tests/unit/backtest/test_evaluation.py tests/unit/backtest/test_evaluation_cli.py -v` and verify 100% pass rate.

- [x] 13. Final checkpoint — Full lint and test suite
  - Ensure all tests pass: `ruff check src/backtest/ src/core/errors.py src/core/config.py research.py` & `pytest tests/unit/backtest/test_evaluation.py tests/unit/backtest/test_evaluation_cli.py -v`
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate the 12 universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All logging uses `logging.getLogger(__name__)` with `domain="[SYSTEM.DATA]"` extra field
- `shutil.move()` used for file operations (cross-filesystem safe)
- SQLite operations use WAL mode and explicit transactions via `with conn:` context manager
- `EVALUATOR_REGISTRY` is a plain dict literal with 3 entries — no plugin discovery
- The `AbstractStrategyEvaluator` ABC has exactly 2 abstract methods: `metric_name` (property) + `evaluate`
- `src/backtest/evaluation.py` co-locates ABC, evaluators, pipeline, discard engine, and result models in a single module
- NaN classification uses `oos_metrics["num_trades"]` to distinguish: zero trades, insufficient data, or degenerate edge case
- Auto-evaluate after sweep is a non-blocking post-hook — sweep success is not conditional on evaluation success

## Task Dependency Graph

```json
{
  "waves": [
    { "id": -1, "tasks": ["0.1"] },
    { "id": -0.5, "tasks": ["0.2", "0.3"] },
    { "id": -0.25, "tasks": ["0.4", "0.5"] },
    { "id": 0, "tasks": ["1.1", "1.2", "1.3", "1.4"] },
    { "id": 1, "tasks": ["3.1"] },
    { "id": 2, "tasks": ["3.2", "3.3", "3.4", "3.5"] },
    { "id": 3, "tasks": ["3.6", "3.7", "3.8"] },
    { "id": 4, "tasks": ["5.1", "5.2"] },
    { "id": 5, "tasks": ["5.3", "5.4", "5.5"] },
    { "id": 6, "tasks": ["8.1"] },
    { "id": 7, "tasks": ["8.2"] },
    { "id": 8, "tasks": ["8.3"] },
    { "id": 9, "tasks": ["8.4", "8.5"] },
    { "id": 10, "tasks": ["8.6", "8.7"] },
    { "id": 11, "tasks": ["11.1", "11.3"] },
    { "id": 12, "tasks": ["11.2", "11.4", "11.5", "11.6"] }
  ]
}
```

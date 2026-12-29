# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `spec_generation_framework.md` | PRIMARY | §2 Integration Matrix, §3 Three-file artifacts, §6 Anti-overengineering, §7 Backtesting pipeline data flow, §9 Build Order (3.3b between 3.3 and 3.4), §9a Forward-compatibility check |
| `spec_phase_issues.md` | PRIMARY | #16 (Strategy Registry convergence — metrics_json is the primary format target), #27 (correlation feature reads metrics_json with dual-format logic that this migration eliminates) |
| `architecture` (workspace rule) | PRIMARY | `src/backtest/` module responsibilities §3, cross-contamination prevention §4, test directory structure §10 |
| `contracts` (workspace rule) | PRIMARY | Pydantic validation boundaries §5, OOP principles §1 (composition, DI) |
| `tech_constraints` (workspace rule) | SECONDARY | float64 research path §1, test coverage §5 (100% critical path), Ruff §8 |
| `product_requirements` (workspace rule) | SECONDARY | Strategy Registry DB (SV-01–SV-05), backtest pipeline flow §5 |
| `data_pipeline` (workspace rule) | NOT APPLICABLE | No changes to data ingestion, Parquet storage, or live feed management |
| `execution_live` (workspace rule) | NOT APPLICABLE | Research path only — no live orders, no Decimal, no asyncio |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution |
|---|---|---|---|
| **#16** | Position Sizing Evaluation — Strategy Registry Convergence | **DIRECTLY RELEVANT** | This migration writes structured IS/OOS metrics to the `metrics_json` column that #16 identified as the primary format target. The `oos_split_ratio`, `oos_bar_count`, and `is_bar_count` columns already exist in the `strategies` table (added by Feature 3.3). The structured format separates IS and OOS metric dicts, enabling correct IS-vs-OOS comparison for all downstream evaluators. |
| **#27** | Correlation & Portfolio Fit Analysis | **DIRECTLY RELEVANT** | Feature 3.9 (Correlation, not yet built) specifies a `_extract_oos_sharpe()` method with dual-format logic: `metrics_data.get("oos_metrics", metrics_data)`. After this migration, the structured format is the only format, so Feature 3.9 can read `metrics_data["oos_metrics"]["sharpe"]` directly without any fallback logic. This migration MUST complete before Feature 3.9 implementation. |
| #10 | Zipline-Reloaded Python 3.12+ Compatibility | Not applicable | Already resolved by Feature 3.3. |
| #19 | Backtest Report Visualization | Not applicable | Reporting reads `PerformanceProfile` models, not raw `metrics_json`. |
| #24 | Research Pipeline Orchestrator | Tangential | Pipeline's `_evaluate_candidate()` currently copies zipline_metrics as `is_metrics = oos_metrics`. After this migration, the pipeline will receive properly split IS/OOS metrics from the Zipline persist path when reading back from the registry. The in-memory evaluation path (pipeline evaluating candidates before persist) requires separate handling — see Requirement 4. |

---

## Introduction

Feature 3.3b migrates the `metrics_json` column in the `strategies` table of `strategy_registry.sqlite` from a flat format (single merged metrics dict) to a structured format with explicit `is_metrics` and `oos_metrics` separation. This is a correctness fix, not a feature addition.

### The Correctness Problem

The current flat format stores metrics computed from the **full equity curve** (IS + OOS combined). This means:

1. **Overfitting detection is disabled**: The `SharpeRatioEvaluator`'s degradation check `(IS_Sharpe - OOS_Sharpe) / IS_Sharpe > 0.35` compares identical values (because `is_metrics` is a copy of `oos_metrics` in flat mode), so degradation is always 0.0, and the evaluator always passes.
2. **OOS metrics are inflated**: All consumers that read "OOS metrics" (evaluation, stress testing, correlation analysis, drift monitoring) receive full-period metrics that include in-sample performance, making strategies appear more robust than their out-of-sample performance justifies.

### Scope

- **Writer** (1 module): `ZiplinePortfolioEngine._persist_to_registry()` — split equity curve at IS/OOS boundary, compute metrics separately, write structured format.
- **Readers** (3 modules): `evaluation.py`, `stress_test.py`, `pipeline.py` — remove flat-format fallback logic, expect structured format only.
- **Merger** (1 function): `evaluation.py::update_strategy_registry()` — preserve structured format when adding the `"evaluation"` key.
- **Tests** (~8 test files): Migrate all flat-format `metrics_json` fixtures to structured format.

No new database tables. No new dependencies. No schema changes to the `strategies` table — only the JSON content format of the existing `metrics_json` column changes.

---

## Glossary

- **Metrics_JSON**: The `metrics_json` TEXT column in the `strategies` table of `strategy_registry.sqlite`. Stores a JSON blob of computed performance metrics.
- **Flat_Format**: The current (incorrect) `metrics_json` layout where all metric keys are at the top level alongside metadata: `{"sharpe": 1.5, "max_drawdown": -0.05, "data_start_date": "...", "data_end_date": "..."}`.
- **Structured_Format**: The target `metrics_json` layout with explicit IS/OOS separation: `{"is_metrics": {...}, "oos_metrics": {...}, "data_start_date": "...", "data_end_date": "...", "bar_size": "5 mins"}`.
- **IS_Metrics**: Performance metrics computed from the in-sample portion of the equity curve (bars `[0:is_bar_count]`).
- **OOS_Metrics**: Performance metrics computed from the out-of-sample portion of the equity curve (bars `[is_bar_count:]`).
- **IS_Bar_Count**: The number of bars in the in-sample portion, computed as `floor(total_bar_count * (1.0 - oos_split_ratio))`. Already stored in the `is_bar_count` column of the `strategies` table.
- **OOS_Bar_Count**: The number of bars in the out-of-sample portion (`total_bar_count - is_bar_count`). Already stored in the `oos_bar_count` column.
- **MetricsCalculator**: The existing `src/backtest/metrics.py::MetricsCalculator` class that computes all performance metrics from an equity curve. Its `compute_all()` method is the canonical computation function.
- **ZiplinePortfolioEngine**: The existing `src/backtest/zipline_portfolio_engine.py` class that runs Zipline simulations and persists results to the strategy registry.
- **Update_Strategy_Registry**: The existing function `src/backtest/evaluation.py::update_strategy_registry()` that merges evaluation results into a strategy's `metrics_json` blob.

---

## Requirements

### Requirement 1: Structured Metrics Writer

**User Story:** As a researcher, I want the Zipline portfolio engine to compute and persist IS and OOS metrics separately, so that downstream evaluators can perform valid IS-vs-OOS comparison.

#### Acceptance Criteria

1. WHEN `ZiplinePortfolioEngine._persist_to_registry()` persists metrics for a strategy, THE Writer SHALL split the strategy's equity curve into an IS slice `[0:is_bar_count]` and an OOS slice `[is_bar_count:]`, where `is_bar_count` is computed as `floor(total_bar_count * (1.0 - oos_split_ratio))`.
2. THE Writer SHALL compute metrics separately for the IS slice and the OOS slice by calling `MetricsCalculator.compute_all()` once per slice, passing the same `bar_duration_minutes`, the corresponding `close` array slice `[0:is_bar_count]` for IS and `[is_bar_count:]` for OOS (or `None` if unavailable), and the corresponding trade arrays to each call.
3. THE Writer SHALL assign each completed trade to the IS or OOS period based on its `exit_bar` index in the `trade_records` structured array: trades with `exit_bar < is_bar_count` belong to IS, trades with `exit_bar >= is_bar_count` belong to OOS. The Writer SHALL split both the `trade_records` array and the parallel `trade_pnls` array using this same `exit_bar`-based partitioning, so that `trade_pnls[i]` stays paired with `trade_records[i]` after the split.
4. THE Writer SHALL serialize the result as a structured JSON blob with exactly five top-level keys at initial persist time: `"is_metrics"` (dict of IS metric name to value), `"oos_metrics"` (dict of OOS metric name to value), `"data_start_date"` (ISO 8601 string or null), `"data_end_date"` (ISO 8601 string or null), and `"bar_size"` (string matching the strategy's `timeframe` property). No additional top-level keys SHALL be present at initial persist. Subsequent updates (e.g., `update_strategy_registry()` adding an `"evaluation"` key per Requirement 3) may add sibling keys alongside the original five.
5. THE Writer SHALL sanitize NaN and Inf values to `null` in both the `is_metrics` and `oos_metrics` dicts, using the same sanitization logic as the existing `_serialize_metrics_with_dates()` method.
6. THE Writer SHALL continue to store the full-period metrics in the `per_strategy_metrics` dict returned by `ZiplinePortfolioEngine.run()` (in the `PortfolioSimResult`), since downstream consumers of the in-memory result (e.g., reporting, pipeline candidate scoring) use full-period metrics for ranking.
7. IF the equity curve for a strategy has fewer than 2 bars in either the IS or OOS slice after splitting, THEN THE Writer SHALL log a WARNING with `[SYSTEM.DATA]` domain tag, persist an empty dict (`{}`) for the insufficient slice, and compute metrics normally for the other slice if it has 2 or more bars.
8. THE Writer SHALL include the `"bar_size"` key in the top-level structured JSON, set to the value of `strategy.timeframe`, so that downstream readers (stress test `_load_strategy_params()`) can retrieve bar size from the structured metadata without a fallback.

---

### Requirement 2: Evaluation Reader Migration

**User Story:** As a researcher, I want the evaluation pipeline to read IS and OOS metrics from the structured format directly, so that the overfitting detection evaluators receive correct separate-period metrics.

#### Acceptance Criteria

1. WHEN `EvaluationPipeline.evaluate_strategy()` reads `metrics_json` from the `strategies` table, THE Reader SHALL parse the JSON and extract `is_metrics` from the `"is_metrics"` key and `oos_metrics` from the `"oos_metrics"` key directly.
2. THE Reader SHALL NOT contain any flat-format fallback logic. The code path that iterates over top-level numeric keys and copies them as both IS and OOS metrics SHALL be removed entirely.
3. IF the `metrics_json` column value is `None`, an empty string, or not valid JSON, THEN THE Reader SHALL raise an `EvaluationError` with the `strategy_name` field set and a message indicating the metrics blob is absent or corrupt, before attempting key extraction.
4. IF the parsed `metrics_json` does not contain both `"is_metrics"` and `"oos_metrics"` keys, THEN THE Reader SHALL raise an `EvaluationError` with the `strategy_name` field set and a message indicating the metrics format is invalid and that the strategy must be re-run through the Zipline portfolio engine.
5. THE Reader SHALL validate that both `is_metrics` and `oos_metrics` contain the required keys (`"sharpe"` and `"max_drawdown"`) before running the evaluator chain. IF either dict is missing one or more required keys, THEN THE Reader SHALL raise an `EvaluationError` with `strategy_name`, `missing_metrics` (sorted list of absent key names from the failing dict), `available_metrics` (present keys and their values from the failing dict), and `metrics_timestamp` fields populated.

---

### Requirement 3: Evaluation Merger Preservation

**User Story:** As a researcher, I want the `update_strategy_registry()` function to preserve the structured IS/OOS format when merging evaluation results, so that subsequent readers still find the correct structured metrics.

#### Acceptance Criteria

1. WHEN `update_strategy_registry()` reads existing `metrics_json` containing any combination of the keys `"is_metrics"`, `"oos_metrics"`, `"data_start_date"`, `"data_end_date"`, and `"bar_size"`, THE Merger SHALL preserve every pre-existing key and its value byte-for-byte (after JSON round-trip) in the serialized output, with zero additions, deletions, or mutations to those entries.
2. WHEN `update_strategy_registry()` writes the updated JSON blob back to the `metrics_json` column, THE Merger SHALL place the `"evaluation"` key at the top level of the JSON object, as a sibling of `"is_metrics"` and `"oos_metrics"`, not nested inside either metrics dict.
3. WHEN `update_strategy_registry()` completes successfully, THE Merger SHALL produce a `metrics_json` blob that is valid JSON and contains exactly the union of all original top-level keys plus the single added `"evaluation"` key, with no other keys introduced or removed.
4. IF the existing `metrics_json` column is NULL or contains an empty JSON object `{}`, THEN THE Merger SHALL still write a valid JSON blob containing at minimum the `"evaluation"` key with the evaluation result data, and return `True`.

---

### Requirement 4: Pipeline Reader Migration

**User Story:** As a researcher, I want the pipeline's in-memory evaluation path to use properly separated IS/OOS metrics when evaluating candidates, so that the pipeline's evaluation gate reflects genuine out-of-sample performance.

#### Acceptance Criteria

1. WHEN `ResearchPipeline._run_full_pipeline()` evaluates a candidate after the Zipline step, THE Pipeline SHALL obtain the per-candidate equity curve (1-D float64 `np.ndarray`) from `PortfolioSimResult.per_strategy_equity_curves` and compute separate IS and OOS metrics by splitting that equity curve and calling `MetricsCalculator.compute_all()` on each slice independently, rather than copying full-period metrics as both IS and OOS.
2. WHEN the per-candidate equity curve is available and contains 2 or more bars, THE Pipeline SHALL split it at the IS/OOS boundary using `is_bar_count = floor(total_bar_count * (1.0 - oos_split_ratio))` where `oos_split_ratio` is read from `self._config.backtest.oos_split_ratio`, compute IS metrics via `MetricsCalculator.compute_all()` on `equity_curve[:is_bar_count]`, and compute OOS metrics via `MetricsCalculator.compute_all()` on `equity_curve[is_bar_count:]`.
3. THE Pipeline SHALL remove the `oos_metrics = dict(is_metrics)` line that copies full-period metrics as both IS and OOS.
4. IF the per-candidate equity curve has fewer than 2 bars in either the IS slice or the OOS slice after splitting, THEN THE Pipeline SHALL pass an empty dict for the insufficient slice's metrics to `_evaluate_candidate()`, log a WARNING with the strategy name, symbol, total bar count, and slice bar count, and allow the evaluation to proceed (evaluators receiving an empty dict treat missing metrics as a discard signal).
5. WHEN `_run_zipline_for_candidate()` is called, THE Pipeline SHALL return or retain access to the per-candidate equity curve from `PortfolioSimResult.per_strategy_equity_curves` in addition to the per-strategy metrics dict, so the calling code in `_run_full_pipeline()` can perform the IS/OOS split.

---

### Requirement 5: Stress Test Reader Migration

**User Story:** As a researcher, I want the stress test runner to read OOS metrics and bar size from the structured format directly, so that baseline comparisons use genuine out-of-sample performance data.

#### Acceptance Criteria

1. WHEN `StressTestRunner._get_original_oos_metrics()` parses `metrics_json` from the `strategies` table and the parsed JSON is a dict containing an `"oos_metrics"` key, THE Reader SHALL return only the numeric and None-valued entries from the `"oos_metrics"` sub-dict (values where `isinstance(v, int | float)` or `v is None`), without falling back to any other key or the top-level dict.
2. THE Reader SHALL NOT contain the flat-format fallback expression `metrics_data.get("oos_metrics", metrics_data)`. When `"oos_metrics"` is absent, the Reader SHALL NOT treat the top-level `metrics_json` dict as a substitute source of OOS metrics.
3. IF the parsed `metrics_json` is a valid JSON dict but does not contain an `"oos_metrics"` key, THEN THE Reader SHALL return an empty dict and log a WARNING with `[SYSTEM.DATA]` domain tag that includes the strategy name.
4. IF `metrics_json` is NULL, empty, or fails JSON parsing (`json.JSONDecodeError` or `TypeError`), THEN THE Reader SHALL return an empty dict without raising an exception and without logging a WARNING (consistent with the existing "no data available" path).
5. WHEN `StressTestRunner._load_strategy_params()` parses `metrics_json` from the `strategies` table, THE Reader SHALL extract the `"bar_size"` value from the top-level JSON dict (not from within `"oos_metrics"` or any other nested sub-dict).
6. IF the `"bar_size"` key is absent from the top-level parsed `metrics_json`, or if `metrics_json` is NULL, empty, or fails JSON parsing, THEN THE Reader SHALL use `"5 mins"` as the default bar size and log a WARNING with `[SYSTEM.DATA]` domain tag that includes the strategy name and the default value being applied.

---

### Requirement 6: Test Fixture Migration

**User Story:** As a developer, I want all test fixtures that construct `metrics_json` values to use the structured format, so that tests validate the actual production format.

#### Acceptance Criteria

1. THE test migration SHALL convert every flat-format `metrics_json` fixture that contains metric values (such as `{"sharpe": 1.5, "max_drawdown": -0.05}`) in the following test files to structured format with `"is_metrics"` and `"oos_metrics"` wrapper keys: `tests/unit/backtest/test_evaluation.py`, `tests/unit/backtest/test_evaluation_cli.py`, `tests/unit/backtest/test_stress_test.py`, `tests/unit/backtest/test_stress_test_cli.py`, `tests/unit/backtest/test_pipeline.py`, `tests/unit/backtest/test_zipline_portfolio_engine.py`, `tests/integration/backtest_pipeline/test_pipeline_e2e.py`, `tests/integration/backtest_pipeline/test_pipeline_real_data.py`, `tests/integration/backtest_pipeline/test_pipeline_zipline.py`.
2. Each converted fixture SHALL include `"is_metrics"` and `"oos_metrics"` dicts each containing at minimum the `"sharpe"` and `"max_drawdown"` keys, plus `"data_start_date"`, `"data_end_date"`, and `"bar_size"` at the top level, matching the schema: `{"is_metrics": {"sharpe": <float>, "max_drawdown": <float>, ...}, "oos_metrics": {"sharpe": <float>, "max_drawdown": <float>, ...}, "bar_size": "<value>", "data_start_date": "<ISO 8601 string or null>", "data_end_date": "<ISO 8601 string or null>"}`.
3. WHERE a test fixture previously used flat `{"bar_size": "5 mins"}` as the sole content of `metrics_json` (stress test fixtures), THE fixture SHALL be converted to `{"is_metrics": {}, "oos_metrics": {}, "bar_size": "5 mins", "data_start_date": null, "data_end_date": null}`.
4. WHERE a test specifically exercises error handling for malformed or missing `metrics_json` (including `None` value, empty string, empty dict `{}`, or absent `"sharpe"` / `"max_drawdown"` keys within `"oos_metrics"`), THE fixture SHALL remain unconverted to continue testing the error path.
5. THE test migration SHALL verify that all existing tests in the 9 target files pass after the fixture conversion by running the full test suite for those files with zero failures and zero errors.
6. THE test for `update_strategy_registry()` SHALL assert that after the merge operation the resulting `metrics_json` blob preserves the structured keys `"is_metrics"` and `"oos_metrics"` from the original fixture unchanged alongside the newly added `"evaluation"` key, verified by deserializing the stored JSON and checking that all three top-level keys are present with their expected values.
7. WHERE a test fixture in `test_zipline_portfolio_engine.py` uses `metrics_json` solely to verify database schema behavior (column constraints, defaults, idempotent table creation) rather than to test metrics processing logic, THE fixture SHALL remain as-is because the metrics content is not exercised by the test assertion.
8. WHEN a helper function (such as `_init_pipeline_registry` or `_create_registry_db`) provides a default `metrics_json` value for fixture construction, THE default value SHALL use the structured format so that all tests relying on the default also validate the production schema.

---

### Requirement 7: Pipeline Zipline Metrics Return Enhancement

**User Story:** As a developer, I want `_run_zipline_for_candidate()` to return both full-period metrics (for ranking) and IS/OOS split metrics (for evaluation), so that the pipeline can use each for its appropriate purpose.

#### Acceptance Criteria

1. THE `_run_zipline_for_candidate()` method SHALL return a tuple of `(dict[str, float], PortfolioSimResult, str)` where the first element contains the full-period `per_strategy_metrics` for the candidate (used by ranking and scoring logic), the second element is the complete `PortfolioSimResult` from `ZiplinePortfolioEngine.run()` (providing access to the equity curve for IS/OOS splitting), and the third element is the `instance_name` string (the strategy instance's `.name` property, which may differ from the class-level `strategy_name`) needed to look up the per-strategy equity curve from `PortfolioSimResult.per_strategy_equity_curves`.
2. WHEN the Pipeline evaluates a candidate after the Zipline step, THE Pipeline SHALL split the candidate's equity curve from `PortfolioSimResult.per_strategy_equity_curves[instance_name]` into an IS slice `[0:is_bar_count]` and an OOS slice `[is_bar_count:]`, where `is_bar_count` is computed as `floor(total_bar_count * (1.0 - oos_split_ratio))` using the `oos_split_ratio` from `SystemConfig.backtest.oos_split_ratio`, and compute metrics separately via `MetricsCalculator.compute_all()` for each slice.
3. THE Pipeline SHALL pass `None` for both `trade_pnls` and `trade_records` when computing IS/OOS metrics from the in-memory equity curve, since `PortfolioSimResult` does not currently propagate trade data (the `trade_records` and `trade_pnls` fields exist only on the internal `ZiplineSimOutput`, and the Zipline adapter currently produces empty arrays for both). Equity-curve-based metrics (Sharpe, Sortino, max drawdown, Calmar) will be correctly split. Trade-dependent metrics (win rate, profit factor) will be `NaN` in both IS and OOS for the pipeline's in-memory evaluation path. WHEN trade tracking is added to `PortfolioSimResult` in the future, the split logic SHALL be updated to incorporate trade arrays.
4. IF the per-candidate equity curve has fewer than 2 bars in either the IS or the OOS slice after splitting, THEN THE Pipeline SHALL pass an empty dict for the insufficient slice's metrics to `_evaluate_candidate()`.

---

## Non-Functional Requirements

### NFR-1: Numeric Precision

1. THE migration SHALL use `numpy.float64` arrays for all equity curve slicing and metric computation (research path per tech_constraints §1). No `decimal.Decimal`.

### NFR-2: No Backward Compatibility

1. THE migration SHALL NOT include any flat-format fallback or compatibility shim in production code. All flat-format handling code SHALL be removed.
2. THE migration assumes no existing strategies exist in the database. No data migration script is required.

### NFR-3: No Schema Changes

1. THE migration SHALL NOT add, remove, or rename any columns in the `strategies` table. Only the JSON content format of the existing `metrics_json` column changes.
2. THE migration SHALL NOT create any new database tables.

### NFR-4: Logging

1. THE Writer SHALL use `logging.getLogger(__name__)` for all log output with `extra={"domain": "[SYSTEM.DATA]"}`.
2. THE Writer SHALL log at INFO when persisting structured metrics, including the strategy name and the count of IS and OOS bars.

### NFR-5: Module Isolation

1. THE migration SHALL NOT introduce any new cross-module imports. All changes are within the `src/backtest/` module boundary.
2. THE migration SHALL NOT import from `src/live/`, `src/dashboard/`, or `src/notifications/`.

### NFR-6: Test Coverage

1. Every production code change SHALL have at least one corresponding test case verifying the new behavior.
2. THE test for the writer SHALL verify that IS metrics and OOS metrics differ when computed from different equity curve segments, confirming that the split is actually happening (not a copy).

---

## Edge Cases & Failure Modes

### EC-1: Equity Curve Too Short for OOS Slice

- **Trigger**: `oos_bar_count < 2` after splitting (e.g., total bars = 3, oos_split_ratio = 0.3 → is_bar_count = 2, oos_bar_count = 1).
- **Behavior**: Writer persists `oos_metrics: {}`. Reader receives empty OOS dict. Evaluator chain receives empty OOS metrics → required keys (`sharpe`, `max_drawdown`) missing → `EvaluationError` raised → strategy cannot be evaluated.

### EC-2: Equity Curve Too Short for IS Slice

- **Trigger**: `is_bar_count < 2` after splitting (e.g., total bars = 2, oos_split_ratio = 0.9 → is_bar_count = 0, oos_bar_count = 2).
- **Behavior**: Writer persists `is_metrics: {}`. Evaluator chain receives empty IS metrics → degradation check cannot compute ratio → evaluator skips the degradation comparison (existing evaluator behavior when IS Sharpe is missing/zero), but `zero_sharpe` evaluator still checks OOS Sharpe.

### EC-3: Zero-Length Equity Curve

- **Trigger**: Zipline simulation produces zero bars for a strategy (no data in range).
- **Behavior**: Writer skips DB write entirely (existing `total_bar_count <= 0` guard). No change needed.

### EC-4: Trade Records / Trade PnLs Are Empty Arrays

- **Trigger**: The Zipline adapter currently produces empty `trade_records` and `trade_pnls` arrays (trade tracking not yet implemented).
- **Behavior**: Writer passes `None` for both `trade_pnls` and `trade_records` to `MetricsCalculator.compute_all()` for both IS and OOS slices (matching existing behavior). No trade-level metrics are computed. When trade tracking is implemented in the future, the IS/OOS split of trade arrays will automatically work.

### EC-5: Evaluation Merger Encounters Pre-Migration Flat Format

- **Trigger**: Impossible per NFR-2 (no existing strategies in database). Listed for completeness.
- **Behavior**: If somehow encountered, `update_strategy_registry()` would add `"evaluation"` to the flat dict. The next reader would fail with `EvaluationError` (missing `"is_metrics"` key), forcing a re-run through the Zipline engine. This is the correct failure mode.

### EC-6: Pipeline Candidate with No Equity Curve Access

- **Trigger**: `_run_zipline_for_candidate()` runs with `persist=False`, so the equity curve is only available in-memory via `PortfolioSimResult`, not from the registry DB.
- **Behavior**: The pipeline's IS/OOS split logic operates on the in-memory equity curve from the `PortfolioSimResult.per_strategy_equity_curves` dict. It does not read from the registry DB for the in-memory evaluation path.

### EC-7: `bar_size` Key Missing After Migration

- **Trigger**: A strategy was persisted by a pre-migration code path that didn't write `bar_size`.
- **Behavior**: Impossible per NFR-2 (no existing strategies). Stress test's `_load_strategy_params()` still retains a `"5 mins"` default fallback as defensive coding, with a WARNING log.

### EC-8: Pipeline Runs Evaluation Before Registry Persist

- **Trigger**: The pipeline evaluates candidates in-memory (`persist=False` on the Zipline call) before they are written to the registry. The in-memory path must compute IS/OOS split independently.
- **Behavior**: The pipeline computes IS/OOS metrics from the in-memory equity curve using the same split formula. This is independent of the registry persist format.

---

## Acceptance Criteria Summary

| ID | Criterion | Verification Method |
|---|---|---|
| AC-1.1 | Equity curve split at IS/OOS boundary | Unit test: verify IS slice length == is_bar_count and OOS slice length == oos_bar_count |
| AC-1.2 | Separate metrics computed for IS and OOS | Unit test: verify IS sharpe ≠ OOS sharpe for a synthetic curve with distinct halves |
| AC-1.4 | Structured JSON format with all required keys | Unit test: parse persisted metrics_json, assert `is_metrics`, `oos_metrics`, `data_start_date`, `data_end_date`, `bar_size` all present |
| AC-1.8 | `bar_size` key present in structured output | Unit test: assert `metrics_json["bar_size"]` matches strategy timeframe |
| AC-2.1 | Evaluation reads structured format directly | Unit test: provide structured metrics_json, assert evaluator receives separate IS/OOS |
| AC-2.2 | No flat fallback in evaluation reader | Code review: grep for flat-format iteration over numeric keys, confirm removed |
| AC-2.3 | Missing structured keys raises EvaluationError | Unit test: provide flat-format metrics_json, assert EvaluationError raised |
| AC-3.1 | Merger preserves structured format | Unit test: call update_strategy_registry(), read back metrics_json, assert `is_metrics` and `oos_metrics` survive alongside `evaluation` |
| AC-4.1 | Pipeline computes separate IS/OOS for candidates | Unit test: verify pipeline evaluation receives different IS and OOS metrics |
| AC-4.3 | `oos_metrics = dict(is_metrics)` line removed | Code review: confirm the copy hack is gone |
| AC-5.1 | Stress test reads `oos_metrics` directly | Unit test: provide structured metrics_json, assert correct OOS metrics returned |
| AC-5.2 | No flat fallback in stress test reader | Code review: confirm `metrics_data.get("oos_metrics", metrics_data)` pattern removed |
| AC-5.4 | Stress test reads `bar_size` from top level | Unit test: provide structured metrics_json with `bar_size`, assert correct value returned |
| AC-6.1 | All test fixtures use structured format | Grep: no remaining flat-format `metrics_json` in test files (except error-path tests) |
| AC-6.5 | All tests pass after migration | `pytest` full test suite passes with zero failures |
| NFR-6.2 | IS and OOS metrics actually differ | Unit test: synthetic equity curve with ascending IS and flat OOS produces different Sharpe values |

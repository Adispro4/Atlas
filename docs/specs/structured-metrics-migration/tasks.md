# Implementation Plan: Structured IS/OOS Metrics Migration (Feature 3.3b)

## Overview

Leaf-first migration of the `metrics_json` column in the `strategies` table from a flat format (single merged metrics dict) to a structured format with explicit `is_metrics` and `oos_metrics` separation. Layer 0 adds zero-dependency leaf helpers (`_partition_trades` module-level function and `_serialize_structured_metrics` static method) to `zipline_portfolio_engine.py`. Layer 1 modifies the writer (`_persist_to_registry`) to split the equity curve at the IS/OOS boundary, compute metrics per slice, and persist structured JSON. Layer 2 migrates all three readers (`evaluation.py`, `stress_test.py`, `pipeline.py`) to expect structured format only — removing all flat-format fallback logic. Layer 3 migrates test fixtures in all 9 target test files from flat to structured format. Layer 4 is the final verification gate. Property-based tests (Hypothesis) validate all 7 correctness properties from the design document — one property test per property.

## Tasks

- [x] 1. Layer 0 — Leaf helpers (zero caller changes)
  - [x] 1.1 Add `_partition_trades()` module-level helper to `src/backtest/zipline_portfolio_engine.py`
    - Implement `_partition_trades(trade_records: np.ndarray | None, trade_pnls: np.ndarray | None, is_bar_count: int) -> tuple[np.ndarray | None, np.ndarray | None, np.ndarray | None, np.ndarray | None]` as a module-scope static helper (not a class method) for readability
    - Trades with `exit_bar < is_bar_count` → IS partition; trades with `exit_bar >= is_bar_count` → OOS partition
    - `trade_pnls[i]` stays paired with `trade_records[i]` after the split (parallel array correspondence)
    - When either input is `None`, return `(None, None, None, None)`
    - When inputs are empty arrays (length 0), return `(empty, empty, empty, empty)` — not `None`
    - Use `TRADE_RECORD_DTYPE` from `src/backtest/_numpy_fallback.py` (field `exit_bar` is `np.int64`)
    - _Requirements: Req 1.3_
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: None (leaf helper, no caller changes)
    - **Testing Criteria**: `ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add `_serialize_structured_metrics()` static method to `ZiplinePortfolioEngine`
    - Implement `_serialize_structured_metrics(is_metrics: dict[str, float], oos_metrics: dict[str, float], data_start_date: str | None, data_end_date: str | None, bar_size: str) -> str`
    - Produces JSON with exactly 5 top-level keys: `"is_metrics"`, `"oos_metrics"`, `"data_start_date"`, `"data_end_date"`, `"bar_size"`
    - Sanitize NaN and Inf values to `None`/`null` in both metric dicts using the same logic as existing `_serialize_metrics_with_dates()`
    - Retain `_serialize_metrics_with_dates` as-is (it may have other callers or be useful elsewhere — removal is a cleanup task outside this spec's scope)
    - _Requirements: Req 1.4, 1.5, 1.8_
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: None (leaf helper, no caller changes)
    - **Testing Criteria**: `ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure ruff passes: `ruff check src/backtest/zipline_portfolio_engine.py` (zero violations).

- [x] 3. Layer 1 — Writer modification and writer tests
  - [x] 3.1 Modify `_persist_to_registry()` to compute and persist structured IS/OOS metrics
    - For each strategy, extract `equity_curve`, `trade_pnls`, `trade_records`, `close` from `sim_output`
    - Compute `is_bar_count = floor(total_bar_count * (1.0 - oos_split_ratio))` (already computed, reuse existing local)
    - Split equity curve: `is_equity = equity_curve[:is_bar_count]`, `oos_equity = equity_curve[is_bar_count:]`
    - Split close prices: `is_close = close[:is_bar_count]`, `oos_close = close[is_bar_count:]` (or `None` if unavailable)
    - Call `_partition_trades(trade_records, trade_pnls, is_bar_count)` for trade array splitting
    - Call `MetricsCalculator.compute_all()` once per slice — pass `None` for slices with < 2 bars, log WARNING with `[SYSTEM.DATA]` domain tag
    - Replace `self._serialize_metrics_with_dates(metrics, ...)` call with `self._serialize_structured_metrics(is_metrics, oos_metrics, data_start_date, data_end_date, strategy.timeframe)`
    - Log at INFO when persisting structured metrics, including strategy name and count of IS/OOS bars
    - Method signature is unchanged — all existing callers of `_persist_to_registry()` continue to work
    - _Requirements: Req 1.1, 1.2, 1.3, 1.5, 1.6, 1.7, 1.8, NFR-4.1, NFR-4.2_
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: Tasks 1.1, 1.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: High

  - [x]* 3.2 Write property test for equity curve split arithmetic (Property 1)
    - **Property 1: Equity curve split arithmetic is exhaustive and correct**
    - For any equity curve of length N ≥ 2 and any valid `oos_split_ratio` in (0.0, 1.0): `is_bar_count == floor(N * (1.0 - oos_split_ratio))`, `len(is_slice) + len(oos_slice) == N`, slices are exact prefix and suffix of the original
    - Tag test exactly: `# Feature: structured-metrics-migration, Property 1: Equity curve split arithmetic is exhaustive and correct`
    - Generators: random `np.ndarray` (length 2–1000), random `oos_split_ratio` (0.05–0.95)
    - **Validates: Requirements 1.1, 4.2, 7.2**
    - _Requirements: Req 1.1, 4.2, 7.2_
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "property_1_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.3 Write property test for IS ≠ OOS metrics divergence (Property 2)
    - **Property 2: IS and OOS metrics diverge for non-identical segments**
    - For any equity curve where the IS segment has a measurably different return profile than the OOS segment (ascending IS, flat OOS), the Sharpe ratios computed via `MetricsCalculator.compute_all()` on each slice independently shall produce different values
    - Tag test exactly: `# Feature: structured-metrics-migration, Property 2: IS and OOS metrics diverge for non-identical segments`
    - Generators: synthetic equity curves with ascending IS + flat OOS segments
    - **Validates: Requirements 1.2, 4.1, NFR-6.2**
    - _Requirements: Req 1.2, 4.1, NFR-6.2_
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "property_2_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.4 Write property test for trade record partitioning (Property 3)
    - **Property 3: Trade record partitioning is exhaustive and boundary-correct**
    - For any structured trade records array and any non-negative integer boundary `is_bar_count`: every trade with `exit_bar < is_bar_count` in IS partition and NOT in OOS, every trade with `exit_bar >= is_bar_count` in OOS partition and NOT in IS, `len(is_trades) + len(oos_trades) == len(all_trades)`, `trade_pnls[i]` stays paired with `trade_records[i]`
    - Tag test exactly: `# Feature: structured-metrics-migration, Property 3: Trade record partitioning is exhaustive and boundary-correct`
    - Generators: random `TRADE_RECORD_DTYPE` arrays (0–50 trades, random exit_bar 0–500), random boundary
    - **Validates: Requirements 1.3**
    - _Requirements: Req 1.3_
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "property_3_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.5 Write property test for serialization round-trip (Property 4)
    - **Property 4: Structured JSON serialization round-trip preserves format and sanitizes non-finite values**
    - For any pair of IS and OOS metric dicts (finite floats, NaN, Inf, -Inf, None) and any valid date strings and bar size string: `_serialize_structured_metrics()` followed by `json.loads()` produces a dict with exactly 5 top-level keys, no NaN/Inf values in sub-dicts, all finite floats preserved, `bar_size` matches input
    - Tag test exactly: `# Feature: structured-metrics-migration, Property 4: Structured JSON serialization round-trip preserves format and sanitizes non-finite values`
    - Generators: random metric dicts with finite floats, NaN, Inf, None; random date strings; random bar sizes from `VALID_BAR_SIZES`
    - **Validates: Requirements 1.4, 1.5, 1.8**
    - _Requirements: Req 1.4, 1.5, 1.8_
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "property_4_"`
    - **Estimated Complexity**: Medium

  - [x] 3.6 Write unit tests for writer output
    - Writer produces structured JSON with all 5 required keys (`is_metrics`, `oos_metrics`, `data_start_date`, `data_end_date`, `bar_size`) — verify via DB read + `json.loads()` (Req 1.4)
    - Writer splits equity curve correctly for a known synthetic input — verify IS slice length == is_bar_count and OOS slice length == oos_bar_count (Req 1.1)
    - Writer handles < 2 bar OOS slice — persists `oos_metrics: {}`, logs WARNING (EC-1)
    - Writer handles < 2 bar IS slice — persists `is_metrics: {}`, computes OOS normally (EC-2)
    - Writer includes `bar_size` matching `strategy.timeframe` (Req 1.8)
    - Writer IS sharpe ≠ OOS sharpe for synthetic curve with distinct halves (NFR-6.2)
    - _Requirements: Req 1.1, 1.4, 1.7, 1.8, NFR-6.2_
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v -k "structured_metrics"`
    - **Estimated Complexity**: Medium

- [x] 4. Checkpoint — Writer complete
  - Ensure all tests pass, ask the user if questions arise.
  - `ruff check src/backtest/zipline_portfolio_engine.py` and `pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v`

- [x] 5. Layer 2 — Reader migrations
  - [x] 5.1 Modify `evaluate_strategy()` in `src/backtest/evaluation.py` — remove flat-format fallback
    - After `json.loads(metrics_json_str)`, validate result is a dict
    - If `metrics_json_str` is `None`, empty, or invalid JSON → raise `EvaluationError` with `strategy_name` and message indicating absent/corrupt blob
    - If parsed dict lacks both `"is_metrics"` and `"oos_metrics"` keys → raise `EvaluationError` indicating re-run needed
    - Extract `is_metrics = metrics_data["is_metrics"]`, `oos_metrics = metrics_data["oos_metrics"]` directly
    - Validate `{"sharpe", "max_drawdown"} ⊆ oos_metrics.keys()` (and same for IS where required by evaluator chain) — raise `EvaluationError` with `missing_metrics` and `available_metrics` fields on failure
    - **Remove entirely**: the `else` branch that iterates `metrics_data.items()` and builds `oos_metrics` from flat numeric keys, plus the `is_metrics = dict(oos_metrics)` copy line
    - _Requirements: Req 2.1, 2.2, 2.3, 2.4, 2.5, NFR-2.1_
    - **Files Modified**: `src/backtest/evaluation.py`
    - **Dependencies**: Task 3.1 must be complete (writer format finalized)
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: Medium

  - [x]* 5.2 Write property test for evaluation reader rejects invalid format (Property 6)
    - **Property 6: Evaluation reader rejects any metrics_json that lacks structured format**
    - For any `metrics_json` value that is `None`, empty string, invalid JSON, or valid JSON dict missing `"is_metrics"` / `"oos_metrics"` → `EvaluationError` raised before evaluator chain; for structured metrics missing `"sharpe"` or `"max_drawdown"` → `EvaluationError` with `missing_metrics` populated
    - Tag test exactly: `# Feature: structured-metrics-migration, Property 6: Evaluation reader rejects any metrics_json that lacks structured format`
    - Generators: random non-structured JSON values: None, "", flat dicts, dicts missing one or both keys, dicts with missing sharpe/max_drawdown
    - **Validates: Requirements 2.3, 2.4, 2.5**
    - _Requirements: Req 2.3, 2.4, 2.5_
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "property_6_"`
    - **Estimated Complexity**: Medium

  - [x]* 5.3 Write property test for evaluation merger preserves structured keys (Property 5)
    - **Property 5: Evaluation merger preserves structured keys alongside added evaluation key**
    - For any valid structured `metrics_json` blob containing `"is_metrics"`, `"oos_metrics"`, `"data_start_date"`, `"data_end_date"`, `"bar_size"` at top level, after `update_strategy_registry()` adds `"evaluation"` key: all original keys preserved with values unchanged, `"evaluation"` is a sibling, top-level key set is exactly `original_keys ∪ {"evaluation"}`
    - Tag test exactly: `# Feature: structured-metrics-migration, Property 5: Evaluation merger preserves structured keys alongside added evaluation key`
    - Generators: random structured metrics_json blobs with varying is_metrics/oos_metrics content
    - **Validates: Requirements 3.1, 3.2, 3.3**
    - _Requirements: Req 3.1, 3.2, 3.3_
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: None (tests existing `update_strategy_registry()` — no production code change needed for merger)
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "property_5_"`
    - **Estimated Complexity**: Medium

  - [x] 5.4 Write unit tests for evaluation reader and merger
    - Evaluation reader extracts IS/OOS from structured JSON correctly (Req 2.1)
    - Evaluation reader raises `EvaluationError` on `None`/empty/invalid JSON (Req 2.3)
    - Evaluation reader raises `EvaluationError` on missing `is_metrics`/`oos_metrics` (Req 2.4)
    - Evaluation reader raises `EvaluationError` on missing required keys in sub-dict (Req 2.5)
    - Merger preserves structured keys after evaluation merge — assert `is_metrics`, `oos_metrics`, `evaluation` all present with expected values (Req 3.1, 6.6)
    - Merger handles NULL/empty initial `metrics_json` — still writes valid blob with `"evaluation"` key (EC-5)
    - _Requirements: Req 2.1, 2.3, 2.4, 2.5, 3.1, 3.4, 6.6_
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v -k "structured_metrics"`
    - **Estimated Complexity**: Medium

  - [x] 5.5 Modify `_get_original_oos_metrics()` in `src/backtest/stress_test.py` — remove flat-format fallback
    - Remove `oos_metrics = metrics_data.get("oos_metrics", metrics_data)` — the fallback to `metrics_data` is the flat-format compatibility shim
    - Replace with: if `"oos_metrics"` key present → return filtered numeric/None values from `metrics_data["oos_metrics"]`
    - If `"oos_metrics"` key absent from a valid dict → return empty dict + log WARNING with `[SYSTEM.DATA]` domain tag including strategy name
    - If `metrics_json` is NULL/empty/invalid JSON → return empty dict without WARNING (existing "no data" path per Req 5.4)
    - _Requirements: Req 5.1, 5.2, 5.3, 5.4, NFR-2.1_
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: Task 3.1 must be complete (writer format finalized)
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Low

  - [x] 5.6 Add WARNING log to `_load_strategy_params()` when `bar_size` absent
    - The `bar_size` extraction already reads from top-level: `metrics_data.get("bar_size", original_bar_size)` — this works with structured format since `"bar_size"` is a top-level key
    - Add a WARNING log with `[SYSTEM.DATA]` domain tag when `"bar_size"` key is absent and the `"5 mins"` default is used, including strategy name and default value
    - _Requirements: Req 5.5, 5.6_
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: None (additive change)
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Low

  - [x]* 5.7 Write property test for OOS reader filters types (Property 7)
    - **Property 7: Stress test OOS reader returns only numeric/None values from oos_metrics sub-dict**
    - For any structured `metrics_json` blob where `"oos_metrics"` sub-dict contains a mixture of `int`, `float`, `None`, `str`, `list`, `dict` values: `_get_original_oos_metrics()` returns only entries where `isinstance(v, int | float)` or `v is None`
    - Tag test exactly: `# Feature: structured-metrics-migration, Property 7: Stress test OOS reader returns only numeric/None values from oos_metrics sub-dict`
    - Generators: random oos_metrics sub-dicts with mixed value types
    - **Validates: Requirements 5.1**
    - _Requirements: Req 5.1_
    - **Files Modified**: `tests/unit/backtest/test_stress_test.py`
    - **Dependencies**: Task 5.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_stress_test.py -v -k "property_7_"`
    - **Estimated Complexity**: Medium

  - [x] 5.8 Write unit tests for stress test reader
    - Stress reader returns OOS metrics from structured format (Req 5.1)
    - Stress reader returns empty dict when `"oos_metrics"` key absent from valid dict + WARNING logged (Req 5.3)
    - Stress reader returns empty dict for NULL/invalid JSON without WARNING (Req 5.4)
    - Stress reader extracts `bar_size` from top-level structured format (Req 5.5)
    - Stress reader logs WARNING on missing `bar_size` with default `"5 mins"` (Req 5.6)
    - _Requirements: Req 5.1, 5.3, 5.4, 5.5, 5.6_
    - **Files Modified**: `tests/unit/backtest/test_stress_test.py`
    - **Dependencies**: Tasks 5.5, 5.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_stress_test.py -v -k "structured_metrics"`
    - **Estimated Complexity**: Medium

  - [x] 5.9 Modify `_run_zipline_for_candidate()` return type and `_run_post_sweep()` evaluation step in `src/backtest/pipeline.py`
    - Change `_run_zipline_for_candidate()` to return `tuple[dict[str, float], PortfolioSimResult, str]` — first element is existing `per_strategy_metrics` dict, second is full `PortfolioSimResult` (provides equity curve access), third is `instance_name` (the strategy instance's `.name` property, needed to key into `PortfolioSimResult.per_strategy_equity_curves` since `instance_name` may differ from `strategy_name`)
    - In `_run_post_sweep()`: unpack the 3-tuple as `zipline_metrics, sim_result, instance_name = self._run_zipline_for_candidate(...)`, then extract equity curve from `sim_result.per_strategy_equity_curves.get(instance_name)`
    - Replace `oos_metrics = dict(is_metrics)` with: split equity curve at `is_bar_count = floor(len(equity_curve) * (1.0 - oos_split_ratio))`, compute `MetricsCalculator.compute_all()` on IS and OOS slices independently
    - Pass `None` for `trade_pnls` and `trade_records` in pipeline's IS/OOS computation (PortfolioSimResult lacks trade data)
    - Handle < 2 bar slices: pass `{}` for insufficient slice, log WARNING with strategy name, symbol, bar counts
    - Handle missing equity curve: pass `{}` for both IS and OOS, log WARNING
    - Update `_run_post_sweep()` caller site to unpack the tuple from `_run_zipline_for_candidate()`
    - _Requirements: Req 4.1, 4.2, 4.3, 4.4, 4.5, 7.1, 7.2, 7.3, 7.4_
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 3.1 must be complete (writer format finalized)
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: High

  - [x] 5.10 Write unit tests for pipeline reader changes
    - Pipeline `_run_zipline_for_candidate()` returns 3-tuple of `(dict, PortfolioSimResult, str)` where third element is `instance_name` (Req 7.1)
    - Pipeline computes separate IS/OOS metrics from equity curve split — IS metrics ≠ OOS metrics for distinct segments (Req 4.1, 7.2)
    - Pipeline handles < 2 bar slices — passes `{}` for insufficient slice (Req 4.4, 7.4)
    - Pipeline passes `None` for trade data when computing IS/OOS from equity curve (Req 7.3)
    - _Requirements: Req 4.1, 4.4, 7.1, 7.2, 7.3, 7.4_
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 5.9 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "structured_metrics"`
    - **Estimated Complexity**: Medium

- [x] 6. Checkpoint — All production code changes complete
  - Ensure all tests pass, ask the user if questions arise.
  - `ruff check src/backtest/zipline_portfolio_engine.py src/backtest/evaluation.py src/backtest/stress_test.py src/backtest/pipeline.py`
  - `pytest tests/unit/backtest/test_zipline_portfolio_engine.py tests/unit/backtest/test_evaluation.py tests/unit/backtest/test_stress_test.py tests/unit/backtest/test_pipeline.py -v`

- [x] 7. Layer 3 — Test fixture migration
  - [x] 7.1 Migrate fixtures in `tests/unit/backtest/test_evaluation.py`
    - Convert the default `metrics_json` in `_init_pipeline_registry()` from flat `{"sharpe": 1.5, "max_drawdown": -0.05}` to structured `{"is_metrics": {"sharpe": 1.8, "max_drawdown": -0.03}, "oos_metrics": {"sharpe": 1.5, "max_drawdown": -0.05}, "data_start_date": "2021-01-04", "data_end_date": "2024-12-31", "bar_size": "5 mins"}`
    - Convert all explicit `metrics_json` overrides in test methods to structured format (IS and OOS values intentionally different)
    - Preserve error-path fixtures (None, empty string, `{}`, missing keys) unconverted per Req 6.4
    - _Requirements: Req 6.1, 6.2, 6.4, 6.5, 6.8_
    - **Files Modified**: `tests/unit/backtest/test_evaluation.py`
    - **Dependencies**: Tasks 5.1, 5.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation.py -v`
    - **Estimated Complexity**: Medium

  - [x] 7.2 Migrate fixtures in `tests/unit/backtest/test_evaluation_cli.py`
    - Convert the default `metrics_json` in `_init_evaluate_registry()` from flat `{"sharpe": 1.5, "max_drawdown": -0.05}` to structured format
    - Convert all explicit `metrics_json` overrides in test methods to structured format
    - _Requirements: Req 6.1, 6.2, 6.5, 6.8_
    - **Files Modified**: `tests/unit/backtest/test_evaluation_cli.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation_cli.py -v`
    - **Estimated Complexity**: Low

  - [x] 7.3 Migrate fixtures in `tests/unit/backtest/test_stress_test.py`
    - Convert `{"bar_size": "5 mins"}` fixtures to `{"is_metrics": {}, "oos_metrics": {}, "bar_size": "5 mins", "data_start_date": null, "data_end_date": null}` per Req 6.3
    - Convert fixtures with metrics (e.g., `{"bar_size": "1 day", "sharpe": 2.0}`) to structured format with metrics inside `oos_metrics` sub-dict
    - Preserve error-path fixtures unconverted per Req 6.4
    - _Requirements: Req 6.1, 6.2, 6.3, 6.4, 6.5_
    - **Files Modified**: `tests/unit/backtest/test_stress_test.py`
    - **Dependencies**: Tasks 5.5, 5.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_stress_test.py -v`
    - **Estimated Complexity**: Medium

  - [x] 7.4 Migrate fixtures in `tests/unit/backtest/test_stress_test_cli.py`
    - No explicit `metrics_json` values in this file's fixtures (schema-only) — verify no flat-format values need conversion
    - If any `INSERT` statements provide flat metrics values, convert to structured format
    - _Requirements: Req 6.1, 6.5_
    - **Files Modified**: `tests/unit/backtest/test_stress_test_cli.py`
    - **Dependencies**: Tasks 5.5, 5.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_stress_test_cli.py -v`
    - **Estimated Complexity**: Low

  - [x] 7.5 Migrate fixtures in `tests/unit/backtest/test_pipeline.py`
    - Convert any flat-format `metrics_json` values in pipeline registry helper functions and test methods to structured format
    - Schema-only fixtures (DDL statements defining column layout) remain as-is per Req 6.7
    - _Requirements: Req 6.1, 6.5, 6.7_
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 5.9 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v`
    - **Estimated Complexity**: Low

  - [x] 7.6 Migrate fixtures in `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - Verify writer output is structured; schema-only fixtures remain as-is per Req 6.7
    - Any flat-format metric assertions in existing tests must be updated to expect structured output
    - _Requirements: Req 6.1, 6.5, 6.7_
    - **Files Modified**: `tests/unit/backtest/test_zipline_portfolio_engine.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_zipline_portfolio_engine.py -v`
    - **Estimated Complexity**: Medium

  - [x] 7.7 Migrate fixtures in integration test files
    - `tests/integration/backtest_pipeline/test_pipeline_e2e.py` — convert any flat-format `metrics_json` fixtures
    - `tests/integration/backtest_pipeline/test_pipeline_real_data.py` — convert any flat-format fixtures
    - `tests/integration/backtest_pipeline/test_pipeline_zipline.py` — convert any flat-format fixtures
    - Integration tests that assert on writer output format must be updated to expect structured JSON with `is_metrics`/`oos_metrics` keys
    - Schema-only DDL fixtures remain as-is
    - _Requirements: Req 6.1, 6.5_
    - **Files Modified**: `tests/integration/backtest_pipeline/test_pipeline_e2e.py`, `tests/integration/backtest_pipeline/test_pipeline_real_data.py`, `tests/integration/backtest_pipeline/test_pipeline_zipline.py`
    - **Dependencies**: Tasks 3.1, 5.9 must be complete
    - **Testing Criteria**: `pytest tests/integration/backtest_pipeline/ -v`
    - **Estimated Complexity**: Medium

- [x] 8. Layer 4 — Final verification gate
  - [x] 8.1 Run full test suite for all 9 target test files
    - `pytest tests/unit/backtest/test_evaluation.py tests/unit/backtest/test_evaluation_cli.py tests/unit/backtest/test_stress_test.py tests/unit/backtest/test_stress_test_cli.py tests/unit/backtest/test_pipeline.py tests/unit/backtest/test_zipline_portfolio_engine.py tests/integration/backtest_pipeline/test_pipeline_e2e.py tests/integration/backtest_pipeline/test_pipeline_real_data.py tests/integration/backtest_pipeline/test_pipeline_zipline.py -v`
    - Zero failures, zero errors across all 9 files (Req 6.5)
    - _Requirements: Req 6.5, NFR-6.1_
    - **Files Modified**: None
    - **Dependencies**: All Layer 3 tasks must be complete
    - **Testing Criteria**: Full test pass with zero failures
    - **Estimated Complexity**: Low

  - [x] 8.2 Verify no remaining flat-format metrics_json in production code
    - Grep for `metrics_data.get("oos_metrics", metrics_data)` in `src/backtest/` — confirm zero matches
    - Grep for `is_metrics = dict(oos_metrics)` in `src/backtest/` — confirm zero matches
    - Grep for the flat-format iteration pattern (iterating `metrics_data.items()` to build oos_metrics from numeric keys) in `evaluation.py` — confirm removed
    - `ruff check src/backtest/` — zero violations
    - _Requirements: NFR-2.1, AC-2.2, AC-4.3, AC-5.2_
    - **Files Modified**: None
    - **Dependencies**: All Layer 2 tasks must be complete
    - **Testing Criteria**: Zero grep matches for flat-format patterns; `ruff check` passes
    - **Estimated Complexity**: Low

- [x] 9. Final checkpoint — Migration complete
  - Ensure all tests pass, ask the user if questions arise.
  - Full ruff check: `ruff check src/backtest/zipline_portfolio_engine.py src/backtest/evaluation.py src/backtest/stress_test.py src/backtest/pipeline.py`
  - Full test suite: `pytest tests/unit/backtest/ tests/integration/backtest_pipeline/ -v`

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from the design document
- Unit tests validate specific integration points, edge cases, and error conditions
- No new files are created — all changes are modifications to existing production and test files
- `update_strategy_registry()` requires NO production code change — only new unit tests (Req 6.6) confirm it preserves structured keys
- The `_serialize_metrics_with_dates` method is retained (not deleted) as it may have other callers outside this migration scope

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["3.1", "3.4", "3.5"] },
    { "id": 2, "tasks": ["3.2", "3.3", "3.6", "5.1", "5.5", "5.6"] },
    { "id": 3, "tasks": ["5.2", "5.3", "5.4", "5.7", "5.8", "5.9", "7.6"] },
    { "id": 4, "tasks": ["5.10", "7.1", "7.2", "7.3", "7.4", "7.5"] },
    { "id": 5, "tasks": ["7.7"] },
    { "id": 6, "tasks": ["8.1", "8.2"] }
  ]
}
```

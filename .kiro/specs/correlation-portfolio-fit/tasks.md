# Implementation Plan: Correlation & Portfolio Fit Analysis (Feature 3.9)

## Overview

Leaf-first implementation of the Correlation & Portfolio Fit Analysis feature, a standalone `CorrelationAnalyzer` class in `src/backtest/correlation.py` that computes Pearson correlation coefficients on daily log-returns between a candidate strategy's equity curve and (a) benchmark ETF proxies and (b) all registered strategies matching a status filter. The analyzer supports three computation modes (`"oos"`, `"full"`, `"both"`) with a configurable `classification_basis` controlling which correlation set drives hard classification decisions. Layer 0 adds zero-dependency leaf modules (the `CorrelationError` exception in `src/core/errors.py`, the `CorrelationConfig` Pydantic models with `mode`/`classification_basis` fields in `src/core/config.py`, and the empty test module). Layer 1 creates the five frozen Pydantic result models (with dual-mode `oos_*`/`full_*` fields on `FullCorrelationResult`) and five stateless computation helpers (`_compute_log_returns`, `_align_and_correlate`, `_downsample_to_daily`, `_classify_correlation`, `_derive_oos_equity_curve`). Layer 2 builds the `CorrelationAnalyzer` constructor with dependency injection, DDL schema creation (including `correlation_mode` column), data loading, comparison backtest execution, equity curve caching, and correlation result persistence. Layer 3 implements the four public methods (`run_benchmark_correlation`, `run_strategy_correlation`, `run_full`, `generate_charts`) with mode-aware dispatch and classification-basis-driven flag computation. Layer 4 wires the `ResearchPipeline.run_correlation()` thin wrapper, the `research.py correlation` subcommand with `--mode` flag, and package exports. Layer 5 adds the final verification gate. Property-based tests (Hypothesis) validate all 12 correctness properties from the design document — one property test per property.

## Tasks

- [x] 1. Layer 0 — Leaf modules (zero internal dependencies)
  - [x] 1.1 Add `CorrelationError` exception to `src/core/errors.py`
    - Add `CorrelationError(Exception)` with `message: str` field and `__init__(self, message: str)` constructor — follows the existing pattern of `StressTestError`, `EvaluationError`, etc.
    - Update `__all__` to include `"CorrelationError"` (maintain alphabetical order)
    - _Requirements: Req 1.9, 2.2, EC-10_
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add `CorrelationConfig` models to `src/core/config.py`
    - Add `BenchmarkSymbolConfig(BaseModel)` (`frozen`): `name: str` (1–128 chars), `symbol: str` (1–20 chars, pattern `^[A-Z0-9._]{1,20}$`), `sec_type: str = "STK"`
    - Add `CorrelationThresholdsConfig(BaseModel)` (`frozen`): `redundancy_floor: float` (ge=0.0, le=1.0, default 0.70), `diversification_ceiling: float` (ge=0.0, le=1.0, default 0.20), with a `@model_validator(mode="after")` enforcing `diversification_ceiling < redundancy_floor`
    - Add `CorrelationConfig(BaseModel)` (`frozen`): `benchmark_symbols: list[BenchmarkSymbolConfig]` (default empty list), nested `thresholds: CorrelationThresholdsConfig`, `max_comparisons: int` (ge=1, le=100, default 30), `mode: str` (pattern `^(oos|full|both)$`, default `"both"`), `classification_basis: str` (pattern `^(oos|full)$`, default `"oos"`), with a `@field_validator` rejecting duplicate `symbol` values and a `@model_validator(mode="after")` enforcing `classification_basis` compatibility with `mode` (e.g., basis=`"oos"` + mode=`"full"` → validation error)
    - Add `correlation: CorrelationConfig = Field(default_factory=CorrelationConfig)` field to `SystemConfig` (positioned after the existing `pipeline` field)
    - _Requirements: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.9, 8.10, 8.11_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Medium

  - [x] 1.3 Create empty test module `tests/unit/backtest/test_correlation.py`
    - Empty test module establishing the unit/property test infrastructure for correlation analysis
    - Add module docstring: `"""Unit and property tests for the Correlation & Portfolio Fit Analysis (Feature 3.9)."""`
    - _Requirements: NFR-6.2_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_correlation"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/core/errors.py src/core/config.py` (zero violations) and `python -c "import tests.unit.backtest.test_correlation"`.

- [x] 3. Layer 1 — Pydantic result models and stateless computation helpers
  - [x] 3.1 Create `src/backtest/correlation.py` scaffold with Pydantic result models
    - Create the module with `from __future__ import annotations` first, the module docstring stating "no imports from src/live, src/dashboard, src/notifications; no print/sys.exit/input", stdlib imports (`logging`, `sqlite3`, `json`, `pathlib.Path`, `datetime`, `math`), and `TYPE_CHECKING`-guarded plotly import so module import stays light
    - Define `logger = logging.getLogger(__name__)` and `_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}`
    - Implement `BenchmarkCorrelation(BaseModel)` (`strict`, `frozen`) with fields: `benchmark_name`, `benchmark_symbol`, `correlation: float | None`, `interpretation`
    - Implement `StrategyCorrelation(BaseModel)` (`strict`, `frozen`) with fields: `strategy_name`, `status`, `correlation: float | None`, `is_redundant`, `is_diversifying`, `replacement_candidate`, with `@model_validator(mode="after")` enforcing None-correlation → all flags False
    - Implement `BenchmarkCorrelationResult(BaseModel)` (`strict`, `frozen`), `StrategyCorrelationResult(BaseModel)` (`strict`, `frozen`) per the design's field definitions
    - Implement `FullCorrelationResult(BaseModel)` (`strict`, `frozen`) with dual-mode fields: `oos_benchmark_correlations`, `full_benchmark_correlations`, `oos_strategy_correlations`, `full_strategy_correlations`, `highest_correlation`, `best_diversifier`, `replacement_suggestions`, `classification_basis: str`, `mode: str`, `period_start`, `period_end`, `timestamp`. Lists for non-computed modes default to empty lists.
    - Populate `__all__` with all public names (alphabetical)
    - _Requirements: Req 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.7, 12.8, 13.7, NFR-5.1, NFR-5.2_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement `_compute_log_returns()` helper
    - Implement as a module-level function: accepts `np.ndarray` (1-D float64, ≥2 values, all positive and finite), returns `np.ndarray` of length N−1 via `numpy.log(values[1:] / values[:-1])`
    - Filter NaN/inf values from the result array (replace with `np.nan`, then use `np.isfinite()` mask) per EC-5
    - Raise `ValueError` if any input value is zero or negative (Req 1.9)
    - _Requirements: Req 1.4, 1.9, EC-5_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Implement `_align_and_correlate()` helper
    - Implement as a module-level function: accepts two `(returns, dates)` pairs, performs date-intersection alignment, returns `float | None`
    - Use `numpy.intersect1d()` for date alignment, then `numpy.corrcoef()` for Pearson computation (NFR-1.2)
    - Return `None` with a WARNING log if fewer than 20 overlapping observations after alignment (Req 1.8, 2.9)
    - _Requirements: Req 1.1, 1.5, 1.8, 2.7, 2.9, NFR-1.2_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: Medium

  - [x] 3.4 Implement `_downsample_to_daily()` helper
    - Implement as a module-level function: accepts intraday equity curve `np.ndarray` and `bar_size: str`, returns daily-resolution array
    - Compute `bars_per_day = floor(390 / bar_duration_minutes)`, select last equity value per trading day
    - Daily bar sizes (`"1 day"`) pass through as-is without downsampling
    - _Requirements: Req 7.9_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: Low

  - [x] 3.5 Implement `_classify_correlation()` helper
    - Implement as a module-level function: accepts `correlation: float | None`, `candidate_sharpe: float | None`, `comparison_sharpe: float | None`, `redundancy_floor: float`, `diversification_ceiling: float`
    - Returns `tuple[bool, bool, bool]` → `(is_redundant, is_diversifying, replacement_candidate)`
    - When `correlation` is `None`, all flags are `False` (Req 3.1, 3.2 None clauses)
    - `is_redundant = abs(r) > redundancy_floor`; `is_diversifying = abs(r) < diversification_ceiling`
    - `replacement_candidate = is_redundant AND candidate_sharpe > comparison_sharpe` (both must be non-None)
    - _Requirements: Req 3.1, 3.2, 3.3, 12.8_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: Low

  - [x] 3.5a Implement `_derive_oos_equity_curve()` helper
    - Implement as a module-level function: accepts `equity_curve: np.ndarray`, `is_bar_count: int | None`, `strategy_name: str`
    - If `is_bar_count` is `None`, `<= 0`, or `>= len(equity_curve)`: log WARNING with `[SYSTEM.DATA]` domain tag and return the full equity curve as-is (conservative fallback per Req 13.5)
    - Otherwise: return `equity_curve[is_bar_count:]` (OOS portion)
    - If the resulting slice has fewer than 2 values, return it anyway — callers handle the insufficient-data case (EC-12)
    - _Requirements: Req 13.4, 13.5, EC-12_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: Low

  - [x]* 3.6 Write property test for log-return length invariant (Property 1)
    - **Property 1: Log-return computation preserves array length invariant**
    - For any valid equity curve of length N (N ≥ 2, all values positive and finite), the computed daily log-return array SHALL have length N − 1
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 1: Log-return computation preserves array length invariant`
    - **Validates: Requirements 1.4**
    - _Requirements: Req 1.4_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_1_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.7 Write property test for Pearson correlation symmetry and range (Property 2)
    - **Property 2: Pearson correlation symmetry and range**
    - For any two non-constant daily log-return arrays of equal length (≥ 20), the Pearson correlation coefficient SHALL be in the range [−1.0, 1.0] and SHALL be symmetric: `corr(A, B) == corr(B, A)`
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 2: Pearson correlation symmetry and range`
    - **Validates: Requirements 1.1, 2.7**
    - _Requirements: Req 1.1, 2.7_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_2_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.8 Write property test for classification consistency (Property 4)
    - **Property 4: Redundancy and diversification classification consistency**
    - For any `StrategyCorrelation` entry with a non-None `correlation` value: (a) `is_redundant` is True iff `abs(correlation) > redundancy_floor`; (b) `is_diversifying` is True iff `abs(correlation) < diversification_ceiling`; (c) `is_redundant` and `is_diversifying` are never both True simultaneously
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 4: Redundancy and diversification classification consistency`
    - **Validates: Requirements 3.1, 3.2, 8.6**
    - _Requirements: Req 3.1, 3.2, 8.6_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 3.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_4_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.9 Write property test for None-correlation forces False (Property 5)
    - **Property 5: None-correlation forces all classification flags to False**
    - For any `StrategyCorrelation` entry where `correlation` is `None`, `is_redundant`, `is_diversifying`, and `replacement_candidate` SHALL all be `False`
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 5: None-correlation forces all classification flags to False`
    - **Validates: Requirements 3.1, 3.2, 12.8**
    - _Requirements: Req 3.1, 3.2, 12.8_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_5_"`
    - **Estimated Complexity**: Low

  - [x]* 3.10 Write property test for JSON round-trip (Property 6)
    - **Property 6: FullCorrelationResult JSON round-trip**
    - For any valid `FullCorrelationResult` instance, `model_validate_json(model_dump_json(instance))` SHALL produce a model instance that is equal to the original, with no data loss
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 6: FullCorrelationResult JSON round-trip`
    - **Validates: Requirements 12.7**
    - _Requirements: Req 12.7_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_6_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.11 Write property test for downsampling preserves day count (Property 11)
    - **Property 11: Intraday-to-daily downsampling preserves day count**
    - For any intraday equity curve of N bars at a bar size of M minutes, the downsampled daily array SHALL have length `ceil(N / bars_per_day)` where `bars_per_day = floor(390 / M)`, selecting the last equity value of each trading day
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 11: Intraday-to-daily downsampling preserves day count`
    - **Validates: Requirements 7.9**
    - _Requirements: Req 7.9_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_11_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.12 Write property test for classification basis correctness (Property 12)
    - **Property 12: Classification uses only the basis set's correlations**
    - For any `FullCorrelationResult` where `classification_basis` is `"oos"`, the classification flags (`is_redundant`, `is_diversifying`, `replacement_candidate`, `best_diversifier`, `highest_correlation`, `replacement_suggestions`) SHALL be computed exclusively from the `oos_strategy_correlations` list. Symmetrically, when basis is `"full"`, classification SHALL use only `full_strategy_correlations`.
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 12: Classification uses only the basis set's correlations`
    - **Validates: Requirements 3.6, 8.10**
    - _Requirements: Req 3.6, 8.10_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Tasks 3.5, 3.5a must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_12_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.13 Write unit tests for `_derive_oos_equity_curve()` helper
    - `is_bar_count=None` → returns full curve + WARNING log (Req 13.5)
    - `is_bar_count=0` → returns full curve (degenerate case)
    - `is_bar_count >= len(curve)` → returns full curve + WARNING (Req 13.5)
    - Valid `is_bar_count` → returns `curve[is_bar_count:]` (Req 13.4)
    - OOS slice with < 2 elements → returned as-is (EC-12 handling by caller)
    - _Requirements: Req 13.4, 13.5, EC-12_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 3.5a must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "unit_derive_oos"`
    - **Estimated Complexity**: Low

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/backtest/correlation.py` & `pytest tests/unit/backtest/test_correlation.py -v` and verify 100% pass rate.

- [x] 5. Checkpoint — Models and computation helpers complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_correlation.py -v`

- [x] 6. Layer 2 — CorrelationAnalyzer constructor, DDL, data loading, and persistence
  - [x] 6.1 Implement `CorrelationAnalyzer` constructor and `_ensure_schema()`
    - Implement `CorrelationAnalyzer.__init__(self, system_config, parquet_store, registry_db_path, project_root=None)` with constructor injection for all dependencies (composition, no inheritance, MRO depth 1)
    - Load-bearing order: store immutable config + resolve `registry_db_path` and `project_root`; extract correlation config from `system_config.correlation`; resolve benchmarks (configured list if non-empty, else `_DEFAULT_BENCHMARKS`); resolve thresholds (`redundancy_floor`, `diversification_ceiling`, `max_comparisons`); resolve mode (`mode`, `classification_basis`); instantiate `VectorbtAdapter` from `system_config.backtest` (same 4-param cost pattern as `StressTestRunner`); resolve `strategy_dir` for strategy class discovery
    - Define class-level constants: `_VALID_COMPARE_STATUSES`, `_DEFAULT_BENCHMARKS`, `_MIN_OVERLAP_OBSERVATIONS`
    - Implement `_ensure_schema()` running `CREATE TABLE IF NOT EXISTS` for both `equity_curves` and `correlation_results` tables per the design DDL (including `correlation_mode TEXT NOT NULL CHECK(correlation_mode IN ('oos', 'full'))` column and `UNIQUE(strategy_name, compared_to, period_start, period_end, correlation_mode)` constraint), with `busy_timeout=5000` PRAGMA
    - _Requirements: Req 4.1, 5.1, 7.3, 8.1, 8.3, 8.9, 8.10, NFR-6.1_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Task 3.5 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: High

  - [x] 6.2 Implement `_load_benchmark_data()` and `_derive_trading_days()`
    - `_load_benchmark_data(benchmark, period_start, period_end)`: call `ParquetStore.read(symbol, sec_type, bar_size="1 day")`, filter to date range, extract close prices and dates; return `(close_prices, dates)` or `None` with WARNING log when no data available (Req 1.3, 1.6)
    - `_derive_trading_days(equity_curve, period_start, period_end, benchmark_dates)`: generate daily date index from period bounds aligned to benchmark trading calendar (Req 1.5)
    - _Requirements: Req 1.3, 1.5, 1.6, NFR-4.2, NFR-4.3_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: Medium

  - [x] 6.3 Implement `_load_or_backtest_equity_curve()` and `_run_comparison_backtest()`
    - `_load_or_backtest_equity_curve(strategy_name, period_start, period_end)`: query `equity_curves` table for stored data, compute coverage ratio (stored rows / trading days ≥ 0.90 → reuse), otherwise run fresh comparison backtest and replace cached data (Req 4.3, 4.4, 4.5)
    - `_run_comparison_backtest(strategy_name, period_start, period_end)`: load strategy's `optimized_parameters` and `is_bar_count` from `strategies` table (Req 7.1, 7.2, 13.4), resolve strategy class via `validate_strategy_module()` from `src/strategy/validation_gate.py` (Req 7.10), instantiate `VectorbtAdapter`, call `execute_vectorized()` with single-element parameter grid (Req 7.3, 7.4), extract equity curve from column 0 of 2-D result (Req 7.5), downsample to daily (Req 7.9)
    - Handle all failure modes: NULL/malformed `optimized_parameters` (Req 7.2), unresolvable strategy class (Req 7.6), missing ParquetStore data (Req 7.7), empty equity curve result (Req 7.8), missing `parameter_space` (EC-9) — all logged at ERROR, returning `None`
    - Extract OOS Sharpe from `metrics_json` using `_extract_oos_sharpe()` — reads `metrics_data["oos_metrics"]["sharpe"]` (Feature 3.3b ensures structured format is the only format). Returns `None` if missing, malformed, or non-finite.
    - Return `is_bar_count` alongside equity curve data for OOS slicing by the caller
    - _Requirements: Req 2.3, 2.4, 2.5, 4.3, 4.4, 4.5, 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8, 7.9, 7.10, 13.4, EC-3, EC-9_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: High

  - [x] 6.4 Implement `_persist_equity_curve()` and `_persist_correlation_results()`
    - `_persist_equity_curve(strategy_name, dates, values)`: transactional SQLite INSERT with `UNIQUE(strategy_name, date)` constraint; on coverage miss, DELETE existing + INSERT new within single transaction; return `True` on success, `False` on SQLite error (Req 4.2, 4.5, 4.6)
    - `_persist_correlation_results(strategy_name, entries)`: transactional INSERT with `ON CONFLICT(strategy_name, compared_to, period_start, period_end, correlation_mode) DO UPDATE` for upsert; entries include `correlation_mode` field (`"oos"` or `"full"`); when mode=`"both"`, persist two rows per comparison pair; raise on error (Req 5.2, 5.3, 5.4, 13.6)
    - ALL SQL parameterized with `?` placeholders — never f-string/`%`/`.format()` (NFR-7.1, NFR-7.2)
    - Implement the error handling asymmetry per EC-11: equity curve persistence errors skip and continue, correlation result persistence errors raise
    - _Requirements: Req 4.2, 4.5, 4.6, 5.2, 5.3, 5.4, 13.6, NFR-7.1, NFR-7.2, EC-7, EC-11_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: High

  - [x]* 6.5 Write property test for benchmark count equals config count (Property 7)
    - **Property 7: Benchmark result count equals configured benchmark count**
    - For any configuration with N benchmarks and a valid equity curve, the `BenchmarkCorrelationResult.correlations` list SHALL contain exactly N entries — one per configured benchmark, including entries with `correlation=None` for missing data
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 7: Benchmark result count equals configured benchmark count`
    - **Validates: Requirements 1.7**
    - _Requirements: Req 1.7_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Tasks 6.1, 6.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_7_"`
    - **Estimated Complexity**: Medium

  - [x]* 6.6 Write property test for equity curve cache coverage (Property 8)
    - **Property 8: Equity curve coverage check determines cache reuse**
    - For any stored equity curve, if the count of stored rows within the requested date range divided by the count of trading days in the range is ≥ 0.90, the stored data SHALL be reused without re-running a backtest. If < 0.90, a fresh backtest SHALL run and the stored data SHALL be replaced
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 8: Equity curve coverage check determines cache reuse`
    - **Validates: Requirements 4.3, 4.4, 4.5**
    - _Requirements: Req 4.3, 4.4, 4.5_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 6.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_8_"`
    - **Estimated Complexity**: High

  - [x]* 6.7 Write property test for replacement requires redundancy AND Sharpe (Property 9)
    - **Property 9: Replacement candidate requires redundancy AND Sharpe superiority**
    - For any `StrategyCorrelation` entry, `replacement_candidate` is True only when `is_redundant` is True AND the candidate's OOS Sharpe is strictly greater than the comparison strategy's OOS Sharpe. If either Sharpe value is missing, `replacement_candidate` SHALL be `False`
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 9: Replacement candidate requires redundancy AND Sharpe superiority`
    - **Validates: Requirements 3.3**
    - _Requirements: Req 3.3_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 3.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_9_"`
    - **Estimated Complexity**: Medium

  - [x]* 6.8 Write property test for max_comparisons truncation ordering (Property 10)
    - **Property 10: max_comparisons truncation preserves ordering**
    - For any comparison set exceeding `max_comparisons`, the truncated set SHALL contain the first `max_comparisons` strategies ordered by `strategy_name` ascending. No strategy outside this truncated set appears in the result
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 10: max_comparisons truncation preserves ordering`
    - **Validates: Requirements 2.10, 8.8**
    - _Requirements: Req 2.10, 8.8_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_10_"`
    - **Estimated Complexity**: Medium

  - [x]* 6.9 Write unit tests for DDL, data loading, persistence, and cache logic
    - `_ensure_schema()` creates both tables with correct column sets (PRAGMA table_info verification) (Req 4.1, 5.1)
    - `_load_benchmark_data()` returns `None` with WARNING when ParquetStore yields no data (Req 1.6)
    - `_persist_equity_curve()` inserts rows transactionally and returns `True`; on SQLite error rolls back and returns `False` (Req 4.2, 4.6)
    - `_persist_correlation_results()` upserts on duplicate key (Req 5.3); raises on SQLite error (Req 5.4)
    - Cached equity curve at ≥90% coverage → no backtest call (Req 4.3)
    - Cached equity curve at <90% coverage → fresh backtest + DELETE + INSERT (Req 4.5)
    - `_run_comparison_backtest()` with NULL `optimized_parameters` → ERROR log + skip (Req 7.2)
    - `_run_comparison_backtest()` with unresolvable strategy class → ERROR log + skip (Req 7.6)
    - SQL parameterization check: no f-strings in SQL (NFR-7.1)
    - _Requirements: Req 4.1, 4.2, 4.3, 4.5, 4.6, 5.1, 5.3, 5.4, 7.2, 7.6, NFR-7.1_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Tasks 6.1, 6.2, 6.3, 6.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "unit_ddl or unit_load or unit_persist or unit_cache"`
    - **Estimated Complexity**: High

- [x] 7. Verify Layer 2
  - Ensure all checks pass: `ruff check src/backtest/correlation.py` & `pytest tests/unit/backtest/test_correlation.py -v` and verify 100% pass rate.

- [x] 8. Checkpoint — Constructor, DDL, data loading, and persistence complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_correlation.py -v`

- [x] 9. Layer 3 — Public methods and visualization
  - [x] 9.1 Implement `run_benchmark_correlation()`
    - Accept new parameters: `is_bar_count: int | None = None`, `mode: str | None = None`
    - Resolve effective mode: use parameter if provided, else `self._mode`
    - Validate equity curve (≥2 values, all positive — raise `ValueError` or `CorrelationError` per Req 1.9, EC-10)
    - When mode includes `"oos"`: derive OOS equity curve via `_derive_oos_equity_curve(equity_curve, is_bar_count, strategy_name)`, compute benchmark correlations on OOS curve
    - When mode includes `"full"`: compute benchmark correlations on full equity curve
    - Iterate configured benchmarks per mode: load from ParquetStore, compute log-returns, align by date intersection, compute Pearson coefficient; skip with `correlation=None` + WARNING on missing data (Req 1.6) or insufficient overlap (Req 1.8)
    - Return `BenchmarkCorrelationResult` with exactly one entry per configured benchmark per computed mode (Req 1.7, 1.10)
    - Generate interpretation strings (e.g., "strong positive equity correlation") for each benchmark
    - _Requirements: Req 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.9, 1.10, 13.1, 13.2, 13.3, 13.4, NFR-1.1_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Tasks 6.1, 6.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: Medium

  - [x] 9.2 Implement `run_strategy_correlation()`
    - Accept new parameters: `is_bar_count: int | None = None`, `mode: str | None = None`
    - Resolve effective mode: use parameter if provided, else `self._mode`
    - Validate `compare_statuses` against `_VALID_COMPARE_STATUSES` — raise `CorrelationError` on invalid values (Req 2.2)
    - Query `strategies` table for matching status filter, including `is_bar_count` column; truncate to `max_comparisons` ordered by `strategy_name` ascending with WARNING log (Req 2.10)
    - Exclude self-correlation: skip candidate if it appears in comparison set (EC-6)
    - For each comparison strategy: load or backtest equity curve (Req 2.3, 2.4, 2.5), retrieve comparison strategy's `is_bar_count` from query results
    - When mode includes `"oos"`: derive OOS curves for both candidate and comparison using respective `is_bar_count` values, compute log-returns, align, correlate (Req 2.7, 2.11)
    - When mode includes `"full"`: compute correlations on full equity curves
    - Classify using `classification_basis` set only (Req 3.1, 3.2, 3.3, 3.6)
    - Return `StrategyCorrelationResult` with one entry per comparison strategy per computed mode (Req 2.8)
    - _Requirements: Req 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 2.9, 2.10, 2.11, 3.1, 3.2, 3.3, 3.6, 13.1, 13.4, EC-4, EC-6, EC-12_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Tasks 6.1, 6.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: High

  - [x] 9.3 Implement `run_full()`
    - Accept new parameters: `is_bar_count: int | None = None`, `mode: str | None = None`
    - Resolve effective mode: use parameter if provided, else `self._mode`
    - Execute benchmark correlation (Req 1) followed by strategy correlation (Req 2) in that order, passing mode and is_bar_count through
    - Populate `FullCorrelationResult` with dual-mode fields: `oos_benchmark_correlations`, `full_benchmark_correlations`, `oos_strategy_correlations`, `full_strategy_correlations`. Lists for non-computed modes are empty (Req 13.2, 13.3).
    - Compute classification flags from `classification_basis` set only (Req 3.6): determine which strategy correlations list to use for `highest_correlation`, `best_diversifier`, `replacement_suggestions`
    - Populate `highest_correlation` (largest abs(r) among non-None entries in the basis set, first on tie) (Req 3.5)
    - Populate `best_diversifier` (True if ≥1 non-None entry in basis set AND no abs(r) > 0.50) (Req 3.4)
    - Populate `replacement_suggestions` list from `replacement_candidate=True` entries in basis set (Req 3.3)
    - Set `classification_basis` and `mode` fields on result (Req 13.7)
    - Persist all correlation results via `_persist_correlation_results()` with `correlation_mode` column (Req 5, 13.6)
    - Generate charts via `generate_charts()` (Req 11)
    - Handle failure modes: all benchmarks skip → still run strategy correlation (Req 6.4); strategy correlation exception after benchmark success → return with empty strategy lists + preserve benchmarks (Req 6.6); zero comparison strategies → empty lists + `best_diversifier=False` (Req 6.5)
    - Set `timestamp` to ISO 8601 UTC at completion (Req 6.2)
    - Return `FullCorrelationResult` (Req 6.2)
    - _Requirements: Req 3.4, 3.5, 3.6, 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 13.1, 13.2, 13.3, 13.6, 13.7_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Tasks 9.1, 9.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: High

  - [x] 9.4 Implement `generate_charts()`
    - Deferred plotly import at function scope (same pattern as vectorbt in `vectorbt_screener.py`) (NFR-5.3)
    - `_generate_benchmark_chart()`: horizontal bar chart via plotly; when mode=`"both"`, generate two charts with mode-prefixed filenames (`oos_benchmark_correlation.png`, `full_benchmark_correlation.png`); when single-mode, use unprefixed filename; exclude benchmarks with `correlation=None` (Req 11.1)
    - `_generate_heatmap()`: pairwise correlation heatmap via plotly for ≥2 strategies with non-None correlation; when mode=`"both"`, generate two heatmaps with mode-prefixed filenames (`oos_strategy_correlation_heatmap.png`, `full_strategy_correlation_heatmap.png`); skip with INFO log when <2 valid correlations (Req 11.2, 11.3)
    - Save to `research/correlation/{strategy_name}/` via `pathlib.Path.mkdir(parents=True, exist_ok=True)` (Req 11.4)
    - Use `plotly.io.write_image()` for PNG output — headless only, no `fig.show()` (Req 11.5)
    - If plotly/kaleido not importable → WARNING log, skip all charts, return empty list (Req 11.6, EC-8)
    - If individual `write_image()` fails → WARNING log, skip that chart, continue (Req 11.7)
    - _Requirements: Req 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.7, NFR-5.3, EC-8_
    - **Files Modified**: `src/backtest/correlation.py`
    - **Dependencies**: Task 9.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/correlation.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.5 Write property test for self-correlation exclusion (Property 3)
    - **Property 3: Self-correlation exclusion**
    - For any strategy name that appears in both the candidate and comparison sets, the strategy SHALL be excluded from the correlation results — a strategy is never correlated against itself
    - Tag test exactly: `# Feature: correlation-portfolio-fit, Property 3: Self-correlation exclusion`
    - **Validates: Edge Case EC-6**
    - _Requirements: EC-6_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "property_3_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.6 Write unit tests for `run_benchmark_correlation()`
    - Perfectly correlated series → `r ≈ 1.0` (Req 1.1)
    - ParquetStore returns `None` → `correlation=None` + WARNING (Req 1.6, EC-1)
    - 19 overlapping days → `correlation=None` + WARNING (Req 1.8, EC-4)
    - Zero in equity curve → `ValueError` (Req 1.9)
    - Empty equity curve → `CorrelationError` (EC-10)
    - Default benchmarks used when no config section present (Req 8.3)
    - _Requirements: Req 1.1, 1.6, 1.8, 1.9, 8.3, EC-1, EC-4, EC-10_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "unit_benchmark"`
    - **Estimated Complexity**: Medium

  - [x]* 9.7 Write unit tests for `run_strategy_correlation()` and classification
    - `compare_statuses` with invalid value → `CorrelationError` (Req 2.2)
    - `max_comparisons` truncation: 50 strategies + max=30 → first 30 by name (Req 2.10)
    - Self-correlation excluded from result set (EC-6)
    - `abs(r) = 0.75` + `floor = 0.70` → `is_redundant=True` (Req 3.1)
    - `abs(r) = 0.15` + `ceiling = 0.20` → `is_diversifying=True` (Req 3.2)
    - Redundant + higher Sharpe → `replacement_candidate=True` (Req 3.3)
    - Missing OOS `sharpe` → `replacement_candidate=False` (Req 3.3)
    - `best_diversifier` flag: no abs(r) > 0.50 → True (Req 3.4); empty comparisons → False (Req 3.4)
    - `highest_correlation` selection: largest abs(r) wins (Req 3.5)
    - _Requirements: Req 2.2, 2.10, 3.1, 3.2, 3.3, 3.4, 3.5, EC-6_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "unit_strategy_corr or unit_classify"`
    - **Estimated Complexity**: High

  - [x]* 9.8 Write unit tests for `run_full()`, dual-mode computation, and edge cases
    - All benchmarks skip → strategy correlation still runs (Req 6.4)
    - Strategy correlation exception after benchmark success → result with empty strategy lists + benchmarks preserved (Req 6.6)
    - Zero comparison strategies → empty lists + `best_diversifier=False` (Req 6.5)
    - `FullCorrelationResult` round-trips via `model_dump_json()` → `model_validate_json()` (Req 12.7)
    - `correlation=None` + any True flag → Pydantic validation error (Req 12.8)
    - All models use `strict=True, frozen=True` (Req 12.6)
    - Equity curve persistence error → skip, continue (Req 4.6)
    - Correlation persistence error → raise (Req 5.4)
    - NaN/inf filtered from log-returns (EC-5)
    - mode=`"both"` → both `oos_*` and `full_*` lists populated (Req 13.1)
    - mode=`"oos"` → `full_*` lists are empty (Req 13.2)
    - mode=`"full"` → `oos_*` lists are empty (Req 13.3)
    - `classification_basis="oos"` → flags computed from `oos_strategy_correlations` (Req 3.6)
    - `classification_basis="full"` → flags computed from `full_strategy_correlations` (Req 3.6)
    - Missing `is_bar_count` → full curve used as OOS fallback + WARNING (Req 13.5)
    - OOS slice < 2 bars → OOS correlation=None, full proceeds (EC-12)
    - Dual-mode persistence: two rows per pair when mode=`"both"` (Req 13.6)
    - _Requirements: Req 3.6, 4.6, 5.4, 6.4, 6.5, 6.6, 12.6, 12.7, 12.8, 13.1, 13.2, 13.3, 13.4, 13.5, 13.6, EC-5, EC-11, EC-12_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 9.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "unit_run_full or unit_edge"`
    - **Estimated Complexity**: High

  - [x]* 9.9 Write unit tests for `generate_charts()` and visualization
    - Mock plotly import failure → WARNING, empty path list (Req 11.6, EC-8)
    - Individual `write_image()` failure → WARNING, skip chart, continue (Req 11.7)
    - No `fig.show()` calls in any code path (static grep check) (Req 11.5)
    - Heatmap skipped when <2 valid correlations + INFO log (Req 11.3)
    - _Requirements: Req 11.3, 11.5, 11.6, 11.7, EC-8_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 9.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "unit_chart"`
    - **Estimated Complexity**: Medium

  - [x]* 9.10 Write import-isolation and AST smoke tests
    - Importing `correlation.py` loads no `src.live`, `src.dashboard`, or `src.notifications` module (NFR-5.1)
    - Importing `correlation.py` loads no `plotly` at module level (deferred import, NFR-5.3)
    - AST scan: no `print`, `input`, or `sys.exit` call node in `correlation.py` (NFR-5.2)
    - AST scan: no SQL string built by f-string, `%`, `.format()`, or `+` concatenation (NFR-7.1)
    - No `fig.show()` calls in `correlation.py` (Req 11.5)
    - _Requirements: NFR-5.1, NFR-5.2, NFR-5.3, NFR-7.1, Req 11.5_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 9.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "import_isolation or ast_scan"`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 3
  - Ensure all checks pass: `ruff check src/backtest/correlation.py` & `pytest tests/unit/backtest/test_correlation.py -v` and verify 100% pass rate.

- [x] 11. Checkpoint — Public methods and visualization complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_correlation.py -v`

- [x] 12. Layer 4 — Pipeline integration, CLI, and package exports
  - [x] 12.1 Add `run_correlation()` to `ResearchPipeline` in `src/backtest/pipeline.py`
    - Add `CorrelationAnalyzer` instantiation to `ResearchPipeline.__init__()` (after the existing engine construction block, alongside `StressTestRunner`, `SensitivityAnalyzer`, etc.)
    - Implement `run_correlation(self, strategy_name, equity_curve, period_start, period_end, is_bar_count=None) -> FullCorrelationResult | None`: thin wrapper delegating to `CorrelationAnalyzer.run_full()`, passing `is_bar_count` through; on any exception, log ERROR with `[SYSTEM.DATA]` domain tag and return `None` (Req 10.3, 10.4, 10.5)
    - _Requirements: Req 10.1, 10.2, 10.3, 10.4, 10.5_
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Tasks 9.3, 9.4 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: Medium

  - [x] 12.2 Add `correlation` subcommand to `research.py`
    - Add `correlation` subparser with arguments: `--strategy` (required), `--symbols` (required, comma-separated), `--bar-size` (required, validated against `VALID_BAR_SIZES`), `--start` (optional YYYYMMDD), `--end` (optional YYYYMMDD), `--benchmarks-only` (flag), `--strategies-only` (flag), `--compare-to` (optional comma-separated names), `--mode` (optional, one of `oos`, `full`, `both`, default: config value)
    - Enforce `--benchmarks-only` and `--strategies-only` as mutually exclusive flags (Req 9.5)
    - Enforce `--compare-to` incompatible with `--benchmarks-only` (Req 9.6)
    - Implement `_cmd_correlation(args, config) -> int`: validate `--strategy` name against `[a-z][a-z0-9_]{0,63}` (Req 9.2), validate `--start` < `--end` (Req 9.9), check strategy exists in registry (Req 9.8); construct `CorrelationAnalyzer`, pass `--mode` override if specified (Req 9.10), call appropriate method based on flags; print summary table to stdout with mode column (Req 9.7); return 0 on success, 1 on error
    - When `--start`/`--end` omitted, use strategy's most recent evaluation period from Registry DB (Req 9.1)
    - _Requirements: Req 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 9.7, 9.8, 9.9, 9.10_
    - **Files Modified**: `research.py`
    - **Dependencies**: Tasks 9.3, 9.4 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: High

  - [x] 12.3 Update `src/backtest/__init__.py` exports
    - Import and add to `__all__` (alphabetical): `BenchmarkCorrelation`, `BenchmarkCorrelationResult`, `CorrelationAnalyzer`, `FullCorrelationResult`, `StrategyCorrelation`, `StrategyCorrelationResult`
    - _Requirements: NFR-5.1_
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Tasks 3.1, 6.1 must be complete
    - **Testing Criteria**: `python -c "from src.backtest import CorrelationAnalyzer, FullCorrelationResult, BenchmarkCorrelation, StrategyCorrelation, BenchmarkCorrelationResult, StrategyCorrelationResult; from src.backtest import __all__; assert __all__ == sorted(__all__)"`
    - **Estimated Complexity**: Low

  - [x]* 12.4 Write unit tests for pipeline integration
    - `run_correlation()` success → returns `FullCorrelationResult` unmodified (Req 10.4)
    - `run_correlation()` with forced exception → returns `None` + ERROR log (Req 10.3)
    - `run_correlation()` return type annotation is `FullCorrelationResult | None` (Req 10.5)
    - _Requirements: Req 10.3, 10.4, 10.5_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 12.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "unit_pipeline"`
    - **Estimated Complexity**: Medium

  - [x]* 12.5 Write unit tests for CLI argument validation
    - `correlation --strategy valid --symbols AAPL --bar-size "5 mins"` parses correctly (Req 9.1)
    - `--strategy` name not matching `[a-z][a-z0-9_]{0,63}` → exit 1 (Req 9.2)
    - `--benchmarks-only` and `--strategies-only` together → exit 1 (Req 9.5)
    - `--compare-to` with `--benchmarks-only` → exit 1 (Req 9.6)
    - `--start` after `--end` → exit 1 (Req 9.9)
    - Unknown strategy in registry → exit 1 (Req 9.8)
    - `--mode oos` overrides config mode (Req 9.10)
    - `--mode invalid_value` → exit 1 (Req 9.10)
    - _Requirements: Req 9.1, 9.2, 9.5, 9.6, 9.8, 9.9, 9.10_
    - **Files Modified**: `tests/unit/backtest/test_correlation.py`
    - **Dependencies**: Task 12.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_correlation.py -v -k "unit_cli"`
    - **Estimated Complexity**: Medium

- [x] 13. Verify Layer 4
  - Ensure all checks pass: `ruff check src/backtest/correlation.py src/backtest/pipeline.py src/backtest/__init__.py research.py` & `pytest tests/unit/backtest/test_correlation.py -v` and verify 100% pass rate.

- [x] 14. Final checkpoint — Full lint and test suite
  - Ensure all tests pass: `ruff check src/core/errors.py src/core/config.py src/backtest/correlation.py src/backtest/pipeline.py src/backtest/__init__.py research.py` & `pytest tests/unit/backtest/test_correlation.py -v`
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for a faster MVP (all test tasks — unit, property, smoke, integration).
- One property test per design property. The design defines 12 correctness properties, so there are exactly **12 property test tasks** — 7 in Layer 1 (Properties 1, 2, 4, 5, 6, 11, 12), 4 in Layer 2 (Properties 7, 8, 9, 10), and 1 in Layer 3 (Property 3).
- Each property test is tagged exactly `# Feature: correlation-portfolio-fit, Property {n}: {text}` immediately above the test, with a `**Validates: Requirements N.M**` line, using Hypothesis at `@settings(max_examples=100)` minimum.
- Each task references specific requirements for traceability; every requirement (1–13, NFR-1..7, EC-1..12) is covered by at least one implementation task.
- Checkpoints ensure incremental validation between layers; each layer ends with an explicit Verify task carrying concrete `ruff check` and `pytest` commands targeting exactly the touched modules.
- All logging uses `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}` on every call.
- Composition only — `CorrelationAnalyzer` subclasses nothing (MRO depth 1) and no new ABC is introduced.
- All SQL is parameterized with `?` placeholders (NFR-7.1, NFR-7.2). `IN (...)` clauses use dynamically generated placeholder counts.
- `float64` throughout the research path — no `decimal.Decimal` (justified in the design: research path per tech constraints §1). No real money, no position sizes, no fees in the live path.
- plotly imports deferred to function scope — never at module level. If plotly/kaleido import fails, analysis completes normally with numeric results only.
- `src/backtest/correlation.py` is standard-path per tech §5 (80% coverage target), not 100% critical-path — it is research-side, opens no socket, submits no order, and touches neither the live order path nor the data-ingestion layer.
- Error handling asymmetry between equity curve persistence (skip and continue) and correlation result persistence (raise to caller) is deliberate per EC-11 and MUST NOT be unified.
- The `VectorbtAdapter` is instantiated once in the constructor and reused for all comparison backtests (same 4-param cost pattern as `StressTestRunner`).
- Default benchmarks (SPY, QQQ, IWM, AGG, GLD) live in business logic (`_DEFAULT_BENCHMARKS`), not in the Pydantic config model. An empty `benchmark_symbols` list is the "no override" sentinel.
- Self-correlation is excluded by comparing `strategy_name` against the comparison set before correlation computation (EC-6).
- Dual-mode computation: when `mode="both"`, each correlation is computed twice (OOS and full-period). Classification flags are derived exclusively from the `classification_basis` set. The alternative set is informational only.
- OOS equity curve slicing uses `is_bar_count` from the `strategies` table. Missing `is_bar_count` triggers a conservative fallback (full curve used as OOS) per Req 13.5.
- The `correlation_results` table distinguishes OOS and full-period results via the `correlation_mode` column. When mode=`"both"`, two rows are persisted per comparison pair.
- OOS Sharpe extraction uses the structured `metrics_json` format only (`metrics_data["oos_metrics"]["sharpe"]`). Feature 3.3b ensures this is the sole format — no dual-format fallback needed.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.3"] },
    { "id": 1, "tasks": ["3.1"] },
    { "id": 2, "tasks": ["3.2", "3.4", "3.5", "3.5a", "3.9", "3.10"] },
    { "id": 3, "tasks": ["3.3", "3.6", "3.8", "3.11", "3.12", "3.13"] },
    { "id": 4, "tasks": ["3.7"] },
    { "id": 5, "tasks": ["6.1"] },
    { "id": 6, "tasks": ["6.2", "6.3", "6.4", "6.8"] },
    { "id": 7, "tasks": ["6.5", "6.6", "6.7", "6.9"] },
    { "id": 8, "tasks": ["9.1"] },
    { "id": 9, "tasks": ["9.2"] },
    { "id": 10, "tasks": ["9.3", "9.5", "9.6", "9.7"] },
    { "id": 11, "tasks": ["9.4", "9.8"] },
    { "id": 12, "tasks": ["9.9", "9.10"] },
    { "id": 13, "tasks": ["12.1", "12.2", "12.3"] },
    { "id": 14, "tasks": ["12.4", "12.5"] }
  ]
}
```

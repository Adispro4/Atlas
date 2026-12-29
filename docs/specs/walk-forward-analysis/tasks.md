# Implementation Plan: Walk-Forward Analysis (Feature 9.4, BT-08)

## Overview

Leaf-first implementation of the Walk-Forward Analysis feature. Layer 0 contains pure-leaf modules with no internal dependencies (error class, empty test file); Layer 1 builds Pydantic result models (`WindowResult`, `ParameterDrift`, `WalkForwardResult`) and the `_NumpyJSONEncoder` helper; Layer 2 implements all pure-function core computation methods (`_validate_inputs`, `_resolve_partitioning`, `_build_window_bounds`, `_compute_wfe`, `_compute_parameter_drift`, `_build_combined_oos_curve`, `_df_to_price_dict`, `_build_adapter`); Layer 3 implements per-window sweep and OOS orchestration methods (`_run_is_sweep`, `_run_oos_test`); Layer 4 implements the main `run()` orchestration loop with aggregation and optional sensitivity integration; Layer 5 adds persistence, JSON export, and Markdown report generation; Layer 6 provides CLI integration and public exports. Property-based tests (Hypothesis) validate the 13 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Leaf modules (no internal dependencies)
  - [x] 1.1 Add `WalkForwardError` to `src/core/errors.py`
    - Add `WalkForwardError(Exception)` with `message: str` field and `__init__(self, message: str)` constructor, following the exact pattern of `StressTestError` and `MonteCarloError`
    - Docstring: covers all-windows-failed scenarios, general WFA orchestration errors
    - Update the module-level `__all__` list to include `WalkForwardError` (maintain alphabetical order)
    - _Requirements: Req 15.1_
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Create empty test file `tests/unit/backtest/test_walk_forward.py`
    - Empty test module to establish test infrastructure for Walk-Forward Analysis
    - Add module docstring: `"""Unit and property tests for Walk-Forward Analysis (Feature 9.4, BT-08)."""`
    - _Requirements: N/A (test infrastructure)_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_walk_forward"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all tests pass: `ruff check src/core/errors.py` and verify zero violations.

- [x] 3. Layer 1 — Pydantic result models, NaN validator, and JSON encoder
  - [x] 3.1 Create `src/backtest/walk_forward.py` with module constants, `_nan_to_none()` helper, `_NumpyJSONEncoder`, `_nan_safe_json()`, and `WindowResult` model
    - Create `src/backtest/walk_forward.py` module with module docstring
    - Define `__all__` exporting: `ParameterDrift`, `WalkForwardAnalyzer`, `WalkForwardResult`, `WindowResult`
    - Define module-level constants: `_STRATEGY_NAME_PATTERN`, `_SYMBOL_PATTERN`, `_VALID_BAR_SIZES`, `_VALID_MODES`, `_VALID_SEC_TYPES`, `_MIN_IS_BARS`, `_MIN_OOS_BARS`, `_MIN_WINDOWS`, `_DOMAIN`
    - Implement `_nan_to_none(v: object) -> object` — converts `float('nan')` and `float('inf')` to `None`
    - Implement `_NumpyJSONEncoder(json.JSONEncoder)` handling numpy types (`np.integer`, `np.floating`, `np.bool_`, `np.ndarray`) and NaN/Inf → `null`, following the MonteCarloSimulator pattern exactly
    - Implement module-level `_nan_safe_json(obj: object) -> str` wrapping `json.dumps(obj, cls=_NumpyJSONEncoder)`
    - Implement `WindowResult(BaseModel)` with `model_config = {"frozen": True}`: `window_index: int = Field(ge=0)`, `is_start: int = Field(ge=0)`, `is_end: int = Field(gt=0)`, `oos_start: int = Field(ge=0)`, `oos_end: int = Field(gt=0)`, `optimal_params: dict[str, float] | None = None`, `is_metrics: dict[str, float | None]`, `oos_metrics: dict[str, float | None]`, `status: str`, `error_message: str | None = None`
    - Set up `logger = logging.getLogger(__name__)` at module level
    - _Requirements: Req 4.3, 9.5, 15.5_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement `ParameterDrift` model in `src/backtest/walk_forward.py`
    - Implement `ParameterDrift(BaseModel)` with `model_config = {"frozen": True}`: `param_name: str`, `values: list[float]`, `std_dev: float | None = None`, `max_change: float | None = None`, `drift_coefficient: float | None = None`
    - Add `@field_validator("std_dev", "max_change", "drift_coefficient", mode="before")` calling `_nan_to_none()`
    - _Requirements: Req 6.2, 6.3_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Implement `WalkForwardResult` model in `src/backtest/walk_forward.py`
    - Implement `WalkForwardResult(BaseModel)` with `model_config = {"frozen": True}` and all fields per the design: `wfa_id`, `strategy_name` (with pattern + length constraints), `symbol` (with pattern), `bar_size`, `sec_type`, `mode`, `is_bars` (ge=50), `oos_bars` (ge=10), `n_windows_completed` (ge=0), `optimization_metric`, `wfe: float | None`, `wfe_passed: bool`, `wfe_interpretation: str`, `wfe_threshold: float` (ge=0.0, le=10.0), `overall_parameter_stability: float | None`, `per_window_results: list[WindowResult]`, `parameter_drift: dict[str, ParameterDrift]`, `aggregate_oos_metrics`, `oos_mean_metrics`, `oos_std_metrics`, `combined_oos_equity_curve: list[float]`, `sensitivity_result: SensitivityResult | None`, `report_markdown: str | None`, `persisted: bool`, `data_start: str`, `data_end: str`, `started_at: str`, `completed_at: str`, `duration_seconds: float`
    - Add `@field_validator("wfe", "overall_parameter_stability", mode="before")` for NaN-to-None
    - Add `@field_validator("aggregate_oos_metrics", "oos_mean_metrics", "oos_std_metrics", mode="before")` for nested NaN-to-None coercion in dicts
    - _Requirements: Req 5.1–5.4, 6.3, 6.4, 7.3, 13.2_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.4 Write property tests for NaN conversion and JSON round-trip (model invariants)
    - **Property 13 (partial — model determinism)**: For any valid `WalkForwardResult` instance constructed with NaN fields, NaN values in `wfe`, `overall_parameter_stability`, and nested metric dicts are stored as `None`. Verify `model_dump_json()` → `model_validate_json()` round-trip produces equal model
    - **Validates: Requirements 9.5, 13.2**
    - Test `ParameterDrift` NaN/Inf → None for `std_dev`, `max_change`, `drift_coefficient`
    - Test `WalkForwardResult` frozen immutability (mutation raises error)
    - Use Hypothesis strategies for generating random valid model instances
    - _Requirements: Req 9.5, 13.2_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: Tasks 3.1, 3.2, 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_walk_forward.py -v -k "property_13 or test_nan_to_none or test_json_round_trip"`
    - **Estimated Complexity**: Medium

  - [x]* 3.5 Write unit tests for model construction, validation, and frozen immutability
    - Test `WindowResult` valid construction with all status values (`"completed"`, `"no_valid_params"`, `"oos_too_short"`, `"error"`)
    - Test `WindowResult` frozen (mutation raises error)
    - Test `ParameterDrift` valid construction, NaN/Inf → None for each nullable field, valid floats pass through
    - Test `WalkForwardResult` valid construction with all required fields
    - Test `WalkForwardResult` strategy_name pattern validation rejects invalid names (uppercase, special chars, >64 chars)
    - Test `WalkForwardResult` symbol pattern validation rejects invalid symbols (lowercase, spaces)
    - Test `WalkForwardResult` wfe_threshold range validation (ge=0.0, le=10.0)
    - Test `WalkForwardResult` is_bars minimum (ge=50) and oos_bars minimum (ge=10)
    - Test `_NumpyJSONEncoder` handles np.int64, np.float64, np.bool_, np.ndarray, NaN → null, Inf → null
    - Test `_nan_safe_json()` wrapper produces valid JSON strings
    - _Requirements: Req 4.3, 5.3, 6.3, 9.5, 13.2, 13.5_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: Tasks 3.1, 3.2, 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_walk_forward.py -v -k "not property"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/backtest/walk_forward.py` & `pytest tests/unit/backtest/test_walk_forward.py -v` and verify 100% pass rate.

- [x] 5. Checkpoint — Models, NaN validator, and JSON encoder complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_walk_forward.py -v`

- [x] 6. Layer 2 — Core computation methods (pure functions)
  - [x] 6.1 Implement `WalkForwardAnalyzer.__init__()` and `_validate_inputs()` in `src/backtest/walk_forward.py`
    - Constructor accepts: `system_config: SystemConfig`, `registry_db_path: Path | None = None`, `output_dir: Path | None = None`, `sensitivity_analyzer: SensitivityAnalyzer | None = None`
    - Store all as instance attributes; build `MetricsCalculator` internally from `system_config`
    - `VectorbtAdapter` is NOT constructed in the constructor — it is built inside `run()` via `_build_adapter(sec_type)` because it needs the `sec_type` parameter for cost profile selection
    - Implement `_validate_inputs()` as a `@staticmethod` accepting all input parameters per design signature
    - Validation sequence: strategy_name pattern (`[a-z][a-z0-9_]{0,63}`), symbol pattern (`[A-Z0-9._]+`), mode in `{"rolling", "anchored"}`, `optimization_metric` in `METRIC_REGISTRY`, `wfe_threshold` in [0.0, 10.0] (WARNING if > 2.0), `parameter_space` attribute exists and is `ParameterSpace` instance, `parameters` dict non-empty, `run_sensitivity=True` requires non-None `sensitivity_analyzer`, non-finite numeric parameters rejected (NaN/Inf), conflicting partitioning modes detected, missing partitioning mode detected, mode (a) with only one of `is_bars`/`oos_bars` rejected, `start_date > end_date` rejected
    - _Requirements: Req 1.5, 1.6, 1.7, 2.1, 3.1, 3.2, 3.5, 3.9, 5.3, 5.5, 8.6, 13.5, 14.6, NFR-6_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: High

  - [x] 6.2 Implement `_resolve_partitioning()` in `src/backtest/walk_forward.py`
    - `@staticmethod` accepting `total_bars`, `is_bars`, `oos_bars`, `n_windows`, `is_ratio`, `oos_ratio`
    - Returns `tuple[int, int, int]` — `(is_bars, oos_bars, n_windows)` all concrete integers
    - Mode (a) fixed bar counts: `n_windows = floor((total_bars - is_bars) / oos_bars)`, validate `is_bars + oos_bars <= total_bars`
    - Mode (b) fixed window count: `oos_bars = floor(total_bars / n_windows * oos_ratio)`, `is_bars = floor(total_bars / n_windows * (1.0 - oos_ratio))`, validate `n_windows >= 2`, validate `oos_ratio` in (0.0, 1.0) exclusive
    - Mode (c) ratio-based: four-step deterministic sequence per Req 1 AC 4 — `n_est = max(2, floor(1.0 / oos_ratio))`, compute `is_bars` and `oos_bars`, compute `effective_total`, compute `n_windows = floor((effective_total - is_bars) / oos_bars)`. Validate `is_ratio + oos_ratio <= 1.0`
    - Post-computation validation: `n_windows >= 2`, `is_bars >= 50`, `oos_bars >= 10`
    - Raise `ValueError` with descriptive messages for each failure condition
    - _Requirements: Req 1.2, 1.3, 1.4, 1.5, 1.6, 1.7_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: High

  - [x] 6.3 Implement `_build_window_bounds()` and `_df_to_price_dict()` in `src/backtest/walk_forward.py`
    - `_build_window_bounds()` as `@staticmethod` accepting `step`, `is_bars`, `oos_bars`, `mode`
    - Returns `tuple[int, int, int, int]` — `(is_start, is_end, oos_start, oos_end)` as half-open intervals
    - Rolling: `is_start = step * oos_bars`, `is_end = step * oos_bars + is_bars`, `oos_start = is_end`, `oos_end = is_end + oos_bars`
    - Anchored: `is_start = 0`, `is_end = is_bars + step * oos_bars`, `oos_start = is_end`, `oos_end = is_end + oos_bars`
    - `_df_to_price_dict()` as `@staticmethod` accepting `df: pd.DataFrame`, returns `dict[str, NDArray[np.float64]]`
    - Extracts only OHLCV columns (ignores `synthetic` if present), matching `SweepEngine._df_to_price_dict()` pattern exactly
    - _Requirements: Req 2.2, 2.3, 2.4, 14.5_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Medium

  - [x] 6.4 Implement `_build_adapter()` in `src/backtest/walk_forward.py`
    - Instance method accepting `sec_type: str`, returns `VectorbtAdapter`
    - Constructs `VectorbtAdapter` with transaction costs and slippage derived from `SystemConfig.backtest` matching `SweepEngine`'s cost configuration logic
    - Selects cost profile based on `sec_type` (equities, futures, options, fx)
    - _Requirements: Req 3.4, 3.7_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Medium

  - [x] 6.5 Implement `_compute_wfe()` in `src/backtest/walk_forward.py`
    - `@staticmethod` accepting `per_window_results: list[WindowResult]`, `optimization_metric: str`, `wfe_threshold: float`
    - Returns `tuple[float | None, bool, str]` — `(wfe_value, wfe_passed, wfe_interpretation)`
    - WFE = `mean(OOS_values) / mean(IS_values)` on the optimization_metric across completed windows
    - Exclude windows with status `"no_valid_params"` or `"oos_too_short"` from computation
    - Exclude individual NaN/Inf values before averaging
    - If `mean(IS)` is zero, NaN, or infinite → set WFE to NaN, log WARNING
    - `wfe_passed = True` iff `WFE >= wfe_threshold` and WFE is not NaN
    - Interpretation bands: `"strong"` for WFE >= 0.8, `"acceptable"` for WFE in [threshold, 0.8), `"weak"` for WFE in [0.0, threshold), `"negative"` for WFE < 0.0, `"indeterminate"` when WFE is NaN
    - `wfe_value` is `None` when NaN
    - _Requirements: Req 5.1, 5.2, 5.3, 5.4_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 3.1 must be complete (uses `WindowResult`)
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Medium

  - [x] 6.6 Implement `_compute_parameter_drift()` in `src/backtest/walk_forward.py`
    - `@staticmethod` accepting `per_window_results: list[WindowResult]`, `param_names: list[str]`
    - Returns `tuple[dict[str, ParameterDrift], float | None]` — `(drift_dict, overall_parameter_stability)`
    - Per-parameter metrics: `std_dev` = population std (ddof=0), `max_change` = max absolute diff between consecutive values (0.0 for length < 2), `drift_coefficient` = `std_dev / abs(mean)` when `abs(mean) > 1e-10` else NaN
    - Collect optimal values only from completed windows (exclude `"no_valid_params"` and `"oos_too_short"`)
    - Empty parameter sequence → all drift metrics NaN
    - `overall_parameter_stability` = `1.0 - mean(clamp(drift_coeff, 0.0, 1.0))` across parameters with finite drift_coefficients. All NaN → `None`
    - _Requirements: Req 6.1, 6.2, 6.3, 6.4_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 3.2 must be complete (uses `ParameterDrift`)
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Medium

  - [x] 6.7 Implement `_build_combined_oos_curve()` in `src/backtest/walk_forward.py`
    - `@staticmethod` accepting `per_window_results: list[WindowResult]`
    - Returns `tuple[list[float], list[float]]` — `(combined_equity_list, concatenated_trade_pnls)`
    - Chain OOS equity curves multiplicatively: each subsequent curve scaled by `previous_final / current_initial` so it starts where the previous ended
    - First window's curve included unscaled
    - Only include completed windows
    - Combined curve length equals sum of individual curve lengths
    - _Requirements: Req 7.1_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 3.1 must be complete (uses `WindowResult`)
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Medium

  - [x]* 6.8 Write property tests for Properties 1–6 (partitioning, bounds, non-overlap, WFE, drift, chaining)
    - **Property 1: Mode (a) window count formula** — for any valid total_bars (≥ 120), is_bars (≥ 50), oos_bars (≥ 10) where `is_bars + oos_bars ≤ total_bars` and `floor((total_bars - is_bars) / oos_bars) ≥ 2`, the resolved window count equals `floor((total_bars - is_bars) / oos_bars)`
    - **Validates: Requirements 1.2**
    - **Property 2: Mode (b) IS/OOS derivation formula** — for any valid total_bars (≥ 120), n_windows (≥ 2), oos_ratio in (0.0, 1.0), the computed OOS bar count equals `floor(total_bars / n_windows * oos_ratio)` and IS bar count equals `floor(total_bars / n_windows * (1.0 - oos_ratio))`, provided both meet minimums
    - **Validates: Requirements 1.3**
    - **Property 3: Mode (c) ratio-based derivation** — for any valid total_bars (≥ 120), is_ratio in (0.0, 1.0), oos_ratio in (0.0, 1.0) where `is_ratio + oos_ratio ≤ 1.0`, the resolved (is_bars, oos_bars, n_windows) follow the four-step deterministic sequence, and the resulting window count is at least 2 with IS ≥ 50 and OOS ≥ 10
    - **Validates: Requirements 1.4**
    - **Property 4: Partitioning validation — conflicting modes and minimums** — for any combination of partitioning inputs where more than one mode is detected, or no mode is detected, or computed windows < 2, or IS < 50 or OOS < 10, or a numeric parameter is NaN/Inf, the resolver raises `ValueError`
    - **Validates: Requirements 1.5, 1.6, 1.7, NFR-6**
    - **Property 5: Window bounds correctness** — for any valid (step, is_bars, oos_bars, mode), the computed bounds satisfy the rolling/anchored formulas per design
    - **Validates: Requirements 2.2, 2.3**
    - **Property 6: Window non-overlap and adjacency** — for any sequence of window steps, `is_end == oos_start` within each step, and across consecutive steps there are no gaps or overlaps in OOS coverage
    - **Validates: Requirements 2.4**
    - Use Hypothesis `st.integers()`, `st.floats()` for generating random partitioning inputs
    - Minimum 100 examples per property via `@settings(max_examples=100)`
    - _Requirements: Req 1.2–1.7, 2.2–2.4, NFR-6_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: Tasks 6.2, 6.3, 6.5, 6.6, 6.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_walk_forward.py -v -k "property_1 or property_2 or property_3 or property_4 or property_5 or property_6"`
    - **Estimated Complexity**: High

  - [x]* 6.9 Write unit tests for validation, partitioning, bounds, and pure computation edge cases
    - Test `_validate_inputs()`: invalid strategy name (uppercase, >64 chars, special chars) → ValueError
    - Test `_validate_inputs()`: invalid symbol (lowercase, spaces) → ValueError
    - Test `_validate_inputs()`: invalid mode (not "rolling"/"anchored") → ValueError
    - Test `_validate_inputs()`: `optimization_metric` not in METRIC_REGISTRY → ValueError listing valid keys
    - Test `_validate_inputs()`: `wfe_threshold` outside [0.0, 10.0] → ValueError
    - Test `_validate_inputs()`: `wfe_threshold` > 2.0 → accepted with WARNING logged
    - Test `_validate_inputs()`: missing `parameter_space` attribute → ValueError
    - Test `_validate_inputs()`: empty `parameters` dict (zero params) → ValueError
    - Test `_validate_inputs()`: `run_sensitivity=True` with `sensitivity_analyzer=None` → ValueError
    - Test `_validate_inputs()`: NaN/Inf in numeric parameters → ValueError
    - Test `_validate_inputs()`: conflicting partitioning modes → ValueError identifying conflicting params
    - Test `_validate_inputs()`: no partitioning mode specified → ValueError listing available modes
    - Test `_validate_inputs()`: mode (a) with only `is_bars` (no `oos_bars`) → ValueError
    - Test `_validate_inputs()`: `start_date > end_date` → ValueError
    - Test `_resolve_partitioning()`: mode (a) basic case with known inputs → correct (is_bars, oos_bars, n_windows)
    - Test `_resolve_partitioning()`: mode (a) `is_bars + oos_bars > total_bars` → ValueError
    - Test `_resolve_partitioning()`: mode (b) basic case → correct derivation
    - Test `_resolve_partitioning()`: mode (b) `n_windows < 2` → ValueError
    - Test `_resolve_partitioning()`: mode (c) basic case → correct four-step derivation
    - Test `_resolve_partitioning()`: mode (c) `is_ratio + oos_ratio > 1.0` → ValueError
    - Test `_resolve_partitioning()`: computed `is_bars < 50` or `oos_bars < 10` → ValueError
    - Test `_resolve_partitioning()`: computed `n_windows < 2` → ValueError
    - Test `_resolve_partitioning()`: data has exactly `is_bars + oos_bars` rows (1 window) → ValueError
    - Test `_build_window_bounds()`: rolling mode step 0, 1, 2 → correct indices
    - Test `_build_window_bounds()`: anchored mode step 0, 1, 2 → correct IS growth
    - Test `_df_to_price_dict()`: DataFrame with synthetic column → dict has only OHLCV keys
    - Test `_df_to_price_dict()`: DataFrame without synthetic column → dict has OHLCV keys
    - Test `_compute_wfe()`: all completed windows with known IS/OOS values → correct WFE
    - Test `_compute_wfe()`: zero IS mean → WFE is None with WARNING
    - Test `_compute_wfe()`: all-NaN OOS values → WFE is None, interpretation "indeterminate"
    - Test `_compute_wfe()`: WFE >= 0.8 → "strong", [threshold, 0.8) → "acceptable", [0, threshold) → "weak", < 0 → "negative"
    - Test `_compute_wfe()`: no completed windows → WFE is None
    - Test `_compute_parameter_drift()`: known parameter sequences → correct std_dev, max_change, drift_coefficient
    - Test `_compute_parameter_drift()`: single completed window → max_change = 0.0
    - Test `_compute_parameter_drift()`: zero completed windows → all NaN
    - Test `_compute_parameter_drift()`: parameter mean near zero (< 1e-10) → drift_coefficient NaN
    - Test `_compute_parameter_drift()`: overall_parameter_stability calculation with mixed drift coefficients
    - Test `_build_combined_oos_curve()`: two windows → multiplicative chaining continuity
    - Test `_build_combined_oos_curve()`: no completed windows → empty lists
    - Test `_build_adapter()`: with SystemConfig containing equities cost profile (sec_type="STK") → VectorbtAdapter constructed with correct `slippage_bps`, `commission_rate`, `commission_minimum`, `commission_maximum_pct` matching the equities config
    - Test `_build_adapter()`: with sec_type="FUT" → selects futures cost profile
    - Test `_build_adapter()`: with unknown sec_type (e.g., "CRYPTO") → defaults to equities cost profile (matching `SweepEngine._sec_type_to_cost_key()` fallback behavior)
    - Test `_resolve_partitioning()`: mode (c) holdout case with `is_ratio=0.50, oos_ratio=0.20` (sum=0.70) → `effective_total = floor(total_bars * 0.70)`, windows computed from first `effective_total` bars only, trailing 30% excluded from windowing
    - _Requirements: Req 1.2–1.7, 2.2–2.4, 3.2, 3.4, 3.5, 3.7, 3.9, 5.1–5.4, 6.1–6.4, 7.1, 8.6, 13.5, 14.6, NFR-6_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: Tasks 6.1–6.7 must be complete (6.4 explicitly required for `_build_adapter()`)
    - **Testing Criteria**: `pytest tests/unit/backtest/test_walk_forward.py -v -k "not property"`
    - **Estimated Complexity**: High

- [x] 7. Verify Layer 2
  - Ensure all tests pass: `ruff check src/backtest/walk_forward.py` & `pytest tests/unit/backtest/test_walk_forward.py -v` and verify 100% pass rate.

- [x] 8. Checkpoint — Pure computation methods complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_walk_forward.py -v`

- [x] 9. Layer 3 — Per-window sweep and OOS orchestration
  - [x] 9.1 Implement `_run_is_sweep()` in `src/backtest/walk_forward.py`
    - Instance method accepting `adapter: VectorbtAdapter`, `price_dict: dict[str, NDArray[np.float64]]`, `param_grid: list[dict[str, float]]`, `parameter_space: ParameterSpace`, `optimization_metric: str`, `bar_duration_minutes: float`
    - Returns `tuple[dict[str, float] | None, dict[str, float]]` — `(best_params, is_metrics)`
    - Calls `adapter.execute_vectorized()` with IS data and full param_grid
    - Computes metrics for all combinations via `MetricsCalculator.compute_all()` per combination
    - Selects best combination by `optimization_metric` respecting `METRIC_POLARITY`: highest for "positive", lowest for "negative"
    - Excludes NaN values from selection; ties resolve to lowest grid index
    - Returns `(None, {})` if no combination produces a finite optimization metric value
    - _Requirements: Req 3.3, 3.4, 3.5, 3.6, 3.7, 3.8_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Tasks 6.1, 6.4 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: High

  - [x] 9.2 Implement `_run_oos_test()` in `src/backtest/walk_forward.py`
    - Instance method accepting `adapter: VectorbtAdapter`, `price_dict: dict[str, NDArray[np.float64]]`, `best_params: dict[str, float]`, `parameter_space: ParameterSpace`, `bar_duration_minutes: float`
    - Returns `tuple[dict[str, float], NDArray[np.float64], NDArray[np.float64]]` — `(oos_metrics, equity_curve, trade_pnls)`
    - Calls `adapter.execute_vectorized()` with OOS data and single-entry `param_grid` containing the optimal parameters
    - Computes full metrics on OOS equity curve and trade PnLs via `MetricsCalculator.compute_all()`
    - Uses same `bar_duration_minutes` as IS sweep for consistency
    - _Requirements: Req 4.1, 4.2, 4.4_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.3 Write property tests for Properties 7 and 11 (polarity selection, single-window failure)
    - **Property 7: Best parameter selection respects polarity** — for any set of per-combination metric values and a given optimization_metric with known polarity, the selected best combination has the highest value for "positive" polarity or lowest for "negative" polarity, excluding NaN. Ties resolve to lowest grid index.
    - **Validates: Requirements 3.5**
    - **Property 11: Single window failure does not abort run** — for any WFA configuration with N ≥ 3 windows, if exactly one window step raises an exception during IS/OOS processing, the run completes with N-1 window results (the failed window marked `status="error"`) and does not raise `WalkForwardError`.
    - **Validates: Requirements 15.2**
    - Use mock `VectorbtAdapter` returning synthetic equity curves to control per-window outcomes
    - _Requirements: Req 3.5, 15.2_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: Tasks 9.1, 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_walk_forward.py -v -k "property_7 or property_11"`
    - **Estimated Complexity**: High

  - [x]* 9.4 Write unit tests for IS sweep and OOS test with mocked VectorbtAdapter
    - Test `_run_is_sweep()`: mock adapter returns 3-combination equity curves → selects best by Sharpe (positive polarity)
    - Test `_run_is_sweep()`: mock adapter returns 3-combination where best is by max_drawdown (negative polarity — lowest wins)
    - Test `_run_is_sweep()`: all-NaN metrics for optimization_metric → returns `(None, {})`
    - Test `_run_is_sweep()`: two combinations tie on optimization_metric → selects lowest grid index
    - Test `_run_oos_test()`: mock adapter returns single-combination results → correct metrics and equity curve
    - Test `_run_oos_test()`: verifies single-entry param_grid passed to adapter
    - Test per-window exception handling: mock adapter raises on one window → window marked `status="error"`, run continues
    - Test OOS skip when OOS bars < `min_warmup_bars` → window marked `"oos_too_short"`
    - _Requirements: Req 3.3–3.8, 4.1–4.5, 15.2_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: Tasks 9.1, 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_walk_forward.py -v -k "test_is_sweep or test_oos_test or test_window_error or test_oos_skip"`
    - **Estimated Complexity**: High

- [x] 10. Verify Layer 3
  - Ensure all tests pass: `ruff check src/backtest/walk_forward.py` & `pytest tests/unit/backtest/test_walk_forward.py -v` and verify 100% pass rate.

- [x] 11. Layer 4 — Main `run()` orchestration loop
  - [x] 11.1 Implement `run()` method in `src/backtest/walk_forward.py`
    - Full parameter list per design: `strategy_class`, `price_data`, `symbol`, `bar_size`, `sec_type`, `mode`, `is_bars`, `oos_bars`, `n_windows`, `is_ratio`, `oos_ratio`, `optimization_metric`, `wfe_threshold`, `max_grid_size`, `run_sensitivity`, `export_json`, `generate_report`, `start_date`, `end_date`
    - Call `_validate_inputs()` first
    - Extract `strategy_name` from `strategy_class.name` (property access)
    - Apply `start_date`/`end_date` filtering on DataFrame
    - Validate filtered DataFrame has enough rows
    - Call `_resolve_partitioning()` to get concrete (is_bars, oos_bars, n_windows)
    - Log WARNING for unused trailing bars if `(total_bars - is_bars) % oos_bars > 0`
    - Build parameter grid once via `build_param_grid(parameter_space, max_grid_size)`
    - Build adapter once via `_build_adapter(sec_type)`
    - Compute `bar_duration_minutes` from `BAR_SIZE_MINUTES`
    - Main window loop: for each step, call `_build_window_bounds()`, slice price data, call `_run_is_sweep()`, if valid params call `_run_oos_test()`, accumulate `WindowResult`
    - Handle per-window exceptions: mark `status="error"`, log ERROR, continue
    - Handle `status="no_valid_params"` (IS all-NaN): log WARNING, continue
    - Handle `status="oos_too_short"` (OOS bars < min_warmup_bars): log WARNING, continue
    - After loop: if zero completed windows → raise `WalkForwardError`
    - If < 2 completed windows → set aggregate OOS metrics to NaN, log WARNING
    - Call `_compute_wfe()`, `_compute_parameter_drift()`, `_build_combined_oos_curve()`
    - Compute aggregate OOS metrics via `MetricsCalculator.compute_all()` on combined curve
    - Compute per-window OOS metric mean and std for each metric key
    - Optional sensitivity pass: determine most-frequent parameter combination, invoke `SensitivityAnalyzer.analyze()`, catch exceptions non-fatally
    - Log INFO at start and end of each window step and overall run
    - Use `extra={"domain": "[SYSTEM.DATA]"}` for all log messages
    - Build and return `WalkForwardResult` (persistence, export, report handled in Layer 5 wiring)
    - _Requirements: Req 1.1–1.7, 2.1–2.6, 3.1–3.9, 4.1–4.5, 5.1–5.5, 6.1–6.4, 7.1–7.4, 8.1–8.6, 13.1, 14.1–14.6, 15.1–15.5, NFR-1, NFR-2, NFR-3, NFR-4_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Tasks 6.1–6.7, 9.1, 9.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: High

  - [x]* 11.2 Write property tests for Properties 8–10, 12, 13 (WFE formula, drift, chaining, report, determinism)
    - **Property 8: WFE formula and interpretation bands** — for any set of completed window results with finite IS/OOS metric values, WFE equals `mean(OOS_values) / mean(IS_values)`, and interpretation matches the band thresholds. `wfe_passed` is True iff WFE >= threshold and not NaN.
    - **Validates: Requirements 5.1, 5.2, 5.3, 5.4**
    - **Property 9: Parameter drift computation** — for any sequence of per-window optimal parameter values, `std_dev` equals population std (ddof=0), `max_change` equals max absolute diff between consecutive values, `drift_coefficient` equals `std_dev / abs(mean)` when `abs(mean) > 1e-10`. `overall_parameter_stability` equals `1.0 - mean(clamp(drift_coeff, 0, 1))`.
    - **Validates: Requirements 6.2, 6.4**
    - **Property 10: OOS equity curve multiplicative chaining continuity** — for any sequence of per-window OOS equity curves, the combined curve starts unscaled and each subsequent curve starts where the previous ended (within floating-point tolerance). Combined length equals sum of individual lengths.
    - **Validates: Requirements 7.1**
    - **Property 12: Markdown report contains required sections** — for any `WalkForwardResult` with at least one completed window and `generate_report=True`, the report contains: summary header with strategy name and WFE, per-window table, parameter drift table, aggregate OOS metrics, WFE interpretation. NaN → `"N/A"`.
    - **Validates: Requirements 11.1**
    - **Property 13: Deterministic output** — for identical inputs, two consecutive `run()` invocations produce `WalkForwardResult` objects with identical `wfe`, `wfe_passed`, `per_window_results` (all fields except timing), `parameter_drift`, `aggregate_oos_metrics`, `combined_oos_equity_curve`.
    - **Validates: NFR-3**
    - Use mock `VectorbtAdapter` and `MetricsCalculator` to control outputs deterministically
    - Minimum 100 examples per property via `@settings(max_examples=100)` where applicable
    - _Requirements: Req 5.1–5.4, 6.2, 6.4, 7.1, 11.1, NFR-3_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_walk_forward.py -v -k "property_8 or property_9 or property_10 or property_12 or property_13"`
    - **Estimated Complexity**: High

  - [x]* 11.3 Write unit tests for `run()` orchestration with mocked dependencies
    - Test full `run()` with 3-window mock: verifies window iteration, WFE computation, parameter drift, combined OOS curve
    - Test `run()` with all windows failing → raises `WalkForwardError` with summary of per-window errors
    - Test `run()` with one window `"no_valid_params"` + two completed → WFE excludes failed window
    - Test `run()` with one window `"oos_too_short"` → skips OOS, included in output
    - Test `run()` with `start_date`/`end_date` filtering → DataFrame sliced before partitioning
    - Test `run()` with `mode="anchored"` → IS windows grow correctly
    - Test `run()` with < 2 completed windows → aggregate metrics NaN, WARNING logged
    - Test `run()` with `run_sensitivity=True` and mocked `SensitivityAnalyzer` → result includes `SensitivityResult`
    - Test `run()` with `run_sensitivity=True` and `SensitivityAnalyzer.analyze()` raises → `sensitivity_result=None`, WARNING logged
    - Test `run()` with `generate_report=False` → `report_markdown=None`
    - Test sensitivity: most-frequent parameter selection — ties resolved to latest window
    - Test sensitivity: no single combination appears twice → uses last completed window's params
    - Test sensitivity: zero completed windows → sensitivity skipped
    - Test trailing bars WARNING when `(total_bars - is_bars) % oos_bars > 0`
    - Test INFO logging at start/end of each window step and overall run
    - Test `run()` with `run_sensitivity=True` and a dynamically-defined strategy class (created via `type()` constructor with no source file) → `inspect.getfile()` raises `TypeError` → sensitivity pass skipped, `sensitivity_result=None`, WARNING logged, WFA result still returned successfully
    - _Requirements: Req 1.1–1.7, 2.1–2.6, 3.1–3.9, 4.1–4.5, 5.1–5.5, 7.1–7.4, 8.1–8.6, 15.1–15.5_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_walk_forward.py -v -k "test_run"`
    - **Estimated Complexity**: High

- [x] 12. Verify Layer 4
  - Ensure all tests pass: `ruff check src/backtest/walk_forward.py` & `pytest tests/unit/backtest/test_walk_forward.py -v` and verify 100% pass rate.

- [x] 13. Checkpoint — Core orchestration complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_walk_forward.py -v`

- [x] 14. Layer 5 — Persistence, JSON export, and Markdown report
  - [x] 14.1 Implement `_persist_result()` method in `src/backtest/walk_forward.py`
    - Create `walk_forward_results` table via `CREATE TABLE IF NOT EXISTS` with schema per design: `wfa_id` (TEXT PRIMARY KEY), `strategy_name`, `symbol`, `bar_size`, `sec_type`, `mode`, `is_bars`, `oos_bars`, `n_windows`, `optimization_metric`, `wfe`, `wfe_passed`, `wfe_threshold`, `overall_parameter_stability`, `aggregate_oos_metrics_json`, `per_window_detail_json`, `parameter_drift_json`, `sensitivity_result_json`, `config_snapshot_json`, `data_start`, `data_end`, `started_at`, `completed_at`, `duration_seconds`
    - Create index: `CREATE INDEX IF NOT EXISTS idx_wfa_strategy ON walk_forward_results(strategy_name)`
    - INSERT result within a single SQLite transaction using `with conn:` context manager
    - ALL dynamic values use `?` parameterized queries — no string formatting
    - JSON columns serialized via `_nan_safe_json()` using `_NumpyJSONEncoder`
    - NaN/Inf stored as SQL NULL for `wfe` and `overall_parameter_stability` columns
    - `config_snapshot_json` per design: slippage_bps, commission_rate, commission_minimum, commission_maximum_pct, sec_type, optimization_metric, wfe_threshold, mode, max_grid_size
    - On success: return `True`
    - On `sqlite3.Error`: log ERROR with `[SYSTEM.DATA]` domain, return `False`
    - Close connection in `finally` block
    - _Requirements: Req 9.1, 9.2, 9.3, 9.4, 9.5_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Medium

  - [x] 14.2 Implement `_export_json()` method in `src/backtest/walk_forward.py`
    - Writes full result model as UTF-8 encoded JSON to `research/walk_forward/{strategy_name}/{symbol}/{wfa_id}.json`
    - Creates directories via `pathlib.Path.mkdir(parents=True, exist_ok=True)`
    - Uses `_NumpyJSONEncoder` for NaN/Inf → null serialization
    - On filesystem error: log WARNING with `[SYSTEM.DATA]` domain, do not raise
    - _Requirements: Req 10.1, 10.2, 10.3, 10.4_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Low

  - [x] 14.3 Implement `_generate_report()` static method in `src/backtest/walk_forward.py`
    - `@staticmethod` accepting `result: WalkForwardResult`, returns `str` (Markdown report)
    - Sections: (a) summary header with strategy name, symbol, bar size, mode, window config, WFE, parameter stability, (b) per-window table: Window #, IS Bars, OOS Bars, Optimal Params (JSON-serialized, truncated to 60 chars with trailing `…`), IS Sharpe, OOS Sharpe, IS [opt_metric], OOS [opt_metric], Status, (c) parameter drift table with std_dev, max_change, drift_coefficient per parameter, (d) aggregate OOS metrics, (e) WFE interpretation text
    - NaN metric values rendered as `"N/A"` in all tables
    - Standard CommonMark only — no CSS, no JS, no HTML tags
    - _Requirements: Req 11.1, 11.2, 11.3_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Medium

  - [x] 14.4 Wire persistence, export, and report into `run()` method tail
    - After `WalkForwardResult` construction: call `_persist_result()` if `registry_db_path` is not None
    - Call `_export_json()` if `export_json=True` and `output_dir` is not None
    - If `generate_report=True`: call `_generate_report()`, set `report_markdown` on result
    - If `export_json=True` and `generate_report=True` and `output_dir` is not None: write report to `research/walk_forward/{strategy_name}/{symbol}/{wfa_id}_report.md`
    - Update `persisted` field on result model
    - Log INFO at completion with total wall-clock time and windows completed
    - Return final `WalkForwardResult`
    - _Requirements: Req 9.1, 9.4, 10.1, 10.2, 11.2, 11.3_
    - **Files Modified**: `src/backtest/walk_forward.py`
    - **Dependencies**: Tasks 14.1, 14.2, 14.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/walk_forward.py`
    - **Estimated Complexity**: Medium

  - [x]* 14.5 Write unit tests for persistence
    - Test successful INSERT with in-memory SQLite → verify row exists with correct fields
    - Test parameterized SQL: inspect all SQL strings for `?` placeholders
    - Test read-only DB path → `persisted=False`, no exception raised
    - Test table creation idempotent (call twice)
    - Test JSON serialization of all TEXT columns (verify valid JSON output with NaN → null)
    - Test NaN stored as SQL NULL for `wfe` and `overall_parameter_stability` columns
    - Test index creation on `strategy_name`
    - _Requirements: Req 9.1–9.5_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: Task 14.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_walk_forward.py -v -k "test_persist"`
    - **Estimated Complexity**: Medium

  - [x]* 14.6 Write unit tests for JSON export and Markdown report generation
    - Test JSON export creates file at correct path with valid JSON content
    - Test JSON export NaN → null serialization
    - Test JSON export directory creation (parents=True)
    - Test JSON export filesystem error → WARNING logged, no exception
    - Test report generation produces Markdown with summary header including strategy name and WFE
    - Test report per-window table has correct number of rows matching completed + failed windows
    - Test report parameter drift table has entries for all parameters
    - Test report NaN metrics rendered as "N/A"
    - Test report optimal params truncated to 60 chars with `…` for long parameter dicts
    - Test report WFE interpretation text matches the band value
    - Test report aggregate OOS metrics section present
    - Test `generate_report=False` → `report_markdown=None`
    - Test `export_json=True` + `generate_report=True` → report file written alongside JSON
    - Test `export_json=False` + `generate_report=True` → report string in model but no file written
    - _Requirements: Req 10.1–10.4, 11.1–11.3_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: Tasks 14.2, 14.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_walk_forward.py -v -k "test_export or test_report"`
    - **Estimated Complexity**: Medium

- [x] 15. Verify Layer 5
  - Ensure all tests pass: `ruff check src/backtest/walk_forward.py` & `pytest tests/unit/backtest/test_walk_forward.py -v` and verify 100% pass rate.

- [x] 16. Checkpoint — Persistence, export, and report complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_walk_forward.py -v`

- [x] 17. Layer 6 — CLI integration and public exports
  - [x] 17.1 Add `_cmd_walk_forward()` handler and parser entries to `src/cli/research/commands.py`
    - Add `walk-forward` subparser with arguments per Req 12: `--strategy` (required), `--symbols` (required, comma-separated, 1–50 symbols), `--bar-size` (required), `--sec-type` (optional, default `"STK"`), `--start` (optional, `YYYYMMDD`), `--end` (optional, `YYYYMMDD`), `--mode` (optional, default `"rolling"`), `--is-bars` (optional), `--oos-bars` (optional), `--n-windows` (optional), `--is-ratio` (optional, float), `--oos-ratio` (optional, float), `--metric` (optional, default `"sharpe"`), `--wfe-threshold` (optional, default `0.5`, float in [0.0, 10.0]), `--run-sensitivity` (optional, flag), `--export-json` (optional, flag)
    - Validate `--strategy` against `[a-z][a-z0-9_]{0,63}` BEFORE any DB/file access — exit code 1 if invalid
    - Validate `--symbols`: split by comma, each against `_SYMBOL_PATTERN`, max 50 — exit code 1 if invalid
    - Validate `--bar-size` in `VALID_BAR_SIZES` — exit code 1 with valid options if invalid
    - Validate `--sec-type` against `_validate_sec_type` — exit code 1 if invalid
    - Validate `--mode` in `{"rolling", "anchored"}` — exit code 1 if invalid
    - Validate `--metric` in `METRIC_REGISTRY` keys — exit code 1 with valid options if invalid
    - Validate `--wfe-threshold` in [0.0, 10.0] — exit code 1 if invalid
    - Validate `--is-bars`, `--oos-bars`, `--n-windows` as positive integers when provided
    - Validate `--is-ratio`, `--oos-ratio` as floats in (0.0, 1.0) exclusive when provided
    - Default partitioning: if none of `--is-bars`/`--oos-bars`, `--n-windows`, `--is-ratio`/`--oos-ratio` provided → default to mode (a) with `is_bars=252`, `oos_bars=63`
    - Resolve strategy class via `load_strategy_class()` from `src/strategy/validation_gate` — exit code 1 if strategy not found
    - Load data from `ParquetStore.read()` per symbol
    - Instantiate `WalkForwardAnalyzer` with dependencies from `SystemConfig`
    - If `--run-sensitivity` flag: construct `SensitivityAnalyzer` and pass to constructor
    - Execute `run()` per symbol sequentially
    - On success per symbol: accumulate results for summary table
    - On `DataNotAvailableError` / `ValueError` / `WalkForwardError` per symbol: log ERROR, skip symbol, continue
    - After all symbols: print summary table showing symbol, n_windows, WFE, WFE interpretation, parameter stability, aggregate OOS Sharpe
    - Final exit code: 0 if at least one symbol succeeded, 1 if all failed
    - Wire handler into dispatcher in `main()` function and `_build_parser()`
    - _Requirements: Req 12.1, 12.2, 12.3, 12.4, 12.5_
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: Task 14.4 must be complete
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: High

  - [x] 17.2 Update `src/backtest/__init__.py` with new public exports
    - Add imports from `src.backtest.walk_forward`: `ParameterDrift`, `WalkForwardAnalyzer`, `WalkForwardResult`, `WindowResult`
    - Add all four names to `__all__` list (maintain alphabetical order)
    - _Requirements: Req 13.3_
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Task 14.4 must be complete
    - **Testing Criteria**: `python -c "from src.backtest import __all__; assert __all__ == sorted(__all__); from src.backtest import WalkForwardAnalyzer, WalkForwardResult, WindowResult, ParameterDrift"`
    - **Estimated Complexity**: Low

  - [x]* 17.3 Write CLI unit tests
    - Test missing `--strategy` → argparse usage error, exit code 2
    - Test missing `--symbols` → argparse usage error, exit code 2
    - Test missing `--bar-size` → argparse usage error, exit code 2
    - Test invalid strategy name pattern → exit code 1
    - Test invalid symbol pattern → exit code 1
    - Test invalid `--bar-size` → exit code 1 with valid options
    - Test invalid `--mode` → exit code 1
    - Test invalid `--metric` → exit code 1 with valid options
    - Test `--wfe-threshold` outside [0.0, 10.0] → exit code 1
    - Test `--is-bars` and `--n-windows` both provided (conflicting modes) → exit code 1
    - Test default partitioning (no partitioning args) → defaults to is_bars=252, oos_bars=63
    - Test `--run-sensitivity` flag constructs SensitivityAnalyzer
    - Test strategy class not found → exit code 1
    - Test one symbol fails, one succeeds → exit code 0
    - Test all symbols fail → exit code 1
    - _Requirements: Req 12.1–12.5_
    - **Files Modified**: `tests/unit/backtest/test_walk_forward.py`
    - **Dependencies**: Task 17.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_walk_forward.py -v -k "test_cli"`
    - **Estimated Complexity**: Medium

  - [x]* 17.4 Write integration test: full WFA flow with fixture data
    - Create synthetic OHLCV DataFrame fixture (known price data, ~500 bars)
    - Create a mock strategy class with `parameter_space` containing 2 parameters (fast_period, slow_period)
    - Invoke `WalkForwardAnalyzer.run()` directly with fixture data (seed for reproducibility), mode="rolling", is_bars=200, oos_bars=50, n_iterations implied by formula
    - Verify: `WalkForwardResult` returned with correct number of windows, WFE computed, parameter drift populated, combined OOS curve non-empty
    - Verify persistence: `walk_forward_results` row exists in temp SQLite DB with correct fields
    - Verify JSON export: file created at expected path with valid JSON content
    - Verify report: Markdown string contains expected sections and correct window count
    - Verify determinism: second call with same inputs produces identical WFE, per_window_results, parameter_drift
    - _Requirements: Req 1.2, 2.2, 5.1, 6.2, 7.1, 9.1, 10.2, 11.1, 13.1, NFR-3_
    - **Files Modified**: `tests/integration/backtest_pipeline/test_walk_forward_integration.py`
    - **Dependencies**: Tasks 17.1, 17.2 must be complete
    - **Testing Criteria**: `pytest tests/integration/backtest_pipeline/test_walk_forward_integration.py -v`
    - **Estimated Complexity**: High

- [x] 18. Verify Layer 6
  - Ensure all tests pass: `ruff check src/backtest/walk_forward.py src/backtest/__init__.py src/cli/research/commands.py` & `pytest tests/unit/backtest/test_walk_forward.py tests/integration/backtest_pipeline/test_walk_forward_integration.py -v` and verify 100% pass rate.

- [x] 19. Final checkpoint — Full lint and test suite
  - Ensure all tests pass: `ruff check src/backtest/ src/core/errors.py src/cli/research/commands.py` & `pytest tests/unit/backtest/test_walk_forward.py tests/integration/backtest_pipeline/test_walk_forward_integration.py -v`
  - Verify all 13 correctness properties pass
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate the 13 universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All logging uses `logging.getLogger(__name__)` with domain extra `{"domain": "[SYSTEM.DATA]"}`
- `WalkForwardAnalyzer` is a plain class — no ABC, no inheritance, no plugin discovery
- `VectorbtAdapter` is constructed inside `run()` (not the constructor) because it needs `sec_type` for cost profile selection
- The parameter grid is built ONCE via `build_param_grid()` and reused across all window steps
- Per-window IS sweep uses `VectorbtAdapter.execute_vectorized()` with the full grid; OOS test uses a single-entry grid
- Best parameter selection respects `METRIC_POLARITY` from `metrics.py` — highest for "positive", lowest for "negative"
- WFE computation excludes windows with `status="no_valid_params"` or `"oos_too_short"` — only completed windows contribute
- Parameter drift uses population standard deviation (ddof=0), not sample std
- OOS equity curves are chained multiplicatively: each subsequent window starts where the previous ended
- Sensitivity pass uses the most-frequently-selected parameter combination across windows; ties resolved to latest window
- ALL SQL uses `?` parameterized queries — no string formatting or concatenation
- SQLite persistence failures are non-fatal: log ERROR, set `persisted=False`, return result
- JSON export failures are non-fatal: log WARNING, skip gracefully
- Sensitivity analysis failures are non-fatal: log WARNING, set `sensitivity_result=None`
- Report generation is a static method producing a Markdown string — no file I/O unless `export_json=True`
- NaN metric values in reports rendered as `"N/A"`; optimal params truncated to 60 chars with `…`
- CLI defaults to mode (a) with `is_bars=252`, `oos_bars=63` when no partitioning args provided (≈1 year IS, 3 months OOS for daily bars)
- CLI processes symbols sequentially; failure for one symbol does not abort remaining symbols
- Follows the same architectural pattern as `MonteCarloSimulator`: frozen Pydantic models, constructor DI, non-fatal persistence, optional JSON export, optional Markdown report

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["3.1"] },
    { "id": 2, "tasks": ["3.2"] },
    { "id": 3, "tasks": ["3.3"] },
    { "id": 4, "tasks": ["3.4", "3.5"] },
    { "id": 5, "tasks": ["6.1"] },
    { "id": 6, "tasks": ["6.2", "6.3", "6.4", "6.5", "6.6", "6.7"] },
    { "id": 7, "tasks": ["6.8", "6.9"] },
    { "id": 8, "tasks": ["9.1"] },
    { "id": 9, "tasks": ["9.2"] },
    { "id": 10, "tasks": ["9.3", "9.4"] },
    { "id": 11, "tasks": ["11.1"] },
    { "id": 12, "tasks": ["11.2", "11.3"] },
    { "id": 13, "tasks": ["14.1", "14.2", "14.3"] },
    { "id": 14, "tasks": ["14.4"] },
    { "id": 15, "tasks": ["14.5", "14.6"] },
    { "id": 16, "tasks": ["17.1", "17.2"] },
    { "id": 17, "tasks": ["17.3"] },
    { "id": 18, "tasks": ["17.4"] }
  ]
}
```

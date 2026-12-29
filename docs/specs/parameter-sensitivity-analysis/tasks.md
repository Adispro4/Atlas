# Implementation Plan: Parameter Sensitivity Analysis (Feature 3.5b)

## Overview

Layer-based implementation of the parameter sensitivity analysis module, building from Pydantic data models (Layer 0) through core NumPy computation functions (Layer 1) to the `SensitivityAnalyzer` orchestrator class (Layer 2) and CLI wiring (Layer 3). Layer 0 defines frozen Pydantic models with NaN/Inf validators (`StabilityScore`, `CliffEdge`, `ParameterCorridor`, `SensitivityResult`). Layer 1 implements grid CSV loading, stability scoring, cliff-edge detection via `np.gradient()`, and corridor identification. Layer 2 assembles the full `SensitivityAnalyzer` class with the `analyze()` entry point, re-run path, heatmap generation, JSON/Markdown result serialization, and multi-metric orchestration. Layer 3 wires the `research.py sensitivity` CLI subcommand and updates `src/backtest/__init__.py` exports. Property-based tests (Hypothesis) validate the 8 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Pydantic data models (no internal dependencies)
  - [x] 1.1 Create `src/backtest/sensitivity.py` with Pydantic result models
    - Create `src/backtest/sensitivity.py` module with module docstring
    - Import `from __future__ import annotations`, `logging`, `pathlib.Path`
    - Import `numpy as np`, `pandas as pd`, `pydantic.BaseModel`, `pydantic.Field`, `pydantic.field_validator`
    - Define `logger = logging.getLogger(__name__)` and `_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}`
    - Implement `StabilityScore(BaseModel)` with `model_config = {"frozen": True}`:
      - Fields: `metric_name: str`, `score: float | None = Field(default=None, ge=0.0, le=1.0)`, `neighborhood_size: int = Field(ge=0)`, `optimal_value: float | None = None`
      - `@field_validator("score", "optimal_value", mode="before")` classmethod `_reject_nan_inf` converting NaN/Inf to None
    - Implement `CliffEdge(BaseModel)` with `model_config = {"frozen": True}`:
      - Fields: `metric_name: str`, `parameter_name: str`, `parameter_value: float`, `gradient_magnitude: float`, `metric_value: float`
      - `@field_validator("gradient_magnitude", "metric_value", "parameter_value", mode="before")` raising `ValueError` on NaN/Inf
    - Implement `ParameterCorridor(BaseModel)` with `model_config = {"frozen": True}`:
      - Fields: `metric_name: str`, `parameter_name: str`, `lower_bound: float`, `upper_bound: float`, `width: float = Field(ge=0.0)`
      - `@field_validator("lower_bound", "upper_bound", "width", mode="before")` raising `ValueError` on NaN/Inf
    - Implement `ProfileDataPoint(BaseModel)` with `model_config = {"frozen": True}`:
      - Fields: `parameter_value: float`, `metric_value: float`, `is_cliff_edge: bool = False`
    - Implement `ParameterProfile(BaseModel)` with `model_config = {"frozen": True}`:
      - Fields: `metric_name: str`, `parameter_name: str`, `data_points: list[ProfileDataPoint]`
    - Implement `SensitivityResult(BaseModel)` with `model_config = {"frozen": True}`:
      - Fields: `strategy_name: str`, `symbol: str`, `bar_size: str`, `sec_type: str`, `analyzed_metrics: list[str]`, `stability_scores: list[StabilityScore]`, `cliff_edges: list[CliffEdge]`, `corridors: list[ParameterCorridor]`, `heatmap_paths: list[str] = Field(default_factory=list)`, `profiles: list[ParameterProfile] = Field(default_factory=list)`, `profile_chart_paths: list[str] = Field(default_factory=list)`, `json_path: str | None = None`, `markdown_path: str | None = None`
    - Ensure NO imports of vectorbt, plotly, or kaleido at module level
    - **Requirement Trace**: Req 9.1, 9.2, 9.3, 9.4, 9.6, 12.2, 12.7
    - **Files Modified**: `src/backtest/sensitivity.py`
    - **Dependencies**: None (pure leaf module)
    - **Testing Criteria**: `ruff check src/backtest/sensitivity.py` passes; `python -c "from src.backtest.sensitivity import StabilityScore, CliffEdge, ParameterCorridor, SensitivityResult; print('OK')"`
    - **Estimated Complexity**: Medium

  - [x]* 1.2 Write property test for NaN/Inf rejection in models (Property 7)
    - **Property 7: NaN/Inf rejection in models**
    - **Validates: Requirements 9.4**
    - For any `float('nan')` or `float('inf')` or `float('-inf')` passed to `StabilityScore.score` or `StabilityScore.optimal_value`, validator converts to None
    - For any NaN/Inf passed to `CliffEdge.gradient_magnitude`, `CliffEdge.metric_value`, `CliffEdge.parameter_value`, validator raises `ValidationError`
    - For any NaN/Inf passed to `ParameterCorridor.lower_bound`, `ParameterCorridor.upper_bound`, `ParameterCorridor.width`, validator raises `ValidationError`
    - Use Hypothesis `sampled_from([float('nan'), float('inf'), float('-inf')])` strategy
    - **Files Modified**: `tests/unit/backtest/test_sensitivity.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sensitivity.py -v -k "property_7"`
    - **Estimated Complexity**: Medium

  - [x]* 1.3 Write property test for JSON round-trip integrity (Property 6)
    - **Property 6: JSON round-trip integrity**
    - **Validates: Requirements 9.5**
    - For any valid `SensitivityResult` instance, serializing via `model_dump_json()` and deserializing via `SensitivityResult.model_validate_json()` produces a model instance equal to the original
    - Use Hypothesis to generate valid SensitivityResult instances with lists of StabilityScore, CliffEdge, ParameterCorridor
    - **Files Modified**: `tests/unit/backtest/test_sensitivity.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sensitivity.py -v -k "property_6"`
    - **Estimated Complexity**: Medium

- [x] 2. Verify Layer 0
  - Ensure all tests pass: `ruff check src/backtest/sensitivity.py` & `pytest tests/unit/backtest/test_sensitivity.py -v` and verify 100% pass rate.

- [x] 3. Layer 1 — Core NumPy computation functions
  - [x] 3.1 Implement `_load_grid_from_csv()` method
    - Implement `SensitivityAnalyzer._load_grid_from_csv(self, strategy_name, symbol, bar_size, sec_type) -> tuple[pd.DataFrame, list[str], list[str]]`
    - Construct expected CSV path: `research/optimized_params/{strategy_name}_{sec_type}/{bar_size}/{symbol}_full_grid.csv`
    - If CSV not found: raise `FileNotFoundError` with expected path and suggestion to run `research.py sweep --verbose`
    - Load CSV via `pd.read_csv(csv_path)`
    - Split columns: columns before first `is_`-prefixed column = param columns; all `is_`-prefixed = metric columns
    - Validate: fewer than 1 param column or 0 metric columns → raise `ValueError` with column counts
    - Exclude rows with NaN/empty/non-numeric in metric columns; log WARNING with excluded row count and total
    - If fewer than 3 valid rows remain: raise `ValueError` with valid row count
    - Return `(dataframe, param_column_names, metric_column_names)`
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 1.5
    - **Files Modified**: `src/backtest/sensitivity.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/sensitivity.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement `_compute_stability()` method
    - Implement `SensitivityAnalyzer._compute_stability(self, grid_values, param_arrays, optimal_idx, metric_name, neighborhood_pct) -> StabilityScore`
    - Get optimal parameter values for each param from `param_arrays` at `optimal_idx`
    - Compute neighborhood mask: for each param, determine bounds using ±`neighborhood_pct`% of optimal value (inclusive bounds); for zero-valued optimal param, use ±1 grid step (adjacent unique values)
    - Count neighborhood points: if fewer than 3, return `StabilityScore` with `score=None` and log WARNING
    - Compute `std_neighborhood = np.std(neighborhood_values, ddof=0)` (population std)
    - Compute `metric_at_optimum = grid_values[optimal_idx]`; if NaN, return `StabilityScore` with `score=None` and log WARNING
    - Apply formula: `score = max(0.0, min(1.0, 1.0 - (std_neighborhood / max(1e-8, abs(metric_at_optimum)))))`
    - Return validated `StabilityScore` instance
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 3.5, 3.6
    - **Files Modified**: `src/backtest/sensitivity.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/sensitivity.py`
    - **Estimated Complexity**: High

  - [x] 3.3 Implement `_detect_cliff_edges()` method
    - Implement `SensitivityAnalyzer._detect_cliff_edges(self, grid_values, param_arrays, metric_name, cliff_threshold) -> list[CliffEdge]`
    - For each parameter axis: extract unique sorted values; if fewer than 3 points, log WARNING about unreliable gradient
    - Build 1-D metric slice along each param axis (other params at optimal values) or operate on the full grid reshaped along that axis
    - Compute gradient via `np.gradient(metric_slice, unique_param_values)` passing actual spacing
    - Flag all points where `abs(gradient) > cliff_threshold`
    - Construct `CliffEdge` instances with metric_name, parameter_name, parameter_value, gradient_magnitude, metric_value
    - Return empty list when no cliff-edges detected
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5
    - **Files Modified**: `src/backtest/sensitivity.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/sensitivity.py`
    - **Estimated Complexity**: High

  - [x] 3.4 Implement `_compute_corridor()` method
    - Implement `SensitivityAnalyzer._compute_corridor(self, grid_values, param_arrays, optimal_idx, metric_name, corridor_floor) -> list[ParameterCorridor]`
    - For each parameter: filter to rows where all OTHER params equal optimal values
    - Sort slice by parameter value
    - Find optimal point index in the sorted slice
    - If metric at optimal < corridor_floor: corridor width = 0.0, bounds = optimal value
    - Expand outward from optimal: move lo_idx down while `metric >= corridor_floor`, move hi_idx up while `metric >= corridor_floor`
    - Compute `lower_bound`, `upper_bound`, `width = upper - lower`
    - Construct `ParameterCorridor` instance per parameter
    - Return list of corridors
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5
    - **Files Modified**: `src/backtest/sensitivity.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/sensitivity.py`
    - **Estimated Complexity**: High

  - [x]* 3.5 Write property test for stability score bounds (Property 1)
    - **Property 1: Stability score is bounded [0.0, 1.0] or None**
    - **Validates: Requirements 3.1, 3.3**
    - For any valid grid of metric values with at least 3 neighborhood points, the computed stability score is a float in [0.0, 1.0]
    - If the neighborhood has fewer than 3 points, the score is None
    - Use Hypothesis to generate random grids (arrays of floats) and neighborhood configurations
    - **Files Modified**: `tests/unit/backtest/test_sensitivity.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sensitivity.py -v -k "property_1"`
    - **Estimated Complexity**: High

  - [x]* 3.6 Write property test for flat surface stability (Property 2)
    - **Property 2: Flat surface yields maximum stability**
    - **Validates: Requirements 3.1**
    - For any grid where all metric values are identical (std = 0), the stability score equals 1.0 (given sufficient neighborhood points)
    - Use Hypothesis `floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False)` for the uniform metric value
    - **Files Modified**: `tests/unit/backtest/test_sensitivity.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sensitivity.py -v -k "property_2"`
    - **Estimated Complexity**: Medium

  - [x]* 3.7 Write property test for cliff-edge threshold (Property 3)
    - **Property 3: Cliff-edges exceed threshold**
    - **Validates: Requirements 4.1, 4.2**
    - For any grid point flagged as a cliff-edge, its absolute gradient magnitude along the flagged axis exceeds `cliff_threshold`
    - Conversely, no unflagged point has gradient magnitude exceeding the threshold
    - Use Hypothesis to generate 1-D metric arrays with various gradient profiles
    - **Files Modified**: `tests/unit/backtest/test_sensitivity.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sensitivity.py -v -k "property_3"`
    - **Estimated Complexity**: High

  - [x]* 3.8 Write property test for corridor containing optimal point (Property 4)
    - **Property 4: Corridor contains the optimal point**
    - **Validates: Requirements 5.1, 5.2**
    - For any computed parameter corridor with width > 0, the optimal parameter value lies within [lower_bound, upper_bound] inclusive
    - Use Hypothesis to generate metric slices with the optimal point at various positions
    - **Files Modified**: `tests/unit/backtest/test_sensitivity.py`
    - **Dependencies**: Task 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sensitivity.py -v -k "property_4"`
    - **Estimated Complexity**: Medium

  - [x]* 3.9 Write property test for corridor floor respected (Property 5)
    - **Property 5: Corridor floor is respected**
    - **Validates: Requirements 5.1**
    - For any grid point within a reported corridor (parameter value in [lower_bound, upper_bound] with other params at optimal), the metric value at that point is at or above the configured `corridor_floor`
    - Use Hypothesis to generate metric slices with varying floor values
    - **Files Modified**: `tests/unit/backtest/test_sensitivity.py`
    - **Dependencies**: Task 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sensitivity.py -v -k "property_5"`
    - **Estimated Complexity**: Medium

  - [x]* 3.10 Write property test for 1-D profile completeness (Property 8)
    - **Property 8: 1-D profiles contain all grid points on the slice**
    - **Validates: Requirements 12.1, 12.7**
    - For any parameter profile, the number of data points equals the number of unique values for that parameter in the grid slice (with other params at optimal). No grid points are skipped or duplicated.
    - Use Hypothesis to generate grids with varying slice sizes
    - **Files Modified**: `tests/unit/backtest/test_sensitivity.py`
    - **Dependencies**: Task 6.2b must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sensitivity.py -v -k "property_8"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/backtest/sensitivity.py` & `pytest tests/unit/backtest/test_sensitivity.py -v` and verify 100% pass rate.

- [x] 5. Checkpoint — Core computation logic complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_sensitivity.py -v`

- [x] 6. Layer 2 — SensitivityAnalyzer orchestrator class
  - [x] 6.1 Implement `SensitivityAnalyzer.__init__()` and `analyze()` entry point
    - Implement `SensitivityAnalyzer.__init__(self, vectorbt_adapter, metrics_calculator, parquet_store)` with constructor injection
    - Type hints: `vectorbt_adapter: VectorbtAdapter`, `metrics_calculator: MetricsCalculator`, `parquet_store: ParquetStore`
    - Use deferred imports inside methods only for `VectorbtAdapter`, `MetricsCalculator`, `ParquetStore` type references at runtime (import at function scope or use `TYPE_CHECKING` block)
    - Implement `analyze(self, strategy_name, symbol, bar_size, sec_type, metrics, neighborhood_pct=10, cliff_threshold=0.5, corridor_floor=1.0, rerun=False, strategy_path=None, heatmaps=None) -> SensitivityResult`
    - Validate `metrics` against available `is_`-prefixed columns: log WARNING for missing metrics, raise `ValueError` if zero valid metrics remain
    - Determine optimal index: row with highest value of primary metric (first in metrics list), ties broken by first occurrence
    - Determine heatmaps flag: if None, set to `True` if len(param_columns) >= 2, else `False`
    - For each valid metric: call `_compute_stability()`, `_detect_cliff_edges()`, `_compute_corridor()`
    - Call `_generate_1d_profiles()` (PRIMARY — always, regardless of parameter count)
    - Call `_generate_heatmaps()` only if `heatmaps=True` AND len(param_columns) >= 2
    - Include profiles and profile_chart_paths in the assembled SensitivityResult
    - Assemble `SensitivityResult` (triggers Pydantic validation)
    - Call `_write_results()` to persist JSON + Markdown
    - Return the validated `SensitivityResult`
    - **Requirement Trace**: Req 3.4, 11.1, 11.2, 11.3, 11.4, 9.3, 12.4
    - **Files Modified**: `src/backtest/sensitivity.py`
    - **Dependencies**: Tasks 3.1–3.4 must be complete
    - **Testing Criteria**: `ruff check src/backtest/sensitivity.py`
    - **Estimated Complexity**: High

  - [x] 6.2 Implement `_rerun_grid()` method
    - Implement `SensitivityAnalyzer._rerun_grid(self, strategy_path, symbol, bar_size, sec_type) -> tuple[pd.DataFrame, list[str], list[str]]`
    - Dynamically import strategy module from `strategy_path` using `importlib.util.spec_from_file_location` and `module_from_spec`
    - Validate strategy class has `parameter_space` attribute; raise `ValueError` if missing
    - Load price data from `self._parquet_store.read()` for symbol, bar_size, sec_type; raise `ValueError` if no data
    - Build full parameter grid from `parameter_space`
    - Call `self._vectorbt_adapter.execute_vectorized()` with grid; wrap exceptions with context (strategy name, original error)
    - Call `self._metrics_calculator.compute_all()` for each combination
    - Construct DataFrame matching CSV schema (param columns + `is_`-prefixed metric columns)
    - Write computed grid to `research/sensitivity/{strategy_name}/{sec_type}/{bar_size}/{symbol}_full_grid.csv`
    - Return same tuple format as `_load_grid_from_csv`
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 2.5, 2.6
    - **Files Modified**: `src/backtest/sensitivity.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/sensitivity.py`
    - **Estimated Complexity**: High

  - [x] 6.2b Implement `_generate_1d_profiles()` method
    - Implement `SensitivityAnalyzer._generate_1d_profiles(self, df, param_columns, metric_columns, optimal_params, cliff_edges, output_dir) -> tuple[list[str], list[ParameterProfile]]`
    - Import `plotly.graph_objects as go` at function scope (deferred)
    - For each metric × parameter combination: filter DataFrame to 1-D slice (other params at optimal), sort by parameter value
    - Build `ProfileDataPoint` list per slice: parameter_value, metric_value, is_cliff_edge flag (True if that point appears in the cliff_edges list for this metric+param combination)
    - Construct `ParameterProfile` instance per metric×parameter pair
    - Render line chart via `go.Figure(data=go.Scatter(x=param_values, y=metric_values, mode="lines+markers"))`
    - Save as PNG: `profile_{metric}_{parameter_name}.png` using `fig.write_image()` headless rendering
    - NEVER call `fig.show()`
    - On rendering exception: log WARNING with `_DOMAIN`, skip PNG, continue (data table still produced)
    - This method is called for ALL strategies regardless of parameter count (primary output)
    - Return `(list of relative PNG paths, list of ParameterProfile instances)`
    - **Requirement Trace**: Req 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.7
    - **Files Modified**: `src/backtest/sensitivity.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/sensitivity.py`
    - **Estimated Complexity**: High

  - [x] 6.3 Implement `_generate_heatmaps()` method
    - Implement `SensitivityAnalyzer._generate_heatmaps(self, df, param_columns, metric_columns, optimal_params, output_dir, heatmaps=True) -> list[str]`
    - Accept `heatmaps: bool` parameter. If False, return empty list immediately.
    - For 1-parameter strategies (len(param_columns) == 1): return empty list regardless of heatmaps flag
    - Import `plotly.graph_objects as go` at function scope (deferred)
    - For 2-parameter strategies: single heatmap per metric using full grid
    - For 3+ parameter strategies: `itertools.combinations(param_columns, 2)` pairwise heatmaps per metric; filter to rows where unplotted params equal optimal values
    - Skip pair if filtered data has <2 unique values on either axis; log WARNING with `_DOMAIN`
    - Pivot to 2-D matrix via `pd.DataFrame.pivot_table()`
    - Create `go.Figure(data=go.Heatmap(...))` with `colorscale="RdYlGn"`, actual param values as tick labels
    - Write PNG via `fig.write_image(str(filepath), width=800, height=600)`; filename pattern: `heatmap_{metric}_{param1}_vs_{param2}.png`
    - NEVER call `fig.show()`
    - On any rendering exception: log WARNING with `_DOMAIN`, skip that heatmap, continue with remaining
    - Return list of relative filenames of successfully written heatmaps
    - **Requirement Trace**: Req 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 6.8, 6.9
    - **Files Modified**: `src/backtest/sensitivity.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/sensitivity.py`
    - **Estimated Complexity**: High

  - [x] 6.4 Implement `_write_results()` and `_generate_markdown_report()` methods
    - Implement `_write_results(self, result, output_dir)`:
      - Create output directory via `Path.mkdir(parents=True, exist_ok=True)`
      - Write JSON: `output_dir / "sensitivity_results.json"` via `result.model_dump_json(indent=2)`
      - Write Markdown: `output_dir / "sensitivity_report.md"` via `_generate_markdown_report(result)`
      - On OS-level error: raise with descriptive message including target file path
    - Implement `_generate_markdown_report(self, result) -> str`:
      - Use H3 (`###`) headings only (embeddable as appendix)
      - Standard CommonMark only — no HTML tags, no CSS, no JavaScript, no base64
      - Stability score summary table: one row per metric (score or "N/A"), neighborhood size, optimal value
      - Cliff-edge warnings table: parameter, value, gradient magnitude, metric value — or "No cliff-edges detected" note
      - Corridor width table: metric, parameter, lower bound, upper bound, width
      - Heatmap image references using relative paths: `![Heatmap](./heatmap_sharpe_fast_period_vs_slow_period.png)`
      - If no heatmaps generated: include note "Heatmap images unavailable (headless renderer not installed)."
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 10.1, 10.2, 10.3, 10.4
    - **Files Modified**: `src/backtest/sensitivity.py`
    - **Dependencies**: Task 6.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/sensitivity.py`
    - **Estimated Complexity**: Medium

  - [x]* 6.5 Write unit tests for SensitivityAnalyzer
    - Test `__init__()` stores injected dependencies correctly
    - Test `_load_grid_from_csv()` with valid fixture CSV: extracts correct param/metric columns
    - Test `_load_grid_from_csv()` raises `FileNotFoundError` for missing CSV with suggestion message
    - Test `_load_grid_from_csv()` raises `ValueError` for CSV with <1 param col
    - Test `_load_grid_from_csv()` raises `ValueError` for CSV with 0 metric cols
    - Test `_load_grid_from_csv()` excludes NaN rows and logs WARNING
    - Test `_load_grid_from_csv()` raises `ValueError` when <3 valid rows remain
    - Test `_compute_stability()` with flat surface returns score=1.0
    - Test `_compute_stability()` with insufficient neighborhood returns score=None
    - Test `_compute_stability()` with zero optimal param uses ±1 grid step
    - Test `_detect_cliff_edges()` correctly flags high-gradient points
    - Test `_detect_cliff_edges()` returns empty list for smooth surface
    - Test `_compute_corridor()` finds correct contiguous range above floor
    - Test `_compute_corridor()` returns width=0 when optimal below floor
    - Test `_generate_1d_profiles()` produces one ParameterProfile per metric×parameter combination
    - Test `_generate_1d_profiles()` data_points count matches unique parameter values in slice
    - Test `_generate_1d_profiles()` correctly annotates cliff-edge points with `is_cliff_edge=True`
    - Test `_generate_1d_profiles()` for single-parameter strategy: produces profiles, no heatmaps
    - Test `_generate_heatmaps()` returns empty list when `heatmaps=False`
    - Test `_generate_heatmaps()` returns empty list for 1-parameter strategy even when `heatmaps=True`
    - Test `_generate_heatmaps()` skips pairs with insufficient data and logs WARNING
    - Test `_generate_heatmaps()` gracefully handles plotly import failure
    - Test `_write_results()` creates JSON and Markdown files at correct paths
    - Test `_write_results()` raises on PermissionError with descriptive message
    - Test `_generate_markdown_report()` uses only H3+ headings
    - Test `_generate_markdown_report()` omits heatmap section when no heatmaps available
    - Test `analyze()` with invalid metric names: logs WARNING, excludes invalid, continues with valid
    - Test `analyze()` raises `ValueError` when all metrics are invalid
    - Test `analyze()` end-to-end with fixture CSV (mock ParquetStore): produces valid SensitivityResult
    - Test `analyze()` with `heatmaps=None`: auto-resolves to True for 2-param, False for 1-param
    - **Requirement Trace**: Req 1.1–1.5, 3.1–3.6, 4.1–4.5, 5.1–5.5, 6.1–6.9, 7.1–7.5, 9.3, 11.1–11.4, 12.1, 12.2, 12.4, 12.7
    - **Files Modified**: `tests/unit/backtest/test_sensitivity.py`
    - **Dependencies**: Tasks 6.1–6.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sensitivity.py -v -k "test_sensitivity_analyzer"`
    - **Estimated Complexity**: High

- [x] 7. Verify Layer 2
  - Ensure all tests pass: `ruff check src/backtest/sensitivity.py` & `pytest tests/unit/backtest/test_sensitivity.py -v` and verify 100% pass rate.

- [x] 8. Checkpoint — Orchestrator complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_sensitivity.py -v`

- [x] 9. Layer 3 — CLI wiring and module exports
  - [x] 9.1 Add `sensitivity` subcommand to `research.py`
    - Add `sensitivity` subparser with required args: `--strategy`, `--symbol`, `--bar-size`, `--sec-type`
    - Add optional args: `--metrics` (comma-separated, default `"sharpe,max_drawdown"`, max 10), `--neighborhood-pct` (int 1–50, default 10), `--cliff-threshold` (float >0.0, default 0.5), `--corridor-floor` (float, default 1.0), `--rerun` (flag, default false), `--heatmaps` (flag, default behavior: true for 2+ params, false for 1-param)
    - Implement `_cmd_sensitivity(args, config) -> int`:
      - Validate `--strategy` matches `[a-z][a-z0-9_]*`; exit(1) if invalid
      - Validate `--symbol` matches `[A-Z0-9._]+`; exit(1) if invalid
      - Validate `--sec-type` in `{"STK", "FUT", "OPT", "CASH"}`; exit(1) if invalid
      - Validate `--bar-size` in `VALID_BAR_SIZES`; exit(1) if invalid
      - Validate `--neighborhood-pct` in 1–50 range; exit(1) if invalid
      - Validate `--cliff-threshold` > 0.0; exit(1) if invalid
      - Validate `--metrics` has ≤10 entries; exit(1) if invalid
      - Parse `--metrics` by splitting on comma, stripping whitespace
      - Construct `SensitivityAnalyzer` with injected `VectorbtAdapter`, `MetricsCalculator`, `ParquetStore` from config
      - Call `analyze()` with validated arguments
      - On success: log INFO summary (stability scores, cliff-edge count, corridor widths, output path) with `_DOMAIN`; return 0
      - On `FileNotFoundError`, `ValueError`: log ERROR with exception context; return 1
      - On unexpected exception: log ERROR; return 1
    - Wire into main argparse subparsers and dispatch
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Medium

  - [x] 9.2 Update `src/backtest/__init__.py` with sensitivity exports
    - Add import: `from src.backtest.sensitivity import CliffEdge, ParameterCorridor, SensitivityAnalyzer, SensitivityResult, StabilityScore`
    - Add to `__all__`: `"CliffEdge"`, `"ParameterCorridor"`, `"SensitivityAnalyzer"`, `"SensitivityResult"`, `"StabilityScore"`
    - Maintain alphabetical sort order in `__all__`
    - **Requirement Trace**: Req 9.6
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `python -c "from src.backtest import SensitivityAnalyzer, SensitivityResult, StabilityScore, CliffEdge, ParameterCorridor; print('OK')"`
    - **Estimated Complexity**: Low

  - [x]* 9.3 Write unit tests for CLI argument validation
    - Test `sensitivity --strategy valid --symbol AAPL --bar-size "5 mins" --sec-type STK` parses correctly
    - Test `sensitivity --strategy INVALID --symbol AAPL ...` rejected (uppercase strategy name)
    - Test `sensitivity --strategy test --symbol invalid ...` rejected (lowercase symbol)
    - Test `sensitivity --strategy test --symbol AAPL --sec-type CRYPTO ...` rejected (invalid sec-type)
    - Test `sensitivity --strategy test --symbol AAPL --neighborhood-pct 0 ...` rejected (out of range)
    - Test `sensitivity --strategy test --symbol AAPL --neighborhood-pct 51 ...` rejected (out of range)
    - Test `sensitivity --strategy test --symbol AAPL --cliff-threshold 0.0 ...` rejected (not > 0)
    - Test `sensitivity --strategy test --symbol AAPL --cliff-threshold -1.0 ...` rejected (not > 0)
    - Test `sensitivity --strategy test --symbol AAPL --metrics "a,b,c,d,e,f,g,h,i,j,k" ...` rejected (>10 metrics)
    - Test missing CSV triggers exit code 1 with descriptive error
    - Test successful analysis returns exit code 0 and logs summary
    - **Requirement Trace**: Req 8.1–8.7
    - **Files Modified**: `tests/unit/backtest/test_sensitivity_cli.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sensitivity_cli.py -v`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 3
  - Ensure all tests pass: `ruff check src/backtest/sensitivity.py src/backtest/__init__.py research.py` & `pytest tests/unit/backtest/test_sensitivity.py tests/unit/backtest/test_sensitivity_cli.py -v` and verify 100% pass rate.

- [x] 11. Final checkpoint — Full lint and test suite
  - Ensure all tests pass: `ruff check src/backtest/sensitivity.py src/backtest/__init__.py research.py` & `pytest tests/unit/backtest/test_sensitivity.py tests/unit/backtest/test_sensitivity_cli.py -v`
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation between layers
- Property tests validate the 8 universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All logging uses `logging.getLogger(__name__)` with `domain="[SYSTEM.DATA]"` extra field
- vectorbt, plotly, and kaleido imports are DEFERRED to function scope inside methods that use them
- Pydantic models importable from `src/backtest/sensitivity.py` without triggering heavy imports
- No database writes — filesystem-based output only (JSON + PNG + Markdown)
- Research-path only (invoked from `research.py`). The 100ms computation budget does NOT apply
- No asyncio involvement — fully synchronous execution
- `pathlib.Path` for all file system operations (cross-platform Windows + Linux)
- No `fig.show()` calls — fully headless operation
- No `print()` statements — all output via structured logging
- Grid data loaded ONCE into pandas DataFrame, then extracted to NumPy arrays for vectorized computation
- Re-run path writes computed grid CSV to the sensitivity output directory for future fast-path use
- 1-D sensitivity profiles are the PRIMARY output — always produced regardless of parameter count or --heatmaps flag
- 2-D heatmaps default to ON for 2+ parameter strategies, always OFF for 1-parameter strategies

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2", "1.3"] },
    { "id": 2, "tasks": ["3.1"] },
    { "id": 3, "tasks": ["3.2"] },
    { "id": 4, "tasks": ["3.3", "3.5", "3.6"] },
    { "id": 5, "tasks": ["3.4", "3.7"] },
    { "id": 6, "tasks": ["3.8", "3.9"] },
    { "id": 7, "tasks": ["6.1"] },
    { "id": 8, "tasks": ["6.2", "6.2b", "6.3"] },
    { "id": 9, "tasks": ["6.4"] },
    { "id": 10, "tasks": ["6.5", "3.10"] },
    { "id": 11, "tasks": ["9.1", "9.2"] },
    { "id": 12, "tasks": ["9.3"] }
  ]
}
```

## Deferred Future Optimizations

| # | Optimization | Trigger Condition | Description |
|---|---|---|---|
| 1 | Pre-compute 1-D slices in `analyze()` | Grid scale exceeds 10K rows or param count exceeds 5 | Currently, the 1-D slice (filter rows where other params = optimal) is computed independently in `_detect_cliff_edges`, `_compute_corridor`, and `_generate_1d_profiles`. For a 2-param, 2-metric strategy this results in ~8 redundant slice computations. Refactor `analyze()` to pre-compute a `dict[str, tuple[np.ndarray, np.ndarray]]` mapping each `param_name` → `(sorted_param_values, sorted_metric_values)` per metric, then pass these pre-computed slices into the downstream methods. At current scale (50–5000 rows), the overhead is negligible (vectorized numpy boolean masks complete in microseconds), so this is not blocking. |

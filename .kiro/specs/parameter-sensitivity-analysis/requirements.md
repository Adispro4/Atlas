# Requirements Document

## Feature 3.5b: Parameter Sensitivity Analysis

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---------------|-----------|--------------------------|
| spec_generation_framework.md | PRIMARY | Section 7 backtesting pipeline, Section 9 build order (3.5b depends on 3.1), Section 6 anti-overengineering |
| product_requirements.md | PRIMARY | RP-01 (Sensitivity analysis), BT-02 (Parameter sweep), BT-03 (Metrics) |
| tech_constraints.md | PRIMARY | NumPy float64 for signal layer, `uv` dependency management, Ruff/linting, headless-capable, pathlib.Path |
| architecture.md | PRIMARY | `src/backtest/` module boundaries, no imports from `src/live/`, research.py entry point |
| contracts.md | PRIMARY | OOP (composition over inheritance, no interface with single impl), DI, no new ABC |
| spec_phase_issues.md | PRIMARY | Issue #23 (resolved entirely), Issue #19 (vectorbt plotly-based heatmaps, headless rendering) |
| position_sizing_evaluation.md | SECONDARY | Strategy Registry DB schema awareness (reads optimized_params from registry or JSON) |
| data_pipeline.md | NOT APPLICABLE | Feature 3.5b reads pre-computed grid data, does not interact with live data feeds |
| execution_live.md | NOT APPLICABLE | Research-only feature, no order submission or live execution |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Resolution Status |
|---------|-------|-------------------|
| #23 | Parameter Sensitivity Analysis | **RESOLVED** — This feature implements Issue #23 in its entirety. `SensitivityAnalyzer` class in `src/backtest/sensitivity.py` provides stability scoring, cliff-edge detection, parameter corridor identification, and heatmap generation. |
| #19 | Backtest Report Visualization Engine | **ADDRESSED** — Heatmaps and 1-D line charts use plotly.graph_objects (Heatmap, Scatter) for visualization. Headless rendering only (no fig.show()). Output as static PNG for markdown embedding. |
| #10 | Zipline-Reloaded Compatibility | **NOT AFFECTED** — Feature 3.5b depends only on Feature 3.1 (VectorbtAdapter, full-grid CSV), not on Zipline. |

---

## Introduction

Feature 3.5b provides a `SensitivityAnalyzer` class that quantifies how sensitive a strategy's performance metrics are to parameter perturbation. After a parameter sweep (Feature 3.1) produces a ranked list of top-N candidates, this feature answers: "How robust is this optimum?" It produces per-parameter 1-D sensitivity profiles (the primary output showing individual indicator behavior), identifies stable corridors (where the metric stays strong across a range of parameter values), cliff-edges (where a small perturbation causes disproportionate metric collapse), and optionally generates 2-D heatmaps of the metric surface for multi-parameter strategies.

The analyzer reads existing full-grid CSV data from `--verbose` sweep output (fast path) or re-runs the sweep grid on demand via `VectorbtAdapter.execute_vectorized()` (flexible path). Results are stored as JSON + PNG heatmaps + a portable markdown sub-report block at `research/sensitivity/{strategy_name}/{sec_type}/{bar_size}/{symbol}/`.

---

## Glossary

- **SensitivityAnalyzer**: The orchestrator class in `src/backtest/sensitivity.py` that coordinates all sensitivity computations.
- **Full_Grid_CSV**: CSV file produced by `SweepEngine --verbose` containing one row per parameter combination with all IS metric values. Located at `research/optimized_params/{strategy}_{sec_type}/{bar_size}/{symbol}_full_grid.csv`.
- **Metric_Surface**: A 2-D array (or N-D grid) of a performance metric's values across parameter combinations.
- **Stability_Score**: A scalar in [0.0, 1.0] quantifying how flat the performance surface is around a parameter optimum. Higher = more robust.
- **Cliff_Edge**: A parameter value where a small perturbation causes a disproportionate metric drop (gradient exceeds the configured threshold).
- **Parameter_Corridor**: The contiguous range of values for a single parameter where the target metric stays above a configured floor.
- **Neighborhood**: The set of parameter combinations within ±N% of a reference point's parameter values, used for stability scoring.
- **VectorbtAdapter**: Existing class in `src/backtest/vectorbt_screener.py` that runs vectorized backtests for parameter grids.
- **MetricsCalculator**: Existing class in `src/backtest/metrics.py` that computes Sharpe, Sortino, max drawdown, and other institutional metrics.
- **Heatmap**: A 2-D color-coded visualization of a metric across two parameter axes.

---

## Requirements

### Requirement 1: Load Grid Data from Full-Grid CSV

**User Story:** As a researcher, I want the sensitivity analyzer to load pre-computed parameter grid results from the existing full-grid CSV, so that I can analyze sensitivity without re-running the sweep.

#### Acceptance Criteria

1. WHEN a full-grid CSV exists at the expected path for the specified strategy, symbol, bar size, and sec type, THE SensitivityAnalyzer SHALL parse the CSV into a pandas DataFrame where columns preceding the first `is_`-prefixed column are parameter columns and all `is_`-prefixed columns are metric columns.
2. WHEN a full-grid CSV does not exist at the expected path, THE SensitivityAnalyzer SHALL raise a `FileNotFoundError` indicating the expected file path and suggesting the user run `research.py sweep --verbose`.
3. IF the loaded CSV contains fewer than one parameter column or zero metric columns prefixed with `is_`, THEN THE SensitivityAnalyzer SHALL raise a `ValueError` indicating which constraint failed and the actual column counts found.
4. IF the CSV contains NaN, empty strings, or non-numeric values in metric columns, THEN THE SensitivityAnalyzer SHALL exclude those rows from analysis and log a warning at level WARNING with the count of excluded rows and the total original row count.
5. IF the CSV contains fewer than 3 valid rows after exclusion of invalid rows, THEN THE SensitivityAnalyzer SHALL raise a `ValueError` indicating that insufficient data remains for sensitivity analysis, reporting the valid row count.

---

### Requirement 2: Re-Run Grid on Demand via VectorbtAdapter

**User Story:** As a researcher, I want the sensitivity analyzer to optionally re-run the parameter grid, so that I can perform sensitivity analysis even when no cached full-grid CSV is available.

#### Acceptance Criteria

1. WHEN the operator provides a `--rerun` flag and the specified strategy class is discoverable with a valid `parameter_space` attribute, THE SensitivityAnalyzer SHALL load price data from ParquetStore for the specified symbol, bar size, and sec type, build the full parameter grid from `parameter_space`, and invoke `VectorbtAdapter.execute_vectorized()` with the grid, indicators, and entry/exit rules extracted from the strategy's `parameter_space` definition.
2. WHEN `VectorbtAdapter.execute_vectorized()` returns equity curves, trade PnLs, and trade records, THE SensitivityAnalyzer SHALL invoke `MetricsCalculator.compute_all()` for each parameter combination to produce per-combination metric values, and use the resulting structured grid (parameter values + metric columns) for all subsequent analysis steps (stability, cliffs, corridors, heatmaps) in the same format as the CSV-loaded path.
3. WHEN the re-run completes and produces valid metrics, THE SensitivityAnalyzer SHALL write the computed grid data to the standard full-grid CSV path (`research/sensitivity/{strategy_name}/{sec_type}/{bar_size}/{symbol}_full_grid.csv`) so that subsequent runs can use the fast CSV-loading path without `--rerun`.
4. IF the specified strategy class cannot be discovered or lacks a `parameter_space` attribute, THEN THE SensitivityAnalyzer SHALL raise a descriptive error indicating the strategy name and that `parameter_space` is missing or invalid.
5. IF ParquetStore contains no data for the specified symbol, bar size, and sec type, THEN THE SensitivityAnalyzer SHALL raise a descriptive error indicating the symbol, bar size, sec type, and the expected ParquetStore path.
6. IF the VectorbtAdapter raises an exception during re-run, THEN THE SensitivityAnalyzer SHALL wrap and re-raise the error with context including: strategy name, the parameter combination being processed (if identifiable), and the original exception message.

---

### Requirement 3: Stability Scoring

**User Story:** As a researcher, I want a stability score for each metric at the optimal parameter set, so that I can quantify how robust the optimum is to parameter perturbation.

#### Acceptance Criteria

1. WHEN analysis is requested for a given metric, THE SensitivityAnalyzer SHALL compute the stability score using the formula: `stability_score = max(0.0, min(1.0, 1.0 - (std_neighborhood / max(epsilon, abs(metric_at_optimum)))))` where epsilon = 1e-8, `std_neighborhood` is the population standard deviation (ddof=0) of the metric values across all neighborhood grid points, and `metric_at_optimum` is the metric value at the optimal parameter set.
2. THE SensitivityAnalyzer SHALL define the neighborhood as all grid points where each parameter value is within ±`neighborhood_pct`% of the optimal parameter values, using inclusive bounds computed as `[optimal_value * (1 - neighborhood_pct/100), optimal_value * (1 + neighborhood_pct/100)]` with fractional bounds compared against actual grid values without rounding.
3. WHEN the neighborhood contains fewer than 3 grid points, THE SensitivityAnalyzer SHALL report the stability score as `None` and log a warning indicating insufficient neighborhood density including the metric name and the number of neighborhood points found.
4. THE SensitivityAnalyzer SHALL compute stability scores for each configured metric independently (default: sharpe, max_drawdown), using the same optimal parameter set for all metrics (the grid point with the highest value of the primary metric, with ties broken by selecting the first occurrence in grid row order).
5. IF the metric value at the optimal parameter set is NaN for a requested metric, THEN THE SensitivityAnalyzer SHALL report the stability score as `None` for that metric and log a warning indicating the metric is non-computable at the optimal parameters.
6. IF an optimal parameter value is 0 for any parameter, THEN THE SensitivityAnalyzer SHALL treat the neighborhood bound for that parameter as ±1 grid step (the immediately adjacent grid values) instead of the percentage-based calculation.

---

### Requirement 4: Cliff-Edge Detection

**User Story:** As a researcher, I want to identify parameter values where performance drops sharply, so that I can avoid deploying strategies near fragile boundaries.

#### Acceptance Criteria

1. WHEN analysis is requested, THE SensitivityAnalyzer SHALL compute the numerical gradient of the metric surface using `np.gradient()` independently along each parameter axis, passing the actual parameter value spacing array to `np.gradient()` so that non-uniform grid intervals produce correct gradient magnitudes.
2. WHEN the absolute gradient value along any single parameter axis at any grid point exceeds the configured `cliff_threshold` (default: 0.5), THE SensitivityAnalyzer SHALL flag that point as a cliff-edge for the corresponding metric.
3. THE SensitivityAnalyzer SHALL report each cliff-edge with: the metric name, the parameter name (axis), the parameter value at that grid point, the gradient magnitude along that axis, and the metric value at that point.
4. WHEN no cliff-edges are detected for a metric, THE SensitivityAnalyzer SHALL report an empty cliff-edge list for that metric.
5. WHEN a parameter axis contains fewer than 3 grid points, THE SensitivityAnalyzer SHALL log a warning indicating unreliable gradient computation for that axis and SHALL proceed with the available data points without skipping cliff detection.

---

### Requirement 5: Parameter Corridor Identification

**User Story:** As a researcher, I want to know the range of each parameter where performance stays above a minimum threshold, so that I can understand how much wiggle room exists.

#### Acceptance Criteria

1. WHEN analysis is requested, THE SensitivityAnalyzer SHALL compute the corridor for each parameter by taking the 1-D slice of metric values along that parameter's axis (with all other parameters fixed at their optimal values), and finding the longest contiguous run of grid points where the target metric is at or above the configured `corridor_floor` AND that includes the optimal point.
2. THE SensitivityAnalyzer SHALL hold all other parameters fixed at their optimal values when computing the corridor for a single parameter.
3. THE SensitivityAnalyzer SHALL report each corridor with: parameter name, lower bound (grid value at corridor start), upper bound (grid value at corridor end), and corridor width (upper bound minus lower bound in parameter units).
4. IF the metric value at the optimal point is below the configured `corridor_floor` for a parameter, THEN THE SensitivityAnalyzer SHALL report the corridor width as 0.0 with lower and upper bounds equal to the optimal value.
5. WHEN no contiguous range containing the optimal point meets the floor threshold for a parameter (optimal point meets floor but no adjacent grid points do), THE SensitivityAnalyzer SHALL report the corridor with lower and upper bounds both equal to the optimal value and corridor width as 0.0.

---

### Requirement 6: 2-D Heatmap Generation

**User Story:** As a researcher, I want 2-D heatmaps of performance metrics across parameter pairs, so that I can visually assess the metric surface.

#### Acceptance Criteria

1. WHEN the strategy has 2 or more parameters AND heatmaps are enabled (default: enabled for 2+ parameter strategies), THE SensitivityAnalyzer SHALL produce 2-D heatmaps per analyzed metric.
2. WHEN the strategy has exactly 2 parameters and heatmaps are enabled, THE SensitivityAnalyzer SHALL produce a single 2-D heatmap per analyzed metric.
3. WHEN the strategy has 3 or more parameters and heatmaps are enabled, THE SensitivityAnalyzer SHALL produce C(n,2) pairwise 2-D heatmaps per metric, filtering the full grid to rows where each unplotted parameter equals its value from the top-ranked candidate in the SweepOutput (highest composite score). THE heatmap axes SHALL display the actual parameter values as tick labels (not array indices).
4. WHEN the strategy has exactly 1 parameter, heatmaps SHALL NOT be generated regardless of the `--heatmaps` flag setting.
5. THE CLI SHALL accept a `--heatmaps` flag (boolean, default: true for strategies with 2+ parameters, always false for 1-parameter strategies) controlling whether 2-D heatmaps are generated.
6. THE SensitivityAnalyzer SHALL render heatmaps using `plotly.graph_objects.Heatmap` for 2-D parameter grids, saving each as a static PNG file to the output directory with filename pattern `heatmap_{metric}_{param1}_vs_{param2}.png` using plotly's `write_image()` headless rendering via kaleido.
7. THE SensitivityAnalyzer SHALL NOT call `fig.show()` or display any interactive window during heatmap generation.
8. IF plotly headless rendering fails (missing kaleido or write_image error), THEN THE SensitivityAnalyzer SHALL log a WARNING with `{"domain": "[SYSTEM.DATA]"}` including the metric name and parameter pair, and skip PNG generation for that heatmap without failing the overall analysis.
9. IF filtering the grid for a pairwise heatmap (3+ parameter case) yields fewer than 2 rows for either axis after holding unplotted parameters at their optimal values, THEN THE SensitivityAnalyzer SHALL skip that heatmap, log a WARNING with `{"domain": "[SYSTEM.DATA]"}` identifying the parameter pair and the empty axis, and continue with remaining pairs.

---

### Requirement 7: Result Storage and Serialization

**User Story:** As a researcher, I want sensitivity results stored in a structured format alongside heatmap images, so that I can review them later and integrate them with reporting.

#### Acceptance Criteria

1. THE SensitivityAnalyzer SHALL write a JSON results file containing stability scores, cliff-edges, and parameter corridors to `research/sensitivity/{strategy_name}/{sec_type}/{bar_size}/{symbol}/sensitivity_results.json`, overwriting any existing file at that path from a prior run.
2. THE SensitivityAnalyzer SHALL write heatmap PNG files to the same output directory with filenames: `heatmap_{metric}_{param1}_vs_{param2}.png`, overwriting any existing file with the same name.
3. THE SensitivityAnalyzer SHALL generate a markdown sub-report at `research/sensitivity/{strategy_name}/{sec_type}/{bar_size}/{symbol}/sensitivity_report.md` containing: a stability score summary table (one row per metric with score value or "N/A"), a cliff-edge warnings table (parameter name, value, gradient magnitude per detected cliff-edge, or a "No cliff-edges detected" note), a corridor width table (parameter name, lower bound, upper bound, width per parameter), and relative paths to heatmap PNG files formatted as markdown image links.
4. THE SensitivityAnalyzer SHALL create output directories recursively if they do not exist, using `pathlib.Path.mkdir(parents=True, exist_ok=True)`.
5. IF writing any output file raises an OS-level error (e.g., `PermissionError`, `OSError`), THEN THE SensitivityAnalyzer SHALL raise the error with a descriptive message including the target file path.

---

### Requirement 8: CLI Entry Point

**User Story:** As a researcher, I want a CLI command to run sensitivity analysis from the terminal, so that I can integrate it into my research workflow.

#### Acceptance Criteria

1. WHEN the operator invokes `research.py sensitivity --strategy <name> --symbol <sym> --bar-size <size> --sec-type <type>`, THE CLI SHALL validate all arguments (strategy file exists in `src/strategy/implementations/`, bar size is in `VALID_BAR_SIZES`, sec type is one of `STK`, `OPT`, `FUT`, `CASH`), load `SystemConfig` from the resolved config path, construct a `SensitivityAnalyzer` with injected dependencies, execute `analyze()`, and write results to the output directory.
2. THE CLI SHALL accept optional arguments: `--metrics` (comma-separated metric names, default: `sharpe,max_drawdown`, maximum 10 metrics), `--neighborhood-pct` (integer in range 1–50, default: 10), `--cliff-threshold` (float greater than 0.0, default: 0.5), `--corridor-floor` (float, default: 1.0), `--rerun` (flag, default: false), `--heatmaps` (flag, default: true for 2+ parameter strategies, false for 1-parameter strategies).
3. IF an optional argument value is outside its valid range (`--neighborhood-pct` not in 1–50, `--cliff-threshold` not greater than 0.0, or `--metrics` contains more than 10 entries), THEN THE CLI SHALL log an error message via the structured logger indicating which argument is invalid and its acceptable range, and exit with code 1.
4. WHEN the analysis completes successfully, THE CLI SHALL log a summary at INFO level via the structured logger (domain `[SYSTEM.DATA]`) including: stability score per metric (metric name and numeric score or `None`), total cliff-edge count, corridor width per parameter, and the absolute output directory path. THE CLI SHALL exit with code 0.
5. IF a required argument (`--strategy`, `--symbol`, `--bar-size`, `--sec-type`) is missing, THEN THE CLI SHALL print a usage message (via argparse's built-in error handling) and exit with code 2.
6. IF the `SensitivityAnalyzer` raises an error during analysis (missing CSV, invalid grid data, or VectorbtAdapter execution failure), THEN THE CLI SHALL log the error at ERROR level with the exception context and exit with code 1.
7. THE CLI SHALL validate that path-forming arguments conform to strict patterns before using them in file path construction: `--strategy` MUST match `[a-z][a-z0-9_]*` (consistent with BaseStrategy.name), `--symbol` MUST match `[A-Z0-9._]+`, `--sec-type` MUST be one of `STK`, `FUT`, `OPT`, `CASH`, and `--bar-size` MUST be in `VALID_BAR_SIZES`. IF any argument fails pattern validation, THEN THE CLI SHALL log an error identifying the invalid argument and its required pattern, and exit with code 1.

---

### Requirement 9: Pydantic Result Models

**User Story:** As a developer, I want typed Pydantic models for all sensitivity outputs, so that downstream consumers can validate and parse results reliably.

#### Acceptance Criteria

1. THE SensitivityAnalyzer SHALL define and use the following frozen Pydantic models with `model_config = {"frozen": True}`: `StabilityScore` (fields: metric_name `str`, score `float | None` in [0.0, 1.0], neighborhood_size `int`, optimal_value `float | None`), `CliffEdge` (fields: metric_name `str`, parameter_name `str`, parameter_value `float`, gradient_magnitude `float`, metric_value `float`), `ParameterCorridor` (fields: metric_name `str`, parameter_name `str`, lower_bound `float`, upper_bound `float`, width `float`), and `SensitivityResult` as the root model composing these.
2. THE `SensitivityResult` model SHALL contain: strategy_name `str`, symbol `str`, bar_size `str`, sec_type `str`, analyzed_metrics `list[str]`, stability_scores `list[StabilityScore]`, cliff_edges `list[CliffEdge]`, corridors `list[ParameterCorridor]`, heatmap_paths `list[str]` (relative paths from output directory), json_path `str | None`, and markdown_path `str | None`.
3. THE SensitivityAnalyzer SHALL validate the fully assembled output by constructing a `SensitivityResult` instance (triggering Pydantic validation) before writing the JSON file. IF validation fails, THEN THE SensitivityAnalyzer SHALL raise the `ValidationError` without writing partial output.
4. THE Pydantic models SHALL use `float | None` for all numeric fields that may be non-computable, and SHALL reject `float('nan')` and `float('inf')` values during validation by using a Pydantic field validator that converts NaN and infinity to `None`.
5. WHEN a `SensitivityResult` is serialized to JSON and deserialized back into a `SensitivityResult`, THE resulting model instance SHALL be equal to the original with no data loss (round-trip integrity).
6. THE Pydantic models SHALL be importable from `src/backtest/sensitivity.py` without triggering imports of vectorbt, plotly, or kaleido at module load time.

---

### Requirement 10: Feature 3.5 Integration — Portable Sub-Report

**User Story:** As a researcher, I want the sensitivity sub-report to be auto-embeddable by the backtest reporting feature, so that sensitivity findings appear in the final report without manual copy-paste.

#### Acceptance Criteria

1. THE SensitivityAnalyzer SHALL produce a markdown file named `sensitivity_report.md` at the path `research/sensitivity/{strategy_name}/{sec_type}/{bar_size}/{symbol}/sensitivity_report.md` that Feature 3.5 (Backtest Reporting) can detect by checking that path for existence and embed as an "Appendix: Parameter Sensitivity Analysis" section.
2. THE markdown sub-report SHALL use only standard CommonMark markdown with no external CSS, JavaScript, HTML tags, or embedded base64 content, and SHALL use heading levels starting at H3 (`###`) so that embedding within a parent report's appendix section does not conflict with the report's H1/H2 heading hierarchy.
3. THE markdown sub-report SHALL include in this order: a stability score summary table (one row per metric with score value or "N/A" for non-computable), a cliff-edge warnings table (parameter name, value, gradient magnitude, and metric value per flagged point — or a single-row "No cliff-edges detected" note if none exist), a corridor width table (parameter name, lower bound, upper bound, width per parameter), and heatmap image references using paths relative to the `sensitivity_report.md` file's own directory (e.g., `![Heatmap](./heatmap_sharpe_fast_period_vs_slow_period.png)`).
4. WHEN heatmap PNG files were not generated (due to missing kaleido/orca per Requirement 6 fallback), THE markdown sub-report SHALL omit the heatmap image references entirely and include a note: "Heatmap images unavailable (headless renderer not installed)."
5. THE SensitivityAnalyzer SHALL NOT import from or depend on `src/backtest/reporting.py`. The integration contract is filesystem-based: Feature 3.5 reads the markdown file at the predictable path derived from the same strategy_name, sec_type, bar_size, and symbol used for report generation.

---

### Requirement 11: Multi-Metric Support

**User Story:** As a researcher, I want to analyze multiple metrics simultaneously, so that I can understand sensitivity across different performance dimensions.

#### Acceptance Criteria

1. WHEN multiple metrics are specified via `--metrics`, THE SensitivityAnalyzer SHALL compute stability scores, cliff-edges, and corridors independently for each metric, producing one complete set of analysis results (StabilityScore, list of CliffEdge, ParameterCorridor per parameter) per valid metric.
2. THE SensitivityAnalyzer SHALL generate separate heatmaps per metric, where each metric receives its own set of pairwise heatmaps (one per C(n,2) parameter pair for strategies with 2+ parameters).
3. THE SensitivityAnalyzer SHALL validate that each requested metric name maps to a column named `is_{metric}` in the grid CSV. IF a metric name does not correspond to an existing `is_`-prefixed column, THEN THE SensitivityAnalyzer SHALL log a WARNING identifying the missing metric name and the available metric columns, and exclude that metric from analysis while continuing with all remaining valid metrics.
4. IF all requested metrics fail validation (zero valid metrics remain after column matching), THEN THE SensitivityAnalyzer SHALL raise a descriptive error listing the requested metric names and the available `is_`-prefixed columns found in the CSV.

---

### Requirement 12: Per-Parameter 1-D Sensitivity Profiles (Primary Output)

**User Story:** As a researcher, I want to see how each parameter individually affects performance metrics across its full range of values, so that I can understand each indicator's behavior independently before examining parameter interactions.

#### Acceptance Criteria

1. THE SensitivityAnalyzer SHALL produce a 1-D sensitivity profile for each parameter independently, showing the metric value at each grid point along that parameter's axis while holding all other parameters fixed at their optimal values.
2. THE SensitivityAnalyzer SHALL output each 1-D profile as both: (a) a data table in the JSON results (list of {parameter_value, metric_value} pairs per parameter per metric), and (b) a line chart PNG with the parameter on the x-axis and the metric on the y-axis.
3. THE 1-D line charts SHALL be rendered using `plotly.graph_objects.Scatter` with `mode="lines+markers"`, saved as static PNG files with filename pattern `profile_{metric}_{parameter_name}.png` using plotly's `write_image()` headless rendering via kaleido.
4. THE 1-D sensitivity profiles SHALL be produced for ALL strategies regardless of parameter count (1-parameter, 2-parameter, or N-parameter). This is the primary analysis output.
5. THE SensitivityAnalyzer SHALL NOT call `fig.show()` or display any interactive window during line chart generation.
6. IF plotly headless rendering fails (missing kaleido or write_image error), THEN THE SensitivityAnalyzer SHALL log a WARNING with `{"domain": "[SYSTEM.DATA]"}` and skip PNG generation for that chart without failing the overall analysis. The data table is still produced in JSON.
7. THE 1-D profile data table SHALL include for each point: the parameter value, the metric value, and a boolean flag indicating whether that point is a cliff-edge (gradient exceeds threshold at that point).

---

## Non-Functional Requirements

### NFR-1: Performance

THE SensitivityAnalyzer SHALL complete analysis of a 1000-combination grid with 2 metrics in under 30 seconds (excluding optional re-run time and PNG rendering).

### NFR-2: Memory

THE SensitivityAnalyzer SHALL process grid data using NumPy arrays and SHALL NOT load the entire grid into multiple redundant copies. Peak memory usage SHALL scale linearly with grid size.

### NFR-3: Cross-Platform

THE SensitivityAnalyzer SHALL use `pathlib.Path` for all file system operations and SHALL run correctly on both Windows and Linux without OS-specific code.

### NFR-4: Headless Operation

THE SensitivityAnalyzer SHALL operate fully headless with no GUI dependencies, no interactive prompts, and no display requirements (per tech constraint: headless-capable).

### NFR-5: Logging

THE SensitivityAnalyzer SHALL use `logging.getLogger(__name__)` with domain extra `{"domain": "[SYSTEM.DATA]"}` for all log output. No `print()` statements.

---

## Edge Cases & Failure Modes

| Case | Expected Behavior |
|------|-------------------|
| Single-parameter strategy | Produce 1-D sensitivity profile (data table + line chart). Skip heatmap generation (need 2+ params). Compute stability, corridors, and 1-D gradient for cliff detection. |
| Grid with all identical metric values (flat surface) | Stability score = 1.0 (std = 0). No cliff-edges. Corridor = full parameter range. |
| Optimal point at grid boundary | Neighborhood may be partial (fewer points on one side). Compute with available points. Log info message. |
| All metric values are NaN | All rows excluded by Req 1 AC-4 → fewer than 3 valid rows → `ValueError` raised per Req 1 AC-5 (fail-fast, no silent empty result). |
| Very sparse grid (< 3 points per axis) | Gradient computation may be unreliable. Log warning. Proceed with available data. |
| Metric at optimum is 0.0 | Epsilon (1e-8) prevents division by zero in stability formula. Score may be 0.0 (high relative std). |
| Corridor floor higher than best metric value | Corridor width = 0.0. Report corridor with bounds equal to optimal value. |
| Missing kaleido/orca for PNG export | Log warning, skip PNG generation. JSON results and markdown report still produced. |
| Output directory not writable | Raise `PermissionError` with descriptive message including the target path. |
| CSV has inconsistent row counts vs. param grid | Log error. Abort analysis with descriptive message. |

---

## Acceptance Criteria (Summary — Binary Pass/Fail)

| # | Criterion | Pass Condition |
|---|-----------|---------------|
| AC-1 | Grid loading from CSV | Parses `{symbol}_full_grid.csv` correctly; extracts parameter columns and `is_`-prefixed metric columns |
| AC-2 | Stability score computation | Formula produces values in [0.0, 1.0] for valid inputs; returns None for insufficient neighborhood |
| AC-3 | Cliff-edge detection | np.gradient-based; flags points where abs(gradient) > threshold |
| AC-4 | Corridor identification | Finds contiguous range above floor; handles edge cases (no range, boundary optima) |
| AC-5 | Heatmap generation (2 params) | Produces single PNG per metric using vectorbt plotly heatmap |
| AC-6 | Heatmap generation (3+ params) | Produces C(n,2) pairwise PNGs per metric with unplotted params at optimal |
| AC-7 | JSON output valid | `sensitivity_results.json` parseable, validates against Pydantic models |
| AC-8 | Markdown sub-report | Self-contained markdown block with tables and image references |
| AC-9 | CLI execution | `research.py sensitivity` runs end-to-end with default arguments |
| AC-10 | No `fig.show()` calls | Headless rendering confirmed; no display windows opened |
| AC-11 | Round-trip: JSON serialize → deserialize → re-validate | Pydantic models survive round-trip without data loss |
| AC-12 | 1-D sensitivity profiles | Produces data table + line chart PNG per parameter per metric; works for single-parameter strategies |

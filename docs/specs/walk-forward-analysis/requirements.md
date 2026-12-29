# Requirements Document

## Feature 9.4: Walk-Forward Analysis (BT-08)

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| architecture.md | PRIMARY | §3 `src/backtest/` file table, §4 cross-contamination rules (backtest ↛ gateway, backtest ↛ execution), §5 native host execution (no Docker), §7 File Location Map (`walk_forward.py`), §9 `__all__` exports |
| contracts.md | PRIMARY | §1 OOP (composition, DI, SRP, max inheritance depth 2), §2 BaseStrategy interface (`generate_signals` determinism), §3 DataFrame-to-Array boundary, §7 determinism verification, §8 polymorphic evaluation framework (result model patterns), §9 friction fidelity (mandatory transaction costs) |
| product_requirements.md | PRIMARY | BT-08 (walk-forward optimisation), BT-02 (parameter sweep grid/random), BT-07 (mandatory IS/OOS temporal split 70/30 default), BT-03 (metrics: Sharpe, Sortino, MaxDD, Calmar, win rate, profit factor), RP-01/RP-02 (reporting) |
| spec_generation_framework.md | PRIMARY | §7 File Location Map (`walk_forward.py` locked), §9 Phase 9B rules (additive architecture, config-driven, single Parquet source), §9B locked decisions (all Phase 9B features additive — no modification to existing modules) |
| tech_constraints.md | SECONDARY | §1 numeric precision (float64 for indicators/backtest), §3 import security (no banned imports in backtest code), §4 dependency management (`uv` with locked hashes), §7 headless-capable (no `fig.show()`), §8 Ruff config |
| data_pipeline.md | SECONDARY | §5 canonical DataFrame schema (OHLCV + optional `synthetic`), Parquet storage format |
| execution_live.md | NOT APPLICABLE | Walk-forward analysis is research-only; no live execution path involvement |

---

## Spec Phase Issues Cross-Reference

| Issue # | Relevance | Resolution |
|---|---|---|
| #10 | NOT RELEVANT | WFA uses VectorbtAdapter, not Zipline. No Zipline compatibility concern. |
| #16 | NOT RELEVANT | WFA writes to its own `walk_forward_results` table. No conflict with sizing evaluation registry columns. |
| #19 | TANGENTIALLY RELEVANT | Pre-decided: WFA report charts use vectorbt/plotly (headless rendering via kaleido). Static HTML and PNG output. No `fig.show()`. Consistent with the visualization engine decision. |
| #23 | AWARENESS ONLY | WFA integrates with SensitivityAnalyzer optionally (post-WFA sensitivity pass). The superseded sketch in #23 is historical context; the authoritative contract is `.kiro/specs/parameter-sensitivity-analysis/`. |
| All others | NOT APPLICABLE | No intersection with remaining deferred issues. |

---

## Audit & Backlog Cross-Reference

- **audit_notes.md**: Track C (2026-09-03) updated `architecture.md` §3 `src/backtest/` file table and §7 File Location Map. `walk_forward.py` is listed in §7 as a planned module. No blocking issues.
- **review_backlog.md**: `BAR_SIZE_MINUTES` consolidation resolved in `src/core/const.py` (Feature 3.9 T2). WFA will use this shared constant for bar-size-to-minutes conversion. mypy strict mode T2 (project-wide) is awareness only — WFA will include full type annotations. No open T2 items require resolution for Feature 9.4.
- **steering_friction_log.md**: No open friction log entries apply to Feature 9.4.

---

## RealTest Documentation Investigation

Per `spec_generation_framework.md` §9B mandatory pre-spec investigation, the RealTest documentation was investigated for walk-forward analysis content. The RealTest public documentation at mhptrading.com does not explicitly document walk-forward analysis as a distinct feature or mode. RealTest's optimization focuses on multi-pass parameter scanning with in-sample/out-of-sample splits, but the iterative rolling-window walk-forward optimization cycle is not described in the available user guide content.

Industry-standard walk-forward optimization (WFO) methodology was used instead, drawing from trusted quantitative finance sources:

1. **Core WFO algorithm**: Data is partitioned into sequential IS/OOS window pairs. Each IS window runs a full parameter optimization. The best parameters from each IS window are tested on the following OOS window. The process advances by the OOS window size and repeats.
2. **Two modes**: Rolling (fixed-size IS and OOS windows slide forward) and Anchored (IS window grows from data start, OOS slides forward).
3. **Walk-Forward Efficiency (WFE)**: `mean(OOS_metric) / mean(IS_metric)` — measures how well IS-optimized parameters generalize to OOS data. WFE below 0.5 is a strong overfitting signal.
4. **Parameter stability**: Track how optimal parameters change across windows. High parameter drift across windows signals overfitting or regime sensitivity.

**Divergences from RealTest**: Not applicable — RealTest does not document WFO as a feature. The implementation follows industry-standard WFO methodology entirely.

---

## Introduction

Feature 9.4 provides a `WalkForwardAnalyzer` class in `src/backtest/walk_forward.py` that implements walk-forward optimization — a research-only backtesting validation tool that partitions historical data into sequential in-sample (IS) and out-of-sample (OOS) windows, optimizes parameters on each IS window via the existing `VectorbtAdapter`, tests the best parameters on the following OOS window, and advances. The goal is to detect overfitting by measuring how well optimized parameters perform on unseen data across multiple time periods.

Two window modes are supported: **rolling** (both IS and OOS have fixed bar counts, sliding forward by OOS-size each step) and **anchored** (IS always starts from data start but grows each step, OOS slides forward). Three window partitioning input modes are available: fixed IS/OOS bar counts (default), fixed number of windows, and ratio-based split.

Per-window metrics are computed via `MetricsCalculator`. Walk-Forward Efficiency (WFE) is computed as `mean(OOS_metric) / mean(IS_metric)` on the primary optimization metric. Parameter drift across windows is tracked via standard deviation, max absolute change, and a drift coefficient. An optional post-WFA sensitivity pass via the existing `SensitivityAnalyzer` provides robustness confirmation on the aggregated IS data.

Results are persisted to a `walk_forward_results` table in `strategy_registry.sqlite`, with optional JSON export. A Markdown sub-report is generated for integration with `reporting.py`. The CLI entry point is `research.py walk-forward`.

This is an additive module following the same pattern as `stress_test.py`, `sensitivity.py`, and `monte_carlo.py` — standalone orchestrator class, CLI entry point, programmatic API. It does NOT modify any existing module's interface or behavior.

---

## Glossary

- **WalkForwardAnalyzer**: The orchestrator class in `src/backtest/walk_forward.py` that coordinates window partitioning, per-window optimization, OOS testing, aggregation, and result persistence.
- **Walk-Forward_Optimization**: The iterative process of partitioning data into sequential IS/OOS pairs, optimizing on each IS, testing on each OOS, and advancing.
- **In-Sample_Window**: A contiguous slice of historical bars used for parameter optimization (sweep). The optimizer runs a full grid search on this data.
- **Out-of-Sample_Window**: A contiguous slice of historical bars immediately following the IS window, used to test the parameters optimized on the preceding IS window. The strategy is run once with fixed parameters (no optimization).
- **Rolling_Mode**: Both IS and OOS windows have fixed bar counts. The pair slides forward by OOS-size bars after each step. IS window size remains constant throughout the analysis.
- **Anchored_Mode**: IS window always starts at the first bar of the data. IS size grows by OOS-size bars after each step (each successive IS includes all prior IS and OOS data). OOS window has fixed bar count and slides forward.
- **Walk-Forward_Efficiency**: `WFE = mean(OOS_metric) / mean(IS_metric)`, computed on the primary optimization metric across all windows. Values near 1.0 indicate IS performance generalizes well to OOS; values below the configurable threshold (default: 0.5) indicate likely overfitting.
- **Parameter_Drift**: The variability of optimal parameter values across WFA windows. Measured per parameter as: standard deviation, maximum absolute change between consecutive windows, and drift coefficient (std / mean, where mean is non-zero).
- **Window_Step**: One iteration of the WFA cycle: define IS bounds → optimize on IS → select best params → test on OOS → record results.
- **VectorbtAdapter**: Existing class in `src/backtest/vectorbt_screener.py` that runs vectorized backtests for parameter grid combinations. WFA calls `execute_vectorized()` once per IS window.
- **SweepEngine**: Existing class in `src/backtest/vectorbt_screener.py` that orchestrates a full parameter sweep including data loading, grid construction, IS/OOS split, ranking, and serialization. WFA reuses the lower-level `VectorbtAdapter` directly rather than `SweepEngine`, because WFA manages its own windowing and does not need `SweepEngine`'s single-split logic.
- **MetricsCalculator**: Existing class in `src/backtest/metrics.py` that computes Sharpe, Sortino, MaxDD, Calmar, win rate, profit factor, and other metrics from equity curves and trade PnL arrays.
- **SensitivityAnalyzer**: Existing class in `src/backtest/sensitivity.py` that computes stability scores, cliff-edge detection, and parameter corridors from sweep grid data. WFA optionally invokes it after all windows complete.
- **ParquetStore**: Existing class in `src/data/historical/parquet_store.py` that reads/writes OHLCV Parquet files. WFA loads data via `ParquetStore.read()`.
- **ParameterSpace**: Existing Pydantic model in `src/backtest/parameter_sweep.py` defining indicators, signal rules, and parameter ranges for a strategy.
- **Optimization_Metric**: The single metric (default: `"sharpe"`) used to select the best parameter combination from each IS window's sweep results. Must be a key in the `MetricsCalculator.compute_all()` output dict.

---

## Requirements

### Requirement 1: Window Partitioning

**User Story:** As a researcher, I want to partition my historical data into sequential IS/OOS window pairs using multiple input modes, so that I can control how data is allocated across the walk-forward cycle.

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL support three mutually exclusive window partitioning input modes: (a) **fixed bar counts** — user provides `is_bars: int` and `oos_bars: int` directly, (b) **fixed window count** — user provides `n_windows: int` and the analyzer derives IS/OOS bar counts from total data length and `oos_ratio` (default: 0.30, valid range (0.0, 1.0) exclusive), and (c) **ratio-based** — user provides `is_ratio: float` and optionally overrides `oos_ratio` (default: 0.30; each must be in the range (0.0, 1.0) exclusive, sum in range (0.0, 1.0]) from which IS and OOS bar counts are derived per criterion 4. The `oos_ratio` parameter is shared between modes (b) and (c) and is NOT a mode detection key.
2. WHEN mode (a) fixed bar counts is used, THE WalkForwardAnalyzer SHALL compute the number of windows as `n_windows = floor((total_bars - is_bars) / oos_bars)`, where `total_bars` is the number of bars in the input data. This formula applies identically to both rolling and anchored window modes. IF `is_bars + oos_bars` exceeds `total_bars`, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` reporting the minimum data length required (`is_bars + oos_bars`) and the actual data length.
3. WHEN mode (b) fixed window count is used, THE WalkForwardAnalyzer SHALL compute OOS bar count as `floor(total_bars / n_windows * oos_ratio)` and IS bar count as `floor(total_bars / n_windows * (1.0 - oos_ratio))`. IF `n_windows` is less than 2, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` stating that at least 2 windows are required. IF `oos_ratio` is outside the range (0.0, 1.0) exclusive, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` reporting the invalid value and the valid range. Trailing bars not covered by any window due to `floor()` rounding are unused and do not affect window layout.
4. WHEN mode (c) ratio-based is used, THE WalkForwardAnalyzer SHALL derive IS and OOS bar counts via the following deterministic sequence: (i) estimate initial window count as `n_est = max(2, floor(1.0 / oos_ratio))`, (ii) compute `is_bars = floor(total_bars * is_ratio / n_est)` and `oos_bars = floor(total_bars * oos_ratio / n_est)` then apply minimum size validation per criterion 7 before proceeding, (iii) compute effective data length as `effective_total = total_bars` when `is_ratio + oos_ratio == 1.0`, otherwise `effective_total = floor(total_bars * (is_ratio + oos_ratio))`, (iv) compute actual window count as `n_windows = floor((effective_total - is_bars) / oos_bars)`. Window layout from Requirement 2 applies to the first `effective_total` bars only. IF `is_ratio + oos_ratio` exceeds 1.0, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` reporting the sum, the two ratio values, and the valid range (0.0, 1.0]. IF `is_ratio + oos_ratio` is less than 1.0, the trailing `total_bars - effective_total` bars are reserved as holdout data at the end of the series, excluded from all WFA windows and available for independent validation outside WFA.
5. IF mode detection keys for more than one input mode are non-None simultaneously (detection keys: `is_bars` or `oos_bars` for mode (a), `n_windows` for mode (b), `is_ratio` for mode (c)), THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` identifying the conflicting parameters by name. IF no mode detection key is non-None (all of `is_bars`, `oos_bars`, `n_windows`, and `is_ratio` are None), THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` stating that one partitioning mode must be specified and listing the three available modes. IF mode (a) is detected but only one of `is_bars` or `oos_bars` is non-None, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` identifying which parameter is missing.
6. THE WalkForwardAnalyzer SHALL enforce a minimum of 2 windows for any mode. IF the computed window count is fewer than 2, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` stating the minimum and reporting the computed count with the inputs that produced it.
7. THE WalkForwardAnalyzer SHALL enforce a minimum IS window size of 50 bars and a minimum OOS window size of 10 bars. IF either falls below its minimum after computation, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` reporting which minimum was violated, the computed size, and the minimum threshold.

---

### Requirement 2: Window Modes — Rolling and Anchored

**User Story:** As a researcher, I want to choose between rolling and anchored walk-forward modes, so that I can analyze parameter stability under fixed-window conditions (rolling) or growing-data conditions (anchored).

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL accept a `mode: str` parameter with values `"rolling"` (default) or `"anchored"`. IF `mode` is not one of these two values, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError`.
2. WHEN `mode="rolling"`, THE WalkForwardAnalyzer SHALL construct each window step as: IS window = `[step * oos_bars, step * oos_bars + is_bars)` and OOS window = `[step * oos_bars + is_bars, step * oos_bars + is_bars + oos_bars)`, where `step` is the zero-based window index. Both IS and OOS sizes remain constant across all steps. The total number of steps SHALL equal `floor((total_bars - is_bars) / oos_bars)`.
3. WHEN `mode="anchored"`, THE WalkForwardAnalyzer SHALL construct each window step as: IS window = `[0, is_bars + step * oos_bars)` (growing from data start) and OOS window = `[is_bars + step * oos_bars, is_bars + (step + 1) * oos_bars)`. The IS window grows by `oos_bars` with each step. The OOS window size remains constant. The total number of steps SHALL equal `floor((total_bars - is_bars) / oos_bars)`.
4. THE WalkForwardAnalyzer SHALL ensure that within each step the IS and OOS windows are non-overlapping, and that the OOS window of step N immediately follows the IS window of step N with zero gap and zero overlap.
5. IF the total data length leaves a remainder after the last complete window step (i.e., `(total_bars - is_bars) % oos_bars > 0`), THEN THE WalkForwardAnalyzer SHALL log a WARNING stating the number of unused trailing bars.
6. IF the available data contains fewer than `is_bars + oos_bars` bars (zero complete steps possible), THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` indicating the minimum required data length (`is_bars + oos_bars`) and the actual data length.

---

### Requirement 3: Per-Window Optimization via VectorbtAdapter

**User Story:** As a researcher, I want each IS window to run a full parameter sweep using the existing VectorbtAdapter, so that the best parameters are selected per window using proven infrastructure.

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL accept a `strategy_class: type` parameter that is a `BaseStrategy` subclass with a `parameter_space` attribute of type `ParameterSpace`.
2. IF `strategy_class` does not have a `parameter_space` attribute, or if the attribute is not an instance of `ParameterSpace`, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` identifying the missing or invalid attribute. This validation SHALL occur before any window processing begins.
3. FOR each window step, THE WalkForwardAnalyzer SHALL extract the IS OHLCV data slice from the loaded DataFrame, convert it to the `dict[str, NDArray[np.float64]]` format required by `VectorbtAdapter.execute_vectorized()`, and execute a full parameter grid sweep on the IS window.
4. THE WalkForwardAnalyzer SHALL build the parameter grid from the strategy's `ParameterSpace` using the existing `build_param_grid()` function from `src/backtest/parameter_sweep.py`, passing `max_grid_size` (default: 10,000, overridable per `run()` invocation). THE parameter grid SHALL be built once and reused across all window steps. THE WalkForwardAnalyzer SHALL construct one `VectorbtAdapter` instance with transaction costs and slippage derived from `SystemConfig.backtest` (matching `SweepEngine`'s cost configuration logic).
5. FOR each IS sweep, THE WalkForwardAnalyzer SHALL compute metrics for all parameter combinations via `MetricsCalculator.compute_all()`, then select the parameter combination with the best value for the configured `optimization_metric`, where best is determined by `METRIC_POLARITY`: highest value for `"positive"` polarity metrics, lowest value for `"negative"` polarity metrics. Combinations where the `optimization_metric` value is NaN SHALL be excluded from selection. IF multiple combinations tie for best, THE WalkForwardAnalyzer SHALL select the first encountered (lowest grid index). IF `optimization_metric` is not a key in `METRIC_REGISTRY`, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` identifying the invalid metric name and listing the valid `METRIC_REGISTRY` keys.
6. THE WalkForwardAnalyzer SHALL accept an `optimization_metric: str` parameter (default: `"sharpe"`) that determines which metric is used for IS parameter selection, with selection direction governed by `METRIC_POLARITY` from `src/backtest/metrics.py`.
7. THE WalkForwardAnalyzer SHALL apply transaction costs and slippage to every IS sweep and every OOS test per `contracts.md` §9 friction fidelity. Transaction cost parameters SHALL be read from `SystemConfig.backtest.transaction_costs` and `SystemConfig.backtest.default_slippage_bps`, consistent with how `SweepEngine` configures `VectorbtAdapter`.
8. IF any IS window sweep produces zero parameter combinations with a finite (non-NaN) value for the `optimization_metric`, THEN THE WalkForwardAnalyzer SHALL log a WARNING for that window, record it as a failed window with `status="no_valid_params"` in the per-window results, and continue to the next window step. THE failed window SHALL be excluded from WFE computation but included in the result output for transparency.
9. IF the strategy's `ParameterSpace` contains zero `ParamRange` entries in its `params` dict (no optimizable parameters), THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` stating that walk-forward analysis requires at least one optimizable parameter. This validation SHALL occur before any window processing begins.

---

### Requirement 4: OOS Testing with Optimized Parameters

**User Story:** As a researcher, I want the best parameters from each IS window to be tested on the immediately following OOS window, so that I can see how IS-optimized parameters perform on unseen data.

#### Acceptance Criteria

1. FOR each window step where the IS sweep produced a valid optimal parameter combination (status is not `"no_valid_params"`), THE WalkForwardAnalyzer SHALL run a single-combination backtest on the OOS window data using `VectorbtAdapter.execute_vectorized()` with a `param_grid` containing exactly one entry (the optimal parameters). Windows with `status="no_valid_params"` SHALL skip OOS testing entirely.
2. THE WalkForwardAnalyzer SHALL compute full metrics on the OOS equity curve and trade PnLs via `MetricsCalculator.compute_all()`, using the same `bar_duration_minutes` as the IS sweep.
3. THE WalkForwardAnalyzer SHALL record per-window results including: window index, IS start/end bar indices, OOS start/end bar indices, optimal parameter dict (or `None` for windows with `status="no_valid_params"`), IS metrics dict, OOS metrics dict (all values NaN for windows with `status="no_valid_params"` or `"oos_too_short"`), and window status (one of `"completed"`, `"no_valid_params"`, or `"oos_too_short"`).
4. THE OOS backtest SHALL use the same transaction cost and slippage configuration as the IS sweep (friction fidelity maintained across both phases of each window step).
5. IF the OOS window for a step contains fewer bars than the strategy's `min_warmup_bars` property (making signal generation impossible because indicator warmup consumes the entire window), THEN THE WalkForwardAnalyzer SHALL skip the OOS backtest for that step, log a WARNING, record the window with `status="oos_too_short"`, set all OOS metrics to NaN, and continue to the next window step.

---

### Requirement 5: Walk-Forward Efficiency Computation

**User Story:** As a researcher, I want a Walk-Forward Efficiency (WFE) metric that quantifies how well IS-optimized parameters generalize to OOS data, so that I can detect overfitting.

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL compute WFE as `mean(OOS_metric_values) / mean(IS_metric_values)` on the configured `optimization_metric` across all completed windows (excluding windows with status `"no_valid_params"` or `"oos_too_short"`). WHEN computing each mean, individual NaN and infinite values SHALL be excluded before averaging. IF all values in either the IS or OOS set are non-finite or the set is empty, THEN the corresponding mean SHALL be NaN.
2. IF `mean(IS_metric_values)` is zero, NaN, or infinite, THEN THE WalkForwardAnalyzer SHALL set WFE to `NaN` and log a WARNING.
3. THE WalkForwardAnalyzer SHALL accept a `wfe_threshold: float` parameter (default: 0.5, valid range [0.0, 10.0]). IF `wfe_threshold` is outside the range [0.0, 10.0], THEN THE WalkForwardAnalyzer SHALL raise a `ValueError`. THE result model SHALL include a boolean `wfe_passed` field set to `True` when `WFE >= wfe_threshold` and `False` otherwise. WHEN WFE is NaN, `wfe_passed` SHALL be `False`.
4. THE WalkForwardAnalyzer SHALL include in the result model both the raw `wfe` value and a human-readable `wfe_interpretation` string: `"strong"` for WFE >= 0.8, `"acceptable"` for WFE in [threshold, 0.8), `"weak"` for WFE in [0.0, threshold), `"negative"` for WFE < 0.0, and `"indeterminate"` when WFE is NaN.
5. IF `wfe_threshold` exceeds 2.0, THEN THE WalkForwardAnalyzer SHALL log a WARNING stating that a threshold above 2.0 is unusually high and will most likely not lead to any passing results, as it requires OOS performance to exceed IS performance by that factor.

---

### Requirement 6: Parameter Drift Tracking

**User Story:** As a researcher, I want to see how optimal parameters change across WFA windows, so that I can identify strategies with unstable parameter choices that may indicate overfitting or regime sensitivity.

#### Acceptance Criteria

1. FOR each parameter in the strategy's `ParameterSpace`, THE WalkForwardAnalyzer SHALL collect the optimal value selected at each completed window step (excluding windows with status `"no_valid_params"` or `"oos_too_short"`), producing a per-parameter sequence of values across windows.
2. THE WalkForwardAnalyzer SHALL compute per-parameter drift metrics: (a) `std_dev` — population standard deviation (ddof=0) of the optimal values across windows, (b) `max_change` — maximum absolute difference between consecutive window optimal values (0.0 when the sequence contains fewer than 2 values), and (c) `drift_coefficient` — `std_dev / abs(mean)` when `abs(mean) > 1e-10`, otherwise `NaN`. IF the parameter sequence is empty (zero completed windows), THEN all three drift metrics for that parameter SHALL be `NaN`.
3. THE WalkForwardAnalyzer SHALL include per-parameter drift metrics in the result model as a `dict[str, ParameterDrift]` keyed by parameter name.
4. THE WalkForwardAnalyzer SHALL compute an aggregate `overall_parameter_stability` score as `1.0 - mean(clamp(drift_coefficient, 0.0, 1.0))` across all parameters (excluding NaN drift_coefficient values). IF all drift_coefficients are NaN, THEN `overall_parameter_stability` SHALL be `NaN`.

---

### Requirement 7: Aggregated Metrics and OOS Equity Curve

**User Story:** As a researcher, I want aggregate metrics across all OOS windows and a combined OOS equity curve, so that I can assess the strategy's overall walk-forward performance as a single coherent picture.

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL construct a combined OOS equity curve by concatenating the individual OOS equity curves from all completed windows in chronological order, applying multiplicative chaining: each subsequent window's equity curve SHALL be scaled by `previous_window_final_equity / current_window_initial_equity` so that it starts where the previous window's curve ended. The first window's curve SHALL be included unscaled.
2. THE WalkForwardAnalyzer SHALL compute aggregate metrics on the combined OOS equity curve via `MetricsCalculator.compute_all()`, passing concatenated trade PnLs from all completed windows as the `trade_pnls` argument and deriving `bar_duration_minutes` from the configured bar size.
3. THE WalkForwardAnalyzer SHALL include in the result model: (a) per-window IS metrics, (b) per-window OOS metrics, (c) aggregate OOS metrics from the combined curve, (d) mean and standard deviation of each OOS metric across windows.
4. IF fewer than 2 windows completed successfully, THEN THE WalkForwardAnalyzer SHALL set aggregate OOS metrics to NaN, set the combined OOS equity curve to an empty array, set per-window metric mean and standard deviation to NaN for all metrics, and log a WARNING that WFA produced insufficient data for meaningful aggregation.

---

### Requirement 8: Optional Post-WFA Sensitivity Integration

**User Story:** As a researcher, I want to optionally run a sensitivity analysis after WFA completes, so that I can confirm whether the parameter neighborhood around the most-frequently-selected parameters is robust.

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL accept a `run_sensitivity: bool` parameter (default: `False`).
2. WHEN `run_sensitivity=True`, THE WalkForwardAnalyzer SHALL, after all WFA windows complete, determine the most-frequently-selected parameter combination across all completed windows (mode of the optimal parameter vectors, compared by exact value equality). IF multiple combinations tie for highest frequency, THE WalkForwardAnalyzer SHALL select the one that appeared in the latest chronological completed window among the tied candidates. IF no single combination appears more than once, THE WalkForwardAnalyzer SHALL use the parameters from the last completed window (most recent window with status `"completed"`). IF zero windows completed successfully, THE WalkForwardAnalyzer SHALL skip the sensitivity pass and set the sensitivity result field to `None`.
3. WHEN `run_sensitivity=True` and a reference parameter combination has been determined, THE WalkForwardAnalyzer SHALL invoke `SensitivityAnalyzer.analyze()` with `rerun=True` and `strategy_path` derived from `inspect.getfile(strategy_class)`, using the full data range passed to WFA (not windowed), with the strategy name, symbol, bar size, security type, and a `metrics` list containing the configured `optimization_metric`. The `SensitivityResult` SHALL be included in the WFA result model as an optional field. IF `inspect.getfile(strategy_class)` raises `TypeError` (e.g., dynamically-defined class with no source file), THEN THE WalkForwardAnalyzer SHALL log a WARNING, set the sensitivity result field to `None`, and continue without running the sensitivity pass.
4. WHEN `run_sensitivity=False`, THE sensitivity result field in the output model SHALL be `None`.
5. IF `SensitivityAnalyzer.analyze()` raises any exception, THEN THE WalkForwardAnalyzer SHALL log a WARNING with the exception details, set the sensitivity result field to `None`, and continue (sensitivity failure does not invalidate WFA results).
6. IF `run_sensitivity=True` and the `sensitivity_analyzer` constructor argument was `None`, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` stating that sensitivity analysis was requested but no SensitivityAnalyzer was provided. This validation SHALL occur before any window processing begins.

---

### Requirement 9: Result Persistence — SQLite

**User Story:** As a researcher, I want WFA results persisted to the strategy registry database, so that I can query historical WFA runs and compare strategies over time.

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL persist each WFA run as a single row in a `walk_forward_results` table in `strategy_registry.sqlite`, creating the table via `CREATE TABLE IF NOT EXISTS` on the first persistence attempt of each process lifetime.
2. THE `walk_forward_results` table SHALL have the following schema:
   - `wfa_id TEXT PRIMARY KEY` — UUID4 for this run.
   - `strategy_name TEXT NOT NULL` — name of the strategy analyzed.
   - `symbol TEXT NOT NULL` — trading symbol.
   - `bar_size TEXT NOT NULL` — IBKR bar size string.
   - `sec_type TEXT NOT NULL` — security type (default `"STK"`).
   - `mode TEXT NOT NULL` — `"rolling"` or `"anchored"`.
   - `is_bars INTEGER NOT NULL` — IS window size in bars.
   - `oos_bars INTEGER NOT NULL` — OOS window size in bars.
   - `n_windows INTEGER NOT NULL` — number of completed window steps.
   - `optimization_metric TEXT NOT NULL` — metric used for parameter selection.
   - `wfe REAL` — Walk-Forward Efficiency value (NULL if NaN).
   - `wfe_passed INTEGER NOT NULL` — 1 if WFE >= threshold, 0 otherwise.
   - `wfe_threshold REAL NOT NULL` — threshold used.
   - `overall_parameter_stability REAL` — aggregate stability score (NULL if NaN).
   - `aggregate_oos_metrics_json TEXT NOT NULL` — JSON dict of aggregate OOS metrics.
   - `per_window_detail_json TEXT NOT NULL` — JSON array of per-window results (IS metrics, OOS metrics, optimal params, status).
   - `parameter_drift_json TEXT NOT NULL` — JSON dict of per-parameter drift metrics.
   - `sensitivity_result_json TEXT` — JSON of `SensitivityResult` if sensitivity was run, NULL otherwise.
   - `config_snapshot_json TEXT NOT NULL` — JSON of relevant config at run time (slippage, costs, thresholds).
   - `data_start TEXT NOT NULL` — ISO 8601 UTC timestamp of first bar in data.
   - `data_end TEXT NOT NULL` — ISO 8601 UTC timestamp of last bar in data.
   - `started_at TEXT NOT NULL` — ISO 8601 UTC timestamp of run start.
   - `completed_at TEXT NOT NULL` — ISO 8601 UTC timestamp of run completion.
   - `duration_seconds REAL NOT NULL` — total wall-clock duration.
   The table SHALL include an index on `strategy_name` (`CREATE INDEX IF NOT EXISTS idx_wfa_strategy ON walk_forward_results(strategy_name)`) for query performance.
3. THE WalkForwardAnalyzer SHALL insert one row per `run()` invocation. Multiple runs for the same strategy produce multiple rows (append-only, never overwrite).
4. IF the SQLite write fails, THEN THE WalkForwardAnalyzer SHALL log an `[SYSTEM.DATA] ERROR` with the exception details and set the `persisted` field on the result model to `False`. THE WalkForwardAnalyzer SHALL NOT raise an exception for persistence failures — the completed result model SHALL still be returned to the caller with `persisted=False`, matching the non-fatal persistence pattern used by `MonteCarloSimulator`.
5. WHEN serializing metric dicts to JSON for the `aggregate_oos_metrics_json`, `per_window_detail_json`, and `parameter_drift_json` columns, THE WalkForwardAnalyzer SHALL replace `NaN` and `Inf` float values with `null` in the JSON output to produce valid JSON. THE serializer SHALL use a custom JSON encoder that handles numpy scalar types (`np.int64`, `np.float64`, `np.bool_`) by converting them to native Python types, consistent with the `MonteCarloSimulator._persist_result()` pattern.

---

### Requirement 10: Optional JSON Export

**User Story:** As a researcher, I want to optionally export WFA results as JSON files for offline analysis, so that I can share results or process them with external tools.

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL accept an `export_json: bool` parameter (default: `False`).
2. WHEN `export_json=True`, THE WalkForwardAnalyzer SHALL write the full result model as a UTF-8 encoded JSON file to `research/walk_forward/{strategy_name}/{symbol}/{wfa_id}.json`, creating directories as needed via `pathlib.Path.mkdir(parents=True, exist_ok=True)`. `NaN` and `Inf` float values in the result model SHALL be serialized as JSON `null` to produce valid JSON. THE serializer SHALL use the same custom numpy-aware JSON encoder as Requirement 9 AC 5.
3. WHEN `export_json=False`, no JSON file SHALL be written.
4. IF the JSON write fails (e.g., filesystem error), THEN THE WalkForwardAnalyzer SHALL log a `[SYSTEM.DATA] WARNING` and continue (export failure does not invalidate the run or the SQLite persistence).

---

### Requirement 11: Markdown Report Generation

**User Story:** As a researcher, I want a Markdown summary report of WFA results, so that I can review the analysis in human-readable form and integrate it with existing backtest reports.

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL generate a Markdown report string containing: (a) a summary header with strategy name, symbol, bar size, mode, window configuration, WFE result, and overall parameter stability, (b) a per-window table with columns: Window #, IS Bars, OOS Bars, Optimal Params (JSON-serialized, truncated to 60 characters with trailing `…` if longer), IS Sharpe, OOS Sharpe, IS [optimization_metric], OOS [optimization_metric], Status, (c) a parameter drift table showing per-parameter std_dev, max_change, and drift_coefficient, (d) aggregate OOS metrics, and (e) WFE interpretation text matching Requirement 5 criterion 4 bands. Metric values that are `NaN` SHALL be rendered as `"N/A"` in all report tables.
2. THE WalkForwardAnalyzer SHALL accept a `generate_report: bool` parameter (default: `True`). WHEN `True`, the report string SHALL be included in the result model. WHEN `False`, the report field SHALL be `None`.
3. WHEN `export_json=True` AND `generate_report=True`, THE WalkForwardAnalyzer SHALL write the report to `research/walk_forward/{strategy_name}/{symbol}/{wfa_id}_report.md` alongside the JSON file. WHEN `generate_report=False`, no report file SHALL be written regardless of the `export_json` value.

---

### Requirement 12: CLI Entry Point

**User Story:** As a researcher, I want a `research.py walk-forward` CLI subcommand, so that I can run WFA from the terminal with configurable parameters.

#### Acceptance Criteria

1. THE CLI SHALL register a `walk-forward` subcommand under `research.py` with the following arguments:
   - `--strategy` (required): strategy name, validated against the `[a-z][a-z0-9_]{0,63}` pattern and resolved to a `BaseStrategy` subclass from `src/strategy/implementations/`.
   - `--symbols` (required): comma-separated list of 1 to 50 symbols, each validated against the existing `_SYMBOL_PATTERN`.
   - `--bar-size` (required): IBKR bar size string, validated against `VALID_BAR_SIZES`.
   - `--sec-type` (optional, default `"STK"`): security type, validated against the existing `_validate_sec_type` helper.
   - `--start` (optional): start date in `YYYYMMDD` format.
   - `--end` (optional): end date in `YYYYMMDD` format.
   - `--mode` (optional, default `"rolling"`): `"rolling"` or `"anchored"`.
   - `--is-bars` (optional): IS window size in bars.
   - `--oos-bars` (optional): OOS window size in bars.
   - `--n-windows` (optional): fixed number of windows.
   - `--is-ratio` (optional): IS fraction of each window for ratio-based mode.
   - `--oos-ratio` (optional): OOS fraction of each window for ratio-based mode.
   - `--metric` (optional, default `"sharpe"`): optimization metric.
   - `--wfe-threshold` (optional, default `0.5`): WFE pass/fail threshold (float in range [0.0, 10.0]).
   - `--run-sensitivity` (optional, flag): enable post-WFA sensitivity pass.
   - `--export-json` (optional, flag): enable JSON file export.
2. THE CLI handler SHALL load data from `ParquetStore`, instantiate `WalkForwardAnalyzer` with dependencies from `SystemConfig`, execute `run()` per symbol sequentially, and print a summary table to stdout showing: symbol, n_windows, WFE, WFE interpretation, parameter stability, and aggregate OOS Sharpe. IF the strategy class cannot be loaded from `src/strategy/implementations/`, THEN THE CLI SHALL log an error and exit with code 1 before processing any symbol.
3. IF `--is-bars` and `--oos-bars` are provided, THE CLI SHALL use mode (a). IF `--n-windows` is provided, THE CLI SHALL use mode (b). IF `--is-ratio` and `--oos-ratio` are provided, THE CLI SHALL use mode (c). IF none of these are provided, THE CLI SHALL default to mode (a) with `is_bars=252` and `oos_bars=63` (approximately 1 year IS, 3 months OOS for daily bars).
4. THE CLI handler SHALL be placed in `src/cli/research/commands.py`, following the existing pattern of other research subcommands.
5. IF WFA execution fails for one symbol (e.g., `ParquetStore` returns no data, or `WalkForwardAnalyzer.run()` raises `ValueError` or `WalkForwardError`), THEN THE CLI SHALL log a `[SYSTEM.DATA] ERROR` with the symbol and exception details, skip that symbol, and continue processing remaining symbols. THE final exit code SHALL be 0 if at least one symbol succeeded and 1 if all symbols failed.

---

### Requirement 13: Programmatic API for Downstream Consumers

**User Story:** As a pipeline operator, I want a clean programmatic API on the WalkForwardAnalyzer, so that the ResearchPipeline and other modules can invoke WFA without going through the CLI.

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL expose a `run()` method with the following signature: `run(strategy_class, price_data, bar_size, sec_type, ...) -> WalkForwardResult`, where `price_data` is a `pd.DataFrame` with the canonical OHLCV schema and UTC DatetimeIndex.
2. THE `WalkForwardResult` SHALL be a frozen Pydantic `BaseModel` containing all fields described in Requirements 5, 6, 7, 8, 9, 10, and 11: `wfa_id`, `strategy_name`, `symbol`, `bar_size`, `sec_type`, `mode`, `is_bars`, `oos_bars`, `n_windows_completed`, `optimization_metric`, `wfe`, `wfe_passed`, `wfe_interpretation`, `wfe_threshold`, `overall_parameter_stability`, `per_window_results` (list of per-window detail models), `parameter_drift` (dict of drift models), `aggregate_oos_metrics` (dict), `oos_mean_metrics` (dict), `oos_std_metrics` (dict), `combined_oos_equity_curve` (list of floats), `sensitivity_result` (optional), `report_markdown` (optional string), `persisted` (bool), `data_start`, `data_end`, `started_at`, `completed_at`, `duration_seconds`.
3. THE `WalkForwardResult` model SHALL be importable from `src.backtest.walk_forward` and included in the module's `__all__`.
4. THE WalkForwardAnalyzer constructor SHALL accept dependencies via constructor injection: `system_config: SystemConfig` (for backtest cost configuration), `registry_db_path: Path | None` (path to strategy_registry.sqlite for persistence, None to skip), `output_dir: Path | None` (base directory for JSON/report export, None to skip), and `sensitivity_analyzer: SensitivityAnalyzer | None` (pre-built analyzer instance, None when sensitivity is not needed). THE constructor SHALL build `MetricsCalculator` internally. `VectorbtAdapter` SHALL be constructed inside `run()` via a `_build_adapter(sec_type)` method because it requires the `sec_type` parameter for cost profile selection. `ParquetStore` is NOT a constructor dependency — the CLI handler loads data and passes the DataFrame to `run()`.
5. THE WalkForwardAnalyzer `run()` method SHALL validate that `strategy_name` matches the pattern `[a-z][a-z0-9_]{0,63}` (from `NAME_PATTERN` in `src/strategy/base.py`) and that `symbol` matches `[A-Z0-9._]+` before any file I/O or database operations. IF either validation fails, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` identifying the invalid input.

---

### Requirement 14: Data Loading and Validation

**User Story:** As a researcher, I want WFA to load data from the same Parquet store as all other backtest tools, so that results are consistent across the research pipeline.

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL load price data via `ParquetStore.read(symbol, sec_type, bar_size)` and validate that the returned DataFrame is not None, has at least `is_bars + oos_bars` rows, and conforms to the canonical OHLCV schema (columns: `open`, `high`, `low`, `close`, `volume`; UTC DatetimeIndex).
2. IF `ParquetStore.read()` returns `None`, THEN THE WalkForwardAnalyzer SHALL raise a `DataNotAvailableError` identifying the symbol, sec_type, and bar_size.
3. IF the DataFrame has fewer rows than the minimum required for the configured window parameters, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` reporting the available row count and the minimum required.
4. WHEN `start_date` or `end_date` parameters are provided, THE WalkForwardAnalyzer SHALL filter the DataFrame to the specified date range before computing window partitions. Date filtering SHALL use the DataFrame's UTC DatetimeIndex.
5. THE WalkForwardAnalyzer SHALL convert the filtered DataFrame to `dict[str, NDArray[np.float64]]` (keys: `"open"`, `"high"`, `"low"`, `"close"`, `"volume"`) for passing to `VectorbtAdapter.execute_vectorized()`, consistent with the `SweepEngine._df_to_price_dict()` pattern.
6. IF both `start_date` and `end_date` are provided and `start_date > end_date`, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` reporting the inverted date range with both dates in the error message.

---

### Requirement 15: Error Handling

**User Story:** As a researcher, I want clear error messages when WFA encounters problems, so that I can diagnose and fix issues efficiently.

#### Acceptance Criteria

1. THE WalkForwardAnalyzer SHALL define a `WalkForwardError` exception class in `src/core/errors.py`, inheriting from `Exception` (matching the project's base exception hierarchy pattern). The module's `__all__` in `src/core/errors.py` SHALL include `WalkForwardError`.
2. IF a single window step fails during IS optimization or OOS testing (e.g., VectorbtAdapter raises an exception), THEN THE WalkForwardAnalyzer SHALL log an ERROR for that window, record it with `status="error"` and the error message in the per-window results, and continue to the next window. A single window failure SHALL NOT abort the entire WFA run.
3. IF all window steps fail (zero completed windows), THEN THE WalkForwardAnalyzer SHALL raise a `WalkForwardError` stating that no windows completed successfully, including a summary of per-window error reasons.
4. THE WalkForwardAnalyzer SHALL log at INFO level at the start and end of each window step (including window index, IS/OOS bar ranges, and duration), and at INFO level at the start and end of the overall `run()` invocation.
5. THE WalkForwardAnalyzer SHALL use `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}` for all log messages, consistent with other `src/backtest/` modules.

---

## Non-Functional Requirements

### NFR-1: Performance

THE WalkForwardAnalyzer SHALL complete a 10-window rolling WFA on a single symbol with a 100-combination parameter grid and 5000-bar dataset within 60 seconds on commodity hardware (4-core CPU, 16 GB RAM). The primary performance bottleneck is VectorbtAdapter per-window sweep time, which is governed by the existing vectorbt/NumPy engine — WFA adds only orchestration overhead (window slicing, metric aggregation, persistence).

### NFR-2: Memory

THE WalkForwardAnalyzer SHALL not hold more than 2 full-dataset copies in memory simultaneously (one for the current IS window sweep, one for price data). Per-window results SHALL be accumulated incrementally as Python dicts, not as copies of equity curve arrays (equity curves may be discarded after metrics are computed, retaining only the combined OOS curve).

### NFR-3: Determinism

WHEN the same `strategy_class`, `price_data`, window parameters, and `random_seed` (if applicable to the strategy) are provided, THE WalkForwardAnalyzer SHALL produce identical `WalkForwardResult` output across repeated invocations (per `contracts.md` §7 determinism requirements).

### NFR-4: Additive Architecture

THE WalkForwardAnalyzer module SHALL NOT modify, monkeypatch, subclass, or alter the behavior of any existing module (`VectorbtAdapter`, `SweepEngine`, `MetricsCalculator`, `SensitivityAnalyzer`, `ParquetStore`, `ParameterSpace`). It consumes their public APIs as-is.

### NFR-5: Cross-Platform Compatibility

THE WalkForwardAnalyzer SHALL use `pathlib.Path` for all file system operations. No OS-specific path separators or hardcoded paths.

### NFR-6: Finite Parameter Validation

THE WalkForwardAnalyzer SHALL validate that all numeric configuration parameters (`is_bars`, `oos_bars`, `n_windows`, `is_ratio`, `oos_ratio`, `wfe_threshold`) are finite (not NaN, not Inf) before processing. IF any numeric parameter is non-finite, THEN THE WalkForwardAnalyzer SHALL raise a `ValueError` identifying the parameter name and its invalid value.

---

## Edge Cases & Failure Modes

| Edge Case | Expected Behavior |
|---|---|
| Data has exactly `is_bars + oos_bars` rows (minimum for 1 window) | Raises `ValueError` — minimum 2 windows required. |
| Anchored mode with many windows — final IS window covers 90%+ of data | Valid — anchored IS grows by design. OOS remains fixed size. |
| IS sweep returns all-NaN metrics (e.g., strategy generates zero trades on thin data) | Window marked `"no_valid_params"`, excluded from WFE, included in output. |
| OOS window has zero trades (strategy doesn't signal on that period) | Window marked `"completed"` with OOS trade metrics as NaN. Equity curve is flat. Included in aggregation (flat curve is valid OOS behavior). |
| Strategy's `ParameterSpace` has only 1 combination (single-value ranges) | Valid — each IS "sweep" runs 1 combination. WFA still tests it on OOS. No optimization occurs, but WFA measures generalization. |
| `optimization_metric` not found in computed metrics | `ValueError` raised before any window processing begins. |
| VectorbtAdapter raises mid-sweep on one window | Window marked `"error"`, logged, WFA continues with remaining windows. |
| All windows fail | `WalkForwardError` raised with summary of all errors. |
| `run_sensitivity=True` but `SensitivityAnalyzer` constructor arg is `None` | `ValueError` raised: sensitivity analysis requested but no SensitivityAnalyzer was provided. |
| Anchored mode + ratio-based input: IS ratio grows, OOS ratio fixed | IS ratio applies to the INITIAL IS size only; anchored growth is by OOS-bar-count steps, not by ratio. |
| Dataset has `synthetic` column (placeholder bars) | Handled transparently — `synthetic` column is ignored when converting to `dict[str, NDArray]` (only OHLCV columns extracted). |
| Negative WFE (OOS performance worse than zero while IS is positive) | Valid result — WFE can be negative. `wfe_interpretation` set to `"negative"`. |
| WFE > 1.0 (OOS outperforms IS on average) | Valid result — uncommon but possible. `wfe_interpretation` set to `"strong"`. |
| `strategy_class` has no `parameter_space` attribute | `ValueError` raised before any window processing — "strategy missing parameter_space attribute". |
| `ParameterSpace.params` is empty (zero parameters) | `ValueError` raised before any window processing — "walk-forward requires at least one optimizable parameter". |
| `start_date > end_date` | `ValueError` raised reporting the inverted date range. |
| `is_bars` or `wfe_threshold` is NaN/Inf | `ValueError` raised — "parameter must be finite". |
| `wfe_threshold=3.0` (unusually high) | Accepted with WARNING logged — "threshold above 2.0 is unusually high". WFE computed normally, `wfe_passed` almost certainly False. |
| `run_sensitivity=True` but constructor `sensitivity_analyzer=None` | `ValueError` raised before window processing — "sensitivity analysis requested but no SensitivityAnalyzer provided". |

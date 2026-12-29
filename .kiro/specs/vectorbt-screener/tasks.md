# Implementation Plan: Vectorbt Screener & Parameter Sweep (Feature 3.1)

## Overview

Leaf-first implementation of the vectorbt parameter sweep engine. Each layer builds strictly on predecessors — no forward references. Layer 0 contains pure-leaf modules with no internal dependencies; Layer 1 builds data models; Layer 2 adds processing logic; Layer 3 orchestrates the pipeline; Layer 4 provides integration and CLI wiring. Property-based tests (Hypothesis) validate correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Leaf modules (no internal dependencies)
  - [x] 1.1 Create `src/backtest/_types.py` with internal type aliases
    - Define `MetricFn` callable type alias: `Callable[[np.ndarray, np.ndarray | None], float]`
    - Define `ParamGrid` as `list[dict[str, float]]`
    - Define `EquityCurve` as `np.ndarray`
    - Define `TradePnLs` as `np.ndarray`
    - No external dependencies beyond numpy type stubs
    - **Requirement Trace**: Req 14.1, 14.3
    - **Files Modified**: `src/backtest/_types.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/backtest/_types.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add `SweepConfigurationError` and `SweepExecutionError` to error hierarchy
    - Add `SweepConfigurationError(ConfigurationError)` for grid/weight/config validation failures
    - Add `SweepExecutionError(Exception)` for non-recoverable sweep runtime failures
    - **Requirement Trace**: Req 13.1, 13.2
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.3 Add `[research]` optional dependency group to `pyproject.toml`
    - Add `[project.optional-dependencies] research = ["vectorbt>=0.26.0", "pandas>=2.0.0"]`
    - vectorbt remains isolated from base dependencies
    - **Requirement Trace**: Req 12.1
    - **Files Modified**: `pyproject.toml`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check pyproject.toml`
    - **Estimated Complexity**: Low

  - [x] 1.4 Create `tests/unit/backtest/__init__.py`
    - Empty `__init__.py` to make the test directory a package
    - **Requirement Trace**: N/A (test infrastructure)
    - **Files Modified**: `tests/unit/backtest/__init__.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest"`
    - **Estimated Complexity**: Low

  - [x] 1.5 Implement `verify_strategy_determinism()` in `src/strategy/validation_gate.py`
    - Implement public function `verify_strategy_determinism(strategy_class, synthetic_data=None, iterations=3) -> bool`
    - If `synthetic_data` is None, generate a default 100-bar OHLCV DataFrame with UTC DatetimeIndex
    - Instantiate strategy, call `generate_signals()` N times with identical data
    - Compare outputs for byte-identical results across all iterations
    - Return True if all iterations produce identical results, False otherwise
    - Add to module `__all__` exports
    - **Requirement Trace**: Req 13.3, 13.4
    - **Files Modified**: `src/strategy/validation_gate.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `python -c "from src.strategy.validation_gate import verify_strategy_determinism"`
    - **Estimated Complexity**: Medium

- [x] 2. Verify Layer 0
  - Ensure all tests pass: `ruff check src/backtest/_types.py src/core/errors.py` and verify zero violations.

- [x] 3. Layer 1 — Data models and signal rules
  - [x] 3.1 Implement `ParamRange` and signal rule types in `src/backtest/parameter_sweep.py`
    - Implement `ParamRange` Pydantic model with (start, stop, step) and `generate_values()` method
    - `generate_values()` uses `n_steps = int(round((stop - start) / step))` then list comprehension (NO while-loop)
    - Implement `model_validator` for invalid range rejection (start > stop with positive step, negative step)
    - Implement `SignalRule` base model and all subclasses: `CrossAbove`, `CrossBelow`, `ThresholdAbove`, `ThresholdBelow`, `TimeInBars`
    - Implement `IndicatorDef` Pydantic model with func, input_col, param_key, output_name, secondary_inputs
    - All models frozen (`model_config = {"frozen": True}`)
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 1.5, 1.7
    - **Files Modified**: `src/backtest/parameter_sweep.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/parameter_sweep.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.2 Write property tests for `ParamRange` and signal rule models
    - **Property 1: Range Generation Correctness** — generated values start at `start`, increment by `step`, all values <= `stop`; step==0 yields `[start]`
    - **Property 2: Invalid Range Rejection** — (start > stop with step > 0) OR (step < 0) raises `ValidationError`
    - Use Hypothesis strategies for generating valid/invalid float ranges
    - Test SignalRule JSON serialization/deserialization round-trip
    - Test IndicatorDef field validation (empty func name, missing output_name)
    - **Validates: Requirements 1.2, 1.3, 1.4, 1.5**
    - **Requirement Trace**: Req 1.2, 1.3, 1.4, 1.5
    - **Files Modified**: `tests/unit/backtest/test_parameter_sweep_models.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_parameter_sweep_models.py -v`
    - **Estimated Complexity**: Medium

  - [x] 3.3 Implement `ParameterSpace` model and grid construction in `src/backtest/parameter_sweep.py`
    - Implement `ParameterSpace` Pydantic model with `parameters: dict[str, ParamRange]`, `indicators: list[IndicatorDef]`, `entry_rule: SignalRule`, `exit_rule: SignalRule`
    - Implement `grid_cardinality()` method (product of individual range lengths)
    - Implement standalone `build_param_grid(space: ParameterSpace, max_grid_size: int) -> list[dict[str, float]]` that computes Cartesian product with size guard
    - Raise `SweepConfigurationError` if cardinality exceeds `max_grid_size`
    - **Requirement Trace**: Req 1.6, 1.8, 1.9
    - **Files Modified**: `src/backtest/parameter_sweep.py`
    - **Dependencies**: Tasks 1.2, 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/parameter_sweep.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.4 Write property tests for `ParameterSpace` and grid construction
    - **Property 3: ParameterSpace JSON Round-Trip** — `model_dump_json()` → `model_validate_json()` produces equivalent object
    - **Property 4: Grid Cardinality Invariant** — cardinality equals product of individual range value-list lengths
    - **Property 5: Grid Size Limit Enforcement** — grid exceeding `max_grid_size` raises error with actual vs configured limit
    - Use Hypothesis to generate random valid ParameterSpace instances
    - Test that Cartesian product length matches `grid_cardinality()`
    - Test error message format contains both actual count and max_grid_size
    - **Validates: Requirements 1.6, 1.8, 1.9**
    - **Requirement Trace**: Req 1.6, 1.8, 1.9
    - **Files Modified**: `tests/unit/backtest/test_parameter_space.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_parameter_space.py -v`
    - **Estimated Complexity**: Medium

  - [x] 3.5 Implement `SweepConfig` hierarchy in `src/backtest/parameter_sweep.py`
    - Implement `MetricWeights` model with 6 metric weights (default sum = 1.0) and `model_validator` rejecting non-positive sum
    - Implement `PolarityConfig` model with per-metric polarity literals
    - Implement `PruningConfig` model (min_trades, min_sharpe)
    - Implement `SelectionConfig` model (top_n, max_grid_size, max_memory_mb)
    - Implement root `SweepConfig` model composing all sub-models
    - Implement `load_sweep_config(path: Path) -> SweepConfig` using `yaml.safe_load()` + Pydantic validation
    - **Requirement Trace**: Req 11.1, 11.2, 11.3, 11.4
    - **Files Modified**: `src/backtest/parameter_sweep.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/parameter_sweep.py`
    - **Estimated Complexity**: Medium

  - [x] 3.6 Create default `research/sweep_config.yaml`
    - Define default weights (sharpe=0.30, sortino=0.20, max_drawdown=0.20, calmar=0.10, win_rate=0.10, profit_factor=0.10)
    - Define default polarity (max_drawdown=negative, rest=positive)
    - Define selection defaults (top_n=5, max_grid_size=100000, max_memory_mb=4096)
    - Define pruning defaults (min_trades=10, min_sharpe=0.0)
    - **Requirement Trace**: Req 11.1, 11.2
    - **Files Modified**: `research/sweep_config.yaml`
    - **Dependencies**: Task 3.5 must be complete
    - **Testing Criteria**: `python -c "from src.backtest.parameter_sweep import load_sweep_config; from pathlib import Path; load_sweep_config(Path('research/sweep_config.yaml'))"`
    - **Estimated Complexity**: Low

  - [x]* 3.7 Write unit and property tests for SweepConfig
    - **Property 16: Weight Validation Rejects Non-Positive Sum** — weights summing to <= 0 raises `ValidationError`
    - Test `load_sweep_config()` with valid YAML produces expected defaults
    - Test invalid YAML (missing keys, bad types) raises errors
    - Test `yaml.safe_load()` is used (not unsafe `yaml.load()`)
    - Hypothesis test: any MetricWeights with all non-negative values summing > 0 passes validation
    - Hypothesis test: any MetricWeights with sum <= 0 raises ValidationError
    - **Validates: Requirements 11.3, 11.4**
    - **Requirement Trace**: Req 11.3, 11.4
    - **Files Modified**: `tests/unit/backtest/test_sweep_config.py`
    - **Dependencies**: Tasks 3.5, 3.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sweep_config.py -v`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/backtest/parameter_sweep.py` & `pytest tests/unit/backtest/test_parameter_sweep_models.py tests/unit/backtest/test_parameter_space.py tests/unit/backtest/test_sweep_config.py -v` and verify 100% pass rate.

- [x] 5. Layer 2 — Processing modules (metrics, simulation, ranking)
  - [x] 5.1 Implement `src/backtest/metrics.py` with all 6 metric functions, registry, and `MetricsCalculator`
    - Implement `sharpe_ratio(equity_curve, trade_pnls)` — annualized mean/std of returns (252 days)
    - Implement `sortino_ratio(equity_curve, trade_pnls)` — annualized mean/downside_std (252 days)
    - Implement `max_drawdown(equity_curve, trade_pnls)` — largest peak-to-trough percentage decline
    - Implement `calmar_ratio(equity_curve, trade_pnls)` — annualized return / abs(max_drawdown), NaN if dd==0
    - Implement `win_rate(equity_curve, trade_pnls)` — profitable trades / total trades, NaN if zero trades
    - Implement `profit_factor(equity_curve, trade_pnls)` — gross profits / abs(gross losses), NaN if zero trades/losses
    - Define `METRIC_REGISTRY: dict[str, MetricFn]` mapping names to functions
    - Define `METRIC_POLARITY: dict[str, str]` with polarity defaults
    - Define `TRADING_DAYS_PER_YEAR: int = 252`
    - Implement `MetricsCalculator` class with `compute_all(equity_curve, trade_pnls) -> dict[str, float]` that routes to `METRIC_REGISTRY`
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, 5.10, 5.11
    - **Files Modified**: `src/backtest/metrics.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/metrics.py`
    - **Estimated Complexity**: High

  - [x]* 5.2 Write property tests for all metric functions
    - **Property 8: Metric Computation Parity** — each metric matches its independent reference formula
    - Hypothesis: for any monotonically increasing equity curve, sharpe > 0
    - Hypothesis: for any equity curve, max_drawdown <= 0
    - Hypothesis: for trade_pnls with all positive entries, win_rate == 1.0
    - Hypothesis: for trade_pnls with all negative entries, profit_factor is NaN or 0
    - Test edge cases: zero trades → NaN for win_rate/profit_factor
    - Test edge cases: constant equity curve → sharpe = 0 or NaN, max_drawdown = 0
    - Test MetricsCalculator.compute_all returns dict with all 6 metric keys
    - Verify annualization factor of sqrt(252) for Sharpe/Sortino
    - **Validates: Requirements 5.4, 5.5, 5.6, 5.7, 5.8, 5.9**
    - **Requirement Trace**: Req 5.4, 5.5, 5.6, 5.7, 5.8, 5.9
    - **Files Modified**: `tests/unit/backtest/test_metrics.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_metrics.py -v`
    - **Estimated Complexity**: High

  - [x] 5.3 Implement `src/backtest/_numpy_fallback.py` with portfolio simulation
    - Implement `simulate_portfolio(close, entries, exits, slippage_bps, commission_rate, commission_minimum, commission_maximum_pct, initial_capital)` returning (equity_curves, trade_pnls)
    - Implement `_apply_slippage(price, direction, bps)` — BUY: price*(1+bps/10000), SELL: price*(1-bps/10000)
    - Implement `_compute_commission(trade_value, shares, rate, minimum, maximum_pct)` — floor/cap enforcement: `max(minimum, min(shares * rate, trade_value * maximum_pct / 100))`
    - Support both 1-D (single combo) and 2-D (n_bars × n_combos) input arrays
    - ALL operations on `np.float64` arrays — no pandas objects accepted
    - Position state tracking: long-only with entry on True signal, exit on True signal
    - **Requirement Trace**: Req 4.6, 6.1, 6.2, 6.3, 6.4, 6.5
    - **Files Modified**: `src/backtest/_numpy_fallback.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/_numpy_fallback.py`
    - **Estimated Complexity**: High

  - [x]* 5.4 Write property tests for slippage and commission
    - **Property 9: Slippage Computation Correctness** — BUY at price*(1+bps/10000), SELL at price*(1-bps/10000)
    - **Property 10: Commission Bounds Enforcement** — commission >= minimum AND commission <= trade_value × maximum_pct/100
    - Hypothesis: for any positive price and bps, slippage(BUY) > price and slippage(SELL) < price
    - Hypothesis: for any trade_value, shares, rate, min, max_pct: min <= commission <= trade_value*max_pct/100
    - Test position tracking: entry followed by exit produces exactly one trade
    - Test no-entry scenario: equity stays at initial_capital
    - Test consecutive entries without exit: only first entry taken (long-only)
    - Test equity curve shape matches close array shape
    - **Validates: Requirements 6.1, 6.2, 6.4, 6.5**
    - **Requirement Trace**: Req 6.1, 6.2, 6.4, 6.5
    - **Files Modified**: `tests/unit/backtest/test_numpy_fallback.py`
    - **Dependencies**: Task 5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_numpy_fallback.py -v`
    - **Estimated Complexity**: High

  - [x] 5.5 Implement `RankingEngine` in `src/backtest/parameter_sweep.py`
    - Implement `RankingEngine.__init__(self, sweep_config: SweepConfig)`
    - Implement `rank(self, metrics: list[dict[str, float]]) -> list[tuple[int, float]]` returning (original_index, composite_score) descending
    - Implement `_normalize_min_max(self, values: np.ndarray) -> np.ndarray` mapping to [0, 1]
    - Implement `_apply_polarity(self, metric_name: str, values: np.ndarray) -> np.ndarray` — multiply by -1 for negative polarity
    - Handle all-NaN columns: skip metric from scoring
    - Handle zero-weight metrics: exclude from normalization and scoring
    - Handle all-identical values: normalize to 0.0 (avoid division by zero)
    - Validate that all non-zero weight metric names exist in METRIC_REGISTRY
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8
    - **Files Modified**: `src/backtest/parameter_sweep.py`
    - **Dependencies**: Tasks 3.5, 5.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/parameter_sweep.py`
    - **Estimated Complexity**: High

  - [x]* 5.6 Write property tests for RankingEngine
    - **Property 11: Normalization Produces Valid Range** — min-max yields values in [0.0, 1.0], min→0, max→1
    - **Property 12: Polarity Correction Inverts Ranking Direction** — least-negative max_drawdown gets highest score
    - **Property 13: Composite Score Is Dot Product** — score == sum(normalized_i × weight_i)
    - **Property 14: Ranking Is Descending by Composite Score** — output sorted non-increasing
    - **Property 15: Zero-Weight Metric Exclusion** — changing zero-weight metric values doesn't affect scores
    - Hypothesis: for any array with 2+ distinct values, normalized output in [0.0, 1.0]
    - Hypothesis: for any ranked output, scores[i] >= scores[i+1]
    - Test edge case: all candidates have NaN scores → empty result
    - Test edge case: single candidate → rank 0 with valid score
    - **Validates: Requirements 7.2, 7.3, 7.4, 7.5, 7.6**
    - **Requirement Trace**: Req 7.2, 7.3, 7.4, 7.5, 7.6
    - **Files Modified**: `tests/unit/backtest/test_ranking_engine.py`
    - **Dependencies**: Task 5.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_ranking_engine.py -v`
    - **Estimated Complexity**: High

- [x] 6. Verify Layer 2
  - Ensure all tests pass: `ruff check src/backtest/metrics.py src/backtest/_numpy_fallback.py src/backtest/parameter_sweep.py` & `pytest tests/unit/backtest/test_metrics.py tests/unit/backtest/test_numpy_fallback.py tests/unit/backtest/test_ranking_engine.py -v` and verify 100% pass rate.

- [x] 7. Checkpoint — Core engine foundations complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/ -v`

- [x] 8. Layer 3 — Orchestration (SweepEngine + VectorbtAdapter)
  - [x] 8.1 Implement `VectorbtAdapter` in `src/backtest/vectorbt_screener.py`
    - Implement `VectorbtAdapter.__init__(self, slippage_bps, commission_rate, commission_minimum, commission_maximum_pct)`
    - Implement `_compute_indicators(self, price_data, indicators, param_grid)` — compute all indicators for all parameter combinations, return dict mapping output_name → 2-D array (n_bars, n_combos)
    - Implement `_apply_signal_rules(self, indicator_outputs, entry_rule, exit_rule, param_grid)` — apply CrossAbove/CrossBelow/Threshold rules to produce (entries_2d, exits_2d) boolean arrays
    - For `TimeInBars` exit rule: upon entry at index t, suppress entries[t+1:t+N] and set exits[t+N]=True in a single forward pass (mutual exclusion)
    - Implement `execute_vectorized(self, price_data, param_grid, indicators, entry_rule, exit_rule)` — orchestrates indicator computation, signal rule application, and simulation dispatch
    - Implement `_run_vectorbt_simulation(self, close, entries, exits)` — deferred `import vectorbt` inside function body, run `vbt.Portfolio.from_signals` with friction
    - Implement `_run_numpy_fallback(self, close, entries, exits)` — delegates to `_numpy_fallback.simulate_portfolio()`
    - Detect numba availability at runtime; route to fallback if unavailable with WARNING log
    - ALL intermediate arrays MUST be `np.float64`
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 6.1, 6.2, 6.3
    - **Files Modified**: `src/backtest/vectorbt_screener.py`
    - **Dependencies**: Tasks 5.3, 5.1, 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/vectorbt_screener.py`
    - **Estimated Complexity**: High

  - [x]* 8.2 Write property and unit tests for VectorbtAdapter
    - **Property 22: Float64 Precision Invariant** — all intermediate arrays have dtype `np.float64`
    - Test `_compute_indicators` with mocked indicator functions returns correct shape arrays
    - Test `_apply_signal_rules` with CrossAbove produces correct boolean array (known input/output)
    - Test `_apply_signal_rules` with ThresholdAbove produces correct boolean array
    - Test `_apply_signal_rules` with TimeInBars produces mutual exclusion (entry suppression for N bars)
    - Test `execute_vectorized` routes to numpy fallback when vectorbt unavailable
    - Hypothesis: for any price array passed through compute_indicators, output dtype is float64
    - Test signal rule application with empty param_grid returns empty arrays
    - **Validates: Requirements 4.7**
    - **Requirement Trace**: Req 4.7
    - **Files Modified**: `tests/unit/backtest/test_vectorbt_adapter.py`
    - **Dependencies**: Task 8.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_vectorbt_adapter.py -v`
    - **Estimated Complexity**: High

  - [x] 8.3 Implement `SweepEngine` in `src/backtest/vectorbt_screener.py`
    - Implement `SweepEngine.__init__(self, system_config, sweep_config, parquet_store)`
    - Implement `run_sweep(self, strategy_class, symbols, bar_size, sec_type) -> dict[str, Path]`
    - Implement `_load_data(self, symbols, sec_type, bar_size)` — load from ParquetStore, validate UTC DatetimeIndex, compute common overlap, skip missing symbols with WARNING
    - Implement `_split_temporal(self, data, oos_ratio)` — chronological IS/OOS split using `floor(N * (1-R))`
    - Implement `_estimate_memory_mb(self, grid_size, symbol_count, bar_count, n_indicators)` — formula: `(5 + n_indicators + 3) * grid * bars * 8 * 3 / (1024*1024)` (3x safety multiplier)
    - Implement `_partition_grid(self, param_grid, max_memory_mb, symbol_count, bar_count, n_indicators)` — split into batches fitting memory budget
    - Implement `_write_results(self, results, metadata, output_dir, symbol)` — serialize to JSON via SweepOutput Pydantic model
    - Implement pruning step: filter candidates with trades < min_trades or sharpe < min_sharpe
    - Implement per-symbol error handling: catch exceptions, log ERROR, skip symbol, continue
    - Call `validate_strategy_module()` (Validation Gate VG-01–VG-05) before executing sweep
    - Call `verify_strategy_determinism()` before executing sweep; abort if False
    - Log total duration, symbols processed/skipped, total combinations at INFO on completion
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 4.8, 8.1, 8.2, 8.3, 8.4, 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 13.1, 13.2, 13.3, 13.4, 13.5, 13.6
    - **Files Modified**: `src/backtest/vectorbt_screener.py`
    - **Dependencies**: Tasks 8.1, 5.5, 3.5, 3.3, 1.5 must be complete
    - **Testing Criteria**: `ruff check src/backtest/vectorbt_screener.py`
    - **Estimated Complexity**: High

  - [x] 8.4 Implement output data models in `src/backtest/vectorbt_screener.py`
    - Implement `SweepMetadata` Pydantic model (strategy_name, symbol, bar_size, sec_type, source_hash, timestamp, oos_split_ratio, total_combinations, grid_batches)
    - `source_hash` field: SHA-256 hex digest of strategy source file content, computed at sweep start
    - Implement `MetricsProfile` Pydantic model (sharpe, sortino, max_drawdown, calmar, win_rate, profit_factor)
    - Implement `PerformanceProfile` Pydantic model (rank, parameters, is_metrics, oos_metrics, composite_score)
    - Implement `SweepOutput` Pydantic model (metadata, results)
    - **Requirement Trace**: Req 9.3, 9.4, 9.6
    - **Files Modified**: `src/backtest/vectorbt_screener.py`
    - **Dependencies**: Task 8.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/vectorbt_screener.py`
    - **Estimated Complexity**: Low

  - [x]* 8.5 Write property and unit tests for SweepEngine
    - **Property 6: Temporal Split Correctness** — IS contains first floor(N*(1-R)) bars, OOS contains rest, max(IS.index) < min(OOS.index)
    - **Property 7: Date Range Intersection** — common overlap == max(all starts) to min(all ends)
    - **Property 17: Top-N Selection Count** — exactly min(N, L) candidates selected for OOS
    - **Property 18: Output Sorted by IS Composite Score** — rank corresponds to non-increasing composite_score
    - **Property 19: Output Path Construction** — path == `research/optimized_params/{strategy}_{sec_type}/{bar_size}/{symbol}.json`
    - **Property 20: Output JSON Schema Conformance** — output validates against SweepOutput model
    - **Property 21: Per-Symbol Error Resilience** — exception on one symbol doesn't abort others
    - **Property 23: Memory Batching Fits Budget** — each batch's estimated memory <= max_memory_mb
    - Hypothesis: for any DataFrame length N and ratio R in (0,1), IS has floor(N*(1-R)) bars and OOS has the rest
    - Hypothesis: max(IS.index) < min(OOS.index) for any valid split
    - Test full pipeline with mocked ParquetStore and mocked VectorbtAdapter
    - Test per-symbol exception handling: inject exception on one symbol, verify others complete
    - Test output directory creation and JSON file writing
    - Test source_hash is valid SHA-256 hex string in output metadata
    - Test Validation Gate rejection: invalid strategy → exit before sweep
    - Test determinism verification: non-deterministic strategy → abort
    - **Validates: Requirements 2.5, 3.1, 3.5, 4.8, 8.1, 8.4, 9.1, 9.2, 9.3, 13.1, 13.3**
    - **Requirement Trace**: Req 2.5, 3.1, 3.5, 4.8, 8.1, 8.4, 9.1, 9.2, 9.3, 13.1, 13.3
    - **Files Modified**: `tests/unit/backtest/test_sweep_engine.py`
    - **Dependencies**: Tasks 8.3, 8.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sweep_engine.py -v`
    - **Estimated Complexity**: High

  - [x] 8.6 Implement DataAvailabilityReport and date range filtering in SweepEngine._load_data()
    - Add `start_date` and `end_date` optional parameters to `_load_data()`
    - Filter loaded DataFrames to [start_date, end_date] range if parameters provided
    - Implement `DataAvailabilityReport` Pydantic model with fully_available, partially_available, missing fields
    - Cross-reference requested symbols against ParquetStore.read() results
    - Return (data_dict, availability_report) tuple from _load_data()
    - **Requirement Trace**: Req 15.1, 15.2, 2.8, 2.9
    - **Files Modified**: `src/backtest/vectorbt_screener.py`
    - **Dependencies**: Task 8.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/vectorbt_screener.py`
    - **Estimated Complexity**: Medium

- [x] 9. Verify Layer 3
  - Ensure all tests pass: `ruff check src/backtest/vectorbt_screener.py` & `pytest tests/unit/backtest/test_vectorbt_adapter.py tests/unit/backtest/test_sweep_engine.py -v` and verify 100% pass rate.

- [x] 10. Checkpoint — Full engine pipeline complete
  - Ensure all tests pass, ask the user if questions arise.
  - `ruff check src/backtest/` & `pytest tests/unit/backtest/ -v`

- [x] 11. Layer 4 — Integration (CLI, package exports, end-to-end)
  - [x] 11.1 Add `sweep` subcommand to `research.py`
    - Replace the `backtest` stub subparser with `sweep` subcommand
    - Accept arguments: `--strategy` (name), `--symbols` (comma-separated), `--bar-size`, `--sec-type`, `--config-override` (optional path to sweep_config.yaml)
    - Accept `--start` (YYYYMMDD, optional) and `--end` (YYYYMMDD, optional, default today) date range parameters
    - Accept `--auto-download` flag (default off)
    - If --auto-download and data gaps detected: invoke `StandaloneDownloadService` as blocking pre-hook
    - If --auto-download but no IBKR connection: exit with code 1
    - If no --auto-download and gaps: log WARNING, proceed with available data
    - Strategy resolution: construct path as `src/strategy/implementations/{name}.py`, call `validate_strategy_module(path)` for VG-01–VG-05 validation
    - Load and validate SystemConfig and SweepConfig
    - Construct `ParquetStore` and `SweepEngine`, invoke `run_sweep()`
    - Handle `ImportError` for vectorbt (exit 1 with install instructions)
    - Handle `SweepConfigurationError` (exit 1 with error details)
    - Log progress at INFO level with domain tag `[SYSTEM.DATA]` including: symbols processed, parameter combinations, elapsed time
    - **Requirement Trace**: Req 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 15.3, 15.4, 15.5, 15.6, 15.7, 15.8
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 8.3, 8.6 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Medium

  - [x]* 11.2 Write unit tests for CLI argument parsing
    - Test `_build_parser()` accepts all sweep arguments
    - Test missing --strategy exits with code 1
    - Test invalid strategy name (non-existent) exits with code 1
    - Test invalid sweep_config.yaml path exits with code 1
    - Test valid arguments construct correct Namespace
    - **Validates: Requirements 10.1, 10.5, 10.6**
    - **Requirement Trace**: Req 10.1, 10.5, 10.6
    - **Files Modified**: `tests/unit/backtest/test_sweep_cli.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sweep_cli.py -v`
    - **Estimated Complexity**: Medium

  - [x] 11.3 Create `src/backtest/__init__.py` with public API exports
    - Define `__all__` list (alphabetically sorted): `["DataAvailabilityReport", "MetricsCalculator", "MetricsProfile", "ParameterSpace", "ParamRange", "PerformanceProfile", "RankingEngine", "SweepConfig", "SweepEngine", "SweepMetadata", "SweepOutput", "VectorbtAdapter"]`
    - Import all public classes from submodules
    - Do NOT import from `src/live/`, `src/dashboard/`, or `src/notifications/`
    - **Requirement Trace**: Req 14.1, 14.2, 14.3
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Tasks 8.3, 8.6, 5.5, 5.1, 5.3 must be complete
    - **Testing Criteria**: `python -c "from src.backtest import __all__; assert __all__ == sorted(__all__)"`
    - **Estimated Complexity**: Low

- [x] 12. Verify Layer 4
  - Ensure all tests pass: `ruff check src/backtest/ research.py` & `pytest tests/unit/backtest/ -v` and verify 100% pass rate.

- [x] 13. Integration tests with real IBKR data shape
  - [x]* 13.1 Write integration test with real Parquet data (proper IBKR shape)
    - Use actual downloaded OHLCV data from ParquetStore (or fixture data matching exact IBKR shape: UTC DatetimeIndex, float64 columns named open/high/low/close/volume)
    - Verify full sweep pipeline end-to-end with real price structure
    - All mock data MUST use UTC DatetimeIndex, float64 OHLCV columns, same column names as IBKR data
    - Test a trivial strategy (e.g., SMA crossover) through complete sweep → rank → OOS → JSON output
    - Verify output JSON validates against SweepOutput schema
    - Verify source_hash present and is valid SHA-256 hex string
    - Mark with `@pytest.mark.integration`
    - **Requirement Trace**: Req 2.1, 4.2, 9.3, 9.4
    - **Files Modified**: `tests/integration/backtest/test_sweep_integration.py`
    - **Dependencies**: All implementation tasks complete
    - **Testing Criteria**: `pytest tests/integration/backtest/test_sweep_integration.py -v -m integration`
    - **Estimated Complexity**: High

  - [x]* 13.2 Write live connection integration test
    - Use real IBKR connection to download actual price data via ParquetStore
    - Execute a minimal sweep (2 parameters, 1 symbol, small grid) with live data
    - Verify end-to-end pipeline produces valid JSON output with real market prices
    - Mark with `@pytest.mark.live_connection`
    - Skip gracefully if no IBKR connection available (`pytest.importorskip` or connection check)
    - **Requirement Trace**: Req 2.1, 4.2, 9.1
    - **Files Modified**: `tests/integration/backtest/test_sweep_live.py`
    - **Dependencies**: All implementation tasks complete, IBKR connection available
    - **Testing Criteria**: `pytest tests/integration/backtest/test_sweep_live.py -v -m live_connection`
    - **Estimated Complexity**: High

  - [x]* 13.3 Write integration test for auto-download pre-hook
    - Test that --auto-download flag triggers StandaloneDownloadService for missing symbols
    - Test graceful handling when IBKR connection is unavailable (mock connection failure)
    - Test that re-verification after download confirms data availability
    - Test that already-available symbols skip download entirely
    - Mark with `@pytest.mark.integration`
    - **Requirement Trace**: Req 15.4, 15.6, 15.7, 15.8
    - **Files Modified**: `tests/integration/backtest/test_auto_download.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/integration/backtest/test_auto_download.py -v -m integration`
    - **Estimated Complexity**: High

- [x] 13.5 Extended metrics & trade statistics in sweep output
  - [x] 13.5.1 Extend `_simulate_single()` to return per-trade records
    - Change return type to include a structured trades array: (entry_bar, exit_bar, entry_price, exit_price, pnl, return_pct, duration_bars)
    - Track entry/exit bar indices alongside existing PnL tracking
    - Compute per-trade return percentage: `(exit_price - entry_price) / entry_price * 100`
    - Compute duration in bars: `exit_bar - entry_bar`
    - Return as structured numpy dtype array for efficient downstream aggregation
    - **Requirement Trace**: Extended metrics requirement
    - **Files Modified**: `src/backtest/_numpy_fallback.py`
    - **Dependencies**: Task 13 complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_numpy_fallback.py -v`
    - **Estimated Complexity**: Medium

  - [x] 13.5.2 Add new metric functions to `src/backtest/metrics.py`
    - Implement `total_return(equity_curve, trade_pnls) -> float` — `(final - initial) / initial`
    - Implement `cagr(equity_curve, trade_pnls) -> float` — compound annual growth rate assuming 252 bars/year
    - Implement `num_trades(equity_curve, trade_pnls) -> float` — count of completed round-trips
    - Implement `avg_win_pct(equity_curve, trade_pnls) -> float` — mean return % of winning trades
    - Implement `avg_loss_pct(equity_curve, trade_pnls) -> float` — mean return % of losing trades (negative)
    - Implement `avg_win_dollars(equity_curve, trade_pnls) -> float` — mean dollar PnL of winners
    - Implement `avg_loss_dollars(equity_curve, trade_pnls) -> float` — mean dollar PnL of losers (negative)
    - Implement `avg_return_per_trade(equity_curve, trade_pnls) -> float` — mean PnL across all trades
    - Implement `avg_winner_duration(equity_curve, trade_pnls) -> float` — mean bars held for winners
    - Implement `avg_loser_duration(equity_curve, trade_pnls) -> float` — mean bars held for losers
    - Implement `avg_drawdown(equity_curve, trade_pnls) -> float` — mean of all drawdown troughs
    - Implement `max_drawdown_duration(equity_curve, trade_pnls) -> float` — longest DD period in bars
    - Implement `return_mean(equity_curve, trade_pnls) -> float` — arithmetic mean of bar returns
    - Implement `return_volatility(equity_curve, trade_pnls) -> float` — std dev of bar returns
    - Implement `time_in_market_pct(equity_curve, trade_pnls) -> float` — total bars in position / total bars * 100
    - Register all new metrics in `METRIC_REGISTRY` and `METRIC_POLARITY`
    - New functions accept `trade_records` structured array via an extended signature or use trade_pnls + equity_curve to derive
    - **Requirement Trace**: Extended metrics requirement
    - **Files Modified**: `src/backtest/metrics.py`
    - **Dependencies**: Task 13.5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_metrics.py -v`
    - **Estimated Complexity**: High

  - [x] 13.5.3 Extend `MetricsProfile` and `SweepOutput` Pydantic models
    - Add all new metric fields to `MetricsProfile` with appropriate float types
    - Ensure backward compatibility: new fields default to NaN for results missing trade data
    - Update `MetricsCalculator.compute_all()` to route to new functions
    - **Requirement Trace**: Extended metrics requirement
    - **Files Modified**: `src/backtest/vectorbt_screener.py`
    - **Dependencies**: Task 13.5.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/vectorbt_screener.py`
    - **Estimated Complexity**: Medium

  - [x] 13.5.4 Wire trade records through VectorbtAdapter and SweepEngine
    - Update `VectorbtAdapter._run_numpy_fallback()` to capture and pass trade records
    - Update `SweepEngine._process_symbol()` to pass trade records to MetricsCalculator
    - Ensure trade duration + return % data flows from simulation → metrics → JSON output
    - **Requirement Trace**: Extended metrics requirement
    - **Files Modified**: `src/backtest/vectorbt_screener.py`, `src/backtest/_numpy_fallback.py`
    - **Dependencies**: Task 13.5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_sweep_engine.py tests/unit/backtest/test_vectorbt_adapter.py -v`
    - **Estimated Complexity**: Medium

  - [x] 13.5.5 Update `RankingEngine` and `SweepConfig` for new metrics
    - Add new metric weights to `MetricWeights` model (all default 0.0 — opt-in for ranking)
    - Add polarity entries for new metrics in `PolarityConfig`
    - RankingEngine already handles zero-weight exclusion — no logic change needed
    - Update `research/sweep_config.yaml` with new fields (weight 0.0 = info only, not ranked)
    - **Requirement Trace**: Extended metrics requirement
    - **Files Modified**: `src/backtest/parameter_sweep.py`, `research/sweep_config.yaml`
    - **Dependencies**: Task 13.5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_ranking_engine.py tests/unit/backtest/test_sweep_config.py -v`
    - **Estimated Complexity**: Medium

  - [x] 13.5.6 Write unit tests for all new metric functions
    - Test `total_return`: known equity curve → exact expected value
    - Test `cagr`: known curve length + return → verify annualization formula
    - Test `num_trades`: verify matches length of trade_pnls array
    - Test `avg_win_pct` / `avg_loss_pct`: known trade records → exact values
    - Test `avg_winner_duration` / `avg_loser_duration`: known records → exact values
    - Test `max_drawdown_duration`: known DD pattern → expected bar count
    - Test `time_in_market_pct`: known entries/exits → expected percentage
    - Test edge cases: zero trades, all winners, all losers, single bar
    - **Requirement Trace**: Extended metrics requirement
    - **Files Modified**: `tests/unit/backtest/test_metrics_extended.py`
    - **Dependencies**: Task 13.5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_metrics_extended.py -v`
    - **Estimated Complexity**: High

  - [x] 13.5.7 Run full integration test with extended metrics
    - Re-run integration test and verify AAPL.json output includes all new fields
    - Verify new fields have plausible values (non-NaN where trades exist)
    - **Requirement Trace**: Extended metrics requirement
    - **Files Modified**: `tests/integration/backtest/test_sweep_integration.py`
    - **Dependencies**: Task 13.5.6 must be complete
    - **Testing Criteria**: `pytest tests/integration/backtest/test_sweep_integration.py -v -m integration`
    - **Estimated Complexity**: Low

- [x] 14. Final checkpoint — Full lint and test suite
  - Ensure all tests pass: `ruff check src/backtest/ src/core/errors.py research.py` & `pytest tests/unit/backtest/ -v`
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from the design document (24 properties mapped)
- Unit tests validate specific examples and edge cases
- All mock data in tests MUST match exact IBKR data shape: UTC DatetimeIndex, float64 OHLCV columns (open, high, low, close, volume)
- `src/backtest/` does not exist yet — Task 1.1 creates the directory implicitly
- `tests/unit/backtest/` does not exist yet — Task 1.4 creates the package explicitly
- The `research` optional dependency group isolates vectorbt from the base environment
- `verify_strategy_determinism()` is implemented in the existing `src/strategy/validation_gate.py` (Task 1.5)
- `MetricsCalculator` is a thin stateless wrapper over METRIC_REGISTRY (Task 5.1)
- `source_hash` (SHA-256) is computed from strategy source file at sweep start and stored in output JSON metadata
- TimeInBars signal rule uses single forward pass mutual exclusion: suppress entries for N bars after each entry, place exit at t+N
- Memory estimation uses 3x safety multiplier: `(5 + n_indicators + 3) * grid * bars * 8 * 3` bytes
- `generate_values()` uses deterministic `n_steps = int(round((stop-start)/step))` — no while-loop accumulation

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.3", "1.4", "1.5"] },
    { "id": 1, "tasks": ["3.1"] },
    { "id": 2, "tasks": ["3.2", "3.3"] },
    { "id": 3, "tasks": ["3.4", "3.5", "5.1", "5.3"] },
    { "id": 4, "tasks": ["3.6", "3.7", "5.2", "5.4", "5.5"] },
    { "id": 5, "tasks": ["5.6", "8.1"] },
    { "id": 6, "tasks": ["8.2", "8.3"] },
    { "id": 7, "tasks": ["8.4", "8.6"] },
    { "id": 8, "tasks": ["8.5", "11.1", "11.3"] },
    { "id": 9, "tasks": ["11.2", "13.1", "13.2", "13.3"] }
  ]
}
```


---

## Deferred Extension: Position Sizing Evaluation (Feature 3.4b)

**Status**: Models defined. Execution engine deferred to after Evaluation Pipeline (3.4).

### Preparatory Work Completed in Feature 3.1

- [x] 14. Position sizing preparatory infrastructure
  - [x] 14.1 Create `src/backtest/sizing_rules.py` with Pydantic model hierarchy
    - Define `FixedFractionalRule` model (risk_pct parameter)
    - Define `ATRScaledRule` model (atr_period, risk_pct, atr_multiplier parameters)
    - Define `VolatilityTargetingRule` model (target_vol, lookback_days parameters)
    - Define `FractionalKellyRule` model (kelly_fraction, lookback_trades parameters)
    - Define `SizingRuleConfig` discriminated union type
    - Define `SizingMetricsRow` and `SizingComparisonReport` output models
    - All models frozen, validated via Field constraints
    - **Files Modified**: `src/backtest/sizing_rules.py`
    - **Testing Criteria**: `ruff check src/backtest/sizing_rules.py`
    - **Estimated Complexity**: Low

  - [x] 14.2 Add `sizing` CLI stub to `research.py`
    - Add `sizing` subcommand parser with all argument definitions
    - Route to "not yet implemented" message (deferred to Feature 3.4b)
    - Arguments: --strategy, --rules, --symbols, --bar-size, --risk-pct, --atr-period, --atr-multiplier, --target-vol, --lookback-days, --kelly-fraction, --lookback-trades, --select
    - **Files Modified**: `research.py`
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Low

  - [x] 14.3 Create steering documentation
    - `.kiro/steering/position_sizing_evaluation.md` — full framework spec
    - Updated `.kiro/steering/spec_phase_issues.md` — issues #16, #17, #18
    - **Files Modified**: `.kiro/steering/position_sizing_evaluation.md`, `.kiro/steering/spec_phase_issues.md`
    - **Estimated Complexity**: Low

### Work Deferred to Feature 3.4b

The following tasks require the Strategy Registry DB (Feature 3.3/3.4) to exist:

- [ ] 15. Sizing evaluation engine implementation
  - [ ] 15.1 Implement `SizingEvaluator` class in `src/backtest/sizing_rules.py`
    - Load strategy parameters from Registry DB
    - Reconstruct OOS data slice using stored `oos_split_ratio` and `oos_bar_count`
    - Compute ATR for stop-loss distance (default: ATR(14) * multiplier)
    - Implement vectorized simulation for each sizing rule
    - Generate `SizingComparisonReport` comparing all rules vs. all-in baseline
    - **Dependencies**: Strategy Registry DB (Feature 3.3/3.4)

  - [ ] 15.2 Wire `sizing` CLI subcommand to `SizingEvaluator`
    - Replace stub with actual execution
    - Parse --rules into `SizingRuleConfig` instances
    - Display comparison report as formatted table
    - Implement --select to persist chosen rule to Registry DB
    - **Dependencies**: Task 15.1

  - [ ] 15.3 Dashboard sizing panel (Feature 6.2)
    - Routes: GET/POST /sizing/{strategy_name}
    - HTMX comparison table with best-per-metric highlighting
    - "Select" button persists to registry
    - **Dependencies**: Feature 6.2 base dashboard

# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---------------|-----------|--------------------------|
| spec_generation_framework.md | PRIMARY | §7 Backtesting Pipeline canonical data flow, §9 Build Order (Feature 3.1 dependencies), anti-overengineering |
| contracts.md | PRIMARY | §2 BaseStrategy interface, §3 DataFrame-to-Array boundary, §7 Determinism verification, §8 Polymorphic evaluation, §9 Friction fidelity |
| tech_constraints.md | PRIMARY | §1 float64 precision for signal/indicator layer, §4 Dependency management (vectorbt in [research] extras), §5 Test coverage |
| product_requirements.md | PRIMARY | BT-02 Parameter sweep, BT-03 Metrics, BT-05 Slippage/costs, BT-07 IS/OOS split, config.yaml backtest section |
| architecture.md | PRIMARY | §3 src/backtest/ module responsibilities, §4 Cross-contamination prevention (no live↔backtest imports), §5 Backtest execution native host |
| data_pipeline.md | SECONDARY | §5 Canonical DataFrame schema (OHLCV float64, UTC DatetimeIndex), Parquet store layout |
| execution_live.md | NOT APPLICABLE | Feature 3.1 is research-only; no live order routing or risk gates apply |
| spec_phase_issues.md | SECONDARY | #10 Zipline Python 3.12 (vectorbt confirmed OK), #11 _atr() helper (resolved — strategies import from src/indicators/core) |

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance to Feature 3.1 | Resolution |
|---------|-------|--------------------------|------------|
| #10 | Zipline Python 3.12 Compatibility | Directly relevant — vectorbt must run on Python 3.12+ | RESOLVED: vectorbt v1.0.0 confirmed compatible with Python 3.12 (numba>=0.60). No version downgrade required. Zipline compatibility is deferred to Feature 3.2. |
| #11 | `_atr()` Helper Method | Tangentially relevant — strategies using ATR in sweeps need indicator access | RESOLVED: Strategies import `atr` from `src/indicators/core`. No private helper on BaseStrategy. The sweep engine uses the existing indicator library. |
| #7 | `on_fill()` Responsibility Boundary | Not directly relevant | NOT APPLICABLE: The sweep engine does not invoke `on_fill()` — vectorbt simulates fills internally. |
| #1 | `on_bar()` Engine Dispatch Hooks | Not relevant for research path | NOT APPLICABLE: The sweep engine translates `generate_signals()` directly to vectorbt arrays. Engine dispatch hooks are live-only (Feature 5.1). |
| #2 | Capital Weight Binding | Not relevant | NOT APPLICABLE: Sweep uses full capital per simulation; weight binding is live-only. |

## Introduction

This document specifies the Vectorbt Screener & Parameter Sweep engine (Feature 3.1). The system screens trading strategies across multiple symbols and parameter combinations using vectorbt's vectorized backtesting capabilities. It reads historical OHLCV data from the Parquet store, executes multi-dimensional parameter sweeps over a coordinate grid, computes institutional-grade performance metrics with transaction friction applied, performs IS/OOS temporal split validation, ranks candidates using configurable weighted multi-criteria scoring, and outputs results to structured JSON files. The screener is invoked exclusively through the `research.py` CLI and never loaded in the live execution environment.

## Glossary

- **Sweep_Engine**: The orchestration component (`src/backtest/vectorbt_screener.py`) that coordinates parameter grid construction, vectorized backtest execution, metric computation, ranking, and output serialization.
- **Vectorbt_Adapter**: The translation layer (`src/backtest/vectorbt_screener.py`) that converts BaseStrategy signal logic into vectorbt-compatible entry/exit arrays for vectorized simulation.
- **Metrics_Calculator**: The component (`src/backtest/metrics.py`) that computes the six institutional performance metrics from equity curves and trade records.
- **Parameter_Space**: A standalone Pydantic model (`src/backtest/parameter_sweep.py`) that defines per-strategy parameter names, types, and ranges using (start, stop, step) tuples.
- **Ranking_Engine**: The component (`src/backtest/parameter_sweep.py`) that normalizes metric scores and applies a configurable weighted dot-product to rank parameter candidates.
- **Parquet_Store**: The existing data layer (`src/data/historical/parquet_store.py`) providing OHLCV DataFrames with UTC DatetimeIndex.
- **IS_Segment**: The In-Sample portion of the data (first 70% chronological) used for parameter optimization.
- **OOS_Segment**: The Out-of-Sample portion of the data (last 30% chronological) used for validation of top candidates.
- **Coordinate_Grid**: The Cartesian product of all parameter ranges, where each axis represents one parameter's discrete values generated from its (start, stop, step) range.
- **Friction**: The combined cost of transaction commissions and slippage applied to every simulated trade.
- **Sweep_Config**: The research-isolated YAML configuration (`research/sweep_config.yaml`) governing metric weights, normalization method, top-N count, and pruning thresholds.
- **Performance_Profile**: A JSON object containing a parameter combination and its associated metric values for both IS and OOS segments.
- **Data_Availability_Report**: A structured report produced by the Sweep_Engine indicating which requested symbols have full data coverage, partial coverage, or no data at all in the Parquet_Store.
- **StandaloneDownloadService**: The existing download orchestration service (`src/data/historical/download_service.py`) capable of fetching historical OHLCV data from IBKR with proper pacing enforcement.

## Requirements

### Requirement 1: Parameter Space Definition

**User Story:** As a quantitative researcher, I want to define parameter ranges for each strategy using (start, stop, step) tuples, so that the sweep engine can construct a complete coordinate grid for optimization.

#### Acceptance Criteria

1. THE Parameter_Space SHALL define each parameter as a tuple of (start, stop, step) where start, stop, and step are numeric values.
2. WHEN step equals zero for a parameter, THE Parameter_Space SHALL treat the start value as a single fixed value for that parameter (single-pass mode).
3. WHEN step is greater than zero, THE Parameter_Space SHALL generate discrete values from start (inclusive) to stop (inclusive) at the specified step interval.
4. IF a parameter has start greater than stop with a positive step, THEN THE Parameter_Space SHALL reject the definition with a descriptive validation error.
5. IF a parameter has step less than zero, THEN THE Parameter_Space SHALL reject the definition with a descriptive validation error.
6. THE Parameter_Space SHALL be a standalone Pydantic BaseModel that is JSON-serializable and independent from BaseStrategy.
7. THE Parameter_Space SHALL reject hand-picked isolated coordinate lists and accept only (start, stop, step) range definitions.
8. WHEN multiple parameters have valid ranges, THE Sweep_Engine SHALL construct the Coordinate_Grid as the Cartesian product of all individual parameter value sequences.
9. IF the total Coordinate_Grid cardinality (product of all parameter range lengths) exceeds the max_grid_size limit (read from Sweep_Config, default 100,000), THEN THE Parameter_Space SHALL reject the grid construction with a descriptive error stating the actual cardinality versus the configured maximum.

### Requirement 2: Multi-Symbol Data Loading

**User Story:** As a quantitative researcher, I want the sweep engine to load OHLCV data for multiple symbols simultaneously, so that I can screen a strategy across an entire universe in a single vectorized pass.

#### Acceptance Criteria

1. THE Sweep_Engine SHALL read OHLCV DataFrames from the Parquet_Store for each requested symbol, security type, and bar size combination.
2. THE Sweep_Engine SHALL construct a combined DataFrame with MultiIndex columns of [Symbol, PriceAttribute] for vectorized multi-symbol execution.
3. IF a requested symbol has no data in the Parquet_Store, THEN THE Sweep_Engine SHALL log a WARNING and exclude that symbol from the sweep without halting the batch.
4. THE Sweep_Engine SHALL validate that all loaded DataFrames share the same bar size and have a UTC DatetimeIndex before combining.
5. IF loaded DataFrames have non-overlapping date ranges, THEN THE Sweep_Engine SHALL use only the common overlapping date range across all symbols.
6. IF no symbols successfully load from the Parquet_Store (all requested symbols either missing or excluded), THEN THE Sweep_Engine SHALL log an ERROR and exit with code 1.
7. WHEN the common overlapping date range is shorter than any individual symbol's full range, THE Sweep_Engine SHALL log a WARNING stating the common overlap period and the number of bars discarded per symbol.
8. WHEN --start and/or --end date parameters are provided, THE Sweep_Engine SHALL filter loaded DataFrames to the specified date range before constructing the multi-symbol matrix.
9. THE Sweep_Engine SHALL return a data availability report from _load_data() indicating: symbols successfully loaded, symbols with partial coverage (data exists but does not span the full requested range), and symbols with no data at all.

### Requirement 3: IS/OOS Temporal Split

**User Story:** As a quantitative researcher, I want the data split into in-sample and out-of-sample segments chronologically, so that I can validate optimized parameters on unseen data to detect overfitting.

#### Acceptance Criteria

1. THE Sweep_Engine SHALL split each symbol's data chronologically with the first 70% of bars as IS_Segment and the last 30% as OOS_Segment.
2. THE Sweep_Engine SHALL read the split ratio from `config.yaml → backtest.oos_split_ratio` (default 0.3 for OOS).
3. THE Sweep_Engine SHALL execute the parameter sweep exclusively on the IS_Segment.
4. THE Sweep_Engine SHALL validate only the top-N ranked candidates on the OOS_Segment.
5. THE Sweep_Engine SHALL use temporal (chronological) splitting only and reject any other split method for this pipeline.
6. IF the IS_Segment contains fewer bars than the strategy's min_warmup_bars, THEN THE Sweep_Engine SHALL skip that symbol with a WARNING log.

### Requirement 4: Vectorized Backtest Execution

**User Story:** As a quantitative researcher, I want the engine to execute all parameter combinations in a single vectorized pass via vectorbt, so that the screening completes in minutes rather than hours.

#### Acceptance Criteria

1. THE Vectorbt_Adapter SHALL translate a BaseStrategy's generate_signals method into vectorbt-compatible entry and exit boolean arrays for each parameter combination.
2. THE Vectorbt_Adapter SHALL execute all parameter combinations for each symbol in a single vectorized vectorbt Portfolio simulation call per symbol.
3. THE Vectorbt_Adapter SHALL apply transaction Friction (commissions plus slippage) to every simulated trade during the vectorized simulation.
4. THE Vectorbt_Adapter SHALL read slippage from `config.yaml → backtest.default_slippage_bps` (default 2 basis points per side).
5. THE Vectorbt_Adapter SHALL read the transaction cost model and rates from `config.yaml → backtest.transaction_costs` for the appropriate security type.
6. IF numba JIT compilation fails at import time, THEN THE Vectorbt_Adapter SHALL fall back to a pure NumPy array computation path and log a WARNING. The fallback computation kernels (signal generation, portfolio simulation, and metric calculation) SHALL operate exclusively on np.ndarray (float64) inputs and SHALL NOT accept or process pd.Series, pd.DataFrame, or any Pandas-backed objects. Pandas objects are permitted only in the data loading layer prior to array extraction.
7. THE Vectorbt_Adapter SHALL use float64 precision for all price arrays and indicator computations during the simulation.
8. IF the estimated memory footprint of the vectorized simulation (grid_size × symbol_count × bar_count × 8 bytes per float64 element) exceeds the max_memory_mb limit (read from Sweep_Config, default 4096 MB), THEN THE Sweep_Engine SHALL log a WARNING with the estimated memory requirement and partition the parameter grid into sequential batches that each fit within the memory budget. Each batch SHALL be executed as an independent vectorized pass, and ranked results SHALL be merged across batches before final ranking.

### Requirement 5: Metrics Computation

**User Story:** As a quantitative researcher, I want the engine to compute a comprehensive suite of institutional performance metrics for every candidate, so that I can evaluate strategy quality from multiple perspectives.

#### Acceptance Criteria

1. THE Metrics_Calculator SHALL compute the following six metrics for each parameter-symbol combination: Sharpe ratio, Sortino ratio, maximum drawdown, Calmar ratio, win rate, and profit factor.
2. THE Metrics_Calculator SHALL compute all metrics from post-friction equity curves and trade records (commissions and slippage already applied).
3. THE Metrics_Calculator SHALL use annualized returns for Sharpe and Sortino ratio calculations assuming 252 trading days per year.
4. THE Metrics_Calculator SHALL compute Sharpe ratio as annualized mean excess return divided by annualized standard deviation of returns.
5. THE Metrics_Calculator SHALL compute Sortino ratio as annualized mean excess return divided by annualized downside deviation (using zero as the threshold).
6. THE Metrics_Calculator SHALL compute maximum drawdown as the largest peak-to-trough percentage decline in the equity curve.
7. THE Metrics_Calculator SHALL compute Calmar ratio as annualized return divided by the absolute value of maximum drawdown.
8. THE Metrics_Calculator SHALL compute win rate as the count of profitable trades divided by total trade count.
9. THE Metrics_Calculator SHALL compute profit factor as gross profits divided by the absolute value of gross losses.
10. IF a candidate has zero trades, THEN THE Metrics_Calculator SHALL assign NaN to all trade-dependent metrics (win rate, profit factor) and zero to return-based metrics.
11. IF maximum drawdown is zero, THEN THE Metrics_Calculator SHALL assign NaN to Calmar ratio to avoid division by zero.

### Requirement 6: Transaction Friction Application

**User Story:** As a quantitative researcher, I want realistic transaction costs and slippage applied to every simulated trade, so that performance metrics reflect achievable real-world results.

#### Acceptance Criteria

1. THE Vectorbt_Adapter SHALL apply slippage as adverse price movement on every entry and exit: BUY fills at price plus slippage, SELL fills at price minus slippage.
2. THE Vectorbt_Adapter SHALL compute slippage in basis points of the trade price (default 2 bps per side from config).
3. THE Vectorbt_Adapter SHALL apply the tiered commission model from `config.yaml → backtest.transaction_costs` matching the security type of the symbols being swept.
4. THE Vectorbt_Adapter SHALL enforce the minimum commission floor per order as defined in the transaction cost configuration.
5. THE Vectorbt_Adapter SHALL enforce the maximum commission cap as a percentage of trade value as defined in the transaction cost configuration.
6. THE Sweep_Engine SHALL compute all ranking metrics exclusively from post-friction results; pre-friction metrics are never used for ranking.

### Requirement 7: Multi-Criteria Weighted Ranking

**User Story:** As a quantitative researcher, I want to rank parameter candidates using a configurable weighted scoring system, so that I can prioritize different performance characteristics depending on my research goals.

#### Acceptance Criteria

1. THE Ranking_Engine SHALL read metric weights from `research/sweep_config.yaml` as a dictionary mapping metric names to numeric weight values.
2. THE Ranking_Engine SHALL normalize each metric's values across all candidates before applying weights using the normalization method specified in Sweep_Config.
3. THE Ranking_Engine SHALL apply polarity correction before normalization: metrics where higher values indicate worse performance (maximum drawdown) SHALL be multiplied by -1 so that less-negative drawdowns produce higher normalized scores. The polarity mapping SHALL be configurable in Sweep_Config with defaults: sharpe=positive, sortino=positive, max_drawdown=negative, calmar=positive, win_rate=positive, profit_factor=positive.
4. THE Ranking_Engine SHALL compute the composite score for each candidate as the dot product of the normalized metric vector and the weight vector.
5. THE Ranking_Engine SHALL rank candidates in descending order of composite score.
6. WHEN a metric weight is set to zero in Sweep_Config, THE Ranking_Engine SHALL exclude that metric from the normalization and scoring computation.
7. THE Ranking_Engine SHALL validate that all non-zero weights reference valid metric names from the six supported metrics.
8. IF all candidates for a symbol have NaN scores, THEN THE Ranking_Engine SHALL produce an empty result set for that symbol with a WARNING log.

### Requirement 8: Top-N Selection and OOS Validation

**User Story:** As a quantitative researcher, I want only the top-N candidates from IS optimization validated on OOS data, so that I minimize computational cost while still detecting overfitting.

#### Acceptance Criteria

1. THE Sweep_Engine SHALL select the top-N candidates per symbol from IS ranking, where N is read from Sweep_Config (default 5).
2. THE Sweep_Engine SHALL execute the top-N parameter combinations on the OOS_Segment for each symbol and compute the full metrics suite.
3. THE Sweep_Engine SHALL include both IS and OOS metrics in the output Performance_Profile for each validated candidate.
4. THE Sweep_Engine SHALL rank the final output by IS composite score (OOS metrics are for validation and inspection, not re-ranking).

### Requirement 9: Output Serialization

**User Story:** As a quantitative researcher, I want sweep results written to structured JSON files in a predictable directory layout, so that downstream pipelines and future UI can consume them programmatically.

#### Acceptance Criteria

1. THE Sweep_Engine SHALL write output to the directory `research/optimized_params/{strategy_name}_{sec_type}/{bar_size}/`.
2. THE Sweep_Engine SHALL produce one JSON file per symbol within the output directory, named `{symbol}.json`.
3. THE Sweep_Engine SHALL structure each JSON file as an array of Performance_Profile objects containing: parameter values, IS metrics, OOS metrics, IS composite score, and rank.
4. THE Sweep_Engine SHALL include metadata in each JSON file: strategy name, bar size, security type, source_hash (SHA-256 of the strategy source file), sweep timestamp (UTC ISO 8601), IS/OOS split ratio, and total parameter combinations evaluated.
5. THE Sweep_Engine SHALL create output directories if they do not exist, using pathlib.Path for cross-platform compatibility.
6. IF a sweep produces no valid candidates for a symbol, THEN THE Sweep_Engine SHALL write a JSON file with an empty results array and the metadata header.

### Requirement 10: Research CLI Integration

**User Story:** As a quantitative researcher, I want to invoke parameter sweeps via a `research.py sweep` CLI command, so that I can run screenings from the terminal without writing custom scripts.

#### Acceptance Criteria

1. WHEN the `sweep` subcommand is invoked, THE research.py CLI SHALL accept the following arguments: --strategy (name), --symbols (comma-separated), --bar-size, --sec-type, --start (YYYYMMDD, optional), --end (YYYYMMDD, optional, defaults to today), --auto-download (flag, default off), and an optional --config-override for sweep_config.yaml path.
2. WHERE --auto-download is enabled AND data gaps are detected in the Parquet_Store, THE research.py CLI SHALL initialize the StandaloneDownloadService to fetch missing historical data as a blocking pre-hook before launching the sweep.
3. IF --auto-download is enabled but no IBKR connection can be established, THEN THE research.py CLI SHALL log an ERROR listing the missing data ranges and exit with code 1.
4. IF --auto-download is NOT enabled AND data gaps are detected, THEN THE research.py CLI SHALL log a WARNING listing missing symbols and date ranges, and proceed with only the available data.
5. THE research.py CLI SHALL load the strategy by name, construct its Parameter_Space, and invoke the Sweep_Engine.
6. THE research.py CLI SHALL load and validate the system config before executing the sweep.
7. THE research.py CLI SHALL report progress to structured logging at INFO level with domain tag `[SYSTEM.DATA]` including: symbols processed, parameter combinations, elapsed time.
8. IF the specified strategy name cannot be resolved, THEN THE research.py CLI SHALL log an ERROR and exit with code 1.
9. IF the Sweep_Config YAML file cannot be found or parsed, THEN THE research.py CLI SHALL log an ERROR and exit with code 1.

### Requirement 11: Research-Isolated Configuration

**User Story:** As a quantitative researcher, I want sweep-specific configuration (metric weights, normalization, pruning) isolated from the main system config, so that research tuning does not risk affecting live trading parameters.

#### Acceptance Criteria

1. THE Sweep_Config SHALL be stored in `research/sweep_config.yaml`, separate from `config/config.yaml`.
2. THE Sweep_Config SHALL define: metric weights (per metric name), top-N count (default 5), normalization method, and optional pre-ranking pruning thresholds.
3. THE Sweep_Config SHALL be loaded using yaml.safe_load() (SafeLoader) exclusively and validated via a Pydantic model at load time with fail-fast semantics. The use of yaml.load() without SafeLoader is prohibited.
4. IF metric weights do not sum to a positive value, THEN THE Sweep_Config validation SHALL reject the configuration with a descriptive error.
5. THE Sweep_Engine SHALL read the IS/OOS split ratio from `config.yaml → backtest.oos_split_ratio` (shared with other backtest components) and read all sweep-specific settings from Sweep_Config.

### Requirement 12: Dependency Isolation

**User Story:** As a system architect, I want vectorbt and its heavy dependencies isolated to the research optional dependency group, so that the live trading environment remains lightweight and never loads unnecessary libraries.

#### Acceptance Criteria

1. THE vectorbt package SHALL be declared in the `[research]` optional dependency group in `pyproject.toml`, never in the base dependencies.
2. THE `src/backtest/` module SHALL import vectorbt only within functions or behind TYPE_CHECKING guards, never at module top-level unconditionally.
3. IF vectorbt is not installed in the current environment, THEN THE Sweep_Engine SHALL raise an ImportError with a clear message instructing the user to install the [research] extras.
4. THE `src/live/` module SHALL never import from `src/backtest/`, enforced by the existing import-linter rules.

### Requirement 13: Error Handling and Resilience

**User Story:** As a quantitative researcher, I want the sweep engine to handle errors gracefully per-symbol, so that a failure on one symbol does not abort the entire multi-symbol screening batch.

#### Acceptance Criteria

1. IF an exception occurs during the sweep of a single symbol, THEN THE Sweep_Engine SHALL log an ERROR with the symbol name and exception details, skip that symbol, and continue with remaining symbols.
2. IF vectorbt raises a memory error during a large grid execution, THEN THE Sweep_Engine SHALL log a CRITICAL error and suggest reducing grid size or symbol count, then exit with code 1.
3. THE Sweep_Engine SHALL validate that the loaded strategy passes determinism verification via the public `verify_strategy_determinism()` function in `src/strategy/validation_gate.py` before executing the sweep.
4. IF the strategy fails determinism verification, THEN THE Sweep_Engine SHALL log an ERROR and reject the sweep with exit code 1.
5. THE Sweep_Engine SHALL execute the full Validation Gate (VG-01 through VG-05) on the strategy module — including AST security scanning for banned imports, disallowed calls, and isolation boundary violations — BEFORE invoking any strategy code. IF the Validation Gate returns is_valid=False, THEN THE Sweep_Engine SHALL reject the sweep with exit code 1 and log the full violation list at ERROR level.
6. THE Sweep_Engine SHALL log the total sweep duration, symbols processed, symbols skipped, and total parameter combinations at INFO level upon completion.

### Requirement 14: Module Exports and Package Structure

**User Story:** As a developer, I want the backtest package to have a clean public API via `__init__.py`, so that downstream consumers import from a single well-defined interface.

#### Acceptance Criteria

1. THE `src/backtest/__init__.py` SHALL export the public classes and functions via an `__all__` list, including: DataAvailabilityReport, SweepEngine, VectorbtAdapter, MetricsCalculator, ParameterSpace, and RankingEngine.
2. THE `src/backtest/__init__.py` SHALL keep the `__all__` list alphabetically sorted.
3. THE `src/backtest/` module SHALL not import from `src/live/`, `src/dashboard/`, or `src/notifications/`.

### Requirement 15: Data Availability Gate

**User Story:** As a quantitative researcher, I want the system to automatically verify data availability before running a sweep and optionally download missing data, so that I get frictionless execution without manually checking what's on disk.

#### Acceptance Criteria

1. THE Sweep_Engine SHALL cross-reference the input request (symbols, sec_type, bar_size, date range) against the physical Parquet files available via Parquet_Store before executing the parameter grid.
2. THE Sweep_Engine SHALL produce a structured DataAvailabilityReport containing: fully_available symbols (complete coverage), partially_available symbols (data exists but gaps or truncated range), and missing symbols (no data file exists).
3. THE research.py CLI SHALL present the DataAvailabilityReport to the user via structured logging at INFO level before proceeding.
4. WHERE --auto-download is enabled, THE research.py CLI SHALL invoke StandaloneDownloadService for each missing or partially_available symbol as a blocking synchronous pre-hook.
5. THE auto-download pre-hook SHALL respect the same IBKR pacing rules (11-second delay between requests) defined in Feature 2.2.
6. WHEN auto-download completes, THE research.py CLI SHALL re-verify data availability by reading the newly written Parquet files before passing data to Sweep_Engine.
7. IF auto-download fails for a symbol (connection error, pacing violation, no data returned), THEN THE research.py CLI SHALL log a WARNING for that symbol and continue with remaining symbols.
8. THE auto-download pre-hook SHALL NOT be invoked if all requested symbols have complete data coverage in the Parquet_Store.


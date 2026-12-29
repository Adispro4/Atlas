# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `spec_generation_framework.md` | PRIMARY | §1 Steering Map, §2 Integration Matrix, §3 Three-file artifacts, §6 Anti-overengineering, §7 Backtesting pipeline data flow, §9 Build Order (3.9), §9a Forward-compatibility check |
| `spec_phase_issues.md` | PRIMARY | #27 (directly governs — resolved by this spec), #19 (plotly visualization pre-decided), #24 (pipeline integration pattern established by 3.8), #25 (agent review queue — output models must be consumable), #26 (agent decision report — FullCorrelationResult serializable) |
| `product_requirements` (workspace rule) | PRIMARY | Strategy Registry DB (SV-01–SV-05), backtest pipeline flow §5, dependency list §7 (plotly) |
| `architecture` (workspace rule) | PRIMARY | `src/backtest/` module rules, cross-contamination prevention §4, `__all__` exports §9, test directory structure §10 |
| `contracts` (workspace rule) | PRIMARY | OOP principles §1 (composition, DI, max depth 2), Pydantic validation §5, no new ABC (§6 anti-overengineering) |
| `tech_constraints` (workspace rule) | SECONDARY | float64 research path §1, Ruff §8, dependency management §4 |
| `data_pipeline` (workspace rule) | SECONDARY | ParquetStore layout §5, canonical DataFrame schema §5 |
| `position_sizing_evaluation` (workspace rule) | SECONDARY | Registry DB schema extension §4 (strategies table columns) |
| `execution_live` (workspace rule) | NOT APPLICABLE | Research path only — no live orders, no Decimal, no asyncio |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution |
|---|---|---|---|
| **#27** | Correlation & Portfolio Fit Analysis | **DIRECTLY GOVERNS** | Resolved in full by this spec. User clarification decisions override #27 defaults where they diverge (ETF proxies, equity_curves table, strict Pydantic models). |
| #19 | Backtest Report Visualization | Tangential | Correlation heatmaps use plotly per pre-decided resolution. Static PNG + HTML only. No `fig.show()`. |
| #24 | Research Pipeline Orchestrator | Integration | `ResearchPipeline` (Feature 3.8, built) gains a `run_correlation()` thin wrapper. Pattern follows existing `run_sensitivity()` and `run_stress_test_scenarios()` delegation. |
| #25 | Agent Review Queue | Consumer | `FullCorrelationResult` model is frozen Pydantic with `model_dump_json()` for storage in `pipeline_runs.correlation_json` or direct JSON serialization. Dashboard can render redundancy badges from `StrategyCorrelation.is_redundant`. |
| #26 | Agent Decision Report | Consumer | Agent (Feature 7.1) reads `FullCorrelationResult` and composes the "Portfolio Fit" narrative section of the decision report. This spec provides the data; the agent provides the narrative. |

---

## Introduction

Feature 3.9 provides a `CorrelationAnalyzer` class in `src/backtest/correlation.py` that answers two questions for every candidate strategy before promotion:

1. **Benchmark correlation (regime profiling)**: What market factors drive this strategy's returns? Correlate the strategy's daily equity curve log-returns against ETF benchmark proxies (SPY, QQQ, IWM, AGG, GLD).

2. **Strategy-to-strategy correlation (portfolio fit)**: Does this strategy add diversification to the existing portfolio? Correlate against all registered strategies, flag redundancies (r > 0.70), highlight diversifiers (r < 0.20), and suggest replacements when the new strategy outperforms a highly correlated existing one.

3. **Dual-mode computation (OOS vs full-period)**: Correlation analysis supports three modes — OOS-only, full-period, or both. OOS correlations use only the out-of-sample portion of equity curves (derived from `is_bar_count` in the `strategies` table), providing conservative portfolio-construction signals free of in-sample overfitting bias. Full-period correlations use the entire equity curve for broader regime profiling. A configurable `classification_basis` controls which correlation set drives the hard classification decisions (redundancy, replacement, best_diversifier), defaulting to OOS.

Correlation analysis runs **last** in the research pipeline — after sweep, stress test, Zipline simulation, and evaluation. It does **not** affect pass/discard decisions. It provides portfolio-level context for the operator's final promotion decision.

This is a research-path-only feature. No imports from `src/live/`, no `decimal.Decimal`, no asyncio. All computation uses `numpy.float64`.

---

## Glossary

- **CorrelationAnalyzer**: The standalone class in `src/backtest/correlation.py` that orchestrates both benchmark and strategy-to-strategy correlation analysis.
- **Equity_Curve**: A 1-D `numpy.float64` array of daily portfolio values representing a strategy's cumulative performance over time. Stored in the `equity_curves` table.
- **Log_Return**: The natural logarithm of the ratio of consecutive daily equity values: `ln(V_t / V_{t-1})`. Used for all correlation computations.
- **Benchmark_Proxy**: An ETF symbol (SPY, QQQ, IWM, AGG, GLD) whose daily close prices serve as a proxy for a market factor (equity, bond, commodity).
- **ParquetStore**: The existing `src/data/historical/parquet_store.py` class providing `read(symbol, sec_type, bar_size) -> DataFrame | None`.
- **VectorbtAdapter**: The existing `src/backtest/vectorbt_screener.VectorbtAdapter` class used to run single-pass backtests for comparison equity curves.
- **Strategy_Registry_DB**: The SQLite database at `strategy_registry.sqlite` containing the `strategies` table with optimized parameters and metrics.
- **Redundancy_Threshold**: The Pearson correlation coefficient above which two strategies are flagged as potentially redundant. Default: 0.70. Configurable.
- **Diversification_Threshold**: The Pearson correlation coefficient below which a strategy pair is flagged as good portfolio diversification. Default: 0.20. Configurable.
- **Comparison_Backtest**: A single-pass backtest of an existing strategy over a specific date range, run to produce an equity curve for correlation computation. Cached to avoid re-running.
- **ResearchPipeline**: The existing `src/backtest/pipeline.py` orchestrator that chains research workflow steps. Gains a `run_correlation()` method from this feature.
- **CorrelationError**: Custom exception class in `src/core/errors.py` (following the existing pattern of `StressTestError`, `SweepExecutionError`). Raised for correlation-specific validation failures (empty equity curve, invalid compare_statuses). Added to `src/core/errors.__all__`.
- **Correlation_Mode**: `"oos"` | `"full"` | `"both"` — controls which equity curve windows are used for correlation computation. `"oos"` uses only the out-of-sample portion, `"full"` uses the entire curve, `"both"` computes both.
- **Classification_Basis**: `"oos"` | `"full"` — which correlation set drives the hard classification decisions (redundancy, replacement, best_diversifier). Defaults to `"oos"`.
- **OOS_Equity_Curve**: The OOS portion of a strategy's equity curve, derived by slicing at `is_bar_count` from the full curve. `is_bar_count` is stored in the `strategies` table and represents the number of in-sample bars.
- **Full_Equity_Curve**: The complete equity curve spanning both IS and OOS periods.

---

## Requirements

### Requirement 1: Benchmark Correlation Computation

**User Story:** As a researcher, I want to correlate a strategy's equity curve against benchmark ETF proxies, so that I can understand which market factors drive the strategy's returns.

#### Acceptance Criteria

1. WHEN a benchmark correlation analysis is requested with an equity curve of 2 or more daily portfolio values and a date range where `period_start` is strictly before `period_end`, THE CorrelationAnalyzer SHALL compute the Pearson correlation coefficient between the strategy's daily log-returns and each configured benchmark's daily log-returns.
2. THE CorrelationAnalyzer SHALL read the benchmark list from `config.yaml → correlation.benchmark_symbols`, defaulting to five ETF proxies (SPY, QQQ, IWM, AGG, GLD) when no configuration is provided. Each benchmark entry specifies a `name`, `symbol`, and `sec_type`.
3. THE CorrelationAnalyzer SHALL load benchmark price data from ParquetStore using `read(symbol, sec_type, bar_size="1 day")` where `symbol` and `sec_type` are taken from the benchmark's configuration entry, and SHALL filter the returned DataFrame to rows within the `[period_start, period_end]` date range before computing returns.
4. THE CorrelationAnalyzer SHALL compute daily log-returns for both the strategy equity curve and each benchmark as `numpy.log(values[1:] / values[:-1])`, using the equity curve's daily portfolio values and the benchmark's close prices respectively.
5. THE CorrelationAnalyzer SHALL derive the strategy's daily date index from `period_start` and `period_end` by generating the sequence of trading days (matching the benchmark data's DatetimeIndex after date-range filtering), and SHALL align the strategy's daily log-return series and the benchmark's daily log-return series by date intersection before computing the Pearson coefficient.
6. IF a benchmark symbol has no data in ParquetStore for the requested period (either `read()` returns `None` or the date-filtered result contains zero rows), THEN THE CorrelationAnalyzer SHALL log a WARNING with `[SYSTEM.DATA]` domain tag identifying the benchmark symbol and requested date range, skip that benchmark's correlation computation, and include an entry with `correlation=None` in the result list.
7. THE CorrelationAnalyzer SHALL return a `BenchmarkCorrelationResult` Pydantic model containing a list of `BenchmarkCorrelation` entries with exactly one entry per configured benchmark, including entries with `correlation=None` for benchmarks that were skipped due to missing data or insufficient overlap.
8. WHEN fewer than 20 overlapping daily log-return observations exist for any benchmark pair after date alignment, THE CorrelationAnalyzer SHALL set `correlation=None` for that pair and log a WARNING with `[SYSTEM.DATA]` domain tag stating the benchmark symbol and the actual overlap count.
9. IF any value in the equity curve is zero or negative, THEN THE CorrelationAnalyzer SHALL raise a `ValueError` before computing log-returns, since the natural logarithm is undefined for non-positive values.
10. WHEN `correlation.mode` is `"both"`, THE CorrelationAnalyzer SHALL compute benchmark correlations twice: once using the OOS portion of the candidate's equity curve (bars `[is_bar_count:]`) and once using the full equity curve (all bars). WHEN mode is `"oos"`, only OOS correlations are computed. WHEN mode is `"full"`, only full-period correlations are computed. The OOS split point is determined by `is_bar_count` loaded from the `strategies` table for the candidate strategy.

---

### Requirement 2: Strategy-to-Strategy Correlation Computation

**User Story:** As a researcher, I want to correlate a new strategy's equity curve against all existing registered strategies, so that I can identify redundancies and assess portfolio diversification.

#### Acceptance Criteria

1. WHEN a strategy correlation analysis is requested, THE CorrelationAnalyzer SHALL query the `strategies` table in Strategy_Registry_DB for all strategies matching the requested status filter.
2. THE CorrelationAnalyzer SHALL default to comparing against strategies with `status IN ('evaluated', 'agent_review')`. The caller MAY override this via a `compare_statuses` parameter accepting a list of 1 to 10 status strings, where each value MUST be one of the valid strategy lifecycle statuses defined in the `strategies` table (`screened`, `evaluated`, `agent_review`, `discarded`, `abandoned`). IF any provided status string is not in this set, THEN THE CorrelationAnalyzer SHALL raise a `CorrelationError` before querying the database.
3. THE CorrelationAnalyzer SHALL retrieve each comparison strategy's equity curve from the `equity_curves` table in Strategy_Registry_DB, filtered to the requested date range.
4. IF a comparison strategy's stored equity curve covers less than 90% of the requested date range (applying the same coverage criterion as Requirement 4, AC 4), THEN THE CorrelationAnalyzer SHALL run a comparison backtest using VectorbtAdapter with the strategy's stored `optimized_parameters` from the registry.
5. WHEN a comparison backtest is executed, THE CorrelationAnalyzer SHALL cache the resulting equity curve in the `equity_curves` table to avoid re-running.
6. IF a comparison backtest fails due to a runtime error (missing price data in ParquetStore, VectorbtAdapter exception, or any unhandled exception during simulation), THEN THE CorrelationAnalyzer SHALL log an ERROR with the strategy name and error detail, skip that comparison strategy, and set `correlation=None` on its `StrategyCorrelation` entry.
7. THE CorrelationAnalyzer SHALL compute the Pearson correlation coefficient on daily log-returns between the candidate and each comparison strategy, using the same log-return formula (Requirement 1, AC 4) and date-aligned intersection method (Requirement 1, AC 5).
8. THE CorrelationAnalyzer SHALL return a `StrategyCorrelationResult` Pydantic model containing a list of `StrategyCorrelation` entries, one per comparison strategy.
9. WHEN fewer than 20 overlapping daily log-return observations exist for a strategy pair, THE CorrelationAnalyzer SHALL set `correlation=None` for that pair and log a WARNING.
10. WHEN the number of strategies matching the status filter exceeds the configured `max_comparisons` limit (Requirement 8, AC 8), THE CorrelationAnalyzer SHALL truncate the comparison set and log a WARNING before proceeding with the truncated set.
11. WHEN `correlation.mode` is `"both"`, THE CorrelationAnalyzer SHALL compute strategy-to-strategy correlations twice per comparison pair: once using OOS equity curves and once using full-period equity curves. WHEN mode is `"oos"`, only OOS correlations are computed. WHEN mode is `"full"`, only full-period correlations are computed. For comparison strategies, the OOS slice is derived from the cached full equity curve using the comparison strategy's `is_bar_count` from the `strategies` table.

---

### Requirement 3: Redundancy and Diversification Classification

**User Story:** As a researcher, I want strategies flagged as redundant or diversifying based on their correlation coefficients, so that I can make informed portfolio construction decisions.

#### Acceptance Criteria

1. WHEN the absolute Pearson correlation between two strategies exceeds the `redundancy_floor` threshold (default: 0.70) and the `StrategyCorrelation` entry has a non-None `correlation` value, THE CorrelationAnalyzer SHALL set `is_redundant=True` on the corresponding `StrategyCorrelation` entry. WHEN `correlation` is `None` (insufficient data per Requirement 2, AC 9), THE CorrelationAnalyzer SHALL set `is_redundant=False`.
2. WHEN the absolute Pearson correlation between two strategies is below the `diversification_ceiling` threshold (default: 0.20) and the `StrategyCorrelation` entry has a non-None `correlation` value, THE CorrelationAnalyzer SHALL set `is_diversifying=True` on the corresponding `StrategyCorrelation` entry. WHEN `correlation` is `None`, THE CorrelationAnalyzer SHALL set `is_diversifying=False`.
3. WHEN a comparison strategy is flagged as `is_redundant=True` AND the candidate strategy's OOS Sharpe ratio (extracted from `metrics_data["oos_metrics"]["sharpe"]` in the structured `metrics_json` format — Feature 3.3b ensures the structured format is the only format) is strictly greater than the comparison strategy's OOS Sharpe ratio, THE CorrelationAnalyzer SHALL set `replacement_candidate=True` on that `StrategyCorrelation` entry and include the comparison strategy name in the `replacement_suggestions` list of the `FullCorrelationResult`. IF `metrics_json` is missing or does not contain a `sharpe` key within the OOS metrics for either the candidate or the comparison strategy, THEN THE CorrelationAnalyzer SHALL skip the replacement evaluation for that pair, set `replacement_candidate=False`, and log a WARNING with the affected strategy name.
4. WHEN the strategy correlations list selected by `classification_basis` (i.e., `oos_strategy_correlations` when basis is `"oos"`, or `full_strategy_correlations` when basis is `"full"`) in the `FullCorrelationResult` contains at least one entry with a non-None `correlation` value AND no such entry has an absolute correlation exceeding 0.50 with the candidate, THE CorrelationAnalyzer SHALL set `best_diversifier=True` on the `FullCorrelationResult`. WHEN all entries in the basis list have `correlation=None` or the basis list is empty, THE CorrelationAnalyzer SHALL set `best_diversifier=False`.
5. THE CorrelationAnalyzer SHALL populate `highest_correlation` on `FullCorrelationResult` with the `StrategyCorrelation` entry having the largest absolute correlation coefficient among entries with non-None `correlation` values in the strategy correlations list selected by `classification_basis`. IF multiple entries share the same largest absolute correlation, THE CorrelationAnalyzer SHALL select the first encountered entry (iteration order). IF all entries in the basis list have `correlation=None` or the basis list is empty, THE CorrelationAnalyzer SHALL set `highest_correlation=None`.
6. THE CorrelationAnalyzer SHALL compute all classification flags (`is_redundant`, `is_diversifying`, `replacement_candidate`, `best_diversifier`, `highest_correlation`, `replacement_suggestions`) using ONLY the correlation values from the `classification_basis` set (default: `"oos"`). The alternative correlation set (e.g., full-period when basis is OOS) is stored in the result for informational display but does NOT influence classification.

---

### Requirement 4: Equity Curve Persistence

**User Story:** As a researcher, I want strategy equity curves stored in the registry database, so that correlation analysis can reuse them without re-running backtests.

#### Acceptance Criteria

1. THE CorrelationAnalyzer SHALL create an `equity_curves` table in Strategy_Registry_DB with columns: `strategy_name TEXT`, `date TEXT`, `portfolio_value REAL`, and a `UNIQUE(strategy_name, date)` constraint, where the `date` column stores calendar dates in ISO 8601 format (`YYYY-MM-DD`).
2. WHEN a new equity curve is produced (from a comparison backtest or provided by the caller), THE CorrelationAnalyzer SHALL persist it as one row per trading day in the `equity_curves` table within a single SQLite transaction, so that either all rows for that equity curve are committed or none are.
3. WHEN an equity curve already exists in the `equity_curves` table for the required strategy and date range, THE CorrelationAnalyzer SHALL reuse the stored data without re-running a backtest.
4. THE CorrelationAnalyzer SHALL determine that stored equity curve data is sufficient when the count of stored rows whose `date` falls within the requested date range, divided by the count of trading days in the requested date range, equals or exceeds 0.90.
5. IF stored equity curve data covers less than 90% of the requested trading days, THEN THE CorrelationAnalyzer SHALL run a fresh comparison backtest, delete all existing `equity_curves` rows for that `strategy_name`, and insert the new equity curve rows within a single SQLite transaction.
6. IF a SQLite write error occurs while persisting equity curve rows, THEN THE CorrelationAnalyzer SHALL roll back the transaction, log an ERROR with `[SYSTEM.DATA]` domain tag including the strategy name and error details, and skip the correlation for that strategy (setting `correlation=None` on the corresponding entry).

---

### Requirement 5: Correlation Result Persistence

**User Story:** As a researcher, I want correlation results stored in the registry database, so that the dashboard and agent can retrieve them without re-running analysis.

#### Acceptance Criteria

1. THE CorrelationAnalyzer SHALL create a `correlation_results` table in Strategy_Registry_DB using `CREATE TABLE IF NOT EXISTS` with columns: `id INTEGER PRIMARY KEY AUTOINCREMENT`, `strategy_name TEXT NOT NULL`, `compared_to TEXT NOT NULL`, `comparison_type TEXT NOT NULL CHECK(comparison_type IN ('benchmark', 'strategy'))`, `correlation REAL NOT NULL CHECK(correlation >= -1.0 AND correlation <= 1.0)`, `correlation_mode TEXT NOT NULL CHECK(correlation_mode IN ('oos', 'full'))`, `period_start TEXT NOT NULL`, `period_end TEXT NOT NULL`, `timestamp TEXT NOT NULL`, and a `UNIQUE(strategy_name, compared_to, period_start, period_end, correlation_mode)` constraint, where `period_start`, `period_end`, and `timestamp` are stored as ISO 8601 UTC strings.
2. WHEN correlation analysis completes for a strategy, THE CorrelationAnalyzer SHALL persist all computed correlation entries for that analysis run within a single database transaction, committing atomically so that either all entries are written or none are.
3. WHEN a correlation entry already exists for the same `(strategy_name, compared_to, period_start, period_end, correlation_mode)` tuple, THE CorrelationAnalyzer SHALL overwrite the `correlation` and `timestamp` columns with the new values using an `ON CONFLICT ... DO UPDATE` clause, preserving the existing row's `id`.
4. IF a database write error occurs during correlation persistence, THEN THE CorrelationAnalyzer SHALL roll back the transaction, log the failure at ERROR level with the strategy name and error detail, and raise the error to the caller without silently discarding results.

---

### Requirement 6: Full Correlation Analysis

**User Story:** As a researcher, I want a single `run_full()` method that performs both benchmark and strategy correlation in one call, so that I can get a complete portfolio fit assessment.

#### Acceptance Criteria

1. THE CorrelationAnalyzer SHALL expose a `run_full()` method that accepts `strategy_name` (str), `equity_curve` (numpy float64 array), `period_start` (datetime), `period_end` (datetime), and an optional `compare_statuses` (list of str, default per Requirement 2 AC 2), and SHALL execute benchmark correlation (Requirement 1) followed by strategy correlation (Requirement 2) in that order.
2. THE `run_full()` method SHALL return a `FullCorrelationResult` Pydantic model combining `oos_benchmark_correlations`, `full_benchmark_correlations`, `oos_strategy_correlations`, `full_strategy_correlations`, `highest_correlation`, `best_diversifier`, `replacement_suggestions`, `classification_basis`, `mode`, `period_start`, `period_end`, and `timestamp`, where `timestamp` is set to the ISO 8601 UTC time at which the analysis completes. Lists for modes not computed SHALL be empty.
3. THE `run_full()` method SHALL persist all results to the `correlation_results` table (Requirement 5).
4. IF benchmark correlation fails entirely (all benchmarks skipped due to missing data or insufficient overlap), THEN THE `run_full()` method SHALL still complete strategy correlation and return a result with empty `oos_benchmark_correlations` and `full_benchmark_correlations` lists (for all computed modes).
5. IF strategy correlation finds zero comparison strategies matching the status filter, THEN THE `run_full()` method SHALL return a result with empty `oos_strategy_correlations` and `full_strategy_correlations` lists (for all computed modes), `highest_correlation` set to `None`, `best_diversifier` set to `False` (no data means no diversification claim), and an empty `replacement_suggestions` list, while preserving any benchmark correlations already computed.
6. IF strategy correlation raises an unexpected exception after benchmark correlation has already succeeded, THEN THE `run_full()` method SHALL log an ERROR with the exception details and `[SYSTEM.DATA]` domain tag, return a result with empty `oos_strategy_correlations` and `full_strategy_correlations` lists, `highest_correlation` set to `None`, and `best_diversifier` set to `False`, while preserving the successfully computed benchmark correlations (in whichever `oos_benchmark_correlations` / `full_benchmark_correlations` lists were populated by the mode).

---

### Requirement 7: Comparison Backtest Execution

**User Story:** As a researcher, I want the correlation analyzer to automatically backtest existing strategies on the required date range when no matching equity curve exists, so that I always get valid same-period comparisons.

#### Acceptance Criteria

1. WHEN a comparison backtest is needed, THE CorrelationAnalyzer SHALL load the strategy's `optimized_parameters` from the `strategies` table in Strategy_Registry_DB, requiring the value to be non-NULL and valid JSON parseable to `dict[str, float]`.
2. IF the `optimized_parameters` column is NULL or contains malformed JSON for a comparison strategy, THEN THE CorrelationAnalyzer SHALL log an ERROR with `[SYSTEM.DATA]` domain tag, skip that comparison, and set `correlation=None` for that entry.
3. THE CorrelationAnalyzer SHALL instantiate a VectorbtAdapter using `SystemConfig.backtest.default_slippage_bps`, `SystemConfig.backtest.transaction_costs["equities"].rate`, `SystemConfig.backtest.transaction_costs["equities"].minimum`, and `SystemConfig.backtest.transaction_costs["equities"].maximum_pct` (the same four cost parameters used by SweepEngine and StressTestRunner).
4. THE CorrelationAnalyzer SHALL run the backtest by calling `VectorbtAdapter.execute_vectorized()` with the strategy class's `parameter_space.indicators`, `parameter_space.entry_rule`, `parameter_space.exit_rule`, `parameter_space.short_entry_rule`, and `parameter_space.short_exit_rule`, passing the stored optimized parameters as a single-element parameter grid list.
5. THE CorrelationAnalyzer SHALL extract the equity curve as a 1-D `numpy.float64` array from the first column of the 2-D equity curves array returned by `execute_vectorized()`.
6. IF the strategy class cannot be resolved from the strategy name (file missing, import error, or class lacks a `parameter_space` attribute), THEN THE CorrelationAnalyzer SHALL log an ERROR with `[SYSTEM.DATA]` domain tag and skip that comparison, setting `correlation=None`.
7. IF the ParquetStore returns no data for the requested symbol, sec_type, and bar_size combination within the comparison date range, THEN THE CorrelationAnalyzer SHALL log an ERROR with `[SYSTEM.DATA]` domain tag, skip that comparison, and set `correlation=None`.
8. IF the backtest simulation produces an equity curve with fewer than 2 values (zero trades or empty result), THEN THE CorrelationAnalyzer SHALL skip that comparison and set `correlation=None`.
9. THE CorrelationAnalyzer SHALL downsample intraday equity curves to daily resolution by computing the number of bars per trading day (390 RTH minutes divided by bar duration in minutes) and selecting the last equity value of each trading day. Equity curves from daily bar sizes SHALL be used as-is without downsampling.
10. THE CorrelationAnalyzer SHALL resolve strategy classes from strategy names using the existing discovery mechanism in `src/strategy/validation_gate.py` (the same pattern used by SweepEngine and StressTestRunner). The CorrelationAnalyzer SHALL NOT introduce a separate ad-hoc import mechanism for strategy resolution.

---

### Requirement 8: Configurable Benchmark Symbols

**User Story:** As a researcher, I want to configure which benchmark symbols are used for correlation analysis, so that I can add or remove benchmarks as my research needs change.

#### Acceptance Criteria

1. THE CorrelationAnalyzer SHALL read benchmark definitions from `config.yaml → correlation.benchmark_symbols`.
2. Each benchmark definition SHALL contain: `name` (string, 1–128 characters), `symbol` (string, 1–20 characters matching `[A-Z0-9._]{1,20}`), and `sec_type` (default: `"STK"`).
3. WHERE no `correlation.benchmark_symbols` key exists in config.yaml OR the key is present with an empty list, THE CorrelationAnalyzer SHALL use the five default ETF proxies: `[{name: "S&P 500", symbol: "SPY", sec_type: "STK"}, {name: "NASDAQ-100", symbol: "QQQ", sec_type: "STK"}, {name: "Russell 2000", symbol: "IWM", sec_type: "STK"}, {name: "US Bonds", symbol: "AGG", sec_type: "STK"}, {name: "Gold", symbol: "GLD", sec_type: "STK"}]`.
4. THE CorrelationAnalyzer SHALL read correlation thresholds from `config.yaml → correlation.thresholds` with keys `redundancy_floor` (float, range 0.0–1.0, default: 0.70) and `diversification_ceiling` (float, range 0.0–1.0, default: 0.20). WHERE no `correlation.thresholds` key exists in config.yaml, THE CorrelationAnalyzer SHALL use the default values.
5. IF a benchmark definition has an empty `name`, an empty `symbol`, or a `symbol` that does not match `[A-Z0-9._]{1,20}`, THEN THE CorrelationAnalyzer SHALL reject the configuration at startup with a validation error identifying the malformed entry.
6. IF `diversification_ceiling` is greater than or equal to `redundancy_floor`, THEN THE CorrelationAnalyzer SHALL reject the configuration at startup with a validation error indicating that `diversification_ceiling` must be strictly less than `redundancy_floor`.
7. IF duplicate `symbol` values exist within the benchmark definitions list, THEN THE CorrelationAnalyzer SHALL reject the configuration at startup with a validation error listing the duplicated symbols.
8. THE CorrelationAnalyzer SHALL read `config.yaml → correlation.max_comparisons` (integer, range 1–100, default: 30). WHEN the number of comparison strategies matching the status filter exceeds `max_comparisons`, THE CorrelationAnalyzer SHALL truncate the comparison set to the first `max_comparisons` strategies (ordered by `strategy_name` ascending) and log a WARNING with `[SYSTEM.DATA]` domain tag indicating how many strategies were excluded.
9. THE CorrelationAnalyzer SHALL read `config.yaml → correlation.mode` (string, one of `"oos"`, `"full"`, `"both"`, default: `"both"`). This controls which equity curve windows are used for correlation computation. WHERE no `correlation.mode` key exists in config.yaml, THE CorrelationAnalyzer SHALL use `"both"` as the default.
10. THE CorrelationAnalyzer SHALL read `config.yaml → correlation.classification_basis` (string, one of `"oos"`, `"full"`, default: `"oos"`). This controls which correlation set drives the classification flags (is_redundant, is_diversifying, replacement_candidate, best_diversifier, highest_correlation, replacement_suggestions). WHERE no `correlation.classification_basis` key exists in config.yaml, THE CorrelationAnalyzer SHALL use `"oos"` as the default.
11. IF `correlation.classification_basis` specifies a mode that is not computed by `correlation.mode` (e.g., basis=`"oos"` but mode=`"full"`), THEN THE CorrelationAnalyzer SHALL reject the configuration at startup with a validation error indicating the incompatibility.

---

### Requirement 9: CLI Entry Point

**User Story:** As a researcher, I want a CLI command to run correlation analysis for a strategy, so that I can assess portfolio fit from the terminal.

#### Acceptance Criteria

1. THE CLI SHALL expose a `correlation` subcommand on `research.py` with required arguments `--strategy <name>`, `--symbols <sym>` (comma-separated), `--bar-size <size>` (validated against VALID_BAR_SIZES), and optional arguments `--start <date>` and `--end <date>` (both YYYYMMDD format), where omitting `--start`/`--end` causes the CLI to use the strategy's most recent evaluation period from Strategy_Registry_DB.
2. THE CLI SHALL validate the `--strategy` name against the pattern `[a-z][a-z0-9_]{0,63}` before any database access, and exit with exit code 1 if the name is malformed.
3. WHERE `--benchmarks-only` is specified, THE CLI SHALL run only benchmark correlation and skip strategy-to-strategy correlation.
4. WHERE `--strategies-only` is specified, THE CLI SHALL run only strategy-to-strategy correlation and skip benchmark correlation.
5. THE CLI SHALL enforce `--benchmarks-only` and `--strategies-only` as mutually exclusive flags, and exit with exit code 1 if both are specified.
6. WHERE `--compare-to <name1,name2,...>` is specified (1 to 50 comma-separated strategy names, each validated against `[a-z][a-z0-9_]{0,63}`), THE CLI SHALL limit strategy-to-strategy correlation to the named subset. IF `--compare-to` is specified together with `--benchmarks-only`, THEN THE CLI SHALL exit with exit code 1 and log an error indicating the flags are incompatible.
7. WHEN correlation analysis completes successfully, THE CLI SHALL print a summary table to stdout with columns for comparison name, comparison type (benchmark or strategy), Pearson correlation coefficient (4 decimal places), and classification (redundant when |r| > redundancy_floor, diversifying when |r| < diversification_ceiling, neutral otherwise), and exit with exit code 0.
8. IF the `--strategy` name does not exist in the Strategy_Registry_DB, THEN THE CLI SHALL exit with exit code 1 and log an error message indicating the strategy was not found.
9. IF `--start` is specified as a date after `--end`, THEN THE CLI SHALL exit with exit code 1 and log an error indicating the invalid date range.
10. THE CLI SHALL support `--mode oos|full|both` to override the configured `correlation.mode` for a single run. WHERE `--mode` is not specified, THE CLI SHALL use the value from `config.yaml → correlation.mode`.

---

### Requirement 10: Pipeline Integration

**User Story:** As a researcher, I want `ResearchPipeline` to expose a `run_correlation()` method, so that the AI agent and full pipeline runs can include correlation analysis.

#### Acceptance Criteria

1. THE ResearchPipeline SHALL expose a public `run_correlation()` method that delegates to `CorrelationAnalyzer.run_full()` and returns the `FullCorrelationResult` produced by that call.
2. THE `run_correlation()` method SHALL accept exactly four required parameters: `strategy_name` (str), `equity_curve` (numpy float64 array with at least 2 elements), `period_start` (datetime), and `period_end` (datetime), where `period_end` is strictly after `period_start`.
3. IF `CorrelationAnalyzer.run_full()` raises any exception, THEN `run_correlation()` SHALL log the error at ERROR level with the `[SYSTEM.DATA]` domain tag including the strategy name and the exception message, and return `None` rather than propagating the exception.
4. IF `run_correlation()` succeeds, THEN it SHALL return the `FullCorrelationResult` instance unmodified from `CorrelationAnalyzer.run_full()`.
5. THE `run_correlation()` method SHALL have a return type annotation of `FullCorrelationResult | None`.

---

### Requirement 11: Visualization Output

**User Story:** As a researcher, I want correlation analysis to produce visual artifacts (heatmaps and charts), so that I can quickly assess portfolio fit patterns.

#### Acceptance Criteria

1. THE CorrelationAnalyzer SHALL generate a benchmark correlation bar chart as a static PNG file via plotly, showing one horizontal bar per benchmark with the correlation coefficient, saved with filename `benchmark_correlation.png` (or `oos_benchmark_correlation.png` / `full_benchmark_correlation.png` when mode=`"both"`) in the output directory. Benchmarks where `correlation=None` (insufficient data per Requirement 1 AC 8) SHALL be excluded from the chart.
2. WHEN the `StrategyCorrelationResult` contains 2 or more comparison strategies with non-None correlation values, THE CorrelationAnalyzer SHALL generate a strategy correlation heatmap as a static PNG file via plotly, showing a pairwise correlation matrix between the candidate and all comparison strategies with valid correlations, saved with filename `strategy_correlation_heatmap.png` (or `oos_strategy_correlation_heatmap.png` / `full_strategy_correlation_heatmap.png` when mode=`"both"`) in the output directory.
3. WHEN the `StrategyCorrelationResult` contains fewer than 2 comparison strategies with non-None correlation values, THE CorrelationAnalyzer SHALL skip heatmap generation and log an INFO message with `{"domain": "[SYSTEM.DATA]"}` indicating insufficient strategies for a correlation matrix.
4. THE CorrelationAnalyzer SHALL save visualization artifacts to `research/correlation/{strategy_name}/` using `pathlib.Path`, creating the directory recursively via `Path.mkdir(parents=True, exist_ok=True)` if it does not exist.
5. THE CorrelationAnalyzer SHALL generate charts headlessly (no `fig.show()` calls) using `plotly.io.write_image()` for PNG output.
6. IF plotly or its image export dependency (kaleido) is not importable, THEN THE CorrelationAnalyzer SHALL log a WARNING with `{"domain": "[SYSTEM.DATA]"}` and skip all chart generation without failing the analysis, returning an empty list of chart paths.
7. IF plotly is importable but an individual chart's `write_image()` call raises an exception, THEN THE CorrelationAnalyzer SHALL log a WARNING with `{"domain": "[SYSTEM.DATA]"}` identifying the failed chart filename and the error, skip that chart, and continue generating remaining charts without failing the analysis.

---

### Requirement 12: Pydantic Result Models

**User Story:** As a developer, I want all correlation results validated via strict Pydantic models, so that downstream consumers (dashboard, agent) receive well-typed data.

#### Acceptance Criteria

1. THE `BenchmarkCorrelation` model SHALL have fields: `benchmark_name: str` (1 to 64 characters), `benchmark_symbol: str` (1 to 16 characters, matching `[A-Z][A-Z0-9._]*`), `correlation: float | None` (constrained to -1.0 through 1.0 inclusive when not None), `interpretation: str` (1 to 256 characters).
2. THE `StrategyCorrelation` model SHALL have fields: `strategy_name: str` (matching `[a-z][a-z0-9_]*`, 1 to 64 characters), `status: str` (one of `"evaluated"`, `"agent_review"`, `"active"`, `"abandoned"`), `correlation: float | None` (constrained to -1.0 through 1.0 inclusive when not None), `is_redundant: bool`, `is_diversifying: bool`, `replacement_candidate: bool`.
3. THE `BenchmarkCorrelationResult` model SHALL have fields: `correlations: list[BenchmarkCorrelation]`, `period_start: str` (ISO 8601 date format `YYYY-MM-DD`), `period_end: str` (ISO 8601 date format `YYYY-MM-DD`).
4. THE `StrategyCorrelationResult` model SHALL have fields: `correlations: list[StrategyCorrelation]`, `period_start: str` (ISO 8601 date format `YYYY-MM-DD`), `period_end: str` (ISO 8601 date format `YYYY-MM-DD`).
5. THE `FullCorrelationResult` model SHALL have fields: `oos_benchmark_correlations: list[BenchmarkCorrelation]`, `full_benchmark_correlations: list[BenchmarkCorrelation]`, `oos_strategy_correlations: list[StrategyCorrelation]`, `full_strategy_correlations: list[StrategyCorrelation]`, `highest_correlation: StrategyCorrelation | None`, `best_diversifier: bool`, `replacement_suggestions: list[str]` (maximum 50 entries), `classification_basis: str` (one of `"oos"`, `"full"`), `mode: str` (one of `"oos"`, `"full"`, `"both"`), `period_start: str` (ISO 8601 date format `YYYY-MM-DD`), `period_end: str` (ISO 8601 date format `YYYY-MM-DD`), `timestamp: str` (ISO 8601 UTC datetime format `YYYY-MM-DDTHH:MM:SSZ`). Lists for modes not computed SHALL be empty lists (e.g., when mode=`"oos"`, `full_benchmark_correlations` and `full_strategy_correlations` are `[]`).
6. THE `BenchmarkCorrelation`, `StrategyCorrelation`, `BenchmarkCorrelationResult`, `StrategyCorrelationResult`, and `FullCorrelationResult` models SHALL each be configured with `model_config = {"strict": True, "frozen": True}`.
7. THE `FullCorrelationResult` model SHALL produce valid JSON via `model_dump_json()` that round-trips back to an identical model instance via `model_validate_json()` without data loss.
8. IF `correlation` is `None` on a `StrategyCorrelation` entry, THEN THE model SHALL require `is_redundant`, `is_diversifying`, and `replacement_candidate` to all be `False`.

---

### Requirement 13: Dual-Mode Correlation Computation

**User Story:** As a researcher, I want correlation analysis to compute correlations on both OOS-only and full-period equity curves, so that I can assess portfolio fit using conservative OOS data for hard decisions while still seeing the broader historical picture.

#### Acceptance Criteria

1. WHEN mode is `"both"`, THE CorrelationAnalyzer SHALL compute benchmark and strategy correlations twice: once using OOS equity curves (bars `[is_bar_count:]`) and once using full equity curves (all bars), populating both `oos_*` and `full_*` fields in `FullCorrelationResult`.
2. WHEN mode is `"oos"`, THE CorrelationAnalyzer SHALL compute correlations using only OOS equity curves, populating the `oos_*` fields and leaving `full_*` fields as empty lists.
3. WHEN mode is `"full"`, THE CorrelationAnalyzer SHALL compute correlations using only full-period equity curves, populating the `full_*` fields and leaving `oos_*` fields as empty lists.
4. THE CorrelationAnalyzer SHALL derive the OOS portion of each equity curve by loading `is_bar_count` from the `strategies` table and slicing `equity_curve[is_bar_count:]`. For the candidate strategy, `is_bar_count` is obtained from the registry. For benchmark correlations, the candidate's full equity curve is sliced at its `is_bar_count`.
5. IF `is_bar_count` is not available for a strategy (e.g., NULL in the registry, or the strategy was not registered via Zipline), THEN THE CorrelationAnalyzer SHALL log a WARNING and use the full equity curve as the OOS curve (conservative fallback — equivalent to treating the entire curve as OOS).
6. THE CorrelationAnalyzer SHALL persist OOS and full-period correlation results as separate rows in the `correlation_results` table, distinguished by the `correlation_mode` column (`"oos"` or `"full"`).
7. THE `FullCorrelationResult.classification_basis` field SHALL record which correlation set was used for classification, allowing downstream consumers (dashboard, agent) to display the basis label.

---

## Non-Functional Requirements

### NFR-1: Numeric Precision

1. THE CorrelationAnalyzer SHALL use `numpy.float64` arrays for all log-return and correlation computations. No `decimal.Decimal` (research path per tech_constraints §1).
2. THE CorrelationAnalyzer SHALL use `numpy.corrcoef()` for Pearson correlation computation.

### NFR-2: Performance

1. THE CorrelationAnalyzer SHALL complete benchmark correlation for 5 benchmarks in under 2 seconds (excluding data load time from ParquetStore).
2. THE CorrelationAnalyzer SHALL complete a single comparison backtest in under 30 seconds per strategy-symbol pair (matching existing VectorbtAdapter performance).
3. THE CorrelationAnalyzer SHALL cache comparison backtests in the `equity_curves` table to avoid redundant computation across multiple analysis runs.

### NFR-3: Cross-Platform Compatibility

1. THE CorrelationAnalyzer SHALL use `pathlib.Path` for all file system paths.
2. THE CorrelationAnalyzer SHALL not use OS-specific code without `sys.platform` guards.

### NFR-4: Logging

1. THE CorrelationAnalyzer SHALL use `logging.getLogger(__name__)` for all log output.
2. THE CorrelationAnalyzer SHALL include `extra={"domain": "[SYSTEM.DATA]"}` on every log call.
3. THE CorrelationAnalyzer SHALL log at INFO for analysis start/complete events and at WARNING for skipped benchmarks, insufficient data, and missing strategies.

### NFR-5: Module Isolation

1. THE `src/backtest/correlation.py` module SHALL NOT import from `src/live/`, `src/dashboard/`, or `src/notifications/`.
2. THE `src/backtest/correlation.py` module SHALL NOT use `print()`, `sys.exit()`, or `input()`.
3. THE `src/backtest/correlation.py` module SHALL defer plotly imports to function scope (same pattern as vectorbt in vectorbt_screener.py).

### NFR-6: Testability

1. All external dependencies (ParquetStore, SystemConfig, registry DB path) SHALL be injected via the CorrelationAnalyzer constructor.
2. Tests SHALL reside in `tests/unit/backtest/test_correlation.py`.
3. Every requirement SHALL have at least one corresponding test case.

### NFR-7: SQL Injection Prevention

1. THE CorrelationAnalyzer SHALL use parameterized SQL queries (`?` placeholders) for ALL database read and write operations. String interpolation or f-string formatting into SQL statements is prohibited.
2. THE CorrelationAnalyzer SHALL construct `IN (...)` clauses for `compare_statuses` filtering by generating the appropriate number of `?` placeholders dynamically (e.g., `"IN (" + ",".join("?" * len(statuses)) + ")"`) rather than interpolating status strings directly.

---

## Edge Cases & Failure Modes

### EC-1: No Benchmark Data Available
- **Trigger**: All 5 benchmark ETFs have no data in ParquetStore for the requested period.
- **Behavior**: `BenchmarkCorrelationResult` returned with an empty `correlations` list. WARNING logged per benchmark. `run_full()` continues to strategy correlation.

### EC-2: No Comparison Strategies in Registry
- **Trigger**: Zero strategies match the `compare_statuses` filter in the `strategies` table.
- **Behavior**: `StrategyCorrelationResult` returned with an empty `correlations` list. INFO logged. `run_full()` still returns benchmark correlations.

### EC-3: Strategy Class Not Resolvable for Comparison Backtest
- **Trigger**: A comparison strategy exists in the registry but its Python class cannot be imported (file deleted, import error).
- **Behavior**: That strategy is skipped. ERROR logged with strategy name and import error. `StrategyCorrelation` entry has `correlation=None`.

### EC-4: Insufficient Overlap Between Equity Curves
- **Trigger**: Strategy and benchmark/comparison have fewer than 20 overlapping trading days.
- **Behavior**: `correlation=None` for that pair. WARNING logged. Redundancy/diversification flags set to `False`.

### EC-5: Equity Curve Contains Zero or Negative Values
- **Trigger**: A backtest produces equity values ≤ 0 (strategy lost all capital).
- **Behavior**: Log-return computation yields `-inf` or `NaN`. CorrelationAnalyzer SHALL filter `NaN`/`inf` values from log-return arrays before computing `corrcoef`. If fewer than 20 valid observations remain after filtering, treat as EC-4.

### EC-6: Self-Correlation
- **Trigger**: The candidate strategy name matches a strategy in the comparison set.
- **Behavior**: CorrelationAnalyzer SHALL exclude the candidate from its own comparison set. A strategy is never correlated against itself.

### EC-7: SQLite Busy/Locked During Persistence
- **Trigger**: Concurrent access to `strategy_registry.sqlite`.
- **Behavior**: Retry with exponential backoff (matching `ResearchPipeline._execute_with_retry()` pattern). Max 3 attempts with `busy_timeout=5000`. On exhaustion, log ERROR and continue without persistence (analysis results still returned in-memory).

### EC-8: Plotly/Kaleido Not Installed
- **Trigger**: `plotly` or `kaleido` import fails.
- **Behavior**: WARNING logged. Chart generation skipped. Correlation analysis completes normally with numeric results only.

### EC-9: Comparison Strategy Has No `parameter_space` Attribute
- **Trigger**: Strategy exists in registry but the class has no `parameter_space` (e.g., manually registered).
- **Behavior**: Skip comparison backtest for that strategy. ERROR logged. `StrategyCorrelation` entry has `correlation=None`.

### EC-10: Empty Equity Curve Provided
- **Trigger**: Caller passes a zero-length or all-NaN equity curve.
- **Behavior**: CorrelationAnalyzer SHALL raise a descriptive `CorrelationError` immediately, before any computation.

### EC-11: Error Handling Asymmetry — Deliberate Design
- **Context**: Equity curve persistence errors (Req 4 AC 6) skip the affected strategy and continue, while correlation result persistence errors (Req 5 AC 4) raise to the caller.
- **Rationale**: Equity curve persistence is a per-strategy optimization (caching); failure to cache one strategy should not prevent correlating others. Correlation result persistence is a per-run operation on the final output; partial persistence would leave the database in an inconsistent state. This asymmetry is intentional.
- **Behavior**: Implementers SHALL NOT unify these error handling patterns. They serve different failure scopes.

### EC-12: OOS Equity Curve Too Short After is_bar_count Split
- **Trigger**: Strategy has `is_bar_count` close to `total_bar_count`, leaving fewer than 2 OOS bars after slicing.
- **Behavior**: OOS correlation returns `correlation=None` for that pair. Full-period correlation (if computed in the current mode) proceeds normally. WARNING logged with `[SYSTEM.DATA]` domain tag indicating the strategy name and the OOS slice length.

---

## Acceptance Criteria Summary

| ID | Criterion | Verification Method |
|---|---|---|
| AC-1.1 | Pearson correlation computed correctly on daily log-returns | Unit test with known synthetic curves |
| AC-1.5 | Date intersection alignment handles mismatched trading calendars | Unit test with gaps in one series |
| AC-2.4 | Comparison backtest runs automatically for missing equity curves | Integration test with mock registry + ParquetStore |
| AC-3.1 | Redundancy flagged at r > 0.70 | Unit test with correlated synthetic curves |
| AC-3.2 | Diversification flagged at r < 0.20 | Unit test with uncorrelated synthetic curves |
| AC-3.3 | Replacement suggested when redundant AND outperforms | Unit test comparing metrics_json Sharpe values |
| AC-4.1 | `equity_curves` table created with correct schema | Unit test checking DDL execution |
| AC-4.3 | Cached equity curves reused on subsequent calls | Unit test verifying no backtest re-execution |
| AC-5.1 | `correlation_results` table created with correct schema | Unit test checking DDL execution |
| AC-5.3 | Upsert overwrites existing entries | Unit test with duplicate key |
| AC-7.6 | Intraday equity curves downsampled to daily | Unit test with 5-min bar equity curve |
| AC-8.3 | Defaults used when no config section present | Unit test with minimal config |
| AC-9.6 | CLI exits with code 1 for unknown strategy | CLI integration test |
| AC-10.4 | Pipeline `run_correlation()` returns None on error | Unit test with forced exception |
| AC-11.4 | No `fig.show()` calls in any code path | Static analysis / grep check |
| AC-12.6 | All models use `strict=True, frozen=True` | Unit test validating model_config |
| EC-5 | NaN/inf filtered from log-returns | Unit test with zero-equity curve segment |
| EC-6 | Self-correlation excluded | Unit test where candidate is in comparison set |
| EC-10 | Empty equity curve raises CorrelationError | Unit test with empty array |
| EC-11 | Error handling asymmetry documented and deliberately maintained | Code review confirming distinct patterns for Req 4 AC 6 vs Req 5 AC 4 |
| AC-1.10 | Dual-mode benchmark correlation computed | Unit test: mode="both" produces both OOS and full benchmark results |
| AC-2.11 | Dual-mode strategy correlation computed | Unit test: mode="both" produces both OOS and full strategy results |
| AC-3.6 | Classification based on configured basis | Unit test: basis="oos" uses OOS correlations for flags; basis="full" uses full correlations |
| AC-8.9 | mode config key validated | Unit test: invalid mode string rejected |
| AC-8.10 | classification_basis config key validated | Unit test: invalid basis string rejected |
| AC-8.11 | Incompatible mode/basis rejected | Unit test: mode="full" + basis="oos" raises validation error |
| AC-9.10 | CLI --mode flag overrides config | CLI test: --mode oos produces only OOS results |
| AC-13.1 | mode="both" computes dual results | Unit test with synthetic data |
| AC-13.4 | OOS derived from is_bar_count | Unit test: verify OOS slice length matches is_bar_count |
| AC-13.5 | Missing is_bar_count falls back to full | Unit test: strategy without is_bar_count uses full curve |
| EC-12 | OOS equity curve too short after split | Unit test: is_bar_count near total → OOS correlation=None, full proceeds |

# Requirements Document — Cross-Dataset Strategy Stress Testing (Feature 3.6)

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| spec_generation_framework.md | PRIMARY | Three-file spec flow, anti-overengineering §6, backtesting pipeline §7, build order §9 |
| spec_phase_issues.md | PRIMARY | Issue #21 (pre-decisions govern this feature directly), #24/#26 (downstream API contracts for agent compatibility) |
| product_requirements.md | SECONDARY | BT-03 (metrics suite), SV-01–SV-05 (strategy registry schema) |
| tech_constraints.md | SECONDARY | §1 float64 for signal/indicator layer, §3 import security, §5 test coverage (80%+ standard path) |
| architecture.md | SECONDARY | Module isolation (backtest CANNOT import from live), file location map |
| data_pipeline.md | SECONDARY | ParquetStore schema, Parquet filename metadata convention, canonical OHLCV schema |
| contracts.md | SECONDARY | BaseStrategy interface, Registry DB schema, strategy naming `[a-z][a-z0-9_]*` |
| position_sizing_evaluation.md | SECONDARY | Registry DB columns (`optimized_parameters`, `oos_split_ratio`) |
| execution_live.md | NOT APPLICABLE | No live execution, no orders, no risk gates |

---

## Spec Phase Issues Cross-Reference

| Issue # | Relevance | Resolution |
|---|---|---|
| #21 | DIRECTLY GOVERNS | All pre-decisions adopted verbatim: `StressTestRunner` in `src/backtest/stress_test.py`, reuses `VectorbtAdapter`, separate `stress_test_results` table, no auto-promotion, dashboard deferred to 6.2 |
| #10 | NOT RELEVANT | No Zipline dependency — stress tests use VectorbtAdapter exclusively |
| #16 | AWARENESS ONLY | Reads `optimized_parameters` JSON column from Registry DB (written by Feature 3.4) |
| #24 | DOWNSTREAM CONSUMER | API must be agent-compatible: `StressTestRunner.run_scenarios()` returns structured Pydantic model consumable by `ResearchPipeline` (Feature 3.8) |
| #26 | DOWNSTREAM CONSUMER | `StressTestResult` model must contain all fields needed by the Agent Decision Report stress test section (metrics per scenario, scenario metadata) |

---

## Introduction

Cross-Dataset Strategy Stress Testing provides a first-class research workflow for validating evaluated strategies against alternate market environments before operator promotion to live. It enables the operator to answer: "How does this strategy behave in a 2020 crash? A 2022 bear market? A different symbol? A different bar size?" — without modifying the evaluation pipeline outcome.

The feature is research-path-only, invoked from `research.py stress-test`, and stores results in a dedicated `stress_test_results` table. It supports two scenario modes: ad-hoc CLI parameters and named scenarios from `config.yaml`. Results are informational — the operator decides whether to promote based on stress test evidence.

---

## Glossary

- **StressTestRunner**: The orchestrator class in `src/backtest/stress_test.py` that loads strategy parameters from the Registry DB, invokes `VectorbtAdapter` against alternate datasets, computes metrics, and persists results.
- **Stress_Test_Result**: A single row in the `stress_test_results` table representing one strategy tested against one scenario (symbol + bar_size + date_range combination).
- **Named_Scenario**: A pre-configured stress test scenario stored in `config.yaml` under `stress_test.scenarios` with a human-readable name, start date, and end date.
- **Ad_Hoc_Scenario**: A stress test scenario defined entirely via CLI arguments (`--symbols`, `--bar-size`, `--start`, `--end`) without a pre-configured name.
- **Registry_DB**: The SQLite database at `research/strategy_registry.sqlite` containing the `strategies` table with optimized parameters and evaluation status.
- **ParquetStore**: The data access layer at `src/data/historical/parquet_store.py` providing OHLCV DataFrames from stored Parquet files.
- **VectorbtAdapter**: The simulation engine in `src/backtest/vectorbt_screener.py` that executes vectorized backtests given indicators, parameters, and price data.
- **MetricsCalculator**: The metrics computation engine in `src/backtest/metrics.py` producing Sharpe, Sortino, MaxDD, Calmar, win rate, profit factor, etc.
- **Comparison_Table**: A formatted CLI output showing side-by-side metrics from multiple stress test runs for a single strategy.

---

## Requirements

### Requirement 1: Load Strategy from Registry

**User Story:** As a researcher, I want the stress test runner to load a strategy's optimized parameters directly from the Registry DB, so that I can test the exact parameter set that passed evaluation without manual specification.

#### Acceptance Criteria

1. WHEN a strategy name is provided, THE StressTestRunner SHALL query the `strategies` table for the row matching that name.
2. WHEN the strategy has `status` equal to `"evaluated"` or `"agent_review"`, THE StressTestRunner SHALL load its `optimized_parameters` JSON column and reconstruct the strategy's parameter set.
3. IF the strategy name does not exist in the Registry DB, THEN THE StressTestRunner SHALL raise a `StressTestError` with a message listing all available strategy names.
4. IF the strategy has `status` other than `"evaluated"` or `"agent_review"`, THEN THE StressTestRunner SHALL raise a `StressTestError` stating that only evaluated or agent_review strategies are eligible for stress testing.
5. THE StressTestRunner SHALL also load the strategy's original `bar_size` from the `metrics_json` metadata to serve as the default bar size for stress tests.
6. THE StressTestRunner SHALL validate the strategy name against the canonical pattern `^[a-z][a-z0-9_]{0,63}$` BEFORE executing any SQL query. IF the name does not match, THEN THE StressTestRunner SHALL raise a `StressTestError` without touching the database.

---

### Requirement 2: Ad-Hoc Scenario Execution

**User Story:** As a researcher, I want to specify arbitrary stress test parameters via CLI arguments, so that I can test a strategy against any market environment on demand.

#### Acceptance Criteria

1. WHEN `--symbols`, `--start`, and `--end` arguments are provided, THE StressTestRunner SHALL execute the strategy against each specified symbol for the given date range.
2. THE StressTestRunner SHALL support multiple symbols in a single invocation via comma-separated `--symbols` argument (e.g., `--symbols AAPL,MSFT,GOOG`).
3. WHEN multiple symbols are specified, THE StressTestRunner SHALL iterate over symbols sequentially, producing one independent `StressTestResult` per symbol.
4. WHEN `--bar-size` is provided, THE StressTestRunner SHALL use the specified bar size for simulation.
5. WHEN `--bar-size` is NOT provided, THE StressTestRunner SHALL default to the strategy's original screening bar size loaded from Registry DB.
6. WHEN `--bar-size` differs from the strategy's original screening bar size, THE StressTestRunner SHALL emit a WARNING log: `"Bar size override: using '{override}' instead of original '{original}'. Cross-timeframe results may not be directly comparable."`.
7. THE StressTestRunner SHALL validate each symbol in the `--symbols` list against the pattern `^[A-Z0-9._]+$`. IF any symbol is invalid, THEN THE StressTestRunner SHALL raise a `StressTestError` listing the invalid symbols.
8. THE StressTestRunner SHALL validate the `--bar-size` argument against the set of valid IBKR bar sizes (`VALID_BAR_SIZES` from `src/core/const.py` — the full 25-value frozenset of IBKR-supported bar size strings). IF the bar size is invalid, THEN THE StressTestRunner SHALL raise a `StressTestError` listing valid options.
9. IF `--symbols` is empty, contains only whitespace, or contains only commas with no valid symbol tokens, THEN THE StressTestRunner SHALL raise a `StressTestError` with a usage message.
10. IF `--start` date is equal to or after `--end` date, THEN THE StressTestRunner SHALL raise a `StressTestError` stating that start date must be strictly before end date.

---

### Requirement 3: Named Scenario Execution

**User Story:** As a researcher, I want to define reusable stress test scenarios in config.yaml, so that I can quickly test strategies against standard market regimes without typing date ranges repeatedly.

#### Acceptance Criteria

1. WHEN `--scenario` argument is provided, THE StressTestRunner SHALL look up the scenario by name in `config.yaml` under `stress_test.scenarios`.
2. WHEN a named scenario is found, THE StressTestRunner SHALL resolve its `start` and `end` fields to the same date parameters as an ad-hoc invocation.
3. IF the `--scenario` name does not match any configured scenario, THEN THE StressTestRunner SHALL raise a `StressTestError` listing all available scenario names.
4. WHEN a named scenario is used, THE StressTestRunner SHALL record the scenario name in the `stress_test_results` row for traceability.
5. THE StressTestRunner SHALL support a `--run-all-scenarios` flag that executes all configured scenarios sequentially for the given strategy and symbols.
6. IF `--run-all-scenarios` is invoked and the configured scenario list exceeds 50 entries, THEN THE StressTestRunner SHALL raise a `StressTestError` stating that the maximum scenario count (50) has been exceeded. This ceiling matches the programmatic API limit.

---

### Requirement 4: Data Availability Validation

**User Story:** As a researcher, I want immediate feedback when requested data is unavailable, so that I can download missing data before re-running.

#### Acceptance Criteria

1. WHEN a stress test is initiated, THE StressTestRunner SHALL verify that Parquet data exists for each requested (symbol, bar_size) combination covering the specified date range BEFORE starting simulation.
2. IF the requested date range has no Parquet data for a symbol, THEN THE StressTestRunner SHALL fail immediately with a `DataNotAvailableError`.
3. THE `DataNotAvailableError` message SHALL include: the symbol name, the requested date range, the available date range (if any data exists for that symbol and bar size), and the exact `research.py download` command the user should run to fetch the missing data.
4. WHEN multiple symbols are specified and some have data while others do not, THE StressTestRunner SHALL report all missing symbols in a single error before failing (batch error reporting, not fail on first).
5. THE StressTestRunner SHALL NOT attempt to auto-download missing data (separation of concerns with the download service).

---

### Requirement 5: Simulation Execution via VectorbtAdapter

**User Story:** As a researcher, I want stress tests to use the same simulation engine as the original screening, so that results are directly comparable to evaluation metrics.

#### Acceptance Criteria

1. THE StressTestRunner SHALL execute simulations exclusively through the existing `VectorbtAdapter` using the same call pattern as `SweepEngine`.
2. THE StressTestRunner SHALL pass the strategy's optimized parameters as fixed values (single-point parameter space, no grid search).
3. THE StressTestRunner SHALL apply the same transaction cost model and slippage configuration from `BacktestConfig` as used during original screening.
4. THE StressTestRunner SHALL run the simulation on the FULL requested date range (no IS/OOS split — stress tests evaluate the complete alternate period).
5. WHEN simulation completes, THE StressTestRunner SHALL compute the full metrics suite via `MetricsCalculator` (Sharpe, Sortino, MaxDD, Calmar, win rate, profit factor, num trades, total return, CAGR).

---

### Requirement 6: Result Persistence

**User Story:** As a researcher, I want stress test results stored persistently, so that I can compare results across multiple runs and access them from the dashboard later.

#### Acceptance Criteria

1. THE StressTestRunner SHALL store each stress test run as a row in the `stress_test_results` table in `strategy_registry.sqlite`.
2. THE `stress_test_results` table SHALL be a SEPARATE table from `strategies` — one strategy may have zero to many stress test result rows.
3. WHEN a stress test completes, THE StressTestRunner SHALL insert the result within a single SQLite transaction.
4. THE StressTestRunner SHALL generate a unique `run_id` (UUID4) for each stress test execution to enable grouping results from multi-symbol or multi-scenario runs.
5. THE StressTestRunner SHALL record: strategy_name, run_id, scenario_name (nullable for ad-hoc), symbol, bar_size, start_date, end_date, all computed metrics (JSON), equity_curve_json (JSON array of daily equity snapshots), timestamp of execution.
6. THE StressTestRunner SHALL NOT modify the `strategies` table row — stress test results are purely informational.

---

### Requirement 7: CLI Entry Point

**User Story:** As a researcher, I want a dedicated CLI subcommand for stress testing, so that I can invoke it from the terminal with clear argument structure.

#### Acceptance Criteria

1. THE CLI SHALL expose the subcommand `research.py stress-test` with the following arguments:
   - `--strategy` (required): strategy name from Registry DB
   - `--symbols` (optional): comma-separated symbol list (defaults to strategy's original symbol)
   - `--bar-size` (optional): bar size override (defaults to strategy's original)
   - `--start` (required for ad-hoc): start date in `YYYYMMDD` format
   - `--end` (required for ad-hoc): end date in `YYYYMMDD` format
   - `--scenario` (optional): named scenario from config
   - `--run-all-scenarios` (optional): run all configured scenarios
   - `--compare` (optional): display comparison table of existing results
   - `--sec-type` (optional): security type (default: `"STK"`)
2. WHEN `--scenario` is provided, THE CLI SHALL NOT require `--start` or `--end` (resolved from config).
3. WHEN neither `--scenario` nor `--start`/`--end` is provided, THE CLI SHALL print a usage error explaining that either a scenario or explicit dates are required.
4. THE CLI SHALL print a progress summary after each symbol completes: strategy name, symbol, date range, key metrics (Sharpe, MaxDD, Num Trades).
5. THE CLI SHALL print a final summary table when all scenarios/symbols complete, showing all results in a tabular format.
6. WHEN `--symbols` argument is provided, THE CLI SHALL validate that it contains at least one non-empty symbol token after splitting on commas. Empty or whitespace-only tokens SHALL be silently stripped.

---

### Requirement 8: Comparison Mode

**User Story:** As a researcher, I want to compare stress test results side-by-side, so that I can evaluate strategy robustness across different market environments.

#### Acceptance Criteria

1. WHEN `--compare` flag is provided, THE CLI SHALL query the `stress_test_results` table for all rows matching the specified strategy name.
2. THE comparison query SHALL return at most 100 results by default, ordered by timestamp descending (most recent first). THE CLI SHALL accept an optional `--limit N` flag to override this default.
3. THE CLI SHALL print a formatted comparison table with columns: Scenario/Symbol, Date Range, Sharpe, Sortino, MaxDD, Calmar, Win Rate, Profit Factor, Num Trades, Total Return.
4. THE comparison table SHALL include the strategy's original OOS metrics (from the `strategies` table) as the first row labeled "Original OOS" for baseline reference.
5. WHEN `--compare` is combined with `--symbols` or `--scenario`, THE CLI SHALL filter results to only matching symbols or scenarios.
6. THE comparison output SHALL sort results by scenario/symbol name for consistent display.

---

### Requirement 9: Programmatic API for Downstream Consumers

**User Story:** As a pipeline orchestrator (Feature 3.8) or AI agent (Feature 7.1), I want to invoke stress tests programmatically and receive structured results, so that automated workflows can assess regime robustness.

#### Acceptance Criteria

1. THE StressTestRunner SHALL expose a `run_scenarios()` method accepting a list of scenario definitions and returning a list of `StressTestResult` Pydantic models.
2. THE `run_scenarios()` method SHALL NOT print to stdout, call `sys.exit()`, or use interactive prompts.
3. THE `StressTestResult` model SHALL contain: strategy_name, run_id, scenario_name, symbol, bar_size, start_date, end_date, metrics (dict of metric_name → float | None, where None indicates a metric not computable due to zero trades), num_trades, equity_curve_json, timestamp.
4. THE StressTestRunner SHALL accept a `StressScenario` Pydantic model as input containing: name (optional), symbol, bar_size, start_date, end_date.
5. IF any scenario fails due to missing data, THE `run_scenarios()` method SHALL raise `DataNotAvailableError` with structured diagnostic fields (not just a string message).

---

### Requirement 10: Configuration Schema Extension

**User Story:** As a researcher, I want named scenarios defined in config.yaml, so that commonly used stress test environments are easily accessible and shareable.

#### Acceptance Criteria

1. THE system SHALL support a `stress_test` section in `config.yaml` with a `scenarios` list.
2. EACH scenario entry SHALL contain: `name` (string, unique identifier), `start` (string, `YYYYMMDD` format), `end` (string, `YYYYMMDD` format).
3. THE Pydantic config model SHALL validate that scenario names are unique within the list.
4. THE Pydantic config model SHALL validate that `start` date is before `end` date for each scenario.
5. IF the `stress_test` section is absent from config.yaml, THE system SHALL default to an empty scenario list (no scenarios available, ad-hoc mode still works).
6. THE Pydantic config model SHALL validate that each scenario `name` matches the pattern `^[a-zA-Z0-9_ -]{1,128}$` (alphanumeric, underscores, hyphens, spaces, 1-128 chars). Invalid scenario names SHALL cause a `ConfigurationError` at config load time.

---

## Non-Functional Requirements

### NFR-1: Performance

1. THE StressTestRunner SHALL complete a single-symbol stress test within the same time bounds as a single-pass VectorbtAdapter execution (dominated by vectorbt simulation time, no additional overhead beyond data loading and metric computation).
2. THE StressTestRunner SHALL load strategy parameters from the Registry DB in under 100ms.
3. THE StressTestRunner SHALL validate data availability (Parquet file existence check) in under 500ms per symbol.

### NFR-2: Reliability

1. THE StressTestRunner SHALL handle SQLite write failures gracefully: log ERROR, return the computed result to the caller (metrics still usable even if persistence fails), set `persisted=False` on the result model.
2. THE StressTestRunner SHALL NOT crash on a single-symbol failure in a multi-symbol run. Failed symbols SHALL be reported with error details while remaining symbols continue.
3. WHEN a single scenario fails during a multi-scenario `run_scenarios()` invocation, THE StressTestRunner SHALL catch the exception for that scenario, log the error at ERROR level, produce a `StressTestResult` with empty metrics and `num_trades=0`, and continue processing remaining scenarios. The caller SHALL always receive exactly N results for N input scenarios.

### NFR-3: Testability

1. THE StressTestRunner SHALL accept `ParquetStore` and `registry_db_path` via constructor injection for mock substitution in tests.
2. ALL public methods SHALL have explicit return types and accept typed parameters.
3. Property-based tests SHALL cover: metrics computation invariants, result model completeness, date validation logic.

### NFR-4: Logging

1. THE StressTestRunner SHALL log at INFO level: scenario start (strategy, symbol, dates), scenario completion (key metrics), run summary.
2. THE StressTestRunner SHALL log at WARNING level: bar size override detected, partial data coverage.
3. THE StressTestRunner SHALL log at ERROR level: SQLite persistence failures, unexpected simulation exceptions.
4. ALL log messages SHALL include `extra={"domain": "[SYSTEM.DATA]"}` consistent with other backtest modules.

---

## Edge Cases & Failure Modes

| # | Edge Case | Expected Behavior |
|---|---|---|
| E1 | Strategy has zero trades in stress test period | Record result with `num_trades=0`, all metrics as NaN. Log WARNING: "Strategy produced zero trades in {scenario}." |
| E2 | Requested date range partially overlaps available Parquet data | Fail with `DataNotAvailableError` listing available range. Do NOT silently truncate to available data. |
| E3 | Strategy's original bar size is not available in Parquet for the stress test symbol | Fail with clear error. Suggest downloading the required bar size. |
| E4 | Named scenario references a future date range (no data can exist) | Fail with `DataNotAvailableError`. |
| E5 | Empty `stress_test.scenarios` list in config but `--run-all-scenarios` invoked | Print INFO message: "No scenarios configured. Add scenarios to config.yaml under stress_test.scenarios." Exit cleanly with code 0. |
| E6 | Strategy's `optimized_parameters` column is NULL or invalid JSON | Raise `StressTestError` with diagnostic: "Strategy '{name}' has no optimized parameters. Run a sweep first." |
| E7 | Concurrent stress test writes to same DB (two CLI invocations) | SQLite WAL mode handles concurrent writers. Each run uses unique `run_id`. No conflict. |
| E8 | Very short date range producing fewer bars than strategy's `min_warmup_bars` | VectorbtAdapter handles warmup internally. If insufficient bars for any signal generation, result will have `num_trades=0` with NaN metrics. |
| E9 | `--compare` with no prior stress test results for strategy | Print INFO: "No stress test results found for '{strategy}'. Run a stress test first." Exit cleanly. |
| E10 | Registry DB file does not exist or is corrupted | Raise `StressTestError` with message pointing to registry path and suggesting a sweep run. |
| E11 | `--start` date is after `--end` date | Raise `StressTestError` immediately: "Start date must be strictly before end date." |
| E12 | `--bar-size` is not a valid IBKR bar size string | Raise `StressTestError` listing valid VALID_BAR_SIZES values. |
| E13 | Strategy name contains invalid characters (e.g., SQL injection attempt) | Reject before SQL query: regex validation against `^[a-z][a-z0-9_]{0,63}$`. |
| E14 | `--symbols` is empty string or contains only commas | Raise `StressTestError` with usage guidance. |

---

## Acceptance Criteria Summary

| ID | Criterion | Validation Method |
|---|---|---|
| AC-1 | Running `research.py stress-test --strategy X --symbols AAPL --start 20200201 --end 20200430` produces a `stress_test_results` row with valid metrics | Integration test with fixture Parquet data |
| AC-2 | Running `research.py stress-test --strategy X --scenario "COVID crash"` resolves dates from config and produces identical results to the ad-hoc equivalent | Integration test comparing both invocation modes |
| AC-3 | Running with unavailable data prints the exact `research.py download` command needed | Unit test asserting error message format |
| AC-4 | `--bar-size` override produces a WARNING log when different from original | Unit test checking log output |
| AC-5 | Multi-symbol run (`--symbols AAPL,MSFT,GOOG`) produces one result row per symbol with independent metrics | Integration test verifying row count and distinct symbol values |
| AC-6 | `--compare` mode prints a formatted table including original OOS baseline | Integration test with pre-seeded results |
| AC-7 | `StressTestRunner.run_scenarios()` returns structured `StressTestResult` list without stdout side effects | Unit test capturing stdout, asserting empty |
| AC-8 | Stress test results do NOT modify the `strategies` table row (status, metrics_json unchanged) | Integration test asserting row equality before/after |
| AC-9 | Missing strategy name raises `StressTestError` listing available strategies | Unit test with mock DB |
| AC-10 | Strategy with status other than "evaluated"/"agent_review" is rejected | Unit test per disallowed status |
| AC-11 | Strategy name with invalid characters rejected before DB access | Unit test with SQL-injection-style input |
| AC-12 | Invalid bar size string raises StressTestError with valid options listed | Unit test per invalid value |
| AC-13 | start >= end date raises StressTestError | Unit test with reversed dates |

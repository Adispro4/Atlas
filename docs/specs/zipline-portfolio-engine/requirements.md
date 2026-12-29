# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| spec_generation_framework.md | PRIMARY | §7 Backtesting Pipeline (locked decisions, data flow), §9 Build Order (3.3 deps: 1.2, 3.1, 3.2) |
| spec_phase_issues.md | PRIMARY | #10 Zipline Python 3.12+ compat, #16 Position sizing → Registry DB convergence, #17 OOS data access pattern, #18 Stop-loss distance, #19 Visualization engine |
| product_requirements (rule) | PRIMARY | BT-01–BT-08, SV-01–SV-05 (Strategy Registry) |
| architecture (rule) | PRIMARY | src/backtest/ boundaries, no src/live/ imports, Zipline adapter location |
| contracts (rule) | PRIMARY | BaseStrategy interface, Pydantic validation, determinism, evaluation framework (§8), friction fidelity (§9) |
| tech_constraints (rule) | SECONDARY | float64 for signal layer, no banned imports, Ruff compliance |
| data_pipeline (rule) | SECONDARY | Parquet schema, canonical DataFrame (consumed by engine) |
| execution_live (rule) | NOT APPLICABLE | Live execution path not involved in this research-side feature |

## Spec Phase Issues Cross-Reference

| Issue # | Title | Resolution in 3.3 |
|---|---|---|
| #10 | Zipline Python 3.12+ Compat | Fail-fast via `ZiplineBundleIngest.check_compatibility()`. If Zipline is not importable, raise `ZiplineCompatibilityError` and terminate. No automatic fallback to vectorbt-only mode. |
| #16 | Position Sizing → Registry DB | 3.3 creates the Strategy Registry DB schema with `optimized_parameters` (TEXT/JSON), `oos_split_ratio` (REAL), `oos_bar_count` (INTEGER), `is_bar_count` (INTEGER) columns. Writes simulation results directly to DB. |
| #17 | OOS Data Access Pattern | Store `oos_bar_count` in Registry DB so downstream sizing evaluator (3.4b) can reconstruct OOS slice from the same temporal split. |
| #18 | Stop-Loss Distance | Not resolved in 3.3 (deferred to 3.4b). 3.3 stores raw metrics only. |
| #19 | Visualization Engine | 3.3 produces `vbt.Portfolio` objects that 3.5 will use for native vectorbt plotting. Design must expose portfolio objects for downstream charting. |

---

## Introduction

The Zipline Portfolio Engine (Feature 3.3) is the multi-strategy portfolio simulation module within the backtesting pipeline. It wraps validated `BaseStrategy` instances into Zipline's `TradingAlgorithm` event-driven loop for realistic cash-allocation simulation, runs a secondary vectorbt validation engine for cross-verification, and persists all baseline metrics to the Strategy Registry SQLite database.

This module:
- Consumes optimized parameters from Feature 3.1 (`optimized_params.json` interim → direct DB write).
- Consumes compiled bcolz bundles from Feature 3.2 (`ZiplineBundleIngest`).
- Produces authoritative Strategy Registry records consumed by Feature 3.4 (evaluation), Feature 3.5 (reporting), and Feature 5.3 (live drift monitor).

File location: `src/backtest/zipline_portfolio_engine.py`
Entry point: `research.py` only. No imports from `src/live/`.

---

## Glossary

- **Portfolio_Engine**: The `ZiplinePortfolioEngine` class — top-level orchestrator that initializes Zipline, wraps strategies, runs simulation, and persists results.
- **Zipline_Adapter**: The `ZiplineAdapter` class — translates a single `BaseStrategy` instance into Zipline-compatible `handle_data()` callbacks within a unified `TradingAlgorithm`.
- **Vectorbt_Validator**: The `VectorbtPortfolioAdapter` class — secondary validation engine that runs multi-strategy backtest using vectorbt's multi-column array matrix.
- **Strategy_Registry_DB**: SQLite database at `research/strategy_registry.sqlite` storing baseline metrics, optimized parameters, and promotion status per strategy.
- **Allocation_Weights**: A `dict[str, float]` mapping `BaseStrategy.name` to fractional capital weight (0.0–1.0). Explicit research-side input, decoupled from live config.
- **Tracking_Error**: The absolute difference between Zipline and vectorbt cumulative returns at simulation end. Default threshold: 0.5%.
- **Cross_Verification_Gate**: Logic that compares Zipline and vectorbt equity curves and logs a warning if divergence exceeds the tracking error threshold.
- **Capital_Allocation_Error**: Custom exception raised when allocation weights violate configured constraints.
- **Zipline_Compatibility_Error**: Existing exception (`src/core/errors.py`) raised when Zipline cannot be imported.
- **Next_Bar_Open_Fill**: Transaction fill model where signals generated at bar `t` close are executed at bar `t+1` open price.

---

## Requirements

### Requirement 1: Zipline Compatibility Gate

**User Story:** As a researcher, I want the portfolio engine to fail immediately if Zipline is unavailable, so that I do not waste time debugging partial simulation failures.

#### Acceptance Criteria

1. WHEN the Portfolio_Engine `run()` method is invoked, THE Portfolio_Engine SHALL call `ZiplineBundleIngest.check_compatibility()` as its first operation, before bundle loading, portfolio accounting initialization, or any simulation iteration begins.
2. IF `check_compatibility()` raises `ZiplineCompatibilityError`, THEN THE Portfolio_Engine SHALL propagate the exception to the caller without catching, wrapping, or suppressing it, and SHALL NOT leave partially initialized simulation state (no open file handles, no bundle references retained).
3. THE Portfolio_Engine SHALL NOT implement any automatic fallback to vectorbt-only mode when Zipline is unavailable.
4. WHEN `check_compatibility()` returns successfully, THE Portfolio_Engine SHALL log the Zipline version (from the returned dict's `zipline_version` field) and Python version (from the returned dict's `python_version` field) at INFO level with domain tag `[SYSTEM.DATA]`.

---

### Requirement 2: Multi-Strategy Capital Allocation

**User Story:** As a researcher, I want to simulate up to 25 strategies sharing a single capital pool with explicit fractional weights, so that I can evaluate portfolio-level performance under realistic allocation constraints.

#### Acceptance Criteria

1. THE Portfolio_Engine SHALL accept an `AllocationWeights` mapping dictionary (`dict[str, float]`) as a required input parameter at simulation invocation, where each value represents a fractional weight in the range [0.0, 1.0] (inclusive of zero for tracking-only, inclusive of 1.0).
2. THE Portfolio_Engine SHALL accept between 1 and 25 independent `BaseStrategy` instances (inclusive) within a single simulation run.
3. IF the provided strategy list contains zero strategies or more than 25 strategies, THEN THE Portfolio_Engine SHALL raise `CapitalAllocationError` specifying the invalid count and the permitted range of 1 to 25.
4. WHEN `allow_overallocation` is False (the default), THE Portfolio_Engine SHALL validate that the sum of all allocation weights is less than or equal to 1.0 with a tolerance of 1e-9 for floating-point summation.
5. IF the sum of allocation weights exceeds 1.0 (beyond 1e-9 tolerance) and `allow_overallocation` is False, THEN THE Portfolio_Engine SHALL raise `CapitalAllocationError` with a message including the computed sum rounded to 6 decimal places.
6. WHEN `allow_overallocation` is True, THE Portfolio_Engine SHALL bypass the weight-sum validation and permit weights summing above 1.0 for exploratory research.
7. IF any individual allocation weight is less than 0.0 (negative) or is not a finite number (NaN/Inf), THEN THE Portfolio_Engine SHALL raise `CapitalAllocationError` identifying the invalid key and its value. A weight of exactly 0.0 is permitted for tracking-only strategies that do not receive capital allocation.
8. THE Portfolio_Engine SHALL validate that every key in `AllocationWeights` corresponds to a `BaseStrategy.name` in the provided strategy list.
9. IF an allocation key has no matching strategy in the provided list, THEN THE Portfolio_Engine SHALL raise `CapitalAllocationError` identifying the orphaned key.
10. IF a strategy in the provided list has no corresponding allocation key, THEN THE Portfolio_Engine SHALL raise `CapitalAllocationError` identifying the unallocated strategy name.
11. WHEN a new trading session begins in the simulation, THE Zipline_Adapter SHALL compute each strategy's available capital as `weight × portfolio_cash_balance` and constrain that strategy's order sizing to its computed allocation for the duration of that session.
12. THE Portfolio_Engine SHALL perform all allocation validation (criteria 3–10) before initiating any Zipline simulation, failing fast with no partial execution on validation error.

---

### Requirement 3: Zipline Adapter — Strategy Wrapping

**User Story:** As a researcher, I want BaseStrategy instances translated into Zipline's event-driven simulation, so that I can model realistic multi-strategy order execution with shared capital.

#### Acceptance Criteria

1. THE Zipline_Adapter SHALL wrap one or more `BaseStrategy` instances into a single Zipline `TradingAlgorithm` simulation, where each strategy is associated with exactly one instrument and one `allocation_weight`.
2. WHEN `handle_data()` is invoked by Zipline on each bar, THE Zipline_Adapter SHALL construct a pandas DataFrame for each registered strategy containing columns `open`, `high`, `low`, `close`, `volume` with a UTC DatetimeIndex, sourced from Zipline's `data.history()` for that strategy's instrument, and call `generate_signals(data)` with at least `min_warmup_bars` rows.
3. THE Zipline_Adapter SHALL NOT call `generate_signals()` for a strategy until the simulation has accumulated at least `min_warmup_bars` completed historical bars for that strategy's instrument, skipping that strategy silently on each bar until the threshold is met.
4. WHEN a strategy returns a signal dict that passes `SignalOutput` validation with `signal == 1` (long), THE Zipline_Adapter SHALL submit a Zipline `order_target_value()` sized to `allocation_weight * portfolio_value` for that strategy's instrument.
5. WHEN a strategy returns a signal dict that passes `SignalOutput` validation with `signal == -1` (short), THE Zipline_Adapter SHALL submit a Zipline `order_target_value()` with a target value of zero to fully exit that strategy's position for that instrument.
6. WHEN a strategy returns a signal dict that passes `SignalOutput` validation with `signal == 0` (flat), THE Zipline_Adapter SHALL not submit any order and maintain the current position without modification.
7. THE Zipline_Adapter SHALL enforce next-bar-open transaction fills by setting Zipline's `set_slippage()` and `set_commission()` models during `initialize()`, ensuring signals generated at bar `t` close are executed at bar `t+1` open price via Zipline's native event-driven execution model.
8. THE Zipline_Adapter SHALL apply transaction costs using Zipline slippage models configured with `SystemConfig.backtest.default_slippage_bps` (converted to a fractional spread) and commission models matching the per-asset-class rates in `SystemConfig.backtest.transaction_costs`, falling back to the equities cost model when no matching asset class entry exists.
9. IF `generate_signals()` raises an exception or returns a dict that fails `SignalOutput` validation, THEN THE Zipline_Adapter SHALL skip that strategy's signal for the current bar, log the failure with the strategy name and bar timestamp, and continue processing remaining strategies without halting the simulation.
10. IF a strategy's `generate_signals()` call exceeds 5000 milliseconds of wall-clock time, THEN THE Zipline_Adapter SHALL treat it as a failed signal for that bar, skip order generation for that strategy, and log a timeout warning with the strategy name and elapsed duration.

---

### Requirement 4: Vectorbt Portfolio Validator

**User Story:** As a researcher, I want a secondary vectorbt simulation to cross-verify the Zipline results, so that I can detect simulation implementation errors.

#### Acceptance Criteria

1. THE Vectorbt_Validator SHALL consume the per-strategy signal arrays cached during the Zipline simulation pass, using the same symbols, date range, and `min_warmup_bars` offset, to drive vectorbt portfolio simulation without re-invoking `generate_signals()`.
2. THE Vectorbt_Validator SHALL run one `vbt.Portfolio.from_signals()` call per strategy, setting `init_cash` to `initial_capital * allocation_weight` for that strategy, so that each strategy simulates its weighted capital share independently.
3. THE Vectorbt_Validator SHALL enforce the same next-bar-open fill model as the Zipline_Adapter: signal arrays shifted by +1 bar before passing to `vbt.Portfolio.from_signals()`, so that signals at bar `t` close execute at bar `t+1` open.
4. THE Vectorbt_Validator SHALL configure vectorbt friction parameters to match the Zipline simulation by setting `slippage` to `default_slippage_bps / 10_000` and `fixed_fees` to the applicable `commission_minimum` from `SystemConfig.backtest.transaction_costs`.
5. THE Vectorbt_Validator SHALL return a `dict[str, vbt.Portfolio]` mapping each `BaseStrategy.name` to its corresponding `vbt.Portfolio` object, included in the structured result object returned by the Portfolio_Engine for downstream use by Feature 3.5.
6. WHEN the vectorbt library is not importable, THE Portfolio_Engine SHALL log a WARNING with domain tag `[SYSTEM.DATA]` including the import error detail, skip the Vectorbt_Validator and Cross_Verification_Gate entirely, and continue execution without raising an exception.
7. IF a strategy's `generate_signals()` raises an exception during vectorbt signal replay, THEN THE Vectorbt_Validator SHALL log the error at ERROR level, exclude that strategy from the vectorbt results, and continue validation for the remaining strategies.
8. THE Vectorbt_Validator SHALL reuse the signal arrays already computed during the Zipline simulation pass (cached per-strategy per-bar) rather than re-invoking `generate_signals()` a second time, eliminating redundant computation and guaranteeing identical signal inputs to both engines.

---

### Requirement 5: Cross-Verification Gate

**User Story:** As a researcher, I want automatic divergence detection between the two simulation engines, so that I can identify discrepancies that indicate implementation bugs.

#### Acceptance Criteria

1. WHEN both Zipline and vectorbt simulations complete successfully, THE Cross_Verification_Gate SHALL compute the absolute tracking error per strategy as `abs(zipline_final_cumulative_return - vectorbt_final_cumulative_return)` where cumulative return is the total percentage gain from simulation start to end.
2. WHEN both simulations complete successfully, THE Cross_Verification_Gate SHALL compute an aggregate portfolio-level tracking error as the allocation-weighted sum of per-strategy tracking errors.
3. IF the aggregate portfolio-level tracking error exceeds the configured threshold (default 0.005, representing 0.5 percentage points), THEN THE Cross_Verification_Gate SHALL log a `[SYSTEM.DATA] WARNING` message including: the computed aggregate tracking error value, the threshold value, and a per-strategy breakdown listing each strategy name with its individual tracking error.
4. THE Cross_Verification_Gate SHALL NOT raise an exception or halt execution when tracking error exceeds the threshold (non-blocking warning only).
5. IF either simulation engine failed or was skipped (e.g., vectorbt not importable per Requirement 4 criterion 6), THEN THE Cross_Verification_Gate SHALL skip comparison, log an INFO message indicating cross-verification was not performed and the reason, and store `None` as the tracking error in the simulation output.
6. THE Cross_Verification_Gate SHALL store the computed tracking error results in the simulation output object as a structured dict containing: the aggregate tracking error value (float or None), the per-strategy breakdown (dict mapping strategy name to individual tracking error), and a boolean `threshold_exceeded` flag.

---

### Requirement 6: Strategy Registry Database Schema

**User Story:** As a researcher, I want simulation results persisted to a structured SQLite database, so that downstream features (evaluation, drift monitoring) can query baseline metrics programmatically.

#### Acceptance Criteria

1. THE Portfolio_Engine SHALL create the Strategy_Registry_DB file at the path specified by `SystemConfig.storage.strategy_registry_db` using `pathlib.Path` for path construction, creating any intermediate parent directories if they do not exist.
2. IF the database file does not exist, THEN THE Portfolio_Engine SHALL autonomously initialize the schema using defensive `CREATE TABLE IF NOT EXISTS` statements and apply `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL` before any data writes.
3. THE Portfolio_Engine SHALL NOT depend on external migration scripts or manual database setup.
4. THE Strategy_Registry_DB SHALL contain a `strategies` table with the following columns: `strategy_name` (TEXT, PRIMARY KEY, max 64 characters matching pattern `[a-z][a-z0-9_]*`), `source_hash` (TEXT NOT NULL, exactly 64 hex characters representing SHA-256), `optimized_parameters` (TEXT NOT NULL, storing a JSON object), `oos_split_ratio` (REAL NOT NULL, range 0.0 exclusive to 1.0 exclusive), `oos_bar_count` (INTEGER NOT NULL, minimum 1), `is_bar_count` (INTEGER NOT NULL, minimum 1), `timestamp` (TEXT NOT NULL, ISO 8601 UTC format), `status` (TEXT NOT NULL, one of: `screened`, `sized`, `promoted`, `discarded`), `metrics_json` (TEXT NOT NULL, storing a JSON object), `selected_sizing_rule` (TEXT, nullable until Feature 3.4b populates it), `sizing_parameters` (TEXT, nullable, storing a JSON object when present), `sizing_adjusted_metrics` (TEXT, nullable, storing a JSON object when present).
5. WHEN a simulation completes successfully, THE Portfolio_Engine SHALL write or update one row per strategy with the computed metrics, source hash, optimized parameters, OOS split ratio, OOS bar count, IS bar count, and timestamp set to the current UTC time.
6. THE Portfolio_Engine SHALL compute the source hash using SHA-256 of the strategy source file bytes via the same algorithm as `SweepEngine._compute_source_hash()`: `hashlib.sha256(Path(inspect.getfile(strategy_class)).read_bytes()).hexdigest()`.
7. THE Portfolio_Engine SHALL use `INSERT OR REPLACE` semantics keyed on `strategy_name` so re-running a simulation updates existing records rather than creating duplicates.
8. IF a simulation fails before producing valid metrics, THEN THE Portfolio_Engine SHALL NOT write or update any row in the `strategies` table for that strategy, preserving the previous record if one exists.
9. WHEN writing `metrics_json`, THE Portfolio_Engine SHALL store a JSON object containing at minimum the keys: `sharpe_ratio`, `sortino_ratio`, `max_drawdown`, `calmar_ratio`, `win_rate`, `profit_factor`, `total_return`, and `total_trades`, with all numeric values as finite floats (no NaN or Infinity).
10. IF the SQLite write operation fails due to a database error, THEN THE Portfolio_Engine SHALL log a `[SYSTEM.DATA] ERROR` message including the strategy name and error description, and raise the exception to the caller without silencing it.

---

### Requirement 7: Next-Bar-Open Fill Model

**User Story:** As a researcher, I want all simulated transactions to execute at the next bar's open price, so that the backtest does not contain lookahead bias.

#### Acceptance Criteria

1. THE Zipline_Adapter SHALL configure Zipline's `TradingAlgorithm` with `slippage.FixedBasisPointsSlippage` using the `default_slippage_bps` value from `SystemConfig.backtest`, where `default_slippage_bps` is an integer ranging from 0 to 100 basis points.
2. WHEN a strategy's `generate_signals()` produces a non-zero signal on bar `t`, THE Zipline_Adapter SHALL place the corresponding order within Zipline's `handle_data()` for bar `t` such that Zipline's native execution model fills the order at bar `t+1` open price plus the configured slippage, and SHALL NOT invoke any Zipline API that forces same-bar execution.
3. WHEN generating entry or exit boolean signal arrays for vectorbt simulation, THE Vectorbt_Validator SHALL shift each signal array forward by exactly 1 position (index `[i]` becomes `[i+1]`) and set the first element to `False`, before passing arrays to `vbt.Portfolio.from_signals()`, so that a signal generated at bar `t` triggers execution at bar `t+1`.
4. IF the +1 shift causes a signal to fall on the final bar of the price series (i.e., bar index `len(close) - 1`), THEN THE Vectorbt_Validator SHALL discard that shifted signal by setting it to `False`, since no subsequent bar exists to provide a fill price.
5. IF an order placed by the Zipline_Adapter on the final bar of the simulation cannot fill because no subsequent bar exists, THEN THE Zipline_Adapter SHALL NOT record a fill for that order and SHALL log the unfilled order at DEBUG level with domain tag `[SYSTEM.DATA]`.

---

### Requirement 8: Simulation Configuration

**User Story:** As a researcher, I want configurable simulation parameters, so that I can adjust capital, date ranges, and cost models for different research scenarios.

#### Acceptance Criteria

1. THE Portfolio_Engine SHALL accept an `initial_capital` parameter of type `float` (default: 100,000.0) specifying the starting portfolio value, constrained to the range 1,000.0 to 1,000,000,000.0 inclusive.
2. THE Portfolio_Engine SHALL accept `start_date` and `end_date` parameters of type `datetime.date` to bound the simulation period, where `start_date` must be strictly earlier than `end_date`.
3. IF `start_date` is not earlier than `end_date`, THEN THE Portfolio_Engine SHALL raise a configuration validation error indicating the invalid date range without initiating the simulation.
4. THE Portfolio_Engine SHALL read slippage and commission configuration from `SystemConfig.backtest.transaction_costs` and `SystemConfig.backtest.default_slippage_bps`, applying the `default_slippage_bps` value uniformly to all assets that lack an explicit entry in `transaction_costs`.
5. THE Portfolio_Engine SHALL accept a `tracking_error_threshold` parameter of type `float` (default: 0.005, representing 0.5%) for the Cross_Verification_Gate.
6. THE Portfolio_Engine SHALL accept an `allow_overallocation` boolean parameter (default: False) controlling the weight-sum validation behavior.
7. IF `initial_capital` is outside its permitted range (1,000.0 to 1,000,000,000.0), THEN THE Portfolio_Engine SHALL raise a configuration validation error specifying the parameter name, provided value, and permitted bounds.
8. IF the simulation date range extends beyond available data boundaries, THEN THE Portfolio_Engine SHALL constrain the effective simulation period to the intersection of the requested range and available data, and log a WARNING indicating the adjusted start and/or end dates.

---

### Requirement 9: Optimized Parameters Ingestion

**User Story:** As a researcher, I want the portfolio engine to consume optimized parameters from the screening pipeline, so that strategies are simulated with their best-performing configurations.

#### Acceptance Criteria

1. THE Portfolio_Engine SHALL accept strategy instances that are already instantiated with their optimized parameters via constructor injection, requiring each instance to expose a `parameters` dict attribute containing key-value pairs where keys are strings and values are JSON-serializable primitives (int, float, str, bool, or None).
2. IF a strategy instance does not expose a `parameters` attribute or the attribute is not a dict with JSON-serializable values, THEN THE Portfolio_Engine SHALL reject the strategy with a validation error before simulation begins.
3. WHEN writing to the Strategy_Registry_DB, THE Portfolio_Engine SHALL serialize each strategy's `parameters` dict to a JSON string via `json.dumps()` with `sort_keys=True` and store it in the `optimized_parameters` column (TEXT).
4. WHEN writing to the Strategy_Registry_DB, THE Portfolio_Engine SHALL persist `SystemConfig.backtest.oos_split_ratio` (a float between 0 exclusive and 1 exclusive, default 0.3) in the `oos_split_ratio` column (REAL).
5. WHEN writing to the Strategy_Registry_DB, THE Portfolio_Engine SHALL compute `is_bar_count` as `floor(total_bar_count * (1 - oos_split_ratio))` and `oos_bar_count` as `total_bar_count - is_bar_count`, where `total_bar_count` is the number of bars in the simulation data for that strategy's symbol, and persist both as INTEGER values.
6. IF `total_bar_count` is zero or negative, THEN THE Portfolio_Engine SHALL reject the write with a logged error and skip persisting that strategy's row without halting the overall simulation result persistence for other strategies.
7. IF the serialized `optimized_parameters` JSON string exceeds 65,536 bytes (64KB), THEN THE Portfolio_Engine SHALL raise a validation error identifying the strategy name and the serialized size, rejecting the write.
8. THE Portfolio_Engine SHALL validate each strategy's `name` property matches the pattern `[a-z][a-z0-9_]*` with length 1-64 characters before any DB operation, raising a validation error if the name is malformed.

---

### Requirement 10: Simulation Metrics Computation

**User Story:** As a researcher, I want comprehensive performance metrics computed from the portfolio simulation, so that I can evaluate strategy viability before live deployment.

#### Acceptance Criteria

1. WHEN a simulation completes, THE Portfolio_Engine SHALL compute per-strategy metrics by calling `MetricsCalculator.compute_all()` from `src/backtest/metrics.py` once per strategy, passing that strategy's equity curve (1-D float64 array), trade PnL array, trade records structured array, the bar duration in minutes derived from the strategy's timeframe, and the strategy's close price array.
2. WHEN a simulation includes 2 or more strategies, THE Portfolio_Engine SHALL compute portfolio-level aggregate metrics by constructing a combined equity curve as the bar-by-bar sum of per-strategy equity contributions (each strategy's equity curve scaled by its allocation weight), and passing that combined curve to `MetricsCalculator.compute_all()`.
3. WHEN per-strategy metrics are computed, THE Portfolio_Engine SHALL serialize the complete metrics dict as a JSON string and write it to the `metrics_json` column of the corresponding strategy row in the Strategy_Registry_DB.
4. THE Portfolio_Engine SHALL compute all metrics AFTER applying transaction costs (commission per the asset-class model from `SystemConfig.backtest.transaction_costs`) and slippage (per `SystemConfig.backtest.default_slippage_bps`) to every simulated trade, such that equity curves and trade PnL arrays reflect post-friction values before any metric calculation.
5. WHEN a simulation completes, THE Portfolio_Engine SHALL return a structured result object containing: per-strategy equity curves (dict mapping strategy name to 1-D float64 array), per-strategy metrics (dict mapping strategy name to the metrics dict), aggregate portfolio metrics (single metrics dict for the combined equity curve), tracking error results, and per-strategy `vbt.Portfolio` objects (dict mapping strategy name to the object, or None when vectorbt unavailable).
6. IF a simulation contains only 1 strategy, THEN THE Portfolio_Engine SHALL set the aggregate portfolio metrics equal to that strategy's per-strategy metrics and skip combined equity curve construction.
7. IF `MetricsCalculator.compute_all()` returns NaN for all metrics of a given strategy, THEN THE Portfolio_Engine SHALL log a WARNING with domain tag `[SYSTEM.DATA]` identifying the strategy name, and include the NaN-valued metrics dict in the result object without discarding the strategy from the output.

---

### Requirement 11: Data Source Integration

**User Story:** As a researcher, I want the portfolio engine to consume data from the project's canonical Parquet store and Zipline bundles, so that all engines use a single source of truth.

#### Acceptance Criteria

1. THE Zipline_Adapter SHALL consume pricing data exclusively from Zipline bcolz bundles located at `{project_root}/data/zipline_bundles/` compiled by `ZiplineBundleIngest` (Feature 3.2).
2. THE Vectorbt_Validator SHALL consume pricing data exclusively from the project's `ParquetStore` via `ParquetStore.read(symbol, sec_type, bar_size)`, using the same canonical Parquet files used by the screener and bundle ingest.
3. THE Portfolio_Engine SHALL NOT create any separate data pipeline, intermediate file, or duplicated data storage.
4. WHEN a simulation is requested, THE Portfolio_Engine SHALL validate that the Zipline bundle directory exists and contains bcolz data for every requested symbol before starting simulation.
5. IF one or more requested symbols are not found in the bundle, THEN THE Portfolio_Engine SHALL raise `BundleIngestError` with a message listing each missing symbol by name.
6. IF `ParquetStore.read()` returns `None` for a requested symbol during Vectorbt validation, THEN THE Vectorbt_Validator SHALL log a WARNING and exclude that strategy from cross-verification rather than raising an exception.
7. IF the Zipline bundle directory does not exist at the expected path, THEN THE Portfolio_Engine SHALL raise `BundleIngestError` with a message indicating the missing bundle directory path and advising that `ZiplineBundleIngest` must be run first.
8. WHEN validating bundle contents, THE Portfolio_Engine SHALL complete the check for all requested symbols before raising a single aggregated error rather than failing on the first missing symbol.

---

### Requirement 12: Module Isolation and Entry Point

**User Story:** As a developer, I want the portfolio engine to respect module boundaries, so that live execution paths remain uncontaminated.

#### Acceptance Criteria

1. THE Portfolio_Engine module SHALL reside at `src/backtest/zipline_portfolio_engine.py`.
2. THE Portfolio_Engine SHALL NOT contain any direct import statements referencing `src/live/`, `src/dashboard/`, or `src/notifications/` packages or any of their submodules.
3. THE Portfolio_Engine SHALL defer all Zipline and vectorbt import statements to within function or method bodies so that importing the module itself (`import src.backtest.zipline_portfolio_engine`) succeeds without raising `ImportError` even when Zipline and vectorbt are not installed in the environment.
4. IF a method requiring Zipline or vectorbt is called and the library is not installed, THEN THE Portfolio_Engine SHALL raise `ImportError` with a message indicating which library is missing.
5. THE Portfolio_Engine SHALL be invocable exclusively from `research.py` as its entry point, enforced by the existing `import-linter` contracts that prevent `src/live/` from importing `src/backtest/`.
6. THE Portfolio_Engine SHALL emit all log output via `logging.getLogger(__name__)` with domain extra field `[SYSTEM.DATA]`, and SHALL NOT use `print()` statements.

---

## Non-Functional Requirements

### NFR-1: Performance

1. THE Portfolio_Engine SHALL complete a 25-strategy simulation over 5 years of daily data within 120 seconds on a modern desktop (8-core, 32GB RAM).
2. THE Portfolio_Engine SHALL NOT load all strategy DataFrames simultaneously — streaming or lazy loading permitted for memory efficiency.

### NFR-2: Reliability

1. THE Portfolio_Engine SHALL write Strategy_Registry_DB records within a transaction — partial writes on crash are rolled back.
2. THE Portfolio_Engine SHALL use `journal_mode=WAL` and `synchronous=NORMAL` for the Strategy_Registry_DB connection.

### NFR-3: Portability

1. THE Portfolio_Engine SHALL use `pathlib.Path` for all path construction.
2. THE Portfolio_Engine SHALL function identically on Windows and Linux without platform-specific code.

### NFR-4: Testability

1. THE Portfolio_Engine SHALL accept all external dependencies via constructor injection (config, ParquetStore, BundleIngest instance).
2. THE Portfolio_Engine SHALL be testable with mock data without requiring real Zipline bundles or installed Zipline.

---

## Edge Cases & Failure Modes

### EC-1: Zero Strategies Provided
- IF an empty strategy list is passed, THEN THE Portfolio_Engine SHALL raise `CapitalAllocationError` with a descriptive message specifying that at least 1 strategy is required.

### EC-2: Single Strategy (Degenerate Portfolio)
- WHEN only one strategy is provided with weight 1.0, THE Portfolio_Engine SHALL function correctly as a single-strategy simulation without special-case logic.

### EC-3: Strategy Raises Exception During Simulation
- IF a strategy's `generate_signals()` raises an unhandled exception during Zipline simulation, THEN THE Zipline_Adapter SHALL log the error at ERROR level, treat the bar as `signal=0` (flat), and continue simulation for remaining strategies.
- THE Zipline_Adapter SHALL NOT halt the entire simulation for a single strategy failure.

### EC-4: Insufficient Warmup Data
- IF the simulation date range provides fewer bars than a strategy's `min_warmup_bars`, THEN THE Zipline_Adapter SHALL skip that strategy entirely and log a WARNING.

### EC-5: Empty Bundle for Symbol
- IF the Zipline bundle contains no data for a symbol required by a strategy, THEN THE Portfolio_Engine SHALL log an ERROR and exclude that strategy from the simulation rather than crashing.

### EC-6: Database File Locked
- IF the Strategy_Registry_DB file is locked by another process, THEN THE Portfolio_Engine SHALL retry with a 5-second `busy_timeout` before raising an exception.

### EC-7: NaN/Inf in Metrics
- WHEN `MetricsCalculator.compute_all()` returns NaN or Inf values, THE Portfolio_Engine SHALL convert them to `null` in JSON serialization (consistent with `SweepEngine._sanitize_metrics()` behavior).

### EC-8: Vectorbt Unavailable
- WHEN vectorbt is not importable, THE Portfolio_Engine SHALL skip the Vectorbt_Validator and Cross_Verification_Gate, log a WARNING, and return results from Zipline only.

### EC-9: Allocation Weight of Zero
- WHEN a strategy has an allocation weight of exactly 0.0, THE Portfolio_Engine SHALL include the strategy in the simulation but allocate zero capital (effectively a no-op position, useful for tracking-only).

### EC-10: Maximum Strategy Count Exceeded
- IF more than 25 strategies are provided, THEN THE Portfolio_Engine SHALL raise `CapitalAllocationError` identifying the limit of 25 and the count provided.

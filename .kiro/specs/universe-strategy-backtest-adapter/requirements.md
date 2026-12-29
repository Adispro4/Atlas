# Requirements Document

## Introduction

BaseUniverseStrategy Interface & Universe Backtest Adapter (Feature 8.1). This feature introduces a new abstract base class, `BaseUniverseStrategy`, for factor-based and universe-scanning trading strategies that coexists alongside the existing `BaseStrategy` for single-symbol strategies. Where `BaseStrategy` operates on one instrument and emits a scalar signal, `BaseUniverseStrategy` scans a universe of up to 500 instruments and outputs a `PortfolioTarget` containing target position weights for ~20 holdings. The feature also delivers a standalone `UniverseBacktestAdapter` — a NumPy/Pandas-based portfolio simulator that iterates over rebalance dates, invokes `generate_portfolio()`, computes trade deltas, applies transaction costs, and tracks turnover. A new `TurnoverEvaluator` plugs into the existing polymorphic evaluation pipeline for universe strategy quality gating. Universe definitions are stored as external YAML/JSON files referenced by name in the Strategy Registry, which gains a `strategy_type` discriminator column to distinguish single-symbol from universe strategies.

This is Phase 8, Feature 8.1 in the build order. All three upstream dependencies are confirmed built: Feature 1.2 (BaseStrategy), Feature 3.3 (Zipline Portfolio Engine / Strategy Registry DB), and Feature 2.2 (Historical Data Downloader / ParquetStore).

---

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `contracts.md` | PRIMARY | §2 BaseUniverseStrategy interface definition + PortfolioTarget model, §1 OOP (composition, DI, max inheritance depth 2), §4 signal contract (PortfolioTarget as universe equivalent), §5 Pydantic validation boundaries (strict=True for output model), §7 determinism verification (adapted for generate_portfolio), §8 polymorphic evaluation framework (TurnoverEvaluator as 4th concrete implementation), §9 friction fidelity (transaction costs on every simulated trade), §10 virtual ledger (multi-symbol per strategy — no change needed), §11 computation budget (relaxed for universe strategies) |
| `architecture.md` | PRIMARY | §2 project layout (src/strategy/, src/backtest/), §3 module responsibilities (strategy package + backtest package file tables), §4 cross-contamination DAG (strategy cannot import from gateway/execution/backtest), §5 backtest native host execution, §9 `__all__` exports, §10 test directory structure |
| `product_requirements.md` | PRIMARY | US-01 through US-10 (universe strategy requirements), §5 backtesting pipeline canonical flow, §6 Phase 8 build order (8.1 depends on 1.2, 3.3, 2.2), §7 dependency summary |
| `spec_generation_framework.md` | GOVERNING | All spec generation rules — three-file protocol, EARS patterns, integration matrix, anti-overengineering |
| `tech_constraints.md` | SECONDARY | §1 numeric precision (float64 for signal/indicator layer, Decimal for money path — backtest adapter uses float64 per signal layer convention), §3 import security (banned imports enforced by validation gate), §5 test coverage (80% standard path for backtest modules), §9 consolidated prohibition table (no I/O in generate_portfolio, determinism, no hardcoded parameters) |
| `execution_live.md` | SECONDARY | §5 bracket exemption for universe strategies (US-08 — forward-compatibility guard), §9 risk gate modifications for universe strategies (gates 3, 4, 9 skipped — forward-compatibility for Feature 8.2/8.3), §4 universe strategy scheduling (no signal freshness — rebalance at wake time) |
| `data_pipeline.md` | SECONDARY | §5 canonical OHLCV DataFrame schema (universe_data dict values conform to this), §15 daily strategy scheduling pattern (universe rebalance follows same scheduled-wake model) |

---

## Spec Phase Issues Cross-Reference

| Issue | Resolution Status | How Resolved |
|---|---|---|
| **#20** Universe/Factor Strategy Support (P1) | **DIRECTLY GOVERNS** | All 8 pre-decided architecture decisions are binding and implemented in this spec. `BaseUniverseStrategy` ABC, `PortfolioTarget` model, scheduled-wake model, ParquetStore data source, batch delta execution (deferred to 8.2), portfolio-level risk (deferred to 8.3), relaxed computation budget, `UniverseBacktestAdapter` for research path. |
| **#7** `on_fill()` responsibility boundary (P1) | **APPLIES** | Same informational-only contract as `BaseStrategy`. Universe strategy `on_fill()` receives a typed dict and returns None. Cannot return instructions. |
| **#16** Position sizing — registry convergence (P2) | **APPLIES** | Universe strategies use weight-based sizing natively (target weights in `PortfolioTarget`). The `strategies` table gains `strategy_type` column. Universe-specific metrics stored in existing `metrics_json` JSON blob. |
| **#10** Zipline compatibility (P0) | **RESOLVED** | Zipline is confirmed working in Phase 3. The `UniverseBacktestAdapter` is a standalone NumPy/Pandas simulator — it does NOT use Zipline. The adapter reads directly from ParquetStore, same as `VectorbtAdapter`. |
| **#25** Agent review queue — source tagging (P1) | **AWARENESS** | The `source` column already exists in the `strategies` table (added by Feature 3.8). Universe strategies registered via the adapter use `source="manual"` by default. No change needed. |

### Issues Evaluated and Not Applicable

| Issue | Why N/A |
|---|---|
| #1 Engine dispatch hooks | Resolved in Feature 5.1. Feature 8.1 is research-path only; live dispatch is Feature 8.2. |
| #2 Capital weight binding | Resolved in Feature 5.2. Universe capital allocation deferred to Feature 8.2. |
| #29 Dual dispatch mode | Resolved in Feature 5.1. Universe live dispatch is Feature 8.2. |
| #3 Rate limiter params | Resolved in Feature 4.2. Research path does not use rate limiter. |
| #14 Dual timing mechanism | Resolved in Feature 5.1. Backtest adapter has its own configurable timeout. |
| #28 CLI extraction | Resolved in Feature 4.1. `src/cli/` already exists. |

---

## Audit & Backlog Cross-Reference

### audit_notes.md Relevant Items

- **Track C (2026-09-03) C-01**: `src/live/` split into `src/gateway/` + `src/execution/`. Feature 8.1 creates files in `src/strategy/` and `src/backtest/` — neither affected by the split. Forward-compatibility note: Feature 8.2 (live path) will use the new package names.
- **Track C (2026-09-03) C-04**: `generate_signals()` return type updated to `SignalDict | SignalOutput`. `generate_portfolio()` returns `PortfolioTarget` — a separate Pydantic model in `src/strategy/models.py`, following the same pattern.
- **Track C (2026-09-03) C-11**: Timeframe-proportional computation budgets defined in `StrategyConfig`. Universe strategies have a separate research-path timeout (`backtest.universe_computation_timeout_sec`), not the live-path `computation_time_budgets_ms`.
- **Track B (2026-09-03) B-009**: `SignalDict` TypedDict pattern established. A `PortfolioTargetDict` TypedDict companion for `PortfolioTarget` follows the same pattern.
- **Track B (2026-09-03) B-010**: `NAME_PATTERN` and `NAME_MAX_LENGTH` are public in `base.py`. Reused in `BaseUniverseStrategy` name validation — no duplication.
- **Steering Rule Review (2026-09-02) R-03**: `__all__` semantics clarified — package `__init__.py` re-exports cross-boundary names; module `__all__` lists all public names. Feature 8.1 follows this rule for both `base_universe.py` and `models.py`.

### review_backlog.md Relevant Items

- **T2 (Track A/B) mypy strict mode**: 371 errors project-wide. Not blocking. `BaseUniverseStrategy` and adapter code will include full type annotations.
- **T3 (Feature 3.3b) split utility extraction**: The `floor(N * (1.0 - oos_split_ratio))` split formula is used by the universe adapter for IS/OOS evaluation. Uses the existing pattern — no new copy introduced.
- **T3 (Feature 3.8) evaluator chain duplication**: The `TurnoverEvaluator` will be registered in `EVALUATOR_REGISTRY` (same pattern as existing evaluators). No duplication of evaluator instantiation logic.
- No open T2 items directly impact Feature 8.1.

---

## Glossary

- **BaseUniverseStrategy**: Abstract base class for factor-based and universe-scanning strategies. Inherits from `abc.ABC`. Produces a `PortfolioTarget` from a universe of instruments.
- **PortfolioTarget**: Frozen Pydantic model representing the target portfolio output from `generate_portfolio()`. Contains position weights, confidence, and audit metadata.
- **PortfolioTargetDict**: `TypedDict` companion for `PortfolioTarget`, providing static type checking for dict-returning strategies (same pattern as `SignalDict`).
- **UniverseBacktestAdapter**: Standalone NumPy/Pandas portfolio simulator for universe strategies. Iterates over rebalance dates, calls `generate_portfolio()`, computes weight deltas, applies transaction costs, and tracks turnover and equity.
- **Rebalance_Frequency**: One of `"daily"`, `"weekly"`, or `"monthly"`. Controls how often `generate_portfolio()` is invoked during simulation.
- **Universe_Definition_File**: A YAML or JSON file listing the full set of symbols in a named universe (e.g., `sp500.yaml`). Stored in `research/universes/`.
- **Turnover**: The fraction of portfolio value traded at each rebalance, measured as `sum(abs(weight_delta)) / 2`. Annualized turnover is the mean per-rebalance turnover scaled to one year.
- **TurnoverEvaluator**: A concrete `AbstractStrategyEvaluator` subclass that discards universe strategies with excessive annualized turnover (configurable threshold).
- **Strategy_Registry**: The `strategies` table in `strategy_registry.sqlite`. Gains a `strategy_type` column (`"single_symbol"` or `"universe"`) to distinguish strategy types.
- **ParquetStore**: The existing historical data store (`src/data/historical/parquet_store.py`). Universe strategies read daily OHLCV data from it via `ParquetStore.read(symbol, sec_type, bar_size)`.
- **MetricsCalculator**: The existing performance metrics engine (`src/backtest/metrics.py`). Computes Sharpe, Sortino, max drawdown, etc. from equity curves produced by the universe adapter.

---

## Requirements

### Requirement 1: BaseUniverseStrategy Abstract Base Class

**User Story:** As a strategy developer, I want a dedicated abstract base class for universe/factor strategies, so that I can implement portfolio-construction logic that scans multiple instruments and outputs target position weights.

**Requirement Trace:** US-01, US-02, US-03, US-04, US-05, BT-01

#### Acceptance Criteria

1. THE BaseUniverseStrategy SHALL inherit from `abc.ABC` and reside in `src/strategy/base_universe.py` (contracts.md §2).
2. THE BaseUniverseStrategy SHALL require concrete implementations of the following abstract properties: `name` (str, matching `NAME_PATTERN`, 1–64 chars), `universe_symbols` (list[str], the set of instruments to scan), `rebalance_frequency` (one of `"daily"`, `"weekly"`, `"monthly"`), and `min_warmup_bars` (int >= 1) (US-01, US-02, US-03).
3. THE BaseUniverseStrategy SHALL require a concrete implementation of `generate_portfolio(universe_data: dict[str, pd.DataFrame]) -> PortfolioTarget` that accepts a mapping of symbol to OHLCV DataFrame (UTC DatetimeIndex) and returns a frozen `PortfolioTarget` instance. `generate_portfolio()` SHALL be deterministic (identical input produces byte-identical output) and SHALL perform no I/O (no network, disk, database, or clock access) (US-01, contracts.md §2, §7).
4. THE BaseUniverseStrategy SHALL require a concrete implementation of `on_fill(fill_event: dict[str, object]) -> None` that is informational only, performs no I/O, and returns None (contracts.md §2, spec_phase_issues #7).
5. THE BaseUniverseStrategy SHALL accept an optional `parameters: dict[str, float] | None` constructor argument, defensively copy it, and expose it as a read-only `parameters` property that returns a defensive copy on every access. Subclasses that override `__init__` SHALL call `super().__init__(parameters)` — omitting the call leaves the backing store unset and any `parameters` access raises `AttributeError` (same pattern as `BaseStrategy`).
6. THE BaseUniverseStrategy SHALL NOT import from `src/gateway/`, `src/execution/`, or `src/backtest/` (architecture.md §4).
7. WHEN a concrete BaseUniverseStrategy subclass is instantiated, THE BaseUniverseStrategy `__init__` SHALL validate that `universe_symbols` contains between 1 and 500 elements inclusive, that each element is a non-empty string, and that no duplicate symbols are present. IF any constraint is violated, THEN THE `__init__` SHALL raise `ValueError` with a message identifying the specific violation (US-02).

### Requirement 2: PortfolioTarget Output Model

**User Story:** As the system, I want a Pydantic-validated output model for universe strategy signals, so that every portfolio target is structurally validated before reaching the execution layer or backtest adapter.

**Requirement Trace:** US-01, US-06, contracts.md §2, §5

#### Acceptance Criteria

1. THE PortfolioTarget model SHALL be a frozen Pydantic `BaseModel` with `strict=True` and reside in `src/strategy/models.py` alongside `SignalOutput` (contracts.md §5).
2. THE PortfolioTarget model SHALL contain: `positions` (dict[str, float] — symbol to target weight, 0.0 = exit), `confidence` (float in [0.0, 1.0]), and `metadata` (dict[str, object] — audit trail with factor scores, rankings, etc.) (contracts.md §2).
3. WHEN the PortfolioTarget model is validated, THE PortfolioTarget model SHALL enforce: all position dict keys are non-empty strings (at least 1 character), all position weight values are non-negative, all position weight values are finite (not NaN, not Inf), the sum of all position weights is in the range [0.0, 1.0] inclusive, and the `positions` dict contains at most 500 entries. An empty `positions` dict (zero entries, sum 0.0) SHALL be accepted as valid.
4. THE PortfolioTargetDict TypedDict SHALL be defined in `src/strategy/models.py` as a static-typing companion for `PortfolioTarget` (same pattern as `SignalDict` per Track B B-009).
5. IF `generate_portfolio()` returns a raw dict, THEN the consuming layer (backtest adapter or live dispatcher) SHALL validate it via `PortfolioTarget.model_validate()` before routing to execution or backtest evaluation.
6. IF `PortfolioTarget.model_validate()` raises a `ValidationError`, THEN the consuming layer SHALL log `[STRATEGY.EXEC] ERROR` with the strategy name and validation failure details, and skip the portfolio target without routing it to execution or evaluation (contracts.md §5, checkpoint 3).
7. THE PortfolioTarget model and PortfolioTargetDict SHALL both be exported from `src/strategy/__init__.py` via `__all__` (architecture.md §9).

### Requirement 3: Universe Definition Files

**User Story:** As an operator, I want universe definitions stored as external YAML or JSON files, so that I can share and reuse universe definitions across strategies without bloating the Strategy Registry.

**Requirement Trace:** US-02, US-05

#### Acceptance Criteria

1. THE system SHALL support universe definition files in YAML format (`.yaml`) and JSON format (`.json`) stored in a configurable directory path (default: `research/universes/`).
2. WHEN a universe definition file is loaded, THE system SHALL validate that the file contains: (a) a `symbols` key whose value is a list of between 1 and 500 unique, non-empty strings, each containing no leading or trailing whitespace and no more than 20 characters, (b) an optional `name` key whose value is a non-empty string of no more than 64 characters, and (c) no keys other than `symbols` and `name`.
3. IF a universe definition file cannot be loaded or validated (file not found, permission denied, empty file, invalid YAML/JSON syntax, missing `symbols` key, empty symbols list, symbol count exceeding 500, duplicate symbols, any symbol that is empty, whitespace-only, or exceeds 20 characters, or unrecognized keys), THEN THE system SHALL raise an error indicating the file path and the specific validation failure.
4. THE system SHALL provide a `load_universe(path: Path) -> list[str]` function in `src/strategy/base_universe.py` for loading and validating universe definition files.
5. THE Strategy Registry SHALL store the universe name in the strategy's metadata, not the full list of symbols; the universe name is the value of the `name` key if present in the definition file, or the filename stem (filename without extension) if absent.
6. THE system SHALL use `yaml.safe_load()` exclusively for YAML parsing (never `yaml.load()`), and `json.loads()` for JSON parsing (tech_constraints.md §3 — no unsafe deserialization).
7. THE `load_universe()` function SHALL handle malformed YAML/JSON inputs robustly: IF `yaml.safe_load()` or `json.loads()` returns a data structure that is not a dict (e.g., a list, string, or None from an empty file), THEN THE function SHALL raise a descriptive `ValueError` identifying the actual type returned and the expected dict structure. THE function SHALL NOT impose a file size limit — the 500-symbol count constraint (AC-2) is the sole structural limit on universe size.

### Requirement 4: UniverseBacktestAdapter — Portfolio Simulation Engine

**User Story:** As an operator, I want to backtest universe strategies with realistic rebalance simulation, so that I can evaluate factor-based strategies with proper transaction costs and turnover tracking before live deployment.

**Requirement Trace:** US-10, BT-02, BT-03, BT-05, BT-07

#### Acceptance Criteria

1. THE UniverseBacktestAdapter SHALL reside in `src/backtest/universe_adapter.py` and accept constructor dependencies: `ParquetStore`, `SystemConfig`, and optional `MetricsCalculator` (contracts.md §1 DI).
2. WHEN `run()` is called with parameters `strategy` (`BaseUniverseStrategy` instance), `sec_type` (str), `start_date` (date), `end_date` (date), `initial_capital` (float, default 100_000.0), `universe_name` (str, default `""`), and `rebalance_fixed_cost_usd` (float, default 0.0), THE UniverseBacktestAdapter SHALL: (a) load OHLCV data for all symbols in `strategy.universe_symbols` from `ParquetStore` using bar_size `"1 day"`, (b) construct the `universe_data: dict[str, pd.DataFrame]` mapping containing only symbols with available data, (c) compute rebalance dates from the intersection of all loaded symbols' trading-day indices filtered by `strategy.rebalance_frequency`: `"daily"` selects every trading day, `"weekly"` selects every Monday (or the next available trading day if Monday is a holiday), `"monthly"` selects the first trading day of each calendar month, (d) at each rebalance date, pass `generate_portfolio()` a `universe_data` dict where each symbol's DataFrame is truncated to rows up to and including the rebalance date with at least `strategy.min_warmup_bars` rows available, (e) validate the result via `PortfolioTarget.model_validate()`, (f) compute weight deltas between current holdings and target positions, (g) apply slippage and transaction costs per delta trade, (h) track portfolio equity daily and per-rebalance turnover, (i) after the final trading day, compute IS and OOS metrics via `MetricsCalculator.compute_all()` on the daily equity curve.
3. THE UniverseBacktestAdapter SHALL apply fill prices using the next-open convention: trades triggered by `generate_portfolio()` at rebalance date `t` SHALL execute at the open price of date `t+1` (data_pipeline.md §12 — no lookahead bias). IF rebalance date `t` is the last trading day in the dataset with no `t+1` available, THEN THE adapter SHALL skip that rebalance and log `[SYSTEM.DATA] WARNING` indicating the final rebalance was dropped due to missing next-day fill prices.
4. THE UniverseBacktestAdapter SHALL apply per-trade transaction costs from `config.backtest.transaction_costs` using the asset class matching the `sec_type` parameter, where each symbol whose absolute weight delta exceeds zero constitutes one trade with cost computed on the dollar value of the delta (`abs(weight_delta) × portfolio_equity`), plus a configurable `rebalance_fixed_cost_usd` (default: 0.0) applied once per rebalance event on top of per-trade costs.
5. THE UniverseBacktestAdapter SHALL apply slippage as adverse price movement on every trade: BUY at `open * (1 + slippage_bps / 10000)`, SELL at `open * (1 - slippage_bps / 10000)`, using `config.backtest.default_slippage_bps`.
6. IF a symbol in `universe_symbols` has no data in ParquetStore for the requested date range, THEN THE UniverseBacktestAdapter SHALL exclude that symbol from the simulation and log `[SYSTEM.DATA] WARNING` with the missing symbol and date range. IF a symbol has data that only partially covers the requested date range, THEN THE adapter SHALL include that symbol only for rebalance dates where it has at least `min_warmup_bars` rows of data available.
7. THE UniverseBacktestAdapter SHALL support configurable IS/OOS temporal split using `config.backtest.oos_split_ratio` (default: 0.3). The split SHALL use `floor(n_rebalance_dates * (1 - oos_split_ratio))` to determine the IS/OOS boundary index. Metrics SHALL be computed separately for IS and OOS periods. IF the total number of executable rebalance dates (after dropping any final rebalance with no `t+1` fill date) is fewer than 2, THEN THE adapter SHALL raise a descriptive error indicating insufficient rebalance dates for the requested date range and frequency combination.
8. THE UniverseBacktestAdapter SHALL NOT import from `src/gateway/` or `src/execution/` (architecture.md §4).
9. THE UniverseBacktestAdapter SHALL convert target weights to dollar positions as `weight × current_portfolio_equity` at each rebalance and track portfolio equity at daily granularity by marking all held positions to market using each trading day's close price between rebalances. Unallocated equity (where `sum(weights) < 1.0`) SHALL be tracked as uninvested cash. The resulting daily equity curve (one float64 value per trading day from `start_date` through `end_date`) SHALL be passed to `MetricsCalculator.compute_all()` with `bar_duration_minutes` set to 390.0 (one full RTH trading day).
10. IF the cumulative count of skipped rebalance dates (from exceptions per EC-8 and timeouts per Requirement 10) exceeds 50% of the total executable rebalance dates, THEN THE UniverseBacktestAdapter SHALL abort the simulation and return an error result with a descriptive message indicating the failure ratio. This guard SHALL only count rebalance dates where `generate_portfolio()` was actually invoked and failed — rebalance dates that were never attempted (e.g., because they fell on non-trading days, which should not occur since rebalance dates are computed from actual trading-day indices per AC-2c) SHALL NOT count toward the failure ratio.
11. WHEN the IS or OOS period contains fewer than 3 executable rebalance dates after the temporal split, THE UniverseBacktestAdapter SHALL log `[SYSTEM.DATA] WARNING` indicating that metrics for the short period may be unreliable due to insufficient data points. THE simulation SHALL proceed (not abort) — the WARNING is advisory only, allowing the operator to decide whether to trust the results.

### Requirement 5: Turnover Computation and Reporting

**User Story:** As an operator, I want turnover tracked as a first-class metric, so that I can evaluate whether a factor strategy trades too frequently relative to its alpha.

**Requirement Trace:** US-06, BT-03

#### Acceptance Criteria

1. WHEN a rebalance occurs, THE UniverseBacktestAdapter SHALL compute per-rebalance turnover as `sum(abs(new_weight - old_weight)) / 2` across the union of all symbols present in either the old or new portfolio, where `old_weight` is the drifted portfolio weight immediately before rebalancing (each symbol's current market value divided by total portfolio value, reflecting price changes since the prior rebalance) and `new_weight` is the target weight from `generate_portfolio()`. At the first rebalance, `old_weight` SHALL be 0.0 for all symbols.
2. THE UniverseBacktestAdapter SHALL compute annualized turnover as the mean per-rebalance turnover multiplied by the annualization factor for the strategy's rebalance frequency: 252 for daily, 52 for weekly, 12 for monthly.
3. THE UniverseBacktestAdapter result model SHALL include: `per_rebalance_turnover` (list[float] — one entry per rebalance date, each value in the range [0.0, 1.0]), `mean_turnover` (float — arithmetic mean of all per-rebalance turnover values), `annualized_turnover` (float — mean turnover multiplied by the annualization factor), `total_trades` (int — count of non-zero weight deltas across all symbols and all rebalances, where each symbol with `abs(new_weight - old_weight) > 0` at a given rebalance counts as one trade), and `total_cost_usd` (float — cumulative sum of per-trade transaction costs, per-trade slippage costs, and per-rebalance fixed costs across the full simulation).
4. WHEN the UniverseBacktestAdapter persists results to the Strategy Registry, THE turnover metrics SHALL be included in the `metrics_json` blob under the `"universe_metrics"` key (per Requirement 6 AC-3), alongside standard performance metrics.
5. THE turnover metrics SHALL NOT be added to `MetricsCalculator` or `METRIC_REGISTRY`. They remain in the adapter result model only.

### Requirement 6: Strategy Registry Integration

**User Story:** As an operator, I want universe strategies stored in the same registry as single-symbol strategies with a type discriminator, so that evaluation, reporting, and promotion pipelines work uniformly.

**Requirement Trace:** US-01, SV-01, SV-02, SV-03

#### Acceptance Criteria

1. THE Strategy Registry `strategies` table SHALL gain a `strategy_type` column with values `"single_symbol"` (default) or `"universe"`.
2. WHEN the `strategy_type` column is added to a legacy database, THE migration function SHALL check column existence via `PRAGMA table_info(strategies)` before executing `ALTER TABLE strategies ADD COLUMN strategy_type TEXT NOT NULL DEFAULT 'single_symbol'`, so that running the migration on a database where the column already exists is a no-op that neither errors nor modifies data.
3. WHEN the UniverseBacktestAdapter persists results, THE system SHALL set `strategy_type = 'universe'` and store universe-specific metrics inside the existing `metrics_json` JSON blob under a `"universe_metrics"` top-level key (sibling to `"is_metrics"` and `"oos_metrics"`), containing exactly these sub-keys: `mean_turnover` (float), `annualized_turnover` (float), `total_trades` (int), `holdings_per_rebalance` (list of int), and `per_rebalance_turnover` (list of float).
4. THE Strategy Registry SHALL store the universe definition name (e.g., `"sp500"`) in the `metrics_json` blob under a `"universe_name"` top-level key (sibling to `"universe_metrics"`), not the full symbol list.
5. WHEN a universe strategy is registered, THE system SHALL compute and store `source_hash` as the SHA-256 hash of the strategy source file (same mechanism as single-symbol strategies per SV-03).
6. THE `_init_registry_db()` function in `zipline_portfolio_engine.py` SHALL be updated to include `strategy_type TEXT NOT NULL DEFAULT 'single_symbol'` in the `_STRATEGIES_TABLE_DDL` constant, so that new databases are created with the column and default value from the start.

### Requirement 7: Determinism Verification for Universe Strategies

**User Story:** As the system, I want to verify that `generate_portfolio()` is deterministic, so that the same universe data always produces the same target portfolio.

**Requirement Trace:** contracts.md §7, US-01

#### Acceptance Criteria

1. THE system SHALL provide a `verify_universe_strategy_determinism(strategy_class: type, synthetic_universe_data: dict[str, pd.DataFrame] | None = None, iterations: int = 3) -> bool` function in `src/strategy/validation_gate.py`, exported via `__all__`, following the same pattern as `verify_strategy_determinism()`.
2. WHEN `verify_universe_strategy_determinism()` is called, THE function SHALL: (a) clamp `iterations` to a minimum of 2, (b) generate synthetic OHLCV DataFrames for 5 symbols (`SYN_A` through `SYN_E`) with 100 bars each using the existing `_generate_synthetic_ohlcv()` with a fixed random seed (or use `synthetic_universe_data` if provided), (c) construct the `universe_data` dict mapping each symbol to its DataFrame, (d) call `generate_portfolio()` N times with a deep copy of `universe_data` on each iteration to prevent cross-iteration mutation, (e) convert each `PortfolioTarget` result to a dict via `model_dump()` and serialize via `json.dumps(result, sort_keys=True, default=str)`, (f) compare all serialized outputs against the first, (g) return True only if all iterations produce byte-identical serialized output.
3. IF the strategy cannot be instantiated, raises during `generate_portfolio()`, or produces output that is not JSON-serializable, THEN THE function SHALL return False and log `[STRATEGY.EXEC] ERROR` with the class name, exception type, and iteration index.
4. THE determinism check SHALL be the FIRST validation step before any backtest run, per contracts.md §7.

### Requirement 8: Validation Gate Extension for Universe Strategies

**User Story:** As the system, I want universe strategies validated through the same security and structural gates as single-symbol strategies, so that no unsafe or malformed universe strategy enters the backtest pipeline.

**Requirement Trace:** VG-01, VG-02, VG-03, VG-04, VG-05

#### Acceptance Criteria

1. THE `validate_strategy_module()` function SHALL detect `BaseUniverseStrategy` subclasses in addition to `BaseStrategy` subclasses during Gate 5 (class discovery).
2. THE `validate_strategy()` function SHALL accept both `BaseStrategy` and `BaseUniverseStrategy` subclasses. THE inheritance check (Gate 1) SHALL pass for classes inheriting from either base class. THE property-value check SHALL branch by strategy type: for `BaseUniverseStrategy`, validate `name` (str, 1–64 chars, matching `[a-z][a-z0-9_]*`), `universe_symbols`, `rebalance_frequency`, and `min_warmup_bars` (int >= 1, bool excluded); for `BaseStrategy`, validate `name`, `timeframe`, and `min_warmup_bars` unchanged from the current implementation.
3. THE AST security scan (Gate 3 of `validate_strategy_module()`) SHALL apply unchanged — `BaseUniverseStrategy` source files are subject to the same banned-import and banned-call rules.
4. WHEN `validate_strategy()` encounters a `BaseUniverseStrategy` subclass, THE function SHALL verify that `rebalance_frequency` is one of `"daily"`, `"weekly"`, or `"monthly"`, and that `universe_symbols` is a `list` containing between 1 and 500 elements inclusive where every element is a `str` with `len(element) >= 1`.
5. THE `load_strategy_class()` function SHALL discover subclasses of both `BaseStrategy` and `BaseUniverseStrategy` in the loaded module namespace, returning the first qualifying subclass found in module definition order. IF a module contains no subclass of either base class, THEN `load_strategy_class()` SHALL raise `TypeError`.
6. WHEN `validate_strategy()` encounters a `BaseUniverseStrategy` subclass, THE method signature check SHALL verify `generate_portfolio(universe_data: dict[str, pd.DataFrame])` and `on_fill(fill_event: dict[str, object]) -> None` instead of verifying `generate_signals(data: pd.DataFrame)` and `on_fill(fill_event: dict[str, object]) -> None`.
7. THE `FORBIDDEN_IMPORT_PREFIXES` tuple in `validation_gate.py` SHALL be updated from `("src.live", "src.backtest")` to `("src.gateway", "src.execution", "src.backtest")` to reflect the Track C C-01 package split. This is a pre-existing gap — `src/gateway/` exists since Feature 4.1 but the AST scan still uses the old `src.live` prefix. Universe strategy source files and all future strategy files SHALL be blocked from importing from any of the three packages (architecture.md §4).

### Requirement 9: TurnoverEvaluator — Evaluation Pipeline Extension

**User Story:** As an operator, I want universe strategies automatically evaluated for excessive turnover, so that high-churn strategies are flagged before promotion.

**Requirement Trace:** RP-03, contracts.md §8

#### Acceptance Criteria

1. THE TurnoverEvaluator SHALL be a concrete subclass of `AbstractStrategyEvaluator` residing in `src/backtest/evaluation.py` (contracts.md §8).
2. THE TurnoverEvaluator SHALL implement `metric_name` returning `"turnover"` and `evaluate()` returning True (discard) when the OOS `annualized_turnover` is a finite value strictly greater than the configured threshold (default: 12.0, meaning 1200% annual portfolio value traded), and returning False (pass) when the value is finite and less than or equal to the threshold.
3. THE TurnoverEvaluator SHALL accept a `threshold` parameter in its constructor, following the same pattern as `SharpeRatioEvaluator` and `MaxDrawdownEvaluator`.
4. IF OOS metrics do not contain `"annualized_turnover"`, or the value is None, NaN, or Inf, THEN THE TurnoverEvaluator SHALL return False (pass) — the evaluator is a no-op for non-universe strategies and for strategies with non-computable turnover.
5. THE TurnoverEvaluator SHALL be registered in `EVALUATOR_REGISTRY` under the key `"turnover"`.
6. THE `backtest.evaluation_metrics` config list SHALL accept `"turnover"` as a valid evaluator name. A new threshold key `"max_annualized_turnover"` (default: 12.0) SHALL be added to `backtest.evaluator_thresholds`. WHEN `"turnover"` is present in `evaluation_metrics`, THE EvaluationPipeline SHALL instantiate TurnoverEvaluator with the threshold sourced from `evaluator_thresholds["max_annualized_turnover"]`.

### Requirement 10: Computation Timeout for Research Path

**User Story:** As an operator, I want a configurable timeout for `generate_portfolio()` during backtesting, so that a hung strategy does not block the research pipeline indefinitely.

**Requirement Trace:** US-07, contracts.md §11

#### Acceptance Criteria

1. THE system SHALL introduce a new config key `backtest.universe_computation_timeout_sec` of type `Optional[int]` with default value 120 (seconds) and a minimum value of 1 when non-None, validated at startup by `BacktestConfig`.
2. WHERE `backtest.universe_computation_timeout_sec` is set to null/None in config, THE UniverseBacktestAdapter SHALL run `generate_portfolio()` without any timeout constraint.
3. WHEN `generate_portfolio()` exceeds the configured timeout during a backtest rebalance, THE UniverseBacktestAdapter SHALL log `[SYSTEM.DATA] WARNING` including the strategy name, the rebalance date, and the elapsed time in seconds, and continue using the result normally — the rebalance executes with the returned PortfolioTarget as if no timeout occurred. THE timeout is purely advisory (measure-and-warn): every `generate_portfolio()` call runs to completion and its result is always used. Timeout-exceeded rebalances SHALL NOT be counted toward the 50% exception abort guard (Requirement 4 AC-10).
4. THE timeout SHALL be purely a hang-detection guard and SHALL NOT be used for performance benchmarking or escalation logic (this is research-path only, not the live-path computation budget).
5. WHEN a backtest simulation completes, THE UniverseBacktestAdapter result SHALL include a `timeout_exceeded_rebalances` count (int) indicating the total number of rebalance dates skipped due to timeout, and IF the count is greater than zero, THEN THE system SHALL log `[SYSTEM.DATA] WARNING` with the strategy name and the total skipped count.

### Requirement 11: CLI Integration

**User Story:** As an operator, I want a CLI command to backtest universe strategies, so that I can evaluate factor strategies from the command line with the same workflow as single-symbol strategies.

**Requirement Trace:** US-10, BT-02

#### Acceptance Criteria

1. THE system SHALL add a `universe-backtest` subcommand to `research.py` (via `src/cli/`).
2. WHEN `research.py universe-backtest` is invoked, THE CLI SHALL accept: `--strategy <module_path>` (path to the strategy `.py` file), `--universe <name_or_path>` (universe definition file name or path), `--bar-size <size>` (default: `"1 day"`, validated against `VALID_BAR_SIZES`), `--start <date>` (YYYYMMDD format, optional), `--end <date>` (YYYYMMDD format, optional), `--sec-type <type>` (default: `"STK"`), `--initial-capital <float>` (default: 100000.0, must be greater than 0.0), `--rebalance-cost <float>` (default: 0.0 — per-rebalance fixed cost, must be >= 0.0), and `--register` (flag — persist results to Strategy Registry).
3. WHEN `--register` is specified, THE CLI SHALL persist the backtest results to the Strategy Registry with `strategy_type = 'universe'` and run the evaluation pipeline (including TurnoverEvaluator if configured).
4. WHEN the CLI completes successfully, THE system SHALL print a performance summary table using `metrics.format_stats()` and display a turnover summary section containing: mean per-rebalance turnover, annualized turnover, total number of trades, and total rebalance cost in USD.
5. IF the `--universe` argument names a file that does not exist as a direct path, THEN THE CLI SHALL search for it in `research/universes/` with `.yaml` and `.json` extensions appended. IF the file is not found after searching the direct path and the fallback directory, THEN THE CLI SHALL exit with code 1 and log an error message listing all paths that were searched.
6. IF the `--strategy` file does not contain a `BaseUniverseStrategy` subclass, THEN THE CLI SHALL exit with code 1 and log an error indicating that the command requires a `BaseUniverseStrategy` subclass, not a `BaseStrategy`.
7. WHEN `--start` or `--end` is omitted, THE CLI SHALL default the omitted boundary to the earliest or latest available data date (respectively) across the universe symbols in the ParquetStore. IF both are provided and `--start` is not strictly before `--end`, THEN THE CLI SHALL exit with code 1 and log a date range validation error.

### Requirement 12: Backtest Result Model

**User Story:** As the system, I want a structured result model from the universe backtest adapter, so that CLI, pipeline, and evaluation consumers have a uniform interface.

**Requirement Trace:** US-10, BT-03, RP-02

#### Acceptance Criteria

1. THE `UniverseBacktestResult` model SHALL be a frozen Pydantic `BaseModel` containing: `strategy_name` (str, matching pattern `^[a-z][a-z0-9_]*$`, 1–64 characters), `universe_name` (str, 1–64 characters), `rebalance_frequency` (str, constrained to `"daily"` | `"weekly"` | `"monthly"`), `sec_type` (str), `bar_size` (str), `start_date` (str — ISO 8601), `end_date` (str — ISO 8601), `initial_capital` (float, > 0), `is_metrics` (dict[str, float | None]), `oos_metrics` (dict[str, float | None]), `turnover_metrics` (dict[str, float] — keys: `mean_turnover`, `annualized_turnover`, `total_trades`, `total_cost_usd`), `equity_curve_is` (list[float], minimum 1 element), `equity_curve_oos` (list[float], minimum 1 element), `rebalance_dates` (list[str] — each entry in ISO 8601 date format), `per_rebalance_turnover` (list[float], each value >= 0.0), `holdings_per_rebalance` (list[int], each value >= 0), `symbols_traded` (int >= 0), `source_hash` (str, non-empty), and `timeout_exceeded_rebalances` (int >= 0, default 0).
2. THE result model SHALL reside in `src/backtest/universe_adapter.py` alongside the adapter class.
3. THE `is_metrics` and `oos_metrics` dicts SHALL each contain at minimum the keys `"sharpe"`, `"max_drawdown"`, `"total_return"`, and `"num_trades"`, so that the evaluation pipeline can compute IS/OOS quality gates without re-running the simulation.
4. IF `rebalance_dates`, `per_rebalance_turnover`, or `holdings_per_rebalance` have different lengths at construction time, THEN THE `UniverseBacktestResult` model SHALL raise a validation error.

---

## Non-Functional Requirements

### NFR-1: Performance

1. THE UniverseBacktestAdapter SHALL complete a 3-year daily-rebalance backtest with 100 symbols within 120 seconds on a standard development machine (single-core, no GPU).
2. THE adapter SHALL use vectorized NumPy operations for weight-delta computation and cost application — no per-symbol Python loops for the core computation path.

### NFR-2: Test Coverage

1. All modules created by this feature (`base_universe.py`, `models.py` additions, `universe_adapter.py`, validation gate extensions, evaluation extensions) SHALL achieve 80% line coverage minimum via `pytest-cov` (tech_constraints.md §5 standard path).
2. Property-based tests (Hypothesis) SHALL be written for: PortfolioTarget round-trip (model_validate → model_dump → model_validate), weight constraint invariants (non-negative, sum ≤ 1.0, finite), turnover computation correctness (turnover of identical portfolios = 0), and determinism verification (same input → same output across iterations).

### NFR-3: Cross-Platform

1. All file paths SHALL use `pathlib.Path` (tech_constraints.md §7).
2. No OS-specific code SHALL be introduced.
3. Universe definition files SHALL use UTF-8 encoding.

### NFR-4: Security

1. Universe definition file parsing SHALL use `yaml.safe_load()` only — never `yaml.load()`.
2. Strategy source files SHALL pass the existing AST security scan before instantiation.
3. THE AST security scan's `BANNED_CALLS` frozenset does not currently include `compile()` (only `eval`, `exec`, `__import__`, `open`). Since `exec()` is already banned, `compile()` alone cannot execute arbitrary code. This gap is pre-existing and does not affect Feature 8.1. It is deferred as a T3 backlog item for the next Track A compliance audit to assess whether `compile` in exec mode should be added to `BANNED_CALLS`.
4. THE `PortfolioTarget.metadata` field has no size constraint by design (operator-authored strategies are trusted). THE design document SHALL include a note that the adapter SHOULD log `[SYSTEM.DATA] WARNING` if `len(json.dumps(metadata)) > 1_048_576` (1 MB) to provide observability for accidentally bloated metadata without hard-rejecting valid portfolios.

---

## Edge Cases & Failure Modes

### EC-1: Empty Universe After Data Filtering

WHEN all symbols in `universe_symbols` have no ParquetStore data for the requested date range, THE UniverseBacktestAdapter SHALL abort the simulation, return an error result with zero metrics, and log `[SYSTEM.DATA] ERROR` listing all missing symbols.

### EC-2: generate_portfolio() Returns Empty Positions

WHEN `generate_portfolio()` returns a `PortfolioTarget` with an empty `positions` dict (all-cash), THE adapter SHALL treat this as a valid "go to cash" signal — sell all current holdings and hold 100% cash until the next rebalance.

### EC-3: Position Weights Exceed 1.0

WHEN `PortfolioTarget.model_validate()` receives positions whose weights sum exceeds 1.0, THE validation SHALL reject it with a `ValidationError` describing the sum violation. The adapter SHALL log the violation and skip that rebalance, keeping the previous portfolio.

### EC-4: Symbol in PortfolioTarget Not in Universe

WHEN `generate_portfolio()` returns a position for a symbol not in `universe_symbols`, THE adapter SHALL log `[SYSTEM.DATA] WARNING` with the offending symbol and exclude it from the rebalance execution.

### EC-5: Insufficient Data for Warmup

WHEN the available data for a symbol has fewer bars than `min_warmup_bars`, THE adapter SHALL exclude that symbol from the `universe_data` dict for rebalance dates before sufficient warmup is available.

### EC-6: Weekend/Holiday Rebalance Dates

WHEN a weekly or monthly rebalance date falls on a non-trading day, THE adapter SHALL use the next available trading day as the effective rebalance date. NOTE: This situation arises only when the calendar-based anchor (Monday for weekly, first-of-month for monthly) is a non-trading day. The rebalance date computation (Requirement 4 AC-2c) operates on the intersection of loaded symbols' trading-day indices, so rebalance dates always land on actual trading days. The 50% failure guard (Requirement 4 AC-10) explicitly excludes non-attempted rebalance dates — it only counts dates where `generate_portfolio()` was invoked and failed.

### EC-7: Single Symbol Universe

WHEN `universe_symbols` contains exactly one symbol, THE adapter SHALL proceed normally — a single-symbol universe is a valid degenerate case.

### EC-8: generate_portfolio() Raises Exception

IF `generate_portfolio()` raises an exception during a rebalance, THEN THE adapter SHALL catch the exception, log `[SYSTEM.DATA] ERROR` with the strategy name, rebalance date, and exception details, skip that rebalance (keep previous portfolio), and continue to the next rebalance date. The adapter SHALL NOT abort the entire simulation for a single rebalance failure.

### EC-9: Zero-Volume Days

WHEN a symbol has zero volume on a rebalance execution date (synthetic/placeholder bar), THE adapter SHALL use the forward-filled close price as the execution price and log `[SYSTEM.DATA] WARNING`.

### EC-10: Universe Definition File Not Found

IF the universe definition file path does not exist and cannot be resolved in the configured universe directory, THEN THE system SHALL raise `FileNotFoundError` with a message indicating the searched paths.

### EC-11: Computation Timeout

WHEN `generate_portfolio()` exceeds `backtest.universe_computation_timeout_sec` during a rebalance, THE adapter SHALL log `[SYSTEM.DATA] WARNING` per Requirement 10 AC-3 and use the result normally — the rebalance proceeds as if no timeout occurred. The `timeout_exceeded_rebalances` counter is incremented for observability.

### EC-12: Strategy Type Mismatch on Evaluation

WHEN the evaluation pipeline encounters a strategy with `strategy_type = 'universe'` and metrics containing `annualized_turnover`, THE TurnoverEvaluator SHALL evaluate it. WHEN the strategy has `strategy_type = 'single_symbol'`, THE TurnoverEvaluator SHALL return False (pass) and take no action.

### EC-13: Degenerate Backtest — Majority of Rebalances Failed

WHEN more than 50% of executable rebalance dates are skipped due to exceptions (from `generate_portfolio()` raising or `PortfolioTarget` validation failing), THE adapter SHALL abort the simulation per Requirement 4 AC-10, return an error result, and log `[SYSTEM.DATA] ERROR` with the failure count, total count, and a summary of the most common exception types encountered. Timeout-exceeded rebalances are NOT counted toward this guard — they used the result successfully and are tracked separately via `timeout_exceeded_rebalances`.


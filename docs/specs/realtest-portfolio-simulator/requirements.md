# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `spec_generation_framework.md` | PRIMARY | §7 canonical pipeline data flow, §9 build order (9.7 deps: 3.1, 9.6, 2.2), §9B mandatory RealTest investigation + locked architectural decisions (additive engine, config-driven, single Parquet source) |
| `tech_constraints.md` | PRIMARY | §1 numeric precision (float64 for signal/indicator layer), §3 import security (banned APIs), §5 test coverage (80% standard path), §8 Ruff & import-linter, §9 consolidated prohibitions |
| `contracts.md` | PRIMARY | §1 OOP (composition over inheritance, DI, no mutable global state), §3 DataFrame-to-Array boundary (indicators receive `np.ndarray`), §9 friction fidelity (mandatory transaction costs + slippage on every trade) |
| `data_pipeline.md` | PRIMARY | §5 canonical DataFrame schema (OHLCV + optional synthetic, UTC DatetimeIndex), §9 multi-timeframe aggregation (OHLCV fold rules), §12 lookahead prevention (signals at bar close t applied at bar t+1 open) |
| `architecture.md` | PRIMARY | §3 `src/backtest/` module table (`portfolio_simulator.py` listed), §4 cross-contamination prevention (no imports from `src/gateway/`, `src/execution/`), §5 backtest native host execution |
| `position_sizing_evaluation.md` | SECONDARY | §2 sizing rule definitions (Fixed Fractional, ATR-Scaled, Vol Targeting, Kelly), §7 anti-overengineering (four rules hardcoded, no plugin discovery) |
| `product_requirements.md` | SECONDARY | BT-01 (BaseStrategy interface), BT-05 (configurable slippage/costs), §2 config schema (`backtest.transaction_costs`, `backtest.default_slippage_bps`) |
| `execution_live.md` | NOT APPLICABLE | Feature 9.7 is research-only; no live orders, no risk gates, no kill switch |

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution |
|---|---|---|---|
| #5 | `synthetic` flag — storage and access | RELEVANT | The simulator loads data from `ParquetStore.read()` which may return DataFrames with an optional `synthetic` column. The simulator extracts OHLCV columns by name and ignores `synthetic`. |
| #16 | Position sizing — registry convergence | RELEVANT | The simulator uses the existing `SizingRuleConfig` discriminated union from `src/backtest/sizing_rules.py` for its quantity/sizing section. No new sizing rule types are introduced. |
| #18 | Position sizing — stop-loss distance | RELEVANT | For sizing rules that need a stop-loss distance (Fixed Fractional, ATR-Scaled), the simulator computes ATR internally at each bar per pre-decided Option C (spec_phase_issues #18). The ATR period is configurable in `SimulationConfig`. |
| #19 | Visualization engine | TANGENTIAL | The simulator's trade output feeds into `reporting.py` (Feature 3.5) which uses vectorbt/plotly for charts. The simulator does not generate its own charts. |
| #20 | Universe/Factor strategy | TANGENTIAL | Both handle multi-symbol portfolios but are architecturally separate. The Portfolio Simulator is config-driven research; universe strategies are `BaseUniverseStrategy` subclasses for live execution. |
| All others | — | NOT APPLICABLE | — |

## Audit & Backlog Cross-Reference

- **`audit_notes.md` (2026-09-02)**: `BAR_SIZE_MINUTES` consolidated into `src/core/const.py`. The simulator uses `BAR_SIZE_MINUTES` from `src/core/const.py` for annualization and bar-period calculations, consistent with all other backtest modules.
- **`review_backlog.md`**:
  - **T2 (open): mypy strict mode** — 371 errors project-wide. The new `portfolio_simulator.py` module will be fully type-annotated with no `Any` usage. This does not resolve the project-wide backlog item but ensures the new module does not add to the debt.
  - **T3 (open): Portable strategy configs (deferred)** — The `SimulationConfig` Pydantic model is serializable to JSON/YAML by design, which supports future export/import. No additional work needed in this feature.
  - No other open T2/T3 items directly impact Feature 9.7.

## Introduction

Feature 9.7 introduces a RealTest-style portfolio-level simulation engine as a new, additive module (`src/backtest/portfolio_simulator.py`). It does NOT replace vectorbt or Zipline — it coexists alongside them, offering a distinct simulation approach: single-pass, bar-by-bar processing with cross-symbol ranking, integrated position sizing, configurable fill models, and portfolio-level capital constraints. Strategies are defined as configuration objects (`SimulationConfig`), not Python classes, enabling dashboard-based strategy configuration without coding.

The engine reads OHLCV data directly from `ParquetStore` and produces trade-by-trade output compatible with downstream analysis tools (Monte Carlo 9.3, MAE/MFE 9.5, reporting 3.5).

## Glossary

- **Simulator**: The `PortfolioSimulator` class in `src/backtest/portfolio_simulator.py`.
- **SimulationConfig**: A Pydantic model describing a complete strategy configuration (entry rules, exit rules, sizing, ranking, fill model) without requiring a Python class.
- **Setup**: A candidate entry condition evaluated at each bar for each symbol — mirrors RealTest's "EntrySetup" concept.
- **Fill_Model**: The timing model for order execution: `NEXT_OPEN` (fill at next bar's open), `SAME_CLOSE` (fill at current bar's close), or `LIMIT` (fill only if bar range includes limit price).
- **Exit_Bracket**: The set of exit conditions for an open position: an optional conditional exit rule, a profit-target limit, and a stop-loss. First to trigger wins (OCA semantics).
- **Ranking_Engine**: The `src/core/ranking.py` pure scoring functions (`compute_composite_score`, `momentum_score`, `strength_score`, `vol_adj_return_score`) imported to prioritise entry candidates when capital is constrained.
- **Sizing_Rule**: One of the four position sizing models from `src/backtest/sizing_rules.py` (`FixedFractionalRule`, `ATRScaledRule`, `VolatilityTargetingRule`, `FractionalKellyRule`).
- **SimulationTradeRecord**: A rich structured array dtype capturing per-trade details including ranking score, sizing rule used, capital at entry, and fill model.
- **TRADE_RECORD_DTYPE**: The existing structured array dtype from `src/backtest/_numpy_fallback.py` used by Monte Carlo and MAE/MFE downstream consumers.
- **ParquetStore**: The `src/data/historical/parquet_store.py` class for reading OHLCV Parquet files.
- **MetricsCalculator**: The `src/backtest/metrics.py` class for computing Sharpe, Sortino, Calmar, drawdown, and other performance metrics.
- **Capital_Pool**: The shared equity available for new entries, tracked bar-by-bar. Reduced by open position exposure, increased by closed-trade proceeds.

## Requirements

### Requirement 1: Simulation Engine Core Loop

**User Story:** As a researcher, I want a bar-by-bar portfolio simulator that processes all symbols and strategies at each time step, so that I can model cross-symbol ranking and portfolio-level capital constraints realistically.

#### Acceptance Criteria

1. THE Simulator SHALL iterate through bars in chronological order, processing all symbols and all strategies at each bar before advancing to the next bar.
2. WHEN processing a bar, THE Simulator SHALL evaluate exit conditions for all open positions before evaluating entry conditions, ensuring capital freed by exits is available for new entries at the same bar.
3. THE Simulator SHALL support multiple `SimulationConfig` objects in a single run, where all strategies share a common capital pool.
4. THE Simulator SHALL track portfolio equity at every bar as cash plus the mark-to-market value of all open positions (each valued as position quantity multiplied by the bar's close price), and produce a bar-by-bar equity curve as a `numpy.float64` array with one entry per bar in the common DatetimeIndex.
5. IF no OHLCV data is available for a symbol in `ParquetStore`, THEN THE Simulator SHALL log a WARNING with domain tag `[SYSTEM.DATA]` and exclude that symbol from the simulation without aborting. IF all requested symbols are excluded, THEN THE Simulator SHALL raise `SimulationError`.
6. THE Simulator SHALL read OHLCV data from `ParquetStore.read(symbol, sec_type, bar_size)` and extract the five mandatory columns (`open`, `high`, `low`, `close`, `volume`) by name, ignoring any additional columns (e.g. `synthetic`).
7. THE Simulator SHALL align all symbol DataFrames to a common DatetimeIndex (the union of all available timestamps), forward-filling missing bars with the previous bar's close for all four OHLC columns and zero for volume. For bars preceding a symbol's first available data point (where no prior close exists), THE Simulator SHALL exclude that symbol from signal and exit evaluation at those bars.
8. THE Simulator SHALL produce byte-identical output when invoked twice with the same `SimulationConfig` list, the same OHLCV data from `ParquetStore`, the same initial capital, and the same symbol set.

### Requirement 2: Config-Driven Strategy Definition

**User Story:** As a researcher, I want to define strategy rules as a configuration object rather than writing a Python class, so that I can explore ideas quickly from the CLI or dashboard.

#### Acceptance Criteria

1. THE Simulator SHALL accept strategies defined as `SimulationConfig` Pydantic models with sections: `name` (a non-empty string matching `[a-z][a-z0-9_]*`, maximum 64 characters), `entry_setup` (one or more indicator-based entry conditions with signal rules), `entry_rank` (optional ranking expression specifying scoring function and parameters), `quantity` (a position sizing rule selecting one of: `fixed_fractional`, `atr_scaled`, `vol_targeting`, or `kelly`), `exit_rule` (optional indicator-based exit conditions), `exit_limit` (optional profit-target expressed as percentage, fixed-point offset, or ATR multiple), `exit_stop` (optional stop-loss expressed as percentage, fixed-point offset, or ATR multiple), `fill_model` (default `NEXT_OPEN`), and `direction`.
2. THE `SimulationConfig` SHALL validate all fields at instantiation via Pydantic `strict=True` mode, raising `ValidationError` for invalid configurations.
3. THE `SimulationConfig` `entry_setup` and `exit_rule` sections SHALL each define one or more indicator conditions, where each condition specifies: the indicator function name (one of: `sma`, `ema`, `rsi`, `macd`, `atr`, `adx`, `bollinger_bands`, `stochastic`, `obv`, `vwap`) mapping to functions in `src/indicators/core.py`, an input column mapping declaring which OHLCV columns feed each array parameter, numeric parameters matching that indicator function's signature, an output selector for multi-output indicators (e.g. `macd_line`/`signal_line`/`histogram` from `macd`, `upper`/`middle`/`lower` from `bollinger_bands`, `percent_k`/`percent_d` from `stochastic`), and a signal rule (`cross_above`, `cross_below`, `threshold_above`, `threshold_below`). WHEN multiple conditions are defined within a single `entry_setup` or `exit_rule`, all conditions SHALL be evaluated with AND semantics.
4. THE `SimulationConfig` `direction` field SHALL accept `"long"`, `"short"`, or `"both"` to control whether the strategy generates long entries, short entries, or both.
5. THE `SimulationConfig` SHALL be serializable to JSON and deserializable from JSON via Pydantic's `model_dump_json()` / `model_validate_json()` round-trip.
6. FOR ALL valid `SimulationConfig` objects, serializing to JSON via `model_dump_json()` and deserializing back via `model_validate_json()` SHALL produce an object that compares equal to the original via the Python `==` operator.
7. IF `entry_setup` or `exit_rule` references an indicator function name not present in the recognized set, THEN THE `SimulationConfig` SHALL raise `ValidationError` identifying the unrecognized name.
8. IF an indicator condition references a multi-output indicator (`macd`, `bollinger_bands`, `stochastic`) without specifying an output selector, THEN THE `SimulationConfig` SHALL raise `ValidationError` indicating that an output selector is required for that indicator.

### Requirement 3: Entry Setup Evaluation

**User Story:** As a researcher, I want entry setups evaluated at each bar using indicator-based rules, so that I can model systematic entry conditions declaratively.

#### Acceptance Criteria

1. WHEN a bar closes, THE Simulator SHALL compute all indicators referenced in `entry_setup` using the existing functions from `src/indicators/core.py`, passing `numpy.float64` arrays via `DataFrameAdapter.extract()`.
2. THE Simulator SHALL evaluate entry signal rules against the computed indicator values using the following semantics: `cross_above` fires at bar t when `indicator_a[t-1] <= indicator_b[t-1]` AND `indicator_a[t] > indicator_b[t]`; `cross_below` fires at bar t when `indicator_a[t-1] >= indicator_b[t-1]` AND `indicator_a[t] < indicator_b[t]`; `threshold_above` fires at bar t when `indicator[t] > threshold`; `threshold_below` fires at bar t when `indicator[t] < threshold`.
3. THE Simulator SHALL enforce a per-symbol warmup period before generating any entry signal. The warmup ends at the first bar index at which every indicator output referenced by the `entry_setup` rules produces a non-NaN value, plus 1 additional bar for rules that use prior-bar comparison (`cross_above`, `cross_below`).
4. WHILE a position is already open for a given (strategy, symbol) pair, THE Simulator SHALL suppress new entry signals for that pair until the existing position is closed.
5. IF an indicator computation raises an exception for a specific symbol, THEN THE Simulator SHALL log a WARNING with domain tag `[SYSTEM.DATA]` and skip that symbol for that bar without aborting the simulation.
6. IF any indicator output referenced by an entry signal rule is NaN or Inf at the current bar (or at the previous bar for crossing rules), THEN THE Simulator SHALL skip signal evaluation for that (strategy, symbol) pair at that bar and log at DEBUG level.
7. THE Simulator SHALL precompute all indicator arrays once per symbol at simulation start (full-series vectorized computation via `src/indicators/core.py`). Precomputation SHALL include ALL indicators referenced across `entry_setup`, `exit_rule`, `exit_stop`, and `exit_limit` sections of ALL active `SimulationConfig` objects. The simulation loop SHALL index into precomputed arrays at each bar. Per-bar incremental recomputation of indicators is prohibited as it would produce O(N²) overhead violating NFR-1 performance budgets.

### Requirement 4: Cross-Symbol Ranking

**User Story:** As a researcher, I want entry candidates ranked by a configurable scoring formula when more signals fire than capital allows, so that I can model capital-constrained signal prioritisation.

#### Acceptance Criteria

1. WHEN one or more entry signals fire at the same bar across one or more strategies, THE Simulator SHALL score each candidate by calling the scoring function and parameters from that candidate's strategy `entry_rank` section, then assemble all scored candidates into a single list sorted by descending score.
2. THE Simulator SHALL call the scoring functions from `src/core/ranking.py` (`compute_composite_score`, `momentum_score`, `strength_score`, `vol_adj_return_score`) with OHLCV arrays spanning from bar index 0 through the current bar (inclusive) for each candidate symbol, supplying only the arrays each function's signature requires.
3. THE Simulator SHALL iterate ranked candidates in descending score order and deduct each filled candidate's position notional from the capital pool. IF a candidate's position notional exceeds remaining capital, THE Simulator SHALL skip that candidate and continue evaluating subsequent lower-ranked candidates.
4. IF two candidates have identical scores, THEN THE Simulator SHALL break ties by symbol name in lexicographic ascending order for deterministic output.
5. WHERE `entry_rank` is not specified in a `SimulationConfig`, THE Simulator SHALL use a default ranking of `momentum_score` with the default lookback period from `RANKING_DEFAULT_LOOKBACK` (14).
6. IF a scoring function returns 0.0 for a candidate due to insufficient history, zero denominator, or NaN (per `ranking.py`'s edge-case contract), THEN THE Simulator SHALL retain that candidate in the ranked list with a score of 0.0 rather than excluding it.

### Requirement 5: Position Sizing

**User Story:** As a researcher, I want position sizing computed at entry time using one of the four supported sizing rules, so that I can evaluate how different sizing approaches affect portfolio performance.

#### Acceptance Criteria

1. THE Simulator SHALL compute position size at the bar where the entry signal fires, using the sizing rule specified in the `SimulationConfig.quantity` section.
2. FOR sizing rules that require a stop-loss distance (`FixedFractionalRule`, `ATRScaledRule`), THE Simulator SHALL compute ATR at the signal bar using `src/indicators/core.atr()` and derive the stop-loss distance as `ATR_value × atr_multiplier`. IF `atr()` returns NaN at the signal bar, THE Simulator SHALL skip that entry and log a DEBUG message.
3. THE Simulator SHALL cap position size such that the notional value does not exceed `max_position_pct` of current portfolio equity.
4. IF the computed position size is zero, negative, NaN, or infinite, THEN THE Simulator SHALL skip that entry and log a DEBUG message with the specific reason.
5. THE Simulator SHALL record the sizing rule type name, the computed quantity, and the available capital pool balance at entry time in the `SimulationTradeRecord`.
6. WHERE `quantity` is not specified in a `SimulationConfig`, THE Simulator SHALL default to all-in sizing (invest all available capital, capped at `max_position_pct`, default 100%).
7. IF `FractionalKellyRule` is the active sizing rule and the strategy has completed fewer than `lookback_trades` closed trades in the current simulation, THE Simulator SHALL fall back to a fixed fractional size of 1% of equity per trade until the minimum trade history is available. Log at INFO level when falling back.
8. FOR `VolatilityTargetingRule`, THE Simulator SHALL compute realised volatility as the annualised standard deviation of bar-over-bar log returns over the rule's `lookback_days` most recent bars. IF fewer bars are available, THE Simulator SHALL skip that entry and log a DEBUG message.

### Requirement 6: Portfolio-Level Capital Constraints

**User Story:** As a researcher, I want the simulator to enforce portfolio-level capital limits during the simulation, so that the results reflect realistic capital competition between strategies and symbols.

#### Acceptance Criteria

1. THE Simulator SHALL maintain a shared capital pool initialised to `initial_capital` (configurable, validated `gt=0.0`, default 100,000.0).
2. WHEN an entry is filled, THE Simulator SHALL deduct the position notional (quantity × fill price) plus estimated transaction costs from the capital pool.
3. WHEN a position is closed, THE Simulator SHALL return the original entry notional plus the realised trade PnL minus exit transaction costs to the capital pool.
4. THE Simulator SHALL enforce a configurable `max_positions` limit (validated `ge=1`, default: 20) across all strategies. WHEN the total number of open positions equals `max_positions`, THE Simulator SHALL skip all pending entries for that bar.
5. THE Simulator SHALL enforce a configurable `max_positions_per_strategy` limit (default: None). WHEN specified (validated `ge=1`), each strategy's open position count is capped independently.
6. THE Simulator SHALL enforce a configurable `max_position_pct` (validated `gt=0.0, le=100.0`, default: 100.0) that caps the notional value of any single position as a percentage of current portfolio equity.
7. IF insufficient capital exists for a fully-sized entry, THEN THE Simulator SHALL skip that entry entirely without reducing the computed quantity, and log a DEBUG message noting the shortfall amount.

### Requirement 7: Fill Model

**User Story:** As a researcher, I want to choose between different fill timing models (next-open, same-close, limit), so that I can evaluate how execution timing assumptions affect strategy performance.

#### Acceptance Criteria

1. THE Simulator SHALL support three fill models configured per strategy via `SimulationConfig.fill_model`: `NEXT_OPEN` (fills at next bar's open, default), `SAME_CLOSE` (fills at current bar's close), `LIMIT` (fills only if next bar's `[low, high]` range includes the limit price). IF `fill_model` is `LIMIT` and `entry_setup.limit_price` is not defined, THE Simulator SHALL raise `ValidationError`.
2. WHEN `fill_model` is `NEXT_OPEN`, THE Simulator SHALL fill entries at bar `t+1` open after a signal fires at bar `t` close. IF the signal fires at the final bar, THE Simulator SHALL discard the pending entry.
3. WHEN `fill_model` is `LIMIT`, THE Simulator SHALL check at bar `t+1` whether the limit price falls within `[low, high]` inclusive. IF not within range, the order is cancelled before bar `t+2`. WHILE a limit order is pending, THE Simulator SHALL reserve the tentative notional from the capital pool, returning it upon cancellation.
4. THE `fill_model` setting SHALL govern entry fill timing only. Exit orders SHALL follow the exit-specific logic in Requirement 8 and be evaluated within the current bar regardless of configured `fill_model`.
5. THE Simulator SHALL apply slippage (per Requirement 9) after the raw fill price is determined by the fill model. THE Simulator SHALL document the `fill_model` field as the extension point for Feature 9.9.

### Requirement 8: Exit Handling (OCA Bracket)

**User Story:** As a researcher, I want each position to have up to three exit conditions (conditional rule, profit target, stop loss) where the first to trigger wins, so that I can model realistic bracket-style exits.

#### Acceptance Criteria

1. THE Simulator SHALL evaluate three exit conditions per open position at each bar, in priority order: `exit_stop`, `exit_limit`, `exit_rule`. The first condition that triggers wins; subsequent conditions are not evaluated.
2. WHEN `exit_stop` is defined and the bar's low ≤ stop price (for longs) or bar's high ≥ stop price (for shorts), THE Simulator SHALL close the position at the stop price.
3. WHEN `exit_limit` is defined and the bar's high ≥ target price (for longs) or bar's low ≤ target price (for shorts), THE Simulator SHALL close the position at the target price.
4. WHEN `exit_rule` is defined as an indicator-based conditional using the same format as `entry_setup`, THE Simulator SHALL close the position at the bar's close price.
5. IF multiple exit conditions trigger on the same bar, THE Simulator SHALL apply the fixed priority order (stop over target over rule) regardless of which would produce a more favorable fill.
6. THE Simulator SHALL compute stop and target prices at entry time using ATR with configurable multipliers (stop default 2.0, target default 3.0). For longs: stop = entry − ATR × multiplier, target = entry + ATR × multiplier. For shorts: reversed. These prices are fixed at entry and do not trail. Absolute prices take precedence over ATR-derived values when specified.
7. WHERE no exit conditions are specified, THE Simulator SHALL hold positions until end-of-data and close at the final bar's close.
8. IF a bar opens beyond the stop or target price (gap-through), THE Simulator SHALL fill at the stop or target price (not at the gap open).

### Requirement 9: Transaction Costs and Slippage

**User Story:** As a researcher, I want mandatory transaction costs and slippage applied to every simulated trade, so that I can see realistic performance after friction.

#### Acceptance Criteria

1. THE Simulator SHALL apply slippage to every fill: BUY at `price × (1 + slippage_bps / 10000)`, SELL at `price × (1 - slippage_bps / 10000)`. This applies to both entries and exits with adverse direction.
2. THE Simulator SHALL apply commission separately to entry and exit fills (two charges per round-trip), using the cost model from `config.yaml → backtest.transaction_costs` keyed by `sec_type`, respecting minimum floor and maximum_pct cap.
3. THE Simulator SHALL default to `config.yaml → backtest.default_slippage_bps` (default: 2, minimum: 0) when not overridden. A value of 0 disables slippage.
4. THE Simulator SHALL deduct entry transaction costs from the capital pool at entry fill time. Exit transaction costs SHALL be deducted from proceeds before returning capital to the pool.
5. THE Simulator SHALL record per-trade transaction costs in the `SimulationTradeRecord`: `commission` as the sum of entry and exit commissions, and `slippage_cost` as the total adverse price adjustment in dollar terms.

### Requirement 10: Trade-by-Trade Output

**User Story:** As a researcher, I want rich trade-by-trade output from the simulator, so that I can feed it into Monte Carlo, MAE/MFE, and reporting pipelines.

#### Acceptance Criteria

1. THE Simulator SHALL produce a `SimulationTradeRecord` structured NumPy array containing per-trade fields: `strategy_name`, `symbol`, `side`, `entry_bar`, `exit_bar`, `entry_price`, `exit_price`, `quantity`, `pnl`, `return_pct`, `duration_bars`, `ranking_score`, `sizing_rule`, `capital_at_entry`, `fill_model`, `exit_type`, `commission`, `slippage_cost`.
2. THE Simulator SHALL provide a `to_trade_records()` method converting `SimulationTradeRecord` to `TRADE_RECORD_DTYPE` from `src/backtest/_numpy_fallback.py`, retaining the seven fields required by downstream consumers.
3. THE Simulator SHALL produce per-trade PnL as: for LONG `(exit_price - entry_price) × quantity - total_commissions - total_slippage_cost`, for SHORT `(entry_price - exit_price) × quantity - total_commissions - total_slippage_cost`.
4. THE Simulator SHALL produce a 1-D trade PnL array (`numpy.float64`) compatible with `MonteCarloSimulator.run(trade_pnls=...)` input.
5. THE Simulator SHALL enforce per-trade invariants: `entry_bar >= 0`, `entry_bar < exit_bar`, `entry_price > 0`, `exit_price > 0`, `quantity > 0`.
6. IF zero trades are completed, THEN THE Simulator SHALL return empty arrays (length 0).

### Requirement 11: Results Storage

**User Story:** As a researcher, I want simulation results persisted to the strategy registry database, so that I can compare runs and track simulation history.

#### Acceptance Criteria

1. WHEN a simulation run completes, THE Simulator SHALL persist the run to a `simulation_runs` table in `strategy_registry.sqlite` before returning the result object.
2. THE `simulation_runs` table SHALL include: `run_id` (TEXT PRIMARY KEY, UUID4), `run_label` (TEXT), `started_at` (TEXT, ISO 8601 UTC), `completed_at` (TEXT, ISO 8601 UTC), `duration_seconds` (REAL), `config_json` (TEXT), `symbols_json` (TEXT, JSON array), `bar_size` (TEXT), `sec_type` (TEXT), `start_date` (TEXT), `end_date` (TEXT), `initial_capital` (REAL), `final_equity` (REAL), `num_trades` (INTEGER), `metrics_json` (TEXT), `status` (TEXT, `completed` or `error`), `error_message` (TEXT, NULL when completed).
3. THE Simulator SHALL generate a new UUID4 for each run and never reuse or overwrite previous run rows (INSERT only).
4. IF SQLite persistence fails, THEN THE Simulator SHALL log a WARNING, set a `persisted` flag to `False` on the returned result, and return in-memory results without aborting.

### Requirement 12: Metrics Computation

**User Story:** As a researcher, I want the simulator to compute standard performance metrics on the equity curve, so that I can compare results with other backtest engines.

#### Acceptance Criteria

1. THE Simulator SHALL compute metrics by calling `MetricsCalculator.compute_all()` with the bar-by-bar equity curve, the 1-D trade PnL array, the `SimulationTradeRecord` converted via `to_trade_records()`, and `bar_duration_minutes` derived from the configured bar size via `BAR_SIZE_MINUTES`.
2. THE Simulator SHALL include in output: Sharpe, Sortino, Calmar, max drawdown, avg drawdown, win rate, profit factor, number of trades, CAGR, total return, plus any additional metrics returned by `MetricsCalculator.compute_all()`.
3. THE Simulator SHALL compute all metrics AFTER applying transaction costs and slippage (friction-adjusted).

### Requirement 13: CLI Entry Point

**User Story:** As a researcher, I want a `research.py simulate` CLI command to run portfolio simulations from the terminal, so that I can script simulation workflows.

#### Acceptance Criteria

1. THE CLI SHALL provide a `simulate` subcommand: `research.py simulate --config path --symbols sym1,sym2,... --bar-size size [--sec-type STK] [--start YYYYMMDD] [--end YYYYMMDD] [--capital 100000] [--label name]`, where `--sec-type` is constrained to `STK`, `FUT`, `OPT`, or `CASH`.
2. THE CLI SHALL load `SimulationConfig` objects from the YAML file: a mapping is a single config, a sequence is a list of configs for multi-strategy runs.
3. WHEN all runs complete, THE CLI SHALL log a summary table at INFO level with: run label, number of trades, total return, Sharpe, max drawdown, and final equity.
4. IF the config file is missing, unreadable, or fails validation, THE CLI SHALL log an error and exit with code 1.
5. THE CLI SHALL return exit code 0 on success and exit code 1 on error.
6. THE CLI SHALL load YAML files using `yaml.safe_load()` exclusively. Unsafe YAML loaders (`yaml.load()` without `SafeLoader`, `yaml.unsafe_load()`, `yaml.full_load()`) are prohibited per `tech_constraints.md` §3 (code execution ban).

### Requirement 14: Multi-Strategy Conflict Resolution

**User Story:** As a researcher, I want well-defined behaviour when multiple strategies target the same symbol simultaneously, so that the simulation is deterministic and auditable.

#### Acceptance Criteria

1. WHEN two strategies hold opposing positions on the same symbol, THE Simulator SHALL allow both positions to coexist independently with separate entry/exit tracking and PnL accounting.
2. WHEN two strategies attempt to open a position on the same symbol at the same bar, THE Simulator SHALL rank each using its own strategy's `entry_rank` config, then sort by descending score. IF scores are equal, break ties by strategy name (lexicographic ascending), then symbol name.
3. THE Simulator SHALL track positions independently per (strategy_name, symbol) pair. Each open pair counts as one position toward both `max_positions` and `max_positions_per_strategy` limits.
4. THE Simulator SHALL attribute each trade's PnL to its originating strategy for per-strategy performance reporting.

### Requirement 15: Short Selling Support

**User Story:** As a researcher, I want the simulator to support short-selling alongside long entries, so that I can test mean-reversion and other short-biased strategies.

#### Acceptance Criteria

1. WHEN `SimulationConfig.direction` is `"short"`, THE Simulator SHALL generate short entry signals: `cross_below` triggers short entry, `threshold_below` triggers short entry. WHEN direction is `"both"`, the original rules generate long signals AND the directional complement generates short signals (`cross_above` → long, `cross_below` → short; `threshold_above` → long, `threshold_below` → short).
2. WHEN a short position is closed, THE Simulator SHALL compute PnL as `(entry_price - exit_price) × quantity - total_commissions - total_slippage_cost`.
3. THE Simulator SHALL reverse exit-bracket logic for shorts: `exit_stop` triggers when bar high ≥ stop price (adverse move up), `exit_limit` triggers when bar low ≤ target price (favorable move down). Stop price for shorts = `entry_price + ATR × atr_multiplier`, target price = `entry_price - ATR × atr_multiplier`.
4. WHEN `direction` is `"both"`, THE Simulator SHALL prevent simultaneous long and short positions for the same (strategy, symbol) pair. An existing position must close via its own exit conditions before the opposite direction can open. Opposing entry signals are suppressed, not queued.

## Non-Functional Requirements

### NFR-1: Performance

1. THE Simulator SHALL process a single-strategy, single-symbol simulation of 50,000 bars (approximately 1 year of 5-minute data) in under 30 seconds on commodity hardware.
2. THE Simulator SHALL process a 10-strategy, 20-symbol simulation in under 10 minutes.
3. THE Simulator SHALL use `numpy.float64` arrays for all indicator computation, signal evaluation, and equity curve tracking (per `tech_constraints.md` §1).
4. WHEN the estimated memory for loaded OHLCV data exceeds a configurable threshold (default: 2 GB), THE Simulator SHALL log a WARNING with domain tag `[SYSTEM.DATA]` before proceeding. The simulator does not impose a hard symbol count limit.

### NFR-2: Test Coverage

1. THE Simulator module SHALL achieve a minimum of 80% line coverage via `pytest-cov` (per `tech_constraints.md` §5 standard path).
2. All property-based tests SHALL use the Hypothesis framework.

### NFR-3: Code Quality

1. THE Simulator module SHALL pass `ruff check` and `ruff format --check` with zero violations.
2. THE Simulator module SHALL pass `lint-imports` with zero violations (no imports from `src/gateway/`, `src/execution/`, `src/dashboard/`, `src/notifications/`).
3. THE Simulator module SHALL use `logging.getLogger(__name__)` with `[SYSTEM.DATA]` domain tags. No `print()` statements.
4. THE Simulator module SHALL use `pathlib.Path` for all file path construction.
5. THE Simulator module SHALL have complete type annotations with no `Any` usage.

### NFR-4: Compatibility

1. THE Simulator SHALL run on Python 3.12+ on both Windows and Linux.
2. THE Simulator SHALL introduce no new external dependencies beyond those already in `pyproject.toml`.

### NFR-5: Data Integrity

1. THE Simulator SHALL never modify, write to, or delete Parquet files. It is a read-only consumer.
2. THE Simulator SHALL validate that loaded DataFrames have the required OHLCV columns before processing, raising `SimulationError` if the schema is invalid.
3. THE Simulator SHALL validate that loaded DataFrames have a monotonically increasing DatetimeIndex, raising `SimulationError` on out-of-order timestamps (EC-16).
4. THE Simulator SHALL validate that loaded DataFrames contain no duplicate timestamps, raising `SimulationError` on duplicates (EC-17).
5. THE Simulator SHALL validate that loaded DataFrames have a UTC-aware DatetimeIndex (`datetime64[ns, UTC]`), raising `SimulationError` on timezone-naive or non-UTC data (EC-18).

## Edge Cases & Failure Modes

### EC-1: Empty Data
- Symbol has no data in ParquetStore → log WARNING, exclude from simulation. If all symbols are empty → raise `SimulationError`.

### EC-2: Insufficient Warmup
- Symbol has fewer bars than the maximum indicator warmup period → no signals generated for that symbol. Log INFO.

### EC-3: Zero ATR
- ATR computes to zero at entry bar (e.g. flat price) → skip entry (sizing produces zero quantity). Log DEBUG.

### EC-4: Capital Exhaustion
- All capital allocated to open positions, new signal fires → skip entry. Log DEBUG.

### EC-5: Max Positions Reached
- `max_positions` limit reached → all further entries skipped regardless of ranking or capital.

### EC-6: Gap Bars (Large Price Jump)
- Stop-loss or take-profit breached by gap (open beyond stop/target) → fill at the stop/target trigger price, not the gap open. This models limit-order-style protection and matches RealTest's documented behaviour. **Note**: This is an optimistic assumption — real market gap-throughs fill at the gap-open (worse price). A realistic gap-fill model (filling at the worse of gap-open and trigger price) is deferred as a fill-model option for Feature 9.9 (Execution Timing Choice).

### EC-7: Same-Bar Multiple Exits
- Both stop and target breached in same bar → stop takes priority (worst-case assumption).

### EC-8: End-of-Data Open Positions
- Simulation ends with open positions → close at final bar's close. Record `exit_type = "end_of_data"`.

### EC-9: Invalid Config
- `SimulationConfig` references an indicator not in `src/indicators/core.py` → `ValidationError` at config load time, before simulation starts.

### EC-10: NaN/Inf in Indicator Output
- Indicator returns NaN at a bar → skip signal evaluation for that bar/symbol. Log DEBUG.

### EC-11: Zero or Negative Prices
- OHLCV data contains zero or negative prices → raise `SimulationError` during data validation.

### EC-12: Single Bar Data
- Symbol has exactly one bar → insufficient for any signal (warmup requires at least 2 bars). Excluded.

### EC-13: Multi-Strategy Same-Symbol Opposing Signals
- Strategy A signals long, Strategy B signals short on the same symbol at the same bar → both processed independently per Requirement 14 AC-1.

### EC-14: SQLite Write Failure
- Database locked or disk full during persistence → log WARNING, return in-memory results.

### EC-15: Kelly Sizing with No Trade History
- `FractionalKellyRule` requires trailing trade history. At simulation start (zero trades) → fall back to a conservative fixed size (1% of equity per trade) until `lookback_trades` completed trades are available. Log INFO.

### EC-16: Non-Monotonic DatetimeIndex
- Loaded DataFrame has out-of-order timestamps → raise `SimulationError` identifying the symbol and the first out-of-order timestamp. Indicators rely on chronological ordering; out-of-order data would silently produce incorrect signals.

### EC-17: Duplicate Timestamps
- Loaded DataFrame contains duplicate timestamps → raise `SimulationError` identifying the symbol and the first duplicate timestamp. Duplicate indices corrupt indicator calculations and violate the contiguous-index contract.

### EC-18: Non-UTC or Timezone-Naive DatetimeIndex
- Loaded DataFrame has a timezone-naive or non-UTC DatetimeIndex → raise `SimulationError` per `data_pipeline.md` §5 (UTC normalization mandate). All timestamps must be `datetime64[ns, UTC]`.

## Acceptance Criteria (Summary)

| ID | Criterion | Trace |
|---|---|---|
| AC-01 | Simulation of SMA crossover on 1 year of AAPL 5-min data produces non-zero trades with correct PnL sign for winning/losing trades | Req 1, 3, 10 |
| AC-02 | Determinism: two identical runs produce byte-identical equity curves and trade records | Req 1 AC-8 |
| AC-03 | Config round-trip: `SimulationConfig` survives JSON serialize → deserialize without data loss | Req 2 AC-6 |
| AC-04 | Capital constraint: simulation with $10K capital and 20 entry signals takes fewer positions than one with $1M capital | Req 6 |
| AC-05 | Ranking: with constrained capital, higher-ranked entries are filled before lower-ranked ones | Req 4 |
| AC-06 | Fill model NEXT_OPEN: entry signal at bar t fills at bar t+1 open — no lookahead | Req 7 AC-2 |
| AC-07 | Fill model LIMIT: order only fills if limit price is within the fill bar's [low, high] range | Req 7 AC-3 |
| AC-08 | Exit bracket: stop-loss triggers when adverse price level is breached | Req 8 AC-2 |
| AC-09 | Transaction costs: metrics with slippage=0, commission=0 differ from metrics with default friction | Req 9, 12 |
| AC-10 | Trade output: `to_trade_records()` produces valid `TRADE_RECORD_DTYPE` arrays accepted by `adapt_from_numpy()` | Req 10 AC-2 |
| AC-11 | Persistence: run ID appears in `simulation_runs` table after successful completion | Req 11 |
| AC-12 | CLI: `research.py simulate --config valid.yaml --symbols AAPL --bar-size "5 mins"` exits 0 | Req 13 |
| AC-13 | Multi-strategy: two strategies sharing a capital pool each produce independent trade lists with correct per-strategy PnL | Req 1 AC-3, 14 |
| AC-14 | Short selling: short entries produce positive PnL when price falls and negative PnL when price rises | Req 15 |
| AC-15 | MetricsCalculator integration: `compute_all()` returns valid metrics dict for the simulator's equity curve | Req 12 |
| AC-16 | Sizing: FixedFractional sizing produces smaller positions in high-ATR regimes than low-ATR regimes | Req 5 |
| AC-17 | Empty symbol: simulator logs WARNING and completes for remaining symbols | EC-1 |
| AC-18 | Max positions: no more than `max_positions` concurrent positions at any bar | Req 6 AC-4 |
| AC-19 | Data validation: non-monotonic, duplicate, or non-UTC timestamp DataFrames are rejected with `SimulationError` before simulation starts | NFR-5, EC-16/17/18 |
| AC-20 | YAML safe loading: config files loaded via `yaml.safe_load()` only — unsafe loaders rejected | Req 13 AC-6 |
| AC-21 | Kelly cold-start: simulation with FractionalKellyRule and zero prior trades uses 1% of equity, not all-in | Req 5 AC-7, EC-15 |

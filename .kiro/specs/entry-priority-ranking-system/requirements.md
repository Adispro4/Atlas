# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| execution_live.md | PRIMARY | §9 10-Gate Risk Matrix (Gate 7 capital reservation), §1 Strategy-Owned Sizing (truncation behaviour), §2 Strategy Isolation, §3 Kill Switch (ranking halts when active), §4 Signal Freshness (pre-ranking filter), §7 3-Policy TIF Model, §9 Universe Strategy Gate Modifications (Gate 4/9 skips) |
| tech_constraints.md | PRIMARY | §1 Decimal Money Path (all capital comparisons via `decimal.Decimal`), §2 Async Execution & Thread Safety (asyncio-only, single event loop), §5 Test Coverage (critical path 100%), §9 Consolidated Prohibition Table (no mutable global state, no hardcoded parameters) |
| contracts.md | PRIMARY | §2 BaseStrategy interface (`generate_signals()` → `SignalOutput`), §4 Signal Contract (`SignalOutput` Pydantic model), §10 Virtual Ledger (position reads for exposure), §11 Computation Time Budget (ranking must not delay dispatch loop), §2 BaseUniverseStrategy (`generate_portfolio()` → `PortfolioTarget`) |
| architecture.md | SECONDARY | §1 Dual-process live/paper/dry_run isolation, §3 Module Responsibilities (`src/core/` dependency-free, `src/execution/` → `src/gateway/` one-way), §4 Cross-Contamination Prevention (`src/backtest/` ↛ `src/execution/`, `src/core/` ↛ `src/execution/`) |
| data_pipeline.md | SECONDARY | §10 Bar Completeness (signals only from closed bars — ranking receives validated signals), §9 MTF Aggregation (multiple timeframes may produce signals at same bar boundary) |
| product_requirements.md | SECONDARY | §2 config.yaml schema (new `ranking` section), §4 Requirement IDs (RM-*, EM-*, CA-*), §3 Logging domain tags (`[ORDER.MGMT]`, `[STRATEGY.EXEC]`) |

---

## Spec Phase Issues Cross-Reference

| # | Issue | Relevance | Resolution |
|---|---|---|---|
| #2 | Capital Weight Binding | Ranking respects per-strategy capital allocation weights via `CapitalAllocator.get_capital_summary()`. | Pre-decided and implemented in `src/execution/capital.py`. Ranking queries available capital per strategy — does not bypass or override the allocator. |
| #9 | Multi-Strategy Same-Symbol Netting | Opposing signals from different strategies are ranked and submitted independently. Ranking does not merge or cancel cross-strategy signals. | Pre-decided. The virtual ledger tracks per-strategy positions; physical netting is the broker's concern (spec_phase_issues #9 resolution). |
| #15 | DI — LiveContext Pattern | Ranking engine injected via constructor using `LiveContext` (frozen dataclass). No global singletons. | Resolved (Track C audit). `SignalRanker` in `src/execution/` receives `LiveContext`, `CapitalAllocator`, and `VirtualLedger` via constructor. |
| #20 | Universe/Factor Strategy Support | Universe strategies use target weight as priority score. Single-symbol strategies use weighted composite formula. Both paths coexist. | Pre-decided. Phase 8 built. The ranking engine distinguishes strategy types via a `strategy_type` discriminator on each signal. |
| #29 | Dual Dispatch Mode | Ranking operates identically in tick-based (Mode A) and historical-wake (Mode B) dispatch. It sits downstream of dispatch — it receives validated signals regardless of how bars were acquired. | Active planning note. No code impact — ranking does not interact with the data acquisition layer. |

---

## Audit & Backlog Cross-Reference

- **audit_notes.md**: Track C audit C-01 (`src/live/` split into `src/gateway/` + `src/execution/`) — confirmed. All Feature 9.6 execution-layer code targets `src/execution/`. Pure scoring functions go in `src/core/ranking.py` (dependency-free per `architecture.md` §4). No other findings directly affect this feature.
- **review_backlog.md**: No open T2/T3 items directly relevant to signal ranking, capital-constrained selection, or scoring formula computation. The `BAR_SIZE_MINUTES` consolidation (resolved 2026-09-05) is complete and does not interact with ranking. The `load_strategy_class()` extraction (resolved 2026-09-05) is complete and unrelated.

---

## Introduction

When multiple strategies produce entry signals simultaneously and available capital is insufficient to fill all of them, the system currently submits signals in arrival order — effectively arbitrary priority. Feature 9.6 introduces a configurable ranking engine that scores and sorts pending entry signals so the highest-priority opportunities receive first claim on capital.

This replicates the `SetupScore` mechanism from RealTest backtesting software: each strategy defines a numeric scoring formula applied at signal time. When capital is constrained, signals are sorted by score descending and executed in priority order until capital is exhausted. Remaining signals are logged as "capital_exhausted" rejections for post-hoc analysis.

The ranking engine operates at two levels:
- **Tier 1 (default)**: Per-strategy ranking within each strategy's allocated capital envelope (CA-01 through CA-04). Respects the existing capital allocation model.
- **Tier 2 (optional, disabled by default)**: Cross-strategy capital allocation using an operator-defined strategy priority order. When total signal demand exceeds account-level capital, strategies listed higher in the priority list get first claim. Enabled via config flag.

The system includes a master on/off switch (`ranking.enabled: false` by default). When disabled, all signals are submitted in arrival order with no scoring or reordering, preserving current behaviour.

---

## Glossary

- **Ranking_Engine**: The combined system of scoring functions (`src/core/ranking.py`) and the capital-constrained priority queue (`src/execution/ranking_queue.py`) that orders signals before submission to the risk gate pipeline.
- **Scoring_Function**: A stateless pure function in `src/core/ranking.py` that accepts a `numpy.float64` array (OHLCV column) and a period parameter, returning a scalar `float64` score for one signal.
- **Signal_Batch**: The collection of all non-flat, validated `SignalOutput` instances produced by strategies subscribed to the same timeframe at a single bar close boundary.
- **Ranking_Cycle**: One complete collect → score → sort → submit sequence for a Signal_Batch.
- **Capital_Envelope**: The available capital for a single strategy, computed as `allocated - exposure` by `CapitalAllocator.get_capital_summary()` (CA-04).
- **Composite_Score**: A weighted blend of pre-built scoring components (momentum, trend strength, volatility-adjusted return) producing a single `float64` value per signal.
- **Priority_Queue**: An in-memory sorted list of scored signals within a Ranking_Cycle, ordered by Composite_Score descending.
- **Signal_Rankings_Table**: The `signal_rankings` table in `audit.sqlite` that persists every Ranking_Cycle's inputs, scores, ranks, and outcomes.
- **Strategy_Dispatcher**: The existing `StrategyDispatcher` class in `src/execution/dispatcher.py` that wraps `generate_signals()` with timing, validation, and submission.
- **Strategy_Priority_List**: The `ranking.strategy_priority` config field — an ordered list of strategy names that determines which strategies get first claim on shared capital during Tier 2 cross-strategy allocation. Strategies not in the list default to lowest priority in alphabetical order.

---

## Requirements

### Requirement 1: Master Ranking Toggle

**User Story:** As an operator, I want a master on/off switch for the ranking system, so that I can enable it only when I have multiple strategies competing for limited capital and disable it to preserve the current arrival-order behaviour.

#### Acceptance Criteria

1. WHERE `ranking.enabled` is `false` in config, THE Ranking_Engine SHALL bypass all scoring, batching, and reordering — each signal SHALL be forwarded to the execution manager individually in the temporal order it arrives from its strategy task, and no Signal_Rankings_Table entries SHALL be created.
2. WHERE `ranking.enabled` is `true` in config, THE Ranking_Engine SHALL collect signals into a Signal_Batch per timeframe per bar close, close the batch when every active strategy for that timeframe has either delivered a signal or exceeded its computation budget for that bar, compute a Composite_Score for each signal, sort descending, and submit in priority order, using arrival order as the tiebreaker for equal Composite_Scores.
3. THE Ranking_Engine SHALL read the `ranking.enabled` flag from `SystemConfig` at startup and treat it as immutable for the process lifetime (consistent with config immutability rule).
4. WHERE `ranking.enabled` is `true`, WHEN a Signal_Batch contains exactly one signal, THE Ranking_Engine SHALL forward that signal to the execution manager without computing a Composite_Score or writing a Signal_Rankings_Table entry.
5. THE `ranking.enabled` config field SHALL default to `false` so that systems without explicit ranking configuration preserve arrival-order signal submission.

### Requirement 2: Scoring Function Library

**User Story:** As an operator, I want pre-built scoring components based on momentum, trend strength, and volatility-adjusted return, so that I can blend them into a composite score without writing custom code.

#### Acceptance Criteria

1. THE Scoring_Function library SHALL provide three named components: `momentum_score`, `strength_score`, and `vol_adj_return_score`.
2. THE `momentum_score` function SHALL accept a `close` array (`numpy.float64`) and a `period` parameter (positive integer ≥ 1), compute rate-of-change as `(close[-1] - close[-1 - period]) / close[-1 - period]` evaluated at the last element of the array, and return a `numpy.float64` scalar.
3. THE `strength_score` function SHALL accept `high`, `low`, and `close` arrays (`numpy.float64`) and a `period` parameter (positive integer ≥ 2), compute RSI via `rsi(close, period)` and ADX via `adx(high, low, close, period)` from `src/indicators/core.py` using the same `period` for both, and return the equal-weight average `(rsi_value / 100.0 + adx_value / 100.0) / 2.0` evaluated at the last element (index -1) of each indicator output, as a `numpy.float64` scalar in the `[0.0, 1.0]` range.
4. THE `vol_adj_return_score` function SHALL accept `high`, `low`, and `close` arrays (`numpy.float64`) and a `period` parameter (positive integer ≥ 1), compute ATR via `atr(high, low, close, period)` from `src/indicators/core.py`, and return the ratio `(close[-1] - close[-1 - period]) / atr_value` where `atr_value` is the ATR at the last element (index -1), as a `numpy.float64` scalar.
5. Each Scoring_Function SHALL accept only `numpy.float64` arrays for OHLCV data inputs and positive integers for `period` parameters — no `pandas.Series`, no `pd.DataFrame` (consistent with `contracts.md` §3 DataFrame-to-Array boundary).
6. Each Scoring_Function SHALL be a stateless pure function with no I/O, no side effects, and no imports from `src/execution/`, `src/gateway/`, or `src/backtest/`.
7. IF a Scoring_Function receives an array with fewer elements than the minimum required to produce a non-NaN output for the given `period` (e.g. `period + 1` for `momentum_score`, `2 × period` for `strength_score` due to ADX warmup, `period + 1` for `vol_adj_return_score`), THEN the Scoring_Function SHALL return `numpy.float64(0.0)` (neutral score) without raising an exception.
8. IF a Scoring_Function's computation produces a NaN result (due to NaN values in the input arrays propagating through the indicator computation or the direct formula), THEN the Scoring_Function SHALL return `numpy.float64(0.0)` (neutral score).
9. IF a Scoring_Function encounters a zero denominator during its computation (`close[-1 - period] == 0.0` for `momentum_score`, or ATR at the last element `== 0.0` for `vol_adj_return_score`), THEN the Scoring_Function SHALL return `numpy.float64(0.0)` (neutral score) without raising an exception.

### Requirement 3: Weighted Composite Score Computation

**User Story:** As an operator, I want to configure blend weights for the scoring components at both global and per-strategy levels, so that each strategy can emphasise the scoring components most relevant to its trading style (e.g. momentum strategies weight momentum highly, mean-reversion strategies weight trend strength or vol-adjusted return).

#### Acceptance Criteria

1. THE Ranking_Engine SHALL compute a Composite_Score for each signal as: `score = (momentum_weight × momentum_score) + (strength_weight × strength_score) + (vol_adj_weight × vol_adj_return_score)`.
2. THE Ranking_Engine SHALL read GLOBAL component weights from `config.yaml → ranking.weights` as a dict of `{component_name: float}` validated by Pydantic at startup. The three recognized component names are `momentum`, `strength`, and `vol_adj_return`.
3. Each strategy MAY override the global weights by declaring a `ranking_weights` key in its `self.parameters` dict (validated by the strategy's Pydantic parameter model). The override dict uses the same three recognized keys. Missing keys in the override SHALL fall back to the global weight for that component.
4. WHEN computing a signal's Composite_Score, THE Ranking_Engine SHALL resolve weights in this precedence: per-strategy override → global config → `0.0` (if omitted from both).
5. THE Ranking_Engine SHALL validate that all configured weight values (both global and per-strategy) are finite (not NaN, not Inf) and non-negative. Negative values or non-finite values SHALL be rejected — at config validation for global weights (raising `ConfigurationError`), at strategy activation for per-strategy weights (raising `ValidationError`, preventing activation).
6. IF the resolved weights for a signal are all `0.0`, THEN THE Ranking_Engine SHALL assign a Composite_Score of `0.0` to that signal. Ordering among equally-scored signals SHALL follow the standard tiebreaker defined in EC-3.
7. THE Ranking_Engine SHALL read GLOBAL per-component lookback periods from `config.yaml → ranking.lookback_periods` as a dict of `{component_name: int}`. The five recognized lookback keys are `momentum_period`, `strength_rsi_period`, `strength_adx_period`, `vol_adj_atr_period`, and `vol_adj_return_period`. Missing keys SHALL fall back to a default value of `14`. Unrecognized keys SHALL be rejected at config validation with a `ConfigurationError`. Each lookback value SHALL be ≥ 1.
8. Each strategy MAY override global lookback periods by declaring a `ranking_lookback_periods` key in its `self.parameters` dict. Missing keys in the override SHALL fall back to the global lookback period for that component. Per-strategy lookback overrides SHALL respect the same bounds as global: each value SHALL be ≥ 1 and ≤ 500.
9. WHEN reading per-strategy `ranking_weights` or `ranking_lookback_periods` from a strategy's `self.parameters` dict, THE Ranking_Engine SHALL validate the override values at its own boundary before use — same constraints as global validation: weight values must be `float` or `int` type, finite, non-negative, and keys must be in the recognized set. Invalid per-strategy overrides SHALL be rejected with a WARNING log including `strategy_name` and the invalid key/value, and the Ranking_Engine SHALL fall back to the global config value for that component (defense-in-depth per `contracts.md` §5 trust boundary).

### Requirement 4: Per-Strategy Ranking (Tier 1)

**User Story:** As an operator, I want signals from a single strategy trading multiple symbols to be ranked by score within that strategy's capital envelope, so that the best opportunities get filled first when my strategy's allocated capital is limited.

#### Acceptance Criteria

1. WHERE `ranking.enabled` is `true` in the active configuration, THE Ranking_Engine SHALL group signals in each Signal_Batch by `strategy_name` for Tier 1 evaluation.
2. THE Ranking_Engine SHALL query `CapitalAllocator.get_capital_summary(strategy_name)` for each strategy group to obtain the current `available` capital as `decimal.Decimal`.
3. THE Ranking_Engine SHALL sort signals within each strategy group by Composite_Score descending (highest first), using original Signal_Batch arrival order as the tie-breaker for signals with identical Composite_Score (stable sort).
4. THE Ranking_Engine SHALL iterate over sorted signals, estimating the notional cost of each as `abs(delta_quantity) × last_price` (converting both `float` values to `decimal.Decimal` via `to_execution_decimal()` from `src/core/precision.py` — the sole float→Decimal conversion point per `tech_constraints.md` §1 — where `last_price` is the most recent trade price for the symbol from the live market data cache at ranking time), and submit each signal via `ExecutionManager.submit_signal()` provided its estimated notional fits within the remaining available capital, deducting each submitted signal's notional from a running remaining-capital total initialized to the strategy group's `available` capital.
5. IF a signal's estimated notional exceeds the strategy group's remaining available capital after prior submissions, THEN THE Ranking_Engine SHALL skip that signal, log it as a `capital_exhausted` rejection at WARNING with `[ORDER.MGMT]` domain tag including `strategy_name`, `symbol`, estimated notional, and remaining capital, and continue to the next signal (a lower-notional signal later in the sorted order may still fit).
6. THE Ranking_Engine SHALL treat the capital check as an estimate only — the authoritative capital gate remains Gate 7 in the 10-gate risk pipeline. A signal that passes the ranking estimate may still be rejected by Gate 7 if concurrent fills have changed the exposure.
7. WHILE the kill switch is active, THE Ranking_Engine SHALL skip all ranking and submit no signals.
8. IF `ranking.enabled` is `false` or absent from the configuration, THEN THE Ranking_Engine SHALL pass all signals in the Signal_Batch through to `ExecutionManager.submit_signal()` without reordering or capital-based filtering.
9. IF `last_price` is unavailable for a signal's symbol at ranking time (no trade price present in the live market data cache), THEN THE Ranking_Engine SHALL skip that signal, log it at WARNING with `[ORDER.MGMT]` domain tag as a `price_unavailable` rejection including `strategy_name` and `symbol`, and continue to the next signal.
10. IF `CapitalAllocator.get_capital_summary()` returns a `CapitalSummary` with `available <= 0` for a strategy group, THEN THE Ranking_Engine SHALL skip all signals in that group with `capital_exhausted` outcome at WARNING with `[ORDER.MGMT]` domain tag including `strategy_name` and `available` value. This is an expected operational condition (strategy fully allocated).
11. IF `CapitalAllocator.get_capital_summary()` raises `KeyError` for a strategy group (strategy name not in capital config), THEN THE Ranking_Engine SHALL skip all signals in that group, log at CRITICAL with `[ORDER.MGMT]` domain tag including `strategy_name`, and fire a HIGH-priority notification (Telegram + dashboard alert). This indicates a configuration defect — a strategy is active but has no capital weight binding, which should have been caught at strategy activation (spec_phase_issues #2).

### Requirement 5: Cross-Strategy Ranking (Tier 2) — Strategy Priority Order

**User Story:** As an operator, I want to set a priority order for my strategies so that when multiple strategies compete for shared capital, my highest-conviction strategies get first claim — without comparing incomparable scoring formulas across different strategy types.

#### Acceptance Criteria

1. WHERE `ranking.cross_strategy_enabled` is `true` in config, THE Ranking_Engine SHALL, after completing Tier 1 per-strategy ranking, allocate shared capital to strategies in the order specified by `ranking.strategy_priority` (a list of strategy names in descending priority).
2. WHERE `ranking.cross_strategy_enabled` is `false` (default), THE Ranking_Engine SHALL skip Tier 2 entirely — Tier 1 results are final.
3. THE Ranking_Engine SHALL process Tier 2 by iterating the `strategy_priority` list in order. For each strategy, it SHALL submit that strategy's Tier-1-accepted signals (already sorted by Composite_Score descending within that strategy) until the account-level remaining capital is exhausted, then move to the next strategy in the priority list.
4. Strategies not listed in `ranking.strategy_priority` SHALL be appended after all listed strategies in alphabetical order (lowest priority, deterministic).
5. WHEN a strategy's signals require more capital than remains at the account level, THE Ranking_Engine SHALL submit as many of that strategy's signals as fit (in Composite_Score order) and skip the rest with a `cross_strategy_capital_exhausted` rejection at WARNING with `[ORDER.MGMT]` domain tag.
6. Tier 2 SHALL respect per-strategy capital ceilings: a single strategy's signals SHALL NOT consume more than that strategy's own `allocated` capital, even if account-level capital remains.
7. WHEN the Ranking_Engine completes Tier 2 iteration, THE Ranking_Engine SHALL log at INFO with `[ORDER.MGMT]` domain tag: count of strategies processed, count of signals accepted, count of signals rejected, and total estimated notional of accepted signals.
8. THE `ranking.strategy_priority` list SHALL be validated at startup: strategy names must match the `[a-z][a-z0-9_]*` pattern. Duplicate names SHALL raise `ConfigurationError`. Names that don't match any active strategy SHALL log a WARNING but not fail (strategy may be activated later or in a different config).

### Requirement 6: Universe Strategy Ranking

**User Story:** As an operator running universe/factor strategies, I want the highest-weight target positions to be filled first when capital is limited during a rebalance, so that my most-conviction positions are prioritised.

#### Acceptance Criteria

1. WHERE `ranking.universe_ranking_enabled` is `true` in config, THE Ranking_Engine SHALL rank delta orders from `BaseUniverseStrategy` rebalance cycles by their absolute target weight from `PortfolioTarget.positions[symbol]` descending — highest-weight deltas get first claim on capital. IF two or more delta orders share the same absolute target weight, THEN THE Ranking_Engine SHALL break ties by symbol name ascending (lexicographic) for deterministic ordering.
2. WHERE `ranking.universe_ranking_enabled` is `false` (default), THE Ranking_Engine SHALL submit universe rebalance delta orders in their original dict iteration order (no reordering).
3. WHERE `ranking.universe_ranking_enabled` is `true`, THE Ranking_Engine SHALL split delta orders into two groups — exit orders (delta < 0, reducing positions) and entry orders (delta > 0, opening/increasing positions) — and process all exit orders before all entry orders to free capital before consuming it. Within each group, orders SHALL be ranked by absolute target weight descending. Symbols with delta equal to 0 SHALL be excluded from both groups (no order generated).
4. THE Ranking_Engine SHALL use the same `signal_rankings` audit table for universe strategy ranking cycles, with `strategy_type = "universe"` as discriminator.
5. WHERE `ranking.universe_ranking_enabled` is `true`, IF available capital is exhausted during entry order processing, THEN THE Ranking_Engine SHALL skip all remaining lower-ranked entry orders and record each skipped order with outcome `capital_exhausted` in the audit table.

### Requirement 7: Signal Batch Collection

**User Story:** As a system component, I need the dispatcher to collect all signals from a bar close into a batch before submitting, so that ranking can evaluate and sort them as a group.

#### Acceptance Criteria

1. WHEN `ranking.enabled` is `true` and a bar close event fires for a given timeframe, THE Strategy_Dispatcher SHALL collect all `SignalOutput` results from strategies subscribed to that timeframe into a Signal_Batch before submitting any of them.
2. THE Strategy_Dispatcher SHALL complete all `generate_signals()` calls (with budget enforcement) for the timeframe's strategies before passing the Signal_Batch to the Ranking_Engine.
3. THE Strategy_Dispatcher SHALL include in each batch entry: `strategy_name`, `SignalOutput`, `contract`, `last_price` (closing price of the triggering bar), `bar_close_time`, `timeframe`, and a `pd.DataFrame` containing the canonical OHLCV schema with at least `max(ranking.lookback_periods.values())` completed bars ending at the triggering bar, for scoring component computation.
4. THE Strategy_Dispatcher SHALL exclude flat signals (`signal == 0`) from the batch — they are handled as no-ops before ranking.
5. WHEN `ranking.enabled` is `false`, THE Strategy_Dispatcher SHALL submit signals individually as they are generated (current behaviour), with no batch collection.
6. IF a strategy's `generate_signals()` call fails (exception, timeout, budget violation), THEN THE Strategy_Dispatcher SHALL handle that failure per existing isolation rules and exclude the failed strategy from the batch — remaining strategies' signals SHALL still be ranked and submitted.
7. IF the Signal_Batch is empty after all exclusions (all signals flat, all strategies failed, or no strategies subscribed), THEN THE Strategy_Dispatcher SHALL skip the ranking cycle for that bar close event and write no audit rows.

### Requirement 8: Ranking Audit Persistence

**User Story:** As an operator, I want every ranking decision persisted to an audit table, so that I can analyse which signals were accepted, rejected, and why — especially "what did I miss?" when capital was limited.

#### Acceptance Criteria

1. THE Ranking_Engine SHALL write one row per signal per Ranking_Cycle to the `signal_rankings` table in `audit.sqlite`.
2. Each row SHALL contain: `ranking_cycle_id` (UUID4), `bar_timestamp` (ISO 8601 UTC — the bar close time that triggered the cycle), `timeframe` (bar size string matching the triggering timeframe), `strategy_name`, `strategy_type` (`"single_symbol"` or `"universe"`), `symbol`, `signal_direction` (`1` or `-1`), `raw_score` (float), `rank_position` (1-based integer within the signal's tier), `outcome` (`"submitted"`, `"capital_exhausted"`, `"cross_strategy_exhausted"`, `"risk_gate_rejected"`), `estimated_notional` (float, USD), `available_capital` (float, USD — the strategy's remaining allocable capital at the point this signal was evaluated), `tier` (`1` or `2`), `created_at` (ISO 8601 UTC).
3. THE Ranking_Engine SHALL write audit rows synchronously (committed before returning from the ranking cycle) using WAL journal mode.
4. IF the audit write fails, THEN THE Ranking_Engine SHALL log at WARNING and proceed with signal submission — audit failure SHALL NOT block order flow.
5. WHERE `ranking.enabled` is `false`, THE Ranking_Engine SHALL NOT write any rows to `signal_rankings`.

### Requirement 9: Dry Run Mode Compatibility

**User Story:** As an operator running in dry run mode, I want ranking to function identically to live/paper mode, so that I can evaluate ranking behaviour without transmitting orders.

#### Acceptance Criteria

1. WHILE `trading_mode` is `"dry_run"`, THE Ranking_Engine SHALL compute scores, sort signals, apply all ten risk gates, and submit them through the normal ranking pipeline — the dry run simulation gate in `ExecutionManager` handles non-transmission downstream.
2. WHILE `trading_mode` is `"dry_run"`, THE Ranking_Engine SHALL write `signal_rankings` audit rows identically to live mode.
3. THE Ranking_Engine SHALL NOT contain any `if dry_run` branching — dry run behaviour is handled exclusively by the downstream `ExecutionManager` (Feature 9.1).

### Requirement 10: Configuration Schema

**User Story:** As an operator, I want all ranking parameters in a dedicated `ranking` section of `config.yaml`, so that configuration is discoverable and validated at startup.

#### Acceptance Criteria

1. THE System SHALL add a `ranking` section to `SystemConfig` with the following fields, all with defaults that preserve current behaviour (ranking disabled):
   - `enabled: bool = false` — master on/off toggle.
   - `cross_strategy_enabled: bool = false` — Tier 2 toggle.
   - `universe_ranking_enabled: bool = false` — universe strategy delta-order ranking.
   - `weights: dict[str, float]` — component blend weights with exactly three recognised keys: `"momentum"`, `"strength"`, `"vol_adj_return"`. Default `{"momentum": 0.4, "strength": 0.3, "vol_adj_return": 0.3}`.
   - `lookback_periods: dict[str, int]` — per-component lookback periods with exactly five recognised keys: `"momentum_period"`, `"strength_rsi_period"`, `"strength_adx_period"`, `"vol_adj_atr_period"`, `"vol_adj_return_period"`. Default `{"momentum_period": 14, "strength_rsi_period": 14, "strength_adx_period": 14, "vol_adj_atr_period": 14, "vol_adj_return_period": 14}`.
   - `strategy_priority: list[str] = []` — ordered list of strategy names for Tier 2 cross-strategy capital allocation. Empty list means all strategies have equal priority (alphabetical fallback). Only used when `cross_strategy_enabled` is `true`.
2. IF `ranking.enabled` is `true`, THEN THE System SHALL validate the ranking config at startup via Pydantic: negative weights SHALL raise `ConfigurationError`; non-finite weights SHALL raise `ConfigurationError`; any weight key not in the recognised set SHALL raise `ConfigurationError`; lookback periods less than 1 or greater than 500 SHALL raise `ConfigurationError`; any lookback key not in the recognised set SHALL raise `ConfigurationError`.
3. IF `ranking.enabled` is `false`, THEN THE System SHALL NOT validate weights or lookback periods (irrelevant when disabled).
4. THE `ranking` section SHALL be frozen after validation (consistent with config immutability).

### Requirement 11: Scoring Function Portability for Backtest

**User Story:** As a developer building Feature 9.7 (Portfolio Simulator), I need the scoring functions to be importable from `src/core/` without pulling in any execution-layer dependencies, so that the simulator can rank signals during backtests using the same logic as live execution.

#### Acceptance Criteria

1. THE Scoring_Function library (`src/core/ranking.py`) SHALL import only from `src/indicators/core.py`, `numpy`, and the Python standard library.
2. THE Scoring_Function library SHALL NOT import from `src/execution/`, `src/gateway/`, `src/backtest/`, `src/data/`, `src/dashboard/`, or `src/notifications/`.
3. THE Scoring_Function library SHALL expose a stateless, pure `compute_composite_score(close: NDArray[np.float64], high: NDArray[np.float64], low: NDArray[np.float64], weights: dict[str, float], lookback_periods: dict[str, int]) -> float` function — with no side effects, no mutable state, and no I/O — that the execution-layer ranking queue and the backtest-layer portfolio simulator can both call.
4. THE `compute_composite_score` function SHALL accept the same weight and lookback parameter dicts used in the config schema, enabling identical scoring in live and backtest paths.

---

## Non-Functional Requirements

### NFR-1: Ranking Latency Budget

THE Ranking_Engine SHALL complete a full Ranking_Cycle (score + sort + capital estimation) for up to 10 signals in under 10ms on a single core, excluding the time spent in `ExecutionManager.submit_signal()` calls.

### NFR-2: Decimal Precision for Capital Comparisons

THE Ranking_Engine SHALL use `decimal.Decimal` for all capital availability queries, notional estimations, and remaining-capital tracking within a Ranking_Cycle. Scoring computations (indicator-based) use `numpy.float64` per the signal/indicator layer precision rule (`tech_constraints.md` §1). All float→Decimal conversions for `delta_quantity`, `last_price`, and any other signal-layer float entering the capital estimation chain SHALL route through `to_execution_decimal()` from `src/core/precision.py`. Direct `Decimal(str(value))` calls are prohibited in the ranking engine.

### NFR-3: No Shared Mutable State

THE Ranking_Engine SHALL hold no mutable state between Ranking_Cycles. Each cycle starts with a fresh batch and produces a fresh audit record. No carry-over of scores, ranks, or capital estimates.

### NFR-4: Test Coverage

All scoring functions and the priority queue logic SHALL achieve 100% line coverage via `pytest-cov` (critical path per `tech_constraints.md` §5). Property-based tests SHALL verify scoring function invariants (monotonicity, NaN-safety, lookback-boundary behaviour).

### NFR-5: Logging

THE Ranking_Engine SHALL log every Ranking_Cycle summary at INFO with `[ORDER.MGMT]` domain tag: cycle ID, batch size, signals accepted, signals rejected (capital_exhausted), total estimated notional. Individual rejections SHALL log at WARNING.

---

## Edge Cases & Failure Modes

### EC-1: Empty Batch
WHEN all strategies for a timeframe produce flat signals, THE Ranking_Engine SHALL receive an empty batch and return immediately with no audit row and no submission.

### EC-2: Single Signal in Batch
WHEN only one non-flat signal exists in a batch, THE Ranking_Engine SHALL forward it to the execution manager without computing a Composite_Score or writing a Signal_Rankings_Table entry — consistent with Req 1.4. There is no ranking decision to audit when only one signal competes for capital.

### EC-3: All Signals Identical Score
WHEN multiple signals within the same strategy group have the same Composite_Score, THE Ranking_Engine SHALL use `strategy_name` + `symbol` alphabetical order as the tiebreaker (deterministic, reproducible). For Tier 2 cross-strategy ordering, the `ranking.strategy_priority` list is authoritative — score comparison is not used across strategies.

### EC-4: Capital Allocator Returns Zero Available
WHEN `CapitalAllocator.get_capital_summary()` returns `available <= 0` for a strategy, THE Ranking_Engine SHALL skip all that strategy's signals with `capital_exhausted` outcome and proceed to the next strategy group.

### EC-5: Kill Switch Activation Mid-Cycle
IF the kill switch is set between scoring and submission within a Ranking_Cycle, THE Ranking_Engine SHALL abort the cycle, log the abort at CRITICAL, and submit no further signals. Signals already submitted before the flag was detected are handled by the execution manager's kill switch guard.

### EC-6: Strategy Isolation During Batch Collection
IF a strategy is isolated (exception/timeout) during the batch collection phase, THE Strategy_Dispatcher SHALL exclude it from the batch. Remaining strategies' signals SHALL be ranked and submitted normally.

### EC-7: Concurrent Bar Close Across Timeframes
WHEN 5-min and 15-min bars close simultaneously (every 15 minutes), THE Ranking_Engine SHALL process each timeframe's batch independently in sequence — no cross-timeframe signal merging.

### EC-8: Scoring Function Data Too Short
IF the OHLCV arrays passed to a Scoring_Function have fewer bars than the configured lookback period, the function SHALL return `0.0` (neutral), and the signal SHALL still participate in ranking at the default score.

### EC-9: Partial Fill Reducing Available Capital
IF a partial fill from a prior cycle reduces available capital between the ranking estimate and Gate 7 evaluation, THE risk gate SHALL reject the signal with `insufficient_capital` — the Ranking_Engine's estimate was an optimistic pre-check, and the authoritative gate prevails.

### EC-10: Shutdown Event During Ranking
IF the shutdown event is set during a Ranking_Cycle, THE Ranking_Engine SHALL abort the cycle (same as kill switch) — no further signals submitted.

---

## Acceptance Criteria (Binary Pass/Fail)

| ID | Criterion | Trace |
|---|---|---|
| AC-1 | With `ranking.enabled: false`, signal submission order is identical to current arrival-order behaviour across all dispatch modes. | Req 1.1 |
| AC-2 | With `ranking.enabled: true` and 3+ signals in a batch, signals are submitted in strict descending Composite_Score order. | Req 2, 3, 4.3 |
| AC-3 | When a strategy's available capital is less than the lowest-notional signal's cost, all signals for that strategy are rejected with `capital_exhausted` and appear in `signal_rankings` with that outcome. | Req 4.5, 8.1 |
| AC-4 | With `cross_strategy_enabled: true`, strategies listed earlier in `ranking.strategy_priority` get first claim on account-level capital, regardless of individual signal scores. | Req 5.1, 5.3 |
| AC-5 | With `cross_strategy_enabled: true`, a strategy NOT in the priority list is processed after all listed strategies. | Req 5.4 |
| AC-6 | Universe strategy delta orders are sorted by absolute target weight descending when `universe_ranking_enabled: true`. | Req 6.1 |
| AC-7 | Universe strategy exit orders are processed before entry orders when ranking is enabled. | Req 6.3 |
| AC-8 | `signal_rankings` table contains one row per signal per cycle with all required columns populated. | Req 8.1, 8.2 |
| AC-9 | Scoring functions in `src/core/ranking.py` have zero imports from `src/execution/`, `src/gateway/`, or `src/backtest/`. | Req 11.1, 11.2 |
| AC-10 | `compute_composite_score()` returns `0.0` when all input arrays are shorter than the minimum lookback period. | Req 2.7, 2.8 |
| AC-11 | Config with `ranking.weights.momentum: -1.0` raises `ConfigurationError` at startup. | Req 10.2 |
| AC-12 | Kill switch activation during a Ranking_Cycle aborts the cycle — no further signals are submitted after the flag is detected. | EC-5 |
| AC-13 | Full Ranking_Cycle for 10 signals completes in under 10ms (excluding `submit_signal()` time). | NFR-1 |
| AC-14 | All capital comparisons within the Ranking_Engine use `decimal.Decimal` — no `float` in the capital estimation chain. | NFR-2 |
| AC-15 | Identical Composite_Scores produce deterministic ordering via alphabetical `strategy_name` + `symbol` tiebreaker within a strategy group. | EC-3 |

---

## Deferred Developments

### Regime-Adaptive Strategy Priority (Future Enhancement)

**Concept**: The `ranking.strategy_priority` list is currently static (configured at startup, immutable during execution). A future enhancement could tie the market regime classification model (`regime_context` — see `product_requirements.md` DR-08 and `spec_phase_issues.md` #6) to automatically adjust strategy priority based on detected market conditions.

**Example**: In a trending regime, momentum strategies would be promoted to the top of the priority list. In a mean-reverting regime, mean-reversion strategies would take precedence. In a high-volatility regime, volatility-targeting strategies would be prioritised.

**Prerequisites**:
- Market regime classification model (DR-08, currently a nullable placeholder field)
- Strategy type tagging (each strategy declares its archetype: `"momentum"`, `"mean_reversion"`, `"trend_following"`, `"volatility"`, etc.)
- Regime → priority mapping configuration (e.g., `trending: [momentum_breakout, trend_follower, mean_reversion_rsi]`)

**Why deferred**: The regime classification model does not exist yet. Implementing dynamic priority reordering requires a regime detector, strategy archetype metadata, and a mapping layer — all of which are outside the scope of Feature 9.6. The current static priority list provides a solid manual baseline that can be extended when the regime model is built.

**Integration path**: When the regime model is implemented, it would publish a `regime_changed` event. A `RegimePriorityAdapter` would subscribe to this event and produce a new priority ordering, which the Ranking_Engine would adopt for subsequent cycles. The `ranking.strategy_priority` config value would serve as the default/fallback ordering when no regime signal is available.

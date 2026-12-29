# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `execution_live.md` | PRIMARY | §2 Strategy Isolation & Recovery (drift triggers pause/flatten), §3 Circuit Breakers (drawdown layers — drift is metric-level, kill switch is equity-level), §14 Alerting (severity routing for drift events) |
| `tech_constraints.md` | PRIMARY | §1 Decimal Money Path (PnL/drawdown comparisons), §2 Async Execution (asyncio-only, no shared mutable state between tasks), §5 Test Coverage (critical path = 100%), §7 Security & Portability (cross-platform, headless) |
| `contracts.md` | PRIMARY | §1 OOP (composition, DI, single responsibility), §10 Virtual Ledger (realized/unrealized PnL as data source), §11 Computation Time Budget (drift eval must not starve dispatch), §12 Boot Reconciliation (drift state survives restarts), §13 Strategy Lifecycle States (drift triggers transitions: active→paused→flattened) |
| `product_requirements.md` | PRIMARY | DR-01 through DR-08 (drift requirement IDs), §2 config schema (`drift.*` section), §3 logging domain tags (`[STRATEGY.EXEC]`) |
| `architecture.md` | PRIMARY | §3 `src/execution/drift.py` file location, §4 Cross-Contamination rules (execution MUST NOT import backtest), §6 DB isolation (live_state vs audit vs registry) |
| `data_pipeline.md` | SECONDARY | §13 Staleness Guard (drift eval only on non-stale data), §15 Daily Strategy Scheduling (drift eval timing for daily strategies) |
| `spec_generation_framework.md` | PRIMARY | §7 canonical pipeline data flow (drift is terminal node), §9 build order (5.3 depends on 4.5 and 3.3) |
| `spec_phase_issues.md` | PRIMARY | #6 regime_context field (resolved here), #12 drawdown config key (boundary clarified), #29 dual dispatch mode (both modes handled) |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution in This Spec |
|---|---|---|---|
| #6 | `regime_context` Field — Type and Schema | **Directly resolved** | Defined as `str \| None` placeholder column in `drift_evaluations` table. Nullable, defaulting to `None`. No logic around it yet — purely a storage placeholder for future market regime classification (DR-08). Stored alongside each drift evaluation record. |
| #12 | Drawdown Config Key — Dual-Layer Model | **Boundary clarified** | Drift monitor operates at the **metric comparison** level (Sharpe, Sortino, drawdown degradation vs OOS baseline). The kill switch (Feature 5.4) operates at the **equity drawdown** level (absolute HWM/session-start breach). Drift's `max_drawdown` metric comparison is distinct from the real-time equity drawdown that triggers KS-04. Config keys are already split: `risk.drawdown_reference` (kill switch), `drift.*` (metric σ thresholds). No overlap or conflict. |
| #29 | Dual Dispatch Mode | **Handled** | Drift evaluates using fill history from `strategy_trades` (populated by both Mode A and Mode B). Evaluation is triggered by EOD schedule and optional intraday timer — both work identically regardless of dispatch mode. Startup catch-up evaluation handles gaps from Mode B's intermittent connection pattern. |

Issues resolved by upstream features (no action needed here):
- #2 (Capital weight binding) — resolved in Feature 5.2
- #4 (Strategy state table) — resolved in Feature 4.5, schema implemented in `state.py`
- #7 (on_fill boundary) — resolved in Feature 4.5
- #15 (DI application context) — resolved as `LiveContext` in Feature 4.1
- #16 (Position sizing → registry) — resolved in Feature 3.3b

---

## Audit & Backlog Cross-Reference

### `audit_notes.md` Entries

| Audit Entry | Impact on This Feature |
|---|---|
| Track C (2026-09-03) — C-01: `src/live/` split into `src/gateway/` + `src/execution/` | Drift module lives at `src/execution/drift.py`, NOT `src/live/drift.py`. All imports use `src.execution`. |
| Track C — C-08: `LiveContext` adopted for Phase 4 | Drift monitor receives `LiveContext` via constructor injection, accessing config, DB paths, and notifier through it. |
| Track C — C-11: Timeframe-proportional computation budgets | Drift evaluation is NOT subject to the per-bar computation budget (it runs on its own schedule, not in the dispatch hot path). However, it must not block the event loop — evaluation runs via `asyncio.to_thread()` for any SQLite-heavy computation. |
| Track C — C-12: `ErrorPolicy`/`IBKR_ERROR_POLICIES` in `src/core/errors.py` | Not directly consumed by drift monitor — drift handles its own evaluation errors (metric computation failures, DB read errors). |
| Track B — B-009: `SignalDict` TypedDict | Not consumed by drift — drift reads fill history, not signal dicts. |

### `review_backlog.md` Open Items

| Backlog Item | Relevance |
|---|---|
| T2: mypy strict mode (371 errors) | Drift module will be authored with full type annotations from the start. Does not block this feature. |
| T3: `research.py` backward-compat re-exports | Not relevant — drift is live-side only. |
| T2: Environment migration Anaconda → uv | Not relevant to drift spec — drift runs in whatever environment is active. |

No open T2 items directly block or are resolved by this feature.

---

## Introduction

The Live Drift Monitor compares a strategy's real-time execution performance against its backtest baseline metrics stored in the Strategy Registry DB. It is the terminal node of the backtesting pipeline — the live-side component that closes the feedback loop between research and production. When a strategy's live performance drifts beyond configurable σ thresholds, the monitor triggers escalating interventions: warning logs, strategy pause, and position flattening.

---

## Glossary

- **Drift_Monitor**: The `DriftMonitor` class in `src/execution/drift.py` that computes live performance metrics and compares them against backtest baselines.
- **Baseline_Metrics**: The OOS (out-of-sample) performance metrics from `strategy_registry.sqlite` for a strategy, retrieved automatically on strategy activation per DR-02.
- **Rolling_Window**: A configurable N-day window (default 30 days) of recent live trades used to compute rolling metrics for comparison against the baseline.
- **Since_Inception_Window**: All live trades from a strategy's first activation to the current evaluation point.
- **Sigma_Threshold**: A configurable multiplier of the baseline metric's standard deviation used to determine escalation tiers.
- **Escalation_Tier**: One of three intervention levels — `warn` (1.5σ default), `pause` (2.0σ default), `flatten` (3.0σ default).
- **Drift_Evaluation**: A single computation cycle that computes all tracked metrics across both windows, compares against baselines, and determines the highest triggered escalation tier.
- **Slippage_Aggregate**: The distribution statistics (mean, median, P95, max, count) of the difference between signal price and fill price across a strategy's trades. Slippage participates in σ-based escalation when included in `escalation_metrics` (not solely an observational metric).
- **State_Persistence**: The `StatePersistence` class in `src/execution/state.py` that manages lifecycle transitions and risk event recording.
- **Metric_Config**: A per-strategy or global configuration entry specifying which metrics to track, which drive escalation, and their individual σ thresholds.
- **Absolute_Threshold**: A hard metric floor/ceiling that triggers escalation regardless of σ comparison (e.g., "pause if live Sharpe < 0.5").

---

## Requirements

### Requirement 1: Baseline Retrieval from Strategy Registry DB

**User Story:** As a live system operator, I want the drift monitor to automatically load each strategy's OOS baseline metrics from the Strategy Registry DB when the strategy is activated, so that I do not need to manually configure baseline values.

#### Acceptance Criteria

1. WHEN a strategy transitions to `active` state, THE Drift_Monitor SHALL query `strategy_registry.sqlite` for the row matching `strategy_name` and extract the structured `oos_metrics` dict from the `metrics_json` column (DR-02). THE Drift_Monitor SHALL NOT block or delay the strategy's activation if the baseline retrieval fails — the strategy proceeds to `active` state regardless, and the Drift_Monitor enters observation-only mode on failure.
2. THE Drift_Monitor SHALL extract at minimum these baseline metrics from the OOS data: `sharpe`, `sortino`, `calmar`, `max_drawdown`, `win_rate`, `profit_factor`, `avg_return_per_trade`, `num_trades`. IF any individual metric key is absent or has a value of `None` within an otherwise valid `oos_metrics` dict, THEN THE Drift_Monitor SHALL skip σ-based escalation for that specific metric, log a `[STRATEGY.EXEC] DEBUG` entry identifying the missing key, and proceed with σ comparison for the remaining available baseline metrics.
3. IF the strategy has no entry in `strategy_registry.sqlite`, THEN THE Drift_Monitor SHALL log a `[STRATEGY.EXEC] WARNING` including the strategy name and operate in observation-only mode (compute and store metrics, but skip σ-based escalation because no baseline exists for comparison).
4. IF the `metrics_json` column is NULL, malformed JSON, or missing the `oos_metrics` top-level key, THEN THE Drift_Monitor SHALL log a `[STRATEGY.EXEC] WARNING` with the strategy name and the specific parse error, and operate in observation-only mode.
5. THE Drift_Monitor SHALL cache baseline metrics in memory per strategy for the duration of the process lifetime. THE Drift_Monitor SHALL NOT re-query the Registry DB on every evaluation cycle. WHEN a strategy transitions back to `active` from any other state (e.g., `paused`, `isolated`, `disabled`), THE Drift_Monitor SHALL re-query the Registry DB and refresh the cached baseline for that strategy, so that any registry updates made between deactivation and reactivation are reflected.
6. THE Drift_Monitor SHALL read from `strategy_registry.sqlite` using a read-only connection opened and closed per query (no persistent connection to the research DB from the live process).

### Requirement 2: Dual-Window Metric Computation

**User Story:** As a live system operator, I want the drift monitor to compute performance metrics over both a rolling window and a since-inception window, so that I can detect both recent deterioration and cumulative drift.

#### Acceptance Criteria

1. THE Drift_Monitor SHALL compute live metrics over two windows per strategy (DR-01):
   - **Rolling window**: all `strategy_trades` rows whose `trade_time` falls within the half-open interval `(now − drift.rolling_window_days calendar days, now]` (default: 30 calendar days).
   - **Since-inception window**: all `strategy_trades` rows from the strategy's `activated_at` timestamp (inclusive) in `strategy_state` to the current evaluation point (inclusive).
2. THE Drift_Monitor SHALL compute exactly these metrics for each window: `sharpe`, `sortino`, `calmar`, `max_drawdown`, `win_rate`, `profit_factor`, `avg_return_per_trade`, `num_trades` — where `num_trades` is the count of `strategy_trades` rows in the window.
3. THE Drift_Monitor SHALL source trade data from the `strategy_trades` table in `live_state.sqlite` (ordered by `trade_time` ascending) and unrealized PnL from the `strategy_positions` table, appending the sum of per-position `unrealized_pnl` as a final synthetic equity-curve point after the last realized trade.
4. IF a strategy has fewer than 2 rows in `strategy_trades` within a window, THEN THE Drift_Monitor SHALL mark that window's metrics as `insufficient_data`, skip σ comparison for that window, and log at `[STRATEGY.EXEC] INFO` including the strategy name and the window type (rolling or since-inception).
5. THE Drift_Monitor SHALL use `decimal.Decimal` for all PnL summation, drawdown computation, and threshold comparisons, converting to `float64` via `to_execution_decimal()` boundary only when passing values to the numpy-based metric functions (tech_constraints.md §1).
6. THE Drift_Monitor SHALL construct equity curves by cumulatively summing `realized_pnl_delta` values (ordered by `trade_time` ascending) from the window's `strategy_trades` rows, using the strategy's `allocated` capital from `CapitalAllocator.get_capital_summary()` at evaluation time as the starting equity value (index 0 of the curve).
7. FOR ALL metric computations requiring annualization, THE Drift_Monitor SHALL derive `bars_per_year` from the `bar_size` field stored in the strategy registry's `metrics_json` metadata using the formula `(390.0 / bar_duration_minutes) × 252`, consistent with the backtest `MetricsCalculator` scaling approach.
8. IF the strategy registry's `metrics_json` does not contain a `bar_size` field, THEN THE Drift_Monitor SHALL fall back to the strategy's `timeframe` property for annualization scaling, and log at `[STRATEGY.EXEC] WARNING` identifying the strategy name and the missing field.
9. THE Drift_Monitor SHALL compute slippage statistics (mean, median, P95, max, count in basis points) over each window's fills using the same rolling/inception boundaries as the trade PnL metrics.

### Requirement 3: Per-Metric σ-Based Escalation

**User Story:** As a live system operator, I want configurable per-metric σ thresholds that independently trigger escalation tiers, so that a single deteriorating metric (e.g., max drawdown worsening) can trigger intervention even if other metrics remain acceptable.

#### Acceptance Criteria

1. THE Drift_Monitor SHALL support three escalation tiers with independently configurable σ thresholds per metric (DR-04):
   - `warn`: default 1.5σ — log `[STRATEGY.EXEC] WARNING`, write to `risk_events` with severity `WARNING`.
   - `pause`: default 2.0σ — trigger `active → paused` lifecycle transition.
   - `flatten`: default 3.0σ — trigger `active → flattened` lifecycle transition (cancel orders + liquidate positions).
2. THE Drift_Monitor SHALL evaluate each tracked metric independently across BOTH the rolling window and the since-inception window. The worst escalation tier triggered by any single metric in any single window determines the escalation action for that evaluation cycle — this is NOT a composite score. IF the rolling window yields `warn` for Sharpe and the since-inception window yields `flatten` for max drawdown in the same evaluation, THEN the `flatten` tier SHALL be triggered.
3. THE Drift_Monitor SHALL support per-strategy metric configuration overriding the global defaults. The configuration hierarchy SHALL be: per-strategy config → global config → hardcoded defaults. IF a per-strategy override contains a metric name not present in `tracked_metrics`, THEN THE Drift_Monitor SHALL raise `ConfigurationError` at startup.
4. THE Drift_Monitor SHALL compute σ deviation for each metric by comparing the live metric value against the baseline OOS metric using the rolling window's own metric variability as the denominator. For metrics where a lower value is worse (Sharpe, Sortino, Calmar, win rate, profit factor), drift σ is `(baseline - live) / rolling_metric_std`, where `rolling_metric_std` is the standard deviation of that metric computed over non-overlapping sub-periods within the rolling window (sub-period length = 5 trading days, minimum 4 sub-periods required). For metrics where a higher absolute value is worse (max drawdown), the same σ formula applies: `(abs(live) - abs(baseline)) / rolling_metric_std`. IF `rolling_metric_std` is zero, NaN, or the rolling window has fewer than 4 sub-periods, THEN σ comparison SHALL be skipped for that metric and only absolute thresholds (criterion 5) SHALL apply. For slippage (where a higher value is worse), drift σ is `(live_slippage - baseline_slippage) / rolling_slippage_std`, where `baseline_slippage` is sourced from `config.yaml → backtest.default_slippage_bps` (default 2 bps) rather than from the Strategy Registry DB.
5. THE Drift_Monitor SHALL support absolute value thresholds alongside σ-based thresholds, configurable per escalation tier per metric (e.g., `absolute_thresholds.sharpe.pause: 0.5` means pause if live Sharpe drops below 0.5). Each metric may have up to three absolute thresholds — one per tier (`warn`, `pause`, `flatten`). Whichever threshold — σ or absolute — is breached first at the highest tier triggers the escalation.
6. WHEN a `pause` escalation is triggered, THE Drift_Monitor SHALL call `StatePersistence.transition_state(strategy_name, "paused", reason="drift_pause_<metric>_<sigma_value>")`, where `<metric>` is the name of the worst metric (e.g., `sharpe`) and `<sigma_value>` is the computed σ deviation rounded to 2 decimal places (e.g., `drift_pause_sharpe_2.31`). IF the breach was triggered by an absolute threshold rather than σ, THE reason string SHALL use the format `drift_pause_<metric>_abs_<live_value>`.
7. WHEN a `flatten` escalation is triggered, THE Drift_Monitor SHALL call `StatePersistence.transition_state(strategy_name, "flattened", reason="drift_flatten_<metric>_<sigma_value>")` using the same formatting rules as criterion 6, and request position liquidation by calling `ExecutionManager.flatten_position()` for each open position held by the affected strategy in the virtual ledger.
8. IF the strategy is already in `paused`, `isolated`, `disabled`, or `flattened` state when a drift evaluation determines an escalation action, THEN THE Drift_Monitor SHALL log `[STRATEGY.EXEC] INFO` with the computed escalation tier and skip the lifecycle transition — it SHALL NOT attempt the transition or raise an error.

### Requirement 4: Slippage Aggregate Tracking

**User Story:** As a live system operator, I want the drift monitor to track the distribution of execution slippage, so that I can detect systematic execution degradation.

#### Acceptance Criteria

1. WHEN a fill event is received, THE Drift_Monitor SHALL compute slippage for that fill as: `slippage_bps = abs(fill_price - signal_price) / signal_price * 10000`, where `signal_price` is the bar close price at signal generation time, and `fill_price` is the confirmed fill price from the broker `orderStatus` callback (DR-03).
2. THE Drift_Monitor SHALL maintain per-strategy slippage distribution statistics over the configured rolling window (`drift.rolling_window_days`, default 30 days): mean, median, P95 (95th percentile), max, and count, where count is the number of fills included in the current window.
3. IF fewer than 5 fills exist in the rolling window for a given strategy, THEN THE Drift_Monitor SHALL skip slippage σ comparison for that strategy (absolute thresholds still apply if configured) and log a `[STRATEGY.EXEC] DEBUG` message indicating insufficient slippage sample size.
4. THE Drift_Monitor SHALL use the mean slippage in basis points as the default scalar for σ comparison against the baseline slippage value sourced from `config.yaml → backtest.default_slippage_bps` (default 2 bps).
5. WHERE `drift.slippage_scalar` is configured as `"median"`, THE Drift_Monitor SHALL use the median slippage instead of mean for the σ comparison scalar; IF `drift.slippage_scalar` contains a value other than `"mean"` or `"median"`, THEN THE Drift_Monitor SHALL raise a `ConfigurationError` at startup.
6. WHEN a drift evaluation is performed at end-of-session, THE Drift_Monitor SHALL include in the evaluation record: the current mean, median, P95, max, and fill count for each active strategy, persisted to the `drift_evaluations` table for dashboard display and forensic analysis (DR-06).
7. IF `signal_price` is zero or negative for a fill event, THEN THE Drift_Monitor SHALL skip the slippage computation for that fill, log a `[STRATEGY.EXEC] WARNING` with the strategy name, symbol, and invalid signal price value, and exclude the fill from distribution statistics.

### Requirement 5: End-of-Session Evaluation (Mandatory)

**User Story:** As a live system operator, I want the drift monitor to perform a mandatory evaluation at the end of every trading session, so that daily drift assessment is guaranteed.

#### Acceptance Criteria

1. THE Drift_Monitor SHALL perform a mandatory evaluation at end-of-session for every strategy whose lifecycle state is `active` at the time of evaluation trigger (DR-05).
2. THE Drift_Monitor SHALL determine "end-of-session" from the contract's `tradingHours` field in `ContractDetails` (cached at startup), defaulting to 16:00 US/Eastern converted to UTC for US equity markets. WHEN the exchange publishes an early close session (e.g., 13:00 US/Eastern), THE Drift_Monitor SHALL use the early close time as the session end.
3. THE Drift_Monitor SHALL schedule the EOD evaluation as an asyncio task that fires after the last bar close of the session, waiting a fixed grace period of 30 seconds for any pending fill callbacks to arrive before beginning evaluation. IF the 30-second grace period expires, THEN THE Drift_Monitor SHALL proceed with evaluation using the fill data available at that point.
4. WHEN the EOD evaluation completes, THE Drift_Monitor SHALL write a `drift_evaluation` event to the `risk_events` table in `audit.sqlite` (DR-06) and a detailed record to the `drift_evaluations` table in `audit.sqlite`.
5. THE Drift_Monitor SHALL evaluate ALL active strategies in a single EOD pass — not just strategies that generated signals that day. Strategies SHALL be evaluated sequentially in alphabetical order by `strategy.name`.
6. IF the live process starts after the current session's close time and no EOD evaluation has been recorded for the current trading day, THEN THE Drift_Monitor SHALL delegate to the startup catch-up evaluation (Requirement 8) rather than triggering an immediate EOD pass.
7. IF the live process starts after the current session's close time AND an EOD evaluation for the current trading day already exists in the `drift_evaluations` table, THEN THE Drift_Monitor SHALL skip both the immediate EOD pass and the startup catch-up evaluation for that trading day — logging at `[STRATEGY.EXEC] DEBUG` that the current day's evaluation is already recorded.

### Requirement 6: Optional Intraday Periodic Evaluation

**User Story:** As a live system operator, I want the option to configure periodic intraday drift evaluations, so that I can detect drift earlier than end-of-day for latency-sensitive strategies.

#### Acceptance Criteria

1. WHERE `drift.intraday_evaluation_interval_minutes` is set to an integer between 1 and 480 (inclusive), THE Drift_Monitor SHALL run evaluations at the configured interval during RTH (Regular Trading Hours). IF a value outside the range 0–480 is provided, THEN THE Drift_Monitor SHALL raise a `ConfigurationError` at startup.
2. WHERE `drift.intraday_evaluation_interval_minutes` is `0` (default), THE Drift_Monitor SHALL perform only the mandatory EOD evaluation.
3. THE Drift_Monitor SHALL apply the same escalation tiers (warn/pause/flatten) for intraday evaluations as for EOD evaluations.
4. THE Drift_Monitor SHALL compute metrics identically for intraday and EOD evaluations — same rolling window, same fill/PnL history, same σ comparison logic.
5. THE Drift_Monitor SHALL skip an intraday evaluation cycle for a strategy that has zero new closed trades since the most recent completed evaluation of any type (EOD or intraday) for that strategy — logging the skip at `[STRATEGY.EXEC] DEBUG` with the strategy name and time since last evaluation.
6. THE Drift_Monitor SHALL start the intraday timer aligned to the RTH open boundary and cancel it at RTH close. WHEN a new RTH session begins, THE Drift_Monitor SHALL reset and restart the timer from the session open. The timer SHALL NOT fire during non-RTH hours.

### Requirement 7: Drift Event Persistence and Audit Trail

**User Story:** As a live system operator, I want all drift evaluation results and escalation events recorded for forensic analysis, so that I can review historical drift patterns and escalation decisions.

#### Acceptance Criteria

1. THE Drift_Monitor SHALL write a record to a `drift_evaluations` table in `audit.sqlite` on every evaluation cycle — both EOD and intraday (DR-06). WHEN an evaluation computes both rolling-window and since-inception metrics, THE Drift_Monitor SHALL write one record per window type per strategy (2 records per strategy per evaluation cycle when both windows have sufficient data, 1 record when only one window qualifies).
2. THE Drift_Monitor SHALL include in each `drift_evaluations` record: strategy name, evaluation timestamp (UTC), evaluation type (`"eod"` or `"intraday"`), window type (`"rolling"` or `"inception"`), all computed metric values (as defined by `drift.tracked_metrics`), all corresponding baseline metric values, all σ deviation values, the triggered escalation tier (`"warn"`, `"pause"`, `"flatten"`, or `"none"`), the worst-drifting metric name and its σ deviation value, slippage statistics (mean, median, P95, max, count), and the `regime_context` placeholder as a nullable string column defaulting to `None` (DR-08).
3. WHEN an escalation reaches `warn` or higher, THE Drift_Monitor SHALL write a `drift_escalation` event to the existing `risk_events` table in `live_state.sqlite` with the severity set explicitly by the drift monitor: `"WARNING"` for `warn` tier, `"HIGH"` for `pause` tier, or `"CRITICAL"` for `flatten` tier. THE Drift_Monitor SHALL use the strategy name as the `strategy_name` field, a sentinel value of `"*"` as the `symbol` field (since drift evaluation is per-strategy, not per-symbol), and include the worst-drifting metric name and its σ deviation in the `reason` field.
4. IF a `drift_evaluations` or `risk_events` INSERT fails (e.g., disk full, DB locked), THEN THE Drift_Monitor SHALL log `[STRATEGY.EXEC] WARNING` with the exception details once, SHALL NOT retry the write, and SHALL NOT prevent the escalation action (warn/pause/flatten) from proceeding — trading safety takes precedence over audit completeness.
5. THE Drift_Monitor SHALL persist the `last_evaluation_at` timestamp per strategy by deriving it from `MAX(evaluation_timestamp)` in the `drift_evaluations` table filtered by strategy name — no separate persistence mechanism is required. WHEN no `drift_evaluations` rows exist for a strategy (first activation or audit DB recreated), THE Drift_Monitor SHALL treat `last_evaluation_at` as `None`.
6. IF `last_evaluation_at` is `None` for a strategy (no prior evaluation record exists), THEN THE Drift_Monitor SHALL treat the strategy as requiring immediate catch-up evaluation on startup, using all available fill history from `strategy_trades` in `live_state.sqlite`.

### Requirement 8: Startup Catch-Up Evaluation

**User Story:** As a live system operator, I want the drift monitor to detect evaluation gaps on startup and perform catch-up evaluation, so that drift is not missed during system downtime.

#### Acceptance Criteria

1. WHEN the live process starts and boot reconciliation (SR-01 position and order reconciliation) completes successfully, THE Drift_Monitor SHALL query the `drift_evaluations` table in `audit.sqlite` for each active strategy's `MAX(evaluation_timestamp)` to determine the `last_evaluation_at` value.
2. IF the time since the last EOD evaluation exceeds 1 calendar day (i.e., at least one full trading session has elapsed since the last evaluation — accounting for weekends and market holidays by checking whether a trading session occurred in the gap), THEN THE Drift_Monitor SHALL run a catch-up evaluation using the fill history from `strategy_trades` accumulated since the `last_evaluation_at` timestamp. IF `drift.intraday_evaluation_interval_minutes` is set to a positive integer AND the gap since the last intraday evaluation exceeds that configured interval, THEN THE Drift_Monitor SHALL also run an intraday catch-up evaluation.
3. THE Drift_Monitor SHALL feed catch-up evaluation results into the same escalation ladder as normal evaluations — a catch-up that detects a σ deviation at or above the `flatten` threshold SHALL trigger the flatten action, identical to a real-time evaluation.
4. THE Drift_Monitor SHALL log each catch-up evaluation at `[STRATEGY.EXEC] INFO` including the strategy name, the gap duration in hours, and the number of trades evaluated during the catch-up window.
5. IF the `drift_evaluations` table is empty or unreadable for a strategy (first activation, audit DB recreated, or read error), THEN THE Drift_Monitor SHALL log `[STRATEGY.EXEC] INFO` indicating no prior evaluation found and SHALL run a catch-up evaluation using all available fill history from `strategy_trades`, applying the same escalation logic as a normal evaluation.

### Requirement 9: Dashboard Data Contract

**User Story:** As a live system operator, I want the drift monitor to expose a data API for the dashboard, so that Feature 6.2 can display real-time drift status.

#### Acceptance Criteria

1. THE Drift_Monitor SHALL expose a public method accepting a `strategy_name: str` and returning the current drift state for that strategy as a frozen dataclass containing: the latest evaluation record (all computed metric values, all σ deviations, the triggered escalation tier or `none`, the worst metric name and value), the current escalation tier (`"none"` | `"warn"` | `"pause"` | `"flatten"`), baseline metrics dict, rolling-window metrics dict, inception-window metrics dict, slippage statistics (mean, median, P95, max, count — matching Requirement 4 AC-2), and the `last_evaluation_at` UTC timestamp.
2. IF the requested `strategy_name` has no drift state (never evaluated or not registered), THEN THE Drift_Monitor SHALL return `None` rather than raising an exception.
3. THE Drift_Monitor SHALL expose a method returning aggregate drift state across all strategies as a frozen dataclass containing: a dict mapping each escalation tier (`"none"`, `"warn"`, `"pause"`, `"flatten"`) to its integer count, and a list of strategy names currently in each of `warn`, `pause`, and `flatten` tiers.
4. THE Drift_Monitor SHALL expose a method accepting `strategy_name: str`, `limit: int` (default 100, range 1 to 10000), and `offset: int` (default 0, minimum 0) and returning historical drift evaluation records from the `drift_evaluations` table ordered by `evaluation_timestamp DESC`, consistent with the existing `StatePersistence.get_risk_events()` pagination pattern.
5. THE Drift_Monitor SHALL return all data from dashboard-facing methods as plain Python dicts or frozen dataclasses — not Pydantic models — to avoid coupling the dashboard to drift's validation layer.

### Requirement 10: Configuration Schema Extensions

**User Story:** As a live system operator, I want to configure drift monitoring behavior via `config.yaml`, so that thresholds and evaluation frequency are tunable without code changes.

#### Acceptance Criteria

1. THE Drift_Monitor SHALL read its configuration from `config.yaml → drift.*` validated via the existing `DriftConfig` Pydantic model.
2. THE Drift_Monitor SHALL support these additional config fields beyond the existing `DriftConfig`, with types, defaults, and constraints as specified:
   - `intraday_evaluation_interval_minutes: int` (default `0`, minimum `0`, maximum `480`; `0` = disabled, positive values = interval in minutes during RTH)
   - `escalation_metrics: list[str]` (default `["sharpe", "max_drawdown"]` — which metrics drive escalation; each entry MUST be one of the 9 valid metric names: `sharpe`, `sortino`, `calmar`, `max_drawdown`, `win_rate`, `profit_factor`, `avg_return_per_trade`, `num_trades`, `slippage`)
   - `tracked_metrics: list[str]` (default all 9: `["sharpe", "sortino", "calmar", "max_drawdown", "win_rate", "profit_factor", "avg_return_per_trade", "num_trades", "slippage"]`; each entry MUST be one of the same 9 valid metric names)
   - `absolute_thresholds: dict[str, dict[str, float]]` (default empty; outer key = metric name from `tracked_metrics`; inner dict keys are `floor` and/or `ceiling`, both optional; e.g., `{"sharpe": {"floor": 0.5}}` means "escalate if live Sharpe drops below 0.5")
   - `per_strategy_overrides: dict[str, dict]` (default empty; outer key = strategy name; inner dict may contain any of: `sigma_warn`, `sigma_pause`, `sigma_flatten`, `escalation_metrics`, `tracked_metrics`, `absolute_thresholds` — same types and constraints as the global equivalents)
   - `slippage_scalar: str` (default `"mean"`, MUST be one of `"mean"` | `"median"`; `ConfigurationError` if any other value)
3. THE Drift_Monitor SHALL validate that `escalation_metrics` is a non-empty subset of `tracked_metrics` at startup — `ConfigurationError` if `escalation_metrics` contains a name not present in `tracked_metrics` or if `escalation_metrics` is empty.
4. THE Drift_Monitor SHALL validate that σ thresholds are strictly ordered: `sigma_warn < sigma_pause < sigma_flatten` — `ConfigurationError` if not. This validation SHALL apply to both global thresholds and each entry in `per_strategy_overrides` that specifies any σ value, using the global default for any σ level not overridden by the per-strategy entry.
5. IF `absolute_thresholds` references a metric name not present in `tracked_metrics`, THEN THE Drift_Monitor SHALL raise `ConfigurationError` at startup.

### Requirement 11: Cross-Contamination Compliance

**User Story:** As a system architect, I want the drift monitor to compute metrics self-contained without importing from `src/backtest/`, so that the cross-contamination boundary is maintained.

#### Acceptance Criteria

1. THE Drift_Monitor SHALL NOT contain any `import` statement referencing `src.backtest` or any sub-module thereof (architecture.md §4 — `src/execution/` MUST NOT import from `src/backtest/`). This constraint is enforced at CI by the `import-linter` contract `"execution must not import backtest"` in `pyproject.toml`.
2. THE Drift_Monitor SHALL implement its own lightweight metric computation functions — Sharpe ratio, Sortino ratio, Calmar ratio, max drawdown, win rate, profit factor, average trade PnL, and slippage mean — as standalone pure functions accepting `numpy.float64` arrays and returning `float`. These 8 functions are a semantic subset of the 20+ functions in `src/backtest/metrics.py` but independently implemented with no shared code, to respect the import boundary.
3. THE Drift_Monitor SHALL use `numpy.float64` arrays for all indicator-layer metric computation (equity curve construction, return series derivation, ratio calculations) and `decimal.Decimal` for all PnL summation, drawdown threshold comparisons, and any arithmetic that feeds into escalation tier decisions — matching the hybrid-split model (tech_constraints.md §1). The boundary between layers SHALL route through `to_execution_decimal()` in `src/core/precision.py` for every `float64` → `Decimal` conversion.

### Requirement 12: Lifecycle Integration

**User Story:** As a live system operator, I want the drift monitor to integrate with the existing strategy lifecycle state machine, so that drift-triggered transitions follow the same rules and audit trail as other lifecycle events.

#### Acceptance Criteria

1. THE Drift_Monitor SHALL trigger lifecycle transitions exclusively through `StatePersistence.transition_state(strategy_name, to_state, reason=...)` — never by directly executing SQL against the `strategy_state` table or mutating in-memory state outside that method.
2. WHEN requesting a `flatten` escalation, THE Drift_Monitor SHALL first cancel all open orders for the affected strategy via the dispatcher's order cancellation path, then call `ExecutionManager.flatten_position()` for each open position held by that strategy in the virtual ledger, and finally transition the strategy to `"flattened"` state — completing the full sequence within 5 seconds. IF any step raises an exception, THE Drift_Monitor SHALL log `[STRATEGY.EXEC] ERROR` with the failed step, continue executing remaining steps, and still attempt the state transition.
3. WHEN the Drift_Monitor evaluates a strategy whose current lifecycle state (as returned by `StatePersistence.get_state()`) is any of `paused`, `isolated`, `disabled`, or `flattened`, THE Drift_Monitor SHALL skip escalation actions for that strategy — it SHALL still compute and record metrics for audit purposes but SHALL NOT call `transition_state()`.
4. THE Drift_Monitor SHALL log all escalation actions at domain tag `[STRATEGY.EXEC]` with severity mapped to the escalation tier: `WARNING` for `warn`, `WARNING` for `pause`, and `CRITICAL` for `flatten`. Each log message SHALL include the strategy name, the triggering metric name, the metric's σ deviation or absolute threshold value, and the escalation tier applied.
5. IF `StatePersistence.transition_state()` raises `StateTransitionError` during any escalation action (warn, pause, or flatten), THEN THE Drift_Monitor SHALL catch the exception, log `[STRATEGY.EXEC] INFO` indicating the transition was already handled by another component, and SHALL NOT retry the transition.

---

## Non-Functional Requirements

### NFR-1: Performance

THE Drift_Monitor SHALL complete a single strategy evaluation (both windows, all metrics) within 50ms for strategies with up to 1000 trades. Metric computation uses numpy float64 arrays; the evaluation MUST NOT block the asyncio event loop for more than 5ms — offload heavy computation via `asyncio.to_thread()` if the trade count exceeds a configurable threshold.

### NFR-2: Thread Safety

THE Drift_Monitor SHALL run entirely within the main asyncio event loop thread. SQLite reads from `strategy_trades` and `strategy_positions` are synchronous single-statement queries (< 5ms), acceptable in the asyncio thread. Heavier operations (catch-up evaluation with large trade sets) SHALL use `asyncio.to_thread()`.

### NFR-3: Fault Tolerance

IF any drift evaluation raises an unexpected exception, THE Drift_Monitor SHALL log `[STRATEGY.EXEC] ERROR` with the full traceback, skip that strategy's evaluation for the current cycle, and continue evaluating remaining strategies. A single strategy's evaluation failure SHALL NOT halt drift monitoring for other strategies.

### NFR-4: Dual-Process Isolation

THE Drift_Monitor SHALL support dual-process deployment (live + paper) with fully isolated state. All DB paths are parameterized via `LiveContext`. A drift escalation in the paper process SHALL NOT affect the live process.

### NFR-5: Test Coverage

THE Drift_Monitor's metric computation, escalation logic, and lifecycle transition paths SHALL achieve 100% test coverage (critical path per tech_constraints.md §5). All tests run without any live connection or external dependencies.

---

## Edge Cases & Failure Modes

### EC-1: Strategy with Zero Trades
A strategy activated but with zero fills has no trade data to evaluate. The drift monitor operates in observation-only mode, logs `[STRATEGY.EXEC] INFO` "no trades for drift evaluation", and skips σ comparison. The dashboard shows "awaiting first trade" status.

### EC-2: Strategy Registry DB Unavailable
If `strategy_registry.sqlite` is missing, locked, or corrupt at strategy activation time, the drift monitor logs `[STRATEGY.EXEC] WARNING`, enters observation-only mode (no baseline to compare against), and continues. It does NOT crash or prevent strategy activation.

### EC-3: Baseline Metric is Zero or NaN
If a baseline metric is `0.0` or `NaN` (e.g., `calmar = NaN` because max drawdown was 0), σ comparison is undefined for that metric. The drift monitor skips that metric's σ comparison, logs `[STRATEGY.EXEC] DEBUG`, and evaluates remaining metrics. Absolute thresholds still apply.

### EC-4: Audit DB Write Failure
If the `drift_evaluations` or `risk_events` INSERT fails (e.g., disk full, DB locked), the escalation action (warn/pause/flatten) still proceeds. The write failure is logged at `[STRATEGY.EXEC] WARNING`. Trading safety takes precedence over audit completeness.

### EC-5: Concurrent Lifecycle Transition
If another component (e.g., `ComputationBudgetEnforcer`, operator action) transitions a strategy to `paused` or `disabled` between the drift evaluation and the drift-triggered transition, `StatePersistence.transition_state()` raises `StateTransitionError`. The drift monitor catches this, logs `[STRATEGY.EXEC] INFO` "transition already handled", and does not retry.

### EC-6: Process Crash During Evaluation
If the process crashes mid-evaluation, no `drift_evaluations` record is written (it's written after completion). On restart, catch-up evaluation detects the gap and re-evaluates. No drift data is lost permanently — at worst, one evaluation cycle is skipped.

### EC-7: Rolling Window Spans Across a Gap
If the 30-day rolling window includes a period where the system was down (no trades), the drift monitor uses whatever trades exist within the calendar window. It does not attempt to interpolate missing days. If this results in `insufficient_data` (< 2 trades), the window is marked as such.

### EC-8: Daily Strategy Evaluation Timing
Daily strategies wake at 15:50 ET and may not have fills processed before the EOD evaluation at 16:00 ET. The drift monitor waits for pending fill callbacks (configurable grace period, default 30 seconds after market close) before running the EOD pass.

### EC-9: Strategy Deactivated Mid-Session
If a strategy transitions to `paused`, `disabled`, or `flattened` during the session (by any trigger), the EOD evaluation still runs for that strategy — producing a final record. The drift monitor does not skip deactivated strategies in the EOD pass; it logs their current state.

### EC-10: Multiple Metrics Breach Different Tiers Simultaneously
If Sharpe breaches `warn` (1.5σ) and max drawdown breaches `flatten` (3.0σ) in the same evaluation, the worst tier wins — `flatten` is triggered. The evaluation record captures all metric deviations, not just the winning one.

---

## Acceptance Criteria Summary (Binary Pass/Fail)

| ID | Criterion | Traces To |
|---|---|---|
| AC-01 | Baseline metrics automatically loaded from `strategy_registry.sqlite` on strategy activation with zero manual configuration | Req 1 |
| AC-02 | Rolling (30-day) and since-inception windows both computed on every evaluation | Req 2 |
| AC-03 | Each metric evaluated independently; worst metric determines escalation tier | Req 3 |
| AC-04 | `warn` (1.5σ default) logs WARNING + writes risk_event; `pause` (2.0σ) triggers lifecycle transition to paused; `flatten` (3.0σ) triggers flattened + liquidation | Req 3 |
| AC-05 | Absolute thresholds trigger escalation regardless of σ comparison | Req 3 |
| AC-06 | Slippage distribution (mean, median, P95, max, count) tracked per strategy | Req 4 |
| AC-07 | Mandatory EOD evaluation runs for all active strategies at session close | Req 5 |
| AC-08 | Intraday evaluation runs at configured interval when `intraday_evaluation_interval_minutes > 0` | Req 6 |
| AC-09 | All evaluation results persisted to `drift_evaluations` table in audit.sqlite | Req 7 |
| AC-10 | Startup catch-up evaluation runs when gap exceeds configured frequency | Req 8 |
| AC-11 | Dashboard data methods return current drift state, historical records, and aggregate status | Req 9 |
| AC-12 | Config extensions validated at startup (escalation_metrics ⊆ tracked_metrics, σ ordering) | Req 10 |
| AC-13 | Zero imports from `src/backtest/` — self-contained metric computation | Req 11 |
| AC-14 | Lifecycle transitions via `StatePersistence.transition_state()` only — with full audit trail | Req 12 |
| AC-15 | `StateTransitionError` caught without retry on any `transition_state()` call during escalation | Req 12 |
| AC-16 | `regime_context` stored as nullable `str` in every evaluation record (DR-08 placeholder) | Req 7 |
| AC-17 | `decimal.Decimal` used for all PnL summation and threshold comparisons | Req 2, Req 3 |
| AC-18 | Observation-only mode when baseline is absent — no σ comparison, metrics still computed and stored | Req 1 |
| AC-19 | Single strategy evaluation failure does not halt drift monitoring for other strategies | NFR-3 |
| AC-20 | FOR ALL metric functions: input equity curve arrays produce identical output on repeated calls with the same data (determinism) | Req 11 |
| AC-21 | Round-trip property: metrics computed by drift monitor on synthetic equity curves match expected analytical results within `1e-10` relative tolerance | Req 11 |
| AC-22 | Startup skips EOD and catch-up evaluation when current trading day's EOD evaluation already exists | Req 5 |
| AC-23 | Audit DB write failures logged once without retry; escalation action still proceeds | Req 7 |

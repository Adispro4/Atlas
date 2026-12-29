# Requirements Document

## Introduction

Strategy Dispatcher & Computation Budget (Feature 5.1). This feature introduces the `StrategyDispatcher` — the central orchestration class that manages all active strategies within an `asyncio.TaskGroup` in the live process. It wraps every `generate_signals()` invocation with timing measurement, Pydantic validation, warmup gating, and error handling. The dispatcher supports dual dispatch modes: Mode A (tick-based via FeedManager for continuous server deployment) and Mode B (historical-wake via `reqHistoricalData` for personal-PC end-of-day workflows). It enforces timeframe-proportional computation budgets with a dual timing mechanism (`perf_counter_ns` for escalation + `asyncio.wait_for` as a hard safety net), implements surgical strategy isolation on failure (without halting other strategies), and integrates signal freshness windows, no-fly zone enforcement, and kill switch monitoring. The dispatcher lives in `src/execution/dispatcher.py` and depends on Features 1.2 (BaseStrategy), 4.3 (FeedManager), and 4.4 (ExecutionManager).

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `tech_constraints.md` | PRIMARY | §1 Decimal money path (PnL boundary), §2 janus thread bridge + `asyncio.TaskGroup` + `asyncio.wait_for()`, §3 import denylist, §5 critical path 100% coverage, §6 error handling (no bare `except Exception` in live path — scoped exception for isolation), §9 consolidated prohibitions (no halting entire process for single strategy failure, no forwarding late signals) |
| `execution_live.md` | PRIMARY | §2 strategy isolation & recovery (pause→cancel→remove→log→notify, 3rd isolation → disabled), §3 kill switch (halt all signals when active), §4 signal freshness windows + no-fly zones + price cap guard, §9 10-gate risk matrix (dispatcher feeds signals to EM which evaluates gates), §14 alerting integration (CRITICAL for disable, HIGH for isolation) |
| `contracts.md` | PRIMARY | §2 BaseStrategy interface + `generate_signals()` purity, §4 signal contract (`SignalOutput`), §5 Pydantic validation boundaries, §7 determinism verification, §11 computation time budget (timeframe-proportional table), §12 boot reconciliation (dispatcher blocked until complete), §13 strategy lifecycle states |
| `data_pipeline.md` | PRIMARY | §7 live cache tick-to-bar construction (Mode A data source), §9 MTF aggregation (fold logic reuse for Mode B), §10 bar completeness + placeholder generation (closed bars only), §12 lookahead prevention, §13 staleness guard, §15 daily strategy scheduling (15:50 ET wake, 15:55 ET deadline) |
| `architecture.md` | PRIMARY | §1 dual-process live/paper + `src/gateway/` ↔ `src/execution/` split, §3 module responsibilities (dispatcher lives in `src/execution/`), §4 cross-contamination DAG (`src/execution/` cannot import `src/backtest/`), §9 `__all__` exports |
| `product_requirements.md` | SECONDARY | §4 requirement IDs (RM-06 computation budget, SL-01–SL-04 lifecycle, GW-06 consumer registration), §6 build order (5.1 depends on 1.2 ✅, 4.3 ✅, 4.4 ✅) |
| `spec_generation_framework.md` | SECONDARY | §5 MTF/risk checklists, §5a mock-first testing, §6 anti-overengineering, §9 build order + §9a forward-compatibility |

---

## Spec Phase Issues Cross-Reference

| Issue | Resolution Status | How Resolved |
|---|---|---|
| **#1** `on_bar()` dispatch hooks (P0) | **RESOLVED** | `StrategyDispatcher` hosts `_dispatch_bar()`. Wraps `generate_signals()` with `time.perf_counter_ns()` measurement, `asyncio.wait_for()` hard kill, `SignalOutput` Pydantic validation, warmup gating, and error handling. See Requirements 1–4. |
| **#2** Capital weight binding (P0) | **INTERFACE AWARENESS** | Dispatcher's activation path validates that `strategy.name` exists in `capital.strategy_weights` (fail-fast). Full capital allocation deferred to Feature 5.2. See Requirement 5 AC-5.6. |
| **#7** `on_fill()` boundary (P1) | **RESOLVED** | Informational only. `ExecutionManager` calls `strategy.on_fill()` via `_strategy_registry` dict populated by the dispatcher on activation. Strategy receives a typed dict, cannot return instructions. See Requirement 12. |
| **#14** Dual timing mechanism (P1) | **RESOLVED** | `perf_counter_ns()` for escalation state machine + `asyncio.wait_for(budget_ms * 2 / 1000)` as hard safety net. Codified in Requirement 3 AC-3.1 through AC-3.8. |
| **#20** Universe/factor strategy (P1) | **GUARD RAIL** | Dispatcher does NOT hardcode tick-based dispatch as the only mode. Historical-wake mode + scheduled-wake pattern accommodates future Phase 8 universe strategies. No premature universe abstractions introduced. See Requirement 6 and forward-compatibility notes. |
| **#29** Dual dispatch mode (P0) | **RESOLVED** | Both Mode A (tick-based via FeedManager) and Mode B (historical-wake via `reqHistoricalData`) implemented. Config key `execution.dispatch_mode`, per-strategy overrides, automatic daily fallback. See Requirements 6–8, 13–14. |

### Issues Evaluated and Not Applicable

| Issue | Why N/A |
|---|---|
| #3 Rate limiter params | Already resolved in Feature 4.2. Dispatcher uses the existing rate limiter via EM. |
| #4 Strategy state table | Already resolved in Feature 4.5. `strategy_state` table and `transition_state()` exist. |
| #5 Synthetic flag | Already resolved in Track C. `FeedManager.get_bar_window()` returns DataFrame with `synthetic` column. Strategy can optionally access it. |
| #8 Gap-fill ordering | Already resolved in Feature 4.3. `GapFillCoordinator` handles reconnection gap-fill. |
| #9 Multi-strategy netting | Already resolved in Feature 4.6. Boot reconciliation handles algebraic sum. |
| #13 Lock in ID dispensers | Already resolved in Feature 4.2. `threading.Lock` exception documented. |
| #15 DI application context | Already resolved via `LiveContext`. Dispatcher receives it via constructor. |
| #28 CLI extraction | Already resolved in Feature 4.1. `src/cli/` exists. |

---

## Audit & Backlog Cross-Reference

### audit_notes.md Relevant Items
- **Track C (2026-09-03)**: `src/live/` split into `src/gateway/` + `src/execution/`. The dispatcher MUST live in `src/execution/` per the new package structure. `LiveContext` adopted as the shared infrastructure container.
- **Track C (C-11)**: Timeframe-proportional computation budgets with safety validator in `StrategyConfig`. The dispatcher consumes these budgets directly from config.
- **Track C (C-09)**: Kill switch `call_soon_threadsafe` scoped exception. Dispatcher monitors `kill_switch_event` (asyncio.Event) — does not use `call_soon_threadsafe`.
- **Track B (B-009)**: `SignalDict` TypedDict + `SignalOutput` union return type. Dispatcher validates via `SignalOutput.model_validate()`.

### review_backlog.md Relevant Items
- **T2 (Feature 4.1)**: Gateway heartbeat/reconnection wiring — RESOLVED. Dispatcher can rely on active heartbeat monitoring from gateway.
- **T2 (Track A/B)**: mypy strict mode — 371 errors. Not blocking. Dispatcher should have clean type annotations for future mypy compliance.
- **T3 (Feature 4.1)**: `_enqueue_kill_signal()` uses deprecated `asyncio.get_event_loop()`. Not blocking for dispatcher. Kill switch event is an `asyncio.Event`, not dependent on that path.
- **Friction log (2026-09-09, Feature 4.5)**: Bare `except Exception` tension for non-critical audit writes. The dispatcher's isolation protocol MUST catch `Exception` in `generate_signals()` wrapping for strategy isolation — this is a scoped, logged exception documented as acceptable for the isolation boundary (execution_live.md §2 mandates "unhandled exception in `generate_signals()` → isolation").

---

## Glossary

- **Dispatcher**: The `StrategyDispatcher` class that orchestrates strategy lifecycle, bar delivery, signal generation invocation, and signal submission to the execution manager.
- **Computation_Budget_Enforcer**: The `ComputationBudgetEnforcer` class that measures `generate_signals()` execution time and enforces the escalation state machine (warn → disable).
- **Mode_A**: Tick-based dispatch. FeedManager streams completed bars via `asyncio.Queue` consumer queues. Continuous TWS connection during RTH.
- **Mode_B**: Historical-wake dispatch. Dispatcher polls `reqHistoricalData` at bar boundaries to fetch completed bars on demand. No persistent market data subscription.
- **Signal_Freshness_Window**: The maximum elapsed time after a bar close during which a signal from that bar is considered valid for execution. Timeframe-proportional per execution_live.md §4.
- **No_Fly_Zone**: A time window during which new entry orders for certain timeframes are blocked. Session close (15:55–16:00 ET) blocks 1-min through 4-hour entries. Daily strategies are exempt.
- **Isolation_Protocol**: The atomic sequence (pause → cancel → remove → log → notify) that surgically removes a failing strategy from dispatch without affecting other strategies.
- **Kill_Switch_Event**: An `asyncio.Event` instance shared across the live process. When set, all signal processing halts immediately.
- **Strategy_State_Table**: The `strategy_state` table in `live_state.sqlite` tracking each strategy's lifecycle state (active/paused/isolated/disabled/flattened).
- **Virtual_Ledger**: The in-memory `VirtualLedger` in `ExecutionManager` tracking per-strategy positions. Updated on confirmed fills only.

---

## Requirements

### Requirement 1: StrategyDispatcher Class — Hosting and Lifecycle Orchestration

**User Story:** As an operator, I want a single orchestration class that manages all active strategies within an `asyncio.TaskGroup`, so that strategies run concurrently with structured error handling and clean shutdown.

#### Acceptance Criteria

1. THE Dispatcher SHALL host all active strategy dispatch loops as independent `asyncio.Task` instances within an `asyncio.TaskGroup` (tech_constraints.md §2).
2. WHEN a strategy task raises an unhandled exception, THE Dispatcher SHALL catch the exception within the per-strategy task wrapper (preventing propagation to the `TaskGroup` boundary) and isolate that strategy via the isolation protocol (execution_live.md §2) without cancelling other strategy tasks. Exceptions that escape uncaught to the `TaskGroup` level (e.g., `BaseException` subclasses other than `Exception`) SHALL propagate normally and terminate the group.
3. THE Dispatcher SHALL accept `LiveContext`, `FeedManager`, `ExecutionManager`, `StatePersistence`, gateway, and `kill_switch_event` via constructor injection (contracts.md §1).
4. THE Dispatcher SHALL expose an `async def run(shutdown_event: asyncio.Event)` method that starts the TaskGroup and awaits until either `shutdown_event` is set (graceful shutdown) or `kill_switch_event` is set (emergency halt), at which point it cancels all strategy tasks, awaits their completion, and returns `None`.
5. WHILE the session phase returned by `StatePersistence.get_session_state()` is not `"operational"`, THE Dispatcher SHALL await a phase-change notification before starting any strategy tasks or dispatching signals (contracts.md §12 — boot reconciliation must complete first). No activation attempts SHALL be queued or retried during this wait — the Dispatcher resumes only when the phase becomes `"operational"`.
6. WHEN `run()` is called and the session phase is `"operational"`, THE Dispatcher SHALL load the authorized strategy set from `config.execution.strategies`, reconcile against `strategy_state` DB entries, and for each strategy: (a) if the strategy is in the authorized config AND its DB state is `"active"` or `"promoted"` (or has no DB entry), activate it; (b) if the strategy is in the authorized config AND its DB state is `"disabled"`, log `[STRATEGY.EXEC] WARNING` with the strategy name and skip it; (c) if the strategy exists in the DB but is NOT in the authorized config, log `[STRATEGY.EXEC] INFO` noting the stale entry and take no action on it.
7. WHEN `config.execution.strategies` is empty, THE Dispatcher SHALL log `[STRATEGY.EXEC] WARNING` indicating "No strategies configured — dispatcher will idle" and proceed to run (awaiting shutdown/kill switch) without activating any strategies.
8. THE Dispatcher SHALL live in `src/execution/dispatcher.py` per architecture.md §3 (execution package — domain layer).
9. THE Dispatcher SHALL register itself with `__all__` in `src/execution/__init__.py` per architecture.md §9.

### Requirement 2: Bar Dispatch Hook — Wrapping generate_signals()

**User Story:** As the system, I want `generate_signals()` to be wrapped with timing, validation, error handling, and warmup gating, so that every invocation is safe and auditable.

#### Acceptance Criteria

1. WHEN a completed bar arrives for a strategy (via Mode A consumer queue or Mode B historical fetch), THE Dispatcher SHALL verify that the strategy has received at least `min_warmup_bars` bars before invoking `generate_signals()`.
2. WHEN `generate_signals()` is invoked, THE Dispatcher SHALL pass a `pd.DataFrame` with UTC DatetimeIndex and columns (open, high, low, close, volume, synthetic) obtained from `FeedManager.get_bar_window()` (Mode A) or constructed from historical bars (Mode B).
3. WHEN `generate_signals()` returns, THE Dispatcher SHALL validate the return value via `SignalOutput.model_validate()` (contracts.md §5).
4. IF `generate_signals()` returns a `SignalOutput` instance directly, THEN THE Dispatcher SHALL accept it without re-validation.
5. IF `SignalOutput` validation fails (Pydantic `ValidationError`), THEN THE Dispatcher SHALL log `[STRATEGY.EXEC] ERROR` with the validation errors, skip the signal, and NOT trigger isolation (a validation failure is a signal-level defect, not a strategy-level failure).
6. WHEN a valid signal with `signal != 0` is produced, THE Dispatcher SHALL submit it to `ExecutionManager.submit_signal()` with the strategy name, signal, contract, last price, bar close time, and timeframe.
7. THE Dispatcher SHALL obtain the last price from `FeedManager.get_last_price(con_id)` (Mode A) or from the most recent snapshot quote (Mode B) for the `last_price` parameter.
8. THE Dispatcher SHALL NOT invoke `generate_signals()` on bars that arrive while the strategy is in any state other than `active`.

### Requirement 3: Computation Budget Enforcer — Dual Timing Mechanism

**User Story:** As the system, I want computation time enforcement with precise measurement and a hard safety net, so that runaway strategies cannot hang the event loop or cascade delays to other strategies.

#### Acceptance Criteria

1. WHEN `generate_signals()` is invoked, THE Computation_Budget_Enforcer SHALL measure execution time using `time.perf_counter_ns()` for the escalation state machine (spec_phase_issues #14).
2. WHEN `generate_signals()` is invoked, THE Dispatcher SHALL wrap it in `asyncio.wait_for(timeout=budget_ms * 2 / 1000)` as a hard safety net against infinite loops (spec_phase_issues #14).
3. THE Computation_Budget_Enforcer SHALL read the per-timeframe budget from `config.strategy.computation_time_budgets_ms` (existing `StrategyConfig` model), falling back to `config.strategy.computation_time_budget_ms` if the timeframe is not explicitly mapped.
4. WHEN execution completes within budget, THE Computation_Budget_Enforcer SHALL reset the consecutive violation counter for that strategy to zero. Each strategy SHALL have its own independent counter — one strategy's violations SHALL NOT affect another strategy's escalation state.
5. WHEN execution exceeds the budget but completes before the hard kill, THE Computation_Budget_Enforcer SHALL increment the strategy's consecutive violation counter and log `[STRATEGY.EXEC] WARNING` with the strategy name, elapsed time in milliseconds, and budget limit in milliseconds (RM-06).
6. IF the consecutive violation counter is at or above `config.strategy.budget_violation_warn_threshold` (default: 1) after incrementing, THEN THE Computation_Budget_Enforcer SHALL discard the produced signal (not forward it to execution manager) and log `[STRATEGY.EXEC] WARNING` indicating the signal was skipped due to budget violation. This discard applies on every over-budget invocation while the counter remains at or above the threshold, not only at the exact threshold count.
7. IF the consecutive violation counter reaches `config.strategy.budget_violation_disable_threshold` (default: 3) after incrementing, THEN THE Dispatcher SHALL transition the strategy to `disabled` via the isolation protocol with reason `"consecutive_budget_violations"`.
8. IF `asyncio.wait_for()` raises `TimeoutError` (hard kill at 2× budget), THEN THE Dispatcher SHALL log `[STRATEGY.EXEC] CRITICAL` with the strategy name and the hard timeout duration, and immediately disable the strategy via the isolation protocol with reason `"hard_timeout_kill"` — no escalation counter evaluation is performed since the hard kill is terminal.

### Requirement 4: Strategy Isolation Protocol

**User Story:** As an operator, I want a failing strategy to be surgically removed from dispatch without affecting other strategies, so that one bad strategy cannot bring down the live process.

#### Acceptance Criteria

1. WHEN isolation is triggered (budget violations, data exceptions, unhandled exception in `generate_signals()`), THE Dispatcher SHALL execute the following sequence per execution_live.md §2: (a) transition state to `isolated` via `StatePersistence.transition_state()`, (b) cancel all open orders for the strategy via `ExecutionManager`, (c) unsubscribe the strategy's consumer queue from FeedManager (Mode A) or stop its polling loop (Mode B), (d) deregister the strategy from `ExecutionManager._strategy_registry`, (e) log `[STRATEGY.EXEC] CRITICAL` with the isolation reason, strategy name, current positions from the virtual ledger, and elapsed time of the sequence, (f) send HIGH-priority alert via notifier. IF any step from (b) through (f) raises an exception, THEN THE Dispatcher SHALL log the step failure at `[STRATEGY.EXEC] ERROR` and continue executing the remaining steps (best-effort completion — the state transition in step (a) is the commit point that prevents further signal dispatch).
2. WHEN a strategy accumulates 5 consecutive data exceptions (bar delivery failures, `get_bar_window()` returning an empty DataFrame when the strategy has received at least `min_warmup_bars` bars), THE Dispatcher SHALL trigger isolation with reason `"consecutive_data_exceptions"`. WHEN a bar is successfully delivered and `generate_signals()` completes without a data exception, THE Dispatcher SHALL reset that strategy's consecutive data exception counter to zero.
3. WHEN an unhandled exception escapes `generate_signals()`, THE Dispatcher SHALL catch it (scoped `except Exception` — this is the ONE acceptable use in the live path per the friction log entry), log the full traceback at `[STRATEGY.EXEC] CRITICAL`, and trigger isolation with reason `"unhandled_signal_exception"`.
4. WHEN a strategy's `isolation_count` in the `strategy_state` table reaches 3 (as incremented by `StatePersistence.transition_state()` on each transition to `isolated`), THE Dispatcher SHALL auto-transition it to `disabled` with reason `"max_isolation_count_reached"` (execution_live.md §2). The `isolation_count` persists for the process lifetime and is not reset per trading day.
5. THE Dispatcher SHALL NOT halt the entire process or cancel other strategies' tasks when isolating a single strategy.
6. WHILE a strategy is in `isolated` or `disabled` state, THE Dispatcher SHALL NOT deliver bars or invoke `generate_signals()` on it.
7. THE Dispatcher SHALL retain isolated strategy positions in the virtual ledger so that account-level risk calculations (kill switch drawdown monitoring, portfolio concentration checks, margin monitoring) continue to include those positions. THE Dispatcher SHALL NOT remove or zero out virtual ledger entries for an isolated strategy.

### Requirement 5: Strategy Discovery, Activation, and Deactivation

**User Story:** As an operator, I want strategies to be activated from config authorization with DB state tracking, so that the dashboard can later control strategy activation via the same state model.

#### Acceptance Criteria

1. THE Dispatcher SHALL read the authorized strategy set from `config.execution.strategies` (a list of strategy class references or a mapping of strategy names to class paths — new config key).
2. WHEN `run()` is called, THE Dispatcher SHALL iterate the authorized strategy list and for each strategy: (a) verify that `strategy.name` exists in `config.capital.strategy_weights` — if missing, log `[STRATEGY.EXEC] ERROR` with the strategy name and skip activation entirely (do NOT create a DB entry), (b) check `strategy_state` table for existing state, (c) if no DB entry exists, create one with state `"promoted"`, (d) if DB state is `"disabled"`, log `[STRATEGY.EXEC] WARNING` with the strategy name and skip, (e) if DB state is `"active"` or `"promoted"`, proceed to activation.
3. WHEN activating a strategy, THE Dispatcher SHALL: (a) instantiate the strategy class, (b) validate `name`, `timeframe`, and `min_warmup_bars` properties, (c) transition state to `"active"` via `StatePersistence.transition_state()`, (d) register the strategy in `ExecutionManager._strategy_registry` for fill routing, (e) subscribe to FeedManager (Mode A) or start the polling loop (Mode B), (f) start the strategy's dispatch task within the TaskGroup.
4. WHEN loading a strategy class for activation, THE Dispatcher SHALL pass the strategy module through `validation_gate.validate_strategy_module()` (VG-02 AST security gate) before instantiation. IF validation fails (any ERROR-severity violation), THEN THE Dispatcher SHALL reject activation, log `[STRATEGY.EXEC] ERROR` with the violation details, and skip the strategy.
5. WHEN deactivating a strategy (operator-initiated or isolation-triggered), THE Dispatcher SHALL: (a) cancel the strategy's dispatch task, (b) unsubscribe from FeedManager (Mode A) or stop polling (Mode B), (c) deregister from `ExecutionManager._strategy_registry`, (d) transition state via `StatePersistence.transition_state()`.
6. THE Dispatcher SHALL store the effective dispatch mode per strategy in the `strategy_state` table (new column: `dispatch_mode TEXT`) so that Feature 6.2 (Dashboard) can read and later modify it.
7. THE Dispatcher SHALL maintain an internal `dict[str, _ActiveStrategy]` mapping strategy name to its runtime state (task, queue, contract, mode, budget enforcer).

### Requirement 6: Dual Dispatch Mode — Mode A (Tick-Based)

**User Story:** As an operator running on a dedicated server, I want strategies to consume real-time bar events from FeedManager, so that signals are generated with minimal latency after bar close.

#### Acceptance Criteria

1. WHEN a strategy is activated in Mode A, THE Dispatcher SHALL call `FeedManager.subscribe(contract, consumer_name, consumer_queue, timeframe, min_warmup_bars)` to receive completed bar events.
2. THE Dispatcher SHALL create a dedicated `asyncio.Queue` per strategy for bar delivery (tech_constraints.md §2 — per-strategy fan-out queue).
3. WHEN a completed bar event arrives on the strategy's queue, THE Dispatcher SHALL call `FeedManager.get_bar_window(con_id, timeframe)` to obtain the rolling DataFrame, verify warmup, and invoke `generate_signals()`.
4. WHEN deactivating in Mode A, THE Dispatcher SHALL call `FeedManager.unsubscribe(contract, consumer_name, timeframe)`.
5. THE Dispatcher SHALL obtain last price from `FeedManager.get_last_price(con_id)` for `submit_signal()` and Gate 8 price data.
6. WHILE the FeedManager reports a feed as stale for a strategy's contract, THE Dispatcher SHALL NOT invoke `generate_signals()` for that strategy (data_pipeline.md §13 — never allow signal generation on stale data).

### Requirement 7: Dual Dispatch Mode — Mode B (Historical-Wake, Intraday Polling)

**User Story:** As an operator running on a personal PC, I want strategies to fetch historical bars on demand at bar boundaries, so that I can run the system near end-of-day without a continuous tick connection.

#### Acceptance Criteria

1. WHEN a strategy is activated in Mode B with an intraday timeframe (1 min, 5 mins, 15 mins, 1 hour, or 4 hours), THE Dispatcher SHALL run a polling loop that sleeps until the next bar boundary, then fetches bars via `gateway.request_historical_data()`.
2. THE Dispatcher SHALL calculate sleep intervals aligned to the strategy's timeframe bar boundaries (e.g., for 5-min bars: sleep until HH:00, HH:05, HH:10, etc. UTC), and SHALL restrict polling to Regular Trading Hours only — the polling loop SHALL NOT issue `reqHistoricalData` calls outside RTH.
3. WHEN the polling loop wakes, THE Dispatcher SHALL request historical bars via `gateway.request_historical_data()`, then collect the response by listening for `HistoricalDataEvent` and `HistoricalDataEndEvent` on the janus async queue filtered by the allocated `req_id`, using a bounded wait (timeout equal to the strategy's bar period in seconds, minimum 30 seconds) before treating the request as failed.
4. THE Dispatcher SHALL maintain a rolling bar window per (strategy, contract) for Mode B with depth `min_warmup_bars + 50` (matching FeedManager's window depth formula), using the same DataFrame schema as `FeedManager.get_bar_window()` output (columns: open, high, low, close, volume, synthetic; UTC DatetimeIndex). Historical bars that lack a `synthetic` field SHALL be inserted with `synthetic=False`.
5. WHEN inserting historical bars from `reqHistoricalData` into the rolling window, THE Dispatcher SHALL validate each bar against the canonical schema (data_pipeline.md §5): UTC-aware timestamp, finite non-NaN OHLCV values, non-negative volume. IF any bar fails validation, THEN THE Dispatcher SHALL discard the invalid bar, log `[SYSTEM.DATA] WARNING` with the bar timestamp and failure reason, and continue processing remaining bars.
6. THE Dispatcher SHALL aggregate higher-timeframe bars from base bars using the same deterministic OHLCV fold logic as `TimeframeAggregator._fold()` applied in batch mode over the collected base bars, not streaming (spec_phase_issues #29).
7. THE Dispatcher SHALL enforce 11-second pacing between `reqHistoricalData` calls per data_pipeline.md §1.
8. IF `reqHistoricalData` fails (pacing violation, IBKR outage, error codes 162/321/366, or collection timeout), THEN THE Dispatcher SHALL log `[SYSTEM.DATA] WARNING`, skip signal generation for that cycle, increment the strategy's consecutive data exception counter, and retry at the next bar boundary. IF the consecutive data exception counter reaches 5, THEN THE Dispatcher SHALL trigger isolation per Requirement 4 AC-2. The counter resets to zero on any successful fetch.
9. THE Dispatcher SHALL NOT consume market data line slots (CT-04) for Mode B intraday polling.
10. WHEN a Mode B strategy is first activated or when its rolling window contains fewer than `min_warmup_bars` bars, THE Dispatcher SHALL request sufficient historical bars to fill the rolling window to `min_warmup_bars + 50` depth in a single initial fetch (using the appropriate `durationStr` for the timeframe) before entering the regular single-bar polling cadence.
11. WHEN activating a Mode B strategy, THE Dispatcher SHALL compute the total pacing cost as `count_of_mode_b_strategies_at_same_timeframe × 11 seconds`. IF the total pacing cost exceeds 80% of the bar period in seconds, THEN THE Dispatcher SHALL log `[STRATEGY.EXEC] WARNING` indicating potential signal delays. IF the total pacing cost exceeds the bar period in seconds, THEN THE Dispatcher SHALL reject activation with `[STRATEGY.EXEC] ERROR` indicating the Mode B configuration is infeasible for this timeframe.

### Requirement 8: Dual Dispatch Mode — Mode B (Historical-Wake, Daily Strategies)

**User Story:** As an operator running daily strategies, I want the system to wake at 15:50 ET, fetch the day's data, generate a signal, and submit orders before the 15:55 ET deadline.

#### Acceptance Criteria

1. WHEN a strategy has `timeframe == "1 day"`, THE Dispatcher SHALL use the scheduled-wake model regardless of the global dispatch mode setting (automatic fallback per data_pipeline.md §15).
2. THE Dispatcher SHALL schedule the daily wake at 15:50:00 US/Eastern, converting to UTC internally.
3. WHEN the daily wake fires, THE Dispatcher SHALL fetch historical bars sufficient for `min_warmup_bars` via `reqHistoricalData` with `barSizeSetting="1 day"`.
4. THE Dispatcher SHALL construct the strategy DataFrame where the latest visible bar is yesterday's completed daily bar — today's bar is NOT visible (data_pipeline.md §12 — cross-timeframe alignment for daily).
5. WHEN signal generation completes, THE Dispatcher SHALL submit the signal to `ExecutionManager.submit_signal()` before the 15:55:00 ET order deadline.
6. THE Dispatcher SHALL NOT wake daily strategies more than once per trading day unless operator-triggered (data_pipeline.md §15).
7. WHEN the daily strategy is dispatched, THE Dispatcher SHALL exempt it from the session-close no-fly zone (execution_live.md §4 — daily strategies exempt).
8. BEFORE scheduling the daily wake, THE Dispatcher SHALL determine whether the current day is a trading day. IF the current day is a Saturday or Sunday, THEN THE Dispatcher SHALL skip the wake and log `[STRATEGY.EXEC] INFO` with the strategy name and reason "non-trading day (weekend)". Holiday detection is deferred to a future enhancement — the dispatcher SHALL treat all weekdays as trading days for now.
9. IF the dispatcher detects an early-close trading day (e.g., US market closing at 13:00 ET), AND the configured wake time (15:50 ET) is after the early close, THEN THE Dispatcher SHALL skip the wake, log `[STRATEGY.EXEC] WARNING` with the strategy name and reason "wake time after early close", and NOT generate signals for that day. Early-close detection via `ContractDetails.tradingHours` is the preferred mechanism when available; otherwise the dispatcher falls back to the standard 15:50 ET wake (assuming normal close).

### Requirement 9: Per-Strategy Dispatch Mode Configuration

**User Story:** As an operator, I want to configure dispatch mode globally and override it per strategy, so that I can run a mix of tick-based and historical-wake strategies simultaneously.

#### Acceptance Criteria

1. THE Dispatcher SHALL read `config.execution.dispatch_mode` (new field: `Literal["tick", "historical_wake"]`, default: `"tick"`) as the global default.
2. THE Dispatcher SHALL read `config.execution.strategy_dispatch_modes` (new field: `dict[str, str]`, default: empty dict) for per-strategy overrides mapping strategy name to `"tick"` or `"historical_wake"`.
3. WHEN determining a strategy's effective mode, THE Dispatcher SHALL: (a) use the per-strategy override if present, (b) else if `timeframe == "1 day"`, default to `"historical_wake"`, (c) else use the global setting.
4. THE Dispatcher SHALL persist the effective dispatch mode in the `strategy_state` table `dispatch_mode` column for dashboard readability (Decision 3).
5. THE Dispatcher SHALL support mixed-mode operation: some strategies in Mode A (consuming FeedManager events) and others in Mode B (running polling loops) within the same TaskGroup.

### Requirement 10: Signal Freshness Enforcement

**User Story:** As the system, I want expired signals to be permanently discarded, so that stale signals from old bars never reach the execution manager.

#### Acceptance Criteria

1. WHEN `generate_signals()` returns a non-flat signal, THE Dispatcher SHALL compute `elapsed = current_time - bar_close_time` and compare against the timeframe's freshness window per execution_live.md §4.
2. THE Dispatcher SHALL use the following freshness windows: 1-min → 15s, 5-min → 30s, 15-min → 90s, 1-hour → 5min, 4-hour → 10min, daily → N/A (always fresh — scheduled wake).
3. IF a signal's elapsed time exceeds the freshness window, THEN THE Dispatcher SHALL discard the signal permanently, log `[STRATEGY.EXEC] WARNING` with the elapsed time and threshold, and NOT queue or retry the signal.
4. THE Dispatcher SHALL timestamp every signal at `generate_signals()` return time (UTC) for freshness comparison.

### Requirement 11: No-Fly Zone Enforcement

**User Story:** As the system, I want entry orders to be blocked during the session-close window, so that orders are not submitted too close to market close.

#### Acceptance Criteria

1. WHILE the current time is within the session-close no-fly zone (15:55–16:00 US/Eastern), THE Dispatcher SHALL NOT submit entry signals (signal != 0) for timeframes 1-min through 4-hour to the execution manager.
2. THE Dispatcher SHALL convert no-fly zone boundaries to UTC internally for comparison.
3. WHEN a signal is blocked by the no-fly zone, THE Dispatcher SHALL log `[STRATEGY.EXEC] INFO` with the strategy name and timeframe.
4. THE Dispatcher SHALL exempt daily strategies from the session-close no-fly zone (execution_live.md §4).
5. THE Dispatcher SHALL allow exit orders (stop-loss, take-profit bracket children) to pass through no-fly zones regardless of timeframe (execution_live.md §4 — exit orders always permitted).

### Requirement 12: Fill Routing via ExecutionManager Strategy Registry

**User Story:** As the system, I want the dispatcher to register active strategies with the execution manager, so that fill callbacks are correctly routed to the strategy's `on_fill()` method.

#### Acceptance Criteria

1. WHEN activating a strategy, THE Dispatcher SHALL add it to `ExecutionManager._strategy_registry[strategy.name] = strategy_instance`.
2. WHEN deactivating a strategy, THE Dispatcher SHALL remove it from `ExecutionManager._strategy_registry`.
3. THE Dispatcher SHALL NOT subscribe to fill events directly — fill routing is `ExecutionManager`'s responsibility (Decision 4).
4. THE Dispatcher SHALL ensure that a strategy is registered BEFORE any signal can be submitted for it, and deregistered AFTER all pending submissions complete.

### Requirement 13: Mode B Snapshot Mark-to-Market

**User Story:** As the system, I want current market quotes in Mode B for risk gate evaluation and drawdown monitoring, so that Mode B strategies have accurate price data for Gate 8 and kill switch calculations.

#### Acceptance Criteria

1. WHERE `config.execution.mode_b_mtm_snapshots` is true (default: true), THE Dispatcher SHALL call `gateway.request_market_data(req_id, contract, "", snapshot=True, regulatory_snapshot=False)` at each Mode B poll cycle to get a snapshot quote (Decision 2).
2. THE Dispatcher SHALL use the snapshot last-trade price for the `last_price` parameter in `ExecutionManager.submit_signal()`.
3. IF snapshot request fails, THEN THE Dispatcher SHALL fall back to the most recent bar's close price and log `[SYSTEM.DATA] WARNING`.
4. THE Dispatcher SHALL NOT maintain persistent market data subscriptions for Mode B snapshot quotes — each snapshot is one-shot with zero ongoing line consumption (Decision 2).
5. FOR daily strategies, THE Dispatcher SHALL request a single snapshot at wake time (15:50 ET) rather than multiple snapshots per cycle.

### Requirement 14: Kill Switch Integration

**User Story:** As the system, I want all signal processing to halt immediately when the kill switch fires, so that no new orders can be submitted during an emergency.

#### Acceptance Criteria

1. WHILE `kill_switch_event.is_set()` is True, THE Dispatcher SHALL halt all `generate_signals()` invocations across all strategies immediately.
2. WHEN the kill switch fires during a `generate_signals()` call, THE Dispatcher SHALL allow the current call to complete (it's in-progress computation) but SHALL NOT submit the resulting signal.
3. WHEN the kill switch fires, THE Dispatcher SHALL cancel all active polling loops (Mode B) and stop consuming bar events (Mode A).
4. THE Dispatcher SHALL check `kill_switch_event.is_set()` before every signal submission to prevent race conditions.
5. THE Dispatcher SHALL NOT attempt to restart or reactivate strategies after kill switch activation.

### Requirement 15: Config Schema Additions

**User Story:** As an operator, I want new config keys for dispatch mode control, so that I can configure the dispatcher's behavior via `config.yaml`.

#### Acceptance Criteria

1. THE Config_System SHALL add `dispatch_mode: Literal["tick", "historical_wake"]` (default: `"tick"`) to `ExecutionConfig`.
2. THE Config_System SHALL add `strategy_dispatch_modes: dict[str, str]` (default: `{}`) to `ExecutionConfig` for per-strategy mode overrides.
3. THE Config_System SHALL add `strategies: list[str]` (default: `[]`) to `ExecutionConfig` for the authorized strategy class list.
4. THE Config_System SHALL add `mode_b_mtm_snapshots: bool` (default: `true`) to `ExecutionConfig` for Mode B snapshot control.
5. THE Config_System SHALL add a validator to `ExecutionConfig` that rejects `strategy_dispatch_modes` entries with values other than `"tick"` or `"historical_wake"`.
6. THE Config_System SHALL add a validator to `ExecutionConfig` that rejects `dispatch_mode` values other than `"tick"` or `"historical_wake"`.
7. THE Config_System SHALL log `WARNING` at config load time for any key in `strategy_dispatch_modes` that does not appear in `execution.strategies`, indicating a potential typo or stale configuration entry.

### Requirement 16: Strategy State Schema Extension

**User Story:** As the system, I want the `strategy_state` table to track dispatch mode per strategy, so that the dashboard can read and later control it.

#### Acceptance Criteria

1. THE State_Persistence SHALL add a `dispatch_mode TEXT` column to the `strategy_state` table via a migration (`ALTER TABLE` with default `NULL`).
2. WHEN the Dispatcher activates a strategy, THE State_Persistence SHALL write the effective dispatch mode to this column.
3. THE State_Persistence SHALL preserve backward compatibility — existing `strategy_state` rows without the column SHALL be handled gracefully (nullable column).

### Requirement 17: Import-Linter Contract Verification

**User Story:** As a developer, I want import-linter contracts to enforce execution package boundaries, so that architectural violations are caught in CI.

#### Acceptance Criteria

1. THE Project SHALL verify that the existing import-linter contract `"execution must not import backtest"` covers the new `src/execution/dispatcher.py` module.
2. THE Project SHALL verify that `src/execution/dispatcher.py` does NOT import from `src/backtest/`, `src/gateway/` directly (uses duck-typed gateway via `LiveContext` and constructor injection), or `src/dashboard/`.
3. IF additional import-linter contracts are needed for the dispatcher's specific import patterns, THEN THE Project SHALL add them to `pyproject.toml`.

---

## Non-Functional Requirements

### NFR-1: Performance
- THE Dispatcher SHALL add less than 1ms of overhead per `generate_signals()` dispatch (measurement, validation, submission) excluding the strategy's own computation time.
- THE Dispatcher SHALL support at least 10 concurrent strategies within the TaskGroup without observable cross-strategy latency interference.

### NFR-2: Reliability
- THE Dispatcher SHALL survive any single strategy failure without affecting other strategies.
- THE Dispatcher SHALL handle gateway reconnection events gracefully — pausing dispatch during disconnection and resuming after gap-fill completion.

### NFR-3: Observability
- THE Dispatcher SHALL log every signal submission, every signal skip (freshness, no-fly, budget), every isolation event, and every state transition with `[STRATEGY.EXEC]` domain tag.
- THE Dispatcher SHALL log every Mode B poll cycle and snapshot request with `[SYSTEM.DATA]` domain tag.

### NFR-4: Testability
- THE Dispatcher SHALL accept all external dependencies via constructor injection so every component is mockable.
- THE Dispatcher SHALL NOT require a live TWS connection for unit or integration tests (spec_generation_framework.md §5a — mock-first development).
- THE Dispatcher SHALL have 100% test coverage for the dispatch, budget enforcement, and isolation paths (tech_constraints.md §5 — critical path).

### NFR-5: Thread Safety
- THE Dispatcher SHALL run entirely within the asyncio event loop thread. No `threading.Lock` usage except via existing components (`OrderIdDispenser`, `RequestIdDispenser`).
- THE Dispatcher SHALL NOT access shared mutable state from the ibapi callback thread.

---

## Edge Cases & Failure Modes

| Edge Case | Expected Behavior |
|---|---|
| Strategy raises `SystemExit` or `KeyboardInterrupt` inside `generate_signals()` | Propagate — these are not caught by the isolation `except Exception` clause. Let TaskGroup handle. |
| `generate_signals()` returns `None` | Pydantic validation fails. Log ERROR, skip signal, do NOT isolate. |
| `FeedManager.get_bar_window()` returns empty DataFrame when warmup should be satisfied | Increment data exception counter. At 5 consecutive → isolate. |
| Strategy name not found in `capital.strategy_weights` during activation | Reject activation. Log ERROR. Do not create DB entry with `active` state. |
| Mode B `reqHistoricalData` returns zero bars (IBKR error 366) | Log INFO (expected gap), skip signal generation for this cycle. Retry next cycle. |
| Kill switch fires mid-`generate_signals()` | Let computation finish. Do NOT submit resulting signal. |
| Strategy produces signal at 15:55:01 ET (1 second into no-fly zone) | Block entry signal. Log INFO. |
| Daily strategy `reqHistoricalData` returns bars including today's incomplete bar | Use only completed prior-day bars. Today's bar is NOT visible. |
| Two strategies subscribe to the same contract in different modes (one tick, one historical-wake) | Both operate independently. Mode A uses FeedManager. Mode B uses polling. No conflict — different data paths. |
| Mode B snapshot request fails (error 354 — not subscribed) | Fall back to bar close price. Log WARNING. |
| `asyncio.wait_for()` hard kill triggered | Immediate disable. No escalation. Reason: `"hard_timeout_kill"`. |
| Strategy transitions to `paused` externally (e.g., via drift monitor Feature 5.3) | Dispatcher checks state before each dispatch. Paused strategy does not receive bars or generate signals. |
| Gateway reconnection while Mode A strategies are active | FeedManager handles gap-fill. Dispatcher receives bars again after gap-fill completes. No manual intervention. |
| Gateway reconnection while Mode B strategies are polling | Polling loop's next `reqHistoricalData` call fails with connection error. Graceful degradation: skip cycle, retry next boundary. |
| Dispatcher or other component writes directly to `ExecutionManager._strategy_registry` | Design must encapsulate via `register_strategy(name, instance)` / `deregister_strategy(name)` methods on ExecutionManager. Direct dict mutation is a design-phase fix — not a requirement-level concern. |

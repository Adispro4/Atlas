# Requirements Document

## Feature 8.2: Universe Live Execution Path

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `execution_live.md` | PRIMARY | §4 universe strategy scheduling (wake times, signal freshness N/A, no-fly zone exempt), §5 bracket exemption for universe strategies (US-08), §6 write-ahead order audit, §7 DAY TIF for rebalance orders, §8 boot reconciliation (order-specific PermId mapping), §9 risk gate universe modifications (Gates 3,4,9 skipped), §10 order state synchronization (broker truth, PermId tracking, fill-only ledger updates), §11 multi-channel rejection auditing, §3 kill switch (halt all signals when active), §1 strategy-owned sizing (universe strategies use weight-based, not per-trade), §2 strategy isolation & recovery |
| `tech_constraints.md` | PRIMARY | §1 Decimal money path (all capital, PnL, weight→share conversion via `to_execution_decimal()`), §2 asyncio single event loop + `asyncio.TaskGroup` + janus inbound / direct outbound + rate limiter 50 msg/sec, §3 import security denylist, §5 critical path 100% coverage (live order path), §6 error handling (no bare `except Exception` in live path — scoped exception for isolation), §7 `pathlib.Path` for all paths + cross-platform, §9 consolidated prohibition table (no halting entire process for single strategy failure, no forwarding late signals, no submitting orders after kill switch) |
| `contracts.md` | PRIMARY | §2 BaseUniverseStrategy interface (generate_portfolio, PortfolioTarget, scheduled-wake, relaxed computation budget, `bracket_policy` property — default `"exempt"`), §1 OOP (composition, DI, context managers, max 2-level inheritance), §5 Pydantic validation boundaries (PortfolioTarget at consumption layer), §7 determinism verification (N/A for live — verified at backtest time), §10 virtual ledger schema (multi-symbol per strategy), §12 boot reconciliation position verification, §13 strategy lifecycle states |
| `product_requirements.md` | PRIMARY | §4 US-01–US-10 (universe strategy requirements), EM-01–EM-07 (execution manager), CA-01–CA-05 (capital allocation), SR-01–SR-07 (state & reconciliation), GW-07 (rate limiter), KS-01–KS-05 (kill switch), NT-01–NT-05 (notifications), CT-04 (market data line budget) |
| `architecture.md` | PRIMARY | §1 dual-process live/paper isolation (separate state DBs, lockfiles), §3 `src/execution/` module responsibilities + `src/gateway/` one-way dependency, §4 cross-contamination DAG (execution can import gateway, strategy, core, data, notifications; execution CANNOT import backtest), §6 database file isolation (live_state.sqlite, audit.sqlite), §9 `__all__` exports |
| `data_pipeline.md` | SECONDARY | §1 11-second pacing for `reqHistoricalData`, §5 canonical DataFrame schema (OHLCV + synthetic, UTC DatetimeIndex), §8 error code classification for market data (354, 366 etc.), §16 `reqHistoricalData` reference (parameters, callbacks), §2 IBKR date formatting |
| `spec_generation_framework.md` | GOVERNING | All spec generation rules — EARS patterns, three-file protocol, integration matrix, anti-overengineering, §5a mock-first testing, §9 build order, §9a forward-compatibility |
| `position_sizing_evaluation.md` | NOT APPLICABLE | Universe strategies use weight-based allocation from `PortfolioTarget`, not per-trade position sizing rules |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Resolution Status | How Resolved |
|---|---|---|---|
| **#20** | Universe/Factor Strategy Support | **PRIMARY BLUEPRINT** | Feature 8.2 implements the live execution path for all 8 pre-decided architecture decisions: scheduled-wake model (US-04), ParquetStore + snapshots for data (US-05 modified), batch delta orders (US-06), bracket exemption (US-08), coexistence with single-symbol strategies (US-09). Portfolio-level risk policy (US-07) deferred to Feature 8.3. |
| **#29** | Dual Dispatch Mode | **PARALLEL INFRASTRUCTURE** | Universe strategies use a dedicated `UniverseRebalanceScheduler` — NOT the single-symbol `StrategyDispatcher`'s Mode A/B infrastructure. The dispatcher and scheduler coexist as independent `asyncio.Task` instances within the same `TaskGroup`. Utility functions (sleep-until-time, deadline guard) may be shared. |
| **#1** | Engine dispatch hooks | **DISTINCT PATH** | Universe dispatch is scheduler-triggered at configured wake times, not `on_bar()` triggered. `generate_portfolio()` replaces `generate_signals()` as the strategy invocation. The scheduler is a peer of `StrategyDispatcher`, not a subclass. |
| **#2** | Capital weight binding | **SHARED POOL** | Universe strategies bind via `BaseUniverseStrategy.name` into the existing `config.capital.strategy_weights` dict. Total sum ≤ 1.0 across all strategy types. Feature 5.2's `CapitalAllocator` works unchanged. |
| **#7** | `on_fill()` boundary | **APPLIES** | Universe strategy `on_fill()` is informational only (same contract as BaseStrategy). Fill events routed by the scheduler to the owning universe strategy instance. |
| **#9** | Multi-strategy netting | **APPLIES** | Reconciliation formula `sum(virtual_qty per symbol across all strategies) == physical_qty per symbol` works across both strategy types. Universe strategies may hold the same symbol as a single-symbol strategy — virtual ledgers are independent per contracts.md §10. |
| **#13** | Lock in dispensers | **CONSUMED** | `OrderIdDispenser` used for universe order ID allocation. Same threading.Lock exception applies. |
| **#15** | LiveContext DI pattern | **CONSUMED** | `UniverseRebalanceScheduler` and related classes receive `LiveContext` via constructor injection. |
| **#28** | CLI extraction | **N/A** | `src/cli/` extraction already completed in Feature 4.1. CLI commands use existing `src/cli/` infrastructure. |

### Issues Evaluated and Not Applicable

| Issue # | Why N/A |
|---|---|
| #3 | Rate limiter params — resolved in Feature 4.2. Universe orders share the same 50 msg/sec limiter. |
| #4 | Strategy state table — resolved in Feature 4.5. Universe strategies use the same `strategy_state` table. |
| #5 | Synthetic flag — resolved in Track C. ParquetStore stores the `synthetic` column. EOD refresh writes real bars (synthetic=False). |
| #8 | Gap-fill ordering — resolved in Feature 4.3. Universe strategies read from ParquetStore, not live cache. |
| #10 | Zipline compatibility — resolved in Phase 3. Feature 8.2 does not use Zipline. |
| #12 | Drawdown config key — resolved in Feature 5.4. Kill switch drawdown monitoring applies unchanged to universe strategies. |
| #14 | Dual timing mechanism — resolved in Feature 5.1. Universe strategies use a configurable timeout (120s default), not the sub-second perf_counter_ns escalation. |

---

## Audit & Backlog Cross-Reference

### audit_notes.md Relevant Items

| Entry | Relevance | How Addressed |
|---|---|---|
| Track C (2026-09-03) C-01 | `src/live/` split into `src/gateway/` + `src/execution/` | Feature 8.2 creates all new modules in `src/execution/`. Uses `src/gateway/` for outbound calls. |
| Track C (2026-09-03) C-08 | LiveContext adopted for Phase 4 | `UniverseRebalanceScheduler` receives `LiveContext` via constructor. |
| Track C (2026-09-03) C-11 | Timeframe-proportional computation budgets | Universe strategies use 120s timeout from `BacktestConfig.universe_computation_timeout_sec` (set in Feature 8.1). |
| Track C (2026-09-03) C-09 | Kill switch `call_soon_threadsafe` scoped exception | Scheduler monitors `kill_switch_event` (asyncio.Event) — does not use `call_soon_threadsafe`. |
| Track B (2026-09-03) B-001 | 8 execution error codes added to `IBKR_ERROR_CLASSIFICATION` | Universe order rejections reference the same classification table. |

### review_backlog.md Relevant Items

| Entry | Relevance | How Addressed |
|---|---|---|
| T2 (Track A/B) mypy strict mode | 371 errors project-wide. Not blocking. | All new Feature 8.2 code includes complete type annotations. Does not take on the project-wide mypy remediation. |
| Feature 4.1 T2 — uv migration | Env migration tracked but not blocking | No impact on Feature 8.2 code. |

No open T2 items from the review backlog require incorporation into Feature 8.2.

---

## Introduction

Feature 8.2 delivers the live execution path for universe/factor strategies. It creates a `UniverseRebalanceScheduler` in `src/execution/` that wakes at configurable times (daily/weekly/monthly), loads historical daily OHLCV from `ParquetStore`, fetches current-day snapshot prices via `reqMktData(snapshot=True)` for all universe symbols, calls `generate_portfolio()` on each active universe strategy, computes weight-to-share deltas against the virtual ledger, and submits batch DAY-TIF orders through the existing `ExecutionManager` (bracket-exempt via `BracketPolicy.EXEMPT`).

The feature also delivers:
1. **EODRefreshTask**: An automated daily post-close task that fetches the latest daily bar for every universe symbol via `reqHistoricalData` and appends it to `ParquetStore`, ensuring universe strategies always see fresh EOD data. Includes a configurable morning retry pass (default 08:00 ET) that re-fetches any symbols that failed the primary evening refresh.
2. **Data freshness enforcement**: Automatically refreshes stale symbols inline during data loading, aborting only when the stale count exceeds the configurable inline refresh threshold.
3. **Rebalance cycle tagging**: Every order from a rebalance tagged with a `rebalance_id` (UUID) for audit trail grouping.
4. **CLI universe download**: `--universe` argument for `research.py download` and `research.py update` commands, enabling single-command data refresh for all universe symbols.

**Deferred**: A system-wide Theoretical Performance Monitor (theoretical-vs-actual PnL comparison) will be specified as a separate feature after Feature 8.2, consuming the `rebalance_id`-tagged audit data produced here.

The scheduler coexists with the single-symbol `StrategyDispatcher` in the same `asyncio.TaskGroup` within `live.py`. Both share the same `ExecutionManager`, `VirtualLedger`, `CapitalAllocator`, and kill switch event. Universe strategies participate in the shared `config.capital.strategy_weights` pool.

---

## Glossary

- **Universe_Rebalance_Scheduler**: The `UniverseRebalanceScheduler` class in `src/execution/universe_scheduler.py` — orchestrates scheduled-wake rebalance cycles for all active universe strategies.
- **Rebalance_Cycle**: A single invocation of the full rebalance sequence: wake → load data → fetch snapshots → generate portfolio → compute deltas → submit orders. Tagged with a unique `rebalance_id`.
- **Delta_Computation_Engine**: The logic within the scheduler that converts `PortfolioTarget` weights into share-quantity deltas against current virtual ledger positions, using snapshot prices for weight→share conversion.
- **EOD_Refresh_Task**: The `EODRefreshTask` class in `src/execution/universe_scheduler.py` — daily post-close task that updates ParquetStore with the latest daily bar for universe symbols.
- **Data_Freshness_Guard**: Integrated into the data loading phase. Checks each symbol's latest bar date against T-1 during ParquetStore read. Stale symbols are refreshed inline (up to `stale_inline_refresh_max` symbols) or excluded. Aborts the rebalance only if the stale count exceeds the inline refresh threshold.
- **Snapshot_Collector**: The component within the scheduler that fetches `reqMktData(snapshot=True)` prices for all universe symbols at wake time. Used for current-day bar construction and share-quantity conversion.
- **Synthetic_Daily_Bar**: An ephemeral in-memory bar constructed from a snapshot price (open=previous close, H/L/C=snapshot price, volume=0, synthetic=True). Appended to the strategy's DataFrame for `generate_portfolio()` but NOT persisted to ParquetStore.
- **Rebalance_Id**: A UUID string tagging all orders and audit records from a single rebalance cycle for grouping and analysis.
- **Order_Submission_Deadline**: A configurable cutoff time (default: 15:55 ET) after which no new rebalance orders may be submitted. If the rebalance pipeline exceeds this deadline, the cycle is aborted.
- **Execution_Manager**: The existing `ExecutionManager` class in `src/execution/execution.py` — reused for order construction, risk gate evaluation, write-ahead audit, and fill processing.
- **Virtual_Ledger**: The existing `VirtualLedger` class in `src/execution/execution.py` — per-strategy position tracker. Universe strategies store multi-symbol positions under their `BaseUniverseStrategy.name`.
- **Capital_Allocator**: The existing `CapitalAllocator` class in `src/execution/capital.py` — universe strategies share the same weighted capital pool as single-symbol strategies.
- **ATR_Bracket_Policy**: The configurable bracket policy for universe strategy orders, resolved per-strategy. Each strategy's policy is determined by: (1) `config.execution.universe_bracket_overrides.{name}` if present, (2) the strategy's `bracket_policy` property, (3) system default `"exempt"`. When `"exempt"`, no SL/TP brackets are attached (US-08). When `"atr_bracket"`, dynamic ATR-based stop-loss and take-profit brackets are computed and attached to each order, with per-strategy configurable ATR period and multipliers.

---

## Requirements

### Requirement 1: UniverseRebalanceScheduler — Lifecycle and Hosting

**User Story:** As a live system operator, I want universe strategies to be managed by a dedicated rebalance scheduler that coexists with the single-symbol dispatcher, so that universe strategies execute at scheduled times without interfering with tick-based or historical-wake strategies.

**Traceability:** US-04, US-09

#### Acceptance Criteria

1. THE Universe_Rebalance_Scheduler SHALL be a dedicated class in `src/execution/universe_scheduler.py`, separate from the `StrategyDispatcher` in `src/execution/dispatcher.py` (architecture.md §3).
2. THE Universe_Rebalance_Scheduler SHALL accept `LiveContext`, `ExecutionManager`, `StatePersistence`, `CapitalAllocator`, `ParquetStore`, gateway, and `kill_switch_event: asyncio.Event` via constructor injection (contracts.md §1).
3. THE Universe_Rebalance_Scheduler SHALL expose an `async def run(shutdown_event: asyncio.Event)` method that schedules and manages rebalance cycles for all active universe strategies, awaiting until either `shutdown_event` or `kill_switch_event` is set.
4. THE Universe_Rebalance_Scheduler SHALL coexist with `StrategyDispatcher` as independent peers within the same `asyncio.TaskGroup` in `live.py`. Both SHALL share the same `ExecutionManager`, `VirtualLedger`, `CapitalAllocator`, and `kill_switch_event`. Neither SHALL import from or directly reference the other.
5. WHILE the session phase returned by `StatePersistence.get_session_state()` is not `"operational"`, THE Universe_Rebalance_Scheduler SHALL await a phase-change notification before scheduling any rebalance cycles (contracts.md §12 — boot reconciliation must complete first).
6. WHEN `run()` is called and the session phase is `"operational"`, THE Universe_Rebalance_Scheduler SHALL discover active universe strategies from `config.execution.universe_strategies` (new config key — list of strategy class references), validate each against `StatePersistence.get_state()`, and for each eligible strategy: (a) if no DB entry exists, create one with state `"promoted"`, (b) if DB state is `"disabled"`, `"paused"`, `"isolated"`, or `"flattened"`, log `[STRATEGY.EXEC] WARNING` with the state name and skip, (c) if DB state is `"active"` or `"promoted"`, proceed to activation.
7. WHEN activating a universe strategy, THE Universe_Rebalance_Scheduler SHALL: (a) instantiate the strategy class, (b) pass the strategy module through `validation_gate.validate_strategy_module()` (VG-02 AST security gate), (c) validate `name`, `universe_symbols`, `rebalance_frequency`, `min_warmup_bars` properties, (d) verify that `strategy.name` exists in `config.capital.strategy_weights` (fail-fast if missing — log `[STRATEGY.EXEC] ERROR` and skip), (e) call `CapitalAllocator.validate_activation(strategy.name)`, (f) verify that `strategy.name` does not collide with any already-registered strategy in `ExecutionManager._strategy_registry` (including single-symbol strategies — if collision, log `[STRATEGY.EXEC] ERROR` and skip), (g) transition state to `"active"` via `StatePersistence.transition_state()`, (h) register the strategy in `ExecutionManager._strategy_registry` for fill routing.
8. THE Universe_Rebalance_Scheduler SHALL maintain an internal `dict[str, _ActiveUniverseStrategy]` mapping strategy name to its runtime state (strategy instance, rebalance frequency, next wake time, universe symbols).
9. IF `config.execution.universe_strategies` is empty, THE Universe_Rebalance_Scheduler SHALL log `[STRATEGY.EXEC] INFO` indicating "No universe strategies configured" and proceed to idle (awaiting shutdown/kill switch) without scheduling any rebalance cycles.
10. THE Universe_Rebalance_Scheduler SHALL NOT import from `src/backtest/` (architecture.md §4 cross-contamination prevention).
11. WHEN `shutdown_event` or `kill_switch_event` is set during `run()`, THE Universe_Rebalance_Scheduler SHALL stop scheduling new rebalance cycles, allow any in-progress rebalance to reach its next cancellation checkpoint, clear the internal `_active_universe_strategies` dict, and log `[STRATEGY.EXEC] INFO` with the exit reason before returning.

---

### Requirement 2: Scheduled-Wake Rebalance Timing

**User Story:** As a live system operator, I want universe strategies to wake at configurable times based on their rebalance frequency, so that rebalance execution aligns with market close when fresh EOD data is available.

**Traceability:** US-03, US-04, execution_live.md §4

#### Acceptance Criteria

1. THE Universe_Rebalance_Scheduler SHALL schedule wake times per strategy based on `strategy.rebalance_frequency`:
   - `"daily"`: wake at the configured daily wake time (default 15:30 US/Eastern) every trading day.
   - `"weekly"`: wake at the configured weekly wake time (default: Monday 15:30 US/Eastern, configurable day of week) on the specified day, or the next trading day if the configured day is a non-trading day.
   - `"monthly"`: wake at the configured monthly wake time (default: first trading day of the calendar month, 15:30 US/Eastern).
2. THE Universe_Rebalance_Scheduler SHALL convert all wake times to UTC internally for comparison and sleeping (data_pipeline.md §5 — UTC normalization). THE UTC offset for US/Eastern SHALL be recomputed for each individual wake event rather than cached at startup, so that DST transitions occurring mid-session or between sessions are handled correctly.
3. THE Universe_Rebalance_Scheduler SHALL sleep until the next wake time using `asyncio.sleep()` with periodic checks (every 60 seconds) for `shutdown_event` and `kill_switch_event` to ensure responsive cancellation. IF the scheduler starts after the current day's scheduled wake time but before the order submission deadline, THE scheduler SHALL execute an immediate rebalance cycle for affected strategies. This immediate cycle IS interruptible — it checks `kill_switch_event` and `shutdown_event` at all the same checkpoints defined in Requirement 14 AC-3 (before snapshot requests, after `generate_portfolio()`, before each order submission) and aborts mid-cycle if signaled. The immediate cycle follows the exact same cancellation checkpoint protocol as a normally-scheduled cycle. IF the scheduler starts after the order submission deadline, THE scheduler SHALL skip the current period and schedule the next wake.
4. THE Universe_Rebalance_Scheduler SHALL skip wake events on non-trading days. IF the current day is a Saturday or Sunday, THE scheduler SHALL skip to the next valid trading day and log `[STRATEGY.EXEC] INFO` with the strategy name and reason `"non-trading day (weekend)"`. Holiday detection is deferred to a future enhancement — all weekdays are treated as trading days.
5. THE Universe_Rebalance_Scheduler SHALL NOT wake a strategy more than once per rebalance period (once per day for daily, once per week for weekly, once per month for monthly) unless operator-triggered (data_pipeline.md §15 adapted for universe strategies). THE double-wake prevention SHALL survive process restarts by checking the `order_audit` table for existing orders tagged with a `rebalance_id` for the same strategy name and rebalance date before initiating a new cycle.
6. THE Universe_Rebalance_Scheduler SHALL support multiple universe strategies with different rebalance frequencies running simultaneously, each with independent wake schedules.
7. WHEN multiple universe strategies have coinciding wake times, THE Universe_Rebalance_Scheduler SHALL execute their rebalance cycles sequentially (not concurrently), to avoid overwhelming the snapshot rate limit. The execution order SHALL follow the `config.execution.universe_strategies` list order. IF a later strategy's cycle would begin after the order submission deadline (Requirement 9), THE scheduler SHALL skip that strategy with a `[STRATEGY.EXEC] WARNING` log including the strategy name and reason `"deadline exceeded during sequential rebalance"`.

---

### Requirement 3: Snapshot Price Collection

**User Story:** As the execution engine, I want current market prices for all universe symbols at rebalance time, so that weight→share conversion uses accurate pricing and Gate 8 (price cap) has valid reference prices.

**Traceability:** US-05 (modified), CT-04, GW-07

#### Acceptance Criteria

1. WHEN a rebalance cycle begins, THE Snapshot_Collector SHALL fetch current market prices for ALL symbols in `strategy.universe_symbols` via `gateway.request_market_data(req_id, contract, "", snapshot=True, regulatory_snapshot=False)` — one-shot snapshot requests that do NOT consume persistent market data line slots (CT-04).
2. THE Snapshot_Collector SHALL request snapshots sequentially, respecting the shared 50 msg/sec outbound rate limiter (GW-07). At this rate, 500 symbols take approximately 10 seconds.
3. THE Snapshot_Collector SHALL operate in two phases: (a) **Issue phase**: submit all `reqMktData(snapshot=True)` requests sequentially through the rate limiter without blocking for responses, collecting the allocated `req_id` for each symbol. (b) **Collection phase**: await responses concurrently for all outstanding requests, listening for `TickPriceEvent` and `TickSnapshotEndEvent` callbacks on a dedicated per-consumer `asyncio.Queue` registered with the gateway's fan-out mechanism (GW-06), filtered by allocated `req_id`. THE `tickSnapshotEnd(reqId)` callback SHALL be the authoritative completion signal for each snapshot request. IF `tickSnapshotEnd` is not received within the configured `snapshot_timeout_sec` (default: 10 seconds), THE collector SHALL treat that symbol's snapshot as failed.
4. THE Snapshot_Collector SHALL extract the LAST trade price (tickType=4) from the snapshot response as the reference price for that symbol. IF the LAST price is not available, THE collector SHALL fall back to the close price (tickType=9). IF neither is available, THE collector SHALL treat the snapshot as failed for that symbol. THE collector SHALL treat ibapi sentinel values (-1.0) and non-positive prices (≤ 0.0) as unavailable, applying the same fallback logic.
5. IF a snapshot fails for any symbol (timeout, no price data, error code 354 — not subscribed), THEN THE Snapshot_Collector SHALL log `[SYSTEM.DATA] ERROR` with the symbol and failure reason. That symbol's orders SHALL be BLOCKED for this rebalance cycle — the delta computation SHALL treat the symbol as having no valid price and skip it. A Telegram alert SHALL be sent if the percentage of failed snapshots exceeds `config.execution.snapshot_failure_alert_threshold_pct` (default: `0.0` — alert on ANY snapshot failure). The alert severity SHALL be CRITICAL. THE rebalance SHALL NOT be aborted due to snapshot failures — it proceeds with the symbols that have valid prices, and failed symbols are excluded from the delta computation for this cycle.
6. THE Snapshot_Collector SHALL cancel each snapshot subscription via `gateway.cancel_market_data(req_id)` after collecting the price or on timeout, to free any transient resources.
7. THE Snapshot_Collector SHALL use `RequestIdDispenser` for all snapshot request IDs. NEVER hardcode `reqId` values.
8. THE Snapshot_Collector SHALL check `kill_switch_event.is_set()` and `shutdown_event.is_set()` between each request during the issue phase and at least once per second during the collection phase. IF either event is set, THE collector SHALL discard any collected prices and signal the rebalance cycle to abort IMMEDIATELY. THE collector SHALL attempt `cancel_market_data()` calls for outstanding snapshot subscriptions best-effort (in parallel or after signaling abort), but the abort signal SHALL NOT wait for all cancellations to succeed. IF some cancellations fail or remain in-flight, the abort proceeds regardless.

---

### Requirement 4: Data Loading and Synthetic Bar Construction

**User Story:** As the execution engine, I want universe strategies to receive historical daily bars from ParquetStore augmented with a current-day synthetic bar from snapshot prices, so that `generate_portfolio()` has up-to-date market data.

**Traceability:** US-05, data_pipeline.md §5

#### Acceptance Criteria

1. WHEN a rebalance cycle begins, THE Universe_Rebalance_Scheduler SHALL load historical daily OHLCV data for each symbol in `strategy.universe_symbols` from `ParquetStore.read(symbol, sec_type, bar_size="1 day")`. Data freshness checking and optional inline refresh (Requirement 5) are integrated into this loading pass — there is no separate pre-loading staleness phase. THE data loading pass completes BEFORE snapshot collection (Requirement 3), which provides current-day prices for synthetic bar construction. THE `sec_type` value SHALL be consistent across data loading, inline refresh (Requirement 5), and snapshot collection (Requirement 3) — derived from the strategy's contract specifications or a configurable default (e.g., `"STK"`).
2. IF `ParquetStore.read()` returns `None` (no Parquet file exists) or an empty DataFrame (file exists but contains zero rows) for any symbol, THEN THE scheduler SHALL exclude that symbol from the `universe_data` dict, log `[SYSTEM.DATA] WARNING` with the symbol and the specific condition (`"no data file"` or `"empty data file"`), and continue with remaining symbols.
3. THE Universe_Rebalance_Scheduler SHALL construct a synthetic daily bar for each symbol with a successful snapshot: `open` = previous day's close (last bar in ParquetStore), `high` = snapshot price, `low` = snapshot price, `close` = snapshot price, `volume` = 0.0, `synthetic` = True. The timestamp SHALL be the current trading day at 00:00 UTC. IF the previous day's close is non-positive, NaN, or infinite, THE scheduler SHALL exclude that symbol from the synthetic bar construction, log `[SYSTEM.DATA] WARNING` with the symbol and invalid value, and continue with remaining symbols.
4. THE synthetic daily bar SHALL be appended to the in-memory DataFrame for that symbol BEFORE passing to `generate_portfolio()`. THE synthetic bar SHALL NOT be persisted to ParquetStore — it is ephemeral and discarded after the rebalance cycle completes.
5. THE Universe_Rebalance_Scheduler SHALL construct the `universe_data: dict[str, pd.DataFrame]` mapping containing only symbols with both valid ParquetStore data AND a successful snapshot price. Symbols failing either condition are excluded.
6. THE Universe_Rebalance_Scheduler SHALL verify that each symbol has at least `strategy.min_warmup_bars` rows of data (including the synthetic bar) before including it in `universe_data`. Symbols with insufficient warmup are excluded with a `[SYSTEM.DATA] WARNING` log.
7. IF all symbols are excluded after filtering (no data + no snapshot for any symbol), THEN THE scheduler SHALL abort the rebalance cycle, log `[STRATEGY.EXEC] ERROR`, and send a Telegram CRITICAL alert.

---

### Requirement 5: Data Freshness & Inline Refresh

**User Story:** As a live system operator, I want the system to automatically fetch missing or stale daily data during the rebalance data-loading phase, so that universe strategies always operate on fresh data without requiring a separate staleness check pass.

**Traceability:** data_pipeline.md §13 adapted, DI-01

#### Acceptance Criteria

1. THE Universe_Rebalance_Scheduler SHALL perform freshness checking inline during the data loading phase (Requirement 4). For each symbol in `strategy.universe_symbols`, after calling `ParquetStore.read()`, THE scheduler SHALL check the most recent bar's date against T-1 (the previous trading day, where T-1 is the most recent weekday before today). IF `ParquetStore.read()` returns `None`, or the most recent bar date is older than T-1, THE scheduler SHALL classify that symbol as needing refresh.
2. IF the total count of symbols needing refresh is at or below `config.execution.stale_inline_refresh_max` (default: `10`, range: 0-50), THEN THE scheduler SHALL attempt inline refresh for each stale symbol via `gateway.request_historical_data()` with `durationStr="1 D"`, `barSizeSetting="1 day"`, `whatToShow="TRADES"`, `useRTH=1`, `formatDate=2`, respecting 11-second pacing between requests. IF the refresh succeeds (valid bar received, passes schema validation per Requirement 10 AC-6, and is written to ParquetStore), THE scheduler SHALL reload the symbol's DataFrame from ParquetStore and include it in `universe_data`. IF the refresh fails for a symbol, THE scheduler SHALL exclude it from the rebalance and log `[SYSTEM.DATA] WARNING`.
3. AFTER inline refresh attempts complete (or are skipped if `stale_inline_refresh_max=0`), THE scheduler SHALL compute the percentage of universe symbols that have fresh data (latest bar ≥ T-1). IF this percentage is below `config.execution.min_fresh_data_pct` (default: `90.0`, range: 0.0 exclusive to 100.0 inclusive), THEN THE scheduler SHALL abort the rebalance cycle, log `[SYSTEM.DATA] CRITICAL` with the fresh count, stale count, fresh percentage, and the configured threshold, and send a Telegram CRITICAL alert indicating insufficient data freshness prevented rebalance. IF the percentage meets or exceeds the threshold, THE scheduler SHALL proceed with the rebalance using only the fresh symbols — stale symbols are excluded from `universe_data` and logged at `[SYSTEM.DATA] WARNING` per stale symbol.
4. IF `stale_inline_refresh_max` is set to `0`, THEN inline refresh is disabled — the scheduler skips directly to the freshness percentage check (AC-3). Any symbol whose latest bar is older than T-1 or missing from ParquetStore counts as stale. The `min_fresh_data_pct` threshold still governs whether the rebalance proceeds or aborts.
5. THE inline refresh check and fetch SHALL occur as part of the single-pass data loading loop — the scheduler reads ParquetStore, checks freshness, optionally fetches, and builds `universe_data` in one pass. There is NO separate "staleness guard" phase that runs before data loading. This eliminates the double-read inefficiency where `get_existing_range()` would read the full file just to check a timestamp, followed by `read()` reading the same file again.
6. WHILE inline refresh requests are in progress, THE scheduler SHALL check `kill_switch_event.is_set()` between each `reqHistoricalData` call. IF the kill switch fires during inline refresh, THE scheduler SHALL abort the refresh and the rebalance cycle immediately.

---

### Requirement 6: Signal Generation — Calling generate_portfolio()

**User Story:** As the execution engine, I want `generate_portfolio()` invoked with complete universe data at each rebalance, so that the strategy can produce target portfolio weights.

**Traceability:** US-01, US-02, contracts.md §2

#### Acceptance Criteria

1. WHEN the universe data is assembled (Requirement 4), THE Universe_Rebalance_Scheduler SHALL call `strategy.generate_portfolio(universe_data)` and measure execution time via `time.perf_counter()`.
2. THE Universe_Rebalance_Scheduler SHALL wrap `generate_portfolio()` in `asyncio.to_thread()` to prevent blocking the event loop during synchronous computation, and further wrap that in `asyncio.wait_for(timeout=computation_timeout_sec)` as a hard safety net, where `computation_timeout_sec` is read from `config.backtest.universe_computation_timeout_sec` (default: 120 seconds, set by Feature 8.1).
3. WHEN `generate_portfolio()` returns, THE Universe_Rebalance_Scheduler SHALL validate the result via `PortfolioTarget.model_validate()` (contracts.md §5). IF validation fails, THEN THE scheduler SHALL log `[STRATEGY.EXEC] ERROR` with the validation errors, skip this rebalance cycle (keep previous portfolio), and increment the consecutive-failure counter (shared with AC-4).
4. IF `generate_portfolio()` raises any exception (including `asyncio.TimeoutError` from the hard safety net), THEN THE scheduler SHALL catch it, log `[STRATEGY.EXEC] CRITICAL` with the strategy name, exception type, and elapsed time, skip this rebalance cycle, and increment the consecutive-failure counter (shared with AC-3 — validation failures and exceptions contribute to the same counter). The scheduler SHALL NOT crash or isolate the strategy on a single failure — transient failures are expected (e.g., network-dependent data issues). IF the consecutive failure counter reaches 3, THEN THE scheduler SHALL isolate the strategy per Requirement 13 with reason `"consecutive_rebalance_failures"`.
5. WHEN `generate_portfolio()` completes within the timeout, THE scheduler SHALL reset the consecutive failure counter to zero.
6. THE Universe_Rebalance_Scheduler SHALL filter out any positions in `PortfolioTarget` whose symbol is not in `strategy.universe_symbols` and log `[SYSTEM.DATA] WARNING` per offending symbol, consistent with the backtest adapter's behavior (Feature 8.1 EC-4).
7. THE Universe_Rebalance_Scheduler SHALL check `kill_switch_event.is_set()` immediately BEFORE calling `generate_portfolio()` and again immediately after it returns. IF the kill switch is active at either checkpoint, THE scheduler SHALL discard any result and NOT proceed to delta computation or order submission.

---

### Requirement 7: Delta Computation Engine

**User Story:** As the execution engine, I want target portfolio weights converted to share-quantity deltas against current positions, so that only the net change is submitted as orders.

**Traceability:** US-06, EM-03

#### Acceptance Criteria

1. THE Delta_Computation_Engine SHALL convert each target weight to a target share quantity: `target_shares = floor((weight × portfolio_equity) / snapshot_price)` where `portfolio_equity` is obtained via `CapitalAllocator.get_capital_summary(strategy_name).allocated`, and `snapshot_price` is the snapshot price for that symbol collected in Requirement 3. All arithmetic SHALL use `decimal.Decimal` via `to_execution_decimal()` (tech_constraints.md §1). IF the `allocated` equity is zero or negative, THE Delta_Computation_Engine SHALL abort the delta computation for this strategy, log `[ORDER.MGMT] ERROR` with the strategy name and equity value, and skip the rebalance cycle.
2. THE Delta_Computation_Engine SHALL retrieve the current virtual position for each symbol from `VirtualLedger.get_position(strategy_name, symbol)` and compute the signed delta: `delta = target_shares - current_qty`. A positive delta means BUY, a negative delta means SELL.
3. IF the absolute delta for a symbol is zero (target equals current), THE Delta_Computation_Engine SHALL skip that symbol (no order needed) and log at DEBUG with `[ORDER.MGMT]` domain tag.
4. THE Delta_Computation_Engine SHALL produce a list of `(symbol, action, abs_quantity, limit_price)` tuples for all symbols with non-zero deltas, ordered with SELL (exit) orders before BUY (entry) orders so that capital freed by exits is available for Gate 7 (capital reservation) evaluation of subsequent entries. The `action` SHALL be `"BUY"` for positive delta and `"SELL"` for negative delta. The `limit_price` SHALL be the snapshot price for that symbol (used for DAY LMT orders).
5. IF a symbol appears in the current virtual ledger but NOT in the `PortfolioTarget.positions` (or has weight 0.0), THE Delta_Computation_Engine SHALL compute a full exit delta (sell all current shares). IF the exit symbol has no snapshot price (e.g., snapshot failed for that symbol), THE Delta_Computation_Engine SHALL use the `VirtualPosition.avg_entry_price` as the limit price for the exit order and log `[ORDER.MGMT] WARNING` indicating fallback pricing.
6. THE Delta_Computation_Engine SHALL use `math.floor()` for share quantity computation to avoid fractional shares. IF a floor operation produces zero shares for a symbol with a non-zero target weight, THE engine SHALL skip that symbol and log `[ORDER.MGMT] WARNING` indicating the weight is too small for whole-share allocation at the current price.
7. THE Delta_Computation_Engine SHALL attach the `rebalance_id` (UUID) to each delta entry for audit trail grouping.

---

### Requirement 8: Batch Order Submission

**User Story:** As the execution engine, I want all rebalance delta orders submitted through the existing ExecutionManager with bracket exemption and DAY TIF, so that universe orders follow the same write-ahead and risk gate patterns as single-symbol orders.

**Traceability:** US-06, US-08, execution_live.md §5, §7, §9

#### Acceptance Criteria

1. THE Universe_Rebalance_Scheduler SHALL submit each delta order to `ExecutionManager.submit_signal()` with the bracket policy determined by `config.execution.universe_bracket_policy` — either `BracketPolicy.EXEMPT` (default) or `BracketPolicy.MANDATORY` (when `"atr_bracket"` is configured, per Requirement 17).
2. THE Universe_Rebalance_Scheduler SHALL construct a `SignalOutput` for each delta order with: `signal` = 1 for BUY or -1 for SELL, `confidence` = `portfolio_target.confidence`, `target_position_size` = absolute delta quantity, and `metadata` = `SignalMetadata(stop_loss_price=<sentinel>, take_profit_price=<sentinel>)` where sentinel values are set to the snapshot price itself (Gate 9 is skipped for EXEMPT bracket policy, so these values are not used for bracket construction but must pass Pydantic validation `gt=0`).
3. THE Universe_Rebalance_Scheduler SHALL submit orders sequentially, respecting the shared rate limiter. Each order goes through the same 10-gate risk pipeline, with the following universe-specific gate behaviors per execution_live.md §9:
   - Gate 3 (No-fly zone): SKIPPED — universe strategies are exempt from session-close no-fly zone.
   - Gate 4 (Signal freshness): SKIPPED — universe rebalance signals are generated at wake time and executed immediately.
   - Gate 9 (Bracket check): SKIPPED when the strategy's resolved bracket policy is `"exempt"` (per Requirement 17). APPLIED when the resolved policy is `"atr_bracket"` — brackets attached and validated normally.
   - Gates 1, 2, 5, 6, 7, 8, 10: Apply unchanged.
4. THE Universe_Rebalance_Scheduler SHALL use `tif="DAY"` for all rebalance orders. Unfilled orders expire at market close. The next rebalance cycle recomputes the full delta from scratch.
5. THE Universe_Rebalance_Scheduler SHALL pass the `last_price` parameter to `submit_signal()` using the snapshot price for each symbol (used by Gate 8 price cap validation).
6. THE Universe_Rebalance_Scheduler SHALL pass the `timeframe` parameter as `"1 day"` for all universe orders (used by Gate 4 freshness lookup — though Gate 4 is skipped per AC-3, the parameter must still be valid).
7. THE Universe_Rebalance_Scheduler SHALL track the `OrderResult` for each submitted order. IF an order is rejected by the risk gate due to kill switch activation (Gate 1), THE scheduler SHALL abort ALL remaining order submissions immediately and exit the rebalance cycle. IF an order is rejected by any other gate, THE scheduler SHALL log `[ORDER.MGMT] WARNING` with the rejection reason and continue submitting remaining orders (partial rebalance is acceptable — a full rebalance retry occurs at the next scheduled wake).
8. WHEN all orders for a rebalance cycle have been submitted (or rejected), THE scheduler SHALL log `[STRATEGY.EXEC] INFO` with a summary: strategy name, rebalance_id, total orders attempted, accepted, rejected, and total notional value submitted.
9. THE Universe_Rebalance_Scheduler SHALL submit SELL (exit) orders before BUY (entry) orders within a single rebalance cycle, consistent with the delta ordering specified in Requirement 7 AC-4, so that capital freed by exits is available for Gate 7 (capital reservation) evaluation of subsequent entries.
10. IF a gateway connection failure, write-ahead audit commit failure, or `SignalOutput` validation error occurs during order submission, THE scheduler SHALL abort all remaining order submissions for this rebalance cycle, log `[ORDER.MGMT] CRITICAL` with the failure type and rebalance_id, and send a Telegram CRITICAL alert. Orders already submitted in this cycle remain live on the exchange.

---

### Requirement 9: Order Submission Deadline Guard

**User Story:** As a live system operator, I want the system to abort a rebalance if processing exceeds the order submission deadline, so that orders are not submitted too close to or after market close.

**Traceability:** execution_live.md §4

#### Acceptance Criteria

1. THE Universe_Rebalance_Scheduler SHALL enforce a configurable order submission deadline (default: 15:55 US/Eastern, same as the single-symbol no-fly zone start) beyond which no new rebalance orders may be submitted.
2. THE Universe_Rebalance_Scheduler SHALL check the current time against the deadline BEFORE each individual order submission. IF the deadline has passed, THE scheduler SHALL abort the remaining orders in the current rebalance cycle, log `[STRATEGY.EXEC] CRITICAL` including the strategy name, rebalance_id, number of orders submitted vs remaining, and elapsed time since wake, and send a Telegram CRITICAL alert.
3. THE Universe_Rebalance_Scheduler SHALL check the deadline BEFORE starting the snapshot collection phase. IF the current time is already past the deadline at wake time (e.g., system started late), THE scheduler SHALL skip the rebalance entirely, log `[STRATEGY.EXEC] WARNING`, and wait for the next scheduled wake.
4. WHEN a rebalance is aborted due to deadline, orders already submitted in this cycle remain on the exchange (DAY TIF — they expire at close). The next rebalance cycle recomputes full deltas, accounting for any fills from the partial submission.

---

### Requirement 10: Automated EOD Data Refresh

**User Story:** As a live system operator, I want the system to automatically download the latest daily bars for all universe symbols after market close, so that the next rebalance cycle has fresh data without manual intervention.

**Traceability:** US-05 (modified), DI-01

#### Acceptance Criteria

1. THE EOD_Refresh_Task SHALL run daily at a configurable post-close time (default: 16:30 US/Eastern) within the `live.py` process as an independent `asyncio.Task` within the same `TaskGroup`.
2. WHEN the EOD refresh triggers, THE task SHALL collect the union of all `universe_symbols` across all active universe strategies (deduplicating symbols that appear in multiple universes).
3. FOR each unique symbol, THE EOD_Refresh_Task SHALL call `gateway.request_historical_data()` with a `req_id` from `RequestIdDispenser`, `durationStr="1 D"`, `barSizeSetting="1 day"`, `whatToShow="TRADES"`, `useRTH=1`, `formatDate=2`, `endDateTime=""` (current time).
4. THE EOD_Refresh_Task SHALL enforce 11-second pacing between `reqHistoricalData` calls per data_pipeline.md §1. Each request SHALL have a 30-second response timeout. Concurrent outstanding `reqHistoricalData` requests SHALL be limited to 6 via `asyncio.Semaphore` (data_pipeline.md §1). For 500 unique symbols, the full refresh takes approximately 92 minutes.
5. WHEN a daily bar is received (via `HistoricalDataEvent` and `HistoricalDataEndEvent` callbacks), THE EOD_Refresh_Task SHALL write it to ParquetStore via `ParquetStore.write(df, symbol, sec_type, bar_size="1 day")` — this is a scoped exception to the entry-point isolation rule (live.py writing to ParquetStore), documented in design.md.
6. BEFORE writing a received bar to ParquetStore, THE EOD_Refresh_Task SHALL validate the bar against the canonical DataFrame schema (data_pipeline.md §5): (a) all 5 OHLCV columns present and non-null, (b) timestamp is timezone-aware UTC, (c) open/high/low/close are positive finite floats, (d) volume is non-negative. IF validation fails, THE task SHALL discard the bar, log `[SYSTEM.DATA] WARNING` with the symbol and the specific validation failure, and skip the ParquetStore write for that symbol. This prevents malformed IBKR responses from corrupting the historical data store.
7. IF `reqHistoricalData` fails for a symbol, THE EOD_Refresh_Task SHALL handle per error code classification (data_pipeline.md §8): error 162 (pacing violation) → wait 60 seconds, retry once, skip on second failure; error 321 (server error) → retry up to 3 times with 30-second waits between retries; error 366 (no data found) → log `[SYSTEM.DATA] INFO`, record as expected gap, skip; error 354 (not subscribed) → log `[SYSTEM.DATA] WARNING`, permanently skip symbol for this refresh cycle. All failures SHALL be logged with the symbol and error code. THE task SHALL NOT abort the full refresh for any single symbol failure.
8. WHEN the EOD refresh completes, THE task SHALL log `[SYSTEM.DATA] INFO` with: total symbols processed, successful, failed, and elapsed time.
9. THE EOD_Refresh_Task SHALL be cancellable during graceful shutdown. Any in-progress `reqHistoricalData` call is abandoned (gateway handles cleanup).
10. THE EOD_Refresh_Task SHALL skip execution on weekends (Saturday/Sunday). Holiday detection deferred — all weekdays trigger the refresh.
11. THE EOD_Refresh_Task SHALL NOT interfere with the rebalance scheduler — if a rebalance is in progress when the EOD refresh is scheduled to start, the refresh SHALL wait a maximum of 30 minutes for the rebalance to complete before issuing `reqHistoricalData` calls, to avoid contention on the rate limiter and janus queue. IF the rebalance lock cannot be acquired within 30 minutes, THE EOD_Refresh_Task SHALL skip the refresh for that day, log `[SYSTEM.DATA] WARNING` with reason `"rebalance lock acquisition timeout"`, and resume sleeping until the next scheduled trigger. THE refresh SHALL NOT wait indefinitely.
12. IF no active universe strategies are configured at the time the EOD refresh is scheduled, THE EOD_Refresh_Task SHALL skip execution, log `[SYSTEM.DATA] INFO` indicating "No universe symbols to refresh", and schedule the next day's refresh.
13. IF the gateway connection is lost during an in-progress EOD refresh (detected via gateway disconnected state or connection error callback), THEN THE EOD_Refresh_Task SHALL abort the remaining symbols without retrying, log `[SYSTEM.DATA] WARNING` with the count of symbols completed versus symbols remaining, and NOT attempt the aborted symbols again during this cycle. The next scheduled daily trigger SHALL attempt all symbols from scratch. This prevents 500 × 30-second timeouts from cascading into a multi-hour hang.
14. THE EOD_Refresh_Task SHALL support a configurable retry pass at a separate time (default: 08:00 US/Eastern, read from `config.execution.eod_refresh_retry_time_et`), gated by `config.execution.eod_refresh_retry_enabled` (default: `true`). WHEN the retry triggers, THE task SHALL check freshness for each universe symbol — only symbols whose latest bar in ParquetStore is older than T-1 (same freshness check as Requirement 5 AC-1) are included in the retry set. IF the retry set is empty (all symbols fresh from the primary refresh), THE task SHALL log `[SYSTEM.DATA] INFO` with reason `"all symbols fresh — retry not needed"` and go back to sleep. IF the retry set is non-empty, THE task SHALL fetch the missing daily bars using the same `reqHistoricalData` pattern and pacing as the primary refresh (AC-3 through AC-7). THE retry pass SHALL log `[SYSTEM.DATA] INFO` at completion with the count of symbols retried, succeeded, and still failed.
15. IF symbols still fail after the retry pass, THE EOD_Refresh_Task SHALL log `[SYSTEM.DATA] WARNING` listing the symbols that remain stale after both the primary and retry attempts. These symbols will be caught by the inline refresh mechanism (Requirement 5 AC-2) at rebalance time if the count is within `stale_inline_refresh_max`, or will contribute to the `min_fresh_data_pct` abort threshold (Requirement 5 AC-3) if too many remain stale.

---

### Requirement 11: Risk Gate Universe Modifications

**User Story:** As the system architect, I want the risk gate to skip inapplicable gates for universe strategies, so that universe orders are not incorrectly rejected by single-symbol-specific checks.

**Traceability:** execution_live.md §9 universe modifications

#### Acceptance Criteria

1. THE Risk_Gate SHALL accept an optional `strategy_type: str` parameter (default: `"single_symbol"`) in its `evaluate()` method. WHEN `strategy_type == "universe"`, the following gate modifications apply:
   - **Gate 3 (No-fly zone)**: SKIPPED — universe strategies use scheduled rebalance times and are exempt from session-close no-fly zone (execution_live.md §4).
   - **Gate 4 (Signal freshness)**: SKIPPED — universe rebalance signals are generated at wake time and submitted immediately (execution_live.md §4).
   - **Gate 9 (Bracket check)**: SKIPPED when the strategy's resolved bracket policy is `"exempt"`. APPLIED when the resolved policy is `"atr_bracket"` — brackets are attached and validated normally.

   Each skipped gate SHALL be logged at DEBUG level with `[ORDER.MGMT]` domain tag, the gate number, and reason `"skipped for universe strategy"`.
2. THE Risk_Gate SHALL apply Gates 1, 2, 5, 6, 7, 8, and 10 unchanged to universe strategy orders.
3. THE Risk_Gate SHALL log the `strategy_type` in every rejection log entry and every gate-skip decision so that universe-specific gate behavior is fully auditable.

---

### Requirement 12: Fill Processing and Virtual Ledger Updates

**User Story:** As the execution engine, I want fills from universe strategy orders routed to the correct strategy's virtual ledger, so that position tracking and PnL accounting are accurate.

**Traceability:** EM-04, contracts.md §10

#### Acceptance Criteria

1. WHEN an `order_status` callback arrives for a universe strategy order, THE Execution_Manager SHALL update the virtual ledger for that strategy+symbol position using the existing fill processing path (no universe-specific logic needed — the virtual ledger is keyed by `strategy_name` + `symbol`).
2. WHEN a fill event is processed for a universe strategy order, THE Execution_Manager SHALL call `strategy.on_fill(fill_event_dict)` on the registered universe strategy instance as an informational notification. The return value SHALL be `None` and SHALL NOT influence execution. IF `on_fill()` raises an exception, THE Execution_Manager SHALL catch it, log `[STRATEGY.EXEC] WARNING` with the strategy name, exception type, and fill details, and continue processing — fill callback exceptions SHALL NOT affect the fill's ledger update or subsequent order processing.
3. THE VirtualLedger SHALL track universe strategy positions independently from single-symbol strategy positions. IF both a universe strategy and a single-symbol strategy hold the same symbol, both positions are tracked separately per contracts.md §10.
4. WHEN a DAY-TIF rebalance order is cancelled at market close without filling, THE Execution_Manager SHALL update the `order_audit` row to `status='CANCELLED'` via the existing `on_order_status()` flow. The next rebalance cycle recomputes full deltas accounting for the unfilled order.
5. WHEN a DAY-TIF rebalance order is partially filled, THE Virtual_Ledger SHALL update the position for the filled portion only (consistent with existing partial fill handling in Requirement 7 of Feature 4.4). The remaining unfilled portion expires at close and is recaptured by the next rebalance delta computation.

---

### Requirement 13: Universe Strategy Isolation

**User Story:** As a live system operator, I want a failing universe strategy to be surgically removed from the rebalance schedule without affecting other strategies, so that one bad universe strategy cannot disrupt the live process.

**Traceability:** execution_live.md §2, contracts.md §13

#### Acceptance Criteria

1. WHEN isolation is triggered for a universe strategy (3 consecutive rebalance failures per Requirement 6 AC-4, `PortfolioTarget` validation failure per Requirement 6 AC-3, or unhandled exception outside `generate_portfolio()`), THE Universe_Rebalance_Scheduler SHALL execute: (a) transition state to `isolated` via `StatePersistence.transition_state()`, (b) cancel all open orders for the strategy via `ExecutionManager`, (c) remove the strategy from the internal `_active_universe_strategies` dict, (d) deregister from `ExecutionManager._strategy_registry`, (e) log `[STRATEGY.EXEC] CRITICAL` with the isolation reason, strategy name, and current positions, (f) send HIGH-priority alert via notifier.
2. WHEN a universe strategy's `isolation_count` in the `strategy_state` table reaches 3 (incremented by `StatePersistence.transition_state()` per Feature 4.5 Requirement 5 AC-5), THE Universe_Rebalance_Scheduler SHALL auto-transition it to `disabled` with reason `"max_isolation_count_reached"`.
3. THE Universe_Rebalance_Scheduler SHALL NOT halt the entire process or cancel other strategies' rebalance cycles when isolating a single universe strategy.
4. WHILE a universe strategy is in `isolated` or `disabled` state, THE Universe_Rebalance_Scheduler SHALL NOT schedule rebalance cycles for it.
5. THE Universe_Rebalance_Scheduler SHALL retain isolated strategy positions in the virtual ledger so that account-level risk calculations continue to include those positions.

---

### Requirement 14: Kill Switch Integration

**User Story:** As the system, I want all universe rebalance processing to halt immediately when the kill switch fires, so that no new orders are submitted during an emergency.

**Traceability:** KS-01–KS-05, tech_constraints.md §9

#### Acceptance Criteria

1. WHILE `kill_switch_event.is_set()` is True, THE Universe_Rebalance_Scheduler SHALL halt all rebalance cycles immediately — no snapshot collection, no `generate_portfolio()` invocations, no order submissions.
2. WHEN the kill switch fires during an active rebalance cycle, THE Universe_Rebalance_Scheduler SHALL abort the cycle at the earliest safe point (after any in-progress `generate_portfolio()` completes, but before submitting any orders from its result).
3. THE Universe_Rebalance_Scheduler SHALL check `kill_switch_event.is_set()` at the following checkpoints: (a) before starting each rebalance cycle, (b) before and after `generate_portfolio()` (per Requirement 6 AC-7), (c) during snapshot collection (per Requirement 3 AC-8), (d) before each individual order submission.
4. THE Universe_Rebalance_Scheduler SHALL NOT attempt to restart or reactivate universe strategies after kill switch activation.

---

### Requirement 15: Rebalance Cycle Audit Tagging

**User Story:** As a live system operator, I want all orders from a single rebalance cycle linked by a unique identifier, so that I can reconstruct and analyze complete rebalance events.

**Traceability:** User decision Q6 (rebalance_id tagging and order audit logging are in scope; theoretical PnL comparison deferred to a separate feature)

#### Acceptance Criteria

1. THE Universe_Rebalance_Scheduler SHALL generate a unique `rebalance_id` (UUID4 string) at the start of each rebalance cycle.
2. THE `rebalance_id` SHALL be stored in the `order_audit` table for every order submitted in that cycle via a dedicated `rebalance_id TEXT` column added to the `order_audit` schema. THE column SHALL NOT repurpose the existing `rejection_reason` column, which retains its original purpose for gate rejection descriptions. The column SHALL be NULLable (NULL for non-rebalance orders from single-symbol strategies).
3. THE `rebalance_id` SHALL be logged in every `[ORDER.MGMT]` and `[STRATEGY.EXEC]` log entry associated with the rebalance cycle, enabling log correlation.

---

### Requirement 16: Config Schema Extensions

**User Story:** As a live system operator, I want new config keys for universe rebalance timing and EOD refresh, so that I can configure the scheduler's behavior via `config.yaml`.

**Traceability:** US-03, US-04

#### Acceptance Criteria

1. THE Config_System SHALL add a new `UniverseExecutionConfig` Pydantic model (or extend `ExecutionConfig`) with the following fields:
   - `universe_strategies: list[str]` (default: `[]`) — ordered list of universe strategy module stem names to activate. Each entry is a module stem name (e.g., `"momentum_large_cap"`) resolved to `src/strategy/implementations/{name}.py` at activation time. THE Config_System SHALL validate at startup that each entry resolves to an importable class that is a subclass of `BaseUniverseStrategy`; unresolvable entries SHALL raise `ConfigurationError`. Each entry in `universe_strategies` SHALL be validated against the strategy name pattern `^[a-z][a-z0-9_]{0,63}$` at config load time. IF any entry contains path separators (`/`, `\`), dots (`.`), or characters outside the allowed pattern, THEN THE Config_System SHALL raise a `ConfigurationError` identifying the invalid entry. This prevents path traversal in module resolution.
   - `daily_wake_time_et: str` (default: `"15:30"`, format `"HH:MM"`) — daily rebalance wake time in US/Eastern.
   - `weekly_rebalance_day: int` (default: `0` = Monday, range 0-4 for Mon-Fri) — day of week for weekly rebalance.
   - `order_submission_deadline_et: str` (default: `"15:55"`, format `"HH:MM"`) — deadline for submitting rebalance orders.
   - `eod_refresh_time_et: str` (default: `"16:30"`, format `"HH:MM"`) — time to start the EOD data refresh.
   - `eod_refresh_enabled: bool` (default: `true`) — toggle for the EOD refresh task.
   - `snapshot_timeout_sec: int` (default: `10`, ge: 1) — per-symbol snapshot request timeout.
   - `snapshot_failure_alert_threshold_pct: float` (default: `0.0`, range: 0.0 to 100.0 inclusive) — percentage of snapshot failures that triggers a Telegram CRITICAL alert. Default 0.0 means alert on any failure. Set higher (e.g., 10.0) to suppress alerts for small numbers of failures.
   - `stale_inline_refresh_max: int` (default: `10`, range: 0-50) — maximum number of stale symbols to attempt inline refresh for during the staleness check. Set to 0 to disable inline refresh (always exclude stale symbols).
   - `min_fresh_data_pct: float` (default: `90.0`, range: 0.0 exclusive to 100.0 inclusive) — minimum percentage of universe symbols that must have fresh data (latest bar ≥ T-1) after inline refresh attempts for the rebalance to proceed. Below this threshold, the rebalance is aborted. Set to a lower value (e.g., 50.0) if the strategy can tolerate partial universe data. Must be > 0.0 (a value of 0.0 would allow rebalancing with zero data, which is nonsensical — Requirement 4 AC-7 already catches the all-excluded case).
   - `universe_bracket_overrides: dict[str, UniverseBracketOverrideConfig]` (default: `{}`) — per-strategy bracket configuration. Each key is a strategy name, each value is a `UniverseBracketOverrideConfig` with fields: `bracket_policy: str` (required, values: `"exempt"` or `"atr_bracket"`), `atr_period: int` (default: 14, ge: 2), `stop_loss_atr_multiplier: float` (default: 2.0, gt: 0.0), `take_profit_atr_multiplier: float` (default: 3.0, gt: 0.0). The ATR fields are only used when `bracket_policy == "atr_bracket"`.
   - `eod_refresh_retry_time_et: str` (default: `"08:00"`, format `"HH:MM"` 24-hour) — time for the morning retry pass of the EOD data refresh. Only symbols that failed the primary refresh are retried.
   - `eod_refresh_retry_enabled: bool` (default: `true`) — toggle for the morning retry pass. Set to `false` to disable.
2. THE Config_System SHALL validate that `daily_wake_time_et` is before `order_submission_deadline_et` (the wake must precede the deadline). IF violated, THE Config_System SHALL raise a `ConfigurationError` at startup.
3. THE Config_System SHALL validate that `weekly_rebalance_day` is in range 0-4 (Monday through Friday). IF out of range, raise `ConfigurationError`.
4. THE Config_System SHALL validate that `eod_refresh_time_et` is after `order_submission_deadline_et` (refresh must not compete with active rebalance). IF violated, raise `ConfigurationError`.
5. THE Config_System SHALL warn at config load time for any key in `universe_strategies` that does not appear in `capital.strategy_weights`, indicating a potential missing capital allocation.
6. THE Config_System SHALL validate that all `HH:MM` format time strings (`daily_wake_time_et`, `order_submission_deadline_et`, `eod_refresh_time_et`, `eod_refresh_retry_time_et`) match the pattern `^([01]\d|2[0-3]):[0-5]\d$`. Invalid format SHALL raise `ConfigurationError` at startup.
7. IF `eod_refresh_retry_enabled` is `true`, THE Config_System SHALL validate that `eod_refresh_retry_time_et` is strictly before `daily_wake_time_et` (the retry must complete before the rebalance wake). IF violated, raise `ConfigurationError`.

> **Note**: The CLI `--universe` argument (Requirement 19) consumes the `universe_strategies` config key defined in AC-1. No additional config keys are required for CLI universe data management.

---

### Requirement 17: Configurable Bracket Policy for Universe Orders

**User Story:** As a live system operator, I want to optionally attach ATR-based stop-loss and take-profit brackets to universe strategy orders, so that positions are protected between rebalance cycles when market conditions warrant it.

**Traceability:** US-08, execution_live.md §5

#### Acceptance Criteria

1. THE Universe_Rebalance_Scheduler SHALL determine the bracket policy for each universe strategy by resolving in order: (a) `config.execution.universe_bracket_overrides.{strategy.name}.bracket_policy` if present (per-strategy config override), (b) the strategy's `bracket_policy` property (strategy-declared default — `BaseUniverseStrategy` provides a default return value of `"exempt"`), (c) `"exempt"` as the final fallback. This resolution order means config overrides take precedence over strategy code, and strategy code takes precedence over the system default.
2. WHEN the strategy's resolved bracket policy is `"exempt"` (per AC-1 resolution order), THE scheduler SHALL submit orders with `bracket_policy=BracketPolicy.EXEMPT` as currently specified — no SL/TP brackets attached. Gate 9 is skipped.
3. WHEN a strategy's resolved bracket policy is `"atr_bracket"`, THE scheduler SHALL read ATR parameters from the per-strategy config override if present (`config.execution.universe_bracket_overrides.{strategy.name}.atr_period`, `.stop_loss_atr_multiplier`, `.take_profit_atr_multiplier`), falling back to system-wide defaults: `atr_period=14`, `stop_loss_atr_multiplier=2.0`, `take_profit_atr_multiplier=3.0`. THE scheduler SHALL compute dynamic SL/TP prices using the ATR indicator from `src/indicators/core.atr()` applied to the symbol's daily OHLCV data.
4. WHEN the strategy's resolved bracket policy is `"atr_bracket"`, THE scheduler SHALL compute: for BUY orders, `stop_loss_price = snapshot_price - (ATR × stop_loss_multiplier)` and `take_profit_price = snapshot_price + (ATR × take_profit_multiplier)`; for SELL orders, `stop_loss_price = snapshot_price + (ATR × stop_loss_multiplier)` and `take_profit_price = snapshot_price - (ATR × take_profit_multiplier)`. All prices SHALL use `decimal.Decimal` via `to_execution_decimal()`.
5. WHEN the strategy's resolved bracket policy is `"atr_bracket"`, THE scheduler SHALL submit orders with `bracket_policy=BracketPolicy.MANDATORY` and populate `SignalMetadata.stop_loss_price` and `SignalMetadata.take_profit_price` with the computed values. Gate 9 (bracket check) SHALL NOT be skipped.
6. WHEN the strategy's resolved bracket policy is `"atr_bracket"` and a rebalance cycle resizes or exits a position that has active bracket children (GTC orders from a prior rebalance), THE scheduler SHALL cancel the existing bracket orders for that symbol before submitting the new delta order with updated brackets. This cancel-then-resubmit pattern ensures bracket levels always match the current position size.
7. IF ATR cannot be computed for a symbol (insufficient historical data — fewer than `atr_period + 1` bars), THEN THE scheduler SHALL fall back to `BracketPolicy.EXEMPT` for that symbol only, log `[ORDER.MGMT] WARNING` with the symbol and reason, and submit without brackets.

---

### Requirement 18: Boot Reconciliation Integration

**User Story:** As the live process, I want universe strategy positions reconciled at boot alongside single-symbol strategy positions, so that the system recovers correctly after a restart.

**Traceability:** SR-01, contracts.md §12, execution_live.md §8

#### Acceptance Criteria

1. THE existing boot reconciliation process (Feature 4.6) SHALL include universe strategy positions in the position verification formula: `sum(virtual_qty per symbol across ALL strategies — both single-symbol and universe) == physical_qty per symbol`.
2. THE Universe_Rebalance_Scheduler SHALL NOT activate any universe strategy or schedule any rebalance cycle until boot reconciliation passes (Requirement 1 AC-5).
3. WHEN universe strategy positions are rehydrated from `live_state.sqlite` by `StatePersistence.rehydrate_positions()`, THE positions SHALL be loaded into the VirtualLedger under the universe strategy's `name` key, same as single-symbol positions.
4. IF any DAY-TIF rebalance orders from the previous session were open at shutdown, they will have expired at market close. Boot reconciliation's `reqAllOpenOrders()` call will NOT find them. THE reconciliation process SHALL handle this gracefully — local `order_audit` rows with `status='SUBMITTED'` for expired DAY-TIF orders are resolved by the existing downtime fill/cancel recovery logic in Feature 4.6 (which updates local records to match broker state after reconnection).
5. IF a universe strategy has been removed from `config.execution.universe_strategies` between restarts but still has positions in `live_state.sqlite`, THE boot reconciliation process SHALL rehydrate those orphaned positions into the VirtualLedger, include them in the position verification formula, and log `[STRATEGY.EXEC] WARNING` indicating orphaned positions for a removed strategy. Orphaned positions SHALL NOT block boot reconciliation pass or scheduler activation for other strategies — the reconciliation sum includes orphaned positions (the physical position is real at the broker), so the formula passes if the physical total equals the virtual sum including orphaned quantities. The WARNING is informational, notifying the operator that positions exist with no configured strategy managing them. The operator must manually flatten those positions — the system SHALL NOT auto-flatten positions for removed strategies.

---

### Requirement 19: CLI Universe Download & Update Arguments

**User Story:** As a live system operator, I want to download or update historical data for all symbols in a universe strategy with a single CLI command, so that I can keep universe data fresh via scheduled cron jobs without manually listing hundreds of symbols.

**Traceability:** DI-01, US-05

#### Acceptance Criteria

1. THE `research.py download` subcommand SHALL accept a new `--universe` argument (type: `str`) that is mutually exclusive with the existing `--symbols` argument. WHEN `--universe` is provided, THE command SHALL resolve the universe strategy's symbol list and use it as the download target.
2. WHEN `--universe` is set to a strategy name (e.g., `"momentum_large_cap"`), THE command SHALL: (a) resolve the strategy class using `load_strategy_class()` from `src/strategy/validation_gate.py`, then verify the returned class satisfies `issubclass(cls, BaseUniverseStrategy)` — rejecting with exit code 1 if the module contains only `BaseStrategy` subclasses or no strategy class at all, (b) instantiate the strategy, (c) read `strategy.universe_symbols` to obtain the full symbol list, (d) pass the symbol list to the existing `StandaloneDownloadService.run_batch()` pipeline. IF the strategy module cannot be found or does not contain a `BaseUniverseStrategy` subclass, THE command SHALL exit with code 1 and a descriptive error message.
3. WHEN `--universe` is set to the special value `"all"`, THE command SHALL discover all universe strategy names from `config.execution.universe_strategies`, resolve each strategy class, collect the union of all `universe_symbols` (deduplicating symbols that appear in multiple universes), and download for the merged set.
4. THE `--universe` argument SHALL default the `--bar-size` to `"1 day"` when not explicitly specified (universe strategies consume daily data). THE `--sec-type` default remains `"STK"` unless overridden.
5. THE `research.py update` subcommand SHALL accept the same `--universe` argument with the same resolution logic (AC-1 through AC-3). WHEN `--universe` is provided, THE command SHALL filter the MetadataIndex to only update symbols in the resolved universe set, using the existing `_update_contract_group()` infrastructure.
6. THE `--universe` argument handler SHALL reside in `src/cli/research/commands.py` alongside the existing `_cmd_download()` and `_cmd_update()` handlers. The strategy resolution logic SHALL be extracted into a shared helper `_resolve_universe_symbols(universe_arg: str, config: SystemConfig) -> list[str]` to avoid duplication between download and update commands.
7. IF `--universe all` is specified but `config.execution.universe_strategies` is empty, THE command SHALL exit with code 0 and log `[SYSTEM.DATA] INFO` "No universe strategies configured — nothing to download."
8. THE command SHALL log `[SYSTEM.DATA] INFO` at the start indicating the resolved symbol count: "Resolved {N} symbols from universe strategy '{name}'" or "Resolved {N} unique symbols from {M} universe strategies" for `--universe all`.

---

### Requirement 20: Package Structure and Exports

**User Story:** As the system architect, I want new modules registered with proper `__init__.py` exports, so that downstream features can import universe execution components cleanly.

**Traceability:** architecture.md §9

#### Acceptance Criteria

1. THE Feature SHALL create `src/execution/universe_scheduler.py` containing `UniverseRebalanceScheduler`, `EODRefreshTask`, and related internal classes.
2. THE `src/execution/__init__.py` SHALL be updated to include new public names in its alphabetically sorted `__all__` list.
3. THE new module SHALL NOT import from `src/backtest/` (architecture.md §4 cross-contamination prevention).
4. THE new module SHALL import from `src/core/`, `src/strategy/`, `src/data/`, `src/gateway/`, and `src/notifications/` as needed per the permitted dependency DAG (architecture.md §4).
5. THE `universe_scheduler.py` module SHALL define a module-level `__all__` list containing all public names exported by that module (architecture.md §9).
6. THE `_resolve_universe_symbols()` helper function (Requirement 19 AC-6) SHALL reside in `src/cli/research/commands.py` — an existing file. No new module is required for CLI universe resolution.

---

## Non-Functional Requirements

### NFR-1: Performance

1. THE snapshot collection for 500 symbols SHALL complete within 15 seconds (10s at 50 msg/sec + 5s buffer for response collection).
2. THE data loading phase (ParquetStore reads for up to 500 symbols) SHALL complete within 5 seconds on SSD storage. Each Parquet file read averages 2-5ms for a single-symbol daily OHLCV file.
3. THE delta computation for 500 symbols SHALL complete within 100 milliseconds (pure `Decimal` arithmetic, no I/O).
4. THE batch order submission for 20 orders (typical rebalance output) SHALL complete within 2 seconds (including rate limiter waits and write-ahead commits).
5. THE total wake-to-last-order-submitted time for a typical rebalance cycle (500-symbol universe, 20 deltas), EXCLUDING `generate_portfolio()` compute time, SHALL be under 120 seconds of overhead (snapshot: 15s, data load: 2s, delta: 0.1s, submission: 2s, margins: ~100s). The ~100-second margin between worst-case component sums (~20s) and the 120s budget absorbs rate limiter backoff variability, pacing delays, and retry overhead. Combined with the worst-case `generate_portfolio()` timeout of 120 seconds, the total cycle time of ~240 seconds fits well within the ~25 minute (1500s) window between default wake (15:30) and deadline (15:55).
6. THE EOD refresh for 500 symbols at 11-second pacing SHALL complete within 100 minutes. This is acceptable given the post-close timing (starting 16:30, completing before ~18:10).

### NFR-2: Reliability

1. THE Universe_Rebalance_Scheduler SHALL survive any single strategy failure without affecting other strategies or the single-symbol dispatcher.
2. THE system SHALL handle unclean process termination and recover via boot reconciliation. All DAY-TIF orders expire at close, eliminating phantom order risk on restart.
3. THE EOD_Refresh_Task SHALL complete even if individual symbols fail — partial refresh is preferred over no refresh.

### NFR-3: Security

1. THE system SHALL NOT log any secret values, API keys, or tokens.
2. All database paths SHALL be derived from configuration, never hardcoded.
3. Strategy source files SHALL pass the existing AST security scan before instantiation.

### NFR-4: Test Coverage

1. THE `src/execution/universe_scheduler.py` module SHALL achieve 100% line coverage via `pytest-cov` as part of the live order path critical path (tech_constraints.md §5).
2. ALL tests SHALL use `tmp_path` fixtures for SQLite databases — no test SHALL write to the project's `data/` directory.
3. ALL IBKR interactions (snapshots, historical data, order submission) SHALL be testable via mocks without a live TWS connection (spec_generation_framework.md §5a).

### NFR-5: Thread Safety

1. THE Universe_Rebalance_Scheduler SHALL run entirely within the asyncio event loop thread. No `threading.Lock` usage except via existing components (`OrderIdDispenser`, `RequestIdDispenser`).
2. THE scheduler SHALL NOT access shared mutable state from the ibapi callback thread — all IBKR data arrives via janus queue.

### NFR-6: Cross-Platform

1. All file paths SHALL use `pathlib.Path` (tech_constraints.md §7).
2. No OS-specific code SHALL be introduced.
3. Timezone handling SHALL use `zoneinfo.ZoneInfo("US/Eastern")` for DST-aware conversion (consistent with existing dispatcher code).

---

## Edge Cases & Failure Modes

### EC-1: No Universe Strategies Configured
- `config.execution.universe_strategies` is empty.
- Behavior: Scheduler logs INFO and idles. No rebalance cycles scheduled. EOD refresh task also idles (no symbols to refresh).

### EC-2: All Snapshots Fail
- Network outage or IBKR subscription issue prevents any snapshot collection.
- Behavior: Rebalance cycle aborted. CRITICAL log + Telegram alert. Positions unchanged. Retry at next scheduled wake.

### EC-3: generate_portfolio() Returns Empty Positions
- Strategy goes to 100% cash.
- Behavior: Delta engine computes SELL deltas for all currently held symbols. All-cash is a valid portfolio target.

### EC-4: generate_portfolio() Returns Position Not in Universe
- Strategy returns a symbol not in its own `universe_symbols`.
- Behavior: Offending symbol filtered out with WARNING log. Remaining valid positions processed normally.

### EC-5: Symbol in Virtual Ledger but Not in PortfolioTarget
- Previously held symbol no longer in target portfolio.
- Behavior: Full exit delta computed. Sell order submitted for entire position.

### EC-6: Partial Fill Then Day Expiry
- Order partially fills 50 of 100 shares, then expires at close.
- Behavior: Virtual ledger reflects 50-share fill. Next rebalance recomputes delta from updated position. The 50 unfilled shares appear as a delta at next rebalance.

### EC-7: Kill Switch During Rebalance
- Kill switch fires between snapshot collection and order submission.
- Behavior: Orders not submitted. `generate_portfolio()` result discarded. Kill switch liquidation protocol takes over.

### EC-8: EOD Refresh Fails for Some Symbols
- reqHistoricalData returns error for 10 of 500 symbols.
- Behavior: 490 symbols refreshed. 10 logged as WARNING. Staleness guard at next rebalance blocks those 10 symbols (or aborts if >50% stale).

### EC-9: Two Universe Strategies Share Symbols
- `momentum_large_cap` and `value_quality` both hold AAPL.
- Behavior: Virtual ledger tracks both positions independently. Both strategies' AAPL exposure is included in portfolio concentration checks (Gate 6). Physical position at broker is the algebraic sum of both virtual positions.

### EC-10: Wake Time After Early Close
- Market closes at 13:00 ET on a half-day, but wake time is configured at 15:30 ET.
- Behavior: Rebalance wake fires at 15:30 ET, but snapshots will fail (market closed) or return stale prices. Staleness guard blocks the rebalance if data is too old. Early-close detection via `ContractDetails.tradingHours` is the preferred mechanism (same approach as single-symbol dispatcher Feature 5.1 Requirement 8 AC-9); fallback: rebalance aborted on snapshot failures.

### EC-11: Rebalance Deadline Exceeded
- Snapshot collection + signal generation takes longer than expected.
- Behavior: Deadline guard aborts remaining order submissions. Orders already submitted remain live (DAY TIF). CRITICAL log + Telegram alert. Next rebalance computes fresh deltas.

### EC-12: Account Equity Not Available
- `CapitalAllocator.validate_activation()` raises because `update_account_equity()` hasn't been called yet.
- Behavior: Strategy cannot activate. Remains in `promoted` state until equity arrives.

### EC-13: Universe Strategy Reaches 3rd Isolation
- `isolation_count` reaches 3.
- Behavior: Auto-transition to `disabled`. CRITICAL log. Strategy removed from rebalance schedule. Positions remain tracked for risk monitoring.

### EC-14: Concurrent Rebalance and Single-Symbol Signal
- Universe rebalance submits orders for AAPL while a single-symbol strategy also submits an AAPL order.
- Behavior: Both orders processed independently by `ExecutionManager`. Virtual ledger updates are per-strategy. Rate limiter serializes outbound messages. No conflict.

### EC-15: EOD Refresh During Active Rebalance
- Rebalance cycle running when EOD refresh time arrives.
- Behavior: EOD refresh waits until rebalance completes before issuing `reqHistoricalData` calls (Requirement 10 AC-10).

### EC-16: Strategy Source File Changes Between Restarts
- Operator modifies a universe strategy's code between process restarts.
- Behavior: `validation_gate.validate_strategy_module()` re-validates on activation. If validation passes, the new code runs. Source hash tracked in the strategy registry for audit purposes.

### EC-17: Universe Strategy Name Collides with Single-Symbol Strategy Name
- A universe strategy has the same `name` property as an already-registered single-symbol strategy in `ExecutionManager._strategy_registry`.
- Behavior: Activation refused at Requirement 1 AC-7 step (f). `[STRATEGY.EXEC] ERROR` logged with both strategy names and types. Universe strategy remains in `promoted` state — operator must rename one of the strategies.

### EC-18: Snapshot Price Moves Significantly Before Gate 8 Evaluation
- Snapshot price collected at 15:31, but by the time the order reaches Gate 8 at 15:32, the actual market price has moved beyond the 0.5% cap threshold.
- Behavior: Gate 8 rejects the order using the snapshot price as the reference (the `last_price` passed to `submit_signal()`). The delta is recaptured at the next rebalance cycle. This is acceptable because universe strategy rebalance orders are DAY LMT at the snapshot price — if the market has moved significantly, the limit order may not fill anyway.

### EC-19: Removed Universe Strategy Still Has Positions
- A universe strategy is removed from `config.execution.universe_strategies` between restarts, but its positions remain in `live_state.sqlite`.
- Behavior: Boot reconciliation rehydrates orphaned positions (Requirement 18 AC-5), includes them in the position verification formula, and logs `[STRATEGY.EXEC] WARNING`. The system does NOT auto-flatten — operator must manually flatten via dashboard or CLI. Account-level risk monitoring (kill switch, drawdown) continues to include these positions.

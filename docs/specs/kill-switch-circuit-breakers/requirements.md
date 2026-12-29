# Requirements Document

## Feature 5.4: Kill Switch & Circuit Breakers

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `execution_live.md` | PRIMARY | §3 Kill switch mechanisms, dual drawdown layers, atomic liquidation protocol (KS-01–KS-05); §5 emergency liquidation tiered slippage collar (MKT PRT → aggressive limit); §9 Gate 1 (kill switch active → REJECT ALL); §14 alerting severity routing (CRITICAL for kill switch events) |
| `tech_constraints.md` | PRIMARY | §1 Decimal money path for all drawdown arithmetic, PnL summation, threshold comparisons; §2 scoped `call_soon_threadsafe` exception for kill switch emergency path (C-09); §7 kill switch IPC platform-conditional table (lockfile `.kiro/KILLSWITCH_{MODE}`), `pywin32` conditional dependency; §9 prohibition table (floating-point drawdown arithmetic, submitting orders after kill switch, auto-restarting with lockfile present) |
| `architecture.md` | PRIMARY | §1 dual-process isolation (`.kiro/KILLSWITCH_LIVE` / `.kiro/KILLSWITCH_PAPER` — R-05 reconciled); §3 `src/execution/risk.py` responsibility (RM-01–RM-06, KS-01–KS-05); §4 cross-contamination rules (`src/execution/` → `src/gateway/` permitted, reverse forbidden) |
| `contracts.md` | SECONDARY | §10 virtual ledger schema (position data source for emergency liquidation); §12 boot reconciliation (position verification before activation — lockfile checked before reconciliation); §13 strategy lifecycle states (kill switch triggers `active → flattened` transition) |
| `data_pipeline.md` | SECONDARY | §13 staleness guard (stale feed does not bypass drawdown monitoring); §14 disconnect recovery (reconnection aborted if kill switch active) |
| `product_requirements.md` | SECONDARY | §2 config keys (`risk.kill_switch_max_drawdown_pct`, `risk.daily_loss_limit_usd`, `risk.gap_scenario_action`, `risk.drawdown_reference`, `risk.daily_drawdown_reference`); §4 KS-01–KS-05, RM-01, RM-02 requirement IDs |

---

## Spec Phase Issues Cross-Reference

| Issue # | Relevance | Resolution in This Feature |
|---|---|---|
| #12 (Drawdown config key — dual-layer model) | **RESOLVED** | Both keys already exist in `SystemConfig`: `risk.drawdown_reference: "high_water_mark"` for the global kill switch (KS-04) and `risk.daily_drawdown_reference: "session_start"` for the daily circuit breaker. No config changes needed — the spec uses both keys as-is per the recommended resolution in #12. |
| #13 (Lock in ID dispensers threading) | **NOTED** | Kill switch emergency liquidation uses `reqGlobalCancel()` (no individual order IDs) and `place_emergency_order()` which allocates IDs from `OrderIdDispenser`. The `threading.Lock` in the dispenser is acceptable per the pre-decided resolution — protects an atomic counter, not application state. |
| #15 (LiveContext DI pattern) | **ADOPTED** | `KillSwitchMonitor` and `DrawdownMonitor` receive dependencies via constructor injection. `LiveContext` provides shared infrastructure (config, audit_db_path). Strategy-specific state (kill_switch_event, ledger) passed as direct parameters. |
| #9 (Multi-strategy netting) | **ADDRESSED** | Emergency liquidation targets the physical net positions from the virtual ledger (`VirtualLedger.get_all_positions()`). The algebraic sum of virtual positions equals the physical position per the pre-decided resolution. One emergency order per net open symbol, not per strategy. |
| #29 (Dual dispatch mode MtM) | **GUARD RAIL** | Drawdown monitoring accepts mark-to-market equity from a `DrawdownMonitor` protocol. In tick mode (A), equity updates on every fill + periodic timer. In historical-wake mode (B), equity updates when bars are fetched. The tradeoff is documented: Mode B detection latency equals the base bar interval. The protocol is extensible — a future `LiveFeedDrawdownMonitor` can be added without changing the kill switch core. |

---

## Audit & Backlog Cross-Reference

| Source | Item | Relevance |
|---|---|---|
| Track C audit (C-09, 2026-09-03) | `call_soon_threadsafe` scoped exception for kill switch | **DIRECTLY GOVERNS** — The kill switch is the sole permitted user of `loop.call_soon_threadsafe()`. The `_enqueue_kill_signal()` method on `IBKRGateway` (already implemented) uses this path. Feature 5.4 wires it into the full kill switch activation sequence. |
| Track C audit (C-01, 2026-09-03) | `src/live/` → `src/gateway/` + `src/execution/` split | **ADOPTED** — Kill switch logic lives in `src/execution/risk.py`. Emergency order submission routes through `src/gateway/gateway.py` via `place_emergency_order()` and `request_emergency_global_cancel()` (both already implemented in Feature 4.1). |
| Steering Rule Review (R-05, 2026-09-02) | Kill switch lockfile naming reconciled | **ADOPTED** — Lockfiles use per-mode suffixed names: `.kiro/KILLSWITCH_LIVE` and `.kiro/KILLSWITCH_PAPER`. Already enforced in `live.py::_check_kill_switch()`. |
| Feature 4.1 review (T3) | `live.py` signal handler uses `sys.exit(0)` | **NOTED** — Kill switch uses `sys.exit(1)` (distinct exit code). Feature 5.5 (Graceful Shutdown) will replace the signal handler with an orderly shutdown pattern. Kill switch's `sys.exit(1)` is separate from and preempts graceful shutdown. |
| Feature 4.5 friction log (2026-09-09) | Bare `except Exception` tension for audit writes | **ADDRESSED** — Kill switch audit/incident writes use narrow `except (sqlite3.Error, OSError)`. The incident journal write is best-effort (non-critical secondary operation per the friction log entry). Failure to write audit does NOT prevent liquidation from proceeding. |
| Review backlog — Track A/B | T2: mypy strict mode (371 errors) | **NOT APPLICABLE** — Feature 5.4 includes type annotations on all public APIs. Does not take on project-wide mypy remediation. |
| Feature 5.1 review (T3) | `_HistoricalBarFetcher` gateway consumer queue not registered | **NOT APPLICABLE** — Kill switch does not consume market data events. Drawdown monitoring uses equity values, not raw ticks. |

---

## Introduction

Feature 5.4 implements the system's emergency safety mechanisms for live trading: the global kill switch, the daily circuit breaker, and gap scenario handling. These are the last line of defense against catastrophic capital loss.

The feature creates two independent state machines that compose without mutual dependency:

1. **Global Kill Switch** (KS-01–KS-05): Triggers on lifetime high-water mark drawdown breach or external signal (lockfile, dashboard button). Executes the atomic liquidation protocol: cancel all orders, flatten all positions via emergency orders, persist final state, send CRITICAL alert, terminate process.

2. **Daily Circuit Breaker**: Triggers on intraday loss exceeding `risk.daily_loss_limit_usd` relative to session-start equity. Cancels non-bracket working orders, preserves bracket children (stops/TPs), halts all new signal processing for the remainder of the session.

Both mechanisms use `decimal.Decimal` exclusively for all PnL summation, threshold comparisons, and drawdown arithmetic. Both are checked on every fill event and on a periodic timer.

The kill switch monitor polls for external triggers (lockfile, future IPC mechanisms) via a `KillSwitchTrigger` protocol. The lockfile poller is the v1 implementation. The dashboard button trigger is an in-process `asyncio.Event` set by the FastAPI route handler (Feature 6.2).

---

## Glossary

- **Kill_Switch_Monitor**: The `KillSwitchMonitor` class in `src/execution/risk.py` — orchestrates trigger monitoring, drawdown evaluation, and the atomic liquidation protocol.
- **Daily_Circuit_Breaker**: The `DailyCircuitBreaker` class in `src/execution/risk.py` — tracks intraday PnL against session-start equity and triggers trading halt on breach.
- **Drawdown_Monitor**: A protocol defining the interface for mark-to-market equity providers. Implementations supply the latest account equity for drawdown computation.
- **Kill_Switch_Trigger**: A protocol defining the interface for external kill switch activation sources. Implementations block until their specific mechanism fires.
- **Lockfile_Trigger**: The `LockfileTrigger` class in `src/execution/risk.py` — polls `.kiro/KILLSWITCH_{MODE}` at 500ms intervals.
- **Execution_Manager**: The `ExecutionManager` class in `src/execution/execution.py` — provides `liquidate_all()` for emergency position flattening (already implemented).
- **Virtual_Ledger**: The `VirtualLedger` class in `src/execution/execution.py` — provides position data for liquidation targeting and PnL aggregation.
- **State_Persistence**: The `StatePersistence` class in `src/execution/state.py` — provides position, trade, and lifecycle state for equity computation.
- **Gateway**: The `IBKRGateway` class in `src/gateway/gateway.py` — provides `request_emergency_global_cancel()` and `place_emergency_order()` (already implemented).
- **High_Water_Mark**: The lifetime maximum account equity, tracked across sessions. Used as the reference for global kill switch drawdown calculation (RM-01).
- **Session_Start_Equity**: Account equity captured at the start of each trading session. Used as the reference for daily circuit breaker calculation.
- **Atomic_Liquidation_Protocol**: The deterministic 6-step sequence executed when the kill switch fires: set flag → global cancel → emergency orders → persist state → alert → exit.
- **CircuitBreakerState**: A frozen dataclass capturing the daily circuit breaker's per-session state: session-start equity, current threshold, triggered status.
- **Gap_Scenario**: A pre-market condition where the first tick after market open already breaches a drawdown threshold (KS-05). Requires immediate flatten with no grace period.
- **LiveContext**: The frozen dataclass in `src/core/context.py` bundling shared Phase 4 infrastructure dependencies.

---

## Requirements

### Requirement 1: Global Kill Switch Flag — asyncio.Event as Single Source of Truth

**User Story:** As the live process, I want a single authoritative in-memory flag that immediately blocks all order submissions when the kill switch activates, so that no new exposure is created after a critical safety breach.

**Traceability:** KS-01, execution_live.md §3, tech_constraints.md §9

#### Acceptance Criteria

1. THE Kill_Switch_Monitor SHALL use a shared `asyncio.Event` as the single authoritative in-memory flag for kill switch activation. WHEN the event is set, all components that check it — RiskGate (Gate 1 rejection), ExecutionManager (submission abort), CapitalAllocator (reservation rejection), and StrategyDispatcher (signal discard) — SHALL cease processing within the current asyncio event loop iteration, meaning no new `placeOrder()` call, signal-to-order conversion, or capital reservation reaches the gateway after `is_set()` returns `True`.
2. WHEN the `asyncio.Event` is set, THE Kill_Switch_Monitor SHALL NEVER clear it within the same process lifetime. The flag is monotonic: once set, it remains set until `sys.exit(1)`.
3. WHEN the kill switch activates, THE Kill_Switch_Monitor SHALL create the lockfile `.kiro/KILLSWITCH_{MODE}` (where `{MODE}` is `LIVE` or `PAPER` matching `config.yaml → ibkr.trading_mode`) as the persistence layer for cross-restart survival. THE lockfile SHALL be zero bytes, created via `pathlib.Path.touch(exist_ok=True)` after ensuring the `.kiro/` directory exists via `pathlib.Path.mkdir(parents=True, exist_ok=True)`. IF the lockfile already exists (idempotent re-trigger), the creation SHALL be a no-op.
4. WHEN `live.py` starts, THE startup sequence SHALL check for the existence of `.kiro/KILLSWITCH_{MODE}` AFTER config loading (to derive `{MODE}` from `config.ibkr.trading_mode`) but BEFORE LiveContext creation, gateway instantiation, database connections, boot reconciliation, or any trading activity. IF the lockfile exists, THEN THE process SHALL log CRITICAL with `[SYSTEM.CORE]` domain tag and terminate via `sys.exit(1)`.
5. THE `asyncio.Event` instance SHALL be created exactly once in `live.py::_run_gateway()` before any component that consumes it is instantiated. THE Kill_Switch_Monitor SHALL accept this same instance via constructor injection — the identical object already wired into ExecutionManager, RiskGate, CapitalAllocator, and StrategyDispatcher. No second event instance SHALL be created.
6. IF lockfile creation fails during kill switch activation (permissions error, disk full, or OS error), THEN THE Kill_Switch_Monitor SHALL log CRITICAL with the OS error details and `[SYSTEM.CORE]` domain tag but SHALL NOT abort or delay the liquidation protocol. The in-memory `asyncio.Event` is already set and the process will terminate via `sys.exit(1)` regardless.

#### Correctness Properties

- **P1 (Monotonic flag):** FOR ALL sequences of `kill_switch_event.set()` and `kill_switch_event.is_set()` calls within a single process, once `is_set()` returns `True`, every subsequent call to `is_set()` SHALL return `True`. The event is NEVER cleared.
- **P2 (Lockfile atomicity):** FOR ALL kill switch activations, either the lockfile `.kiro/KILLSWITCH_{MODE}` exists on disk with zero-length content after activation, or no lockfile was created (filesystem error). There is no intermediate state where the file is partially written.

---

### Requirement 2: Drawdown Monitoring — Dual-Layer Computation

**User Story:** As the system operator, I want two independent drawdown layers — a daily circuit breaker and a global kill switch — so that intraday losses are caught quickly while lifetime capital preservation is enforced across sessions.

**Traceability:** KS-04, RM-01, execution_live.md §3, tech_constraints.md §1

#### Acceptance Criteria

1. THE Kill_Switch_Monitor SHALL maintain a high-water mark (HWM) equity value as a `decimal.Decimal`. WHEN the current mark-to-market equity exceeds the stored HWM, THE Kill_Switch_Monitor SHALL update the HWM to the new value. THE HWM SHALL persist across fills and periodic checks within the same session. WHEN the Kill_Switch_Monitor starts, it SHALL initialize the HWM from the previous session's persisted value (if available in `session_state`) or from the current account equity at startup (if no prior HWM exists).
2. THE Kill_Switch_Monitor SHALL compute the global drawdown percentage as: `drawdown_pct = ((hwm - current_equity) / hwm) * 100` using `decimal.Decimal` arithmetic exclusively. WHEN `drawdown_pct >= config.risk.kill_switch_max_drawdown_pct`, THE Kill_Switch_Monitor SHALL trigger the atomic liquidation protocol. IF the HWM is zero or negative at evaluation time, THEN THE Kill_Switch_Monitor SHALL skip the percentage computation, log WARNING with `[ORDER.MGMT]` domain tag indicating invalid HWM, and NOT trigger the kill switch for that evaluation cycle.
3. THE Daily_Circuit_Breaker SHALL compute intraday loss as `(session_start_equity - current_equity)` using `decimal.Decimal` arithmetic exclusively. WHEN the computed loss is greater than or equal to `Decimal(str(config.risk.daily_loss_limit_usd))`, THE Daily_Circuit_Breaker SHALL trigger a daily trading halt. Session-start equity capture and reset are governed by Requirement 5.
4. THE Kill_Switch_Monitor and Daily_Circuit_Breaker SHALL be two independent state machines with no shared mutable state. IF the daily breaker triggers mid-session, THEN the global kill switch SHALL continue monitoring against the HWM independently and the daily breaker's halt status SHALL have no effect on kill switch evaluation. IF the global kill switch triggers while the daily breaker is already in a halted state, THEN THE Kill_Switch_Monitor SHALL execute the full atomic liquidation protocol (cancelling all orders including any bracket children preserved by the daily halt), and the daily breaker's halt state SHALL become irrelevant as the process terminates via `sys.exit(1)`.
5. ALL PnL summation, threshold comparisons, and drawdown arithmetic SHALL use `decimal.Decimal`. NEVER `float` or `numpy.float64`. Conversions from float sources (e.g., mark-to-market prices) SHALL route through `to_execution_decimal()`.
6. THE drawdown monitoring SHALL recalculate on every fill event (triggered by `ExecutionManager.on_order_status()` fill processing) AND on a periodic timer defaulting to 10 seconds, configurable via a constructor parameter with a minimum allowed value of 1 second.

#### Correctness Properties

- **P3 (Decimal-only arithmetic):** FOR ALL drawdown computations (HWM comparison, drawdown percentage, daily loss delta, threshold comparison), every intermediate and final value SHALL be of type `decimal.Decimal`. No `float` or `numpy.float64` SHALL appear at any point in the computation chain.
- **P4 (HWM monotonicity):** FOR ALL equity updates, the high-water mark SHALL only increase or remain unchanged. It SHALL NEVER decrease within a session.
- **P5 (Independent state machines):** FOR ALL combinations of (daily_breaker_triggered, kill_switch_triggered), the two state machines SHALL produce the correct composite outcome: daily-only halts trading for the day, kill-switch-only triggers full liquidation, both-triggered triggers full liquidation (kill switch supersedes).

---

### Requirement 3: Mark-to-Market Equity Provider (DrawdownMonitor Protocol)

**User Story:** As the system architect, I want drawdown monitoring to accept mark-to-market equity from any provider, so that both tick-based and historical-wake dispatch modes are supported without changing the kill switch core.

**Traceability:** KS-04, spec_phase_issues #29, tech_constraints.md §1

#### Acceptance Criteria

1. THE Kill_Switch_Monitor SHALL accept a `DrawdownMonitor` protocol object via constructor injection. THE protocol SHALL define a single async method `async def get_equity() -> decimal.Decimal` that returns the latest mark-to-market account equity. THE method SHALL accept no parameters beyond `self`.
2. THE default implementation for tick-based mode (Mode A) SHALL compute equity by summing `position.quantity * last_price` (converted via `to_execution_decimal()`) for all open positions returned by `VirtualLedger.get_all_positions()` with non-zero quantity, plus the cumulative realized PnL across all strategies, plus the initial account equity supplied at startup. All intermediate arithmetic SHALL use `decimal.Decimal`. Last prices SHALL be sourced from fill events and from the periodic drawdown evaluation timer (Requirement 2, criterion 6).
3. WHEN historical bars are fetched in historical-wake mode (Mode B), THE default Mode B implementation SHALL compute equity using the most recent bar's close price (converted via `to_execution_decimal()`) for each open position, applying the same summation formula as Mode A. THE design document SHALL note: "In historical-wake mode, kill switch drawdown detection latency equals the base bar interval. For time-sensitive drawdown monitoring, use tick-based mode."
4. IF `get_equity()` returns a non-finite `Decimal` (NaN, sNaN, Infinity), a negative value, or raises an exception, THEN THE Kill_Switch_Monitor SHALL log WARNING with `[ORDER.MGMT]` domain tag, skip the current drawdown evaluation cycle, and retain the most recent valid equity value for the next comparison. IF no valid equity value has ever been received (first call fails), THEN THE Kill_Switch_Monitor SHALL not evaluate drawdown until a valid equity value is obtained.
5. THE `DrawdownMonitor` protocol SHALL consist of exactly one async method (`get_equity`). Any class implementing `async def get_equity(self) -> decimal.Decimal` SHALL be accepted by the Kill_Switch_Monitor without modification to the monitor, the daily circuit breaker, or any existing trigger.

#### Correctness Properties

- **P6 (Protocol extensibility):** FOR ANY class implementing the `DrawdownMonitor` protocol that returns a valid `decimal.Decimal` equity value (finite, non-negative), THE Kill_Switch_Monitor SHALL accept it and compute drawdown correctly. The monitor does not inspect or depend on the implementation's internal price source.
- **P6a (Invalid equity isolation):** FOR ALL `get_equity()` calls that return an invalid value or raise an exception, THE Kill_Switch_Monitor SHALL not update the high-water mark, not trigger a drawdown breach based on the invalid value, and not crash. The previous valid equity remains the comparison baseline.

---

### Requirement 4: Atomic Liquidation Protocol

**User Story:** As the live process, I want the kill switch to execute a deterministic, time-budgeted liquidation sequence that cancels all orders and flattens all positions, so that exposure is eliminated as quickly as possible.

**Traceability:** KS-01, execution_live.md §3, execution_live.md §5

#### Acceptance Criteria

1. WHEN the kill switch activates from ANY source (drawdown breach, lockfile detection, dashboard button, gap scenario), THE Kill_Switch_Monitor SHALL execute the atomic liquidation protocol in strict sequential order:
   - **Step 1**: Set `kill_switch_event` (asyncio.Event). All signal processing halts immediately.
   - **Step 2**: Call `gateway.request_emergency_global_cancel()` to cancel ALL working orders.
   - **Step 3**: Submit emergency liquidation orders for every open position via `ExecutionManager.liquidate_all()`.
   - **Step 4**: Persist final state to `audit.sqlite` and write incident journal to `logs/incidents/`.
   - **Step 5**: Send CRITICAL Telegram alert with full position summary (via notifier, if available; failure does not block).
   - **Step 6**: Create lockfile `.kiro/KILLSWITCH_{MODE}`. Call `sys.exit(1)`.
2. THE entire liquidation protocol SHALL complete within a 5-second total budget enforced by `asyncio.wait_for()`. Each step SHALL have an individual timeout: Step 2 (global cancel) ≤ 1 second, Step 3 (emergency orders) ≤ 2 seconds, Step 4 (persist state + incident journal) ≤ 500 milliseconds, Step 5 (Telegram alert) ≤ 500 milliseconds, Step 6 (lockfile + exit) ≤ 500 milliseconds. IF any individual step exceeds its timeout, THE protocol SHALL log a CRITICAL warning identifying the timed-out step and proceed to the next step. Step 1 (set event) has no timeout — it is a synchronous in-memory call that completes in microseconds.
3. IF Step 2 (global cancel) raises an exception or times out, THE protocol SHALL log the failure at CRITICAL and proceed to Step 3 (emergency orders). THE protocol SHALL NOT abort or return early on any single step failure — every subsequent step is still attempted.
4. THE emergency liquidation orders SHALL use the tiered slippage collar based on the position's contract `secType`:
   - Equities (`secType="STK"`): `MKT PRT` (Market-with-Protection). IF the exchange does not support `MKT PRT` (detected by ibapi rejection with error code 387 or equivalent), fallback to aggressive limit order with price set at 1% adverse from the last known price.
   - Futures (`secType="FUT"`): aggressive limit order at 1% adverse from the last known price.
   - Options (`secType="OPT"`): aggressive limit order at 2% adverse from the last known price (wider collar for wider spreads).
   - FX (`secType="CASH"`): `MKT PRT` (generally supported on IDEALPRO).
   - "Last known price" is defined as the position's most recent mark-to-market price from the `DrawdownMonitor` equity provider. IF no mark-to-market price is available, THE protocol SHALL use the position's `avg_entry_price` from the virtual ledger as the reference price. "1% adverse" means: for a SELL (closing long), `limit_price = reference_price * 0.99`; for a BUY (closing short), `limit_price = reference_price * 1.01`. The 2% collar for options follows the same pattern with `0.98` / `1.02`.
5. THE protocol SHALL produce exactly one emergency order per open position as returned by `VirtualLedger.get_all_positions()` — one entry per strategy+symbol pair with non-zero quantity. Positions with quantity equal to zero SHALL NOT produce emergency orders. All emergency orders SHALL use `tif="GTC"` so that unfilled orders remain on the exchange after the process exits.
6. IF the gateway is not in `CONNECTED` state when the kill switch fires, THE protocol SHALL still execute Steps 1, 4, 5, and 6. Steps 2 and 3 (global cancel and emergency orders) SHALL be skipped with a CRITICAL log stating "Gateway not connected — emergency orders skipped, operator must manage positions via TWS." The lockfile prevents restart.
7. IF the gateway transitions from `CONNECTED` to a non-connected state during the liquidation protocol (e.g., connection lost after global cancel but before all emergency orders are submitted), THE protocol SHALL log a CRITICAL warning for each remaining unsubmitted emergency order and proceed to Step 4. Already-submitted emergency orders remain on the exchange.
8. AFTER kill switch activation, NO component SHALL submit any new orders, including orders triggered by arriving fill callbacks for previously submitted orders. Gate 1 in `RiskGate.evaluate()` enforces this. The only exception is emergency liquidation orders submitted by the liquidation protocol itself within Step 3.

#### Correctness Properties

- **P7 (Exactly one order per position):** FOR ALL kill switch activations where the gateway is in `CONNECTED` state, the number of emergency liquidation orders submitted SHALL equal the number of entries in `VirtualLedger.get_all_positions()` with non-zero quantity. No position produces zero orders and no position produces more than one order.
- **P8 (No post-activation orders):** FOR ALL order submission attempts after `kill_switch_event.is_set()` returns `True`, the submission SHALL be rejected or aborted. No order reaches the gateway after activation, except emergency liquidation orders submitted by the liquidation protocol itself within Step 3.
- **P15 (Step fault tolerance):** FOR ALL kill switch activations, failure or timeout of any single step (2 through 5) SHALL NOT prevent execution of subsequent steps. The protocol always reaches Step 6 (lockfile + exit) regardless of prior step outcomes.

---

### Requirement 5: Daily Circuit Breaker — Session-Scoped Trading Halt

**User Story:** As the system operator, I want intraday losses beyond a configurable USD threshold to halt all new trading for the remainder of the session while preserving existing bracket protection, so that a bad day is contained without abandoning stop-loss coverage.

**Traceability:** execution_live.md §3, product_requirements.md §2 (`risk.daily_loss_limit_usd`)

#### Acceptance Criteria

1. THE Daily_Circuit_Breaker SHALL capture `session_start_equity` at the beginning of each trading session as a `decimal.Decimal`. The session start is defined as the first drawdown evaluation after RTH open (09:30:00 US/Eastern) or process start (whichever is later). IF the process starts outside RTH (before 09:30 or after 16:00 US/Eastern), THEN THE Daily_Circuit_Breaker SHALL defer capturing `session_start_equity` until the first drawdown evaluation at or after the next RTH open.
2. WHEN `(session_start_equity - current_equity) >= Decimal(str(config.risk.daily_loss_limit_usd))`, THE Daily_Circuit_Breaker SHALL trigger a daily trading halt.
3. WHEN the daily halt triggers, THE Daily_Circuit_Breaker SHALL execute the following actions in order:
   - Set a `daily_halt_active` boolean flag to `True`. All new signal-to-order flows are blocked — strategies continue receiving bars but signals are discarded before reaching the execution manager.
   - Cancel all working non-bracket orders by iterating orders tracked in `order_audit` with status `SUBMITTED` or `PARTIAL_FILL` and filtering: orders whose `parent_id` column IS NULL (parent entry orders and standalone orders) SHALL be cancelled via `gateway.cancel_order()`. Orders whose `parent_id` IS NOT NULL (bracket children — stops and take-profits) SHALL be preserved on the exchange.
   - Log WARNING with `[ORDER.MGMT]` domain tag including: session-start equity (Decimal as string), current equity (Decimal as string), and computed loss amount (Decimal as string).
   - Send a HIGH-priority alert (Telegram + dashboard, via notifier if available; failure does not block the halt).
4. THE Daily_Circuit_Breaker SHALL reset at the next session open boundary. WHEN the first drawdown evaluation at or after RTH open (09:30:00 US/Eastern on the next trading day) occurs, THE Daily_Circuit_Breaker SHALL clear the `daily_halt_active` flag and recapture `session_start_equity` from the current mark-to-market equity. The previous session's `CircuitBreakerState` instance is discarded and a new one is created.
5. THE Daily_Circuit_Breaker SHALL be encapsulated in a `CircuitBreakerState` frozen dataclass capturing: `session_start_equity` (`Decimal`), `daily_loss_limit` (`Decimal`), `triggered` (`bool`), `triggered_at` (`datetime | None` in UTC). A new instance is created at each session reset.
6. WHILE `daily_halt_active` is True, THE system SHALL continue monitoring the global kill switch drawdown against the HWM. IF the HWM kill switch threshold is also breached during a daily halt, THEN the kill switch supersedes — the atomic liquidation protocol executes (including cancelling the bracket children that the daily halt preserved).
7. IF the gateway is not in `CONNECTED` state when the daily halt triggers, THEN THE Daily_Circuit_Breaker SHALL still set the `daily_halt_active` flag and log WARNING, but SHALL skip the order cancellation step. Working orders remain on the exchange (broker manages them); signal blocking takes effect immediately.

#### Correctness Properties

- **P9 (Session reset):** FOR ALL session boundary transitions (close → open), the daily circuit breaker state SHALL reset: `triggered` becomes `False`, `session_start_equity` is recaptured from the current mark-to-market equity. The previous session's state has no effect on the new session.
- **P10 (Bracket preservation):** FOR ALL daily halt activations, the set of cancelled orders SHALL NOT include any order whose `parent_id` in `order_audit` is non-null. Bracket children (stops, take-profits) remain on the exchange.

---

### Requirement 6: External Kill Switch Triggers (KillSwitchTrigger Protocol)

**User Story:** As the system architect, I want kill switch triggers to be pluggable, so that new activation mechanisms (named pipe, unix socket, dashboard button) can be added without modifying the monitor core.

**Traceability:** KS-02, KS-03, tech_constraints.md §7, execution_live.md §3

#### Acceptance Criteria

1. THE Kill_Switch_Monitor SHALL accept a list of `KillSwitchTrigger` protocol objects via constructor injection. Each trigger implements a single async method that blocks until its specific activation mechanism fires. THE list MUST contain at least 1 trigger; THE Kill_Switch_Monitor SHALL raise `ValueError` during construction if an empty list is provided.
2. THE Kill_Switch_Monitor SHALL run all registered triggers concurrently as independent `asyncio.Task` instances within the same event loop. WHEN ANY single trigger's `wait_for_trigger()` method returns, THE monitor SHALL set the shared `asyncio.Event` and begin the atomic liquidation protocol. The monitor does not wait for multiple triggers or require consensus.
3. THE v1 implementation SHALL provide `LockfileTrigger`: a poller that checks for the existence of `.kiro/KILLSWITCH_{MODE}` (where `{MODE}` matches `config.ibkr.trading_mode.upper()`) using `pathlib.Path.exists()` at 500ms intervals via `asyncio.sleep(0.5)` in a loop. Detection latency is at most 1 second (two poll cycles). WHEN the lockfile is detected, `wait_for_trigger()` SHALL return immediately.
4. THE dashboard button trigger (KS-02, Feature 6.2) SHALL be an in-process `asyncio.Event` wrapped in a trigger class whose `wait_for_trigger()` awaits that event. The FastAPI route handler sets the event directly, requiring no IPC since the dashboard runs in the same process. This trigger is NOT built in v1 — the protocol ensures it can be added without modifying existing code.
5. THE `KillSwitchTrigger` protocol SHALL define a single method: `async def wait_for_trigger() -> None`. Implementations block (await) until their mechanism fires, then return. THE Kill_Switch_Monitor does not inspect or depend on the trigger's internal mechanics. IF a trigger raises an exception during `wait_for_trigger()`, THEN THE Kill_Switch_Monitor SHALL log the exception at ERROR with `[SYSTEM.CORE]` domain tag, cancel that trigger's task, and continue monitoring the remaining triggers. A single trigger failure SHALL NOT activate the kill switch or terminate other trigger tasks.
6. WHERE `sys.platform == "win32"`, future implementations MAY add a `NamedPipeTrigger` using `pywin32` (conditional dependency). WHERE `sys.platform != "win32"`, future implementations MAY add a `UnixSocketTrigger`. These are NOT built in v1 — the protocol ensures they can be added without modifying existing code or any other trigger.

#### Correctness Properties

- **P11 (Any-trigger activation):** FOR ALL registered triggers, firing ANY single trigger SHALL activate the kill switch. The monitor does not wait for multiple triggers or require consensus.
- **P12 (Protocol extensibility):** FOR ANY class implementing `async def wait_for_trigger() -> None`, registering it with the Kill_Switch_Monitor SHALL cause it to be monitored alongside existing triggers without modification to the monitor or any other trigger.

---

### Requirement 7: Gap Scenario Handling (KS-05)

**User Story:** As the system operator, I want the system to detect when the first price after market open already breaches a drawdown threshold, and respond immediately without waiting for a grace period, so that overnight gap risk is contained.

**Traceability:** KS-05, RM-02, execution_live.md §3

#### Acceptance Criteria

1. WHEN the first mark-to-market equity update after RTH open (09:30:00 US/Eastern) shows `drawdown_pct >= config.risk.kill_switch_max_drawdown_pct` relative to the persisted HWM, THE Kill_Switch_Monitor SHALL trigger the atomic liquidation protocol immediately with zero grace period — no sleep, no delay, no retry loop, and no additional equity samples before acting.
2. THE gap scenario response SHALL be configurable via `config.yaml → risk.gap_scenario_action` (validated as `Literal["flatten_and_halt", "alert_only"]` in `RiskConfig` per Requirement 11):
   - `"flatten_and_halt"` (default): Execute the full atomic liquidation protocol (same 6-step sequence as any other kill switch trigger, per Requirement 4).
   - `"alert_only"`: Log CRITICAL with `[ORDER.MGMT]` domain tag including HWM equity, current equity, and drawdown percentage. Send CRITICAL Telegram alert with the same details (via notifier, if available). Do NOT set the `kill_switch_event`, do NOT liquidate positions, and do NOT create the lockfile. The operator decides manually whether to intervene.
3. IF `config.ibkr.trading_mode == "live"` AND `config.risk.gap_scenario_action == "alert_only"`, THEN THE Kill_Switch_Monitor initialization SHALL log WARNING with `[ORDER.MGMT]` domain tag: "gap_scenario_action is 'alert_only' in live mode — operator must monitor gaps manually."
4. THE gap scenario check SHALL execute on the FIRST drawdown evaluation after the system receives a mark-to-market equity update following RTH open. No distinction between "gap" and "non-gap" open — if the threshold is breached on the first check, the configured action fires. THE Kill_Switch_Monitor SHALL track whether a post-RTH-open equity update has been evaluated via an internal boolean flag (`_first_rth_check_done`) that resets to `False` at each RTH open boundary (09:30:00 US/Eastern) and is set to `True` after the first evaluation completes.
5. IF the daily circuit breaker also triggers on the same first equity update (session-start equity equals current equity at process start, but daily loss already exceeded due to prior-session HWM), THEN the kill switch action takes precedence: the atomic liquidation protocol runs, and the daily circuit breaker's partial-cancel logic is skipped.

#### Correctness Properties

- **P13 (Zero grace period):** FOR ALL gap scenarios where the first post-RTH equity update breaches the HWM drawdown threshold and `gap_scenario_action == "flatten_and_halt"`, the elapsed time between the equity update reaching the Kill_Switch_Monitor and `kill_switch_event.set()` being called SHALL be less than one computation cycle — no sleep, no delay, no retry, no additional equity sampling.

---

### Requirement 8: Lockfile Management

**User Story:** As the system operator, I want the kill switch lockfile to persist across process restarts and require manual deletion to re-enable trading, so that I have explicit control over when the system resumes after a safety event.

**Traceability:** KS-03, architecture.md §1, tech_constraints.md §7

#### Acceptance Criteria

1. THE lockfile path SHALL be `.kiro/KILLSWITCH_{MODE}` where `{MODE}` is derived from `config.ibkr.trading_mode.upper()` (producing `LIVE` or `PAPER`). THE `.kiro/` directory SHALL be resolved relative to the process working directory using `pathlib.Path` and SHALL be created if it does not exist (using `pathlib.Path.mkdir(parents=True, exist_ok=True)`).
2. THE lockfile SHALL be an empty file (zero bytes). Its existence alone is the signal. No content is written, read, or inspected by any code path.
3. WHEN the kill switch activates, THE Kill_Switch_Monitor SHALL create the lockfile using a write-to-temporary-file then `os.replace()` rename into the target path, so that the lockfile either fully exists or does not exist with no partial state observable by concurrent readers (including the `LockfileTrigger` poller). IF the lockfile already exists (idempotent re-trigger), THE creation SHALL succeed as a no-op without raising an error.
4. IF lockfile creation fails due to an OS error (permissions, disk full, path inaccessible), THE Kill_Switch_Monitor SHALL log CRITICAL with `[SYSTEM.CORE]` domain tag including the OS error message and the attempted lockfile path, but SHALL NOT abort or delay the liquidation protocol. The lockfile is a safety persistence layer — its failure does not override the in-memory `asyncio.Event` which is already set.
5. THE lockfile SHALL NOT be automatically deleted by any code path in the system. THE operator MUST manually delete it to re-enable the system. THE `live.py` startup check (`_check_kill_switch()`) enforces this by calling `sys.exit(1)` when the lockfile exists.
6. Dual-process isolation: THE live process's lockfile (`.kiro/KILLSWITCH_LIVE`) SHALL NOT affect the paper process, and vice versa. Each process SHALL derive its lockfile path exclusively from its own `config.ibkr.trading_mode` value and SHALL never read, create, or delete the other mode's lockfile.
7. WHEN `live.py` starts, THE `_check_kill_switch()` function SHALL check for the lockfile BEFORE creating the `LiveContext`, gateway, or any database connections. IF the lockfile exists, THEN THE process SHALL log CRITICAL with `[SYSTEM.CORE]` domain tag including the lockfile path and terminate via `sys.exit(1)`.

#### Correctness Properties

- **P14 (Dual-process isolation):** FOR ALL lockfile operations, a lockfile for mode X SHALL NEVER be checked, created, or deleted by a process running in mode Y.
- **P15a (Atomic creation):** FOR ALL lockfile creation attempts, at no point SHALL an external observer (e.g., the `LockfileTrigger` poller or a concurrent process restart) see the lockfile in a partially-created state. The file either exists as a complete zero-byte file or does not exist.

---

### Requirement 9: Incident Journal and Audit Persistence

**User Story:** As the system operator, I want every kill switch and circuit breaker activation to produce a permanent forensic record, so that I can analyze the event after the fact.

**Traceability:** execution_live.md §3, execution_live.md §14, product_requirements.md §3 (LG-08)

#### Acceptance Criteria

1. WHEN the kill switch activates, THE Kill_Switch_Monitor SHALL write a standalone JSON incident file to the `incidents/` subdirectory under `config.storage.log_dir` (resolved via `pathlib.Path`). THE file SHALL contain: UTC ISO-8601 timestamp, event type (`"kill_switch_activation"`), trigger source identifier (the class name or label of the `KillSwitchTrigger` that fired), HWM equity (as string-encoded Decimal), current equity (as string-encoded Decimal), drawdown percentage (as string-encoded Decimal), a list of open positions (each with strategy name, symbol, quantity, and side), and a config snapshot containing `kill_switch_max_drawdown_pct` and `trading_mode`. THE incident filename SHALL follow the pattern `{ISO-timestamp-with-colons-replaced-by-hyphens}_{event_type}.json` consistent with the existing `StatePersistence._write_incident()` format.
2. WHEN the daily circuit breaker triggers, THE Kill_Switch_Monitor SHALL write a standalone JSON incident file to the same `incidents/` directory with: UTC ISO-8601 timestamp, event type (`"daily_circuit_breaker_activation"`), session-start equity (as string-encoded Decimal), current equity (as string-encoded Decimal), loss amount (as string-encoded Decimal), and the configured `daily_loss_limit_usd`.
3. THE incident files SHALL NEVER be automatically rotated or deleted by any code path. They are permanent forensic records per LG-08. THE `incidents/` directory SHALL be created via `pathlib.Path.mkdir(parents=True, exist_ok=True)` if it does not exist.
4. WHEN the kill switch activates, THE Kill_Switch_Monitor SHALL write a risk event to the `risk_events` table in `live_state.sqlite` via `StatePersistence.write_risk_event()`. THE `_VALID_EVENT_TYPES` set on `StatePersistence` SHALL be extended to include `"kill_switch_activation"` and `"daily_circuit_breaker_activation"` in addition to the existing types. THE call SHALL use `strategy_name="*"` and `symbol="*"` (since these are account-level events, not strategy-specific), `severity="CRITICAL"` for kill switch events and `severity="WARNING"` for daily circuit breaker events.
5. IF the incident journal write or risk event write fails (due to `sqlite3.Error`, `OSError`, `TypeError`, or `ValueError`), THE Kill_Switch_Monitor SHALL log the failure at CRITICAL with `[SYSTEM.CORE]` domain tag including the exception message, but SHALL NOT abort or delay the liquidation protocol. Audit writes are best-effort secondary operations — the liquidation sequence proceeds regardless.

#### Correctness Properties

- **P16 (Permanent records):** FOR ALL incident files written to the `incidents/` directory by kill switch or circuit breaker activations, no code path within the system SHALL delete, rename, overwrite, or rotate those files after creation.
- **P17 (Dual-channel audit):** FOR ALL kill switch activations where both the filesystem and SQLite are accessible, exactly two audit artifacts SHALL be produced: one JSON incident file in `incidents/` AND one row in the `risk_events` table. Failure of either channel SHALL not prevent the other from being attempted.

---

### Requirement 10: Telegram Alerting Integration

**User Story:** As the system operator, I want CRITICAL Telegram alerts for all kill switch and circuit breaker events, so that I am immediately notified even when not watching the dashboard.

**Traceability:** execution_live.md §14, product_requirements.md §4 (NT-03)

#### Acceptance Criteria

1. WHEN the kill switch activates, THE Kill_Switch_Monitor SHALL send a CRITICAL Telegram alert via the injected notifier (if not `None`) containing: event type (`"kill_switch_activation"`), trigger source identifier, HWM equity, current equity, drawdown percentage, number of positions being liquidated (integer count of non-zero positions), and trading mode. THE alert SHALL be sent with a `bypass_cooldown=True` flag (or equivalent mechanism) so that the notifier's 60-second deduplication cooldown does not suppress it.
2. WHEN the daily circuit breaker triggers, THE Kill_Switch_Monitor SHALL send a HIGH-priority Telegram alert via the injected notifier (if not `None`) containing: event type (`"daily_circuit_breaker_activation"`), session-start equity, current equity, loss amount (all as formatted Decimal strings), and the configured `daily_loss_limit_usd`. THE daily circuit breaker alert is subject to the standard 60-second cooldown deduplication (it does not bypass it).
3. IF the notifier dependency is `None` (Feature 6.1 not yet wired or not configured), THE Kill_Switch_Monitor SHALL skip the Telegram alert step entirely without error and without logging a warning. The notifier is an optional constructor-injected dependency per the `LiveContext` pattern.
4. IF the Telegram alert delivery fails (network error, timeout, or any exception raised by the notifier), THE Kill_Switch_Monitor SHALL log the failure at WARNING with `[ORDER.MGMT]` domain tag including the exception message, but SHALL NOT delay or abort the liquidation protocol. THE alert send SHALL be wrapped in `asyncio.wait_for()` with a maximum timeout of 500 milliseconds to prevent a hung network call from consuming the liquidation budget. Notification failure NEVER blocks trading safety actions.

#### Correctness Properties

- **P18 (Non-blocking notification):** FOR ALL kill switch activations, the elapsed time between initiating the Telegram alert step and proceeding to the next protocol step SHALL NOT exceed 500 milliseconds, regardless of network conditions or notifier behavior.

---

### Requirement 11: Configuration Validation

**User Story:** As the system operator, I want invalid or dangerous kill switch configurations to be caught at startup, so that the system never runs with misconfigured safety parameters.

**Traceability:** product_requirements.md §2, contracts.md §5

#### Acceptance Criteria

1. THE existing `SystemConfig` SHALL validate at startup that `risk.kill_switch_max_drawdown_pct` is a value > 0 and ≤ 100. This validation already exists in `RiskConfig` (`Field(default=5.0, gt=0, le=100)`). IF the value is outside this range, THEN `RiskConfig` Pydantic validation SHALL raise a `ValidationError` that terminates the process via `SystemConfig` startup validation before any socket is opened.
2. THE existing `SystemConfig` SHALL validate at startup that `risk.daily_loss_limit_usd` is a value > 0. This validation already exists in `RiskConfig` (`Field(default=10000, gt=0)`). IF the value is ≤ 0, THEN `RiskConfig` Pydantic validation SHALL raise a `ValidationError` that terminates the process via `SystemConfig` startup validation before any socket is opened.
3. THE `risk.gap_scenario_action` field SHALL be converted from `str` to `Literal["flatten_and_halt", "alert_only"]` in `RiskConfig` with default value `"flatten_and_halt"`. IF a config YAML supplies a value not in this literal set, THEN Pydantic validation SHALL raise a `ValidationError` that terminates the process before any socket is opened.
4. WHEN `config.ibkr.trading_mode == "live"` AND `config.risk.gap_scenario_action == "alert_only"`, THE Kill_Switch_Monitor initialization SHALL log WARNING with `[ORDER.MGMT]` domain tag containing the exact message: "gap_scenario_action is 'alert_only' in live mode — operator must monitor gaps manually."
5. IF `risk.kill_switch_max_drawdown_pct` or `risk.daily_loss_limit_usd` is omitted from the config YAML, THEN the `RiskConfig` defaults SHALL apply (`5.0` and `10000` respectively) and the system SHALL start without error.

---

### Requirement 12: Startup Integration with live.py

**User Story:** As the live process, I want the kill switch monitor to start automatically after boot reconciliation passes, so that safety monitoring is active before any strategy generates signals.

**Traceability:** execution_live.md §3, contracts.md §12

#### Acceptance Criteria

1. THE Kill_Switch_Monitor SHALL be created and started in `live.py::_run_gateway()` AFTER boot reconciliation passes (result is `PASSED` or `ADOPTED`) and BEFORE strategy dispatcher activation. The creation order SHALL be: boot reconciliation → Kill_Switch_Monitor creation and task start → strategy dispatcher start.
2. THE Kill_Switch_Monitor SHALL run as a background `asyncio.Task` within the same event loop as the strategy dispatcher. IF the Kill_Switch_Monitor task raises an unhandled exception, THEN the process SHALL log CRITICAL with `[SYSTEM.CORE]` domain tag and terminate via `sys.exit(1)`.
3. WHEN `live.py` starts, THE existing `_check_kill_switch()` function SHALL check for the lockfile BEFORE creating the `LiveContext`, gateway, or any database connections. This check is already implemented and precedes all resource allocation.
4. THE Kill_Switch_Monitor SHALL receive the initial high-water mark equity value at construction. THE startup code SHALL first query `session_state` for a persisted HWM value from the previous session. IF a persisted HWM exists and is > 0, THEN that value SHALL be used as the initial HWM. IF no persisted HWM exists (first run or state DB corruption), THEN the current account equity computed from `VirtualLedger` positions plus cash balance SHALL be used as the initial HWM.
5. THE `session_state` table SHALL be extended with a `high_water_mark_equity TEXT` column (storing a `decimal.Decimal` string representation) to persist the HWM across sessions. THE Kill_Switch_Monitor SHALL update this column on every HWM change via `StatePersistence`.

---

### Requirement 13: Per-Asset Emergency Order Construction

**User Story:** As the execution engine, I want emergency liquidation orders to use appropriate order types for each asset class, so that liquidation succeeds across equities, futures, options, and FX.

**Traceability:** execution_live.md §5

#### Acceptance Criteria

1. THE emergency order construction SHALL determine order type and collar width based on the security type of the position's contract:
   - Equities (`secType="STK"`): `MKT PRT` (Market-with-Protection) as primary order type. IF `MKT PRT` is rejected by the exchange (error code 387 or order rejected with unsupported order type indication), THEN fallback to aggressive limit order at 1.0% from last known price.
   - Futures (`secType="FUT"`): aggressive limit order at 1.0% from last known price.
   - Options (`secType="OPT"`): aggressive limit order at 2.0% from last known price (wider collar for wider bid-ask spreads).
   - FX (`secType="CASH"`): `MKT PRT` (Market-with-Protection).
   - IF `secType` does not match any of the above four types, THEN the emergency order SHALL default to aggressive limit at 1.0% from last known price and log WARNING with `[ORDER.MGMT]` domain tag identifying the unrecognized security type.
2. THE aggressive limit collar price SHALL be computed as: for BUY orders (covering short positions), `limit_price = last_price * (1 + collar_pct / 100)`; for SELL orders (liquidating long positions), `limit_price = last_price * (1 - collar_pct / 100)`. THE "last known price" SHALL be sourced from `VirtualPosition.avg_entry_price` as fallback when no recent market price is available.
3. THE emergency order construction SHALL receive the security type from the ibapi `Contract` object associated with each position. THE `ExecutionManager.liquidate_all()` method SHALL be extended to accept or look up the `Contract` per position so that `secType` is available for order type selection.
4. ALL emergency orders SHALL log at CRITICAL with `[ORDER.MGMT]` domain tag including: order type (`MKT PRT` or `LMT`), collar price (for limit orders) or "N/A" (for MKT PRT), quantity, symbol, security type, action (`BUY`/`SELL`), and the originating strategy name.

---

## Non-Functional Requirements

### NFR-1: Latency Budget

- The atomic liquidation protocol SHALL complete within 5 seconds from kill switch event set to `sys.exit(1)`. Each step is individually time-budgeted via `asyncio.wait_for()`.
- The lockfile poller SHALL detect an externally created lockfile within 1 second (500ms poll interval × 2 cycles).
- Drawdown evaluation SHALL complete within 1ms per fill event (pure Decimal arithmetic on ≤10 positions × ≤10 strategies).

### NFR-2: Test Coverage

- Kill switch and circuit breaker code paths SHALL have 100% line coverage per `tech_constraints.md` §5 (live order path).
- All tests SHALL run without a live TWS connection per `spec_generation_framework.md` §5a (mock-first development).
- Property-based tests SHALL verify P1–P18 using Hypothesis with at least 100 examples each.

### NFR-3: Cross-Platform

- All file paths SHALL use `pathlib.Path` (no string concatenation with OS separators).
- The lockfile mechanism SHALL work identically on Windows and Linux.
- No OS-specific code without `sys.platform == "win32"` guards. The v1 lockfile trigger has no OS-specific code.

### NFR-4: Decimal Precision

- No `float` or `numpy.float64` value SHALL appear in any kill switch or circuit breaker computation variable, intermediate result, or threshold comparison. All conversions from external float sources route through `to_execution_decimal()`.

---

## Edge Cases & Failure Modes

### EC-1: Kill Switch During Boot Reconciliation
- If the kill switch is triggered externally (lockfile appears) during boot reconciliation, `BootReconciler.run()` already checks `kill_switch_event.is_set()` at each major step and aborts with CRITICAL log + `sys.exit(1)`.

### EC-2: Gateway Disconnected During Kill Switch
- If the gateway is not in `CONNECTED` state, emergency orders cannot be submitted. The protocol still sets the event, creates the lockfile, persists state, and exits. The lockfile prevents restart, and positions remain on the broker (operator handles manually via TWS).

### EC-3: Concurrent Kill Switch + Daily Breaker
- If both trigger simultaneously (e.g., a gap opens below both thresholds), the kill switch takes precedence. The daily breaker's partial-cancel logic is skipped — the kill switch does a full global cancel followed by emergency liquidation.

### EC-4: Kill Switch with Zero Open Positions
- If the kill switch triggers but `VirtualLedger.get_all_positions()` returns no non-zero positions, the protocol still executes: sets event, calls `reqGlobalCancel()` (cancels any working orders), writes incident, creates lockfile, exits. No emergency orders are submitted (none needed).

### EC-5: Lockfile Creation Failure
- If the lockfile cannot be created (permissions, disk full), the kill switch activation continues. The in-memory `asyncio.Event` is already set, liquidation proceeds, and `sys.exit(1)` terminates the process. On restart, if the lockfile still doesn't exist, the operator must resolve the filesystem issue. A CRITICAL log warns about the lockfile failure.

### EC-6: Partial Fill During Liquidation
- Emergency orders may receive partial fills. The `on_order_status()` callback updates the virtual ledger. The kill switch does not wait for full fills — the 5-second budget fires `sys.exit(1)` regardless. Remaining unfilled emergency orders stay on the exchange (GTC TIF).

### EC-7: Telegram Alert Failure
- If the notifier is unavailable or the Telegram API is unreachable, the alert is logged locally and the protocol continues. Notification failure never blocks liquidation or exit.

### EC-8: Multiple Kill Switch Triggers Firing Simultaneously
- If the lockfile poller and the drawdown monitor both trigger at the same instant, the `asyncio.Event.set()` call is idempotent. The first trigger starts the liquidation protocol; subsequent triggers observe the event is already set and return without action.

### EC-9: Daily Circuit Breaker Reset Timing
- If the process starts mid-session (after 09:30 ET), the session-start equity is captured at process start (not at 09:30). The daily breaker operates from the actual start of monitoring, not from the theoretical session open.

### EC-10: HWM Persistence Across Restarts
- If the process crashes and restarts (after lockfile is manually deleted), the HWM should be recovered from persisted state. If no persisted HWM exists (first run, or state DB corruption), the HWM initializes from the current account equity at startup.

### EC-11: `risk.gap_scenario_action = "alert_only"` with `trading_mode = "live"`
- This is a valid but dangerous configuration. A WARNING is logged at startup. The operator is responsible for manual gap monitoring. The system does NOT override the config — the operator's choice is respected.

### EC-12: Kill Switch During Emergency Liquidation of Another Trigger
- If the kill switch is already executing its liquidation protocol (e.g., from a drawdown breach) and a second trigger fires (e.g., lockfile), the second trigger observes `kill_switch_event.is_set()` and returns immediately. The liquidation protocol runs exactly once.


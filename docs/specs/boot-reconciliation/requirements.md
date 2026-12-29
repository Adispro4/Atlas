# Requirements Document

## Feature 4.6: Boot Reconciliation

---

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `execution_live.md` | PRIMARY | §8 Boot Reconciliation (PermId mapping, order reconciliation sequence, SR-01–SR-04), §3 Kill Switch (lockfile check at startup, KS-03), §6 Write-Ahead Order Audit (schema, PermId tracking, EM-01–EM-07), §10 Order State Synchronization (broker as truth, PermId not OrderId), §11 Multi-Channel Rejection Auditing (order_audit DDL) |
| `tech_constraints.md` | PRIMARY | §1 Decimal Money Path (PnL comparisons via `to_execution_decimal()`), §2 Async Execution & Thread Safety (janus bridge, asyncio patterns, no shared mutable state), §5 Test Coverage (100% for live order path in `src/execution/`), §6 Error Handling (no bare `except`, specific exception types, exponential backoff), §7 Cross-Platform (pathlib, SIGINT/SIGTERM portable) |
| `contracts.md` | PRIMARY | §10 Virtual Ledger (strategy_positions/strategy_trades DDL, FIFO cost basis), §12 Boot Reconciliation (position verification sequence, discrepancy policy, SR-01–SR-04), §13 Strategy Lifecycle States (state machine for rehydration) |
| `data_pipeline.md` | SECONDARY | §14 Disconnect Recovery (gap-fill coordination post-reconnect — reconciliation must complete before gap-fill begins) |
| `architecture.md` | SECONDARY | §1 Dual-Process Live/Paper (isolated state DBs, distinct lockfiles per mode, parameterized paths), §3 Module Responsibilities (`src/execution/state.py` for state persistence), §4 Cross-Contamination Prevention (execution ↛ backtest) |
| `product_requirements.md` | SECONDARY | SR-01 through SR-08 (State & Reconciliation requirement IDs), §2 Configuration Schema (`risk.reconciliation_policy`), §3 Logging domain tags (`[ORDER.MGMT]`, `[SYSTEM.CORE]`) |
| `spec_generation_framework.md` | GOVERNANCE | §1–§10 (all spec phases, integration matrix, build order validation, anti-overengineering) |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution in This Feature |
|---|---|---|---|
| #9 | Multi-Strategy Same-Symbol — Order Netting at Broker | DIRECTLY RELEVANT | Position reconciliation uses the algebraic sum formula: `sum(virtual_qty[symbol] for all strategies) == physical_qty[symbol]`. Pre-decided: opposing positions are valid; submit full delta. Reconciliation matches by contract identity tuple, not by strategy. |
| #13 | Lock in ID Dispensers — Threading Clarification | RELEVANT | `OrderIdDispenser.seed()` is called during reconnect handshake, which occurs before reconciliation starts. The `threading.Lock` in the dispenser is acceptable per pre-decided resolution (atomic counter, not application state). |
| #15 | DI Application Context (LiveContext) | RELEVANT | Resolved: `LiveContext` frozen dataclass adopted for Phase 4. `BootReconciler` receives dependencies via constructor injection from `LiveContext`. |
| #4 | Strategy State Persistence Table | RELEVANT | Feature 4.5 built `strategy_state` table with full lifecycle state machine. Reconciliation reads lifecycle states during rehydration to determine which strategies had active positions at crash time. |
| #28 | CLI Module Extraction | ALREADY DONE | Feature 4.1 extracted CLI into `src/cli/`. `live.py` already exists as a thin entry point. No action needed for 4.6. |

---

## Audit & Backlog Cross-Reference

### Audit Notes (`audit_notes.md`)

| Entry | Relevance | How This Feature Accounts For It |
|---|---|---|
| Track C C-01: `src/live/` split into `src/gateway/` + `src/execution/` | RELEVANT | Feature 4.6 creates `src/execution/reconciliation.py` (domain layer). No imports from `src/gateway/` internal modules — interacts with `IBKRGateway` via its public async methods only. |
| Track C C-09: `call_soon_threadsafe` scoped exception for kill switch | RELEVANT | Reconciliation does not use `call_soon_threadsafe`. Kill switch interactions are read-only (check `kill_switch_event.is_set()` to abort reconciliation if activated during the process). |
| Track C C-12: `ErrorPolicy` with `IBKR_ERROR_POLICIES` | RELEVANT | Reconciliation uses `IBKR_ERROR_POLICIES` to classify errors from ibapi callbacks during `reqPositions()` / `reqAllOpenOrders()` / `reqExecutions()`. |
| Phase 4 note: "Must use `src/gateway/` and `src/execution/` package names" | COMPLIED | File created at `src/execution/reconciliation.py`. |

### Review Backlog (`review_backlog.md`)

| Entry | Relevance | How This Feature Accounts For It |
|---|---|---|
| Feature 4.5 T3: "live.py / ExecutionManager not wired to StatePersistence — Feature 5.1 must pass the SAME VirtualLedger instance" | RELEVANT | Reconciliation populates the `VirtualLedger` instance that `live.py` creates. The design ensures reconciliation operates on the single shared ledger, not a separate copy. Feature 5.1's wiring is not foreclosed. |
| Feature 4.4 T3: "Gate 6 concentration uses last_price for ALL positions" | NOTED | Post-reconciliation, risk gates are not re-armed by Feature 4.6 (that's Feature 5.1's responsibility). Reconciliation's output is the populated ledger + "pass/halt" signal. |
| Feature 4.5 friction log: bare `except` prohibition tension with non-critical audit writes | NOTED | Reconciliation's audit writes (incident journal, reconciliation log) use specific exception types (`sqlite3.Error`, `OSError`). Non-critical audit failures do not halt reconciliation — they log WARNING and continue. This mirrors the Feature 4.5 pattern. |
| Feature 4.1 T2 (resolved): contractDetails serialization | NOTED | Reconciliation matches positions by contract identity fields (symbol, secType, exchange, currency) — it does not require contractDetails. |

---

## Introduction

Feature 4.6 implements the boot reconciliation gate that runs every time `live.py` starts. Before any strategy can activate, generate signals, or submit orders, the system must verify that its internal state (virtual ledger positions, order audit records, strategy lifecycle states) matches the broker's reality.

The reconciliation is a mandatory startup gate — a blocking sequence that must pass before the process transitions from "booting" to "operational." It handles three categories of discrepancy:

1. **Positions**: Virtual ledger quantities vs. IBKR-reported physical positions.
2. **Orders**: Audit DB order records vs. IBKR-reported open orders.
3. **Downtime events**: Fills, cancellations, or expirations that occurred while the process was not running.

The feature also extends the `session_state` table with phase-aware tracking (booting → reconciling → operational → shutting_down → stopped / crashed) and introduces intentional-liquidation tracking so that deliberately closed positions are not treated as discrepancies on next boot.

---

## Glossary

- **Boot_Reconciler**: The class in `src/execution/reconciliation.py` that orchestrates the reconciliation sequence.
- **Virtual_Ledger**: The in-memory `VirtualLedger` class (`src/execution/execution.py`) tracking per-strategy, per-symbol positions.
- **State_Persistence**: The `StatePersistence` class (`src/execution/state.py`) that owns the `live_state.sqlite` connection and provides position rehydration, session state, and lifecycle management.
- **Order_Audit_DB**: The `audit.sqlite` database containing the `order_audit` table with write-ahead order records.
- **Physical_Position**: A position reported by IBKR via `reqPositions()` callback — the broker's absolute truth.
- **Contract_Identity**: The tuple `(symbol, secType, exchange, currency)` used to match positions between virtual ledger and broker.
- **Reconciliation_Policy**: Config value `risk.reconciliation_policy`: `"halt_and_alert"` (stop and notify operator) or `"auto_adopt"` (adjust virtual state to match broker, with full audit trail). Default: `"auto_adopt"`.
- **Session_Phase**: The current boot phase of the live process: `booting`, `reconciling`, `gap_filling`, `operational`, `shutting_down`, `stopped`, `crashed`.
- **PermId**: IBKR's permanent order identifier that persists across sessions, used for order matching (not the session-scoped `OrderId`).
- **Intentional_Close**: A position closed deliberately (kill switch, operator flatten, strategy exit) and marked with a `close_reason` so reconciliation does not try to recover it.

---

## Requirements

### Requirement 1: Session State Phase Tracking

**User Story:** As a system operator, I want the live process to record its current boot phase in the database, so that crash detection, download safety gates, and diagnostic tools can determine what the process was doing when it last stopped.

#### Acceptance Criteria

1. THE State_Persistence SHALL extend the `session_state` table with columns: `phase` (TEXT NOT NULL, default `'booting'`), `pid` (INTEGER), and `active_strategies` (TEXT, JSON array of strategy names at last checkpoint).
2. WHEN the live process starts, THE State_Persistence SHALL upsert the `session_state` row with `session_dirty=1`, `phase='booting'`, `pid=os.getpid()`, and `active_strategies='[]'`.
3. WHEN a boot phase transition occurs, THE State_Persistence SHALL update the `phase` column and enforce valid transitions: `booting` → `reconciling`, `reconciling` → `gap_filling` or `operational`, `gap_filling` → `operational`, `operational` → `shutting_down`, `shutting_down` → `stopped`, and any phase → `crashed`. IF an invalid transition is attempted, THEN THE State_Persistence SHALL raise `StateTransitionError` with the current and requested phases.
4. WHEN a clean shutdown completes, THE State_Persistence SHALL set `phase='stopped'` and `session_dirty=0`.
5. IF the previous session's `session_dirty=1` and `phase` is not `stopped`, THEN THE Boot_Reconciler SHALL log a CRITICAL `[SYSTEM.CORE]` entry identifying a prior crash, write an incident journal entry to `logs/incidents/` containing: `previous_phase`, `previous_pid`, previous `process_start_time`, `last_heartbeat_time`, `active_strategies` list, and `trading_mode`, and include the previous phase value and pid in the crash context.
6. THE State_Persistence SHALL update `active_strategies` as a JSON array of strategy names with lifecycle state `"active"` at heartbeat time whenever the active strategy set changes (checkpoint on heartbeat).
7. WHEN detecting a stale `session_dirty=1`, THE Boot_Reconciler SHALL verify that the PID recorded in `session_state` is no longer running using `os.kill(pid, 0)` on Linux and `ctypes.windll.kernel32.OpenProcess()` on Windows (guarded by `sys.platform == "win32"`). IF the PID is still running, THE Boot_Reconciler SHALL log WARNING `[SYSTEM.CORE]` "Previous process still running" and SHALL NOT classify it as a crash.
8. IF the `session_state` table already exists without the `phase`, `pid`, or `active_strategies` columns (upgrade from Feature 4.5), THEN THE State_Persistence SHALL add the missing columns via `ALTER TABLE session_state ADD COLUMN` with defaults: `phase` defaults to `'stopped'`, `pid` defaults to `NULL`, `active_strategies` defaults to `'[]'`. The migration SHALL be idempotent — re-running it on an already-migrated table SHALL be a no-op (check `PRAGMA table_info(session_state)` before each `ALTER`).

### Requirement 2: Position Rehydration & Reconciliation

**User Story:** As a system operator, I want the system to compare its persisted positions against the broker's reported positions at every startup, so that position discrepancies caused by fills during downtime, crashes, or manual interventions are detected before trading begins.

#### Acceptance Criteria

1. WHEN boot reconciliation begins, THE Boot_Reconciler SHALL call `StatePersistence.rehydrate_positions()` to load persisted positions from `strategy_positions` into the `VirtualLedger`.
2. THE Boot_Reconciler SHALL request positions from IBKR via `IBKRGateway.request_positions()`, collect all `position` events using `asyncio.wait_for()` with the configurable per-request timeout (default: 30 seconds), wait until `position_end` is received, and then apply a 5-second post-`position_end` collection window to guard against late-arriving events (per EC-16), building a dict of `{Contract_Identity: physical_quantity}`.
3. THE Boot_Reconciler SHALL compute the net virtual position per Contract_Identity as the algebraic sum across all strategies: `sum(virtual_position.quantity for all strategies holding symbol)` per `spec_phase_issues` #9.
4. THE Boot_Reconciler SHALL compare each net virtual quantity against the corresponding physical quantity using `decimal.Decimal` arithmetic via `to_execution_decimal()`. A position matches if and only if the net virtual quantity equals the physical quantity exactly (zero delta — no epsilon tolerance).
5. IF the net virtual quantity equals the physical quantity for every Contract_Identity, THEN THE Boot_Reconciler SHALL log INFO `[ORDER.MGMT]` "Position reconciliation passed" and mark reconciliation as successful.
6. IF a physical position exists with no corresponding virtual position (broker-extra), THEN THE Boot_Reconciler SHALL handle it according to `reconciliation_policy` (see Requirement 6).
7. IF a virtual position exists with no corresponding physical position (virtual-extra), THEN THE Boot_Reconciler SHALL first attempt `reqExecutions()` recovery (see Requirement 4). IF the recovery resolves the discrepancy (virtual position now matches broker), THE Boot_Reconciler SHALL NOT escalate to the reconciliation policy. Only if the discrepancy remains after recovery SHALL the Boot_Reconciler fall through to policy enforcement.
8. IF a quantity mismatch exists (both sides have the Contract_Identity but quantities differ), THEN THE Boot_Reconciler SHALL treat it as a discrepancy and handle it according to `reconciliation_policy`.
9. THE Boot_Reconciler SHALL match positions using the full Contract_Identity tuple `(symbol, secType, exchange, currency)`, not by PermId alone.
10. THE Boot_Reconciler SHALL perform a secondary PermId cross-reference from the `order_audit` table as an informational diagnostic — logging at INFO which fills contributed to each matched position. PermId verification failure with matching positions SHALL log WARNING, not halt reconciliation.
11. ALL monetary comparisons (quantities, prices) SHALL use `decimal.Decimal` via `to_execution_decimal()`. No `float` arithmetic in the reconciliation comparison path.

### Requirement 3: Order Reconciliation (Open Orders)

**User Story:** As a system operator, I want the system to verify that all orders the system believes are open actually exist at the broker, so that phantom orders in the audit DB are detected and stale order records are cleaned up.

#### Acceptance Criteria

1. WHEN boot reconciliation begins (after position reconciliation), THE Boot_Reconciler SHALL call `IBKRGateway.request_open_orders()`, collect all `open_order` and `order_status` events using `asyncio.wait_for()` with the configurable per-request timeout (default: 30 seconds) until `open_order_end` is received.
2. THE Boot_Reconciler SHALL query the `order_audit` table for all records with `status IN ('SUBMITTED', 'PARTIAL_FILL')`.
3. THE Boot_Reconciler SHALL match local audit records against broker-reported open orders using `perm_id` (PermId) as the primary key.
4. WHEN a local record matches a broker-reported open order, THE Boot_Reconciler SHALL update the local `order_audit` record fields: `filled_qty`, `remaining_qty`, `avg_fill_price`, `status`, and `last_updated_at` from broker data, and re-associate the order with its strategy instance by looking up `strategy_name` from the audit record and mapping it to the active strategy's order tracking state.
5. IF a local record has `status='SUBMITTED'` or `'PARTIAL_FILL'` but no matching broker open order exists, THEN THE Boot_Reconciler SHALL flag it for downtime fill/cancel detection (Requirement 4).
6. IF a broker-reported open order has no matching local record, THEN THE Boot_Reconciler SHALL log CRITICAL `[ORDER.MGMT]` "Unknown order on exchange" with `order_id`, `perm_id`, `symbol`, write an incident journal entry, and handle per `reconciliation_policy`. Under `auto_adopt`, the unknown order SHALL be logged and the reconciliation SHALL continue (no automatic cancellation of the unknown order). Under `halt_and_alert`, the process SHALL halt.
7. THE Boot_Reconciler SHALL call `ExecutionManager.mark_burned_orders()` before starting order reconciliation, to transition `PENDING_SUBMIT` orders with no `perm_id` to `BURNED` status.

### Requirement 4: Downtime Fill & Cancel Detection (reqExecutions)

**User Story:** As a system operator, I want the system to detect orders that were filled or cancelled while the process was not running, so that the virtual ledger reflects actual broker positions.

#### Acceptance Criteria

1. WHEN the Boot_Reconciler identifies local orders with `status IN ('SUBMITTED', 'PARTIAL_FILL')` that are not in the broker's open order list, THE Boot_Reconciler SHALL call `reqExecutions()` with a time filter (since last clean shutdown timestamp from `session_state.last_heartbeat_time`) to retrieve execution reports, collecting events using `asyncio.wait_for()` with the configurable per-request timeout (default: 30 seconds).
2. THE Boot_Reconciler SHALL match execution reports to local order records using `PermId`.
3. WHEN an execution report matches an unmatched local order, THE Boot_Reconciler SHALL update the `order_audit` record fields: `status`, `filled_qty`, `remaining_qty`, `avg_fill_price`, `last_fill_price`, and `last_updated_at` with the fill details, and update the `VirtualLedger` via `on_fill()` with the fill data.
4. WHEN a fill from `reqExecutions()` is applied to the `VirtualLedger`, THE Boot_Reconciler SHALL also call `StatePersistence.persist_fill()` to record the trade and update the persisted position atomically.
5. IF a local order cannot be matched by `reqExecutions()` (no execution report and not in open orders), THEN THE Boot_Reconciler SHALL mark the order as `CANCELLED` in the `order_audit` table with `rejection_reason='cancelled_during_downtime'` and log WARNING `[ORDER.MGMT]`.
6. IF `reqExecutions()` returns a fill for an order that is not in the local `order_audit` table, THEN THE Boot_Reconciler SHALL log WARNING `[ORDER.MGMT]` with the PermId and execution details.
7. THE Boot_Reconciler SHALL request executions using the ibapi `reqExecutions(reqId, ExecutionFilter)` method with the execution filter's `time` field set to the `session_state.last_heartbeat_time` formatted as `YYYYMMDD-HH:MM:SS` per ibapi requirements. IF no `last_heartbeat_time` exists (first boot), THE Boot_Reconciler SHALL use an empty string (ibapi interprets this as the current trading day).
8. THE Boot_Reconciler SHALL filter the `reqExecutions()` response client-side by matching each execution report's `PermId` against the set of unmatched local order PermIds. Execution reports for PermIds not in the unmatched set SHALL be ignored (logged at DEBUG). This is necessary because `reqExecutions()` returns ALL executions since the time filter, not just executions for specific orders — the response may be large if the system was offline for an extended period.

### Requirement 5: Intentional Liquidation Tracking

**User Story:** As a system operator, I want the system to distinguish between positions closed deliberately (kill switch, operator action, strategy exit) and positions that disappeared unexpectedly, so that reconciliation does not try to recover intentionally closed positions.

#### Acceptance Criteria

1. THE `VirtualPosition` frozen dataclass SHALL be extended with a `close_reason: str | None` field (default `None`). Valid values are: `"strategy_exit"`, `"kill_switch"`, `"operator_flatten"`, `"reconciliation_adopt"`, or `None`. Since `VirtualPosition` is frozen, the `close_reason` is set once at construction time when the position transitions to FLAT and cannot be modified afterward.
2. THE State_Persistence SHALL persist `close_reason` in the `strategy_positions` table as an additional nullable TEXT column.
3. WHEN the Boot_Reconciler finds a virtual position that was marked with a non-null `close_reason` (side=`FLAT`, quantity=0) and the broker reports no position for that Contract_Identity, THE Boot_Reconciler SHALL treat this as expected — log INFO `[ORDER.MGMT]` "Position intentionally closed: strategy_name={name}, symbol={symbol}, close_reason={reason}" and not raise a discrepancy.
4. WHEN the Boot_Reconciler finds a virtual position with non-zero quantity but no broker position and `close_reason` is `None`, THE Boot_Reconciler SHALL treat this as an unexpected discrepancy and attempt `reqExecutions()` recovery per Requirement 4.
5. IF a virtual position was marked with a non-null `close_reason` (side=`FLAT`, quantity=0) but the broker DOES report a position for that Contract_Identity, THEN THE Boot_Reconciler SHALL treat this as a discrepancy — log WARNING `[ORDER.MGMT]` "Position reopened at broker after intentional close: symbol={symbol}, close_reason={reason}, broker_qty={qty}" and handle per `reconciliation_policy`.
6. THE design MUST extend `VirtualLedger.on_fill()` with an optional `close_reason: str | None = None` parameter. WHEN a fill reduces a position's quantity to zero, THE `VirtualLedger` SHALL construct the resulting FLAT `VirtualPosition` with the provided `close_reason` value. Since `VirtualPosition` is a frozen dataclass, `close_reason` MUST be set at construction time — it cannot be mutated after creation. The `VirtualLedger` MUST also expose a `flatten_position(strategy_name: str, symbol: str, close_reason: str) -> VirtualPosition` method for non-fill closures (kill switch, operator flatten) that zeroes quantity and sets the close_reason without a fill event.

### Requirement 6: Reconciliation Policy Enforcement

**User Story:** As a system operator, I want to choose between automatic state adoption and manual intervention when discrepancies are found, so that I can balance safety with operational convenience.

#### Acceptance Criteria

1. THE Boot_Reconciler SHALL read `config.yaml → risk.reconciliation_policy` to determine discrepancy handling: `"halt_and_alert"` or `"auto_adopt"`.
2. THE config default for `reconciliation_policy` SHALL be `"auto_adopt"`.
3. WHILE `reconciliation_policy` is `"halt_and_alert"` and a position or order discrepancy is detected, THE Boot_Reconciler SHALL log CRITICAL `[ORDER.MGMT]` with the Contract_Identity, virtual quantity, broker quantity, and computed delta, write an incident journal entry, trigger a Telegram notification (if configured), and halt the process via `sys.exit(1)`.
4. WHILE `reconciliation_policy` is `"auto_adopt"` and a position discrepancy is detected, THE Boot_Reconciler SHALL adjust the `VirtualLedger` to match the broker's position, persist the adjustment via `StatePersistence`, log WARNING `[ORDER.MGMT]` with the Contract_Identity, previous virtual quantity, broker quantity, and delta applied, write an incident journal entry, and trigger a Telegram notification (if configured).
5. WHEN auto-adopting a broker-extra position, THE Boot_Reconciler SHALL assign it to a system-level orphan tracker strategy (name: `"orphan"`, exempt from the `BaseStrategy.name` regex validation) in the virtual ledger, log WARNING `[ORDER.MGMT]` with the symbol, secType, quantity, and average cost, and include the orphan assignment in the audit record.
6. WHEN auto-adopting, THE Boot_Reconciler SHALL record a reconciliation audit entry containing: the Contract_Identity, the virtual ledger's previous quantity, the broker's reported quantity, the delta applied, and the PermId-to-order mapping from the audit DB that explains how the broker arrived at its position (sourced from `reqExecutions()` data where available).
7. WHEN auto-adoption completes, THE Boot_Reconciler SHALL re-run the position comparison exactly once (not in a loop) to verify that all discrepancies are resolved. IF any discrepancies remain after the single verification pass, THE Boot_Reconciler SHALL escalate to halt regardless of policy setting.
8. ALL adoption events SHALL be logged at WARNING (not silently), written to the incident journal (`logs/incidents/`), and trigger a Telegram notification via the notifier (if available).

### Requirement 7: Boot Sequence Gate

**User Story:** As a system operator, I want reconciliation to be a mandatory gate that blocks all trading until it passes, so that no strategy can operate against stale or incorrect position data.

#### Acceptance Criteria

1. THE Boot_Reconciler SHALL block all order submissions, signal generation, and strategy activation until reconciliation completes successfully.
2. THE Boot_Reconciler SHALL expose a clear completion signal: a return value from its `run()` method indicating `passed`, `adopted` (auto-adopt succeeded), or `failed`.
3. WHEN reconciliation completes with `passed` or `adopted`, THE State_Persistence SHALL transition `session_state.phase` from `'reconciling'` to `'gap_filling'` if `FeedManager` has active market data subscriptions requiring gap-fill, or directly to `'operational'` if no gap-fill is needed (e.g., no live feed subscriptions configured, or historical-wake mode).
4. WHEN reconciliation fails (policy is `halt_and_alert`, or auto-adopt verification fails), THE Boot_Reconciler SHALL set `session_state.phase` to `'crashed'`, write an incident journal entry to `logs/incidents/`, and the process SHALL exit with code 1.
5. THE Boot_Reconciler SHALL target completion of its reconciliation phase within 15 seconds, dominated by ibapi round-trips (reqPositions + reqAllOpenOrders + reqExecutions). This is a monitoring threshold — IF exceeded, THE Boot_Reconciler SHALL log WARNING `[ORDER.MGMT]` with the elapsed time but SHALL NOT abort. Reconciliation continues to completion regardless of elapsed time.
6. THE Boot_Reconciler SHALL check `kill_switch_event.is_set()` at the start of each major step. IF the kill switch is set at any point during the process, THE Boot_Reconciler SHALL abort reconciliation, set `session_state.phase` to `'crashed'`, write an incident journal entry, log CRITICAL `[SYSTEM.CORE]`, and the process SHALL exit with code 1.

### Requirement 8: OrderIdDispenser Re-Seeding

**User Story:** As a system operator, I want the order ID counter to be correctly seeded from both persisted state and TWS on every startup, so that order IDs are never reused.

#### Acceptance Criteria

1. WHEN `IBKRGateway.connect()` completes, the `nextValidId` callback SHALL have fired and the value SHALL be stored on the gateway's `next_valid_order_id` attribute for seeding.
2. THE Boot_Reconciler SHALL verify that the `OrderIdDispenser` has been seeded by checking an `is_seeded` property. This property does NOT currently exist on `OrderIdDispenser` — the design MUST add a `_seeded: bool = False` flag to `OrderIdDispenser.__init__()`, set it to `True` in `seed()`, and expose it as `@property is_seeded -> bool`. THE Boot_Reconciler SHALL check `order_id_dispenser.is_seeded` after connection completes.
3. THE `OrderIdDispenser.seed()` method SHALL apply `max(current_next_id, next_valid_id)`, ensuring the counter never decreases (already implemented in Feature 4.2).
4. IF the `OrderIdDispenser` has not been seeded after connection (no `nextValidId` received), THEN THE Boot_Reconciler SHALL set `session_state.phase` to `'crashed'`, log CRITICAL `[SYSTEM.CORE]` "OrderIdDispenser not seeded — cannot safely allocate order IDs", and halt the process.

### Requirement 9: Crash Detection & Incident Recording

**User Story:** As a system operator, I want the system to detect when the previous session crashed and record the crash context, so that I have forensic data for diagnosis.

#### Acceptance Criteria

1. WHEN boot reconciliation begins and `session_state.session_dirty = 1` with `phase` not equal to `'stopped'`, THE Boot_Reconciler SHALL classify this as a prior crash.
2. THE Boot_Reconciler SHALL write a crash incident via `_write_incident()` with `event_type="crash_detected"` to `logs/incidents/` containing: `previous_phase`, `previous_pid`, `process_start_time`, `last_heartbeat_time`, `active_strategies` list, and `trading_mode`.
3. THE Boot_Reconciler SHALL log CRITICAL `[SYSTEM.CORE]` with the crash detection summary.
4. IF the notifier is available, THEN THE Boot_Reconciler SHALL send a Telegram notification with the crash summary. IF notification delivery fails, THE Boot_Reconciler SHALL log WARNING and proceed — notification failure SHALL NOT prevent reconciliation from continuing.
5. THE Boot_Reconciler SHALL proceed with reconciliation after crash detection — crash detection is informational, not a halt condition (the reconciliation itself determines whether to proceed or halt).

### Requirement 10: Dual-Process Isolation

**User Story:** As a system operator, I want live and paper trading processes to have completely independent reconciliation, so that activating or crashing one does not affect the other.

#### Acceptance Criteria

1. THE Boot_Reconciler SHALL use the `state_db_path` and `audit_db_path` from `LiveContext`, which are parameterized per trading mode in `config.yaml → storage.live_state_db` and `storage.audit_db`.
2. THE session_state phase tracking, reconciliation results, and incident journal entries SHALL be scoped to the current process's trading mode, with `trading_mode` included in every written record.
3. THE Boot_Reconciler SHALL NOT open, read, or write any database file or state file belonging to the other trading mode's configured paths.
4. THE kill switch lockfile check (`.kiro/KILLSWITCH_{MODE}`) SHALL have already been performed by `live.py` before reconciliation begins (already implemented in Feature 4.1).

### Requirement 11: Notification Integration

**User Story:** As a system operator, I want to receive immediate alerts for reconciliation failures, crash detections, and auto-adopt actions, so that I can respond to abnormal conditions even when not watching the console.

#### Acceptance Criteria

1. WHEN reconciliation fails (halt_and_alert policy triggered), THE Boot_Reconciler SHALL send a CRITICAL Telegram notification with: trading mode, number of position discrepancies, number of order discrepancies, discrepancy summary, and action taken ("HALTED — operator intervention required").
2. WHEN auto-adopt modifies the virtual ledger, THE Boot_Reconciler SHALL send a WARNING Telegram notification with: trading mode, number of positions adopted, details of each adoption (symbol, quantity delta, source PermIds).
3. WHEN a prior crash is detected, THE Boot_Reconciler SHALL send a CRITICAL Telegram notification with: previous phase, PID, last heartbeat time.
4. WHEN an unknown order is found on the exchange, THE Boot_Reconciler SHALL send a CRITICAL Telegram notification with: order_id, perm_id, symbol, action, order_type, and quantity.
5. IF the notifier is `None` (Feature 6.1 not yet wired), THE Boot_Reconciler SHALL log the notification content at the matching severity level (CRITICAL log for CRITICAL notifications, WARNING log for WARNING notifications) but SHALL NOT fail. Notification delivery is best-effort per NT-04.
6. ALL notifications SHALL be sent asynchronously with a 10-second timeout. IF delivery fails (timeout, network error, Telegram API error), THE Boot_Reconciler SHALL log WARNING and continue without retry.

### Requirement 12: reqExecutions Gateway Method

**User Story:** As the reconciliation module, I need the gateway to expose a `request_executions()` method wrapping ibapi's `reqExecutions()`, so that I can retrieve fills that occurred during downtime.

#### Acceptance Criteria

1. THE IBKRGateway SHALL expose an async `request_executions(req_id: int, exec_filter: object) -> None` method that calls `EClient.reqExecutions(reqId, execFilter)`.
2. THE IBKRGateway SHALL override the `execDetails(reqId, contract, execution)` and `execDetailsEnd(reqId)` EWrapper callbacks, pushing structured event dicts to the janus queue with types `"exec_details"` and `"exec_details_end"`.
3. THE `exec_details` event dict SHALL include: `req_id`, `perm_id`, `order_id`, `exec_id`, `time`, `account`, `exchange`, `side`, `shares`, `price`, `avg_price`, `cum_qty`, and `contract` (serialized as dict). Commission data is NOT included in `exec_details` — it arrives separately via the `commissionReport` callback and is correlated by `exec_id`.
4. THE `KNOWN_EVENT_TYPES` frozenset SHALL be extended from 20 to 23 entries with the addition of `"exec_details"`, `"exec_details_end"`, and `"commission_report"`.
5. THE IBKRGateway SHALL override the `commissionReport(commissionReport)` EWrapper callback, pushing a `"commission_report"` event dict with: `exec_id`, `commission`, `currency`, `realized_pnl`.
6. THE `request_executions()` method SHALL call the existing `_check_outbound_preconditions()` method to verify connected state and kill switch not set before calling the ibapi method.
7. THE `commissionReport` callback may arrive AFTER `execDetailsEnd` due to ibapi's asynchronous delivery model. THE Boot_Reconciler SHALL treat commission data as best-effort enrichment — if a `commission_report` event arrives and can be correlated to a previously processed `exec_details` event by `exec_id`, THE Boot_Reconciler SHALL update the corresponding trade record's commission field. If no matching `exec_details` was processed (late or out-of-order), THE Boot_Reconciler SHALL log the commission report at DEBUG and discard it. Commission data is NOT required for position reconciliation correctness.

### Requirement 13: Reconciliation Sequencing Within Boot

**User Story:** As the live process orchestrator, I want a well-defined reconciliation sequence that integrates cleanly with the existing boot flow in `live.py`, so that the feature can be wired without restructuring the entire startup.

#### Acceptance Criteria

1. THE boot reconciliation sequence SHALL be:
   a. Phase transition: `booting` → `reconciling`.
   b. `ExecutionManager.mark_burned_orders()` — clean up pre-crash write-ahead records.
   c. `StatePersistence.rehydrate_positions()` — load persisted positions into VirtualLedger.
   d. Order reconciliation — reqAllOpenOrders + PermId matching + reqExecutions for unmatched.
   e. Position reconciliation — reqPositions + algebraic sum comparison + policy enforcement.
   f. Verification pass — re-run comparison after any adoptions.
   g. Phase transition: `reconciling` → `gap_filling` (or `operational`).
2. THE Boot_Reconciler SHALL receive its dependencies via constructor injection: `LiveContext`, `IBKRGateway`, `VirtualLedger`, `StatePersistence`, `ExecutionManager`, an optional notifier, and an optional `kill_switch_event: asyncio.Event`.
3. THE Boot_Reconciler SHALL expose a single async `run()` method that executes the full sequence and returns a result enum (`passed`, `adopted`, `failed`).
4. THE Boot_Reconciler SHALL register itself as a temporary consumer on the `IBKRGateway` dispatcher to receive `position`, `position_end`, `open_order`, `open_order_end`, `order_status`, `exec_details`, `exec_details_end`, and `commission_report` events, and deregister after reconciliation completes. THE Boot_Reconciler SHALL also call `deregister_consumer()` on error and timeout paths (not only on success) to prevent consumer leaks.
5. THE Boot_Reconciler SHALL use `asyncio.wait_for()` with a configurable timeout (default: 30 seconds) for each ibapi request-response cycle to prevent hanging on unresponsive TWS. IF a timeout occurs, THE Boot_Reconciler SHALL log CRITICAL `[ORDER.MGMT]` with the timed-out request type and elapsed time, call `deregister_consumer()`, and return `failed`.
6. THE Boot_Reconciler SHALL validate all incoming event dicts from the janus queue before processing. At minimum, each `position` event SHALL be verified to contain `contract` (dict with `symbol`, `secType`, `exchange`, `currency` keys), `position` (numeric), and `avg_cost` (numeric). Each `open_order` event SHALL be verified to contain `order_id` (int), `perm_id` (int), and `contract` (dict). Each `exec_details` event SHALL be verified to contain `perm_id` (int), `shares` (numeric), `price` (numeric), and `side` (str). Events failing validation SHALL be logged at WARNING `[ORDER.MGMT]` with the event type and missing/invalid fields, and SHALL be skipped (not crash reconciliation). This aligns with `contracts.md` §5 (Pydantic validation at trust boundaries).

---

## Non-Functional Requirements

### NFR-1: Test Coverage

THE `src/execution/reconciliation.py` module SHALL achieve 100% line coverage via `pytest-cov` per `tech_constraints.md` §5 (Live Order Path critical path). All tests SHALL run without a live TWS connection (mock-first, per `spec_generation_framework.md` §5a).

### NFR-2: Decimal Precision

ALL quantity comparisons and PnL calculations in the reconciliation path SHALL use `decimal.Decimal` via `to_execution_decimal()`. No `float` arithmetic for monetary values.

### NFR-3: UTC Timestamps

ALL timestamps generated or compared by the reconciliation module SHALL be UTC-aware (`datetime.now(tz=UTC)`, ISO 8601 format).

### NFR-4: Cross-Platform Compatibility

THE reconciliation module SHALL use `pathlib.Path` for all file system operations. No platform-specific code without `sys.platform` guards. No OS-specific signal handling.

### NFR-5: Error Specificity

THE reconciliation module SHALL NOT use bare `except Exception` in the live path. All exception handlers SHALL catch specific types (`sqlite3.Error`, `OSError`, `asyncio.TimeoutError`, `IBKRConnectionError`, `StateError`, `PrecisionError`). Non-critical audit writes (incident journal, notification) SHALL catch `(sqlite3.Error, OSError)` and log WARNING without raising.

### NFR-6: Performance Budget

THE reconciliation phase SHALL target completion within 15 seconds. This budget is dominated by ibapi round-trips, not computation. If the budget is exceeded due to large position counts (100+ symbols), the module SHALL log WARNING but not halt — it continues to completion.

### NFR-7: Logging Domain Tags

THE reconciliation module SHALL use `[ORDER.MGMT]` domain tag for order and position reconciliation operations, and `[SYSTEM.CORE]` for session state, crash detection, and boot phase transitions.

### NFR-8: No Cross-Package Contamination

THE `src/execution/reconciliation.py` SHALL NOT import from `src/backtest/`. It MAY import from `src/core/` and `src/execution/`. It receives `IBKRGateway` via constructor injection (typed as the concrete class or a protocol), not via direct import from `src/gateway/gateway.py`.

---

## Edge Cases & Failure Modes

### EC-1: First-ever Boot (Clean State)
No prior `session_state` row exists. `StatePersistence.__aenter__()` creates it with `session_dirty=1`, `phase='booting'`. Reconciliation finds zero virtual positions, zero broker positions. Passes trivially.

### EC-2: Clean Shutdown → Restart
Previous `session_state` has `session_dirty=0`, `phase='stopped'`. No crash detected. Standard reconciliation runs — positions should match if no manual intervention occurred at the broker.

### EC-3: Crash During Trading (session_dirty=1, phase='operational')
Crash detected. Reconciliation may find downtime fills (orders that filled while process was down). `reqExecutions()` recovers them. Virtual ledger updated.

### EC-4: Crash During Reconciliation (session_dirty=1, phase='reconciling')
Previous reconciliation was interrupted. The current boot re-runs reconciliation from scratch (idempotent — rehydrate from DB, re-query broker).

### EC-5: Multi-Strategy Opposing Positions
Strategy A: LONG 100 AAPL. Strategy B: SHORT 50 AAPL. Net virtual: +50. Broker reports +50. Reconciliation passes. Both strategies retain their individual positions in the virtual ledger.

### EC-6: Kill Switch Activated During Reconciliation
`kill_switch_event` becomes set while reconciliation is in progress. Reconciliation aborts immediately, sets `phase='crashed'`, logs CRITICAL, exits.

### EC-7: TWS Disconnects During Reconciliation
`IBKRGateway.request_positions()` or `request_open_orders()` fails with `IBKRConnectionError`. Reconciliation fails, sets phase to `crashed`, halts.

### EC-8: reqExecutions Timeout
`reqExecutions()` does not return within the 30-second timeout. Reconciliation treats the affected orders as unresolvable and falls through to `reconciliation_policy`.

### EC-9: Orphan Broker Position (No Virtual Counterpart)
Broker reports position in MSFT but virtual ledger has no MSFT position across any strategy. Under `auto_adopt`: assigned to `orphan` strategy. Under `halt_and_alert`: halt.

### EC-10: Position Intentionally Closed Before Crash
Operator issued a flatten command. Position marked with `close_reason='operator_flatten'`, side=FLAT, qty=0. Broker reports no position. Reconciliation sees the intentional close and skips — no discrepancy raised.

### EC-11: Partial Fill During Downtime
Order was at 100 shares, filled 60 during downtime, 40 still open. `reqAllOpenOrders()` reports the order with remaining=40. `reqExecutions()` reports the 60-share fill. Reconciliation updates both the audit DB and virtual ledger.

### EC-12: Order Burned But TWS Never Received It
`order_audit` has `status='PENDING_SUBMIT'`, no `perm_id`. `mark_burned_orders()` transitions it to `BURNED`. Not included in reconciliation matching.

### EC-13: Multiple Fills for Same Order During Downtime
A single order received 3 partial fills while the process was down. `reqExecutions()` returns all 3 execution reports. Reconciliation applies each fill sequentially to the virtual ledger (order matters for FIFO cost basis).

### EC-14: Paper and Live Processes Running Simultaneously
Each process uses its own `state_db_path`, `audit_db_path`, and `client_id`. Reconciliation in the paper process does not see or modify live state, and vice versa.

### EC-15: Zero Positions, Multiple Open Orders
No open positions on either side, but the broker has 3 working orders (limit orders waiting to fill). All 3 match local audit records by PermId. Reconciliation passes for positions. Order reconciliation passes with matched orders re-associated.

### EC-16: reqPositions Returns Stale Position End
`positionEnd` arrives before all `position` events due to TWS timing. The Boot_Reconciler SHALL collect events with a timeout rather than relying solely on `position_end` as the terminal signal. A 5-second collection window after `position_end` guards against late-arriving events.


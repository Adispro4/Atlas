# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `execution_live.md` | PRIMARY | §3 Kill switch mechanisms & atomic liquidation protocol, §5 Bracket enforcement (GTC children survive disconnect), §7 Order lifecycle TIF policies (DAY vs GTC), §10 Order state synchronization (broker is truth), §14 Alerting severity routing (SD-01–SD-05) |
| `tech_constraints.md` | PRIMARY | §1 Decimal money path (PnL/equity snapshots use `decimal.Decimal`), §2 asyncio sole framework / janus thread bridge / `call_soon_threadsafe` scoped exception (C-09: kill switch bypasses janus), §7 Cross-platform portability (`SIGINT`/`SIGTERM` only, no `CTRL_C_EVENT`/`os.fork()`), §7 Kill switch lockfile `.kiro/KILLSWITCH_{MODE}`, §9 Prohibition table |
| `contracts.md` | PRIMARY | §1 OOP/DI (constructor injection, no singletons), §10 Virtual ledger schema (`strategy_positions`, `strategy_trades`), §11 Computation time budget (strategy tasks cancelled on shutdown), §13 Strategy lifecycle states (`active`→`paused`→`disabled`, `flattened`) |
| `product_requirements.md` | PRIMARY | SD-01 Pause mode, SD-02 Full shutdown, SD-03 Dashboard + CLI triggers, SD-04 Startup recovery via reconciliation, SD-05 Timestamped state snapshot to audit DB, §2 `shutdown` config section, §3 Logging domain tags (`[SYSTEM.CORE]`, `[ORDER.MGMT]`) |
| `architecture.md` | PRIMARY | §1 Dual-process live/paper isolation (separate state DBs, lockfiles), §3 `src/execution/shutdown.py` file responsibility, §4 Cross-contamination DAG (`src/execution/` → `src/gateway/` one-way) |
| `data_pipeline.md` | SECONDARY | §7 Live cache flush on strategy deactivation, §14 Disconnect recovery (shutdown is the inverse — no gap-fill needed on orderly exit) |

## Spec Phase Issues Cross-Reference

| Issue | Status | Resolution in This Feature |
|---|---|---|
| #1 Engine dispatch hooks | Resolved (Feature 5.1) | Shutdown calls `StrategyDispatcher.run()`'s `shutdown_event` — the dispatcher already awaits this event and cancels all strategy tasks on set. |
| #2 Capital weight binding | Resolved (Feature 5.2) | Shutdown persists `CapitalAllocator.get_all_summaries()` into the state snapshot. |
| #4 Strategy state table | Resolved (Feature 4.5) | Shutdown calls `StatePersistence.transition_state()` for each active strategy. The `strategy_state` table already exists with `current_state`, `previous_state`, `transition_reason`, `last_transition_at`. |
| #7 on_fill() boundary | Relevant | In-flight fills arriving during teardown Phase 1 (signal halt) are still processed by the `ExecutionManager.on_order_status()` callback via the gateway dispatcher. Shutdown waits for the dispatcher to drain before disconnecting. |
| #13 Lock in ID dispensers | Resolved (Feature 4.2) | `OrderIdDispenser` persists its counter on every `allocate()` call via SQLite. No additional shutdown-specific persist needed — the latest counter is already on disk. |
| #15 DI / LiveContext | Resolved (Track C) | `ShutdownManager` receives dependencies via constructor injection using the existing `LiveContext` pattern. |
| #20 Universe strategy guard rail | Relevant | Shutdown logic must not hardcode `BaseStrategy`-only assumptions. Strategy iteration uses the dispatcher's `_active_strategies` dict which is strategy-type-agnostic. Pause-mode entry-order cancellation identifies parent orders by `parent_id IS NULL` in the audit table — this works for both single-symbol and universe strategy orders. |
| #29 Dual dispatch mode | Relevant | Shutdown works identically in both Mode A (tick-based) and Mode B (historical-wake). The dispatcher's `shutdown_event` is mode-agnostic — both `_dispatch_mode_a_loop`, `_dispatch_mode_b_loop`, and `_dispatch_daily_loop` check it. Mode B strategies that are sleeping between polls wake up and exit cleanly when the event is set. |

## Audit & Backlog Cross-Reference

| Source | Item | Resolution |
|---|---|---|
| `audit_notes.md` — Track C C-01 | `src/live/` split into `src/gateway/` + `src/execution/` | Shutdown module placed at `src/execution/shutdown.py` per the post-split layout. All imports use `src.execution.*` and `src.gateway.*`. |
| `audit_notes.md` — Track C C-09 | `call_soon_threadsafe` scoped exception for kill switch | Kill switch preempts graceful shutdown at any phase. If the kill switch fires during teardown, the kill switch's `_activate()` protocol (which uses `call_soon_threadsafe` for the event set, then `sys.exit(1)`) takes precedence. Shutdown does not suppress or intercept kill switch activation. |
| `review_backlog.md` — Feature 4.1 T3 | `live.py` `_signal_handler()` uses `sys.exit(0)` directly from signal handler | **Directly incorporated**: This feature replaces the signal handler with an `asyncio.Event`-based shutdown pattern. The signal handler sets the shutdown event; the main coroutine awaits it and runs the orderly teardown sequence. |
| `review_backlog.md` — Feature 4.5 T3 | `live.py` `ExecutionManager` not wired to `StatePersistence` shared ledger | **Already resolved**: Feature 4.6 wired the shared `VirtualLedger` instance through `ExecutionManager(ledger=ledger)`. Shutdown reads positions from this shared ledger. |
| `steering_friction_log.md` — 2026-09-22 | Phase 5 stale `src/live/` references in `spec_generation_framework.md` §9 | Complying with actual `src/execution/` layout. This feature's deliverable is `src/execution/shutdown.py`, not `src/live/shutdown.py`. |

## Introduction

Feature 5.5 implements graceful shutdown for the live trading system. It provides two modes — pause (halt signal generation while preserving positions and market data feeds) and full shutdown (persist state, optionally cancel orders, disconnect, exit process) — triggered by OS signals, programmatic API, or future dashboard buttons.

The kill switch (Feature 5.4) always preempts graceful shutdown. If a drawdown breach or external trigger activates the kill switch during any teardown phase, the kill switch's atomic liquidation protocol takes over immediately.

## Glossary

- **Shutdown_Manager**: The orchestrator class in `src/execution/shutdown.py` that coordinates the multi-phase teardown sequence.
- **Pause_Mode**: Shutdown mode where strategies stop generating signals but market data feeds remain active, drawdown monitoring continues, and exit orders (bracket SL/TP) are preserved.
- **Full_Shutdown**: Shutdown mode where the process persists all state, optionally cancels orders, disconnects from TWS, and exits.
- **State_Snapshot**: A timestamped capture of the complete system state (positions, orders, equity, strategy states, config hash) written to both `audit.sqlite` and `logs/incidents/` at shutdown.
- **Shutdown_Event**: An `asyncio.Event` shared between the signal handler, the Shutdown_Manager, and the Strategy_Dispatcher. Setting this event initiates the teardown sequence.
- **Teardown_Phase**: One of four sequential stages in the shutdown protocol, each with its own timeout ceiling.
- **Strategy_Dispatcher**: The `StrategyDispatcher` class (Feature 5.1) that manages strategy task lifecycle and already awaits the Shutdown_Event.
- **Kill_Switch_Monitor**: The `KillSwitchMonitor` class (Feature 5.4) that runs as a concurrent asyncio task and may fire `sys.exit(1)` at any time.
- **Gateway**: The `IBKRGateway` class (Feature 4.1) providing `disconnect()`, `request_global_cancel()`, `cancel_order()`, and `is_connected`.
- **State_Persistence**: The `StatePersistence` class (Feature 4.5) managing `live_state.sqlite` and `audit.sqlite`.

## Requirements

### Requirement 1: Shutdown Trigger — OS Signal Handler Replacement (SD-03)

**User Story:** As an operator, I want `SIGINT` (Ctrl+C) and `SIGTERM` to initiate an orderly shutdown instead of an abrupt process exit, so that my positions and orders are persisted safely.

#### Acceptance Criteria

1. WHEN a `SIGINT` or `SIGTERM` signal is received, THE Shutdown_Manager SHALL read `config.shutdown.mode` (either `"pause"` or `"full"`) and set the Shutdown_Event, initiating the teardown sequence in the configured default mode.
2. THE Shutdown_Manager SHALL replace the current `sys.exit(0)` signal handler in `live.py` with a handler that sets the Shutdown_Event via `loop.call_soon_threadsafe(shutdown_event.set)` (signal handlers execute in the main thread, not the asyncio event loop thread). THE handler SHALL NOT call `sys.exit()` directly.
3. THE Shutdown_Manager SHALL use `signal.signal()` for both `SIGINT` and `SIGTERM` registration, without using platform-specific constructs (`CTRL_C_EVENT`, `SIGUSR1`, `os.fork()`).
4. IF the signal handler is invoked a second time while a shutdown is already in progress (i.e., `shutdown_event.is_set()` returns `True`), THEN THE Shutdown_Manager SHALL log a WARNING with `[SYSTEM.CORE]` domain tag indicating a duplicate signal was received and take no additional action (no double-shutdown).
5. THE Shutdown_Manager SHALL support a programmatic `initiate(mode)` async method accepting `"pause"` or `"full"` as the shutdown mode, callable from the dashboard route (Feature 6.2) or any coroutine context.
6. IF `initiate(mode)` is called with a value other than `"pause"` or `"full"`, THEN THE Shutdown_Manager SHALL raise a `ValueError` without setting the Shutdown_Event.
7. IF `config.shutdown.mode` contains a value other than `"pause"` or `"full"` at signal reception time (e.g., due to in-memory corruption after Pydantic validation), THEN THE Shutdown_Manager SHALL default to `"full"` mode, log a WARNING with `[SYSTEM.CORE]` domain tag indicating the invalid config value and the fallback, and proceed with full shutdown teardown.

### Requirement 2: Pause Mode — Signal Halt with Position Preservation (SD-01)

**User Story:** As an operator, I want to pause the system so strategies stop trading while I keep visibility into positions via live market data, and I can resume instantly without a gap-fill.

#### Acceptance Criteria

1. WHEN the Shutdown_Manager receives a pause mode request, THE Shutdown_Manager SHALL set the Shutdown_Event so the Strategy_Dispatcher stops all strategy signal generation.
2. WHILE in pause mode, THE Shutdown_Manager SHALL keep the Gateway connection alive (heartbeat responses received within `config.yaml → ibkr.heartbeat_timeout_sec`) and all active market data feeds (`reqMktData` subscriptions) streaming without interruption.
3. WHILE in pause mode, THE Kill_Switch_Monitor SHALL continue periodic drawdown evaluation at the configured evaluation interval (default 10 seconds) using mark-to-market equity from confirmed broker callbacks.
4. WHEN entering pause mode, THE Shutdown_Manager SHALL transition every strategy whose current state is `active` to `paused` state via `StatePersistence.transition_state()`, with reason `"graceful_pause"`, and SHALL skip strategies already in `paused`, `isolated`, `flattened`, or `disabled` state without error.
5. WHEN entering pause mode, THE Shutdown_Manager SHALL cancel all working entry orders (orders with `parent_id IS NULL` and `status IN ('SUBMITTED', 'PARTIAL_FILL')`) for paused strategies via `Gateway.cancel_order()`, and SHALL update the virtual ledger with the already-filled portion of any partially filled order based on the last confirmed `orderStatus` callback before cancellation.
6. WHILE in pause mode, THE Shutdown_Manager SHALL preserve all bracket children (SL/TP orders with `parent_id IS NOT NULL`) protecting existing positions, because bracket children use `tif="GTC"` and survive independently.
7. THE Shutdown_Manager SHALL log every cancelled entry order at INFO with `[ORDER.MGMT]` domain tag, including order_id, strategy_name, and symbol.
8. THE Shutdown_Manager SHALL record every entry order cancellation in the `order_audit` table with status `"CANCELLED"` and `rejection_reason = "graceful_pause"`.
9. WHEN entering pause mode, THE Shutdown_Manager SHALL write an incident record to `logs/incidents/` via `StatePersistence._write_incident()` with `event_type = "graceful_pause"` and a details dict containing: strategy states (name and previous state for each transitioned strategy), cancelled order IDs, open position summary (strategy_name, symbol, quantity, side per position), and the persisted high-water mark equity value.
10. THE Shutdown_Manager SHALL persist the current high-water mark equity via `StatePersistence.persist_hwm()` before transitioning any strategy state or cancelling any order.
11. IF `Gateway.cancel_order()` fails for a specific order during pause entry (gateway disconnected or order already filled/cancelled by broker), THEN THE Shutdown_Manager SHALL log the failure at WARNING with `[ORDER.MGMT]` domain tag including order_id and error detail, and SHALL continue cancelling remaining orders without aborting the pause sequence.
12. WHEN the Shutdown_Manager receives a resume request while in pause mode, THE Shutdown_Manager SHALL clear the Shutdown_Event and transition every strategy whose current state is `paused` and whose `previous_state` was `active` back to `active` state via `StatePersistence.transition_state()` with reason `"operator_resume"`, so the Strategy_Dispatcher resumes signal generation using bars already present in the live cache without triggering a gap-fill.
13. WHEN resuming from pause mode, THE Shutdown_Manager SHALL atomically re-validate both conditions immediately before clearing the Shutdown_Event: (a) the Gateway connection is alive (`Gateway.is_connected` returns `True`), and (b) at least one market data tick has been received within the staleness window (2× base bar interval). IF either condition fails at the exact moment of the re-validation check, THEN THE Shutdown_Manager SHALL log at WARNING with `[SYSTEM.CORE]` domain tag and trigger the standard reconnection protocol before completing the resume. The two checks and the event clear SHALL execute as a single uninterrupted sequence (no `await` between the final check and `shutdown_event.clear()`) to prevent a staleness race.

### Requirement 3: Full Shutdown — Orderly Process Exit (SD-02)

**User Story:** As an operator, I want the system to persist all state and disconnect cleanly from TWS when I stop it, so the next startup can reconcile correctly.

#### Acceptance Criteria

1. WHEN the Shutdown_Manager receives a full shutdown request, THE Shutdown_Manager SHALL execute a four-phase teardown sequence (Phase 1: Signal Halt + Order Handling, Phase 2: State Persistence, Phase 3: Gateway Disconnect, Phase 4: Final Cleanup) with a cumulative budget of 30 seconds across all phases.
2. THE Shutdown_Manager SHALL execute Phase 1 (Signal Halt + Order Handling) with a 10-second timeout ceiling: set the Shutdown_Event, wait for the Strategy_Dispatcher to cancel all strategy tasks, then handle working orders per the `leave_orders_on_exchange` config.
3. WHERE `config.shutdown.leave_orders_on_exchange` is `false`, THE Shutdown_Manager SHALL call `Gateway.request_global_cancel()` and wait up to 5 seconds (within Phase 1's 10-second budget) for cancel confirmations before proceeding.
4. WHERE `config.shutdown.leave_orders_on_exchange` is `true`, THE Shutdown_Manager SHALL log all working orders at INFO with `[ORDER.MGMT]` domain tag (order_id, symbol, status, tif) and proceed without cancellation.
5. THE Shutdown_Manager SHALL execute Phase 2 (State Persistence) with a 10-second timeout ceiling: flush all pending `StatePersistence` heartbeat data via `stop_heartbeat()`, persist the current high-water mark equity via `persist_hwm()`, create a backup of `live_state.sqlite` via `create_backup()`, and call `StatePersistence.mark_clean_shutdown()`.
6. THE Shutdown_Manager SHALL execute Phase 3 (Gateway Disconnect) with a 5-second timeout ceiling: call `Gateway.disconnect()` which handles TCP socket close, thread join, and janus queue drain.
7. THE Shutdown_Manager SHALL execute Phase 4 (Final Cleanup) with a 5-second timeout ceiling: flush logging handlers and perform any remaining resource cleanup.
8. IF any phase exceeds its timeout ceiling, THEN THE Shutdown_Manager SHALL log a WARNING with `[SYSTEM.CORE]` domain tag identifying the timed-out phase and the elapsed time in milliseconds, abandon the remaining work in that phase, and proceed immediately to the next phase.
9. WHEN the full teardown sequence completes (all four phases finished or timed out), THE Shutdown_Manager SHALL return control to `live.py` which calls `sys.exit(0)`.
10. IF the kill switch is activated while a graceful shutdown is already in progress, THEN THE Shutdown_Manager SHALL yield to the kill switch's atomic liquidation protocol and skip the remaining shutdown phases.
11. THE Shutdown_Manager SHALL transition all strategies in `active` or `isolated` state to `paused` state via `StatePersistence.transition_state()` with reason `"graceful_shutdown"` during Phase 1, before the Strategy_Dispatcher cancels dispatch tasks.
12. THE Shutdown_Manager SHALL update the session phase to `"shutting_down"` at the start of Phase 1 via `StatePersistence.update_phase("shutting_down")`.
13. THE Shutdown_Manager SHALL update the session phase to `"stopped"` at the end of Phase 2 (after `mark_clean_shutdown()`).
14. THE Shutdown_Manager SHALL track Phase 3 completion via an internal `phase3_executed` flag set only when Phase 3 is entered through the normal teardown sequence. A `Gateway.disconnect()` call triggered by the kill switch or any other path outside the four-phase sequence SHALL NOT be counted as Phase 3 completion.

### Requirement 4: Kill Switch Preemption

**User Story:** As an operator, I want the kill switch to always take priority over graceful shutdown, so a drawdown breach during teardown still triggers emergency liquidation.

#### Acceptance Criteria

1. WHILE a graceful shutdown is in progress, THE Kill_Switch_Monitor SHALL continue executing its full monitoring loop (periodic drawdown evaluation at the configured interval and all registered trigger watchers) without interruption.
2. IF the kill switch activates during any shutdown phase (signal received, dispatcher stopping, state persistence, connection teardown), THEN THE Kill_Switch_Monitor SHALL execute the full 6-step atomic liquidation protocol and terminate the process with exit code 1.
3. THE Shutdown_Manager SHALL NOT cancel, remove, or unregister the Kill_Switch_Monitor's asyncio.Task during teardown.
4. THE Shutdown_Manager SHALL NOT set, clear, or modify the shared `kill_switch_event` asyncio.Event during teardown.
5. IF the kill switch is already active when a graceful shutdown signal is received, THEN THE Shutdown_Manager SHALL log a WARNING indicating that the kill switch protocol is already handling process exit and SHALL NOT execute any teardown steps (no clean shutdown marking, no state snapshot, no connection teardown).
6. IF the kill switch activates during graceful shutdown, THEN the process SHALL exit with code 1 (not code 0), and the `KILLSWITCH_{MODE}` lockfile SHALL exist on disk before process termination.
7. THE Shutdown_Manager SHALL NOT call `mark_clean_shutdown()` on StatePersistence if the `kill_switch_event` is set at the time of the teardown's persistence step.

### Requirement 5: State Snapshot Persistence (SD-05)

**User Story:** As an operator, I want a complete snapshot of the system state persisted at shutdown, so I can audit what happened and the next startup can reconcile correctly.

#### Acceptance Criteria

1. THE Shutdown_Manager SHALL write a State_Snapshot containing: all strategy lifecycle states (from `StatePersistence.get_all_states()`), all open positions (from `VirtualLedger.get_all_positions()`), all working orders (from `StatePersistence.get_cancellable_order_ids()` and the `order_audit` table), current account equity and high-water mark (from `KillSwitchMonitor.high_water_mark` and `TickBasedEquityProvider`), capital allocation summaries (from `CapitalAllocator.get_all_summaries()`), a SHA-256 hash of the active `config.yaml` content, and shutdown metadata (mode as `"pause"` or `"full"`, trigger source as `"signal"`, `"programmatic"`, or `"dashboard"`, UTC ISO-8601 timestamp, and process uptime in seconds as a `float`).
2. THE Shutdown_Manager SHALL write the State_Snapshot to the `shutdown_snapshots` table in `audit.sqlite` as a single-row INSERT with columns: `id` (INTEGER PRIMARY KEY AUTOINCREMENT), `snapshot_json` (TEXT NOT NULL containing the JSON blob), `shutdown_mode` (TEXT NOT NULL), `trigger_source` (TEXT NOT NULL), and `created_at` (TEXT NOT NULL, UTC ISO-8601). The INSERT SHALL use an immediate synchronous commit (no buffering).
3. THE Shutdown_Manager SHALL write the State_Snapshot to `logs/incidents/` as a standalone JSON file with `event_type="shutdown_snapshot"`, following the existing `_write_incident()` naming convention (`{ISO-timestamp-with-colons-replaced-by-hyphens}_shutdown_snapshot.json`), per LG-08 (permanent forensic record, never auto-rotated).
4. THE Shutdown_Manager SHALL use `decimal.Decimal` for all equity, PnL, and drawdown values in the snapshot, converting to string representation for JSON serialization.
5. THE Shutdown_Manager SHALL attempt the `audit.sqlite` write and the `logs/incidents/` file write as independent operations — failure of one SHALL NOT prevent the other from being attempted.
6. IF the State_Snapshot write to `audit.sqlite` fails (catching `sqlite3.Error`, `OSError`, `TypeError`, or `ValueError`), THEN THE Shutdown_Manager SHALL log an ERROR with `[SYSTEM.CORE]` domain tag and continue the teardown sequence without re-raising.
7. IF the State_Snapshot write to `logs/incidents/` fails (catching `OSError`, `TypeError`, or `ValueError`), THEN THE Shutdown_Manager SHALL log a WARNING with `[SYSTEM.CORE]` domain tag and continue the teardown sequence without re-raising.

### Requirement 6: Timeout Budget and Forced Exit

**User Story:** As an operator, I want the shutdown to complete within a bounded time, so the process never hangs indefinitely during teardown.

#### Acceptance Criteria

1. THE Shutdown_Manager SHALL enforce per-phase timeouts using `asyncio.wait_for()` with the following default ceilings: Phase 1 (10s), Phase 2 (10s), Phase 3 (5s), Phase 4 (5s). Before starting each phase, THE Shutdown_Manager SHALL compute the effective timeout as `min(phase_ceiling, total_budget_seconds - elapsed_wall_clock)`, so that no phase can exceed the remaining overall budget.
2. IF any phase exceeds its effective timeout, THEN THE Shutdown_Manager SHALL log a WARNING with `[SYSTEM.CORE]` domain tag identifying the timed-out phase by name and the elapsed duration at timeout, and proceed immediately to the next phase.
3. IF the cumulative wall-clock time (measured via `time.monotonic()` from the start of Phase 1) exceeds `config.shutdown.total_budget_seconds` (default 30), THEN THE Shutdown_Manager SHALL skip all remaining phases, log a CRITICAL message with `[SYSTEM.CORE]` domain tag listing which phases completed and which were skipped, and return exit code 2 to `live.py` for `sys.exit(2)`.
4. THE Shutdown_Manager SHALL treat timeouts as ceilings, not sleeps — each phase progresses immediately on success without waiting for the remaining budget.
5. THE Shutdown_Manager SHALL measure total wall-clock time via `time.monotonic()` from the start of Phase 1 to determine budget exhaustion.

### Requirement 7: In-Flight Order Handling During Teardown

**User Story:** As an operator, I want clarity on what happens to my working orders during shutdown, depending on the configured behavior.

#### Acceptance Criteria

1. WHERE `config.shutdown.leave_orders_on_exchange` is `true` AND the mode is full shutdown, THE Shutdown_Manager SHALL leave all working orders (including GTC brackets) on the exchange and log each at INFO with `[ORDER.MGMT]` domain tag including order_id, symbol, status, and tif.
2. WHERE `config.shutdown.leave_orders_on_exchange` is `false` AND the mode is full shutdown, THE Shutdown_Manager SHALL query the `order_audit` table for all orders with status IN (`SUBMITTED`, `PARTIAL_FILL`) to establish the expected working order set, then call `Gateway.request_global_cancel()` to cancel all working orders before disconnecting.
3. WHEN `request_global_cancel()` is sent, THE Shutdown_Manager SHALL wait up to 5 seconds (within Phase 1's timeout budget) for `orderStatus` callbacks confirming cancellation for each order_id in the expected working order set, logging each confirmed cancellation at INFO with `[ORDER.MGMT]` domain tag including order_id, strategy_name, and symbol.
4. IF cancel confirmations for one or more order_ids from the expected working order set are not received within the 5-second wait, THEN THE Shutdown_Manager SHALL log a WARNING with `[ORDER.MGMT]` domain tag listing every unconfirmed order_id and proceed with the next teardown phase.
5. WHILE `shutdown_in_progress` is `True`, THE Shutdown_Manager SHALL prevent new order submissions by setting the `shutdown_in_progress` flag before setting the Shutdown_Event, and `ExecutionManager.submit_signal()` SHALL check this flag and return an `OrderResult` with `status="validation_error"` and `rejection_reason="shutdown_in_progress"` before evaluating risk gates.

### Requirement 8: In-Flight Fill Processing

**User Story:** As an operator, I want fills that arrive during teardown to be processed correctly, so my virtual ledger matches broker reality on next startup.

#### Acceptance Criteria

1. WHILE the Gateway dispatcher is still running during Phase 1, THE Shutdown_Manager SHALL allow the `ExecutionManager.on_order_status()` callback to process fill events normally, updating the VirtualLedger.
2. THE Shutdown_Manager SHALL NOT disconnect the Gateway until the dispatcher task has been cancelled and a drain period of up to 2 seconds (within Phase 1's timeout budget) has elapsed to allow any pending fill callbacks already in the janus async queue to be processed.
3. IF a fill arrives after the VirtualLedger has been snapshotted (during Phase 2) but before Gateway disconnect (end of Phase 3), THEN THE Shutdown_Manager SHALL log the fill at WARNING with `[ORDER.MGMT]` domain tag including order_id, strategy_name, symbol, filled_qty, and fill_price, noting it was received post-snapshot.
4. IF one or more post-snapshot fills have been processed AND at least 1 second remains in the Phase 2 timeout budget, THEN THE Shutdown_Manager SHALL re-persist the ledger state via `StatePersistence._heartbeat_batch_persist()`. IF fewer than 1 second remains, THEN THE Shutdown_Manager SHALL log a WARNING with `[ORDER.MGMT]` domain tag noting that post-snapshot fills were recorded in memory but not re-persisted, and proceed to Phase 3.

### Requirement 9: Dual-Process Isolation

**User Story:** As an operator running both live and paper processes simultaneously, I want each process's shutdown to be fully independent.

#### Acceptance Criteria

1. THE Shutdown_Manager SHALL read `config.ibkr.trading_mode` to determine which process is shutting down and SHALL include the trading mode value (`"live"` or `"paper"`) in all shutdown log messages and State_Snapshot metadata.
2. THE Shutdown_Manager SHALL write all shutdown artifacts (snapshot, incident journal) using paths derived from `config.storage` fields (`live_state_db`, `audit_db`, `log_dir`), ensuring live and paper processes write to separate state DBs and log directories based on the config loaded for that process.
3. THE Shutdown_Manager SHALL NOT read, write, or reference the other process's state DB, audit DB, or kill switch lockfile. Specifically, the Shutdown_Manager SHALL derive the kill switch lockfile path as `.kiro/KILLSWITCH_{MODE}` where `{MODE}` matches `config.ibkr.trading_mode` uppercased, and SHALL NOT access any lockfile with a different `{MODE}` suffix.
4. IF both processes receive `SIGTERM` simultaneously, THEN each process's Shutdown_Manager SHALL execute its teardown independently without inter-process coordination, using only its own config-derived paths and its own `client_id` for Gateway operations.

### Requirement 10: Resume from Pause

**User Story:** As an operator, I want to resume trading after a pause without restarting the process, so I can quickly re-enable strategies when I'm ready.

#### Acceptance Criteria

1. THE Shutdown_Manager SHALL provide a `resume()` async method that transitions strategies from `paused` back to `active` state, returning a boolean indicating success (`True`) or rejection (`False`).
2. WHEN `resume()` is called, THE Shutdown_Manager SHALL first verify all preconditions (criteria 4 and 5) before performing any state transitions. IF any precondition fails, THEN THE Shutdown_Manager SHALL return `False` without modifying any strategy state.
3. WHEN `resume()` is called and all preconditions pass, THE Shutdown_Manager SHALL create a new Shutdown_Event (`asyncio.Event`), replacing the previously set one, pass it to the Strategy_Dispatcher, and re-invoke `StrategyDispatcher.run(shutdown_event)`.
4. WHEN `resume()` is called and all preconditions pass, THE Shutdown_Manager SHALL transition each strategy whose current state is `paused` (as returned by `StatePersistence.get_all_states()`) back to `active` via `StatePersistence.transition_state()` with reason `"operator_resume"`. Strategies in states other than `paused` (e.g., `disabled`, `flattened`) SHALL NOT be transitioned.
5. THE Shutdown_Manager SHALL verify that the Gateway is connected (`Gateway.is_connected` returns `True`) before resuming. IF the Gateway is disconnected, THEN THE Shutdown_Manager SHALL log an ERROR with `[SYSTEM.CORE]` domain tag stating "Resume rejected: Gateway disconnected" and return `False`.
6. THE Shutdown_Manager SHALL verify that the kill switch is not active (`kill_switch_event.is_set()` returns `False`) before resuming. IF the kill switch is active, THEN THE Shutdown_Manager SHALL log an ERROR with `[SYSTEM.CORE]` domain tag stating "Resume rejected: kill switch active" and return `False`.

### Requirement 11: Signal Handler Wiring in live.py

**User Story:** As a developer, I want `live.py` to use the Shutdown_Manager's event-based pattern instead of the current `sys.exit(0)` handler, so shutdown is orderly.

#### Acceptance Criteria

1. THE `live.py` entry point SHALL create the Shutdown_Event as an `asyncio.Event` and pass it to both the Shutdown_Manager constructor and `StrategyDispatcher.run(shutdown_event)`.
2. THE `live.py` entry point SHALL register OS signal handlers for `SIGINT` and `SIGTERM` using `loop.add_signal_handler()` on Linux or `signal.signal()` on Windows (determined by `sys.platform == "win32"`), where each handler calls `shutdown_event.set()` via `loop.call_soon_threadsafe()` to safely cross the thread boundary from the signal handler context to the asyncio event loop.
3. THE `live.py` entry point SHALL await the Shutdown_Manager's `run_teardown()` coroutine after the Strategy_Dispatcher's `run()` returns, then call `sys.exit(exit_code)` where `exit_code` is 0 for a clean teardown and 2 if the total budget was exhausted.
4. THE `live.py` entry point SHALL NOT call `sys.exit()` directly in the signal handler. The signal handler SHALL only set the Shutdown_Event.
5. THE `live.py` entry point SHALL create the Shutdown_Manager before invoking `StrategyDispatcher.run()`, so the shutdown infrastructure is in place from process boot. The creation order SHALL be: Shutdown_Event → Shutdown_Manager(shutdown_event, ...) → StrategyDispatcher.run(shutdown_event).

### Requirement 12: Logging and Alerting

**User Story:** As an operator, I want clear log entries and appropriate alerts during shutdown, so I can audit what happened.

#### Acceptance Criteria

1. THE Shutdown_Manager SHALL log the start of each teardown phase at INFO with `[SYSTEM.CORE]` domain tag, including the phase name (e.g., `"Phase 1: Signal Halt + Order Handling"`) and timeout ceiling in seconds.
2. THE Shutdown_Manager SHALL log the completion of each teardown phase at INFO with `[SYSTEM.CORE]` domain tag, including the phase name and actual duration in seconds measured via `time.monotonic()`.
3. IF any teardown phase exceeds its timeout ceiling, THEN THE Shutdown_Manager SHALL log at WARNING with `[SYSTEM.CORE]` domain tag, including the phase name, the timeout ceiling that was exceeded, and a description of what remained incomplete (e.g., `"Phase 1 timed out after 10.0s: 2 cancel confirmations still pending"`).
4. THE Shutdown_Manager SHALL log the final exit at INFO with `[SYSTEM.CORE]` domain tag, including total shutdown duration in seconds and exit code (0 or 2).
5. IF a Telegram notifier is available (not `None`), THEN THE Shutdown_Manager SHALL send a CRITICAL-severity Telegram alert on full shutdown initiation, including trading mode (`config.ibkr.trading_mode`), trigger source (e.g., `"SIGTERM"`, `"programmatic"`, `"dashboard"`), and count of open positions.
6. IF a Telegram notifier is available (not `None`), THEN THE Shutdown_Manager SHALL send an INFO-severity Telegram alert on pause initiation, including trading mode and count of strategies being paused.
7. THE Shutdown_Manager SHALL write a `risk_events` table entry via `StatePersistence.write_risk_event()` for each shutdown event with `event_type = "graceful_shutdown"` or `"graceful_pause"`, `severity = "INFO"`, `strategy_name = "*"`, and `symbol = "*"`. The `_VALID_EVENT_TYPES` set in `StatePersistence` SHALL be extended to include `"graceful_shutdown"` and `"graceful_pause"` as allowed values.

### Requirement 13: Configuration Schema

**User Story:** As an operator, I want to control shutdown behavior through the config file.

#### Acceptance Criteria

1. THE Shutdown_Manager SHALL read `config.shutdown.mode` (value `"pause"` or `"full"`) as the default shutdown mode when triggered by OS signals.
2. THE Shutdown_Manager SHALL read `config.shutdown.leave_orders_on_exchange` (value `true` or `false`) to determine order handling during full shutdown.
3. THE `ShutdownConfig` Pydantic model SHALL be extended with per-phase timeout fields: `phase1_timeout_seconds` (type `int`, default 10, `gt=0`), `phase2_timeout_seconds` (type `int`, default 10, `gt=0`), `phase3_timeout_seconds` (type `int`, default 5, `gt=0`), `phase4_timeout_seconds` (type `int`, default 5, `gt=0`).
4. THE `ShutdownConfig` Pydantic model SHALL include a `total_budget_seconds` field (type `int`, default 30, `gt=0`) as the hard ceiling for the entire teardown. THE model SHALL include a Pydantic `model_validator` that verifies `phase1_timeout_seconds + phase2_timeout_seconds + phase3_timeout_seconds + phase4_timeout_seconds <= total_budget_seconds`, raising `ValidationError` at config load time if violated.

## Non-Functional Requirements

### NFR-1: Shutdown Duration

THE Shutdown_Manager SHALL complete a full teardown within 30 seconds under normal conditions (no hanging I/O, no unresponsive gateway). Each phase SHALL progress immediately on success without sleeping until its timeout.

### NFR-2: No Data Loss

THE Shutdown_Manager SHALL persist all VirtualLedger positions and trades to `live_state.sqlite` before disconnecting from TWS. The next boot reconciliation (Feature 4.6) SHALL find consistent state.

### NFR-3: Cross-Platform Compatibility

THE Shutdown_Manager SHALL use only `signal.signal()` for `SIGINT` and `SIGTERM`. No Windows-only (`CTRL_C_EVENT`) or Unix-only (`os.fork()`, `SIGUSR1`) constructs. The `asyncio.Event` pattern works on both the ProactorEventLoop (Windows) and SelectorEventLoop (Linux).

### NFR-4: Testability

THE Shutdown_Manager SHALL accept all dependencies via constructor injection (Gateway, StatePersistence, ExecutionManager, StrategyDispatcher, KillSwitchMonitor, CapitalAllocator, config). Tests SHALL inject mocks for all external boundaries without monkey-patching.

### NFR-5: Thread Safety

THE Shutdown_Manager SHALL set the Shutdown_Event from the signal handler via `loop.call_soon_threadsafe()` (signal handlers execute in the main thread, which is separate from the asyncio event loop thread on some platforms). All subsequent teardown logic runs on the asyncio event loop.

## Edge Cases & Failure Modes

### EC-1: Double Signal
Operator presses Ctrl+C twice in quick succession. The second signal is a no-op — the handler checks `shutdown_event.is_set()` and returns immediately.

### EC-2: Kill Switch During Teardown
Drawdown breach during Phase 2 (state persistence). The `KillSwitchMonitor._activate()` calls `sys.exit(1)`, which raises `SystemExit`. The Shutdown_Manager does NOT catch `SystemExit`. The kill switch's own incident journal captures the state.

### EC-3: Gateway Already Disconnected
TWS crashed before shutdown signal. `Gateway.is_connected` returns `False`. Phase 1 skips order cancellation. Phase 3 calls `Gateway.disconnect()` which is safe to call multiple times (already handles the DISCONNECTED state). Snapshot records that gateway was disconnected.

### EC-4: StatePersistence Connection Failure
`live_state.sqlite` is locked or corrupted during Phase 2. The snapshot write catches `sqlite3.Error`, logs ERROR, and proceeds. The `mark_clean_shutdown()` call also catches failures. The next boot will detect a dirty session via `session_dirty = 1`.

### EC-5: Empty Strategy Set
System started but no strategies were activated (e.g., all failed validation). Pause mode transitions zero strategies. Snapshot records empty positions and empty strategy states. Shutdown proceeds normally.

### EC-6: Partial Fill Arrives During Phase 1
A bracket order partially fills while entry orders are being cancelled. The fill is processed normally by `ExecutionManager.on_order_status()` via the still-running gateway dispatcher. The VirtualLedger is updated. The snapshot captures the post-fill state.

### EC-7: Shutdown Requested Before Boot Reconciliation Completes
The operator presses Ctrl+C during the reconciliation phase (before `operational`). The session phase is `"reconciling"` — the `_VALID_PHASE_TRANSITIONS` map allows `"reconciling"` → `"operational"` but NOT `"reconciling"` → `"shutting_down"`. The Shutdown_Manager detects this and transitions via the `"crashed"` special rule (any phase → `"crashed"` is always valid), then exits with code 0.

### EC-8: Mode B Strategy Sleeping Between Polls
A Mode B (historical-wake) strategy is `await asyncio.sleep()`-ing until the next bar boundary when the shutdown event fires. The dispatcher's task cancellation sends `CancelledError` to the sleeping coroutine, which exits cleanly.

### EC-9: Pause Mode Resume After Market Close
Operator pauses at 15:58 ET, resumes at 16:05 ET. Strategies transition back to `active` but no bars are emitted (outside RTH for Mode A, no new bars for Mode B). Daily strategies already woke and processed. No harm — strategies simply remain idle until the next trading session.

### EC-10: Telegram Notifier Unavailable
`context.notifier` is `None` (Feature 6.1 not yet built). Shutdown skips Telegram alerts silently. No error, no fallback — the notifier field's `None` check is sufficient.

### EC-11: Concurrent Pause + Kill Switch Activation
Operator requests pause at the exact moment a drawdown breach fires the kill switch. The kill switch's `asyncio.Event.set()` and `sys.exit(1)` execute regardless of the pause-mode teardown. The `SystemExit` propagates through the pause logic. Kill switch wins.

### EC-12: Order Cancellation Timeout with leave_orders_on_exchange=false
`request_global_cancel()` sent but IBKR does not confirm all cancellations within 5 seconds. Shutdown logs a WARNING with the list of unconfirmed order IDs and proceeds to Phase 2. The operator can check order status in TWS directly.

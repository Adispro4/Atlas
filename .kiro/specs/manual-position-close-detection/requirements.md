# Requirements Document

## Introduction

Feature 9.2 delivers two complementary capabilities for operator control over live positions:

1. **System-managed position commands** (PRIMARY): CLI and API endpoints that let the operator flatten or reduce specific strategy positions through the normal execution pipeline — with full audit trail, risk gate passage, and clean virtual ledger attribution.

2. **External close safety monitor** (SECONDARY): A periodic `reqPositions()` polling loop that detects when positions are closed outside the system (via TWS desktop, IBKR mobile, or broker-initiated margin liquidation). When an unexplained discrepancy is detected, all strategies holding the affected symbol are paused, the virtual ledger is corrected to match the broker, and a CRITICAL alert is fired. The operator must review and explicitly resume affected strategies.

The two mechanisms serve fundamentally different purposes. System-managed commands are the clean, expected path for manual position management. The safety monitor is an emergency-only net for anomalous external activity — it should rarely fire during normal operation.

In `dry_run` mode, the position monitor is completely disabled. The dry run process holds no real positions, so comparison against `reqPositions()` is meaningless.

---

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `execution_live.md` | PRIMARY | §10 Order State Synchronization (broker is absolute truth), §14 Alerting Integration (severity routing), §2 Strategy Isolation & Recovery, §3 Kill Switch (lockfile per mode), §5 Bracket Enforcement & Emergency Orders (bracket skip for flatten), §8 Boot Reconciliation (PermId mapping), §9 Risk Gate Decision Matrix, §11 Multi-Channel Rejection Auditing |
| `tech_constraints.md` | PRIMARY | §2 Async Execution & Thread Safety (janus inbound, direct outbound, asyncio.TaskGroup), §1 Numeric Precision (Decimal for position comparison), §7 Security & Platform Portability (cross-platform, pathlib), §9 Consolidated Prohibitions |
| `contracts.md` | PRIMARY | §10 Virtual Ledger schema, §13 Strategy Lifecycle States, §1 OOP Principles (composition, DI, encapsulation), §5 Pydantic Validation Boundaries, §12 Boot Reconciliation |
| `architecture.md` | PRIMARY | §3 Module Responsibilities (`src/execution/`, `src/gateway/`), §4 Cross-Contamination Prevention, §1 Multi-Process isolation |
| `data_pipeline.md` | SECONDARY | §8 Error Code Classification (position-related errors), §14 Disconnect Recovery (monitor paused during reconnection) |
| `product_requirements.md` | SECONDARY | SR-01/SR-03 (reconciliation), NT-01–NT-04 (alerting), EM-04 (independent strategy accounting), SL-01–SL-04 (lifecycle states) |

---

## Spec Phase Issues Cross-Reference

All entries #1–#30 in `spec_phase_issues.md` were evaluated. Relevant items:

| Issue # | Topic | Resolution for Feature 9.2 |
|---|---|---|
| #9 | Multi-Strategy Same-Symbol — Order Netting | DIRECTLY RELEVANT. The safety monitor compares `sum(virtual_qty[symbol] across all strategies)` against `physical_qty[symbol]` from `reqPositions()` — the same algebraic netting formula used by boot reconciliation (`src/execution/reconciliation.py:_compute_net_virtual_positions()`). When a discrepancy is detected via the safety monitor, the delta is distributed pro-rata across all strategies holding the affected symbol — each strategy's position is reduced by the same proportion (`delta / total_virtual`), capped so no strategy goes negative. |
| #7 | `on_fill()` Responsibility Boundary | RELEVANT. System-managed flatten/reduce commands submit real orders through the execution pipeline. Fill callbacks arrive normally via `on_order_status()` and update the virtual ledger. No synthetic `on_fill()` is generated. For the safety monitor path, the virtual ledger is adjusted directly (no `on_fill()` — the close happened outside the system). The strategy sees the updated position via the virtual ledger on its next signal cycle. |
| #15 | DI Application Context (LiveContext) | COMPLIED. The `PositionMonitor` class receives `LiveContext` via constructor injection. |
| #20 | Universe Strategy Support | TANGENTIALLY RELEVANT. Detection is strategy-type-agnostic — `reqPositions()` reports account-level positions regardless of whether they originate from `BaseStrategy` or `BaseUniverseStrategy`. The even-distribution attribution in the safety monitor applies to all strategy types holding the affected symbol. |
| #29 | Dual Dispatch Mode | TANGENTIALLY RELEVANT. The position monitor runs as an independent `asyncio.Task` regardless of whether strategies use tick-based (Mode A) or historical-wake (Mode B) dispatch. It does not interact with the dispatch pipeline. |
| All others | — | NOT APPLICABLE to Feature 9.2. |

---

## Audit & Backlog Cross-Reference

### audit_notes.md

- **Track C C-01 (2026-09-03)**: `src/live/` split into `src/gateway/` + `src/execution/`. Feature 9.2 places all new code in `src/execution/` (position monitor, command handler). CLI wiring in `live.py`. Gateway interaction via existing public methods only.
- **Track C C-09 (2026-09-03)**: Kill switch scoped exception for `call_soon_threadsafe`. Feature 9.2's monitor respects `kill_switch_event.is_set()` and halts polling when the kill switch is active.
- **Feature 4.5 bare except friction log entry (Open)**: Feature 9.2 follows the same pattern for secondary audit writes — best-effort logging with `except Exception` logging at WARNING, documented in the code with a reference to the friction log entry.
- **Feature 9.1 dry_run friction log entries (Open)**: The position monitor is completely disabled in dry_run mode. No `reqPositions()` calls when `trading_mode == "dry_run"`.

### review_backlog.md

- **Feature 4.5 T3 — `persist_fill()` SQL duplication**: Aware; Feature 9.2 does not add to this duplication. System-managed flatten/reduce orders use the existing `ExecutionManager.submit_signal()` and `on_order_status()` paths which already persist via `StatePersistence.persist_fill()`.
- **Feature 5.4 T2 — `get_cancellable_order_ids()` encapsulation fix**: Already resolved. Feature 9.2 uses the public `StatePersistence` interface, not private attributes.
- No other open T2 items are directly relevant to Feature 9.2.

---

## Glossary

- **Position_Monitor**: The `PositionMonitor` class in `src/execution/position_monitor.py` that periodically polls `reqPositions()` to detect external position changes.
- **System_Managed_Close**: A flatten or reduce command initiated by the operator through the system's CLI or API, processed through the normal execution pipeline with full risk gate evaluation and audit trail.
- **External_Close**: A position change detected by the Position_Monitor that was not initiated by the system — e.g., a trade placed via the TWS desktop application, IBKR mobile app, or a broker-initiated margin liquidation.
- **Position_Command_Handler**: The `PositionCommandHandler` class in `src/execution/position_commands.py` that processes flatten and reduce commands.
- **Execution_Manager**: The `ExecutionManager` class in `src/execution/execution.py` that orchestrates signal intake, risk gate evaluation, order construction, gateway submission, and fill processing.
- **Virtual_Ledger**: The `VirtualLedger` class in `src/execution/execution.py` that maintains in-memory per-strategy position tracking with FIFO cost basis.
- **Gateway**: The `IBKRGateway` class in `src/gateway/gateway.py` that manages the TWS connection, janus bridge, and event dispatch.
- **State_Persistence**: The `StatePersistence` class in `src/execution/state.py` that manages SQLite persistence for positions, trades, lifecycle state, and risk events.
- **Boot_Reconciler**: The `BootReconciler` class in `src/execution/reconciliation.py` that performs startup position and order reconciliation.
- **Attribution_Delta**: The quantity adjustment applied to each affected strategy's virtual position when an external close is detected. Computed proportionally: `adjustment = abs(strategy_position) × (abs(delta) / abs(total_virtual_position))`. Each strategy's position is reduced by the same proportion, preserving the relative contribution of each strategy to the net position.

---

## Requirements

### Requirement 1: Configuration Schema Extension

**User Story:** As an operator, I want to configure the position monitoring interval so that I can balance detection latency against IBKR API load.

#### Acceptance Criteria

1. THE SystemConfig model SHALL accept a `monitoring` section with a `position_poll_interval_sec` field (integer, default 30, `ge=5`, `le=300`).
2. IF `trading_mode` is `"dry_run"`, THEN THE Position_Monitor SHALL be completely disabled — no `reqPositions()` calls, no polling task started — regardless of the `position_monitor_enabled` value. The `dry_run` mode takes precedence over `position_monitor_enabled`.
3. IF `trading_mode` is `"live"` or `"paper"` AND `position_monitor_enabled` is `true`, THEN THE Position_Monitor SHALL call `gateway.request_positions()` at the configured `position_poll_interval_sec` interval.
4. THE `monitoring` section SHALL include a `position_monitor_enabled` field (boolean, default `true`) that prevents the polling task from starting when set to `false` in `live` or `paper` mode.
5. WHEN `position_monitor_enabled` is `false` in `live` or `paper` mode, THE system SHALL log an INFO message with `[SYSTEM.CORE]` domain indicating that position monitoring is disabled by configuration.

### Requirement 2: System-Managed Flatten Command

**User Story:** As an operator, I want to flatten a specific strategy's position in a specific symbol through the system so that the virtual ledger and audit trail are updated cleanly.

#### Acceptance Criteria

1. WHEN the operator issues a flatten command specifying a strategy name and symbol, THE Position_Command_Handler SHALL look up the strategy's current position in the Virtual_Ledger.
2. IF the strategy has no position in the specified symbol (quantity is zero), THEN THE Position_Command_Handler SHALL return a result indicating no action was needed, without submitting any order.
3. WHEN the strategy holds a non-zero position, THE Position_Command_Handler SHALL construct a closing order (SELL for LONG, BUY for SHORT) with quantity equal to `abs(current_position.quantity)` and submit it through `ExecutionManager.submit_signal()`.
4. THE flatten order SHALL pass through all 10 risk gates with the following modifications: Gate 3 (No-fly zone) SHALL permit the flatten order because exit orders are always allowed through no-fly zones per existing policy; Gate 4 (Signal freshness) SHALL be SKIPPED because operator-initiated commands have no associated bar close timestamp; Gate 9 (Bracket attached) SHALL be SKIPPED for flatten orders using `BracketPolicy.EXEMPT` because flatten orders are exits, not entries.
5. THE flatten order SHALL use the write-ahead audit pattern: `PENDING_SUBMIT` written to `order_audit` before gateway transmission.
6. WHEN the flatten order is filled, THE Virtual_Ledger SHALL be updated via the normal `on_order_status()` callback path. THE strategy SHALL continue operating normally on subsequent signal cycles — no pause, no re-entry suppression.
7. WHEN the Position_Command_Handler submits a flatten closing order, THE system SHALL record a `risk_event` with `event_type="graceful_pause"` (reusing existing event type) and `reason="operator_flatten_command"` before gateway transmission of the closing order. IF the `risk_event` recording fails, THE Position_Command_Handler SHALL log WARNING with the failure reason and proceed with the flatten order — the write-ahead `order_audit` entry (AC-5) is the primary audit record and the flatten is operator-initiated.
8. IF the flatten order submission fails due to risk gate rejection, gateway error, or audit write failure, THEN THE Position_Command_Handler SHALL return a result containing the specific failure reason and the failing gate number (for risk gate rejections), without modifying the virtual ledger.
9. IF the specified strategy name is not registered in the system, THEN THE Position_Command_Handler SHALL return a result indicating the strategy was not found, without submitting any order or recording a risk event.
10. IF the specified symbol does not match the pattern `[A-Z0-9._-]{1,20}`, THEN THE Position_Command_Handler SHALL reject the command with a validation error, without querying the virtual ledger.
11. IF a flatten command is received for a strategy and symbol that already has a flatten order in flight (status `SUBMITTED` or `PARTIAL_FILL` in order_audit), THEN THE Position_Command_Handler SHALL return a result indicating a flatten is already in progress, without submitting a duplicate order.

### Requirement 3: System-Managed Reduce Command

**User Story:** As an operator, I want to reduce a specific strategy's position by a specified quantity so that I can partially close positions without full flattening.

#### Acceptance Criteria

1. WHEN the operator issues a reduce command specifying a strategy name, symbol, and quantity, THE Position_Command_Handler SHALL validate that the requested quantity is a finite number strictly greater than zero, expressed in absolute share or contract units, and does not exceed `abs(current_position.quantity)`.
2. IF the requested quantity exceeds `abs(current_position.quantity)`, THEN THE Position_Command_Handler SHALL reject the command with an error message indicating the requested quantity and the current absolute position size, without submitting any order.
3. IF the strategy holds no position in the specified symbol (side is FLAT or no virtual-ledger record exists), THEN THE Position_Command_Handler SHALL reject the command with an error message indicating the strategy name and symbol, without submitting any order.
4. WHEN validation passes, THE Position_Command_Handler SHALL construct a signal with `target_position_size` set to `abs(current_position.quantity) - requested_quantity`, signal value of `0` when the resulting position size is zero or the current direction (`1` for LONG, `-1` for SHORT) when a residual position remains, and confidence of `1.0`, and submit it through `ExecutionManager.submit_signal()`.
5. THE reduce order SHALL use `BracketPolicy.EXEMPT` (same as flatten — partial closes are exits).
6. THE reduce order SHALL pass through all other risk gates identically to flatten. Fill processing, audit trail, and virtual ledger updates follow the same path as flatten.
7. IF the specified strategy does not exist or is not in `active` or `paused` lifecycle state, THEN THE Position_Command_Handler SHALL reject the command with an error message indicating the strategy name and its current lifecycle state or non-existence, without submitting any order.

### Requirement 4: CLI Entry Points

**User Story:** As an operator, I want CLI commands to flatten and reduce positions so that I can manage positions without the dashboard.

#### Acceptance Criteria

1. THE `live.py` entry point SHALL accept a `flatten` subcommand: `live.py flatten --strategy <name> --symbol <symbol> [--config <path>]`, where `--config` defaults to `config/config.yaml` when omitted.
2. THE `live.py` entry point SHALL accept a `reduce` subcommand: `live.py reduce --strategy <name> --symbol <symbol> --quantity <qty> [--config <path>]`, where `<qty>` is a positive numeric value (integer or decimal, greater than zero) representing absolute shares or contracts, and `--config` defaults to `config/config.yaml` when omitted.
3. WHEN the `flatten` or `reduce` subcommand is invoked, THE CLI handler SHALL route the resulting order through the execution pipeline with all applicable risk gates before submission to the broker.
4. THE CLI handler SHALL print the command result (success with order ID, or failure reason) to stdout and exit with code 0 on success, code 1 on failure.
5. IF the specified strategy name does not exist in the virtual ledger, OR the specified symbol has no open position (side is neither LONG nor SHORT) for that strategy, THEN THE CLI handler SHALL print an error message indicating the specific cause and exit with code 1.
6. IF the `reduce` `--quantity` value is zero, negative, non-numeric, or exceeds the current position quantity for the specified strategy and symbol, THEN THE CLI handler SHALL reject the command with an error message indicating the validation failure and exit with code 1.
7. THE `--symbol` parameter SHALL be validated against the pattern `[A-Z0-9._-]{1,20}` (uppercase alphanumeric plus dot, dash, and underscore, 1-20 characters). IF the symbol does not match this pattern, THEN THE CLI handler SHALL print an error message indicating the invalid symbol format and exit with code 1.
8. IF the kill switch lockfile (`.kiro/KILLSWITCH_{MODE}`) is present or the execution pipeline is unreachable, THEN THE CLI handler SHALL print an error message indicating the specific condition and exit with code 1.
9. IF the `reduce` `--quantity` exactly equals the current position quantity for the specified strategy and symbol, THEN THE CLI handler SHALL accept the command as a valid reduce order that results in a flat position.

### Requirement 5: API Endpoints

**User Story:** As an operator, I want REST API endpoints to flatten and reduce positions so that the dashboard and external tools can trigger position management.

#### Acceptance Criteria

1. THE Dashboard module SHALL expose `POST /api/strategy/{name}/flatten/{symbol}` that delegates to the Position_Command_Handler to close the strategy's entire position for the specified symbol.
2. THE Dashboard module SHALL expose `POST /api/strategy/{name}/reduce/{symbol}` accepting a JSON body `{"quantity": <float>}` where quantity is a positive finite number greater than zero, that delegates to the Position_Command_Handler to decrease the strategy's position for the specified symbol by the requested quantity.
3. WHEN either endpoint processes a request that passes input validation and the Position_Command_Handler returns a result, THE Dashboard module SHALL return an HTTP 200 JSON response with `{"status": "submitted" | "rejected", "order_id": <int|null>, "reason": <str|null>}` where `status` is `"submitted"` with a populated `order_id` when the execution layer accepts the order, or `"rejected"` with a null `order_id` and a populated `reason` when a business rule prevents order submission. IF an unexpected system error occurs during processing, THEN the endpoint SHALL return HTTP 500 with `{"status": "error", "order_id": null, "reason": <str>}`. These three outcome conditions (submitted, rejected, error) are mutually exclusive — only one holds per request.
4. IF the strategy name in the URL does not match the `[a-z][a-z0-9_]*` pattern (1-64 characters) or the symbol path parameter is empty, THEN the endpoint SHALL return HTTP 400 with an error response indicating the validation failure. IF the reduce endpoint receives a request body with a missing `quantity` field, a non-numeric `quantity`, or a `quantity` that is not a positive finite number, THEN the endpoint SHALL return HTTP 422 with an error response indicating the invalid quantity.
5. THE symbol path parameter in both endpoints SHALL be validated against the pattern `[A-Z0-9._-]{1,20}` (uppercase alphanumeric plus dot, dash, and underscore, 1-20 characters). IF the symbol does not match this pattern, THEN the endpoint SHALL return HTTP 400 with an error response indicating the invalid symbol format.
6. THE Dashboard module SHALL bind both endpoints to `127.0.0.1` only (per `tech_constraints.md` §7).
7. IF the strategy name is syntactically valid but does not match any registered strategy in the virtual ledger, THEN the endpoint SHALL return HTTP 404 with an error response indicating the strategy was not found.
8. IF the target strategy is not in `active` or `paused` lifecycle state (per `contracts.md` §13), THEN the endpoint SHALL return HTTP 200 with status `"rejected"` and a reason indicating the strategy's current state does not permit exit orders.
9. IF a flatten is requested and the strategy holds no position for the specified symbol, OR if a reduce is requested and the specified quantity exceeds the strategy's current position size for that symbol in absolute terms, THEN the endpoint SHALL return HTTP 200 with status `"rejected"` and a reason indicating the position constraint that prevented the order.

Context: The dashboard (Feature 6.2) has not been built yet. These requirements define the API contract that Feature 6.2 must host. The route handlers will be implemented as part of this feature's task list so they are ready for integration when the dashboard is wired.

### Requirement 6: Position Monitor — Periodic Polling

**User Story:** As an operator, I want the system to periodically check broker-reported positions during live operation so that external position changes are detected promptly.

#### Acceptance Criteria

1. WHILE `trading_mode` is `"live"` or `"paper"` and `position_monitor_enabled` is `true`, THE Position_Monitor SHALL call `gateway.request_positions()` at the configured `position_poll_interval_sec` interval.
2. THE Position_Monitor SHALL register as a gateway consumer for `position` and `position_end` event types, collect all position events until `position_end` is received within `min(position_poll_interval_sec / 2, 15)` seconds, then compare against the virtual ledger. IF `position_end` is not received within this timeout, THEN THE Position_Monitor SHALL discard the incomplete position data, log at WARNING with `[ORDER.MGMT]` domain tag, increment a consecutive timeout counter, and retry at the next poll interval. IF the consecutive timeout counter reaches 3, THEN THE Position_Monitor SHALL log at CRITICAL with `[SYSTEM.CORE]` domain indicating persistent positionEnd timeout and send a notification (if configured) at HIGH severity.
3. THE Position_Monitor SHALL compute net virtual positions per symbol using the same `sum(virtual_qty[symbol] for all strategies)` formula as `BootReconciler._compute_net_virtual_positions()`.
4. THE Position_Monitor SHALL compare net virtual quantities against broker-reported physical quantities for the union of all symbols present in either the virtual ledger or the broker position report, treating a symbol absent from either source as zero quantity, using exact `Decimal` equality (per `tech_constraints.md` §1).
5. WHILE the kill switch is active (`kill_switch_event.is_set()`), THE Position_Monitor SHALL skip polling and remain idle.
6. WHILE the gateway is not connected (`gateway.is_connected == False`), THE Position_Monitor SHALL skip the current poll cycle, log at DEBUG, and retry at the next interval.
7. IF `gateway.request_positions()` raises an unexpected exception (not a timeout or disconnection, but an internal error), THEN THE Position_Monitor SHALL log WARNING with `[ORDER.MGMT]` domain including the exception type and message, skip the current poll cycle, and retry at the next interval. IF three consecutive `request_positions()` calls raise exceptions, THEN THE Position_Monitor SHALL escalate to CRITICAL, write an incident journal entry, send a notification (if configured), and halt the polling loop.
8. THE Position_Monitor SHALL run as an independent `asyncio.Task` started after boot reconciliation completes and the session phase is `"operational"`.
9. IF the Position_Monitor fails to register as a gateway consumer for `position` and `position_end` event types, THEN THE Position_Monitor SHALL log a CRITICAL message with `[SYSTEM.CORE]` domain indicating registration failure, write an incident journal entry, and SHALL NOT start the polling loop. The failure SHALL be treated as a non-recoverable startup error for the monitor component.

### Requirement 7: Position Monitor — Discrepancy Classification

**User Story:** As an operator, I want the system to distinguish between timing lags and genuine external closes so that I am not alerted for normal system activity.

#### Acceptance Criteria

1. WHEN one or more position discrepancies are detected (virtual != physical for any symbol), THE Position_Monitor SHALL issue a single `gateway.request_executions()` call with a response timeout of 10 seconds to fetch all execution reports from the broker since the last successful position check. The returned fills SHALL be grouped by symbol client-side for per-symbol classification. This single-call approach ensures the 5-second NFR-1 budget is met regardless of the number of discrepant symbols.
2. THE Position_Monitor SHALL collect all returned execution reports for the discrepant symbol, compute the net fill quantity from those reports, and match each fill's `PermId` against the `order_audit` table to classify whether the fill was submitted by this system.
3. IF all returned fills for the discrepant symbol have matching `PermId` entries in `order_audit` AND the net fill quantity exactly equals the observed discrepancy (physical position minus virtual position), THEN THE Position_Monitor SHALL classify the discrepancy as a timing lag, log at INFO with the symbol, quantity delta, and matched PermIds, and take no escalation action.
4. IF any fills for the discrepant symbol have `PermId` values NOT found in `order_audit`, THEN THE Position_Monitor SHALL classify the discrepancy as an external close and escalate per Requirement 8.
5. IF `reqPositions()` reports a position for a symbol that has no virtual ledger entry across any strategy (broker-extra), THE Position_Monitor SHALL log a WARNING with the symbol and quantity and take no further action (informational alert only — no auto-attribution).
6. THE `reqExecutions()` filter SHALL use the timestamp of the last successful position check as the start time. IF no prior successful check exists (first run after process startup), THEN THE Position_Monitor SHALL use the process start time as the filter start time.
7. IF `gateway.request_executions()` times out or returns an error, THEN THE Position_Monitor SHALL retry once after 5 seconds, and if the retry also fails, classify the discrepancy as indeterminate, log at WARNING with the failure reason, and escalate per Requirement 8.
8. IF zero fills are returned for the discrepant symbol, OR IF all returned fills have matching `PermId` entries but their net quantity does not equal the full observed discrepancy, THEN THE Position_Monitor SHALL classify the discrepancy as unexplained and escalate per Requirement 8.
9. IF the same symbol is classified as a timing lag for 3 or more consecutive position checks (`consecutive_timing_lag_count >= 3`), THEN THE Position_Monitor SHALL reclassify the discrepancy as a stale timing lag on every subsequent check (not just on the 3rd), log at WARNING, and escalate per Requirement 8.

### Requirement 8: Position Monitor — External Close Response

**User Story:** As an operator, I want the system to pause affected strategies and alert me when an external close is detected so that I can review the situation before strategies re-enter.

#### Acceptance Criteria

1. WHEN an external close is confirmed (unexplained discrepancy per Requirement 7), THE Position_Monitor SHALL update the Virtual_Ledger to match the broker-reported position (broker is absolute source of truth per `execution_live.md` §10) within the same event-processing cycle, before any new signal or order is processed for the affected symbol.
2. THE delta SHALL be distributed proportionally (pro-rata) across all strategies that hold a position in the affected symbol. The adjustment ratio is `abs(delta) / abs(total_virtual_position)` where `total_virtual_position` is the algebraic sum of all strategies' virtual positions for the symbol. Each strategy's virtual position quantity is reduced by `abs(strategy_position) × ratio`. IF `abs(delta)` exceeds `abs(total_virtual_position)` (net direction flip — extremely rare), THEN the ratio SHALL be capped at `1.0`, zeroing out all affected strategies' positions. No strategy's position quantity SHALL go below zero from this adjustment.
3. WHEN the virtual ledger is adjusted, THE Position_Monitor SHALL persist the updated positions via `StatePersistence.persist_position()` for each affected strategy.
4. IF `StatePersistence.persist_position()` fails for any affected strategy during the external close adjustment, THEN THE Position_Monitor SHALL: (a) log CRITICAL with `[ORDER.MGMT]` domain including the persistence error and the affected strategy name, (b) roll back the in-memory Virtual_Ledger adjustment for ALL affected strategies to their pre-adjustment state, (c) write an incident journal entry (best-effort) documenting the persistence failure, (d) halt the polling loop permanently, and (e) send a CRITICAL notification (if configured) indicating that position monitoring has stopped due to a persistence failure and manual intervention is required. The system SHALL rely on boot reconciliation on next restart to resolve the stale DB state.
5. WHEN an external close is confirmed, THE Position_Monitor SHALL transition all affected strategies that are currently in the `active` state to `paused` via `StatePersistence.transition_state(strategy_name, "paused", reason="external_close_detected")`. IF an affected strategy is already in `paused`, `isolated`, `flattened`, or `disabled` state, THEN THE Position_Monitor SHALL skip the state transition for that strategy (to avoid `StateTransitionError`), adjust its virtual position per criterion 2, and include it in the CRITICAL log and notification.
6. WHEN an external close is confirmed, THE Position_Monitor SHALL log a CRITICAL message with domain tag `[ORDER.MGMT]` including: the affected symbol, the quantity delta, the list of affected strategy names, and the per-strategy position breakdown (virtual quantity before and after adjustment, and the physical broker-reported quantity).
7. WHEN an external close is confirmed, THE Position_Monitor SHALL write a `risk_event` for each affected strategy with `event_type="risk_gate_rejection"` (reusing existing type from `_VALID_EVENT_TYPES`), `reason="external_close_detected"`, and `severity="CRITICAL"`.
8. WHEN an external close is confirmed, THE Position_Monitor SHALL write an incident journal entry via `StatePersistence.write_incident()` with `event_type="external_close_detected"` and a details dict including: the affected symbol, quantity delta, broker-reported position, sum of virtual positions before and after adjustment, per-strategy position breakdown (strategy name, quantity before, quantity after), and the UTC timestamp of detection.
9. THE paused strategies SHALL remain paused until the operator explicitly resumes them via the existing lifecycle transition mechanism (`transition_state(name, "active", reason="operator_resume")`).
10. WHEN an external close is confirmed, IF a notifier is configured, THEN THE Position_Monitor SHALL send a notification at CRITICAL severity with a summary including: the affected symbol, the quantity delta, the list of affected strategies, and the instruction that the operator must resume affected strategies manually.
11. WHILE an external-close adjustment is in progress for a given symbol, THE Position_Monitor SHALL prevent new order submissions for that symbol across all strategies until the virtual ledger update, persistence, and state transitions (criteria 1–5) have completed.

### Requirement 9: Dry Run Mode Exclusion

**User Story:** As an operator, I want the position monitor to be completely disabled in dry_run mode since there are no real positions to compare.

#### Acceptance Criteria

1. WHEN `trading_mode` is `"dry_run"`, THE Position_Monitor SHALL NOT be instantiated or started — no `reqPositions()` calls issued, no polling task created, and no gateway consumer registration performed, regardless of the `position_monitor_enabled` configuration value. THE boot sequence SHALL log an INFO message with `[SYSTEM.CORE]` domain indicating that Position_Monitor is disabled due to dry_run mode.
2. WHEN `trading_mode` is `"dry_run"`, THE CLI flatten/reduce commands SHALL operate against the standard Virtual_Ledger (which contains simulated positions accumulated from prior dry run signal cycles) using the same `submit_signal()` path through the Execution_Manager, with fills simulated locally without gateway transmission, consistent with Feature 9.1 dry run fill simulation behavior.
3. WHEN `trading_mode` is `"dry_run"`, THE API flatten/reduce endpoints SHALL route flatten and reduce requests through the same `submit_signal()` path and Execution_Manager dry run fill simulation as the CLI (AC-2), producing identical Virtual_Ledger updates and audit trail entries.

### Requirement 10: Audit Trail

**User Story:** As an operator, I want a complete audit trail of all position management activity so that I can review what happened during any session.

#### Acceptance Criteria

1. WHEN a system-managed flatten or reduce order is submitted, THE Execution_Manager SHALL record it in the `order_audit` table with `strategy_name` set to the target strategy's name, `status` set to `PENDING_SUBMIT` before the `placeOrder()` call (write-ahead guarantee per `execution_live.md` §6), and every subsequent status transition written to the same row — following the identical lifecycle as signal-generated orders.
2. WHEN an external close is confirmed (per Requirement 7 classification), THE Position_Monitor SHALL record one `risk_events` row per affected strategy with `severity` set to `"CRITICAL"` and `reason` containing the affected symbol, the signed quantity delta (virtual minus physical), and the classification label `"external_close_detected"`.
3. WHEN an external close is confirmed, THE Position_Monitor SHALL generate an incident journal file in `logs/incidents/` via `StatePersistence.write_incident()` with `event_type` set to `"external_close_detected"` and `details` containing at minimum: the affected symbol, the signed quantity delta, the list of affected strategy names, and the per-strategy position breakdown before and after ledger adjustment.
4. WHEN a Position_Monitor poll cycle completes, THE Position_Monitor SHALL emit one log entry per discrepancy classification detected: DEBUG level if no discrepancy is found for any symbol, INFO level per symbol classified as a timing lag, WARNING level per symbol with a broker-extra position, and CRITICAL level per symbol with a confirmed external close. Multiple log entries at different severity levels within the same poll cycle are expected when different symbols have different classifications.
5. WHEN a system-managed flatten or reduce command is received, THE Position_Command_Handler SHALL record a `risk_event` entry before executing the command, with `reason` containing the command source (`"cli"` or `"api"`), the target strategy name, the target symbol, and the requested action (`"flatten"` or `"reduce"`).

### Requirement 11: Integration with Existing Components

**User Story:** As a developer, I want the position monitor and command handler to integrate cleanly with existing components so that no existing behavior is broken.

#### Acceptance Criteria

1. THE Position_Monitor SHALL consume the gateway's existing `position()` and `positionEnd()` callback events via its own dedicated fan-out queue, separate from other registered consumers (boot reconciler, strategy dispatcher), so that event delivery to existing consumers is not intercepted or disrupted.
2. THE Position_Monitor SHALL reuse the position comparison logic pattern from `BootReconciler._reconcile_positions()` — specifically the `_build_contract_identity()` four-tuple `(symbol, secType, exchange, currency)` construction and `_compute_net_virtual_positions()` algebraic netting with `decimal.Decimal` arithmetic.
3. THE Position_Command_Handler SHALL submit orders through `ExecutionManager.submit_signal()`, not through direct gateway calls, so that risk gates (all 10 sequential gates), audit logging, and fill processing follow the established path.
4. WHEN the Position_Monitor detects a position discrepancy for a strategy, IF the strategy is in `active` state, THEN THE Position_Monitor SHALL transition it to `paused` via `StatePersistence.transition_state()`. IF the strategy is in any other lifecycle state (`paused`, `isolated`, `disabled`, or `flattened`), THEN THE Position_Monitor SHALL log the discrepancy at WARNING level with the strategy name, symbol, and detected-vs-expected quantity, but SHALL NOT attempt a lifecycle transition.
5. WHILE the session phase is not `"operational"`, THE Position_Monitor SHALL NOT process position events or trigger `reqPositions()` calls. It SHALL begin processing only after the session phase reaches `"operational"` and SHALL cease processing when the session phase transitions away from `"operational"` (to `"shutting_down"` or `"crashed"`).
6. THE Position_Monitor SHALL be injectable and mockable for testing — all external dependencies (gateway, ledger, state persistence, execution manager, notifier) via constructor injection.
7. THE Position_Monitor SHALL validate each broker position event using the same field-presence and type checks as `BootReconciler._validate_position_event()` before including it in the comparison set. Invalid events SHALL be logged at WARNING with `[ORDER.MGMT]` domain and excluded from the comparison. IF all position events in a poll cycle fail validation, THEN THE Position_Monitor SHALL log at WARNING, skip the comparison, and retry at the next interval.

---

## Non-Functional Requirements

### NFR-1: Polling Overhead

THE position monitor's `reqPositions()` call and subsequent comparison SHALL complete within 5 seconds per poll cycle, including the `reqExecutions()` cross-reference when a discrepancy is detected. The monitor SHALL NOT block the event loop during its comparison phase.

### NFR-2: No New Dependencies

Feature 9.2 SHALL NOT introduce any new Python dependencies. All changes are within the existing `src/core/`, `src/execution/`, `src/gateway/`, and `src/dashboard/` packages.

### NFR-3: Cross-Platform Compatibility

All file paths SHALL use `pathlib.Path`. No OS-specific constructs. The CLI commands SHALL work identically on Windows and Linux.

### NFR-4: Test Coverage

All new code in `src/execution/position_monitor.py` and `src/execution/position_commands.py` SHALL achieve 100% line coverage per `tech_constraints.md` §5 (Live Order Path).

### NFR-5: No Backtest Imports

No module created by Feature 9.2 SHALL import from `src/backtest/` (per `architecture.md` §4).

---

## Edge Cases & Failure Modes

### EC-1: Multiple Strategies Same Symbol
Multiple strategies hold the same symbol with opposing positions (Strategy A long 100, Strategy B short 50, net physical +50). An external close removes 30 shares. The monitor detects physical = +20, virtual = +50, delta = -30. Attribution: -15 to A (100 → 85), -15 to B (-50 → -65? No — B is short so the adjustment reduces B's short exposure). Implementation must handle signed arithmetic correctly per the direction of each strategy's position.

### EC-2: External Close During Pending System Order
A system order is in `SUBMITTED` status when the operator also closes the position in TWS. The `reqExecutions()` cross-reference identifies the system order's fills, but the external close creates additional fills with unknown PermIds. The monitor must separate system fills from external fills and only escalate for the external portion.

### EC-3: Gateway Disconnected During Poll
The gateway is in `RECONNECTING` state when the poll timer fires. The monitor skips the cycle (Req 6 AC-6), logs at DEBUG, and retries at the next interval. No alert, no state change.

### EC-4: Kill Switch Active During Poll
The kill switch is set between the `reqPositions()` call and the discrepancy analysis. The monitor detects the flag in the processing loop and abandons the current cycle without modifying state.

### EC-5: Position Monitor Starts with Stale Ledger Data
The monitor starts before the heartbeat has persisted the latest fills. The first poll may detect a discrepancy that resolves itself on the next cycle as fills propagate. Mitigation: the `reqExecutions()` cross-reference identifies pending system fills. If ALL discrepancy-explaining fills have matching PermIds in `order_audit`, the discrepancy is classified as a timing lag and no action is taken.

### EC-6: Flatten Command While Strategy is Already Flat
The operator issues a flatten command for a strategy that has no position. The command handler returns "no action needed" with no order submitted.

### EC-7: Reduce Command Exceeds Position
The operator requests to reduce 150 shares but the strategy only holds 100. The command handler rejects the request with a descriptive error.

### EC-8: Concurrent Flatten and External Close
The operator issues a flatten command at the same time as an external close in TWS. The system order is submitted; the external close is also executed. The physical position may overshoot to the opposite side. The next poll cycle detects the overshoot as a new discrepancy. This is handled by the normal discrepancy → attribution → pause flow.

### EC-9: reqPositions() Timeout
`reqPositions()` is called but `position_end` is never received within a configurable timeout (default 30s). The monitor logs a WARNING, skips the cycle, and retries at the next interval. No state changes.

### EC-10: Dry Run Flatten/Reduce
In dry_run mode, the flatten/reduce commands work against the simulated virtual ledger. Orders pass through risk gates and receive simulated fills per Feature 9.1 behavior. No `reqPositions()` comparison occurs.

### EC-11: Broker-Extra Position (External Open)
`reqPositions()` reports a position for a symbol that no strategy tracks. The monitor logs a WARNING with the symbol and quantity. No auto-attribution — the operator is informed but no strategy state changes.

### EC-12: Partial Fill on Flatten Order
The flatten order receives a partial fill (e.g., 50 of 100 shares filled, remaining 50 still pending). The virtual ledger is updated for the filled portion via `on_order_status()`. The remaining quantity follows normal order lifecycle (DAY expiry, time_bound expiry, etc.). No special handling — normal execution pipeline behavior.

### EC-13: Monitor Poll During Graceful Shutdown
The shutdown manager sets the shutdown event. The position monitor checks for shutdown before each poll and stops polling gracefully, allowing the shutdown sequence to proceed.

---

## Acceptance Criteria (Binary Pass/Fail)

| ID | Criterion | Requirement |
|----|-----------|-------------|
| AC-01 | System-managed flatten command reduces strategy position to zero via normal execution pipeline with audit trail | Req 2 |
| AC-02 | System-managed reduce command partially closes a position by the specified quantity | Req 3 |
| AC-03 | CLI `live.py flatten` and `live.py reduce` commands produce correct results and exit codes | Req 4 |
| AC-04 | API endpoints return correct JSON responses for success, rejection, and error cases with proper HTTP status codes (400, 404, 422, 500) | Req 5 |
| AC-05 | Position monitor polls at configured interval and detects virtual vs physical mismatch across the union of all symbols | Req 6 |
| AC-06 | Timing lags (system orders pending with matching PermIds and exact quantity match) are correctly classified and ignored | Req 7 |
| AC-07 | External closes trigger strategy pause + virtual ledger correction + CRITICAL alert + incident journal | Req 8 |
| AC-08 | Position monitor is completely disabled in dry_run mode with INFO log message | Req 9 |
| AC-09 | All position management activity is recorded in order_audit, risk_events, and incident journal | Req 10 |
| AC-10 | Flatten/reduce orders skip Gates 4 (signal freshness) and 9 (bracket) and pass through Gate 3 (no-fly) as exits | Req 2, 3 |
| AC-11 | Multi-strategy same-symbol discrepancy distributes delta pro-rata (proportional to each strategy's position size) without negative positions | Req 8, EC-1 |
| AC-12 | Broker-extra positions (external opens) generate WARNING but no strategy state changes | Req 7 AC-5 |
| AC-13 | Monitor skips poll when gateway is disconnected or kill switch is active | Req 6 AC-5, AC-6 |
| AC-14 | Strategies continue operating normally after system-managed flatten (no pause, no re-entry block) | Req 2 AC-6 |
| AC-15 | External close pauses strategies until operator explicitly resumes | Req 8 AC-9 |
| AC-16 | Duplicate flatten command rejected when a flatten order is already in flight for the same strategy and symbol | Req 2 AC-11 |
| AC-17 | Timing lag persistent for 3 consecutive checks reclassified as stale and escalated | Req 7 AC-9 |
| AC-18 | New order submissions blocked for affected symbol during external-close adjustment | Req 8 AC-11 |
| AC-19 | Position monitor handles positionEnd timeout by discarding incomplete data and retrying next interval | Req 6 AC-2 |
| AC-20 | reqExecutions timeout triggers retry then escalation on second failure | Req 7 AC-7 |
| AC-21 | Symbol path parameter validated against `[A-Z0-9._-]{1,20}` at both CLI and API layers | Req 2, 4, 5 |
| AC-22 | Broker position events validated before comparison (invalid events excluded) | Req 11 |
| AC-23 | positionEnd timeout is always less than half the poll interval (max 15s) with consecutive timeout escalation | Req 6 |
| AC-24 | Single batched reqExecutions call per poll cycle (not per-discrepancy) ensures NFR-1 budget | Req 7 |
| AC-25 | persist_position() failure during external close triggers ledger rollback and polling halt | Req 8 |
| AC-26 | gateway.request_positions() exception triggers skip and retry; 3 consecutive → halt | Req 6 |
| AC-27 | risk_event write failure before flatten is non-blocking (flatten proceeds with WARNING) | Req 2 |

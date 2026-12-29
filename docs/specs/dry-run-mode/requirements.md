# Requirements Document

## Introduction

Feature 9.1 introduces a third `trading_mode` value (`"dry_run"`) alongside the existing `"live"` and `"paper"` modes. Dry run executes the full signal generation pipeline against real market data — strategies compute signals, orders are constructed and validated through the 10-gate risk matrix — but orders are never transmitted to IBKR. Orders are constructed and validated through the full risk gate pipeline — including order ID allocation, bracket construction, and write-ahead audit — but the transmission step is replaced by an immediate simulated fill. No real orders are raised at the broker at any point during dry run operation. Fills are simulated immediately with configurable slippage, and the virtual ledger is updated so that delta-based execution, PnL tracking, and strategy lifecycle all function as if trading were real. The kill switch and circuit breakers operate in monitoring-only mode: threshold breaches are logged as "would have triggered" events but never activate the kill switch, create lockfiles, or halt the process from drawdown. The operator can freely start, stop, and iterate on strategies without safety mechanisms interfering.

Dry run runs as an independent third process with its own config file, state database, audit database, and kill switch lockfile — following the exact same isolation pattern as the existing live/paper dual-process model defined in `architecture.md` §1.

---

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `tech_constraints.md` | PRIMARY | §1 Decimal money path (simulated PnL), §2 async execution / janus bridge, §7 `trading_mode` Literal type extension, §9 consolidated prohibitions |
| `execution_live.md` | PRIMARY | §3 kill switch / circuit breakers (monitoring-only in dry run), §4 signal freshness / no-fly zones, §5 bracket enforcement (constructed but not transmitted), §6 write-ahead order audit, §7 order lifecycle TIF, §9 risk gate matrix (all 10 gates run), §11 rejection auditing |
| `contracts.md` | PRIMARY | §2 BaseStrategy interface (mode-agnostic), §4 signal contract / SignalOutput, §5 Pydantic validation, §10 virtual ledger (updated with simulated fills), §11 computation budget, §13 strategy lifecycle |
| `product_requirements.md` | PRIMARY | §2 config.yaml `ibkr.trading_mode` schema, §3 logging domain tags, §4 requirement IDs (GW-04, KS-01–KS-05) |
| `architecture.md` | PRIMARY | §1 dual-process → tri-process model, §3 module responsibilities (`src/gateway/`, `src/execution/`), §4 cross-contamination prevention |
| `data_pipeline.md` | SECONDARY | §7 live cache / tick-to-bar construction, §10 bar completeness, §13 staleness guard |

---

## Spec Phase Issues Cross-Reference

All entries #1–#30 in `spec_phase_issues.md` were evaluated. Relevant items:

| Issue # | Topic | Resolution for Feature 9.1 |
|---|---|---|
| #12 | Drawdown config key — dual-layer model | Dry run tracks both daily breaker (session-start equity) and HWM drawdown, but in monitoring-only mode per D3. Threshold breaches are logged as "would have triggered" events. Neither mechanism activates the kill switch, creates lockfiles, or calls `sys.exit()`. |
| #15 | DI / LiveContext pattern | Dry run uses the same `LiveContext` dependency container. The `LiveContext` is parameterized by config (state DB path, audit DB path, client ID) — all config-driven, no code changes to the context itself. |
| #29 | Dual dispatch mode | Dry run supports both tick-based (Mode A) and historical-wake (Mode B) per D4. The dispatch mode is configured via `execution.dispatch_mode` in the dry run config file. The dry run gate operates downstream of dispatch — the dispatcher is mode-agnostic. |
| #30 | Theoretical performance monitor | Forward-compatibility: dry run's simulated fills produce `rebalance_id`-tagged audit records. The `rebalance_cycles` table schema already includes a `status` column; dry run entries use `source: "dry_run_simulated"` tagging for distinction when Feature 8.4 is built. |

All other entries (#1–#11, #13–#14, #16–#28) are either already resolved by prior features or not applicable to Feature 9.1.

---

## Audit & Backlog Cross-Reference

### audit_notes.md

- **Track C C-05 (2026-09-03)**: `trading_mode` is currently `Literal["live", "paper"]` in `src/core/config.py` (line ~67). This feature extends it to `Literal["live", "paper", "dry_run"]`. The Pydantic `IBKRConfig` model validates the literal at startup — a single-line change.
- **Track C C-01 (2026-09-03)**: `src/live/` was split into `src/gateway/` + `src/execution/`. Feature 9.1 uses these package names throughout.

### review_backlog.md

No open T2 items are directly relevant to Feature 9.1. The closest items (Feature 5.4 T3 items about `DrawdownMonitor` protocol classes) are informational — dry run's monitoring-only behavior does not alter these protocols.

---

## Glossary

- **Dry_Run_Mode**: A `trading_mode` configuration value (`"dry_run"`) where the full signal-to-order pipeline executes with real market data but orders are never transmitted to IBKR. Fills are simulated locally.
- **Simulated_Fill**: An internally generated fill event that applies configurable slippage to the order's limit price (or last trade price for market orders), updates the virtual ledger, and fires the strategy's `on_fill()` callback. Tagged with `source: "dry_run_simulated"` in audit records.
- **Monitoring_Only_Mode**: The operational state of the kill switch and daily circuit breaker during dry run. Drawdown levels are tracked and logged, but threshold breaches produce log messages ("would have triggered") instead of activating the kill switch or halting trading.
- **Execution_Manager**: The `ExecutionManager` class in `src/execution/execution.py` that orchestrates signal intake, risk gate evaluation, order construction, gateway submission, and fill processing (EM-01 through EM-07).
- **Risk_Gate**: The `RiskGate` class in `src/execution/risk.py` implementing the 10-gate sequential validation pipeline for order submission.
- **Virtual_Ledger**: The `VirtualLedger` class in `src/execution/execution.py` that maintains in-memory per-strategy position tracking with FIFO cost basis.
- **Kill_Switch_Monitor**: The `KillSwitchMonitor` class in `src/execution/risk.py` that orchestrates drawdown evaluation and trigger monitoring.
- **Strategy_Dispatcher**: The `StrategyDispatcher` class in `src/execution/dispatcher.py` that manages active strategies and dispatches bars for signal generation.

---

## Requirements

### Requirement 1: Configuration Schema Extension

**User Story:** As an operator, I want to configure the system with `trading_mode: "dry_run"` so that I can run the full signal pipeline against real market data without submitting orders to IBKR.

#### Acceptance Criteria

1. THE IBKRConfig model SHALL accept `"dry_run"` as a valid `trading_mode` value alongside `"live"` and `"paper"`.
2. WHEN `trading_mode` is `"dry_run"`, THE SystemConfig SHALL validate successfully with all other config sections unchanged.
3. THE IBKRConfig model SHALL accept a `client_id_dry_run` field (integer, default 3, `ge=0`) for the dry run process's TWS client ID.
4. IF any two of `client_id_dry_run`, `client_id_live`, and `client_id_paper` are equal, THEN THE IBKRConfig validator SHALL reject the configuration with an error message identifying which client IDs conflict and the process-isolation requirement.
5. THE IBKRConfig model SHALL expose a computed `active_client_id` property (returning `int`) that yields `client_id_dry_run` when `trading_mode` is `"dry_run"`, `client_id_paper` when `"paper"`, and `client_id_live` when `"live"`.

### Requirement 2: Tri-Process Isolation

**User Story:** As an operator, I want dry run to be a fully isolated third process so that it cannot interfere with live or paper trading.

#### Acceptance Criteria

1. THE dry run process SHALL use its own config file (`config/config_dry_run.yaml`), state database (`data/dry_run_state.sqlite`), audit database (`data/dry_run_audit.sqlite`), and log directory, all parameterized via `storage.*` config keys and resolving to paths distinct from those used by live and paper configs.
2. THE dry run process SHALL use a dedicated TWS client ID sourced from `ibkr.client_id_dry_run` to prevent IBKR connection conflicts with live or paper processes.
3. THE dry run process SHALL use its own kill switch lockfile (`.kiro/KILLSWITCH_DRY_RUN`), derived from `trading_mode.upper()`.
4. Mutable resources — state databases, audit databases, log output directories, and kill switch lockfiles — SHALL unconditionally be configured with distinct paths per trading mode, regardless of whether multiple processes are actually running simultaneously. This is a configuration invariant, not a runtime check. Read-only resources (historical Parquet data, strategy source files, indicator library) MAY be shared across processes.
5. WHEN the dry run process writes to `live_state.sqlite` or `audit.sqlite`, THE write SHALL target the paths configured in the dry run config — never the live or paper paths.
6. IF `client_id_dry_run` equals `client_id_live` or `client_id_paper` within the same config file, THEN config validation SHALL reject the configuration at startup before opening any IBKR socket.

### Requirement 3: Order Transmission Gate

**User Story:** As an operator, I want orders to pass through the full risk gate pipeline but never reach the broker so that I can validate signal logic and risk gate behavior without financial risk.

#### Acceptance Criteria

1. WHILE `trading_mode` is `"dry_run"`, THE Execution_Manager SHALL evaluate every order through all 10 risk gates identically to live and paper modes, with one exception: Gate 10 (rate limiter) SHALL run in advisory mode — evaluating whether the order would have been queued and logging a WARNING if so, but SHALL NOT consume rate limiter tokens or block the order, since no actual messages are transmitted to IBKR.
2. WHILE `trading_mode` is `"dry_run"`, THE Execution_Manager SHALL construct bracket orders (parent + SL + TP) identically to live mode, including order ID allocation and TIF policy.
3. WHILE `trading_mode` is `"dry_run"`, THE Execution_Manager SHALL write the order to the audit database with status `PENDING_SUBMIT` (write-ahead) identically to live mode.
4. WHILE `trading_mode` is `"dry_run"`, THE Execution_Manager SHALL NOT call `gateway.place_order()` for any order.
5. WHEN an order passes all risk gates in dry run mode, THE Execution_Manager SHALL generate a simulated fill event for the full requested quantity at the order's limit price (for limit orders) or at the last available market price (for market orders), assign a locally-generated synthetic PermId, and update the parent order's audit row to `DRY_RUN_FILLED`.
6. WHEN the risk gate rejects an order in dry run mode, THE Execution_Manager SHALL log the rejection identically to live mode (gate number, reason, strategy, symbol) and update the audit row to `REJECTED`.
7. THE audit database SHALL record the complete order lifecycle for every signal processed in dry run mode. `PENDING_SUBMIT` is a valid intermediate state within the lifecycle. Terminal states are `DRY_RUN_FILLED` or `REJECTED` for parent orders, and `DRY_RUN_CANCELLED` for bracket children (SL and TP). All dry run records SHALL be distinguishable from live and paper records by their terminal status values.
8. WHEN a simulated fill event is generated in dry run mode, THE Execution_Manager SHALL update the virtual ledger (strategy_positions) and deliver the fill event to the strategy's `on_fill()` callback with the same event structure as a broker-confirmed fill, enabling correct delta-based position tracking for subsequent signals within the same session.

### Requirement 4: Simulated Fill Generation

**User Story:** As an operator, I want simulated fills to mimic realistic execution so that virtual ledger positions and PnL tracking are meaningful.

#### Acceptance Criteria

1. WHEN a simulated fill is generated for a limit order, THE Execution_Manager SHALL compute the fill price as `limit_price + slippage` for BUY orders and `limit_price - slippage` for SELL orders, where slippage is `limit_price * (backtest.default_slippage_bps / 10000)`.
2. WHEN a simulated fill is generated for a market order, THE Execution_Manager SHALL compute the fill price as `last_price + slippage` for BUY orders and `last_price - slippage` for SELL orders, where `last_price` is the value supplied by the dispatcher to `submit_signal()` and slippage uses the same formula substituting `last_price` for `limit_price`.
3. WHEN a simulated fill is generated, THE simulated fill SHALL update the Virtual_Ledger via `on_fill()` using the post-risk-gate order quantity as `fill_qty`, with `remaining` equal to 0. This constraint applies only when fill generation occurs (i.e., the order passed all risk gates). All simulated fills are immediate and complete with no partial fills in dry-run mode.
4. THE simulated fill SHALL fire the strategy's `on_fill()` callback with a fill event dict containing: `source` set to `"dry_run_simulated"`, the simulated fill price, and the standard fill event fields (`order_id`, `perm_id`, `strategy_name`, `symbol`, `action`, `filled`, `remaining` set to 0, `avg_fill_price` equal to the simulated fill price, `last_fill_price` equal to the simulated fill price, `status` set to `"Filled"`, `timestamp` as the UTC time of simulation, and `sec_type` matching the contract's security type).
5. THE simulated fill SHALL use a synthetic `perm_id` generated by the system, monotonically decrementing from -1 (i.e. -1, -2, -3, …) via a dry-run-specific counter, so that synthetic identifiers are always negative and can never collide with real IBKR `perm_id` values which are positive integers.
6. ALL simulated PnL computations SHALL use `decimal.Decimal` per `tech_constraints.md` §1 (money path), including the fill price and slippage computation passed to `VirtualLedger.on_fill()`.
7. THE order audit row SHALL first be created with status `PENDING_SUBMIT` (preserving the write-ahead guarantee), then updated to `DRY_RUN_FILLED` with the simulated fill price as both `avg_fill_price` and `last_fill_price`, `filled_qty` equal to the order quantity, `remaining_qty` equal to 0, and `last_updated_at` set to the simulation UTC timestamp.
8. WHEN bracket child orders (SL/TP) are constructed in dry-run mode, THE Execution_Manager SHALL create their `order_audit` rows with status `PENDING_SUBMIT` and then update them to `DRY_RUN_CANCELLED` in the same database transaction that updates the parent order to `DRY_RUN_FILLED`, since no real order exists on the exchange to monitor.
9. WHEN a simulated fill is generated for a stop order, THE Execution_Manager SHALL compute the fill price using the same formula as market orders: `last_price + slippage` for BUY and `last_price - slippage` for SELL. The stop price represents the activation threshold, not the execution price — in live mode the broker determines the actual fill price after the stop triggers, so the dry run simulation uses the current market price as the closest approximation.

### Requirement 5: Kill Switch Monitoring-Only Mode

**User Story:** As an operator, I want drawdown monitoring to log threshold breaches without halting the process so that I can iterate on strategies freely during dry run.

#### Acceptance Criteria

1. WHILE `trading_mode` is `"dry_run"`, THE Kill_Switch_Monitor SHALL track the high-water mark equity, persist HWM updates, and compute drawdown percentages using the same `decimal.Decimal` arithmetic and evaluation interval as live and paper modes.
2. WHILE `trading_mode` is `"dry_run"`, THE Daily_Circuit_Breaker SHALL capture session-start equity, compute intraday loss, and perform RTH-open session resets using the same `decimal.Decimal` arithmetic as live and paper modes.
3. WHEN the global drawdown percentage first reaches or exceeds `kill_switch_max_drawdown_pct` in dry run mode, THE Kill_Switch_Monitor SHALL log a WARNING message: `"DRY RUN: Kill switch WOULD have triggered — HWM={hwm}, equity={equity}, drawdown={dd}%, threshold={threshold}%"` and SHALL NOT set the `kill_switch_event`, SHALL NOT call `liquidate_all()`, SHALL NOT request emergency global cancel, SHALL NOT create any lockfile, SHALL NOT write an incident journal file, SHALL NOT send a Telegram alert, and SHALL NOT call `sys.exit()`.
4. WHEN the intraday loss first reaches or exceeds `daily_loss_limit_usd` in dry run mode, THE Daily_Circuit_Breaker SHALL log a WARNING message: `"DRY RUN: Daily circuit breaker WOULD have triggered — session_start={start}, equity={equity}, loss={loss}, limit={limit}"` and SHALL NOT set the `_daily_halt_active` flag, SHALL NOT cancel any orders, SHALL NOT write an incident journal entry, and SHALL NOT send a Telegram alert.
5. WHEN the gap scenario threshold would be breached on the first RTH evaluation in dry run mode, THE Kill_Switch_Monitor SHALL log a WARNING message: `"DRY RUN: Gap scenario WOULD have triggered — HWM={hwm}, equity={equity}, drawdown={dd}%, threshold={threshold}%, action={gap_scenario_action}"` and SHALL NOT activate the kill switch.
6. WHEN the operator manually creates the `.kiro/KILLSWITCH_DRY_RUN` lockfile, THE Lockfile_Trigger SHALL detect it normally and THE Kill_Switch_Monitor SHALL activate the kill switch and terminate the dry run process. Manual lockfile activation is NOT suppressed.
7. THE dry run process SHALL write a `risk_event` to the state database for every monitoring-only "would have triggered" event, with `strategy_name` set to `"*"`, `symbol` set to `"*"`, `event_type` set to `"dry_run_would_trigger"`, and a `reason` field containing: the `trigger_source` (restricted to one of `"global_drawdown"`, `"daily_loss"`, or `"gap_scenario"`), AND all numeric fields populated with actual values: current equity, reference equity (HWM or session-start), the computed breach value, and the configured threshold. Both constraints are enforced: the trigger source must be one of the three named values, and every numeric field must contain a real value.
8. WHILE `trading_mode` is `"dry_run"`, THE Kill_Switch_Monitor SHALL emit each would-trigger WARNING at most once per threshold-crossing transition. For global drawdown, the WARNING SHALL be suppressed on subsequent evaluation ticks while the drawdown remains at or above the threshold, and SHALL be re-emitted only if equity recovers below the threshold and then re-breaches. For daily loss, the WARNING SHALL be emitted at most once per trading session.
9. WHEN the manual lockfile (`.kiro/KILLSWITCH_DRY_RUN`) triggers kill switch activation in dry run mode, THE Kill_Switch_Monitor activate sequence SHALL skip `request_emergency_global_cancel()` and `liquidate_all()` — no real positions exist to cancel or liquidate. The activate sequence SHALL persist final state to the audit database, log a CRITICAL message, and terminate the dry run process via `sys.exit(1)`. The `sys.exit(1)` terminates only the dry run process — it SHALL NOT affect any concurrent live or paper process (guaranteed by D1 tri-process isolation via separate OS processes).

### Requirement 6: Dashboard Integration

**User Story:** As an operator, I want the dashboard to clearly indicate dry run mode and show all panels with real data so that I can evaluate strategy behavior visually.

#### Acceptance Criteria

1. WHILE `trading_mode` is `"dry_run"`, THE Dashboard SHALL display a persistent, full-width banner at the top of every page with the text `"⚠️ DRY RUN MODE — No Real Orders"` in a distinct color (orange background, dark text).
2. WHILE `trading_mode` is `"dry_run"`, THE Dashboard positions panel SHALL display all positions from the virtual ledger (populated by simulated fills), with unrealized PnL computed using live streaming market prices from the active TWS market data feed.
3. WHILE `trading_mode` is `"dry_run"`, THE Dashboard blotter SHALL render each order's status from the audit database (including the dry-run-specific statuses `DRY_RUN_FILLED` and `DRY_RUN_CANCELLED`) and SHALL visually distinguish these dry run statuses from the standard live/paper statuses (`SUBMITTED`, `FILLED`, `REJECTED`, `CANCELLED`).
4. WHILE `trading_mode` is `"dry_run"`, THE Dashboard PnL panel SHALL display realized PnL (computed from simulated fills) and unrealized PnL (computed from live streaming market prices) at both per-strategy and aggregate levels.
5. WHILE `trading_mode` is `"dry_run"`, THE Dashboard risk panel SHALL display: (a) current daily drawdown percentage referenced from session-start equity, (b) current global drawdown percentage referenced from high-water mark, (c) the high-water mark value, and (d) cumulative counts of monitoring-only risk events grouped by category, sourced from `risk_events` rows with `event_type: "dry_run_would_trigger"`.
6. THE `trading_mode` value SHALL be exposed via the `GET /health` endpoint (DB-10) so that any client can determine the current mode programmatically.

Context: The dashboard (Feature 6.2) has not been built yet. These requirements define the dry run contract that Feature 6.2 must fulfill when it is built.

### Requirement 7: TWS Connection

**User Story:** As an operator, I want dry run to maintain a real TWS connection so that signal generation uses actual market data and the full gateway pipeline is validated.

#### Acceptance Criteria

1. WHILE `trading_mode` is `"dry_run"`, THE Gateway SHALL establish and maintain a persistent asyncio connection to TWS using `client_id_dry_run` (GW-01).
2. WHILE `trading_mode` is `"dry_run"`, THE Gateway SHALL process all inbound events via the janus bridge identically to live/paper mode (GW-02).
3. WHILE `trading_mode` is `"dry_run"`, THE Gateway SHALL subscribe to `reqMktData` for tick-based strategies (Mode A) or use `reqHistoricalData` for historical-wake strategies (Mode B), using real market data in both cases.
4. WHILE `trading_mode` is `"dry_run"`, THE Gateway reconnection logic (GW-05), heartbeat monitor (GW-11), outbound rate limiter (GW-07), and TWS daily restart survival (GW-09) SHALL operate identically to live/paper mode.
5. WHILE `trading_mode` is `"dry_run"`, THE Gateway SHALL block all order-mutating methods — `place_order()`, `cancel_order()`, `request_global_cancel()`, and any emergency variants — before transmission to TWS. Rejection without transmission is mandatory and independent of logging success — if the WARNING log in AC-6 fails to write, transmission SHALL still be blocked. All other Gateway methods (market data subscriptions, read-only queries, and connection management) SHALL remain permitted.
6. IF any code path invokes a blocked order-mutating Gateway method while `trading_mode` is `"dry_run"`, THEN THE Gateway SHALL reject the call without transmitting to TWS and log a `[ORDER.MGMT] WARNING` entry identifying the blocked method name, the calling strategy name, and the associated contract symbol. Logging failure SHALL NOT allow the order to proceed — the rejection guarantee takes precedence over logging.

### Requirement 8: Signal Pipeline Fidelity

**User Story:** As an operator, I want the signal generation pipeline to run identically to live/paper so that dry run accurately validates strategy behavior.

#### Acceptance Criteria

1. WHILE `trading_mode` is `"dry_run"`, THE Strategy_Dispatcher SHALL activate strategies, enforce the same timeframe-proportional computation budgets (RM-06) with the same escalation sequence as live/paper mode, and apply the same isolation triggers and protocol state transitions as live/paper mode.
2. WHILE `trading_mode` is `"dry_run"`, THE Strategy_Dispatcher SHALL enforce the same per-timeframe signal freshness windows (`execution_live.md` §4) and no-fly zone boundaries as live/paper mode, permanently discarding expired or blocked signals without queuing, and preserving the same exemptions.
3. WHILE `trading_mode` is `"dry_run"`, THE Strategy_Dispatcher SHALL dispatch strategies using the configured `execution.dispatch_mode` (tick-based Mode A or historical-wake Mode B) applying the same dispatch logic and bar-delivery sequence as live/paper mode.
4. WHILE `trading_mode` is `"dry_run"`, THE `generate_signals()` invocation, Pydantic `SignalOutput` validation, and delta computation SHALL use the same code path as live/paper mode.
5. THE strategy code SHALL NOT be aware of the trading mode. No `if trading_mode == "dry_run"` logic in `BaseStrategy` or any strategy implementation.
6. WHILE `trading_mode` is `"dry_run"`, THE Strategy_Dispatcher SHALL log all signal pipeline events — including computation budget violations, signal freshness rejections, no-fly zone blocks, and strategy isolation triggers — using the same domain tags, severity levels, and audit persistence as live/paper mode.

### Requirement 9: Boot Sequence

**User Story:** As an operator, I want dry run startup to follow the same boot sequence as live/paper so that I can validate the boot reconciliation and initialization flow.

#### Acceptance Criteria

1. WHEN `trading_mode` is `"dry_run"`, THE boot sequence SHALL execute the identical reconciliation step sequence as live/paper mode — kill switch lockfile check, previous-session crash detection, phase transition booting → reconciling, order reconciliation, downtime fill recovery, position reconciliation, policy enforcement, and phase transition reconciling → operational — using the dry run state database and the dry run kill switch lockfile (`.kiro/KILLSWITCH_DRY_RUN`).
2. WHEN `trading_mode` is `"dry_run"`, THE boot reconciliation SHALL compare the dry run virtual ledger positions against the broker's account-level positions returned by `reqPositions()`. Since `reqPositions()` reports all positions for the account regardless of client ID, positions held by concurrent live or paper processes are visible to the dry run reconciliation.
3. IF the dry run state database contains positions from a previous dry run session, THEN THE reconciliation SHALL treat them according to the configured `reconciliation_policy` (`halt_and_alert` or `auto_adopt`).
4. IF the `.kiro/KILLSWITCH_DRY_RUN` lockfile exists when the dry run process starts, THEN THE boot sequence SHALL log a CRITICAL message identifying the lockfile path and terminate via `sys.exit(1)` without proceeding to the reconciliation steps.

### Requirement 10: Audit Trail Completeness

**User Story:** As an operator, I want a complete audit trail of all dry run activity so that I can analyze strategy behavior, fill quality, and risk gate decisions post-session.

#### Acceptance Criteria

1. THE dry run audit database SHALL contain the same `order_audit` table schema as live/paper mode (`execution_live.md` §11), with an additional `DRY_RUN_FILLED` status value and `DRY_RUN_CANCELLED` for bracket children.
2. THE dry run state database SHALL contain the same `strategy_positions`, `strategy_trades`, `strategy_state`, `risk_events`, `session_state`, and `rebalance_cycles` tables as live/paper mode, with identical schemas.
3. EVERY simulated fill SHALL be recorded in `strategy_trades` with all standard fields: strategy_name, symbol, trade_time (ISO 8601 UTC), side (`"BUY"` or `"SELL"`), quantity, fill_price, perm_id (from the dry-run synthetic counter per Requirement 4 AC-5), commission (`0.0`), and realized_pnl_delta (computed from simulated fill price using FIFO cost basis).
4. EVERY risk gate rejection SHALL be recorded in `risk_events` with the same schema and severity as live/paper mode.
5. EVERY "would have triggered" kill switch or circuit breaker event SHALL be recorded in `risk_events` with `event_type: "dry_run_would_trigger"` and severity matching the live-mode classification for the equivalent event.
6. THE `order_audit` column `rebalance_id` SHALL be populated for dry run orders using a UUID4 hex identifier per signal cycle, maintaining forward-compatibility with Feature 8.4 (Theoretical Performance Monitor).

### Requirement 11: Logging

**User Story:** As an operator, I want dry run log messages to clearly indicate the mode so that I can distinguish dry run logs from live/paper logs.

#### Acceptance Criteria

1. WHEN a simulated fill is generated, THE Execution_Manager SHALL log at INFO with domain `[ORDER.MGMT]`: `"DRY RUN fill: strategy={name} symbol={sym} action={action} qty={qty} fill_price={price} (slippage={bps}bps)"`.
2. WHEN an order passes all 10 risk gates in dry run mode and reaches the gateway submission boundary, THE Execution_Manager SHALL log at INFO with domain `[ORDER.MGMT]`: `"DRY RUN: order_id={id} simulated (not transmitted) — strategy={name} symbol={sym}"`.
3. WHEN a kill switch, circuit breaker, or gap scenario threshold would have been breached, THE log message SHALL include the prefix `"DRY RUN:"` per Requirement 5 AC-3, AC-4, and AC-5.
4. THE dry run process SHALL use the same `configure_logging()` setup as live/paper, writing to the log directory specified in the dry run config.
5. WHILE `trading_mode` is `"dry_run"`, events that are identical to live/paper mode (risk gate rejections, strategy activations, strategy isolations, reconnections, computation budget violations) SHALL use their standard log messages and levels without a `"DRY RUN"` prefix, so that only dry-run-specific events (simulated fills, non-transmission, monitoring-only threshold breaches) carry the prefix.

---

## Non-Functional Requirements

### NFR-1: Performance Parity

THE dry run signal-to-simulated-fill latency SHALL be less than or equal to the signal-to-submission latency in live/paper mode. Simulated fill generation adds at most 1ms overhead per order versus the gateway submission path.

### NFR-2: No New Dependencies

THE dry run feature SHALL NOT introduce any new Python dependencies. All changes are within the existing `src/core/`, `src/execution/`, and `src/gateway/` packages.

### NFR-3: Code Modification Scope

THE dry run feature SHALL modify existing modules (config schema, execution manager, risk module, state persistence) rather than creating new standalone modules. The intervention point is a conditional branch at the order transmission boundary in `ExecutionManager.submit_signal()` — everything upstream runs identically to live/paper.

### NFR-4: Cross-Platform

THE dry run feature SHALL work on both Windows and Linux, using the same platform-conditional kill switch lockfile mechanism as live/paper (`pathlib.Path` for all paths, `sys.platform` guards where needed).

### NFR-5: Backward Compatibility

THE dry run config schema extension SHALL NOT break existing `config.yaml` files. The `client_id_dry_run` field has a default value (3). The `trading_mode` Literal extension from `["live", "paper"]` to `["live", "paper", "dry_run"]` is additive — existing configs with `"live"` or `"paper"` continue to validate.

### NFR-6: Test Coverage

THE dry run feature SHALL achieve 100% line coverage for all modified code paths in `src/execution/execution.py` and `src/execution/risk.py` (critical path per `tech_constraints.md` §5). The dry run branch in `submit_signal()` and the monitoring-only branch in `KillSwitchMonitor._evaluate_drawdown()` SHALL each be covered by dedicated unit tests.

---

## Edge Cases & Failure Modes

### EC-1: Dry Run with Existing Positions from Prior Session

**Scenario**: Operator restarts dry run. The state database contains positions from the previous session. Broker reports zero positions (no real orders were placed).

**Expected behavior**: Boot reconciliation detects a discrepancy (virtual positions exist, broker says zero). Behavior follows the configured `reconciliation_policy`: `auto_adopt` drops the virtual positions to match broker (recommended for dry run), `halt_and_alert` halts and requires operator intervention.

### EC-2: Gateway Disconnection During Dry Run

**Scenario**: TWS connection drops while dry run strategies are active.

**Expected behavior**: Gateway reconnection logic (GW-05) activates with exponential backoff, identical to live/paper. Signal generation pauses. On reconnection, gap-fill proceeds. No orders were on the exchange, so no order reconciliation is needed — only position reconciliation against the (empty) broker state.

### EC-3: Dry Run Alongside Live Process on Same Symbols

**Scenario**: Live process is trading AAPL. Dry run process also runs strategies on AAPL with a different client_id.

**Expected behavior**: Both processes subscribe to market data independently (separate client IDs). Dry run's virtual ledger and state database are completely isolated. Boot reconciliation on the dry run process sees the live process's AAPL positions via `reqPositions()` (IBKR reports account-level positions regardless of client ID). The dry run reconciliation should use `auto_adopt` to avoid false discrepancy alerts from the live process's positions.

### EC-4: Simulated Fill Price Produces Non-Positive Value

**Scenario**: Extremely high slippage configuration on a low-priced stock produces `fill_price <= 0`.

**Expected behavior**: The simulated fill generator SHALL reject the order with reason `simulated_fill_price_invalid` and log an ERROR: `"DRY RUN: simulated fill price invalid — base_price={price}, slippage_bps={bps}, computed={computed}"`. The order audit row SHALL be updated to `REJECTED` with `rejection_reason: "simulated_fill_price_invalid"`. The system SHALL NOT clamp to a minimum tick or fabricate an artificial fill price — a non-positive computed fill price always indicates a configuration error (slippage > 100% of price).

### EC-5: Strategy Generates Signal Outside RTH

**Scenario**: Historical-wake mode fetches data outside RTH and a strategy generates a signal.

**Expected behavior**: Gate 2 (RTH check) rejects the order if `allow_outside_rth` is false. This is identical to live/paper behavior — no dry-run-specific handling needed.

### EC-6: Dry Run Config Points to Live or Paper State Paths

**Scenario**: Operator uses a live config file with `trading_mode` changed to `"dry_run"` but forgets to update `storage.live_state_db` and `storage.audit_db` to dry-run-specific paths.

**Expected behavior**: At startup, the config validator SHALL compare the resolved `storage.live_state_db` and `storage.audit_db` paths from the dry run config against the default paths that a `"live"` or `"paper"` config would use. IF any dry run storage path matches a live or paper default path, THEN validation SHALL raise a `ConfigurationError` and terminate at startup before opening any database or IBKR connection. This is a hard fail-fast guard — accidental path contamination (writing simulated fills into a live state DB) is a data integrity violation that cannot be recovered from silently.

### EC-7: Kill Switch Lockfile Created Manually During Dry Run

**Scenario**: Operator creates `.kiro/KILLSWITCH_DRY_RUN` while the dry run process is running.

**Expected behavior**: The `LockfileTrigger` detects the lockfile within ~1 second. The kill switch activates — even in dry run mode, manual lockfile activation is respected. The process terminates with `sys.exit(1)`. This is per D3: only auto-triggering from drawdown is suppressed; manual triggers are honored.

### EC-8: Rate Limiter Interaction in Dry Run

**Scenario**: Dry run does not transmit orders to IBKR. How does the rate limiter behave?

**Expected behavior**: Gate 10 (rate limiter) runs in advisory mode in dry run per Req 3 AC-1. The gate evaluates whether the order WOULD have been queued if this were live mode and logs a WARNING if the simulated order rate would exceed the 50 msg/sec IBKR cap. However, the rate limiter SHALL NOT consume tokens or block the order, since no actual messages are transmitted. This allows the operator to detect strategies that would overwhelm the rate limiter in live mode without slowing down the dry run simulation.

### EC-9: Expiry Monitor for Time-Bound Orders in Dry Run

**Scenario**: `execution.lifecycle_policy` is `"time_bound"`. In live mode, the expiry monitor cancels unfilled orders after `expiry_seconds`.

**Expected behavior**: In dry run mode, all fills are immediate (simulated at order construction time). The expiry monitor is not started because no order remains in a pending state — the audit row transitions directly from `PENDING_SUBMIT` to `DRY_RUN_FILLED`. The parent order's `remaining_qty` is 0 after the simulated fill.

### EC-10: Universe Strategy Orders in Dry Run

**Scenario**: A `BaseUniverseStrategy` generates a `PortfolioTarget` with 20 positions during dry run.

**Expected behavior**: Each delta order passes through the risk gate (Gates 3, 4, 9 skipped for universe strategies per `execution_live.md` §9). Orders that pass are simulated with fills. The virtual ledger reflects the target portfolio. Bracket exemption applies identically to live/paper mode.

---

## Acceptance Criteria Summary

| ID | Criterion | Pass Condition |
|---|---|---|
| AC-1 | Config accepts `"dry_run"` | `SystemConfig.model_validate({"ibkr": {"trading_mode": "dry_run"}})` succeeds |
| AC-2 | Client ID isolation | Config rejects any pairwise match among `client_id_dry_run`, `client_id_live`, and `client_id_paper` |
| AC-3 | No gateway transmission | In dry run mode, `gateway.place_order()` call count is zero for all orders |
| AC-4 | Simulated fill updates ledger | After a signal produces an order in dry run, `ledger.get_position(strategy, symbol).quantity` reflects the expected delta |
| AC-5 | Slippage applied correctly | BUY fill price = `limit_price * (1 + slippage_bps/10000)`, SELL = `limit_price * (1 - slippage_bps/10000)` |
| AC-6 | Kill switch not auto-activated | In dry run with HWM drawdown exceeding threshold, `kill_switch_event.is_set()` remains `False` |
| AC-7 | Daily breaker not auto-activated | In dry run with daily loss exceeding limit, `daily_circuit_breaker.is_halted` remains `False` |
| AC-8 | Manual lockfile honored | Creating `.kiro/KILLSWITCH_DRY_RUN` during dry run triggers `sys.exit(1)` |
| AC-9 | Audit trail complete | `order_audit` contains rows with status `DRY_RUN_FILLED` for every simulated fill |
| AC-10 | Risk gate parity | All 10 gates produce identical outcomes for identical inputs in dry run vs live mode |
| AC-11 | Strategy mode-agnostic | No `BaseStrategy` subclass contains `trading_mode` checks — the strategy interface is unchanged |
| AC-12 | Tri-process isolation | Three processes (live + paper + dry_run) can run simultaneously with distinct client IDs, state DBs, and lockfiles |
| AC-13 | Dashboard banner | When `trading_mode` is `"dry_run"`, the dashboard renders the `"⚠️ DRY RUN MODE — No Real Orders"` banner on every page |
| AC-14 | on_fill callback fires | Strategy's `on_fill()` receives a fill event dict with `source: "dry_run_simulated"` for every simulated fill |
| AC-15 | Monitoring-only risk events | `risk_events` table contains `event_type: "dry_run_would_trigger"` rows for every threshold breach during dry run |
| AC-16 | Decimal precision | All simulated PnL, fill prices, and slippage computations use `decimal.Decimal` — no `float` in the money path |
| AC-17 | Dispatch mode support | Dry run works with both `execution.dispatch_mode: "tick"` and `execution.dispatch_mode: "historical_wake"` |
| AC-18 | Boot lockfile check | Dry run process refuses to start if `.kiro/KILLSWITCH_DRY_RUN` exists |
| AC-19 | Health endpoint reports mode | `GET /health` response includes `"trading_mode": "dry_run"` |
| AC-20 | Path contamination fail-fast | If dry run storage paths match live/paper default paths, a `ConfigurationError` terminates startup |

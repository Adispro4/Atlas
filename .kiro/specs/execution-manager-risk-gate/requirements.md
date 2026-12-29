# Requirements Document

## Feature 4.4: Execution Manager & Risk Gate

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `execution_live.md` | PRIMARY | §1 order sizing & static caps, §2 strategy isolation, §3 kill switch & circuit breakers, §4 signal freshness & no-fly zones, §5 bracket enforcement & emergency liquidation, §6 write-ahead order audit, §7 3-policy TIF model, §9 10-gate risk matrix, §10 order state synchronization, §11 multi-channel rejection auditing |
| `tech_constraints.md` | PRIMARY | §1 Decimal money path (hybrid split), §2 janus inbound / direct outbound threading, §3 import security denylist, §5 100% critical path test coverage, §6 error handling & resilience |
| `contracts.md` | PRIMARY | §1 OOP principles (DI, composition, SRP), §2 BaseStrategy interface, §4 SignalOutput contract, §5 Pydantic validation boundaries, §10 virtual ledger schema, §12 boot reconciliation |
| `architecture.md` | PRIMARY | §1 dual-process live/paper, §3 `src/execution/` module responsibilities, §4 cross-contamination prevention (execution↛backtest), §9 `__all__` exports |
| `data_pipeline.md` | SECONDARY | §4 no-fly zone UTC conversion, §12 lookahead prevention (signal at close t, applied at t+1 open), §15 daily strategy scheduling (15:50 ET wake, exempt from no-fly) |
| `product_requirements.md` | SECONDARY | §4 Requirement IDs: EM-01–EM-07, RM-01–RM-06, SR-05 |

---

## Spec Phase Issues Cross-Reference

| Issue | Status | Resolution in This Feature |
|---|---|---|
| #1 (Engine dispatch hooks) | **Compatible** | Feature 4.4 defines `submit_signal(strategy_name, signal)` as the intake method. Feature 5.1's dispatcher calls this after wrapping `generate_signals()` with timing and validation. Interface designed to accept signals from any dispatch mode. |
| #2 (Capital weight binding) | **Compatible** | Gate 7 (capital reservation) accepts an injectable `CapitalReservationChecker` protocol. Feature 5.2 implements the concrete checker using `BaseStrategy.name` binding. Feature 4.4 provides a stub that always passes. |
| #3 (Rate limiter params) | **Consumed** | Feature 4.2 built `AsyncTokenBucketRateLimiter` (50 tokens, 50/sec refill, block-on-empty). Gate 10 performs an advisory capacity check (the gateway's `place_order()` acquires the actual token internally). |
| #7 (on_fill boundary) | **Resolved** | `on_fill()` is informational only. The execution manager calls `strategy.on_fill(fill_event_dict)` after updating the virtual ledger. Strategy cannot return instructions — return type is `None`. Fill event delivered as `dict[str, object]`. |
| #9 (Multi-strategy netting) | **Resolved** | Execution manager submits the full delta between target and virtual position. Physical position at broker is the algebraic sum of all virtual positions. No capping to physical position. |
| #12 (Dual drawdown layers) | **Compatible** | Gate 1 checks `kill_switch_active` event (global HWM layer). Daily circuit breaker is a Feature 5.4 concern — Gate 1 event covers both triggers. |
| #13 (Lock in dispensers) | **Documented** | `OrderIdDispenser` threading.Lock exception documented per pre-decided resolution. Execution manager calls `allocate(3)` for bracket orders from the asyncio thread. |
| #15 (LiveContext) | **Consumed** | `LiveContext` exists at `src/core/context.py` (built in 4.1). Execution manager receives it via constructor injection. |
| #20 (Universe bracket exemption) | **Resolved** | `BracketPolicy` enum (`MANDATORY`, `EXEMPT`) configurable per strategy. Gate 9 reads policy from strategy metadata dict. Phase 8 universe strategies pass `BracketPolicy.EXEMPT`. |
| #28 (CLI extraction) | **N/A** | Feature 4.4 does not create or modify `live.py` or CLI infrastructure. |
| #29 (Dual dispatch mode) | **Compatible** | `submit_signal()` accepts a validated `SignalOutput` regardless of how the signal was produced (tick-based or historical-wake). Execution manager is dispatch-mode-agnostic. Gate 8 (price cap) accepts a `last_price` parameter from the caller. |

---

## Audit & Backlog Cross-Reference

| Source | Item | Relevance |
|---|---|---|
| Track C audit (2026-09-03) | `src/live/` → `src/gateway/` + `src/execution/` split | Feature 4.4 creates `src/execution/` package. Uses `src/gateway/` for outbound calls. |
| Track C audit (C-08) | LiveContext adopted for Phase 4 | Constructor receives `LiveContext`. Field `order_id_dispenser` and `rate_limiter` are now non-None (wired by 4.2). |
| Track C audit (C-12) | `IBKR_ERROR_POLICIES` + `ErrorPolicy` in `src/core/errors.py` | Rejection auditing references `ErrorPolicy` for IBKR error classification on order rejections. |
| Track C audit (C-10) | `ContractModel` union in `src/core/contracts.py` | Execution manager uses `ContractModel.to_ibapi_contract()` at the gateway boundary. |
| Track B audit (B-009) | `SignalDict` TypedDict in `src/strategy/models.py` | Signal intake validates via `SignalOutput` Pydantic model, not the TypedDict. |
| Track C audit (C-09) | Kill switch `call_soon_threadsafe` scoped exception | Gate 1 reads `asyncio.Event` set by the kill switch mechanism via this path. |
| Review backlog — Feature 4.2 | T3: `seed()` no-op logging at DEBUG level | No impact on 4.4. `OrderIdDispenser` consumed as-is. |
| Review backlog — Feature 4.3 | T3: `_parse_bar_timestamp()` silent fallback | No impact on 4.4. Execution manager does not parse bar timestamps. |
| Review backlog — Track A/B | T2: mypy strict mode (371 errors) | Feature 4.4 will include type annotations on all public APIs. Does not take on the project-wide mypy remediation. |

No open T2 items from the review backlog require incorporation into Feature 4.4.

---

## Introduction

Feature 4.4 implements the live execution engine that sits between the strategy dispatcher (Feature 5.1) and the TWS gateway (Feature 4.1). It receives validated signals from strategies, runs them through a 10-gate sequential risk validation pipeline, constructs bracket orders with dynamic stop-loss and take-profit levels, and submits them to IBKR via the gateway's outbound methods.

The feature also maintains an in-memory virtual ledger tracking per-strategy positions and PnL (SQLite persistence deferred to Feature 4.5), creates the `order_audit` table with write-ahead guarantees, and processes fill callbacks to update strategy state.

---

## Glossary

- **Execution_Manager**: The `ExecutionManager` class in `src/execution/execution.py` — orchestrates signal intake, risk gate evaluation, order construction, and fill processing.
- **Risk_Gate**: The `RiskGate` class in `src/execution/risk.py` — evaluates signals through 10 sequential gates, returning accept/reject/truncate decisions.
- **Virtual_Ledger**: The `VirtualLedger` class in `src/execution/execution.py` — in-memory per-strategy position and PnL tracker updated on confirmed fills only.
- **Order_Audit**: The `order_audit` SQLite table providing write-ahead persistence for every order before broker submission.
- **Bracket_Order**: A parent entry order with attached stop-loss (SL) and take-profit (TP) child orders, submitted atomically via `transmit=False` / `transmit=True` sequencing.
- **Signal_Freshness**: The maximum elapsed time after a bar close during which a signal is considered valid for execution.
- **No_Fly_Zone**: A time window near session boundaries during which new entry orders for certain timeframes are blocked.
- **BracketPolicy**: An enum (`MANDATORY`, `EXEMPT`) controlling whether Gate 9 requires bracket attachment for a given strategy type.
- **LiveContext**: A frozen dataclass in `src/core/context.py` bundling shared Phase 4 infrastructure dependencies.
- **Gateway**: The `IBKRGateway` instance from `src/gateway/gateway.py` used for outbound broker calls.
- **GateResult**: A frozen dataclass returned by the Risk_Gate after evaluation, containing: `outcome` (`"accepted"` / `"rejected"` / `"truncated"`), `gate_number` (1-10), `rejection_reason` (optional), and `final_quantity` (post-truncation quantity).
- **OrderResult**: A frozen dataclass returned by `submit_signal()`, containing: `status` (e.g., `"submitted"`, `"rejected"`, `"validation_error"`, `"no_action"`, `"no_delta"`), `order_id` (optional), `perm_id` (optional), `rejection_reason` (optional), and `gate_result` (optional `GateResult`).

---

## Requirements

### Requirement 1: Signal Intake and Validation

**User Story:** As the strategy dispatcher, I want to submit validated signals to the execution manager, so that they can be processed through risk gates and routed to the broker.

#### Acceptance Criteria

1. THE Execution_Manager SHALL expose a `submit_signal(strategy_name: str, signal: SignalOutput, contract: ContractModel, last_price: float, bar_close_time: datetime, timeframe: str, bracket_policy: BracketPolicy) -> OrderResult` async method as the sole signal intake point.
2. WHEN a signal is received, THE Execution_Manager SHALL validate the signal via the `SignalOutput` Pydantic model before any further processing. IF the signal is received as a raw dict, THE Execution_Manager SHALL construct a `SignalOutput` via `model_validate()`. IF it is already a `SignalOutput` instance, THE Execution_Manager SHALL accept it without re-validation.
3. IF the signal fails Pydantic validation, THEN THE Execution_Manager SHALL return an `OrderResult` with status `"validation_error"`, include the Pydantic `ValidationError` detail list in the result's `rejection_reason` field, and log the failure at ERROR with `[ORDER.MGMT]` domain tag including `strategy_name` and the first validation error message.
4. WHEN a signal with `signal == 0` (flat/hold) is received, THE Execution_Manager SHALL skip risk gate evaluation, log at DEBUG with `[ORDER.MGMT]` domain tag including `strategy_name` and `symbol`, and return an `OrderResult` with status `"no_action"`.
5. WHEN a signal passes validation with `signal != 0`, THE Execution_Manager SHALL compute the signed target position as `signal * target_position_size` (where `signal` is -1 or 1 and `target_position_size` is the non-negative absolute quantity from `SignalOutput`), retrieve the current virtual position quantity (signed: positive for LONG, negative for SHORT, zero for FLAT) for the given `strategy_name` and `symbol` from the Virtual_Ledger, and compute the position delta as `signed_target - current_virtual_position` before passing to the risk gate.
6. IF the computed delta is zero, THEN THE Execution_Manager SHALL log at DEBUG with `[ORDER.MGMT]` domain tag including `strategy_name`, `symbol`, and the current position quantity, and return an `OrderResult` with status `"no_delta"` without submitting any order.
7. THE Execution_Manager SHALL validate `strategy_name` against the `NAME_PATTERN` regex from `src/strategy/base.py` (`[a-z][a-z0-9_]*`, 1-64 characters) before processing. IF the name fails validation, THEN THE Execution_Manager SHALL return an `OrderResult` with status `"validation_error"` and log at ERROR with `[ORDER.MGMT]` domain tag.
8. THE signal validation trust boundary SHALL be at `SignalOutput` construction time (Pydantic `strict=True` mode). Pre-constructed `SignalOutput` instances passed to `submit_signal()` are considered pre-validated. Raw dicts are validated via `model_validate()` at the intake boundary. The design document SHALL explicitly document this trust boundary in the Pydantic Data Schemas section.
9. THE Execution_Manager SHALL validate that the `contract` parameter is a valid `ContractModel` instance (from `src/core/contracts.py`) before processing. IF `contract` is None or not a recognized `ContractModel` variant, THEN THE Execution_Manager SHALL return an `OrderResult` with status `"validation_error"` and log at ERROR with `[ORDER.MGMT]` domain tag.
10. THE Execution_Manager SHALL validate that `last_price` is a finite positive float before processing. IF `last_price` is NaN, Inf, negative, or zero, THEN THE Execution_Manager SHALL return an `OrderResult` with status `"validation_error"` and log at ERROR with `[ORDER.MGMT]` domain tag. This prevents Gate 8 (price cap) from making comparisons against invalid reference prices.
11. THE Execution_Manager SHALL validate that `bar_close_time` is a timezone-aware `datetime` in UTC. IF `bar_close_time` is timezone-naive or not UTC, THEN THE Execution_Manager SHALL return an `OrderResult` with status `"validation_error"` and log at ERROR with `[ORDER.MGMT]` domain tag. This prevents Gate 4 (signal freshness) from making comparisons against ambiguous timestamps.
12. THE Execution_Manager SHALL validate that `timeframe` is one of the recognized values: `"1 min"`, `"5 mins"`, `"15 mins"`, `"1 hour"`, `"4 hours"`, `"1 day"`. IF the timeframe is not in this set, THEN THE Execution_Manager SHALL return an `OrderResult` with status `"validation_error"` and log at ERROR with `[ORDER.MGMT]` domain tag. This prevents Gate 4 from failing on an unknown freshness window lookup.
13. THE `submit_signal()` method SHALL accept an optional `allow_outside_rth: bool = False` parameter. This value SHALL be passed through to the Risk_Gate's Gate 2 (RTH check). Feature 5.1 (Strategy Dispatcher) will wire the real per-strategy value; Feature 4.4 defaults to `False`.

---

### Requirement 2: Ten-Gate Sequential Risk Validation

**User Story:** As the system operator, I want every order to pass through 10 sequential risk gates before submission, so that unsafe or invalid orders are caught before reaching the broker.

#### Acceptance Criteria

1. THE Risk_Gate SHALL evaluate signals through exactly 10 gates in strict sequential order (1 through 10). THE first gate to reject SHALL cause immediate termination of the gate sequence with no subsequent gates evaluated. THE Risk_Gate SHALL return a `GateResult` containing: the outcome (`"accepted"`, `"rejected"`, or `"truncated"`), the gate number that determined the outcome, the rejection reason (if rejected), and the final order quantity (which may differ from the input quantity if Gate 5 truncated).
2. **Gate 1 (Kill Switch)**: WHILE the `kill_switch_active` asyncio.Event is set, THE Risk_Gate SHALL reject all orders with reason `"kill_switch_active"`.
3. **Gate 2 (RTH Check)**: IF the current time is outside Regular Trading Hours for the instrument AND `allow_outside_rth` is not enabled for the order, THEN THE Risk_Gate SHALL reject the order with reason `"outside_rth"`.
4. **Gate 3 (No-Fly Zone)**: IF the current time falls within a configured no-fly zone window for the signal's timeframe, THEN THE Risk_Gate SHALL reject the order with reason `"no_fly_zone"`. Daily strategy orders SHALL be exempt from the session-close no-fly zone. Exit orders (stop-loss and take-profit) SHALL always pass Gate 3 regardless of no-fly zone status.
5. **Gate 4 (Signal Freshness)**: IF `current_time - bar_close_time` exceeds the timeframe-proportional freshness window, THEN THE Risk_Gate SHALL reject the order with reason `"signal_stale"` and THE expired signal SHALL be discarded permanently — never queued or retried.
6. **Gate 5 (Static Size Cap)**: IF the requested quantity (including the strategy's cumulative open order and position quantity for that symbol) exceeds per-strategy caps (`risk.per_strategy_max_notional_usd`, `risk.per_strategy_max_contracts`) or the global cap (`risk.max_position_size_usd`), THEN THE Risk_Gate SHALL truncate the quantity to the most restrictive ceiling and log a WARNING with `[ORDER.MGMT]` domain tag. IF truncation reduces the quantity to zero, THEN THE Risk_Gate SHALL reject the order with reason `"truncated_to_zero"`. Gate 5 SHALL be the only gate that truncates rather than rejects.
7. **Gate 6 (Portfolio Concentration)**: IF the proposed position would cause a single symbol's absolute notional exposure (across all strategies) to exceed `risk.concentration_limit_pct` (default 30%) of the sum of all virtual ledger positions' notional values, THEN THE Risk_Gate SHALL reject with reason `"concentration_limit"`. NOTE: This gate performs an O(N) scan over all virtual ledger positions via `get_all_positions()`. At current scale (10 strategies × 10 symbols = 100 records), this is sub-millisecond. The design SHALL use `decimal.Decimal` for all notional computations in this gate.
8. **Gate 7 (Capital Reservation)**: IF the strategy has insufficient allocated capital for the proposed order, THEN THE Risk_Gate SHALL reject with reason `"insufficient_capital"`. Feature 4.4 SHALL provide a stub checker that always passes, to be replaced by Feature 5.2's concrete implementation.
9. **Gate 8 (Price Cap)**: IF the signal is an entry limit order AND the limit price deviates more than 0.5% from the supplied `last_price`, THEN THE Risk_Gate SHALL reject with reason `"price_cap_exceeded"`. Stop-loss, take-profit, and market orders SHALL be exempt.
10. **Gate 9 (Bracket Check)**: IF `bracket_policy == MANDATORY` AND the signal metadata does not contain both `stop_loss_price` and `take_profit_price`, THEN THE Risk_Gate SHALL reject with reason `"missing_brackets"`. IF `bracket_policy == EXEMPT`, THEN THE Risk_Gate SHALL skip this check.
11. **Gate 10 (Rate Limiter)**: THE Risk_Gate SHALL NOT acquire a rate limiter token — the gateway's `place_order()` method already acquires one internally. Gate 10 SHALL instead check whether the rate limiter has available capacity WITHOUT consuming a token (via `rate_limiter.pending_count < queue_depth_threshold`). IF the pending queue depth exceeds the configured threshold, THE Risk_Gate SHALL log a WARNING with `[ORDER.MGMT]` domain tag indicating rate limiter backpressure and proceed (the gateway will queue the actual acquire). Gate 10 is an advisory capacity check, not a blocking gate.
12. THE Risk_Gate SHALL log every rejection with gate number, reason, strategy name, and symbol at WARNING level with `[ORDER.MGMT]` domain tag.

---

### Requirement 3: Bracket Order Construction and Submission

**User Story:** As the system operator, I want every entry order to have dynamically-calculated stop-loss and take-profit brackets attached, so that risk is automatically bounded for each trade.

#### Acceptance Criteria

1. WHEN `bracket_policy == MANDATORY`, THE Execution_Manager SHALL construct a bracket order group consisting of a parent entry order, a take-profit (TP) child with `orderType="LMT"`, and a stop-loss (SL) child with `orderType="STP"`.
2. WHEN `bracket_policy == MANDATORY`, THE Execution_Manager SHALL allocate 3 consecutive order IDs atomically from `OrderIdDispenser.allocate(count=3)`, assigning the first ID to the parent, the second to the TP child, and the third to the SL child.
3. WHEN `bracket_policy == MANDATORY`, THE Execution_Manager SHALL set `transmit=False` on the parent order and the TP child, and `transmit=True` on the SL child (submitted last), ensuring all three orders are submitted atomically to the exchange.
4. WHEN `bracket_policy == MANDATORY`, THE Execution_Manager SHALL link both child orders to the parent via `parentId` set to the parent's order ID.
5. THE Execution_Manager SHALL set `tif="GTC"` on both bracket children regardless of the parent's TIF policy.
6. THE Execution_Manager SHALL read stop-loss and take-profit prices from `signal.metadata.stop_loss_price` and `signal.metadata.take_profit_price`, converting each to `decimal.Decimal` via `to_execution_decimal()` before assigning to the ibapi Order fields.
7. IF `bracket_policy == MANDATORY` AND `stop_loss_price <= 0` OR `take_profit_price <= 0`, THEN THE Execution_Manager SHALL reject the order with reason `"invalid_bracket_prices"`. Additionally, IF the signal action is BUY AND `stop_loss_price >= last_price` OR `take_profit_price <= last_price`, THEN THE Execution_Manager SHALL reject the order with reason `"invalid_bracket_prices"` and log at WARNING with `[ORDER.MGMT]` domain tag. The same validation SHALL apply inversely for SELL (reject if `stop_loss_price <= last_price` OR `take_profit_price >= last_price`).
8. WHEN `bracket_policy == MANDATORY`, THE Execution_Manager SHALL INSERT all 3 `order_audit` rows (parent + TP + SL) with `status='PENDING_SUBMIT'` and COMMIT synchronously to disk BEFORE the first `gateway.place_order()` call, ensuring the write-ahead guarantee covers the entire bracket group.
9. WHEN `bracket_policy == EXEMPT`, THE Execution_Manager SHALL submit a single order without bracket children, allocating 1 order ID from `OrderIdDispenser.allocate(count=1)`.
10. THE Execution_Manager SHALL use `decimal.Decimal` for all price fields during order construction (limit price, stop price, take-profit price), converting from signal-layer floats via `to_execution_decimal()`.

---

### Requirement 4: Write-Ahead Order Audit

**User Story:** As the system operator, I want every order ID persisted to the audit database before the broker call, so that no order can exist on the exchange without a local audit record.

#### Acceptance Criteria

1. THE Execution_Manager SHALL create the `order_audit` table in `audit.sqlite` at initialization using the schema from `execution_live.md` §11.
2. WHEN an order is about to be submitted, THE Execution_Manager SHALL INSERT a row with `status='PENDING_SUBMIT'` into `order_audit` and COMMIT synchronously to disk BEFORE calling `gateway.place_order()`.
3. IF a crash occurs between the INSERT and the `place_order()` call, THEN the burned order ID SHALL be safely recorded and the order SHALL NOT exist on the exchange.
4. THE Execution_Manager SHALL use WAL journal mode and `synchronous=NORMAL` for the audit database connection (SR-06).
5. WHEN an `order_status` callback is received from the gateway, THE Execution_Manager SHALL UPDATE the corresponding `order_audit` row with the new status, `perm_id`, fill quantities, and prices.
6. THE Execution_Manager SHALL write every status transition to both the SQLite audit table AND a JSON log line (dual-channel auditing per `execution_live.md` §11).
7. THE Execution_Manager SHALL use parameterized SQL queries for all database operations — no string interpolation of user values.
8. WHEN the system starts up and finds `order_audit` rows with `status='PENDING_SUBMIT'` and no corresponding `perm_id`, THE Execution_Manager SHALL mark those rows as `status='BURNED'` during initialization. Feature 4.6 (Boot Reconciliation) SHALL use this status to identify unsubmitted orders from prior crashes.

---

### Requirement 5: Configurable Order Lifecycle (3-Policy TIF Model)

**User Story:** As the system operator, I want configurable Time-in-Force policies for orders, so that order duration matches my trading strategy.

#### Acceptance Criteria

1. THE Execution_Manager SHALL read `config.yaml → execution.lifecycle_policy` and apply the corresponding TIF to parent orders.
2. WHEN `lifecycle_policy == "market_close"`, THE Execution_Manager SHALL set `tif="DAY"` on the parent order with no engine-side cancellation logic.
3. WHEN `lifecycle_policy == "indefinite"`, THE Execution_Manager SHALL set `tif="GTC"` on the parent order with no engine-side cancellation logic.
4. WHEN `lifecycle_policy == "time_bound"`, THE Execution_Manager SHALL set `tif="DAY"` on the parent order and register an expiry monitor that cancels the order after `execution.time_bound_default_seconds`.
5. THE Execution_Manager SHALL cancel the expiry monitor immediately when a full fill is confirmed (`remaining == 0`).
6. THE Execution_Manager SHALL NOT auto-cancel orders under `market_close` or `indefinite` policies.
7. THE Execution_Manager SHALL NOT extend or reset the expiry timer on partial fills.
8. WHEN a `time_bound` order receives `status='Cancelled'` from the exchange (DAY expiration) before the engine timeout fires, THE Execution_Manager SHALL cancel the expiry monitor and update the audit row to `status='CANCELLED'`. THE Execution_Manager SHALL NOT attempt to cancel an already-cancelled order.

---

### Requirement 6: Signal Freshness Windows and No-Fly Zones

**User Story:** As the system operator, I want stale signals rejected and orders blocked near session boundaries, so that the system never trades on outdated information or during dangerous time windows.

#### Acceptance Criteria

1. THE Risk_Gate SHALL enforce timeframe-proportional freshness windows: 1-min=15s, 5-min=30s, 15-min=90s, 1-hour=5min, 4-hour=10min, Daily=N/A (always fresh at scheduled wake).
2. WHEN a signal exceeds its freshness window, THE Risk_Gate SHALL discard it permanently — stale signals SHALL never be queued or retried.
3. THE Risk_Gate SHALL enforce session-close no-fly zone (15:55–16:00 US/Eastern by default) blocking new entries for 1-min through 4-hour timeframes.
4. THE Risk_Gate SHALL exempt daily strategy orders from the session-close no-fly zone.
5. THE Risk_Gate SHALL always permit exit orders (stops, take-profits) through no-fly zones.
6. THE Risk_Gate SHALL convert all no-fly zone boundaries to UTC internally for comparison.

---

### Requirement 7: Virtual Ledger (In-Memory Position Tracking)

**User Story:** As the execution engine, I want per-strategy position and PnL tracking updated only on confirmed fills, so that delta computation and risk calculations use accurate state.

#### Acceptance Criteria

1. THE Virtual_Ledger SHALL maintain per-strategy, per-symbol position records with fields: `strategy_name`, `symbol`, `side` (LONG/SHORT/FLAT), `quantity`, `avg_entry_price`, `entry_time`, `last_update_time`, `perm_id`, `unrealized_pnl`, `realized_pnl`.
2. WHEN the Virtual_Ledger receives an `order_status` callback where `filled_qty > 0` (partial fill with `remaining > 0`, or full fill with `remaining == 0`), THE Virtual_Ledger SHALL update the corresponding strategy+symbol position record. THE Virtual_Ledger SHALL NOT update positions on `status="Submitted"`, `status="Acknowledged"`, `status="Cancelled"`, or `status="Rejected"` callbacks.
3. THE Virtual_Ledger SHALL use FIFO cost basis for realized PnL computation. WHEN a fill reduces or closes a position, THE Virtual_Ledger SHALL realize PnL against the earliest unrealized entry at its recorded entry price. WHEN a fill quantity exceeds the current position quantity (direction reversal), THE Virtual_Ledger SHALL realize PnL on the entire existing position, then open a new position in the opposite direction with the remaining fill quantity at the fill price.
4. THE Virtual_Ledger SHALL use `decimal.Decimal` (via `to_execution_decimal()`) for all PnL, price, and quantity calculations. THE Virtual_Ledger SHALL convert to `float` only at the SQLite persistence boundary and the display/logging boundary.
5. THE Virtual_Ledger SHALL track positions independently per strategy — no shared mutable state between strategy instances. WHEN two strategies hold opposing positions in the same symbol, THE Virtual_Ledger SHALL maintain both positions independently without netting.
6. THE Virtual_Ledger SHALL provide a `get_position(strategy_name: str, symbol: str) -> VirtualPosition` method for delta computation. IF no position record exists for the given strategy+symbol pair, THEN THE Virtual_Ledger SHALL return a `VirtualPosition` with `side=FLAT`, `quantity=0`, and `avg_entry_price=0`.
7. THE Virtual_Ledger SHALL provide a `get_all_positions() -> dict[str, dict[str, VirtualPosition]]` method for portfolio-level risk gate checks (Gate 6 concentration).
8. WHEN a fill event is processed, THE Execution_Manager SHALL call `strategy.on_fill(fill_event_dict)` as an informational notification. The return value SHALL be `None` and SHALL NOT influence execution logic. IF `on_fill()` raises an exception, THEN THE Execution_Manager SHALL log a WARNING with the strategy name and exception details, and SHALL continue processing without interrupting execution or other strategies.
9. WHEN a full fill (`remaining == 0`) closes a position entirely (resulting `quantity == 0`), THE Virtual_Ledger SHALL set `side` to `FLAT` and retain the record with `quantity=0` and accumulated `realized_pnl`. THE Virtual_Ledger SHALL NOT delete the record.
10. IF any processing step after virtual ledger update fails (e.g., audit write, on_fill callback), THE Virtual_Ledger update SHALL NOT be rolled back. The ledger MUST reflect the confirmed fill regardless of downstream processing failures.

NOTE: SQLite persistence and rehydration of virtual ledger state is deferred to Feature 4.5. Feature 4.4's Virtual_Ledger is in-memory only.

---

### Requirement 8: Order State Synchronization

**User Story:** As the system operator, I want order state derived exclusively from broker callbacks, so that the system never assumes an order status that the broker hasn't confirmed.

#### Acceptance Criteria

1. THE Execution_Manager SHALL treat the broker as the absolute source of truth for all order lifecycle states.
2. THE Execution_Manager SHALL track orders by `PermId` (persistent) after the first `order_status` callback, not by session-scoped `OrderId`.
3. THE Execution_Manager SHALL update the `order_audit` table with `perm_id` on the first callback for each order.
4. THE Execution_Manager SHALL handle partial fills proportionally on each `order_status` callback, updating filled quantity and average fill price.
5. THE Execution_Manager SHALL NOT assume an order is filled until `status='Filled'` with `remaining=0`. This is the sole condition under which a position is confirmed. No other callback status combination SHALL be treated as position confirmation.
6. THE Execution_Manager SHALL expose only confirmed positions (from fills) to strategies via the virtual ledger — no "pending" position peek.
7. THE Execution_Manager SHALL follow the order lifecycle state machine: `submitted → acknowledged → [partial_fill]* → filled | cancelled | rejected`.
8. THE Execution_Manager SHALL NOT auto-retry rejected orders. The strategy receives notification via `on_fill()` and decides on the next signal cycle.

---

### Requirement 9: Rejection Auditing and Alerting

**User Story:** As the system operator, I want every order rejection logged with full context and escalated via Telegram for critical codes, so that I can diagnose issues and intervene when needed.

#### Acceptance Criteria

1. WHEN a risk gate rejects an order, THE Execution_Manager SHALL write the rejection to both the `order_audit` table (with `status='REJECTED'`, `rejection_reason`) and a JSON log line. Rejection audit records SHALL only be created when rejections actually occur — not as unconditional system invariants.
2. THE Execution_Manager SHALL write every IBKR rejection (codes from `execution_live.md` §11 escalation table) to the `order_audit` table with the `error_code` and `rejection_reason`.
3. THE Execution_Manager SHALL classify IBKR rejection codes using `IBKR_ERROR_POLICIES` from `src/core/errors.py`.
4. IF error code 10147 (OrderId in use) is received, THEN THE Execution_Manager SHALL log CRITICAL and escalate as a dispenser failure — this is a fatal safety violation.
5. THE Execution_Manager SHALL support a notification interface (injectable, defaulting to no-op) for Telegram escalation. Feature 6.1 provides the concrete notifier.
6. THE Execution_Manager SHALL write every rejection to the `risk_events` table as well (schema deferred to Feature 4.5, but the interface SHALL be defined).
7. THE Execution_Manager SHALL NOT auto-retry any rejected order.

---

### Requirement 10: Emergency Liquidation

**User Story:** As the kill switch mechanism, I want the execution manager to liquidate all open positions with collared market orders, so that the account is flattened during emergencies.

#### Acceptance Criteria

1. WHEN the kill switch is activated, THE Execution_Manager SHALL expose a `liquidate_all()` async method that reads all open positions from the Virtual_Ledger via `get_all_positions()` and submits an emergency close order for every position with non-zero quantity across all strategies.
2. THE Execution_Manager SHALL cancel all working orders via `gateway.request_global_cancel()` BEFORE submitting liquidation orders. IF `gateway.request_global_cancel()` raises an exception or times out, THEN THE Execution_Manager SHALL abort the `liquidate_all()` sequence, log CRITICAL with the failure details, and NOT submit any liquidation orders.
3. THE Execution_Manager SHALL use Market-with-Protection (`orderType="MKT PRT"`) for emergency liquidation if the exchange supports it, falling back to an aggressive limit order at 1% from last known price — 1% below for SELL orders (closing longs), 1% above for BUY orders (covering shorts).
4. THE Execution_Manager SHALL NOT submit raw uncollared `MKT` orders for emergencies.
5. THE Execution_Manager SHALL log every emergency order at CRITICAL level with domain tag `[ORDER.MGMT]`, including: symbol, action (BUY/SELL), quantity, order type, collar price, strategy_name, and order_id.
6. THE Execution_Manager SHALL persist each emergency order to the `order_audit` table with `status='PENDING_SUBMIT'` BEFORE calling `place_order()`, following the same write-ahead sequence as normal orders.
7. THE Execution_Manager SHALL wrap the entire `liquidate_all()` sequence in `asyncio.wait_for(timeout=5.0)`. IF the 5-second budget is exceeded, THE Execution_Manager SHALL log a CRITICAL message listing which positions were successfully submitted and which were not, then return.
8. WHEN `liquidate_all()` completes, THE Execution_Manager SHALL log a CRITICAL-level summary of total positions processed, orders submitted, and any positions that could not be liquidated.
9. THE Execution_Manager SHALL submit emergency liquidation orders via a gateway bypass mechanism that skips the kill switch precondition check. The design phase SHALL define whether this bypass is (a) a separate `place_emergency_order()` method on the gateway, (b) a `bypass_kill_switch=True` flag on `place_order()`, or (c) direct `EClient.placeOrder()` call from the execution layer. The chosen mechanism MUST still go through the rate limiter and connection state check — only the kill switch guard is bypassed.

---

### Requirement 11: LiveContext Integration and Dependency Injection

**User Story:** As the system architect, I want the execution manager and risk gate to receive all dependencies via constructor injection through LiveContext, so that all components are testable with mocks.

#### Acceptance Criteria

1. THE Execution_Manager SHALL accept `LiveContext` as its primary constructor parameter, extracting `config`, `order_id_dispenser`, `rate_limiter`, and `audit_db_path` from it.
2. THE Execution_Manager SHALL accept a `gateway` parameter (duck-typed to the outbound call interface of `IBKRGateway`) for broker communication.
3. THE Risk_Gate SHALL accept `config: SystemConfig` and injectable checker protocols for gates that have external dependencies (Gate 2 RTH, Gate 7 capital).
4. THE Execution_Manager SHALL accept a `kill_switch_event: asyncio.Event` for Gate 1, injectable at construction time.
5. THE Execution_Manager SHALL accept an optional `notifier` parameter (defaulting to `None`) for Telegram alert routing.
6. EVERY external dependency of both classes SHALL be injectable for mock substitution in tests.

---

### Requirement 12: Decimal Money Path Compliance

**User Story:** As the system architect, I want all monetary calculations in the execution path to use `decimal.Decimal`, so that floating-point rounding errors never affect real money decisions.

#### Acceptance Criteria

1. THE Execution_Manager SHALL use `decimal.Decimal` for all position sizing, PnL computation, capital reservation checks, and fee calculations.
2. THE Execution_Manager SHALL convert float values from `SignalOutput` to `Decimal` via `to_execution_decimal()` from `src/core/precision.py` at the intake boundary.
3. THE Execution_Manager SHALL NOT mix `float` and `Decimal` arithmetic in any monetary computation.
4. THE Risk_Gate SHALL use `decimal.Decimal` for Gate 5 (size truncation), Gate 6 (concentration check), Gate 7 (capital check), and Gate 8 (price cap comparison).
5. THE Virtual_Ledger SHALL store all prices, quantities, and PnL values as `decimal.Decimal` internally.
6. WHEN `to_execution_decimal()` receives NaN, Inf, or subnormal float values from a signal, it SHALL raise `PrecisionError` (per `src/core/precision.py` implementation). THE Execution_Manager SHALL catch `PrecisionError` at the intake boundary, return an `OrderResult` with status `"validation_error"`, and log at ERROR with `[ORDER.MGMT]` domain tag. No NaN/Inf value SHALL propagate into the risk gate or order construction path.

---

### Requirement 13: Package Structure and Exports

**User Story:** As the system architect, I want the `src/execution/` package created with proper `__init__.py` exports, so that downstream features can import execution components cleanly.

#### Acceptance Criteria

1. THE Feature SHALL create `src/execution/__init__.py` with an alphabetically sorted `__all__` list exporting all public names.
2. THE Feature SHALL create `src/execution/execution.py` containing `ExecutionManager`, `VirtualLedger`, `VirtualPosition`, and `OrderResult`.
3. THE Feature SHALL create `src/execution/risk.py` containing `RiskGate`, `GateResult`, and `BracketPolicy`.
4. THE `src/execution/` package SHALL NOT import from `src/backtest/` (cross-contamination prevention per `architecture.md` §4).
5. THE `src/execution/` package SHALL import from `src/gateway/` (one-way dependency: execution → gateway).
6. THE `src/execution/` package SHALL import from `src/core/` and `src/strategy/` (per the permitted dependency DAG).

---

## Non-Functional Requirements

### NFR-1: Test Coverage

THE live order path (signal intake → risk gate → order construction → audit write → gateway submission → fill processing) SHALL achieve 100% line coverage via `pytest-cov` as mandated by `tech_constraints.md` §5.

### NFR-2: Error Handling

THE Execution_Manager and Risk_Gate SHALL NOT catch bare `except Exception` in any code path. All exception handlers SHALL specify concrete exception types.

### NFR-3: Logging

THE Feature SHALL use `logging.getLogger(__name__)` in every module with the `[ORDER.MGMT]` domain tag for all log messages per `product_requirements.md` §3.

### NFR-4: Performance

THE 10-gate risk evaluation SHALL complete within 1ms for the common accept path (no database I/O in the accept path — audit write happens after gate acceptance). THE synchronous write-ahead INSERT (Req 4.2) adds ~50μs per order in WAL mode with `synchronous=NORMAL`. This is a mandatory safety cost per `execution_live.md` §6 and is excluded from the 1ms gate evaluation budget. Total signal-to-submission latency (gates + audit write + gateway call) SHALL not exceed 5ms under normal conditions.

### NFR-5: Dual-Process Isolation

THE Feature SHALL parameterize the `audit.sqlite` path via `LiveContext.audit_db_path` to support simultaneous live and paper processes with separate databases per `architecture.md` §1.

### NFR-6: Cross-Platform

THE Feature SHALL use `pathlib.Path` for all file path construction and `os.getenv()` or `python-dotenv` for environment-specific paths. No hardcoded OS paths.

---

## Edge Cases & Failure Modes

### EC-1: Signal for Unknown Strategy
IF `submit_signal()` is called with a `strategy_name` not registered in the virtual ledger, THEN THE Execution_Manager SHALL auto-create a FLAT position entry, log at WARNING with `[ORDER.MGMT]` domain tag including the unknown strategy_name, and proceed normally.

### EC-2: Audit DB Write Failure
IF the synchronous `INSERT` to `order_audit` fails (disk full, SQLite locked), THEN THE Execution_Manager SHALL NOT call `placeOrder()` — the order is abandoned. Log CRITICAL and notify operator.

### EC-3: Gateway Disconnected During Submission
IF `gateway.place_order()` raises `IBKRConnectionError`, THEN THE Execution_Manager SHALL update the audit row to `status='SUBMIT_FAILED'` and log ERROR. The burned order ID is safe.

### EC-4: Fill Callback for Unknown Order
IF an `order_status` callback arrives with a `perm_id` not in the local audit table, THEN THE Execution_Manager SHALL log WARNING and store the event for reconciliation (Feature 4.6).

### EC-5: Duplicate Fill Callback
IF an `order_status` callback arrives with the same `perm_id` and identical fill quantities as a previously processed callback, THEN THE Execution_Manager SHALL skip the update (idempotent).

### EC-6: Rapid Signal Bursts
IF multiple signals arrive for the same strategy+symbol within a single event loop tick, THE Execution_Manager SHALL process them sequentially. The second signal's delta computation uses the virtual position updated by the first.

### EC-7: Kill Switch During Order Submission
IF the kill switch activates between audit write and `placeOrder()`, THE Execution_Manager SHALL check the event flag after the audit write and abort the submission if set, updating the audit row to `status='ABORTED_KILL_SWITCH'`.

### EC-8: Rate Limiter Backpressure
IF the gateway's internal `rate_limiter.acquire()` blocks for an extended period, the execution manager has no direct visibility into this delay — the latency is absorbed inside `gateway.place_order()`. Gate 10's advisory check (`pending_count >= threshold`) provides early warning of backpressure. The execution manager SHALL log the Gate 10 WARNING when detected but SHALL NOT implement a timeout on the gateway call itself. If the gateway hangs indefinitely, the kill switch mechanism (Feature 5.4) is the recovery path.

### EC-9: Bracket Child Rejection
IF the parent order is accepted but a bracket child is rejected by IBKR, THE Execution_Manager SHALL log the rejection and update the audit row. The parent order remains on the exchange — manual intervention may be needed. Log CRITICAL.

### EC-10: Zero-Quantity After Truncation
IF Gate 5 truncation reduces the order quantity to zero (e.g., static cap is smaller than minimum lot), THE Risk_Gate SHALL reject the order with reason `"truncated_to_zero"`.

### EC-11: Expiry Monitor After Process Restart
IF the process restarts while a `time_bound` expiry monitor is active, THE expiry monitor state is lost. Feature 4.6 (Boot Reconciliation) handles stale orders on restart. Feature 4.4 does not persist expiry timers.

### EC-12: NaN/Inf in Signal Metadata Prices
IF `signal.metadata.stop_loss_price` or `signal.metadata.take_profit_price` passes Pydantic validation (both are `float > 0`) but `to_execution_decimal()` raises `PrecisionError` during Decimal conversion (e.g., subnormal float), THEN THE Execution_Manager SHALL catch the error at the bracket construction boundary, return an `OrderResult` with status `"validation_error"`, and log at ERROR. The order SHALL NOT be submitted.

### EC-13: Concurrent liquidate_all During Normal Signal Processing
IF `liquidate_all()` is invoked while `submit_signal()` is in progress (between audit write and gateway call), THE Execution_Manager SHALL use a `_liquidation_in_progress` flag to prevent new `submit_signal()` calls from proceeding past the kill switch check (Gate 1). Orders already past Gate 1 but not yet submitted SHALL check the flag before `gateway.place_order()` and abort if set, updating the audit row to `status='ABORTED_KILL_SWITCH'`.

---

## Acceptance Criteria (Property-Based)

### P-1: Gate Ordering Invariant
FOR ALL signals, risk gates SHALL be evaluated in strict order 1–10. If gate N rejects, gates N+1 through 10 SHALL NOT be evaluated.

### P-2: Write-Ahead Guarantee
FOR ALL submitted orders, the `order_audit` INSERT SHALL be committed to disk BEFORE `gateway.place_order()` is called. No exception path SHALL bypass this sequence.

### P-3: Decimal Consistency
FOR ALL monetary values flowing through the execution path (PnL, position value, capital checks, price comparisons), the computation SHALL use `decimal.Decimal` exclusively. No `float` arithmetic SHALL appear in the money path.

### P-4: Virtual Ledger Fill-Only Updates
FOR ALL virtual ledger state changes, the trigger SHALL be a confirmed fill callback (status "Filled" or partial fill quantity > 0). No other event SHALL mutate virtual positions.

### P-5: Bracket Atomicity
FOR ALL bracket orders where `bracket_policy == MANDATORY`, exactly 3 consecutive order IDs SHALL be allocated, and all 3 orders (parent + SL + TP) SHALL be written to audit before any `placeOrder()` call.

### P-6: Kill Switch Supremacy
WHILE `kill_switch_active` is set, zero orders SHALL be submitted to the gateway, regardless of signal validity or gate evaluation state.

### P-7: Idempotent Fill Processing
FOR ALL fill callbacks, processing the same callback twice SHALL produce identical virtual ledger state (no double-counting).

### P-8: Rejection Completeness
FOR ALL rejected orders (risk gate or IBKR rejection), exactly one audit row SHALL exist with the rejection reason, AND exactly one JSON log line SHALL be written.

### P-9: Signal Freshness Permanence
FOR ALL signals that exceed their freshness window, the signal SHALL be discarded. No mechanism SHALL queue, retry, or re-evaluate a stale signal.

### P-10: Cross-Contamination Isolation
THE `src/execution/` package SHALL NOT import any name from `src/backtest/`. This SHALL be verifiable by `import-linter`.

### P-11: Input Validation Completeness
FOR ALL calls to `submit_signal()`, every parameter SHALL be validated before the signal enters the risk gate pipeline. Invalid `strategy_name`, `contract`, `last_price`, `bar_close_time`, or `timeframe` SHALL result in an immediate `"validation_error"` return with no side effects on the virtual ledger or audit table.

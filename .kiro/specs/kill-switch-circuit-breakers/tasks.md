# Implementation Plan: Kill Switch & Circuit Breakers (Feature 5.4)

## Overview

Layered implementation of the system's emergency safety mechanisms: the global kill switch (KS-01–KS-05), the daily circuit breaker, and gap scenario handling. Layer 0 converts `gap_scenario_action` from `str` to `Literal["flatten_and_halt", "alert_only"]` in `RiskConfig`, adds `sec_type: str = "STK"` to the `VirtualPosition` frozen dataclass, and extends `VirtualLedger.on_fill()` to accept and propagate `sec_type` from the fill context into each `VirtualPosition` instance. Layer 1 extends `StatePersistence` with two new `_VALID_EVENT_TYPES` entries (`"kill_switch_activation"`, `"daily_circuit_breaker_activation"`), an idempotent HWM column migration on `session_state`, `persist_hwm()`/`load_hwm()` methods for cross-session high-water mark persistence, and a `sec_type` column migration on `strategy_positions` so rehydrated positions carry the correct asset type for emergency liquidation collars. Layer 2 adds the `DrawdownMonitor` protocol, `KillSwitchTrigger` protocol, and `CircuitBreakerState` frozen dataclass to `src/execution/risk.py`. Layer 3 implements `LockfileTrigger` (500ms lockfile poller) and `TickBasedEquityProvider` (Decimal equity from VirtualLedger). Layer 4 implements `DailyCircuitBreaker` — the independent session-scoped halt state machine with bracket-preserving order cancellation and RTH reset. Layer 5 adds `_build_emergency_order()` to `ExecutionManager` for per-asset collar logic (STK→MKT PRT, FUT→LMT 1%, OPT→LMT 2%, CASH→MKT PRT) and modifies `liquidate_all()` to build real ibapi Contract objects. Layer 6 implements `KillSwitchMonitor` core — constructor validation, `_evaluate_drawdown()` with HWM monotonicity and gap scenario detection, and `run()` with concurrent trigger tasks plus periodic evaluation via asyncio. Layer 7 implements the atomic liquidation protocol `_activate()` (6-step sequence with per-step timeouts), `_create_lockfile()` (atomic via temp + os.replace), incident journal writing, risk event audit, and Telegram alerting. Layer 8 wires `KillSwitchMonitor` into `live.py::_run_gateway()` after boot reconciliation and before dispatcher start, adds `__all__` exports, and runs integration tests. Layer 9 is the final verification pass — full test suite, ruff, lint-imports, and 100% coverage on kill switch code paths. Property-based tests (Hypothesis) validate all 18 correctness properties from the design document (P1–P18, including P17 dual-channel audit and P18 non-blocking notification).

## Tasks

- [x] 1. Layer 0 — Leaf config changes and VirtualPosition extension (no internal dependencies)
  - [x] 1.1 Convert `gap_scenario_action` from `str` to `Literal["flatten_and_halt", "alert_only"]` in `RiskConfig`
    - In `src/core/config.py`, change the `gap_scenario_action` field on `RiskConfig` from `gap_scenario_action: str = "flatten_and_halt"` to `gap_scenario_action: Literal["flatten_and_halt", "alert_only"] = "flatten_and_halt"`. Add `Literal` to the `typing` imports if not already present.
    - Pydantic strict validation ensures any config YAML value not in this literal set raises `ValidationError` at startup before any socket is opened.
    - _Requirements: 11.3, 11.5_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (leaf config model)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add `sec_type: str = "STK"` field to `VirtualPosition` frozen dataclass
    - In `src/execution/execution.py`, add `sec_type: str = "STK"` as a new field on the `VirtualPosition` frozen dataclass, placed after `close_reason`. Default `"STK"` ensures backward compatibility — all existing positions without an explicit `sec_type` are treated as equities.
    - This field is populated from the ibapi `Contract.secType` when fills are processed. Used by `_build_emergency_order()` (Layer 5) to determine emergency order type and collar width.
    - _Requirements: 13.1, 13.3_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: None (extends existing frozen dataclass)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Low

  - [x] 1.4 Add `sec_type: str` parameter to `VirtualLedger.on_fill()` and propagate to `VirtualPosition`
    - In `src/execution/execution.py`, add `sec_type: str = "STK"` keyword parameter to the `on_fill()` method signature (after `close_reason`).
    - In the `VirtualPosition` construction inside `on_fill()` (around line 399), pass `sec_type=sec_type` to the `VirtualPosition` constructor. This ensures every position carries the asset type from the fill.
    - Also pass `sec_type` through the auto-create FLAT entry path (line ~345) — when auto-creating a default FLAT position for an unknown strategy+symbol, use the provided `sec_type`.
    - In `ExecutionManager.on_order_status()` (the fill callback handler), when calling `self._ledger.on_fill(...)`, resolve `sec_type` from the original order's Contract stored in the order audit or submission context. If `sec_type` is not available (legacy orders, test scenarios), default to `"STK"` with a WARNING log — but the system should ALWAYS have the contract info at fill time since it was part of the original `placeOrder()` call.
    - The `sec_type` should be resolved from the ibapi Contract used during order submission. The `ExecutionManager` already has access to the contract during `submit_signal()` — it builds the ibapi Contract for `placeOrder()`. To propagate it to the fill handler, store `sec_type` alongside the `order_id` in the order audit row or in an in-memory `dict[int, str]` mapping `order_id → sec_type`. On fill callback, look up the `sec_type` by `order_id`.
    - _Requirements: 13.1, 13.3_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 1.2 must be complete (sec_type field exists on VirtualPosition)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Medium

  - [x]* 1.3 Write unit tests for Literal validation and VirtualPosition sec_type field
    - Test `RiskConfig` accepts `gap_scenario_action="flatten_and_halt"` (default) and `="alert_only"`.
    - Test `RiskConfig` rejects `gap_scenario_action="invalid_value"` with `ValidationError`.
    - Test `RiskConfig` rejects `gap_scenario_action=""` with `ValidationError`.
    - Test `VirtualPosition` default `sec_type` is `"STK"` when not provided.
    - Test `VirtualPosition` accepts explicit `sec_type="FUT"`, `"OPT"`, `"CASH"`.
    - Test `VirtualPosition` is frozen — assignment to `sec_type` raises `FrozenInstanceError`.
    - Test `on_fill()` with `sec_type="FUT"`: verify the returned `VirtualPosition.sec_type == "FUT"`.
    - Test `on_fill()` with `sec_type="OPT"`: verify the returned `VirtualPosition.sec_type == "OPT"`.
    - Test `on_fill()` with default (no sec_type arg): verify `VirtualPosition.sec_type == "STK"`.
    - _Requirements: 11.3, 13.1_
    - **Files Modified**: `tests/unit/core/test_config.py`, `tests/unit/execution/test_virtual_ledger.py`
    - **Dependencies**: Tasks 1.1, 1.2, 1.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_config.py tests/unit/execution/test_virtual_ledger.py -v -k "gap_scenario or sec_type"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/core/config.py src/execution/execution.py` (zero violations), `pytest tests/unit/core/test_config.py tests/unit/execution/test_virtual_ledger.py -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 3. Layer 1 — State persistence extensions (event types, HWM column, persist/load HWM)
  - [x] 3.1 Extend `_VALID_EVENT_TYPES` with kill switch and circuit breaker event types
    - In `src/execution/state.py`, add `"kill_switch_activation"` and `"daily_circuit_breaker_activation"` to the `_VALID_EVENT_TYPES` frozenset on `StatePersistence`. The resulting set is: `{"risk_gate_rejection", "ibkr_rejection", "drift_escalation", "kill_switch_activation", "daily_circuit_breaker_activation"}`.
    - These new event types are used by `KillSwitchMonitor` (Layer 7) when writing risk events with `strategy_name="*"` and `symbol="*"` (account-level events).
    - _Requirements: 9.4_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: None (extends existing frozenset)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x] 3.2 Add idempotent `_migrate_kill_switch_state()` migration for HWM column
    - In `src/execution/state.py`, add a private method `_migrate_kill_switch_state(self) -> None` following the existing `_migrate_session_state()` pattern. It runs: `ALTER TABLE session_state ADD COLUMN high_water_mark_equity TEXT;` wrapped in a `try/except sqlite3.OperationalError` to handle "duplicate column" silently (idempotent).
    - Call `self._migrate_kill_switch_state()` from `__aenter__()` after the existing migrations. The column stores a `decimal.Decimal` as its string representation. `NULL` until first HWM set.
    - _Requirements: 12.5_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: None (extends existing migration chain)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Add `persist_hwm()` and `load_hwm()` methods to `StatePersistence`
    - Implement `persist_hwm(self, hwm: Decimal) -> None`: `UPDATE session_state SET high_water_mark_equity = ? WHERE id = 1` with `str(hwm)`. Synchronous commit. On `sqlite3.Error`: log WARNING with `[ORDER.MGMT]`, do NOT raise — HWM is persisted best-effort for cross-restart recovery.
    - Implement `load_hwm(self) -> Decimal | None`: `SELECT high_water_mark_equity FROM session_state WHERE id = 1`. If column value is `None` or empty string, return `None`. Otherwise, return `Decimal(value)`. On any exception (invalid Decimal string, `sqlite3.Error`): log WARNING, return `None`.
    - _Requirements: 2.1, 12.4, 12.5_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 3.2 must be complete (HWM column exists)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x] 3.5 Add `sec_type` column to `strategy_positions` table and update persist/rehydrate
    - In `src/execution/state.py`, add idempotent migration `_migrate_sec_type_column(self) -> None` following the existing `_migrate_session_state()` pattern: `ALTER TABLE strategy_positions ADD COLUMN sec_type TEXT NOT NULL DEFAULT 'STK'`. Call from `__aenter__()` alongside the other migrations.
    - Update `persist_position(self, position: VirtualPosition) -> None` to include `sec_type` in the `INSERT OR REPLACE` statement. Map `position.sec_type` to the `sec_type` column.
    - Update `rehydrate_positions(self, ledger: VirtualLedger) -> int` to read `sec_type` from the SELECT query and pass it to the `VirtualPosition` constructor during rehydration. If the column value is NULL (pre-migration rows), default to `"STK"`.
    - Default `"STK"` for pre-existing rows is a backward-compatibility measure only — new positions will always have the actual sec_type from the fill path (Task 1.4).
    - _Requirements: 13.1, 13.3_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 3.2 must be complete (migration pattern established)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.4 Write unit tests for extended event types, HWM migration, and persist/load HWM
    - Test `write_risk_event(event_type="kill_switch_activation", ...)` succeeds without `ValueError`. Verify row inserted with correct event type.
    - Test `write_risk_event(event_type="daily_circuit_breaker_activation", ...)` succeeds. Verify row inserted.
    - Test that previously valid event types still work: `"risk_gate_rejection"`, `"ibkr_rejection"`, `"drift_escalation"`.
    - Test that invalid event types still raise `ValueError`.
    - Test HWM column migration is idempotent: run `__aenter__()` twice on the same database — no error on second run, column exists.
    - Test `persist_hwm(Decimal("105000.50"))` followed by `load_hwm()` returns `Decimal("105000.50")` — round-trip.
    - Test `load_hwm()` returns `None` when column is `NULL` (no HWM ever persisted).
    - Test `load_hwm()` returns `None` on invalid stored value (e.g., manually inserted corrupt string).
    - Test `persist_hwm()` on `sqlite3.Error`: WARNING logged, no exception raised.
    - Test `persist_position()` with `sec_type="FUT"` followed by `rehydrate_positions()` → rehydrated position has `sec_type="FUT"`.
    - Test `rehydrate_positions()` on pre-migration rows (no sec_type column) → defaults to `"STK"`.
    - Test `_migrate_sec_type_column()` is idempotent: run twice, no error.
    - Use `tmp_path` fixture for SQLite databases.
    - _Requirements: 9.4, 12.5, 13.1, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_state.py`
    - **Dependencies**: Tasks 3.1, 3.2, 3.3, 3.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py -v -k "kill_switch_activation or daily_circuit_breaker or hwm_migration or persist_hwm or load_hwm or sec_type"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/test_state.py -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 5. Layer 2 — Protocol definitions and CircuitBreakerState dataclass
  - [x] 5.1 Add `DrawdownMonitor` protocol, `KillSwitchTrigger` protocol, and `CircuitBreakerState` frozen dataclass to `src/execution/risk.py`
    - Add `DrawdownMonitor` as a `typing.Protocol` with a single async method: `async def get_equity(self) -> Decimal`. Docstring per design.md §1.
    - Add `KillSwitchTrigger` as a `typing.Protocol` with a single async method: `async def wait_for_trigger(self) -> None`. Docstring per design.md §2.
    - Add `CircuitBreakerState` as a `@dataclass(frozen=True)` with fields: `session_start_equity: Decimal`, `daily_loss_limit: Decimal`, `triggered: bool = False`, `triggered_at: datetime | None = None`. This is internal state (not a Pydantic trust boundary).
    - Add necessary imports: `from typing import Protocol`, `from decimal import Decimal`, `from dataclasses import dataclass`, `from datetime import datetime`.
    - _Requirements: 3.1, 3.5, 5.5, 6.1, 6.5_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: None (leaf definitions)
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: Low

  - [x]* 5.2 Write unit tests for CircuitBreakerState and protocol structural subtyping
    - Test `CircuitBreakerState` is frozen: assignment raises `FrozenInstanceError`.
    - Test `CircuitBreakerState` default values: `triggered=False`, `triggered_at=None`.
    - Test `CircuitBreakerState` with explicit values: construct with all fields.
    - Test `DrawdownMonitor` structural subtyping: create a minimal class implementing `async def get_equity(self) -> Decimal` — verify it satisfies the protocol via `isinstance()` check with `runtime_checkable` or simply by passing to a typed function.
    - Test `KillSwitchTrigger` structural subtyping: create a minimal class implementing `async def wait_for_trigger(self) -> None` — verify it satisfies the protocol.
    - _Requirements: 3.5, 5.5, 6.5_
    - **Files Modified**: `tests/unit/execution/test_kill_switch.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch.py -v -k "circuit_breaker_state or protocol"`
    - **Estimated Complexity**: Low

- [x] 6. Verify Layer 2
  - Ensure all checks pass: `ruff check src/execution/risk.py` (zero violations), `pytest tests/unit/execution/test_kill_switch.py -x --tb=short` (zero regressions).

- [x] 7. Layer 3 — LockfileTrigger and TickBasedEquityProvider (concrete protocol implementations)
  - [x] 7.1 Implement `LockfileTrigger` class in `src/execution/risk.py`
    - Implement `LockfileTrigger.__init__(self, lockfile_path: Path) -> None`: store `self._lockfile_path` as `pathlib.Path`.
    - Implement `async def wait_for_trigger(self) -> None`: loop with `await asyncio.sleep(0.5)` that checks `self._lockfile_path.exists()` on each iteration. Return immediately when lockfile detected. Detection latency is at most 1 second (two poll cycles).
    - _Requirements: 6.3_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Task 5.1 must be complete (protocol defined)
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: Low

  - [x] 7.2 Implement `TickBasedEquityProvider` class in `src/execution/risk.py`
    - Implement `TickBasedEquityProvider.__init__(self, ledger: VirtualLedger, initial_equity: Decimal) -> None`: store `self._ledger` and `self._initial_equity`. Both are `Decimal`.
    - Implement `async def get_equity(self) -> Decimal`: compute equity = `initial_equity + sum(pos.quantity * pos.avg_entry_price + pos.unrealized_pnl) for all open positions + sum(pos.realized_pnl) for all positions`. All arithmetic uses `decimal.Decimal`. Returns the total mark-to-market equity.
    - Iterate `self._ledger.get_all_positions()` — returns `dict[str, dict[str, VirtualPosition]]`. Sum across all strategies and symbols.
    - _Requirements: 3.1, 3.2_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Task 5.1 must be complete (protocol defined)
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: Low

  - [x]* 7.3 Write unit tests for LockfileTrigger
    - Test `wait_for_trigger()` returns when lockfile is created during polling (use `asyncio.create_task` + create file after 100ms delay).
    - Test `wait_for_trigger()` does not return when lockfile is absent (run with `asyncio.wait_for` timeout=1.5s — should raise `TimeoutError`).
    - Test lockfile path derivation: construct with `Path(".kiro/KILLSWITCH_PAPER")`, verify `_lockfile_path` matches.
    - Test poll interval: measure time between lockfile creation and trigger return — should be ≤1 second.
    - Use `tmp_path` fixture for lockfile directory.
    - _Requirements: 6.3, NFR-1_
    - **Files Modified**: `tests/unit/execution/test_kill_switch.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch.py -v -k "lockfile_trigger"`
    - **Estimated Complexity**: Medium

  - [x]* 7.4 Write unit tests for TickBasedEquityProvider
    - Test empty ledger: `get_equity()` returns `initial_equity` (no positions).
    - Test with one LONG position: equity includes `pos.quantity * pos.avg_entry_price + pos.unrealized_pnl + pos.realized_pnl + initial_equity`.
    - Test with one SHORT position (negative quantity): verify arithmetic is correct.
    - Test with multiple positions across strategies: equity is sum of all.
    - Test Decimal-only arithmetic: verify no `float` or `numpy.float64` appears in the computation chain by inspecting return type.
    - _Requirements: 3.1, 3.2, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_kill_switch.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch.py -v -k "tick_based_equity"`
    - **Estimated Complexity**: Medium

  - [x]* 7.5 Write property tests — P3 (Decimal-only arithmetic), P12 (lockfile dual-process isolation)
    - **Property 3: Decimal-only arithmetic chain** — for any set of `VirtualPosition` instances and any `initial_equity` (Decimal), every intermediate and final value in `TickBasedEquityProvider.get_equity()` SHALL be `decimal.Decimal`. Generate random positions and initial equity via Hypothesis. Call `get_equity()`. Assert return type is `Decimal`.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 3: Decimal-only arithmetic chain`
    - **Validates: Requirements 2.5**
    - **Property 12: Dual-process lockfile isolation** — for any `(mode_a, mode_b)` pair where mode_a ≠ mode_b, the lockfile path derived from mode_a SHALL differ from the path derived from mode_b. Generate mode pairs via Hypothesis from `{"LIVE", "PAPER"}`. Assert `Path(".kiro/KILLSWITCH_{mode_a}") != Path(".kiro/KILLSWITCH_{mode_b}")`.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 12: Dual-process lockfile isolation`
    - **Validates: Requirements 8.1, 8.6**
    - _Requirements: 2.5, 8.1, 8.6_
    - **Files Modified**: `tests/unit/execution/test_kill_switch_properties.py`
    - **Dependencies**: Tasks 7.1, 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch_properties.py -v -k "property_3 or property_12"`
    - **Estimated Complexity**: Medium

- [x] 8. Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/risk.py` (zero violations), `pytest tests/unit/execution/test_kill_switch.py tests/unit/execution/test_kill_switch_properties.py -x --tb=short` (zero regressions).

- [x] 9. Layer 4 — DailyCircuitBreaker (independent state machine)
  - [x] 9.1 Implement `DailyCircuitBreaker` class in `src/execution/risk.py`
    - Implement `DailyCircuitBreaker.__init__(self, config: SystemConfig, gateway: object, state_persistence: StatePersistence, notifier: object | None = None) -> None`: extract `daily_loss_limit_usd` from config (convert to Decimal via `to_execution_decimal()`). Store gateway, state_persistence, notifier. Initialize `self._state: CircuitBreakerState | None = None`, `self._daily_halt_active: bool = False`, `self._last_reset_date: date | None = None`.
    - Implement `is_halted` property → `bool`: return `self._daily_halt_active`.
    - Implement `state` property → `CircuitBreakerState | None`: return `self._state`.
    - Implement `evaluate(self, current_equity: Decimal) -> bool`:
      - If `self._state is None`: capture `session_start_equity = current_equity`, create `CircuitBreakerState`. Return `False`.
      - If `self._daily_halt_active`: return `False` (already halted).
      - Compute `loss = self._state.session_start_equity - current_equity` using Decimal.
      - If `loss >= self._state.daily_loss_limit`: trigger daily halt sequence. Return `True`.
      - Otherwise return `False`.
    - Implement `try_session_reset(self, current_equity: Decimal, now_utc: datetime) -> None`: convert `now_utc` to US/Eastern. If time is at or after 09:30 and `self._last_reset_date` differs from today's date in US/Eastern → reset: clear `_daily_halt_active`, set `_state = None` (next `evaluate()` captures fresh session_start_equity), update `_last_reset_date`.
    - Implement `async def _cancel_non_bracket_orders(self) -> None`: query `order_audit` for orders with `status IN ('SUBMITTED', 'PARTIAL_FILL') AND parent_id IS NULL`. For each, call `gateway.cancel_order(order_id)`. Orders with `parent_id IS NOT NULL` (bracket children) are preserved. If gateway not CONNECTED, skip cancellation with WARNING log.
    - All Decimal arithmetic — no float intermediate values.
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Tasks 5.1 (protocols/dataclass), 1.1 (config) must be complete
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: High

  - [x]* 9.2 Write unit tests for DailyCircuitBreaker
    - Test session-start equity capture: first `evaluate()` captures equity, returns `False`.
    - Test loss threshold breach: equity drops below session-start by more than `daily_loss_limit_usd` → returns `True`, `is_halted` becomes `True`.
    - Test already halted: second `evaluate()` after halt → returns `False` (idempotent).
    - Test below threshold: loss less than limit → returns `False`, `is_halted` stays `False`.
    - Test bracket-preserving cancel: mock gateway + order_audit query returning orders with mixed `parent_id`. Verify only NULL parent_id orders are cancelled; non-NULL preserved.
    - Test session reset at RTH open (09:30 ET): call `try_session_reset()` with time at 09:30 ET → state clears, next `evaluate()` captures new session-start equity.
    - Test no reset before 09:30 ET: call `try_session_reset()` at 09:29 ET → state unchanged.
    - Test no double-reset on same day: call `try_session_reset()` twice at 09:30 ET same day → only first resets.
    - Test gateway disconnected: `_cancel_non_bracket_orders()` skips cancellation, logs WARNING, halt flag still set.
    - Test `state` property returns `CircuitBreakerState` after initialization.
    - Test mid-session process start (EC-9): when the first `evaluate()` call occurs at 14:00 ET (mid-session), verify `session_start_equity` is captured from that call's equity immediately, not deferred to next 09:30.
    - Use mock gateway and mock state_persistence.
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.7, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_kill_switch.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch.py -v -k "daily_circuit_breaker"`
    - **Estimated Complexity**: High

  - [x]* 9.3 Write property tests — P5 (session reset), P6 (bracket preservation), P4 (independent state machines)
    - **Property 5: Session reset clears daily state** — for any `CircuitBreakerState` (triggered or not), calling `try_session_reset()` at RTH open boundary SHALL produce a new state where `triggered=False` and `session_start_equity` equals the current equity. Previous session's state has no effect.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 5: Session reset clears daily state`
    - **Validates: Requirements 5.1, 5.4**
    - **Property 6: Bracket preservation on daily halt** — for any set of working orders (mixed `parent_id` NULL and non-NULL), the set of cancelled orders SHALL NOT include any order whose `parent_id` is non-null. Generate random order sets via Hypothesis with varying parent_id patterns. Mock gateway cancel. Assert only NULL-parent orders are cancelled.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 6: Bracket preservation on daily halt`
    - **Validates: Requirements 5.3**
    - **Property 4: Independent state machines** — for any combination of `(daily_breaker_triggered, kill_switch_triggered)`, the two state machines produce the correct composite outcome: daily-only halts new signals, kill-switch-only triggers full liquidation, both → full liquidation. Generate boolean combinations via Hypothesis. Assert correct composite behavior.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 4: Independent state machines`
    - **Validates: Requirements 2.4, 5.6**
    - _Requirements: 2.4, 5.1, 5.3, 5.4, 5.6_
    - **Files Modified**: `tests/unit/execution/test_kill_switch_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch_properties.py -v -k "property_4 or property_5 or property_6"`
    - **Estimated Complexity**: High

- [x] 10. Verify Layer 4
  - Ensure all checks pass: `ruff check src/execution/risk.py` (zero violations), `pytest tests/unit/execution/test_kill_switch.py tests/unit/execution/test_kill_switch_properties.py -x --tb=short` (zero regressions).

- [x] 11. Layer 5 — Per-asset emergency order construction (modify liquidate_all)
  - [x] 11.1 Add `_build_emergency_order()` to `ExecutionManager` in `src/execution/execution.py`
    - Add a new private method `_build_emergency_order(self, pos: VirtualPosition, action: str, qty: Decimal) -> tuple[Any, Any]` that returns `(ibapi_contract, ibapi_order)`.
    - Read `pos.sec_type` to determine order type and collar width:
      - `"STK"`: order type `"MKT PRT"`. No limit price needed.
      - `"FUT"`: order type `"LMT"`. Collar = 1.0%. For SELL: `limit_price = reference_price * Decimal("0.99")`. For BUY: `limit_price = reference_price * Decimal("1.01")`.
      - `"OPT"`: order type `"LMT"`. Collar = 2.0%. For SELL: `reference_price * Decimal("0.98")`. For BUY: `reference_price * Decimal("1.02")`.
      - `"CASH"`: order type `"MKT PRT"`. No limit price needed.
      - Unknown `sec_type`: default to `"LMT"` at 1.0% collar + log WARNING with `[ORDER.MGMT]` identifying the unrecognized type.
    - `reference_price = pos.avg_entry_price` (fallback when no live MtM available).
    - Build a real ibapi `Contract` from `pos.symbol` + `pos.sec_type`: set `contract.symbol`, `contract.secType`, `contract.exchange = "SMART"`, `contract.currency = "USD"`.
    - Build ibapi `Order` with: `action`, `totalQuantity = float(qty)`, `orderType`, `tif = "GTC"`, `transmit = True`. Set `lmtPrice = float(limit_price)` for LMT orders.
    - Log every emergency order at CRITICAL with `[ORDER.MGMT]` including order type, collar price (or "N/A"), quantity, symbol, sec_type, action.
    - _Requirements: 13.1, 13.2, 13.3, 13.4_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Tasks 1.2, 1.4 must be complete (sec_type field exists on VirtualPosition and is propagated through on_fill)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Medium

  - [x] 11.2 Modify `liquidate_all()` to use `_build_emergency_order()` and build real ibapi Contracts
    - Replace the inline emergency order construction in `liquidate_all()` (currently hardcodes `MKT PRT` and passes `ibapi_contract = None`) with a call to `self._build_emergency_order(pos, action, qty)`.
    - Pass the returned `(contract, order)` to `self._gateway.place_emergency_order(order_id, contract, order)` — replacing the `None` contract.
    - Keep the existing write-ahead audit row, 5-second timeout budget, and error handling. The audit row's `order_type` field should now reflect the actual type returned by `_build_emergency_order()` (either `"MKT PRT"` or `"LMT"`).
    - _Requirements: 4.4, 4.5, 13.1_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Medium

  - [x]* 11.3 Write unit tests for `_build_emergency_order` and enhanced `liquidate_all`
    - Test STK position → MKT PRT order: verify `order.orderType == "MKT PRT"`, contract `secType == "STK"`.
    - Test FUT position → LMT order at 1% collar: SELL action → `lmtPrice = avg_entry_price * 0.99`. BUY action → `lmtPrice = avg_entry_price * 1.01`.
    - Test OPT position → LMT order at 2% collar: SELL → `* 0.98`, BUY → `* 1.02`.
    - Test CASH position → MKT PRT order.
    - Test unknown secType → LMT at 1% + WARNING log.
    - Test all orders have `tif = "GTC"`, `transmit = True`.
    - Test `contract.exchange == "SMART"`, `contract.currency == "USD"`.
    - Test `liquidate_all()` with mixed sec_type positions: mock ledger with STK, FUT, OPT positions. Verify each `place_emergency_order()` call receives the correct contract and order type.
    - Test `liquidate_all()` audit row reflects actual order_type (not hardcoded `"MKT PRT"`).
    - Test zero-quantity positions are skipped.
    - Use mock gateway.
    - _Requirements: 4.5, 13.1, 13.2, 13.4, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_execution.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_execution.py -v -k "emergency_order or liquidate_all"`
    - **Estimated Complexity**: High

  - [x]* 11.4 Write property test — P11 (per-asset collar correctness)
    - **Property 11: Per-asset collar correctness** — for any position with known sec_type in `{"STK", "FUT", "OPT", "CASH"}`, action in `{"BUY", "SELL"}`, and positive reference price, the emergency order's order_type and limit_price SHALL match the specified collar rules. For SELL: `limit_price = reference_price × (1 - collar_pct/100)`. For BUY: `limit_price = reference_price × (1 + collar_pct/100)`. MKT PRT orders have no limit_price.
    - Generate random (sec_type, action, avg_entry_price) tuples via Hypothesis. Call `_build_emergency_order()`. Assert order type and collar price match the expected formula.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 11: Per-asset collar correctness`
    - **Validates: Requirements 13.1, 13.2**
    - _Requirements: 13.1, 13.2_
    - **Files Modified**: `tests/unit/execution/test_kill_switch_properties.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch_properties.py -v -k "property_11"`
    - **Estimated Complexity**: Medium

- [x] 12. Verify Layer 5
  - Ensure all checks pass: `ruff check src/execution/execution.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short` (zero regressions).

- [x] 13. Layer 6 — KillSwitchMonitor core (orchestrator)
  - [x] 13.1 Implement `KillSwitchMonitor.__init__()` with validation and HWM initialization
    - Implement `KillSwitchMonitor.__init__(self, *, config, kill_switch_event, equity_provider, triggers, execution_manager, gateway, state_persistence, daily_circuit_breaker, notifier=None, initial_hwm=None, evaluation_interval_seconds=10.0)`:
      - Validate `triggers` is not empty → raise `ValueError("At least one KillSwitchTrigger is required")`.
      - Validate `evaluation_interval_seconds >= 1.0` → raise `ValueError` if below minimum.
      - Store all dependencies. Extract `kill_switch_max_drawdown_pct` from config, convert to Decimal via `to_execution_decimal()`.
      - Initialize `self._hwm: Decimal | None = initial_hwm`, `self._last_valid_equity: Decimal | None = None`, `self._consecutive_equity_failures: int = 0`, `self._first_rth_check_done: bool = False`.
      - If `config.ibkr.trading_mode == "live"` and `config.risk.gap_scenario_action == "alert_only"`: log WARNING with `[ORDER.MGMT]`: `"gap_scenario_action is 'alert_only' in live mode — operator must monitor gaps manually."`.
    - _Requirements: 1.5, 2.1, 6.1, 7.3, 11.4_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Tasks 5.1, 7.1, 7.2, 9.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: Medium

  - [x] 13.2 Implement `KillSwitchMonitor._evaluate_drawdown()` — HWM update, drawdown, gap scenario, daily breaker
    - Implement `async def _evaluate_drawdown(self, current_equity: Decimal) -> None`:
      - Step 1: Update HWM if `current_equity > self._hwm` (or if `self._hwm is None`, set initial). Persist via `state_persistence.persist_hwm()`.
      - Step 2: If HWM is zero or negative, log WARNING `[ORDER.MGMT]` "invalid HWM", skip drawdown computation. Return.
      - Step 3: Compute `drawdown_pct = ((self._hwm - current_equity) / self._hwm) * Decimal("100")`. All Decimal.
      - Step 4: Gap scenario check — if `not self._first_rth_check_done`: set `self._first_rth_check_done = True`. If `drawdown_pct >= threshold` and `config.risk.gap_scenario_action == "flatten_and_halt"`: activate kill switch immediately (zero grace). If `"alert_only"`: log CRITICAL + send alert, do NOT activate.
      - Step 5: Non-gap check — if `drawdown_pct >= threshold`: activate kill switch via `self._activate(trigger_source="drawdown_breach")`.
      - Step 6: Delegate to `self._daily_circuit_breaker.try_session_reset(current_equity, now_utc)` then `self._daily_circuit_breaker.evaluate(current_equity)`.
    - _Requirements: 2.1, 2.2, 2.5, 2.6, 7.1, 7.2, 7.4_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: High

  - [x] 13.3 Implement `KillSwitchMonitor.run()` — concurrent triggers + periodic evaluation loop
    - Implement `async def run(self) -> None`:
      - Start all trigger tasks concurrently. Each trigger runs in its own `asyncio.Task`.
      - Start periodic drawdown evaluation loop: `while not self._kill_switch_event.is_set()`: call `equity_provider.get_equity()`, validate result (non-negative, finite Decimal), call `_evaluate_drawdown()` if valid, `await asyncio.sleep(self._evaluation_interval_seconds)`.
      - On invalid equity (NaN, Inf, negative, exception): log WARNING, increment `self._consecutive_equity_failures`, retain `self._last_valid_equity`. After 10 consecutive failures: escalate to ERROR log.
      - Wait for ANY trigger to fire (use `asyncio.wait` with `FIRST_COMPLETED` on trigger tasks + evaluation task). First trigger that returns → call `_activate()`.
      - If a trigger raises an exception: log ERROR `[SYSTEM.CORE]`, cancel that trigger's task, continue monitoring remaining triggers. Single trigger failure does NOT activate kill switch.
    - Implement `is_active` property → `bool`: return `self._kill_switch_event.is_set()`.
    - Implement `high_water_mark` property → `Decimal | None`: return `self._hwm`.
    - _Requirements: 1.1, 2.6, 3.4, 6.2, 6.5_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Task 13.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: High

  - [x]* 13.4 Write unit tests for `_evaluate_drawdown()`
    - Test HWM update: equity exceeds current HWM → HWM updated, `persist_hwm()` called.
    - Test HWM unchanged: equity below HWM → HWM not updated.
    - Test HWM initial set: `_hwm is None`, first equity sets HWM.
    - Test drawdown percentage computation: HWM=100000, equity=95000 → drawdown_pct=5.0.
    - Test threshold breach triggers activation: drawdown_pct >= configured max → `_activate()` called (mock it).
    - Test below threshold: drawdown_pct < max → no activation.
    - Test HWM zero guard: HWM=0 → WARNING logged, computation skipped, no activation.
    - Test gap scenario first-RTH check with `flatten_and_halt`: breach on first check → immediate activation.
    - Test gap scenario `alert_only`: breach on first check → CRITICAL log, NO activation, NO event set.
    - Test daily breaker delegation: verify `try_session_reset()` and `evaluate()` called.
    - Use mock equity provider, mock gateway, mock state_persistence.
    - _Requirements: 2.1, 2.2, 7.1, 7.2, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_kill_switch.py`
    - **Dependencies**: Tasks 13.1, 13.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch.py -v -k "evaluate_drawdown"`
    - **Estimated Complexity**: High

  - [x]* 13.5 Write unit tests for `run()` — trigger handling and evaluation loop
    - Test trigger fires → activation: mock trigger that returns immediately. Verify `_activate()` called.
    - Test drawdown breach → activation: mock equity provider that returns breach-level equity. Verify activation.
    - Test multiple triggers (idempotent): two triggers fire simultaneously. Verify `asyncio.Event.set()` called once, `_activate()` called once.
    - Test trigger exception handling: mock trigger that raises `RuntimeError`. Verify ERROR logged, trigger task cancelled, other triggers continue, kill switch NOT activated by the exception.
    - Test invalid equity handling: mock `get_equity()` to return `Decimal("NaN")`. Verify WARNING logged, evaluation skipped, `_last_valid_equity` retained.
    - Test invalid equity — exception from provider: mock `get_equity()` to raise `RuntimeError`. Verify WARNING logged, evaluation skipped.
    - Test 10 consecutive equity failures escalation: verify ERROR log on 10th failure.
    - Test `is_active` property: `False` before activation, `True` after.
    - Test `high_water_mark` property: `None` before first equity, value after update.
    - _Requirements: 1.1, 3.4, 6.2, 6.5, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_kill_switch.py`
    - **Dependencies**: Task 13.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch.py -v -k "run_trigger or run_drawdown or run_multiple or run_exception"`
    - **Estimated Complexity**: High

  - [x]* 13.6 Write property tests — P1 (monotonic flag), P2 (HWM monotonicity), P13 (invalid equity isolation), P14 (zero grace period)
    - **Property 1: Monotonic kill switch flag** — once `kill_switch_event.is_set()` returns `True`, every subsequent call returns `True`. Generate random sequences of set/check calls. Assert monotonicity.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 1: Monotonic kill switch flag`
    - **Validates: Requirements 1.1, 1.2**
    - **Property 2: HWM monotonicity** — for any sequence of equity updates, the HWM SHALL only increase or stay unchanged. Generate random equity sequences via Hypothesis. Feed to `_evaluate_drawdown()`. Assert HWM never decreases.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 2: HWM monotonicity`
    - **Validates: Requirements 2.1, 2.4**
    - **Property 13: Invalid equity isolation** — for any `get_equity()` call returning invalid value or exception, HWM unchanged, no breach triggered, no crash. Generate invalid equities (NaN, negative, Inf) via Hypothesis. Assert HWM unchanged, no activation.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 13: Invalid equity isolation`
    - **Validates: Requirements 3.4**
    - **Property 14: Zero grace period for gap scenario** — for any first-RTH equity update where drawdown exceeds threshold and gap_scenario_action=="flatten_and_halt", activation occurs with zero additional equity samples. Assert single evaluation → activation.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 14: Zero grace period for gap scenario`
    - **Validates: Requirements 7.1**
    - _Requirements: 1.1, 1.2, 2.1, 2.4, 3.4, 7.1_
    - **Files Modified**: `tests/unit/execution/test_kill_switch_properties.py`
    - **Dependencies**: Tasks 13.1, 13.2, 13.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch_properties.py -v -k "property_1 or property_2 or property_13 or property_14"`
    - **Estimated Complexity**: High

- [x] 14. Verify Layer 6
  - Ensure all checks pass: `ruff check src/execution/risk.py` (zero violations), `pytest tests/unit/execution/test_kill_switch.py tests/unit/execution/test_kill_switch_properties.py -x --tb=short` (zero regressions).

- [x] 15. Layer 7 — Atomic liquidation protocol, lockfile, incidents, alerting
  - [x] 15.1 Implement `KillSwitchMonitor._activate(trigger_source)` — the 6-step atomic liquidation protocol
    - Implement `async def _activate(self, trigger_source: str) -> None`:
      - **Step 1**: `self._kill_switch_event.set()`. No timeout — synchronous in-memory call.
      - **Step 2**: Global cancel. Wrap `self._gateway.request_emergency_global_cancel()` in `asyncio.wait_for(timeout=1.0)`. On timeout or exception: log CRITICAL, proceed to Step 3.
      - **Step 3**: Emergency orders. Wrap `self._execution_manager.liquidate_all()` in `asyncio.wait_for(timeout=2.0)`. On timeout or exception: log CRITICAL, proceed to Step 4.
      - **Step 4**: Persist state + incident journal. Wrap in `asyncio.wait_for(timeout=0.5)`. Call `self._write_kill_switch_incident(...)` and `self._state_persistence.write_risk_event(strategy_name="*", symbol="*", event_type="kill_switch_activation", reason=..., severity="CRITICAL")`. On timeout or exception: log CRITICAL, proceed to Step 5.
      - **Step 5**: Telegram alert. Wrap in `asyncio.wait_for(timeout=0.5)`. Call notifier if not None with bypass_cooldown=True. On timeout, exception, or notifier is None: log (WARNING if failure, no log if None), proceed to Step 6.
      - **Step 6**: Create lockfile + `sys.exit(1)`. Wrap in `asyncio.wait_for(timeout=0.5)`. Call `self._create_lockfile()`. Call `sys.exit(1)`.
    - If gateway not CONNECTED at activation: skip Steps 2 and 3 with CRITICAL log "Gateway not connected — emergency orders skipped, operator must manage positions via TWS." Execute Steps 1, 4, 5, 6.
    - Each step failure does NOT prevent subsequent steps. Protocol always reaches Step 6.
    - _Requirements: 4.1, 4.2, 4.3, 4.6, 4.7, 4.8_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Tasks 13.1, 11.2 must be complete (liquidate_all enhanced, monitor core built)
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: High

  - [x] 15.2 Implement `_create_lockfile()` — atomic lockfile creation via temp + os.replace()
    - Implement `def _create_lockfile(self) -> None`:
      - Derive lockfile path: `Path(".kiro") / f"KILLSWITCH_{self._config.ibkr.trading_mode.upper()}"`.
      - Ensure `.kiro/` directory exists: `lockfile_path.parent.mkdir(parents=True, exist_ok=True)`.
      - Write to a temp file in the same directory (suffix `.tmp`), then `os.replace(temp_path, lockfile_path)` for atomic creation.
      - The lockfile is zero bytes — `temp_path.write_bytes(b"")`.
      - On any `OSError`: log CRITICAL with `[SYSTEM.CORE]` including the OS error message and attempted path. Do NOT raise — in-memory event already set, `sys.exit(1)` proceeds regardless.
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Task 15.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: Low

  - [x] 15.3 Implement `_write_kill_switch_incident()` and `_write_daily_breaker_incident()`
    - Implement `def _write_kill_switch_incident(self, *, trigger_source, hwm_equity, current_equity, drawdown_pct, positions) -> None`: write standalone JSON to `logs/incidents/` following the existing `StatePersistence._write_incident()` filename pattern (`{ISO-timestamp-with-colons-replaced-by-hyphens}_{event_type}.json`). Include: timestamp, event_type `"kill_switch_activation"`, trigger_source, hwm_equity (str-encoded Decimal), current_equity, drawdown_pct, positions list, config snapshot. Create `incidents/` directory via `Path.mkdir(parents=True, exist_ok=True)`.
    - Implement `def _write_daily_breaker_incident(self, *, session_start_equity, current_equity, loss_amount) -> None`: same pattern with event_type `"daily_circuit_breaker_activation"`, session-start equity, current equity, loss amount, daily_loss_limit_usd.
    - Both methods catch `(OSError, TypeError, ValueError)` and log CRITICAL — never raise. Best-effort secondary operations.
    - _Requirements: 9.1, 9.2, 9.3, 9.5_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Task 15.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: Medium

  - [x] 15.4 Wire risk event writes and daily breaker incident into DailyCircuitBreaker halt sequence
    - In `DailyCircuitBreaker.evaluate()`, when daily halt triggers: call `self._state_persistence.write_risk_event(strategy_name="*", symbol="*", event_type="daily_circuit_breaker_activation", reason=..., severity="WARNING")`. Write daily breaker incident file via a method on `KillSwitchMonitor` (passed as callback or called from the monitor's evaluation cycle). Send HIGH-priority Telegram alert via notifier (if available, subject to 60s cooldown).
    - _Requirements: 5.3, 9.2, 10.2_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Tasks 9.1, 15.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: Medium

  - [x]* 15.5 Write unit tests for `_activate()` — full protocol and step fault tolerance
    - Test happy path: all 6 steps succeed. Verify: event set, global cancel called, liquidate_all called, incident file written, risk event written, notifier called, lockfile created, `sys.exit(1)` called.
    - Test Step 2 timeout: mock `request_emergency_global_cancel()` to hang. Verify CRITICAL logged, proceeds to Step 3 (liquidate_all still called).
    - Test Step 3 gateway error: mock `liquidate_all()` to raise `IBKRConnectionError`. Verify CRITICAL logged, proceeds to Step 4.
    - Test gateway not CONNECTED: verify Steps 2-3 skipped, Steps 1, 4, 5, 6 still execute.
    - Test Step 4 failure (incident write fails): verify CRITICAL logged, proceeds to Step 5.
    - Test Step 5 failure (notifier timeout): verify WARNING logged, proceeds to Step 6.
    - Test notifier is None: Step 5 skipped silently.
    - Test ALL steps fail: verify protocol still reaches `sys.exit(1)`.
    - Use `pytest.raises(SystemExit)` to catch `sys.exit(1)`.
    - _Requirements: 4.1, 4.2, 4.3, 4.6, 4.7, NFR-1, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_kill_switch.py`
    - **Dependencies**: Task 15.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch.py -v -k "activate"`
    - **Estimated Complexity**: High

  - [x]* 15.6 Write unit tests for `_create_lockfile()`, incident writers, and Telegram alerting
    - Test lockfile creation: verify zero-byte file created at correct path.
    - Test lockfile idempotent: create twice → no error, file still exists.
    - Test lockfile creation failure: mock `os.replace` to raise `OSError`. Verify CRITICAL logged, no exception raised.
    - Test lockfile path derivation: mode `"paper"` → `.kiro/KILLSWITCH_PAPER`, mode `"live"` → `.kiro/KILLSWITCH_LIVE`.
    - Test kill switch incident: verify JSON file in `logs/incidents/` with correct schema (timestamp, event_type, trigger_source, hwm_equity, current_equity, drawdown_pct, positions, config).
    - Test daily breaker incident: verify JSON file with correct schema.
    - Test incident write failure: mock `Path.write_text` to raise `OSError`. Verify CRITICAL logged, no exception raised.
    - Test Telegram alert with notifier: mock notifier, verify called with correct content and bypass_cooldown=True for kill switch.
    - Test Telegram alert timeout: mock notifier to hang. Verify WARNING logged, protocol continues.
    - Use `tmp_path` fixture.
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 9.1, 9.2, 9.5, 10.1, 10.4, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_kill_switch.py`
    - **Dependencies**: Tasks 15.2, 15.3, 15.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch.py -v -k "lockfile or incident or telegram"`
    - **Estimated Complexity**: High

  - [x]* 15.7 Write property tests — P10 (step fault tolerance), P8 (one order per position), P9 (no post-activation orders), P15 (permanent incidents), P7 (any-trigger activation), P17 (dual-channel audit), P18 (non-blocking notification)
    - **Property 10: Step fault tolerance** — for any kill switch activation, failure or timeout of any single step (2 through 5) SHALL NOT prevent execution of subsequent steps. Generate random step failure patterns via Hypothesis (each step independently succeeds/fails/times out). Assert protocol always reaches Step 6.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 10: Step fault tolerance`
    - **Validates: Requirements 4.2, 4.3**
    - **Property 8: Exactly one emergency order per open position** — for any set of non-zero positions from VirtualLedger, the number of emergency orders submitted SHALL equal the number of non-zero positions. Generate random position sets. Assert order count equals position count.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 8: Exactly one order per position`
    - **Validates: Requirements 4.5**
    - **Property 9: No post-activation orders** — after `kill_switch_event.is_set()` returns True, all order submissions (except emergency liquidation) SHALL be rejected. Generate random post-activation submission attempts. Assert all rejected.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 9: No post-activation orders`
    - **Validates: Requirements 4.8**
    - **Property 15: Permanent incident records** — for any incident files written by kill switch or circuit breaker, no code path deletes, renames, or overwrites them. Write N incidents. Assert all N files still exist after any subsequent operation.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 15: Permanent incident records`
    - **Validates: Requirements 9.3**
    - **Property 7: Any-trigger activation** — for any single registered trigger that fires, the kill switch SHALL activate. Generate random trigger sets (1 to 5) via Hypothesis, fire exactly one. Assert activation occurs.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 7: Any-trigger activation`
    - **Validates: Requirements 6.1, 6.2**
    - **Property 17: Dual-channel audit** — for all kill switch activations where both the filesystem and SQLite are accessible, exactly two audit artifacts SHALL be produced: one JSON incident file in `incidents/` AND one row in the `risk_events` table. Failure of either channel SHALL not prevent the other from being attempted. Generate random activation scenarios. Assert both artifacts exist after activation.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 17: Dual-channel audit`
    - **Validates: Requirements 9.4, 9.5**
    - **Property 18: Non-blocking notification** — for all kill switch activations, the elapsed time between initiating the Telegram alert step and proceeding to the next protocol step SHALL NOT exceed 500 milliseconds, regardless of network conditions or notifier behavior. Mock notifier with configurable delay. Measure elapsed time. Assert ≤ 500ms.
    - Tag test: `# Feature: kill-switch-circuit-breakers, Property 18: Non-blocking notification`
    - **Validates: Requirements 10.4**
    - _Requirements: 4.2, 4.3, 4.5, 4.8, 6.1, 6.2, 9.3, 9.4, 9.5, 10.4_
    - **Files Modified**: `tests/unit/execution/test_kill_switch_properties.py`
    - **Dependencies**: Tasks 15.1, 15.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch_properties.py -v -k "property_7 or property_8 or property_9 or property_10 or property_15 or property_17 or property_18"`
    - **Estimated Complexity**: High

- [x] 16. Verify Layer 7
  - Ensure all checks pass: `ruff check src/execution/risk.py` (zero violations), `pytest tests/unit/execution/test_kill_switch.py tests/unit/execution/test_kill_switch_properties.py -x --tb=short` (zero regressions), ask the user if questions arise.

- [x] 17. Layer 8 — live.py wiring, __all__ exports, integration tests
  - [x] 17.1 Wire `KillSwitchMonitor` into `live.py::_run_gateway()` after boot reconciliation
    - In `live.py::_run_gateway()`, after `recon_result` success check and before `await state_persistence.start_heartbeat()`:
      - Import `KillSwitchMonitor`, `DailyCircuitBreaker`, `LockfileTrigger`, `TickBasedEquityProvider` from `src.execution.risk`.
      - Import `to_execution_decimal` from `src.core.precision`.
      - Load persisted HWM: call `state_persistence.load_hwm()`. If result is not `None` and > 0, use it. Otherwise `None`.
      - Create `TickBasedEquityProvider(ledger=ledger, initial_equity=to_execution_decimal(100_000.0))`. Note: initial equity is a placeholder — will be sourced from config or account query in a future feature.
      - Create `LockfileTrigger(lockfile_path=Path(".kiro") / f"KILLSWITCH_{config.ibkr.trading_mode.upper()}")`.
      - Create `DailyCircuitBreaker(config=config, gateway=gateway, state_persistence=state_persistence, notifier=context.notifier)`.
      - Create `KillSwitchMonitor(config=config, kill_switch_event=kill_switch_event, equity_provider=equity_provider, triggers=[lockfile_trigger], execution_manager=execution_manager, gateway=gateway, state_persistence=state_persistence, daily_circuit_breaker=daily_breaker, notifier=context.notifier, initial_hwm=initial_hwm)`.
      - Start monitor as background task: `monitor_task = asyncio.create_task(kill_switch_monitor.run())`.
      - Place monitor task creation AFTER boot reconciliation and BEFORE dispatcher start.
    - _Requirements: 12.1, 12.2, 12.3, 12.4_
    - **Files Modified**: `live.py`
    - **Dependencies**: All Layer 0-7 tasks must be complete
    - **Testing Criteria**: `ruff check live.py`
    - **Estimated Complexity**: Medium

  - [x] 17.2 Add gap_scenario_action WARNING log in `KillSwitchMonitor.__init__()`
    - This is already included in Task 13.1. This task is a verification step: confirm the WARNING is logged when `config.ibkr.trading_mode == "live"` and `config.risk.gap_scenario_action == "alert_only"`. No additional code change required.
    - _Requirements: 7.3, 11.4_
    - **Files Modified**: None (verification only)
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch.py -v -k "alert_only_warning"`
    - **Estimated Complexity**: Low

  - [x]* 17.3 Write integration tests (mocked boundary) — full boot sequence with kill switch
    - Test full boot sequence: create LiveContext mock, gateway mock, StatePersistence mock. Wire KillSwitchMonitor after reconciliation. Verify monitor task is running. Cancel after short delay. Verify clean teardown.
    - Test drawdown evaluation fires: mock equity provider to return decreasing equity. Verify `_evaluate_drawdown()` is called periodically.
    - Test lockfile trigger detection: create lockfile in `tmp_path` during test. Verify monitor activates → `sys.exit(1)` via `pytest.raises(SystemExit)`.
    - Test persisted HWM loading: pre-populate session_state with HWM. Verify KillSwitchMonitor initializes with that HWM value.
    - Test no HWM persisted (first run): verify KillSwitchMonitor initializes with `initial_hwm=None`, first equity becomes HWM.
    - Use mock gateway, mock equity provider, real asyncio event loop.
    - _Requirements: 12.1, 12.2, 12.3, 12.4, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_kill_switch_integration.py`
    - **Dependencies**: Task 17.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch_integration.py -v`
    - **Estimated Complexity**: High

  - [x] 17.4 Update `src/execution/risk.py` module-level `__all__` and `src/execution/__init__.py` exports
    - Add module-level `__all__` to `src/execution/risk.py` if not present. Include all new public names: `"BracketPolicy"`, `"CapitalReservationChecker"`, `"CircuitBreakerState"`, `"DailyCircuitBreaker"`, `"DrawdownMonitor"`, `"GateResult"`, `"KillSwitchMonitor"`, `"KillSwitchTrigger"`, `"LockfileTrigger"`, `"RTHChecker"`, `"RiskGate"`, `"TickBasedEquityProvider"`. Alphabetically sorted.
    - Add the new public names to `src/execution/__init__.py` `__all__` in alphabetical order if they will be imported as `from src.execution import X` by external consumers (at minimum: `KillSwitchMonitor`, `DailyCircuitBreaker`, `LockfileTrigger`, `TickBasedEquityProvider`, `DrawdownMonitor`, `KillSwitchTrigger`, `CircuitBreakerState`).
    - Run `lint-imports` to verify all import-linter contracts pass.
    - _Requirements: NFR-2_
    - **Files Modified**: `src/execution/risk.py`, `src/execution/__init__.py`
    - **Dependencies**: All new classes must be implemented
    - **Testing Criteria**: `ruff check src/execution/risk.py src/execution/__init__.py && lint-imports`
    - **Estimated Complexity**: Low

- [x] 18. Verify Layer 8
  - Ensure all checks pass: `ruff check src/execution/ live.py` (zero violations), `ruff format --check src/execution/ live.py` (all formatted), `lint-imports` (all contracts pass), `pytest tests/unit/execution/ -x --tb=short` (zero regressions).

- [x] 19. Layer 9 — Final verification and full coverage check
  - [x] 19.1 Run full project test suite
    - `pytest tests/ -x --tb=short` — zero regressions from existing tests across the entire project.
    - _Requirements: NFR-2_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: Zero failures
    - **Estimated Complexity**: Low

  - [x] 19.2 Run ruff lint and format checks
    - `ruff check src/execution/risk.py src/execution/execution.py src/execution/state.py src/core/config.py live.py` — zero violations.
    - `ruff format --check src/execution/ src/core/config.py live.py` — all formatted.
    - _Requirements: NFR-2_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: Zero violations
    - **Estimated Complexity**: Low

  - [x] 19.3 Run lint-imports
    - `lint-imports` — all import-linter contracts pass. No cross-contamination between `src/execution/` and `src/backtest/`.
    - _Requirements: NFR-2_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: All contracts pass
    - **Estimated Complexity**: Low

  - [x] 19.4 Verify 100% line coverage on kill switch code paths
    - `pytest --cov=src/execution/risk --cov-report=term-missing tests/unit/execution/ -x` — verify 100% line coverage on the kill switch and circuit breaker classes added by this feature.
    - Per `tech_constraints.md` §5: the live order path (gateway → execution → risk → order) requires 100% coverage.
    - _Requirements: NFR-2_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: 100% line coverage on new code in `src/execution/risk.py`
    - **Estimated Complexity**: Low

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints (tasks 2, 4, 6, 8, 10, 12, 14, 16, 18) ensure incremental validation between layers
- Property tests validate all 18 correctness properties from the design document: P1-P18 (including P17 dual-channel audit and P18 non-blocking notification)
- Unit tests validate specific examples and edge cases
- All tests use `tmp_path` fixtures for lockfiles, incident directories, and SQLite databases — no test writes to the project's `.kiro/` or `data/` directories
- `VirtualPosition.sec_type` (Layer 0) must exist before `_build_emergency_order()` can use it (Layer 5)
- `_VALID_EVENT_TYPES` extension (Layer 1) must be done before KillSwitchMonitor can write risk events (Layer 7)
- HWM column migration (Layer 1) must exist before `persist_hwm()`/`load_hwm()` can operate (Layer 1) and before `live.py` can load persisted HWM (Layer 8)
- The `DailyCircuitBreaker` (Layer 4) is independent from `KillSwitchMonitor` — they share no mutable state. Both can be tested in isolation.
- `liquidate_all()` modification (Layer 5) replaces the hardcoded `MKT PRT` + `ibapi_contract = None` with per-asset collar logic — backward-compatible since existing positions default to `sec_type="STK"` which still produces `MKT PRT`
- `_activate()` uses `pytest.raises(SystemExit)` in tests to catch `sys.exit(1)` — the test must verify steps execute before the exit
- The `TickBasedEquityProvider` initial equity is a placeholder (`100_000.0`) — will be sourced from config or account query in a future feature
- Gateway connection state is checked via `gateway._connection_state` (existing public-ish attribute on `IBKRGateway`) — if not CONNECTED, emergency order steps are skipped with CRITICAL log
- `VirtualLedger.on_fill()` must accept `sec_type` (Layer 0, Task 1.4) before `ExecutionManager` can propagate it from orders (Layer 5). `StatePersistence` must persist `sec_type` (Layer 1, Task 3.5) so rehydrated positions carry the correct asset type for emergency liquidation collars.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["1.3", "1.4", "3.1", "3.2", "5.1"] },
    { "id": 2, "tasks": ["3.3", "3.4", "3.5", "5.2"] },
    { "id": 3, "tasks": ["7.1", "7.2", "9.1"] },
    { "id": 4, "tasks": ["7.3", "7.4", "7.5", "9.2", "9.3", "11.1"] },
    { "id": 5, "tasks": ["11.2", "13.1"] },
    { "id": 6, "tasks": ["11.3", "11.4", "13.2"] },
    { "id": 7, "tasks": ["13.3"] },
    { "id": 8, "tasks": ["13.4", "13.5", "13.6", "15.1"] },
    { "id": 9, "tasks": ["15.2", "15.3", "15.4"] },
    { "id": 10, "tasks": ["15.5", "15.6", "15.7"] },
    { "id": 11, "tasks": ["17.1", "17.4"] },
    { "id": 12, "tasks": ["17.2", "17.3"] },
    { "id": 13, "tasks": ["19.1", "19.2", "19.3", "19.4"] }
  ]
}
```

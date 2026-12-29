# Implementation Plan: Graceful Shutdown (Feature 5.5)

## Overview

Layered implementation of the system's orderly teardown mechanism: pause mode (SD-01), full shutdown (SD-02), dashboard/CLI triggers (SD-03), startup recovery via reconciliation (SD-04), and timestamped state snapshots (SD-05). Layer 0 extends `ShutdownConfig` in `src/core/config.py` with five new per-phase timeout fields plus a `total_budget_seconds` ceiling and a `model_validator` that rejects configs where the phase sum exceeds the total budget, and extends `_VALID_EVENT_TYPES` in `StatePersistence` with `"graceful_shutdown"` and `"graceful_pause"`, and adds the `shutdown_snapshots` DDL to the `_init_audit_db()` audit.sqlite initialization block. Layer 1 adds the `write_shutdown_snapshot()` public method to `StatePersistence` — a dual-write to both `audit.sqlite` and `logs/incidents/` with independent error handling so failure of one write does not prevent the other. Layer 2 adds the `shutdown_event: asyncio.Event | None` constructor parameter to `ExecutionManager` and inserts a guard at the top of `submit_signal()` that rejects signals with `status="validation_error"` and `rejection_reason="shutdown_in_progress"` when the event is set. Layer 3 is the main deliverable — creates `src/execution/shutdown.py` with the `ShutdownManager` class implementing: constructor with full DI (15 keyword-only parameters), `initiate(mode)` with validation and idempotency, `_run_pause()` for pause-mode teardown (strategy transitions, entry order cancellation, HWM persist, incident record), `_run_full_shutdown()` with four-phase sequence (signal halt + order handling → state persistence → gateway disconnect → final cleanup) each wrapped in `asyncio.wait_for()` with effective timeouts capped by the cumulative budget, `resume()` with gateway/kill-switch precondition checks and atomic re-validation, `register_signal_handlers()` with `sys.platform == "win32"` platform detection, and `_build_snapshot()` for constructing the state snapshot dict with `Decimal` → `str` serialization. Layer 4 wires `ShutdownManager` into `live.py`: replaces the current `sys.exit(0)` signal handler with an `asyncio.Event`-based pattern, creates the `ShutdownManager` before the dispatcher, and chains `run_teardown()` after dispatcher exit with `sys.exit(exit_code)`. Layer 5 adds `ShutdownManager` to `src/execution/__init__.py` `__all__`, runs the full test suite, ruff, lint-imports, and verifies coverage on shutdown code paths. Property-based tests (Hypothesis) validate all 15 correctness properties from the design document (P1–P15).

## Tasks

- [x] 1. Layer 0 — Leaf config extensions, event types, and audit DDL (no internal dependencies)
  - [x] 1.1 Extend `ShutdownConfig` in `src/core/config.py` with per-phase timeout fields, total budget, and model_validator
    - In `src/core/config.py`, locate the `ShutdownConfig` class (line ~402). It currently has two fields: `mode: Literal["pause", "full"] = "full"` and `leave_orders_on_exchange: bool = True`.
    - Add five new fields after `leave_orders_on_exchange`:
      - `phase1_timeout_seconds: int = Field(default=10, gt=0)`
      - `phase2_timeout_seconds: int = Field(default=10, gt=0)`
      - `phase3_timeout_seconds: int = Field(default=5, gt=0)`
      - `phase4_timeout_seconds: int = Field(default=5, gt=0)`
      - `total_budget_seconds: int = Field(default=30, gt=0)`
    - Add `from pydantic import Field, model_validator` to imports if not already present (verify existing imports first — `Field` is already imported globally).
    - Add a `@model_validator(mode="after")` method `_validate_phase_sum` that computes `phase1 + phase2 + phase3 + phase4` and raises `ValueError` if the sum exceeds `total_budget_seconds`. Return `self` on success. The exact error message: `f"Sum of phase timeouts ({phase_sum}s) exceeds total_budget_seconds ({self.total_budget_seconds}s)"`.
    - The `model_config = {"frozen": True}` is already set — the validator runs at construction time before the model freezes.
    - _Requirements: 13.3, 13.4_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (leaf config model)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Extend `_VALID_EVENT_TYPES` in `StatePersistence` with shutdown event types
    - In `src/execution/state.py`, locate the `_VALID_EVENT_TYPES` class variable on `StatePersistence` (line ~1820). It currently contains: `{"risk_gate_rejection", "ibkr_rejection", "drift_escalation", "kill_switch_activation", "daily_circuit_breaker_activation"}`.
    - Add `"graceful_shutdown"` and `"graceful_pause"` to the frozenset. The resulting set is: `{"risk_gate_rejection", "ibkr_rejection", "drift_escalation", "kill_switch_activation", "daily_circuit_breaker_activation", "graceful_shutdown", "graceful_pause"}`.
    - These new event types are used by `ShutdownManager` (Layer 3) when writing risk events with `strategy_name="*"` and `symbol="*"` (system-level events).
    - _Requirements: 12.7_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: None (extends existing frozenset)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x] 1.3 Add `shutdown_snapshots` DDL to `StatePersistence._init_audit_db()` in audit.sqlite init block
    - In `src/execution/state.py`, define a module-level constant `_DDL_SHUTDOWN_SNAPSHOTS` near the existing `_DDL_STRATEGY_TRANSITIONS` and `_DDL_DRIFT_EVALUATIONS` constants:
      ```
      _DDL_SHUTDOWN_SNAPSHOTS = """
      CREATE TABLE IF NOT EXISTS shutdown_snapshots (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          snapshot_json TEXT NOT NULL,
          shutdown_mode TEXT NOT NULL,
          trigger_source TEXT NOT NULL,
          created_at TEXT NOT NULL
      );
      """
      ```
    - In `_init_audit_db()` (line ~625), add `audit_conn.execute(_DDL_SHUTDOWN_SNAPSHOTS)` after the existing `audit_conn.execute(_DDL_DRIFT_EVALUATIONS_INDEX)` line and before `audit_conn.commit()`.
    - _Requirements: 5.2_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: None (DDL addition to existing init block)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x]* 1.4 Write unit tests for ShutdownConfig validation (Property 14)
    - Test default construction: `ShutdownConfig()` succeeds with defaults (10+10+5+5=30 ≤ 30).
    - Test valid custom values: `ShutdownConfig(phase1_timeout_seconds=5, phase2_timeout_seconds=5, phase3_timeout_seconds=5, phase4_timeout_seconds=5, total_budget_seconds=20)` succeeds.
    - Test phase sum exceeds total: `ShutdownConfig(phase1_timeout_seconds=10, phase2_timeout_seconds=10, phase3_timeout_seconds=10, phase4_timeout_seconds=10, total_budget_seconds=30)` raises `ValidationError` (sum=40 > 30).
    - Test boundary: phase sum equals total exactly (30 ≤ 30) → succeeds.
    - Test zero field rejected: `phase1_timeout_seconds=0` raises `ValidationError` (gt=0 constraint).
    - Test negative field rejected: `total_budget_seconds=-1` raises `ValidationError`.
    - Test `mode` validation: `ShutdownConfig(mode="invalid")` raises `ValidationError`.
    - Test `mode` accepts both valid values: `"pause"` and `"full"`.
    - Test frozen model: assignment to `phase1_timeout_seconds` after construction raises error.
    - **Property 14: ShutdownConfig Phase Sum Validation** — for any combination of `(p1, p2, p3, p4, total)` where `p1+p2+p3+p4 > total`, constructing `ShutdownConfig` SHALL raise `ValidationError`. Generate random timeout combos via Hypothesis `st.integers(1, 30)` for each phase and `st.integers(1, 120)` for total. Filter to cases where sum exceeds total. Assert `ValidationError` raised.
    - Tag test: `# Feature: graceful-shutdown, Property 14: ShutdownConfig Phase Sum Validation`
    - **Validates: Requirements 13.3, 13.4**
    - _Requirements: 13.3, 13.4_
    - **Files Modified**: `tests/unit/execution/test_shutdown_config.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_shutdown_config.py -v`
    - **Estimated Complexity**: Medium

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/core/config.py src/execution/state.py` (zero violations), `pytest tests/unit/core/test_config.py tests/unit/execution/test_shutdown_config.py -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 3. Layer 1 — StatePersistence extension: write_shutdown_snapshot() public method
  - [x] 3.1 Add `write_shutdown_snapshot()` public method to `StatePersistence`
    - In `src/execution/state.py`, add a new public method `write_shutdown_snapshot(self, snapshot_data: dict[str, object], mode: str, trigger_source: str) -> None` after the existing `write_risk_event()` method.
    - The method performs two independent writes. Failure of one does NOT prevent the other from being attempted:
    - **Write 1 — audit.sqlite → shutdown_snapshots table**: Open a NEW `sqlite3.connect(str(self._audit_db_path))` connection (not `self._conn` — audit DB is separate from live_state DB). Set `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL`. Execute `INSERT INTO shutdown_snapshots (snapshot_json, shutdown_mode, trigger_source, created_at) VALUES (?, ?, ?, ?)` with `json.dumps(snapshot_data, default=str)` for the JSON blob and `datetime.now(UTC).isoformat()` for `created_at`. `commit()`. Close the connection in a `finally` block. Wrap the entire write in `try/except (sqlite3.Error, OSError, TypeError, ValueError)` — on failure, log ERROR with `[SYSTEM.CORE]` domain tag: `"Failed to write shutdown snapshot to audit.sqlite: {exc}"`.
    - **Write 2 — logs/incidents/ → standalone JSON file**: Call `self._write_incident(event_type="shutdown_snapshot", details=snapshot_data)`. Wrap in `try/except (OSError, TypeError, ValueError)` — on failure, log WARNING with `[SYSTEM.CORE]` domain tag: `"Failed to write shutdown snapshot to incidents/: {exc}"`.
    - Check that `self._audit_enabled` and `self._audit_db_path is not None` before attempting Write 1. If audit is disabled, skip Write 1 silently but still attempt Write 2.
    - Add `import json` at the top of the method (or verify it's already a module-level import).
    - _Requirements: 5.1, 5.2, 5.3, 5.5, 5.6, 5.7_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 1.3 must be complete (shutdown_snapshots DDL exists)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.2 Write unit tests for write_shutdown_snapshot (Property 12: Snapshot Write Independence)
    - Test happy path: both audit.sqlite write and incident file write succeed. Verify row exists in `shutdown_snapshots` table. Verify JSON file exists in `logs/incidents/`.
    - Test audit DB failure: mock `sqlite3.connect` to raise `sqlite3.Error`. Verify ERROR logged, incident file still written successfully.
    - Test incident file failure: mock `_write_incident` to raise `OSError`. Verify WARNING logged, audit.sqlite row still written successfully.
    - Test both failures: both raise. Verify ERROR + WARNING logged, no exception propagated.
    - Test audit disabled: set `self._audit_enabled = False`. Verify Write 1 skipped, Write 2 still attempted.
    - Test snapshot_json serialization: pass a dict with `Decimal` values. Verify `json.dumps(data, default=str)` produces string representations (not float).
    - Test `shutdown_mode` and `trigger_source` columns stored correctly.
    - Test `created_at` is a valid ISO-8601 UTC timestamp.
    - **Property 12: Snapshot Write Independence** — for any snapshot dict and any combination of (audit_write_fails, incident_write_fails) booleans, the OTHER write SHALL still be attempted. Generate random snapshot dicts and failure combinations via Hypothesis. Assert each write is attempted independently.
    - Tag test: `# Feature: graceful-shutdown, Property 12: Snapshot Write Independence`
    - **Validates: Requirements 5.5**
    - Use `tmp_path` fixture for SQLite databases and log directories.
    - _Requirements: 5.2, 5.3, 5.5, 5.6, 5.7_
    - **Files Modified**: `tests/unit/execution/test_state_snapshot.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state_snapshot.py -v`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/test_state_snapshot.py tests/unit/execution/test_state.py -x --tb=short` (zero regressions).

- [x] 5. Layer 2 — ExecutionManager shutdown guard (single constructor + method change)
  - [x] 5.1 Add `shutdown_event` parameter to `ExecutionManager.__init__()` and guard in `submit_signal()`
    - In `src/execution/execution.py`, modify `ExecutionManager.__init__()` (line ~619) to accept a new keyword parameter `shutdown_event: asyncio.Event | None = None` after the existing `ledger` parameter. Store it as `self._shutdown_event: asyncio.Event | None = shutdown_event`.
    - In `submit_signal()` (line ~816), insert the shutdown guard as the VERY FIRST check — before Step 1 (strategy name validation). The guard:
      ```python
      if self._shutdown_event is not None and self._shutdown_event.is_set():
          reason = "shutdown_in_progress"
          logger.info(
              "Signal rejected: %s for strategy=%s symbol=%s",
              reason, strategy_name, getattr(contract, "symbol", "?"),
              extra=_DOMAIN,
          )
          return OrderResult(status="validation_error", rejection_reason=reason)
      ```
    - This follows the same pattern as the existing `kill_switch_event` parameter — consistent, immutable after construction, testable via DI.
    - _Requirements: 7.5_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: None (modifies existing class)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Low

  - [x]* 5.2 Write unit tests for ExecutionManager shutdown guard (Property 9)
    - Test shutdown event not set: `submit_signal()` proceeds past the guard to Step 1 validation (signal still processed normally).
    - Test shutdown event set: `submit_signal()` returns `OrderResult(status="validation_error", rejection_reason="shutdown_in_progress")` immediately without evaluating risk gates or constructing orders.
    - Test shutdown event is None (backward compatible): `submit_signal()` proceeds normally.
    - Test rejection is logged at INFO with `[ORDER.MGMT]` domain tag.
    - Test that zero gateway calls are made when guard triggers (mock gateway, assert no `place_order` calls).
    - **Property 9: Shutdown Submission Guard** — for any signal submitted via `submit_signal()` while `shutdown_event.is_set()` is True, the result SHALL have `status="validation_error"` and `rejection_reason="shutdown_in_progress"`. Generate random strategy names and signal values via Hypothesis. Set event. Assert rejection.
    - Tag test: `# Feature: graceful-shutdown, Property 9: Shutdown Submission Guard`
    - **Validates: Requirements 7.5**
    - Use existing mock fixtures from `tests/unit/execution/test_execution.py`.
    - _Requirements: 7.5_
    - **Files Modified**: `tests/unit/execution/test_execution_shutdown_guard.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_execution_shutdown_guard.py -v`
    - **Estimated Complexity**: Medium

- [x] 6. Verify Layer 2
  - Ensure all checks pass: `ruff check src/execution/execution.py` (zero violations), `pytest tests/unit/execution/test_execution_shutdown_guard.py tests/unit/execution/test_execution.py -x --tb=short` (zero regressions).

- [x] 7. Layer 3 — ShutdownManager core class (the main deliverable)
  - [x] 7.1 Create `src/execution/shutdown.py` with `ShutdownManager` class — constructor, properties, `_resolve_mode()`, `_build_snapshot()`
    - Create new file `src/execution/shutdown.py`.
    - Module-level: `from __future__ import annotations`, standard library imports (`asyncio`, `hashlib`, `json`, `logging`, `signal`, `sys`, `time`), `from datetime import UTC, datetime`, `from decimal import Decimal`, `from pathlib import Path`, `from typing import Any`. Import `SystemConfig` from `src.core.config`. Set up `logger = logging.getLogger(__name__)` and `_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}`.
    - Implement `ShutdownManager.__init__(self, *, config, shutdown_event, kill_switch_event, gateway, state_persistence, ledger, execution_manager, kill_switch_monitor, capital_allocator, equity_provider, dispatcher_task, dispatcher=None, notifier=None, process_start_time=None, config_path=None)` with all 15 keyword-only parameters as specified in design.md. Store all dependencies as private attributes (`self._dispatcher = dispatcher`). Initialize tracking state: `self._shutdown_in_progress: bool = False`, `self._is_paused: bool = False`, `self._mode: str | None = None`, `self._trigger_source: str | None = None`, `self._signal_handlers_registered: bool = False`, `self._phase3_executed: bool = False`, `self._post_snapshot_fills: int = 0`.
    - Implement `shutdown_in_progress` property → `bool`: return `self._shutdown_in_progress`.
    - Implement `is_paused` property → `bool`: return `self._is_paused`.
    - Implement `mode` property → `str | None`: return `self._mode`.
    - Implement `_resolve_mode(self) -> str`: read `self._config.shutdown.mode`. If value is `"pause"` or `"full"`, return it. Otherwise (should never happen after Pydantic validation, but defensive), log WARNING with `[SYSTEM.CORE]` domain tag about invalid config value, default to `"full"`.
    - Implement `_build_snapshot(self, *, trigger_source: str) -> dict[str, object]`: Note: this method MUST be declared `async def` because `TickBasedEquityProvider.get_equity()` is `async def` (verified at `risk.py` line 307). The method must `await self._equity_provider.get_equity()` rather than calling it synchronously. Construct the snapshot dict per design.md Data Models section. Read strategy states from `state_persistence.get_all_states()`, positions from `ledger.get_all_positions()`, working orders from `state_persistence.get_cancellable_order_ids()`, equity from `await equity_provider.get_equity()` (async method — pure in-memory computation but declared async), HWM from `kill_switch_monitor._hwm` (private attribute, direct access per design.md), capital summaries from `capital_allocator.get_all_summaries()` if not None. Config hash: if `self._config_path` is not None, compute `hashlib.sha256(self._config_path.read_bytes()).hexdigest()`; if None, set `config_hash` to None in the snapshot. All `Decimal` values converted to `str` via `str(decimal_value)` — never `float()`. Wrap each data source call in `try/except` to handle `None` providers or failures gracefully — if a data source fails, store `None` for that field and log WARNING.
    - _Requirements: 1.1, 1.5, 1.6, 1.7, 5.1, 5.4, 9.1_
    - **Files Modified**: `src/execution/shutdown.py` (new)
    - **Dependencies**: Layers 0–2 must be complete
    - **Testing Criteria**: `ruff check src/execution/shutdown.py`
    - **Estimated Complexity**: High

  - [x] 7.2 Implement `initiate(mode)` with validation and idempotency
    - Implement `async def initiate(self, mode: str) -> None`:
    - Step 1: Validate `mode` — if not in `{"pause", "full"}`, raise `ValueError(f"Invalid shutdown mode: {mode!r}. Must be 'pause' or 'full'.")` WITHOUT setting the shutdown event.
    - Step 2: Check `kill_switch_event.is_set()` — if True, log WARNING `[SYSTEM.CORE]` "Kill switch already active — shutdown not initiated" and return immediately.
    - Step 3: Check idempotency — if `self._shutdown_in_progress` is True, log WARNING `[SYSTEM.CORE]` "Shutdown already in progress (mode={self._mode}), ignoring duplicate initiate()" and return.
    - Step 4: Set `self._mode = mode`, `self._trigger_source = "programmatic"`, `self._shutdown_in_progress = True`.
    - Step 5: Set `self._shutdown_event.set()` to signal the dispatcher and other consumers.
    - Log at INFO `[SYSTEM.CORE]` "Shutdown initiated: mode={mode}, trigger=programmatic".
    - _Requirements: 1.4, 1.5, 1.6, 4.5_
    - **Files Modified**: `src/execution/shutdown.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/shutdown.py`
    - **Estimated Complexity**: Low

  - [x] 7.3 Implement `_run_pause()` — strategy transitions, entry order cancellation, HWM persist, incident record
    - Implement `async def _run_pause(self) -> int`:
    - Step 1: Persist HWM first via `state_persistence.persist_hwm(kill_switch_monitor._hwm)` if HWM is not None.
    - Step 2: Transition strategies — call `state_persistence.get_all_states()`, iterate the dict. For each strategy where `current_state == "active"`, call `state_persistence.transition_state(name, "paused", reason="graceful_pause")`. Wrap each call in `try/except` for `StateTransitionError` (from `src.core.errors`) — log WARNING, skip that strategy, continue others. Skip strategies already in `"paused"`, `"isolated"`, `"flattened"`, or `"disabled"` state.
    - Step 3: Cancel entry orders — call `state_persistence.get_cancellable_order_ids()` which returns `list[int]` (orders with `parent_id IS NULL` and `status IN ('SUBMITTED', 'PARTIAL_FILL')`). For each order_id, call `await self._gateway.cancel_order(order_id)`. Wrap each call in `try/except IBKRConnectionError` — log WARNING with `[ORDER.MGMT]` including order_id, continue remaining. Log every cancellation at INFO with `[ORDER.MGMT]`.
    - Step 4: Write risk event — call `state_persistence.write_risk_event(strategy_name="*", symbol="*", event_type="graceful_pause", reason="Operator-initiated pause", severity="INFO")`.
    - Step 5: Write incident record — call `state_persistence._write_incident(event_type="graceful_pause", details={...})` with strategy states, cancelled order IDs, position summary, and HWM value.
    - Step 6: Send Telegram alert if notifier is not None — INFO severity, include trading mode and count of paused strategies.
    - Step 7: Set `self._is_paused = True`. Return exit code `0`.
    - _Requirements: 2.1, 2.4, 2.5, 2.6, 2.7, 2.8, 2.9, 2.10, 2.11, 12.6, 12.7_
    - **Files Modified**: `src/execution/shutdown.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/shutdown.py`
    - **Estimated Complexity**: High

  - [x] 7.4 Implement `_run_full_shutdown()` with four-phase sequence — `_phase1` through `_phase4`
    - Implement `async def _run_full_shutdown(self) -> int`:
    - Record `start_mono = time.monotonic()`. Track `phase_completion = {"phase1": False, "phase2": False, "phase3": False, "phase4": False}`.
    - For each phase (1–4): compute `effective_timeout = min(phase_ceiling, self._config.shutdown.total_budget_seconds - (time.monotonic() - start_mono))`. If `effective_timeout <= 0`, skip all remaining phases, log CRITICAL `[SYSTEM.CORE]` listing completed and skipped phases, return exit code `2`. Otherwise, wrap the phase method in `asyncio.wait_for(self._phaseN(), timeout=effective_timeout)`. On `asyncio.TimeoutError`, log WARNING `[SYSTEM.CORE]` with phase name and elapsed time, proceed to next phase. Mark phase complete on success.
    - **Phase 1 — `_phase1_signal_halt(self)`**: Log INFO "Phase 1: Signal Halt + Order Handling" with ceiling. (a) Update session phase: `state_persistence.update_phase("shutting_down")` — wrap in `try/except StateTransitionError` and fall back to the `"crashed"` special rule if the current phase doesn't allow `"shutting_down"` transition (EC-7). (b) Persist HWM. (c) Transition all strategies in `{"active", "isolated"}` to `"paused"` with reason `"graceful_shutdown"` (same filtering as `_run_pause` but includes `"isolated"` per Req 3.11). (d) Wait for dispatcher task completion (if not None): `await asyncio.wait_for(self._dispatcher_task, timeout=2.0)` catching `TimeoutError` and `CancelledError`. (e) Write risk event for `"graceful_shutdown"`. (f) Send Telegram alert (CRITICAL severity) if notifier not None. (g) Handle orders per `leave_orders_on_exchange` config: if False, query cancellable order IDs, call `gateway.request_global_cancel()`, then wait up to 5 seconds (within remaining phase budget) for cancel confirmations by polling the order audit table. If True, log working orders at INFO.
    - **Phase 2 — `_phase2_state_persistence(self)`**: Log INFO "Phase 2: State Persistence" with ceiling. (a) `await state_persistence.stop_heartbeat()` — final flush of all pending position data. (b) Build snapshot via `await _build_snapshot(trigger_source=self._trigger_source)`. (c) `state_persistence.write_shutdown_snapshot(snapshot, self._mode, self._trigger_source)`. (d) `state_persistence.create_backup()`. (e) If `kill_switch_event.is_set()` is False at this moment: `state_persistence.mark_clean_shutdown()` — this sets `session_dirty=0` and `phase="stopped"`. (f) Handle post-snapshot fills: if `self._post_snapshot_fills > 0` and at least 1 second remains in the phase budget, call `state_persistence._heartbeat_batch_persist()` to re-persist.
    - **Phase 3 — `_phase3_gateway_disconnect(self)`**: Log INFO "Phase 3: Gateway Disconnect" with ceiling. Call `await self._gateway.disconnect()`. Set `self._phase3_executed = True` only upon entry through this normal teardown path.
    - **Phase 4 — `_phase4_final_cleanup(self)`**: Log INFO "Phase 4: Final Cleanup" with ceiling. Flush all logging handlers: `for handler in logging.root.handlers: handler.flush()`.
    - After all phases: compute total duration. Log INFO `[SYSTEM.CORE]` with total duration, exit code, and phase completion map. Return `0` if all phases completed (or timed out gracefully), `2` if budget was fully exhausted.
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8, 3.9, 3.10, 3.11, 3.12, 3.13, 3.14, 4.7, 6.1, 6.2, 6.3, 6.4, 6.5, 7.1, 7.2, 7.3, 7.4, 8.1, 8.2, 8.3, 8.4, 12.1, 12.2, 12.3, 12.4, 12.5_
    - **Files Modified**: `src/execution/shutdown.py`
    - **Dependencies**: Task 7.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/shutdown.py`
    - **Estimated Complexity**: High

  - [x] 7.5 Implement `run_teardown()` dispatch method
    - Implement `async def run_teardown(self) -> int`:
    - If `kill_switch_event.is_set()` — log WARNING "Kill switch active — skipping graceful teardown", return `0` (kill switch handles exit).
    - If `self._mode is None` — resolve mode from config via `_resolve_mode()` and set `self._trigger_source = "signal"` if not already set by `initiate()`.
    - Set `self._shutdown_in_progress = True` if not already set.
    - Dispatch based on `self._mode`: if `"pause"` → `return await self._run_pause()`, if `"full"` → `return await self._run_full_shutdown()`.
    - This is the method called by `live.py` after the dispatcher exits.
    - _Requirements: 1.1, 1.7, 3.1, 4.5_
    - **Files Modified**: `src/execution/shutdown.py`
    - **Dependencies**: Task 7.4 must be complete
    - **Testing Criteria**: `ruff check src/execution/shutdown.py`
    - **Estimated Complexity**: Low

  - [x] 7.6 Implement `resume()` with precondition checks and atomic re-validation
    - Implement `async def resume(self) -> bool`:
    - Step 1: Check `self._is_paused` — if False, log WARNING "Resume called but system is not paused", return False.
    - Step 2: Check `kill_switch_event.is_set()` — if True, log ERROR `[SYSTEM.CORE]` "Resume rejected: kill switch active", return False.
    - Step 3: Check `gateway.is_connected` — if False, log ERROR `[SYSTEM.CORE]` "Resume rejected: Gateway disconnected", return False.
    - Step 4: Atomic re-validation per Req 2.13 — re-check gateway connected AND verify at least one tick received within staleness window. The two checks and the event clear must execute as a single uninterrupted sequence (no `await` between final check and `shutdown_event.clear()`). If either check fails at this point, log WARNING, trigger reconnection protocol (log WARNING only for now — actual reconnection is gateway's responsibility), return False.
    - Step 5: Clear the shutdown event: create a new `asyncio.Event()`, replace `self._shutdown_event` reference. Note: the old event stays set — it's no longer referenced. The new event is unsignaled.
    - Step 5a: Update the ExecutionManager's reference to the new event: `self._execution_manager._shutdown_event = new_event`. This is necessary because the ExecutionManager was constructed with the original event (Task 5.1), and after resume the old event is still set — without this update, `submit_signal()` would continue rejecting signals with `"shutdown_in_progress"`.
    - Step 5b: Re-invoke the dispatcher with the new event: if `self._dispatcher` is not None, create a new dispatcher task: `self._dispatcher_task = asyncio.create_task(self._dispatcher.run(new_event))`. This is needed because the original dispatcher task completed during the pause teardown.
    - Step 6: Transition strategies — call `state_persistence.get_all_states()`, for each strategy where `current_state == "paused"`, call `state_persistence.transition_state(name, "active", reason="operator_resume")`. Strategies in other states are not touched.
    - Step 7: Clear tracking state: `self._shutdown_in_progress = False`, `self._is_paused = False`, `self._mode = None`, `self._trigger_source = None`.
    - Step 8: Log INFO `[SYSTEM.CORE]` "System resumed: N strategies re-activated". Return True.
    - _Requirements: 2.12, 2.13, 10.1, 10.2, 10.3, 10.4, 10.5, 10.6_
    - **Files Modified**: `src/execution/shutdown.py`
    - **Dependencies**: Task 7.5 must be complete
    - **Testing Criteria**: `ruff check src/execution/shutdown.py`
    - **Estimated Complexity**: Medium

  - [x] 7.7 Implement `register_signal_handlers()` with platform detection
    - Implement `def register_signal_handlers(self, loop: asyncio.AbstractEventLoop) -> None`:
    - If `self._signal_handlers_registered` is True, log WARNING "Signal handlers already registered — ignoring duplicate call", return.
    - Define inner handler function that: (a) checks `self._shutdown_event.is_set()` — if True, log WARNING "Duplicate shutdown signal received — ignoring" and return; (b) resolves mode via `_resolve_mode()`; (c) sets `self._mode`, `self._trigger_source = "signal"`, `self._shutdown_in_progress = True`; (d) calls `loop.call_soon_threadsafe(self._shutdown_event.set)`.
    - Platform detection: if `sys.platform == "win32"`: use `signal.signal(signal.SIGINT, handler)` and `signal.signal(signal.SIGTERM, handler)`. Otherwise (Linux): use `loop.add_signal_handler(signal.SIGINT, lambda: handler(signal.SIGINT, None))` and `loop.add_signal_handler(signal.SIGTERM, lambda: handler(signal.SIGTERM, None))`.
    - Set `self._signal_handlers_registered = True`.
    - Log INFO `[SYSTEM.CORE]` "Signal handlers registered for SIGINT/SIGTERM (platform={sys.platform})".
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 11.2, NFR-3, NFR-5_
    - **Files Modified**: `src/execution/shutdown.py`
    - **Dependencies**: Task 7.5 must be complete
    - **Testing Criteria**: `ruff check src/execution/shutdown.py`
    - **Estimated Complexity**: Medium

  - [x]* 7.8 Write unit and property tests for ShutdownManager (Properties 1–8, 10–13, 15)
    - Create `tests/unit/execution/test_shutdown.py`. Create a reusable `MockGateway` fixture per design.md Test Boundary Design section. Create mock `StatePersistence`, `VirtualLedger` (real instance — lightweight), mock `KillSwitchMonitor`, mock `CapitalAllocator`, mock `TickBasedEquityProvider`.
    - **Unit tests for initiate()**:
      - Test valid modes "pause" and "full" → event set, mode stored.
      - Test invalid mode "invalid" → `ValueError` raised, event NOT set.
      - Test idempotency: second `initiate()` call is a no-op, WARNING logged.
      - Test kill switch already active → initiate returns without setting event.
    - **Unit tests for _run_pause()**:
      - Test strategy transitions: active→paused, skip already-paused.
      - Test entry order cancellation: only parent_id IS NULL orders cancelled.
      - Test cancel failure resilience: mock cancel raises for one order, others still cancelled.
      - Test HWM persisted before transitions.
      - Test incident record written with expected structure.
    - **Unit tests for _run_full_shutdown()**:
      - Test four phases execute in order: verify method call sequence via mock.
      - Test phase timeout: mock a phase to hang → WARNING logged, next phase starts.
      - Test budget exhaustion: set total_budget_seconds=2, mock phase1 to take 3s → phases 2-4 skipped, exit code 2.
      - Test leave_orders_on_exchange=true: no cancel call, working orders logged.
      - Test leave_orders_on_exchange=false: request_global_cancel called.
      - Test kill switch preempts: set kill_switch_event mid-phase2 → mark_clean_shutdown NOT called.
    - **Unit tests for resume()**:
      - Test successful resume: paused→active transitions, event cleared.
      - Test gateway disconnected → returns False.
      - Test kill switch active → returns False.
      - Test not paused → returns False.
    - **Unit tests for register_signal_handlers()**:
      - Test idempotency: second call is a no-op with WARNING.
      - (Platform-specific handler registration tested via mocking `signal.signal` or `loop.add_signal_handler`)
    - **Unit tests for _build_snapshot()**:
      - Test all required keys present in output dict.
      - Test Decimal values serialized as strings.
      - Test with empty strategy set: snapshot still valid.
      - Test with None capital_allocator: `capital_summaries` is None.
    - **Unit tests for _resolve_mode()**:
      - Test valid config mode returned.
      - Test fallback to "full" on invalid (should never happen with Pydantic but tested defensively).
    - **Property tests** (all in same file, using Hypothesis):
    - **Property 1: Signal Idempotency** — for any N ≥ 1 shutdown triggers, teardown executes exactly once. Generate sequences of `initiate()` calls. Assert only one execution.
      - Tag: `# Feature: graceful-shutdown, Property 1: Signal Idempotency`
      - **Validates: Requirements 1.4, 1.5**
    - **Property 2: Strategy Transition Filtering** — for any dict of strategy states, only strategies in the target set are transitioned. Generate random state dicts via `st.dictionaries(st.from_regex(r'[a-z][a-z0-9_]{0,10}'), st.sampled_from(["active", "paused", "isolated", "disabled", "flattened"]))`. Assert correct filtering for pause (target=`{"active"}`) and full shutdown (target=`{"active", "isolated"}`).
      - Tag: `# Feature: graceful-shutdown, Property 2: Strategy Transition Filtering`
      - **Validates: Requirements 2.4, 3.11**
    - **Property 3: Entry Order vs Bracket Filtering on Pause** — for any set of working orders with mixed parent_id (NULL and non-NULL), only NULL-parent orders receive cancel calls. Generate random order sets. Assert bracket children never cancelled.
      - Tag: `# Feature: graceful-shutdown, Property 3: Entry Order vs Bracket Filtering`
      - **Validates: Requirements 2.5, 2.6**
    - **Property 4: Phase Ordering and HWM-First Guarantee** — for any full shutdown, persist_hwm called before transition_state, phases in strict order 1→2→3→4. Record call sequence via mock side_effects. Assert ordering.
      - Tag: `# Feature: graceful-shutdown, Property 4: Phase Ordering`
      - **Validates: Requirements 2.10, 3.1**
    - **Property 5: Kill Switch Preemption** — for any shutdown where kill_switch_event is set before or during teardown, zero teardown phases execute (if set before) or remaining phases skipped (if set during), and mark_clean_shutdown never called. Generate random (pre-set, mid-phase) scenarios.
      - Tag: `# Feature: graceful-shutdown, Property 5: Kill Switch Preemption`
      - **Validates: Requirements 3.10, 4.5, 4.7**
    - **Property 6: Timeout Budget Enforcement** — for any phase ceiling C and elapsed E, effective timeout = min(C, total-E). If exceeded, WARNING logged. If E≥total, exit code 2. Generate random (C, E, total) tuples. Assert formula.
      - Tag: `# Feature: graceful-shutdown, Property 6: Timeout Budget Enforcement`
      - **Validates: Requirements 3.2, 3.8, 6.1, 6.3**
    - **Property 7: Cancel Resilience** — for any N orders where K fail, all N-K still receive cancel calls. Generate random (N, failure_set). Assert.
      - Tag: `# Feature: graceful-shutdown, Property 7: Cancel Resilience`
      - **Validates: Requirements 2.11**
    - **Property 8: Pause-Resume Round Trip** — for any set of strategies active before pause, after pause+resume those return to active; others unchanged. Generate random state dicts.
      - Tag: `# Feature: graceful-shutdown, Property 8: Pause-Resume Round Trip`
      - **Validates: Requirements 2.12, 10.4**
    - **Property 10: Snapshot Completeness** — for any system state, snapshot contains all required top-level keys. Generate random strategy/position sets. Assert keys.
      - Tag: `# Feature: graceful-shutdown, Property 10: Snapshot Completeness`
      - **Validates: Requirements 5.1**
    - **Property 11: Snapshot Decimal Serialization** — for any Decimal value in the snapshot, JSON representation is a string. Generate random Decimals. Assert type in serialized output.
      - Tag: `# Feature: graceful-shutdown, Property 11: Snapshot Decimal Serialization`
      - **Validates: Requirements 5.4**
    - **Property 13: Invalid Mode Rejection** — for any string not in {"pause", "full"}, initiate() raises ValueError and event remains unset. Generate random strings.
      - Tag: `# Feature: graceful-shutdown, Property 13: Invalid Mode Rejection`
      - **Validates: Requirements 1.6**
    - **Property 15: Dual-Process Isolation** — for any trading mode, snapshot trading_mode matches config, and all paths derived from config.storage. Generate mode strings from {"live", "paper"}.
      - Tag: `# Feature: graceful-shutdown, Property 15: Dual-Process Isolation`
      - **Validates: Requirements 9.1, 9.2**
    - _Requirements: All (1.1–13.4, NFR-1–NFR-5, EC-1–EC-12)_
    - **Files Modified**: `tests/unit/execution/test_shutdown.py`
    - **Dependencies**: Tasks 7.1–7.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_shutdown.py -v`
    - **Estimated Complexity**: High

- [x] 8. Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/shutdown.py` (zero violations), `pytest tests/unit/execution/test_shutdown.py tests/unit/execution/test_shutdown_config.py tests/unit/execution/test_state_snapshot.py tests/unit/execution/test_execution_shutdown_guard.py -x --tb=short` (zero regressions), `lint-imports` (all contracts pass — verify `src/execution/shutdown.py` does not import from `src/backtest/`).

- [x] 9. Layer 4 — live.py wiring (integration point)
  - [x] 9.1 Replace signal handler, create `ShutdownManager`, wire teardown sequence in `live.py`
    - In `live.py`, modify `main()` (line ~228):
      - **Remove** the existing `_signal_handler` function and the two `signal.signal()` calls (lines ~258–265) that call `sys.exit(0)`.
      - **Do NOT register signal handlers in `main()`** — that will be done inside `_run_gateway()` after the event loop is running, via `ShutdownManager.register_signal_handlers(loop)`.
    - In `_run_gateway()` (line ~66):
      - Add import: `from src.execution.shutdown import ShutdownManager`.
      - **Create the shutdown event** as `shutdown_event = asyncio.Event()` early in the function, before gateway connection — alongside `kill_switch_event`.
      - **Pass `shutdown_event` to `ExecutionManager`**: add `shutdown_event=shutdown_event` to the existing `ExecutionManager(...)` constructor call.
      - **Create `ShutdownManager`** after `KillSwitchMonitor` is created and before `state_persistence.start_heartbeat()`:
        ```python
        shutdown_manager = ShutdownManager(
            config=config,
            shutdown_event=shutdown_event,
            kill_switch_event=kill_switch_event,
            gateway=gateway,
            state_persistence=state_persistence,
            ledger=ledger,
            execution_manager=execution_manager,
            kill_switch_monitor=kill_switch_monitor,
            capital_allocator=None,  # Feature 5.2 not yet wired
            equity_provider=equity_provider,
            dispatcher_task=None,  # Set after dispatcher starts
            dispatcher=None,  # Set after dispatcher is created
            notifier=getattr(context, "notifier", None),
            process_start_time=time.monotonic(),
            config_path=config_path,
        )
        ```
      - **Register signal handlers**: call `shutdown_manager.register_signal_handlers(asyncio.get_running_loop())` immediately after creating the ShutdownManager.
      - **Update dispatcher_task reference**: The `dispatcher` parameter requires storing the `StrategyDispatcher` instance in a variable before creating its task. Refactor the dispatcher creation to: `dispatcher = StrategyDispatcher(...)`, then `dispatcher_task = asyncio.create_task(dispatcher.run(shutdown_event))`, then set both `shutdown_manager._dispatcher_task = dispatcher_task` and `shutdown_manager._dispatcher = dispatcher`.
      - **Replace the existing shutdown sequence** at the end of `_run_gateway()` (the lines after the `try: await dispatcher_task` block): remove the direct calls to `state_persistence.stop_heartbeat()` and `state_persistence.mark_clean_shutdown()`. Replace with:
        ```python
        exit_code = await shutdown_manager.run_teardown()
        ```
      - **After the `async with gateway:` block** (after resource cleanup), call `sys.exit(exit_code)` if `exit_code != 0`.
      - Add `import time` to the imports at the top of the function.
      - **Pass `config_path` from `main()` to `_run_gateway()`**: change `async def _run_gateway(config: SystemConfig)` to `async def _run_gateway(config: SystemConfig, config_path: Path)`, and update the `asyncio.run(_run_gateway(config))` call in `main()` to `asyncio.run(_run_gateway(config, config_path))`. The `config_path` variable is already in scope in `main()` — it is the resolved path used to load the config YAML.
    - In `main()`, after the `asyncio.run(_run_gateway(config))` call, the process exits naturally (exit code 0 from `_run_gateway`'s normal return) or via `sys.exit()` inside `_run_gateway`.
    - _Requirements: 1.1, 1.2, 1.3, 11.1, 11.2, 11.3, 11.4, 11.5_
    - **Files Modified**: `live.py`
    - **Dependencies**: Layer 3 must be complete
    - **Testing Criteria**: `ruff check live.py`
    - **Estimated Complexity**: High

  - [x]* 9.2 Write integration tests for full shutdown flow and pause-resume flow (mocked gateway)
    - Create `tests/integration/execution/test_shutdown_flow.py`. Use mock gateway, real `StatePersistence` (with `tmp_path` SQLite), real `VirtualLedger`, mock `KillSwitchMonitor`, mock `CapitalAllocator`, mock `TickBasedEquityProvider`.
    - **Test full shutdown end-to-end**: Create ShutdownManager with full dependency graph. Set shutdown event. Call `run_teardown()`. Verify: (a) all 4 phases executed (mock call assertions), (b) snapshot written to audit.sqlite, (c) incident file created, (d) `mark_clean_shutdown()` called, (e) `gateway.disconnect()` called, (f) exit code 0.
    - **Test pause-then-resume round trip**: Create ShutdownManager. Call `initiate("pause")`. Call `run_teardown()`. Verify strategies transitioned to paused, entry orders cancelled. Then call `resume()`. Verify strategies back to active, is_paused False.
    - **Test kill switch preemption during Phase 2**: Create ShutdownManager. Set shutdown event. Set kill_switch_event during Phase 2 (mock `stop_heartbeat` to set the event as a side effect). Verify `mark_clean_shutdown()` NOT called.
    - **Test budget exhaustion**: Create ShutdownManager with `total_budget_seconds=2`. Mock Phase 1 to sleep 3 seconds. Verify phases 2-4 skipped, exit code 2, CRITICAL log emitted.
    - **Test post-snapshot fill re-persist**: Set `_post_snapshot_fills = 1` during Phase 2 mock. Verify `_heartbeat_batch_persist()` called if time permits.
    - **Test EC-3 (gateway already disconnected)**: Set `gateway.is_connected = False` before shutdown. Verify Phase 1 skips cancellation, Phase 3 calls disconnect (idempotent), no errors.
    - **Test EC-5 (empty strategy set)**: Zero strategies registered. Verify shutdown completes normally with empty snapshot.
    - **Test EC-7 (shutdown during reconciliation)**: Set session phase to "reconciling". Verify ShutdownManager uses "crashed" special rule for phase transition.
    - _Requirements: 3.1, 3.10, 6.3, 8.1, 10.1, EC-1–EC-12_
    - **Files Modified**: `tests/integration/execution/test_shutdown_flow.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/integration/execution/test_shutdown_flow.py -v`
    - **Estimated Complexity**: High

- [x] 10. Verify Layer 4
  - Ensure all checks pass: `ruff check live.py src/execution/shutdown.py` (zero violations), `pytest tests/unit/execution/test_shutdown.py tests/unit/execution/test_shutdown_config.py tests/unit/execution/test_state_snapshot.py tests/unit/execution/test_execution_shutdown_guard.py tests/integration/execution/test_shutdown_flow.py -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 11. Layer 5 — __all__ exports, final verification
  - [x] 11.1 Add `ShutdownManager` to `src/execution/__init__.py` `__all__`
    - In `src/execution/__init__.py`, add `from src.execution.shutdown import ShutdownManager` to the import block (alphabetically after the `reconciliation` imports).
    - Add `"ShutdownManager"` to the `__all__` list in its sorted position (between `"RiskGate"` and `"SlippageStats"`).
    - _Requirements: NFR-4_
    - **Files Modified**: `src/execution/__init__.py`
    - **Dependencies**: Layer 4 must be complete
    - **Testing Criteria**: `ruff check src/execution/__init__.py`
    - **Estimated Complexity**: Low

  - [x] 11.2 Final verification — full test suite, ruff, lint-imports, coverage
    - Run `ruff check .` — zero violations across the entire codebase.
    - Run `ruff format --check .` — all files formatted.
    - Run `lint-imports` — all architectural contracts pass (no cross-contamination).
    - Run `pytest tests/ -x --tb=short` — full test suite passes with zero regressions.
    - Run `pytest tests/unit/execution/test_shutdown.py tests/unit/execution/test_shutdown_config.py tests/unit/execution/test_state_snapshot.py tests/unit/execution/test_execution_shutdown_guard.py tests/integration/execution/test_shutdown_flow.py --cov=src/execution/shutdown --cov-report=term-missing` — verify high coverage on shutdown code paths.
    - Verify `tests/unit/core/test_init.py` still passes (check if `__all__` count assertions need updating).
    - _Requirements: NFR-1, NFR-2, NFR-3, NFR-4, NFR-5_
    - **Files Modified**: None (verification only)
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: All commands above pass with zero violations/failures
    - **Estimated Complexity**: Low

- [x] 12. Checkpoint — Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

- [x] 13. Deferred — Live TWS integration tests
  - [x] 13.1 Create `tests/integration/execution/test_shutdown_tws.py` — `@pytest.mark.requires_tws`
    - Test real `cancel_order()` round-trip during pause mode — verify broker confirms cancellation.
    - Test real `request_global_cancel()` during full shutdown — verify all orders cancelled.
    - Test real `gateway.disconnect()` timing — verify TCP socket closes within Phase 3 budget.
    - Test full shutdown with active orders on exchange — verify audit trail matches broker state.
    - Test shutdown during TWS daily restart window (23:45 ET) — verify gateway already-disconnected path works.
    - All tests decorated with `@pytest.mark.requires_tws` — skipped by default, run only when `--run-tws` flag is passed or `TWS_HOST` env var is set.
    - _Requirements: 3.3, 3.6, 7.1, 7.2, 7.3, 7.4_
    - **Files Modified**: `tests/integration/execution/test_shutdown_tws.py` (new, deferred)
    - **Dependencies**: Layer 5 must be complete + live TWS connection available
    - **Testing Criteria**: `pytest tests/integration/execution/test_shutdown_tws.py --run-tws -v`
    - **Estimated Complexity**: High

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from the design document (P1–P15)
- Unit tests validate specific examples and edge cases
- Mock gateway shape per design.md Test Boundary Design: records `cancel_order()`, `request_global_cancel()`, `disconnect()` calls; controls `is_connected` return value; can raise `IBKRConnectionError` for specific order IDs
- `StatePersistence` is mocked for unit tests (dict-backed state transitions), but uses real SQLite in integration tests (`tmp_path` fixture)
- `VirtualLedger` is a real instance in all tests (lightweight, no external deps)
- The deferred live TWS tests (Layer 6) follow the project's mock-first development pattern per `spec_generation_framework.md` §5a

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.3"] },
    { "id": 1, "tasks": ["1.4"] },
    { "id": 2, "tasks": ["3.1", "5.1"] },
    { "id": 3, "tasks": ["3.2", "5.2"] },
    { "id": 4, "tasks": ["7.1"] },
    { "id": 5, "tasks": ["7.2"] },
    { "id": 6, "tasks": ["7.3"] },
    { "id": 7, "tasks": ["7.4"] },
    { "id": 8, "tasks": ["7.5", "7.6", "7.7"] },
    { "id": 9, "tasks": ["7.8"] },
    { "id": 10, "tasks": ["9.1"] },
    { "id": 11, "tasks": ["9.2"] },
    { "id": 12, "tasks": ["11.1"] },
    { "id": 13, "tasks": ["11.2"] },
    { "id": 14, "tasks": ["13.1"] }
  ]
}
```

# Implementation Plan: Boot Reconciliation (Feature 4.6)

## Overview

Layered implementation of the mandatory boot reconciliation gate that executes on every `live.py` startup before any strategy can activate, generate signals, or submit orders. Layer 0 modifies leaf dependencies with zero internal coupling: changes `RiskConfig.reconciliation_policy` default to `"auto_adopt"`, adds `is_seeded` property to `OrderIdDispenser`, extends `VirtualPosition` with `close_reason` field, adds `close_reason` parameter to `VirtualLedger.on_fill()` plus `flatten_position()` method, and adds optional `ledger` parameter to `ExecutionManager.__init__()`. Layer 1 extends `StatePersistence` with session_state schema migration (`phase`, `pid`, `active_strategies` columns), `strategy_positions` `close_reason` column migration, `update_phase()` with transition validation, `get_session_state()` read method, and modified `_upsert_session_state()`/persist/rehydrate paths for the new columns. Layer 2 extends `IBKRGateway` with `KNOWN_EVENT_TYPES` expansion (20→23), three new EWrapper callbacks (`execDetails`, `execDetailsEnd`, `commissionReport`), `request_executions()` outbound method, and three Pydantic event models. Layer 3 creates `src/execution/reconciliation.py` with `ReconciliationResult` enum, internal helper dataclasses, Pydantic event validation models, and the `BootReconciler` constructor with utility methods. Layer 4 implements order reconciliation via `_reconcile_orders()` (open order PermId matching) and `_recover_downtime_fills()` (reqExecutions recovery). Layer 5 implements position reconciliation via `_reconcile_positions()` (algebraic sum comparison), `_apply_adoption()` / `_verify_after_adoption()` (policy enforcement), and notification/incident utilities. Layer 6 implements the orchestrator `run()` method executing the full reconciliation sequence, plus integration tests with mocked gateway. Layer 7 wires `BootReconciler` into `live.py` boot sequence and updates `src/execution/__init__.py` exports. Layer 8 implements all 12 correctness property tests from the design document via Hypothesis. Layer 9 stubs deferred live integration tests behind `@pytest.mark.requires_tws`.

## Tasks

- [x] 1. Layer 0 — Leaf modifications (zero internal dependencies)
  - [x] 1.0 Add `ORPHAN_STRATEGY_NAME: Final[str] = "orphan"` to `src/core/const.py`
    - Add `from typing import Final` import if not already present.
    - Add `ORPHAN_STRATEGY_NAME: Final[str] = "orphan"` constant.
    - Import and use in `reconciliation.py` instead of the string literal `"orphan"`.
    - _Requirements: 6.5_
    - **Files Modified**: `src/core/const.py`
    - **Dependencies**: None (leaf constant)
    - **Testing Criteria**: `ruff check src/core/const.py`
    - **Estimated Complexity**: Low

  - [x] 1.1 Change `RiskConfig.reconciliation_policy` default from `"halt_and_alert"` to `"auto_adopt"` in `src/core/config.py`
    - Locate the `reconciliation_policy` field on `RiskConfig` and change its default value from `"halt_and_alert"` to `"auto_adopt"`.
    - The type annotation `Literal["halt_and_alert", "auto_adopt"]` remains unchanged.
    - _Requirements: 6.1, 6.2_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (leaf config model)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add `is_seeded` property to `OrderIdDispenser` in `src/gateway/order_ids.py`
    - Add `self._seeded: bool = False` to `OrderIdDispenser.__init__()`.
    - Set `self._seeded = True` inside `seed()` after the existing `max()` logic, within the existing `self._lock` block.
    - Add `@property is_seeded -> bool` that acquires `self._lock` and returns `self._seeded`.
    - _Requirements: 8.2, 8.3_
    - **Files Modified**: `src/gateway/order_ids.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/gateway/order_ids.py`
    - **Estimated Complexity**: Low

  - [x] 1.3 Add `close_reason: str | None = None` field to `VirtualPosition` frozen dataclass in `src/execution/execution.py`
    - Add `close_reason: str | None = None` as the last field on the `VirtualPosition` frozen dataclass.
    - Valid values: `"strategy_exit"`, `"kill_switch"`, `"operator_flatten"`, `"reconciliation_adopt"`, or `None`.
    - Since `VirtualPosition` is frozen, `close_reason` is set once at construction time and cannot be mutated afterward.
    - _Requirements: 5.1, 5.2_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: None (extends existing dataclass)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Low

  - [x] 1.4 Add `close_reason` parameter to `VirtualLedger.on_fill()` and implement `flatten_position()` method
    - Add `close_reason: str | None = None` keyword parameter to `VirtualLedger.on_fill()`.
    - When a fill reduces a position's quantity to zero AND `close_reason` is provided, construct the resulting FLAT `VirtualPosition` with the provided `close_reason` value.
    - Implement `flatten_position(self, strategy_name: str, symbol: str, close_reason: str) -> VirtualPosition`:
      - Look up the existing position in `self._positions[strategy_name][symbol]`. Raise `KeyError` if not found.
      - Construct a new `VirtualPosition` with `quantity=Decimal("0")`, `side="FLAT"`, `close_reason=close_reason`, preserving `realized_pnl`, `strategy_name`, `symbol`, `avg_entry_price`, `entry_time`.
      - Replace the position in `self._positions`. Clear FIFO lots for that strategy+symbol.
      - Return the new flat position.
    - _Requirements: 5.6_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 1.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Medium

  - [x] 1.5 Add optional `ledger: VirtualLedger | None = None` parameter to `ExecutionManager.__init__()`
    - Add `ledger: VirtualLedger | None = None` keyword parameter to `ExecutionManager.__init__()`.
    - If `ledger` is provided, use it as `self._ledger`; otherwise create a fresh `VirtualLedger()` (backward compatible).
    - This allows `live.py` to create the ledger externally, pass it through reconciliation, and then inject the same instance into `ExecutionManager`.
    - _Requirements: 13.2_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: None (extends existing constructor)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Low

  - [x]* 1.6 Write unit tests for Layer 0 modifications
    - Test `RiskConfig()` default `reconciliation_policy` is `"auto_adopt"`.
    - Test `RiskConfig(reconciliation_policy="halt_and_alert")` accepted.
    - Test `OrderIdDispenser.is_seeded` returns `False` before `seed()` and `True` after `seed()`.
    - Test `is_seeded` remains `True` after multiple `seed()` calls (monotonicity).
    - Test `VirtualPosition` construction with `close_reason="strategy_exit"` — field accessible.
    - Test `VirtualPosition` construction without `close_reason` — defaults to `None`.
    - Test `VirtualLedger.on_fill()` with `close_reason="kill_switch"` when fill zeroes position — resulting position has `close_reason="kill_switch"`, `side="FLAT"`, `quantity=Decimal("0")`.
    - Test `VirtualLedger.on_fill()` with `close_reason` when fill does NOT zero position — `close_reason` is NOT applied (position still has quantity).
    - Test `VirtualLedger.flatten_position()` — position zeroed, `close_reason` set, FIFO lots cleared, realized PnL preserved.
    - Test `flatten_position()` raises `KeyError` for unknown strategy+symbol.
    - Test `ExecutionManager.__init__()` with `ledger=VirtualLedger()` — uses injected ledger.
    - Test `ExecutionManager.__init__()` without `ledger` — creates fresh `VirtualLedger()` (backward compat).
    - _Requirements: 5.1, 5.2, 5.6, 6.1, 6.2, 8.2, 8.3, 13.2, NFR-5_
    - **Files Modified**: `tests/unit/core/test_config.py`, `tests/unit/gateway/test_order_ids.py`, `tests/unit/execution/test_virtual_ledger.py`, `tests/unit/execution/test_execution.py`
    - **Dependencies**: Tasks 1.1–1.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_config.py tests/unit/gateway/test_order_ids.py tests/unit/execution/test_virtual_ledger.py tests/unit/execution/test_execution.py -v -k "reconciliation_policy or is_seeded or close_reason or flatten_position or ledger_inject"`
    - **Estimated Complexity**: Medium

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/core/config.py src/gateway/order_ids.py src/execution/execution.py` (zero violations), `pytest tests/unit/core/ tests/unit/gateway/ tests/unit/execution/ -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 3. Layer 1 — StatePersistence extensions (depends on Layer 0)
  - [x] 3.1 Implement `_migrate_session_state()` for `phase`, `pid`, `active_strategies` columns in `StatePersistence`
    - Add `_migrate_session_state(self) -> None` private method.
    - Check `PRAGMA table_info(session_state)` for existing columns.
    - For each missing column, execute `ALTER TABLE session_state ADD COLUMN`:
      - `phase TEXT NOT NULL DEFAULT 'stopped'`
      - `pid INTEGER`
      - `active_strategies TEXT DEFAULT '[]'`
    - Idempotent: re-running on an already-migrated table is a no-op (no errors, no duplicate columns).
    - Call `_migrate_session_state()` from `__aenter__()` after table creation and before the session_state upsert.
    - _Requirements: 1.1, 1.8_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Layer 0 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement `_migrate_close_reason_column()` for `strategy_positions` table in `StatePersistence`
    - Add `_migrate_close_reason_column(self) -> None` private method.
    - Check `PRAGMA table_info(strategy_positions)` for existing `close_reason` column.
    - If missing, execute `ALTER TABLE strategy_positions ADD COLUMN close_reason TEXT`.
    - Idempotent via `PRAGMA table_info` check.
    - Call from `__aenter__()` after table creation.
    - _Requirements: 5.2_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Layer 0 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Implement `update_phase()` method with transition validation in `StatePersistence`
    - Add module-level `_VALID_PHASE_TRANSITIONS: dict[str, set[str]]` mapping:
      - `"booting"` → `{"reconciling"}`
      - `"reconciling"` → `{"gap_filling", "operational"}`
      - `"gap_filling"` → `{"operational"}`
      - `"operational"` → `{"shutting_down"}`
      - `"shutting_down"` → `{"stopped"}`
      - Special rule: any phase → `"crashed"` is always valid.
    - Implement `update_phase(self, phase: str) -> None`:
      - Read current phase from `session_state` via `SELECT phase FROM session_state WHERE id = 1`.
      - If `phase != "crashed"` and current phase not in `_VALID_PHASE_TRANSITIONS` or target not in the allowed set, raise `StateTransitionError` with current and requested phases.
      - `UPDATE session_state SET phase = ? WHERE id = 1`. Commit.
      - Log INFO `[SYSTEM.CORE]` with the transition: `"Session phase: {from_phase} → {to_phase}"`.
    - _Requirements: 1.3_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Medium

  - [x] 3.4 Implement `get_session_state()` read method in `StatePersistence`
    - Implement `get_session_state(self) -> dict[str, Any] | None`:
      - `SELECT * FROM session_state WHERE id = 1`.
      - Return row as dict with keys: `session_dirty`, `process_start_time`, `last_heartbeat_time`, `trading_mode`, `active_strategy_count`, `phase`, `pid`, `active_strategies`.
      - Return `None` if no row exists.
    - _Requirements: 9.1_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x] 3.5 Modify `_upsert_session_state()` to include `phase`, `pid`, `active_strategies` columns
    - Update the `INSERT OR REPLACE` statement in `_upsert_session_state()` to include `phase='booting'`, `pid=os.getpid()`, `active_strategies='[]'`.
    - _Requirements: 1.2_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x] 3.6 Modify `persist_position()` and `rehydrate_positions()` to handle `close_reason` column
    - Update `persist_position()` to include `close_reason` TEXT in the `INSERT OR REPLACE` statement.
    - Update `rehydrate_positions()` to read `close_reason` from `strategy_positions` and set it on the reconstructed `VirtualPosition`.
    - Add `get_intentionally_closed_positions(self) -> dict[tuple[str, str, str, str], str]` method to `StatePersistence` that queries `strategy_positions WHERE ABS(quantity) = 0 AND close_reason IS NOT NULL`, returning a dict mapping `(strategy_name, symbol)` tuples to `close_reason` strings.
    - _Requirements: 5.2, 5.3_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Tasks 1.3, 3.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x]* 3.7 Write unit tests for Layer 1 StatePersistence extensions
    - Test `_migrate_session_state()` adds `phase`, `pid`, `active_strategies` columns to existing table.
    - Test `_migrate_session_state()` idempotence: call twice — no error, no duplicate columns.
    - Test `_migrate_session_state()` on fresh table (columns already present from DDL): no-op.
    - Test `_migrate_close_reason_column()` adds `close_reason` column to `strategy_positions`.
    - Test `_migrate_close_reason_column()` idempotence.
    - Test `update_phase()` valid transitions: `booting` → `reconciling`, `reconciling` → `gap_filling`, `reconciling` → `operational`, `gap_filling` → `operational`, `operational` → `shutting_down`, `shutting_down` → `stopped`.
    - Test `update_phase()` any → `crashed` always valid.
    - Test `update_phase()` invalid transitions raise `StateTransitionError`: e.g., `booting` → `operational`, `stopped` → `booting`, `reconciling` → `booting`.
    - Test `get_session_state()` returns dict with all expected keys after startup.
    - Test `get_session_state()` returns `None` on empty table.
    - Test modified `_upsert_session_state()` writes `phase='booting'`, `pid=os.getpid()`, `active_strategies='[]'`.
    - Test `persist_position()` with `close_reason="strategy_exit"` — round-trips correctly.
    - Test `persist_position()` with `close_reason=None` — stored as NULL, read back as `None`.
    - Test `rehydrate_positions()` reconstructs `close_reason` field from persisted data.
    - Test `get_intentionally_closed_positions()` returns empty dict when no intentionally closed positions exist.
    - Test `get_intentionally_closed_positions()` returns correct mapping for positions with `close_reason` set and `quantity=0`.
    - Test `get_intentionally_closed_positions()` excludes positions with non-zero quantity even if `close_reason` is set.
    - _Requirements: 1.1, 1.2, 1.3, 1.6, 1.8, 5.2, 5.3, 9.1, NFR-3, NFR-5_
    - **Files Modified**: `tests/unit/execution/test_state.py`, `tests/unit/execution/test_state_lifecycle.py`
    - **Dependencies**: Tasks 3.1–3.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py tests/unit/execution/test_state_lifecycle.py -v -k "migrate_session or migrate_close or update_phase or get_session_state or upsert_phase or close_reason_persist or close_reason_rehydrate"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short` (zero regressions).

- [x] 5. Layer 2 — Gateway extensions (independent of Layer 1)
  - [x] 5.1 Extend `KNOWN_EVENT_TYPES` from 20 to 23 entries in `src/gateway/gateway.py`
    - Add `"exec_details"`, `"exec_details_end"`, and `"commission_report"` to the `KNOWN_EVENT_TYPES` frozenset.
    - _Requirements: 12.4_
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: None (module-level constant)
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Low

  - [x] 5.2 Implement `execDetails()`, `execDetailsEnd()`, `commissionReport()` EWrapper callbacks
    - Override `execDetails(self, reqId, contract, execution, **kwargs)`:
      - Extract fields from the `execution` object: `permId`, `orderId`, `execId`, `time`, `acctNumber`, `exchange`, `side`, `shares`, `price`, `avgPrice`, `cumQty`.
      - Serialize `contract` to dict using the existing inline dict construction pattern from `openOrder()` and `position()` callbacks (e.g., `{'symbol': contract.symbol, 'secType': contract.secType, 'exchange': contract.exchange, 'currency': contract.currency, ...}`).
      - Push `ExecDetailsEvent` model-dumped dict to `janus_queue.sync_q.put()`.
    - Override `execDetailsEnd(self, reqId, **kwargs)`:
      - Push `ExecDetailsEndEvent` model-dumped dict to `janus_queue.sync_q.put()`.
    - Override `commissionReport(self, commissionReport, **kwargs)`:
      - Extract: `execId`, `commission`, `currency`, `realizedPNL`.
      - Push `CommissionReportEvent` model-dumped dict to `janus_queue.sync_q.put()`.
    - All callbacks follow the existing EWrapper override pattern (timestamp injection, model validation, sync_q.put).
    - _Requirements: 12.2, 12.3, 12.5_
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Medium

  - [x] 5.3 Implement `request_executions()` outbound method on `IBKRGateway`
    - Add `async def request_executions(self, req_id: int, exec_filter: Any) -> None`:
      - Call `self._check_outbound_preconditions("request_executions")`.
      - Call `await self._acquire_rate_limit()`.
      - Call `EClient.reqExecutions(self, req_id, exec_filter)`.
    - Follows the same pattern as existing `request_positions()` and `request_open_orders()`.
    - _Requirements: 12.1, 12.6_
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Low

  - [x] 5.4 Add Pydantic event models: `ExecDetailsEvent`, `ExecDetailsEndEvent`, `CommissionReportEvent`
    - Add `ExecDetailsEvent(BaseGatewayEvent)` with fields: `type: str = "exec_details"`, `req_id: int`, `perm_id: int`, `order_id: int`, `exec_id: str`, `time: str`, `account: str`, `exchange: str`, `side: str`, `shares: float`, `price: float`, `avg_price: float`, `cum_qty: float`, `contract: dict[str, Any]`.
    - Add `ExecDetailsEndEvent(BaseGatewayEvent)` with fields: `type: str = "exec_details_end"`, `req_id: int`.
    - Add `CommissionReportEvent(BaseGatewayEvent)` with fields: `type: str = "commission_report"`, `exec_id: str`, `commission: float`, `currency: str`, `realized_pnl: float`.
    - All inherit from `BaseGatewayEvent` following existing Pydantic event model pattern.
    - _Requirements: 12.2, 12.3, 12.5_
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: None (Pydantic models)
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Low

  - [x]* 5.5 Write unit tests for Layer 2 gateway extensions
    - Test `KNOWN_EVENT_TYPES` contains exactly 23 entries including `"exec_details"`, `"exec_details_end"`, `"commission_report"`.
    - Test `execDetails()` callback pushes correct dict to janus sync_q with all expected fields (`perm_id`, `order_id`, `exec_id`, `shares`, `price`, `side`, `contract`).
    - Test `execDetailsEnd()` callback pushes `exec_details_end` event with `req_id`.
    - Test `commissionReport()` callback pushes `commission_report` event with `exec_id`, `commission`, `currency`, `realized_pnl`.
    - Test `request_executions()` calls `_check_outbound_preconditions` and `_acquire_rate_limit` before `reqExecutions`.
    - Test `request_executions()` raises `IBKRConnectionError` when not connected.
    - Test `ExecDetailsEvent` Pydantic model validates all required fields.
    - Test `ExecDetailsEndEvent` Pydantic model validates `req_id`.
    - Test `CommissionReportEvent` Pydantic model validates all required fields.
    - Test `register_consumer()` accepts new event types in `event_types` frozenset.
    - _Requirements: 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, NFR-5_
    - **Files Modified**: `tests/unit/gateway/test_gateway_executions.py`, `tests/unit/gateway/test_gateway.py`
    - **Dependencies**: Tasks 5.1–5.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_executions.py tests/unit/gateway/test_gateway.py -v -k "exec_details or exec_details_end or commission_report or known_event_types or request_executions"`
    - **Estimated Complexity**: Medium

- [x] 6. Verify Layer 2
  - Ensure all checks pass: `ruff check src/gateway/gateway.py` (zero violations), `pytest tests/unit/gateway/ -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 7. Layer 3 — BootReconciler core (depends on Layers 0–2)
  - [x] 7.1 Create `src/execution/reconciliation.py` with `ReconciliationResult` enum, internal dataclasses, and event validation models
    - Create module with docstring, imports, module-level `logger = logging.getLogger(__name__)`.
    - Add `_DOMAIN_ORDER: dict[str, str] = {"domain": "[ORDER.MGMT]"}` and `_DOMAIN_CORE: dict[str, str] = {"domain": "[SYSTEM.CORE]"}`.
    - Implement `ReconciliationResult(enum.Enum)` with `PASSED`, `ADOPTED`, `FAILED`.
    - Implement `_UnmatchedOrder` frozen dataclass with fields: `order_id`, `perm_id`, `strategy_name`, `symbol`, `status`, `filled_qty`, `remaining_qty`.
    - Implement `_PositionDiscrepancy` frozen dataclass with fields: `contract_identity`, `virtual_qty`, `physical_qty`, `delta`, `discrepancy_type`.
    - Implement Pydantic validation models: `_PositionEventModel`, `_OpenOrderEventModel`, `_ExecDetailsEventModel` — lightweight models for validating gateway events at the reconciliation trust boundary.
    - _Requirements: 7.2, 13.6_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Layers 0 and 2 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: Medium

  - [x] 7.2 Implement `BootReconciler.__init__()`, `_get_audit_conn()`, and `_check_kill_switch()`
    - Implement `__init__(self, context, gateway, ledger, state_persistence, execution_manager, notifier=None, kill_switch_event=None, *, request_timeout_sec=30.0, position_grace_period_sec=5.0)`:
      - Store all dependencies. Extract `config`, `reconciliation_policy`, `state_db_path`, `audit_db_path`, `trading_mode` from context/config.
      - Store `self._kill_switch_event = kill_switch_event`.
      - Initialize `self._consumer_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()`.
      - Initialize `self._consumer_registered: bool = False` for cleanup tracking.
    - Implement `_get_audit_conn(self) -> sqlite3.Connection`:
      - Open independent connection to `audit.sqlite` with WAL + synchronous=NORMAL.
      - Independent from `ExecutionManager`'s private connection (testability).
    - Implement `_check_kill_switch(self) -> None`:
      - Check `self._kill_switch_event is not None and self._kill_switch_event.is_set()`.
      - If set, log CRITICAL `[SYSTEM.CORE]`, write incident, set phase to `crashed`, raise `SystemExit(1)`.
    - _Requirements: 7.6, 13.2, 13.5_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: Medium

  - [x] 7.3 Implement `_detect_previous_crash()` and `_is_pid_alive()`
    - Implement `_detect_previous_crash(self) -> None`:
      - Call `self._state_persistence.get_session_state()` to read previous session.
      - If `session_dirty == 1` and `phase != "stopped"`: classify as prior crash.
      - Verify PID liveness via `_is_pid_alive(pid)` — if still running, log WARNING and do NOT classify as crash.
      - On crash detection: write incident journal entry via `_write_reconciliation_incident()` with `event_type="crash_detected"`, containing `previous_phase`, `previous_pid`, `process_start_time`, `last_heartbeat_time`, `active_strategies`, `trading_mode`.
      - Log CRITICAL `[SYSTEM.CORE]` with crash summary.
      - Send notification via `_notify()` if notifier available.
    - Implement `_is_pid_alive(self, pid: int) -> bool`:
      - Linux: `os.kill(pid, 0)` — signal 0 checks existence. Catch `OSError`.
      - Windows: `ctypes.windll.kernel32.OpenProcess()` with `PROCESS_QUERY_LIMITED_INFORMATION`. Guarded by `sys.platform == "win32"`.
      - Return `True` if process exists, `False` otherwise.
    - _Requirements: 1.5, 1.7, 9.1, 9.2, 9.3, 9.4, 9.5, NFR-4_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: Medium

  - [x] 7.4 Implement `_collect_events()` and event validation methods
    - Implement `async _collect_events(self, end_event_type: str, *, grace_period_sec: float = 0.0) -> list[dict[str, Any]]`:
      - Collect events from `self._consumer_queue` until an event with `type == end_event_type` is received.
      - After receiving the end event, optionally wait `grace_period_sec` for late-arriving events (non-blocking drain).
      - Use `asyncio.wait_for()` with `self._request_timeout_sec` for the overall collection.
      - Raise `asyncio.TimeoutError` on timeout.
    - Implement `_validate_position_event(self, event) -> bool`: verify `contract` dict with `symbol`, `secType`, `exchange`, `currency`, plus `position` (numeric), `avg_cost` (numeric). Log WARNING on invalid.
    - Implement `_validate_open_order_event(self, event) -> bool`: verify `order_id` (int), `perm_id` (int), `contract` (dict). Log WARNING on invalid.
    - Implement `_validate_exec_details_event(self, event) -> bool`: verify `perm_id` (int), `shares` (numeric), `price` (numeric), `side` (str). Log WARNING on invalid.
    - _Requirements: 2.2, 3.1, 4.1, 13.5, 13.6_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: Medium

  - [x] 7.5 Implement `_build_contract_identity()` and `_compute_net_virtual_positions()`
    - Implement `_build_contract_identity(self, contract_dict) -> tuple[str, str, str, str]`:
      - Extract `(symbol, secType, exchange, currency)` from the contract dict.
    - Implement `_compute_net_virtual_positions(self) -> dict[tuple[str, str, str, str], Decimal]`:
      - Iterate all strategies in `self._ledger.get_all_positions()`.
      - Group by Contract_Identity, sum quantities using `Decimal` arithmetic via `to_execution_decimal()`.
      - Return dict of `{Contract_Identity: net_qty}`.
    - _Requirements: 2.3, 2.4, 2.9, 2.11, NFR-2_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: Low

  - [x]* 7.6 Write unit tests for Layer 3 — BootReconciler core
    - Test `ReconciliationResult` enum has `PASSED`, `ADOPTED`, `FAILED` values.
    - Test `_UnmatchedOrder` and `_PositionDiscrepancy` frozen dataclass construction and field access.
    - Test `_PositionEventModel` accepts valid position event, rejects missing `contract`.
    - Test `_OpenOrderEventModel` accepts valid open_order event, rejects missing `perm_id`.
    - Test `_ExecDetailsEventModel` accepts valid exec_details event, rejects missing `shares`.
    - Test `BootReconciler.__init__()` stores dependencies correctly.
    - Test `_get_audit_conn()` opens WAL connection to audit.sqlite.
    - Test `_check_kill_switch()` raises `SystemExit` when kill switch is set.
    - Test `_check_kill_switch()` does nothing when kill switch is not set.
    - Test `_detect_previous_crash()` with `session_dirty=1, phase='operational'` — incident written, CRITICAL logged.
    - Test `_detect_previous_crash()` with `session_dirty=1, phase='stopped'` — no crash detected.
    - Test `_detect_previous_crash()` with stale PID still running — WARNING logged, not classified as crash.
    - Test `_is_pid_alive()` with current PID returns `True` (cross-platform).
    - Test `_is_pid_alive()` with non-existent PID returns `False`.
    - Test `_collect_events()` collects until end event type received.
    - Test `_collect_events()` with grace period collects late events after end signal.
    - Test `_collect_events()` raises `asyncio.TimeoutError` when no end event within timeout.
    - Test `_validate_position_event()` accepts valid, rejects missing fields.
    - Test `_validate_open_order_event()` accepts valid, rejects missing fields.
    - Test `_validate_exec_details_event()` accepts valid, rejects missing fields.
    - Test `_build_contract_identity()` extracts correct tuple from contract dict.
    - Test `_compute_net_virtual_positions()` — single strategy: net equals position qty.
    - Test `_compute_net_virtual_positions()` — multi-strategy opposing: LONG 100 + SHORT 50 = net +50.
    - Test `_compute_net_virtual_positions()` uses `Decimal` arithmetic (no float).
    - _Requirements: 1.5, 1.7, 2.3, 2.4, 2.9, 2.11, 7.6, 9.1, 9.2, 9.3, 9.4, 9.5, 13.2, 13.5, 13.6, NFR-2, NFR-3, NFR-4, NFR-5, NFR-7_
    - **Files Modified**: `tests/unit/execution/test_reconciliation.py`
    - **Dependencies**: Tasks 7.1–7.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation.py -v -k "result_enum or unmatched or discrepancy or event_model or init or audit_conn or kill_switch or crash or pid_alive or collect_events or validate or contract_identity or net_virtual"`
    - **Estimated Complexity**: High

- [x] 8. Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/reconciliation.py` (zero violations), `pytest tests/unit/execution/test_reconciliation.py -x --tb=short` (zero failures), `lint-imports` (no cross-package contamination).

- [x] 9. Layer 4 — Order reconciliation (depends on Layer 3)
  - [x] 9.1 Implement `_reconcile_orders()` — open order matching by PermId
    - Implement `async _reconcile_orders(self) -> list[_UnmatchedOrder]`:
      - Call `mark_burned_orders()` on `ExecutionManager` to transition `PENDING_SUBMIT` orders with no `perm_id` to `BURNED`.
      - Call `gateway.request_open_orders()`. Collect events via `_collect_events("open_order_end")`.
      - Validate each event via `_validate_open_order_event()`. Skip invalid.
      - Query `order_audit` table for records with `status IN ('SUBMITTED', 'PARTIAL_FILL')`.
      - Match local records against broker orders by `perm_id`.
      - For matched orders: update local `order_audit` record fields (`filled_qty`, `remaining_qty`, `avg_fill_price`, `status`, `last_updated_at`).
      - For unmatched local records: collect into `_UnmatchedOrder` list for downstream fill recovery.
      - For unknown broker orders (no local match): log CRITICAL `[ORDER.MGMT]` "Unknown order on exchange", write incident, handle per `reconciliation_policy`.
      - Return list of unmatched local orders.
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, NFR-2, NFR-5, NFR-7_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Layer 3 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: High

  - [x] 9.2 Implement `_recover_downtime_fills()` — reqExecutions recovery
    - Implement `async _recover_downtime_fills(self, unmatched: list[_UnmatchedOrder]) -> None`:
      - Read `last_heartbeat_time` from `session_state` via `get_session_state()`.
      - Format time as `YYYYMMDD-HH:MM:SS` per ibapi requirements. If no `last_heartbeat_time` (first boot), use empty string.
      - Call `gateway.request_executions()` with `ExecutionFilter` time set.
      - Collect events via `_collect_events("exec_details_end")`.
      - Filter execution reports client-side: match by `PermId` against unmatched order set.
      - For matched executions: update `order_audit` record, apply fill to `VirtualLedger` via `on_fill()`, persist via `state_persistence.persist_fill()`.
      - For multiple fills on same order: apply sequentially for FIFO cost basis correctness.
      - Mark remaining unmatched orders as `CANCELLED` with `rejection_reason='cancelled_during_downtime'`.
      - Handle `commission_report` events: best-effort enrichment by `exec_id`. If no matching exec_details, log DEBUG and discard.
      - On `asyncio.TimeoutError`: treat affected orders as unresolvable, fall through to `reconciliation_policy`.
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 12.7, NFR-2, NFR-3, NFR-5, NFR-7_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: High

  - [x]* 9.3 Write unit tests for Layer 4 — Order reconciliation
    - Test `_reconcile_orders()` — all orders match: zero unmatched returned, audit records updated.
    - Test `_reconcile_orders()` — one local order missing from broker: returned as `_UnmatchedOrder`.
    - Test `_reconcile_orders()` — unknown broker order (no local match): CRITICAL logged, incident written.
    - Test `_reconcile_orders()` — unknown broker order under `auto_adopt`: continues. Under `halt_and_alert`: halts.
    - Test `_reconcile_orders()` — `PENDING_SUBMIT` orders burned before matching.
    - Test `_reconcile_orders()` — partial fill order: `filled_qty` and `remaining_qty` updated.
    - Test `_recover_downtime_fills()` — fill found: audit updated, ledger updated via `on_fill()`, persisted.
    - Test `_recover_downtime_fills()` — multiple fills for same order: applied sequentially.
    - Test `_recover_downtime_fills()` — no matching execution: order marked `CANCELLED`.
    - Test `_recover_downtime_fills()` — execution for unknown PermId: logged WARNING, ignored.
    - Test `_recover_downtime_fills()` — commission_report correlated by `exec_id`.
    - Test `_recover_downtime_fills()` — commission_report for unknown exec_id: logged DEBUG, discarded.
    - Test `_recover_downtime_fills()` — timeout: unresolvable orders fall to policy.
    - Test `_recover_downtime_fills()` — first boot (no `last_heartbeat_time`): uses empty string filter.
    - Use mock gateway that injects events into the reconciler's consumer queue.
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 12.7, NFR-2, NFR-5_
    - **Files Modified**: `tests/unit/execution/test_reconciliation.py`
    - **Dependencies**: Tasks 9.1, 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation.py -v -k "reconcile_orders or recover_downtime"`
    - **Estimated Complexity**: High

- [x] 10. Verify Layer 4
  - Ensure all checks pass: `ruff check src/execution/reconciliation.py` (zero violations), `pytest tests/unit/execution/test_reconciliation.py -x --tb=short` (zero failures).

- [x] 11. Layer 5 — Position reconciliation + policy enforcement (depends on Layer 4)
  - [x] 11.1 Implement `_reconcile_positions()` — algebraic sum comparison
    - Implement `async _reconcile_positions(self) -> list[_PositionDiscrepancy]`:
      - Call `gateway.request_positions()`. Collect events via `_collect_events("position_end", grace_period_sec=self._position_grace_period_sec)`.
      - Validate each event via `_validate_position_event()`. Skip invalid.
      - Build physical dict: `{Contract_Identity: Decimal(qty)}` using `to_execution_decimal()`.
      - Call `_compute_net_virtual_positions()` for virtual side.
      - Compare using exact `Decimal` equality (zero delta, no epsilon).
      - Filter out intentionally closed positions: skip virtual positions with `close_reason is not None`, `side == "FLAT"`, `quantity == 0` when broker has no matching Contract_Identity.
      - Call `state_persistence.get_intentionally_closed_positions()` to get a set of symbols with intentional closes. Use this to filter discrepancies before classifying.
      - Handle reverse case: intentionally closed but broker has position → discrepancy.
      - Classify discrepancies: `"broker_extra"`, `"virtual_extra"`, `"quantity_mismatch"`.
      - Perform secondary PermId cross-reference from `order_audit` as informational diagnostic.
      - Return list of `_PositionDiscrepancy`.
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 2.9, 2.10, 2.11, 5.3, 5.4, 5.5, NFR-2_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Layer 4 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: High

  - [x] 11.2 Implement `_apply_adoption()` and `_verify_after_adoption()`
    - Implement `_apply_adoption(self, discrepancies: list[_PositionDiscrepancy]) -> None`:
      - For `broker_extra`: assign to orphan strategy (`"orphan"`) in virtual ledger via `restore_position()`. Log WARNING `[ORDER.MGMT]`.
      - For `quantity_mismatch`: adjust the relevant strategy's position to match broker. Persist via `state_persistence.persist_position()`.
      - For `virtual_extra` (after reqExecutions recovery failed): zero the virtual position.
      - Write incident journal entry for each adoption. Trigger notification.
      - Record reconciliation audit entry with Contract_Identity, previous qty, broker qty, delta, PermId mapping.
    - Implement `_verify_after_adoption(self) -> list[_PositionDiscrepancy]`:
      - Re-run `_compute_net_virtual_positions()` comparison against the physical positions (already collected).
      - Single verification pass — NOT a loop.
      - Return remaining discrepancies (should be empty).
    - _Requirements: 6.3, 6.4, 6.5, 6.6, 6.7, 6.8_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: High

  - [x] 11.3 Implement `_notify()` and `_write_reconciliation_incident()` utility methods
    - Implement `async _notify(self, message: str, severity: str) -> None`:
      - If `self._notifier is None`, log at matching severity level and return.
      - Send via notifier with 10-second timeout. No retry on failure — log WARNING and continue.
    - Implement `_write_reconciliation_incident(self, event_type: str, details: dict) -> None`:
      - Delegate to `self._state_persistence._write_incident(event_type=event_type, details=details)`.
      - Catch `(sqlite3.Error, OSError)` — log WARNING, continue.
    - _Requirements: 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, NFR-5_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: Low

  - [x]* 11.4 Write unit tests for Layer 5 — Position reconciliation + policy
    - Test `_reconcile_positions()` — all match: zero discrepancies.
    - Test `_reconcile_positions()` — broker-extra position: classified as `"broker_extra"`.
    - Test `_reconcile_positions()` — virtual-extra position: classified as `"virtual_extra"`.
    - Test `_reconcile_positions()` — quantity mismatch: classified as `"quantity_mismatch"` with correct delta.
    - Test `_reconcile_positions()` — multi-strategy opposing positions: LONG 100 + SHORT 50 = net +50, matches broker +50, passes.
    - Test `_reconcile_positions()` — intentional close filtered: `close_reason="strategy_exit"`, flat, no broker pos → no discrepancy.
    - Test `_reconcile_positions()` — intentional close but broker has position → discrepancy raised.
    - Test `_reconcile_positions()` — secondary PermId cross-reference logged at INFO.
    - Test `_reconcile_positions()` — Decimal arithmetic used (no float).
    - Test `_apply_adoption()` — broker-extra: assigned to `"orphan"` strategy. WARNING logged.
    - Test `_apply_adoption()` — quantity mismatch: virtual adjusted to match broker. Persisted.
    - Test `_apply_adoption()` — incident journal written for each adoption.
    - Test `_verify_after_adoption()` — zero discrepancies after successful adoption.
    - Test `_verify_after_adoption()` — remaining discrepancy: escalation to FAILED.
    - Test `_notify()` with notifier: notification sent with 10s timeout.
    - Test `_notify()` with notifier=None: logged at matching severity, no error.
    - Test `_notify()` with delivery failure: WARNING logged, continues.
    - Test `_write_reconciliation_incident()` delegates to `_write_incident`. Catch errors gracefully.
    - _Requirements: 2.1, 2.5, 2.6, 2.7, 2.8, 2.9, 2.10, 2.11, 5.3, 5.4, 5.5, 6.3, 6.4, 6.5, 6.6, 6.7, 6.8, 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, NFR-2, NFR-5, NFR-7_
    - **Files Modified**: `tests/unit/execution/test_reconciliation.py`
    - **Dependencies**: Tasks 11.1–11.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation.py -v -k "reconcile_positions or apply_adoption or verify_after or notify or write_incident"`
    - **Estimated Complexity**: High

- [x] 12. Verify Layer 5
  - Ensure all checks pass: `ruff check src/execution/reconciliation.py` (zero violations), `pytest tests/unit/execution/test_reconciliation.py -x --tb=short` (zero failures).

- [x] 13. Layer 6 — Orchestrator run() method (depends on all above)
  - [x] 13.1 Implement `BootReconciler.run()` — full reconciliation sequence
    - Implement `async run(self) -> ReconciliationResult`:
      - Step 1: `_check_kill_switch()`.
      - Step 2: `_detect_previous_crash()` — read previous `session_state`, detect crash.
      - Step 3: `state_persistence.update_phase("reconciling")` — phase transition from `booting`.
      - Step 4: `execution_manager.mark_burned_orders()`.
      - Step 5: Verify `order_id_dispenser.is_seeded`. If not, CRITICAL log, set phase `crashed`, halt.
      - Step 6: Register as temporary consumer on gateway for event types: `position`, `position_end`, `open_order`, `open_order_end`, `order_status`, `exec_details`, `exec_details_end`, `commission_report`. Track registration for cleanup.
      - Step 7: `_reconcile_orders()` — order reconciliation.
      - Step 8: `_recover_downtime_fills(unmatched)` — reqExecutions recovery.
      - Step 9: `_reconcile_positions()` — position reconciliation.
      - Step 10: If discrepancies exist, apply `reconciliation_policy`:
        - `halt_and_alert`: log CRITICAL, write incident, send notification, set phase `crashed`, return `FAILED`.
        - `auto_adopt`: `_apply_adoption()`, then `_verify_after_adoption()`. If verification fails, escalate to `FAILED`.
      - Step 11: Deregister consumer.
      - Step 12: `state_persistence.update_phase("operational")` (or `"gap_filling"` if applicable).
      - Step 13: Log elapsed time. If > 15s, log WARNING `[ORDER.MGMT]`.
      - Step 14: Return `PASSED` or `ADOPTED`.
      - Error handling: wrap in try/finally for consumer deregistration. Catch `IBKRConnectionError`, `asyncio.TimeoutError`, `StateError`, `StateTransitionError` — all → `FAILED`.
      - `_check_kill_switch()` called at start of each major step (steps 1, 7, 8, 9, 10).
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 8.2, 8.4, 10.1, 10.2, 10.3, NFR-3, NFR-5, NFR-6, NFR-7_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Layers 0–5 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: High

  - [x]* 13.2 Write integration tests for full reconciliation flow with mocked gateway
    - Test EC-1 first-ever boot: no session_state, no positions. Reconciliation passes trivially. Result = `PASSED`.
    - Test EC-2 clean restart: `session_dirty=0, phase='stopped'`. No crash detected. Standard reconciliation passes. Result = `PASSED`.
    - Test EC-3 crash during trading: `dirty=1, phase='operational'`. Crash detected. Downtime fills recovered. Result = `PASSED` or `ADOPTED`.
    - Test EC-4 crash during reconciliation: `dirty=1, phase='reconciling'`. Re-runs from scratch.
    - Test EC-5 multi-strategy opposing positions: A long 100, B short 50, broker +50. Passes.
    - Test EC-6 kill switch during reconciliation: `kill_switch_event.set()` mid-sequence. Abort, phase='crashed', result = `FAILED`.
    - Test EC-7 TWS disconnect during reconciliation: `IBKRConnectionError` from `request_positions()`. Result = `FAILED`.
    - Test EC-8 reqExecutions timeout: unresolvable orders fall to policy.
    - Test EC-9 orphan broker position: auto_adopt assigns to `"orphan"`. Result = `ADOPTED`.
    - Test EC-10 intentional close: flat with `close_reason`. No discrepancy. Passes.
    - Test EC-11 partial fill during downtime: 60/100 filled. Audit and ledger updated.
    - Test EC-12 burned orders: `PENDING_SUBMIT` with no `perm_id` transitioned to `BURNED`.
    - Test EC-13 multiple downtime fills: 3 partial fills applied sequentially.
    - Test EC-15 zero positions, multiple open orders: position passes, orders re-associated.
    - Test halt_and_alert policy: discrepancy → `FAILED`, CRITICAL log, notification, `sys.exit(1)`.
    - Test auto_adopt verification failure: discrepancies remain after adoption → escalate to `FAILED`.
    - Test OrderIdDispenser not seeded: CRITICAL log, phase='crashed', result = `FAILED`.
    - Test consumer deregistered on success, on error, and on timeout.
    - Test elapsed time WARNING when > 15 seconds (mock time).
    - Use `MockGateway` that records outbound calls and injects response events. Real `StatePersistence` with `tmp_path` databases. Real `VirtualLedger`.
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 8.2, 8.4, 10.1, 10.2, 10.3, NFR-1, NFR-6_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_integration.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_integration.py -v`
    - **Estimated Complexity**: High

- [x] 14. Verify Layer 6
  - Ensure all checks pass: `ruff check src/execution/reconciliation.py` (zero violations), `pytest tests/unit/execution/test_reconciliation.py tests/unit/execution/test_reconciliation_integration.py -x --tb=short` (zero failures), ask the user if questions arise.

- [x] 15. Layer 7 — live.py wiring + package exports
  - [x] 15.1 Wire `BootReconciler` into `live.py` boot sequence
    - In `live.py`'s `_run_gateway()` (or equivalent boot function), after gateway connection and `nextValidId` callback:
      - Create `VirtualLedger()` externally (not inside `ExecutionManager`).
      - Create `BootReconciler(context, gateway, ledger, state_persistence, execution_manager, notifier, kill_switch_event)`.
      - Call `result = await reconciler.run()`.
      - If `result == ReconciliationResult.FAILED`: process exits (already handled inside `run()`).
      - If `result == ReconciliationResult.PASSED` or `ADOPTED`: proceed to operational phase.
      - Pass the same `ledger` instance to `ExecutionManager(... ledger=ledger)`.
    - _Requirements: 7.1, 7.3, 7.4, 10.1, 10.2, 10.3, 10.4, 13.1_
    - **Files Modified**: `live.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `ruff check live.py`
    - **Estimated Complexity**: Medium

  - [x] 15.2 Update `src/execution/__init__.py` exports
    - Add `BootReconciler` and `ReconciliationResult` to imports and `__all__` in `src/execution/__init__.py`.
    - Keep alphabetically sorted.
    - _Requirements: NFR-8_
    - **Files Modified**: `src/execution/__init__.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/__init__.py && lint-imports`
    - **Estimated Complexity**: Low

- [x] 16. Verify Layer 7
  - Ensure all checks pass: `ruff check live.py src/execution/__init__.py` (zero violations), `pytest tests/ -x --tb=short` (zero regressions across full suite), `lint-imports` (all contracts pass), ask the user if questions arise.

- [x] 17. Layer 8 — Property-based tests (all 12 correctness properties)
  - [x]* 17.1 Write property test for phase transition validity (Property 1)
    - **Property 1: Phase Transition Validity** — for any `(from_phase, to_phase)` pair drawn from the complete set of session phases (`booting`, `reconciling`, `gap_filling`, `operational`, `shutting_down`, `stopped`, `crashed`), `update_phase()` SHALL succeed if and only if the pair appears in the valid transitions dict OR `to_phase == "crashed"`. All other pairs SHALL raise `StateTransitionError` with no database mutation.
    - Generate all 49 possible `(from_phase, to_phase)` pairs. For each: set up session_state in `from_phase`, attempt `update_phase(to_phase)`. Assert success for valid pairs, `StateTransitionError` for invalid. Verify DB unchanged on rejection.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 1: Phase Transition Validity`
    - **Validates: Requirements 1.3**
    - _Requirements: 1.3_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_properties.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_1"`
    - **Estimated Complexity**: Medium

  - [x]* 17.2 Write property test for schema migration idempotence (Property 2)
    - **Property 2: Schema Migration Idempotence** — for any initial `session_state` table schema (with or without the `phase`, `pid`, `active_strategies` columns in any combination), calling `_migrate_session_state()` N times (N ≥ 1) SHALL always result in a table containing all three new columns. The second and subsequent calls SHALL be safe no-ops.
    - Create databases with varying initial schemas via Hypothesis (all/some/no columns present). Run migration 1–5 times. Assert all three columns present after each run. Assert no errors, no duplicate columns, no data loss.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 2: Schema Migration Idempotence`
    - **Validates: Requirements 1.1, 1.8**
    - _Requirements: 1.1, 1.8_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_2"`
    - **Estimated Complexity**: Medium

  - [x]* 17.3 Write property test for crash detection completeness (Property 3)
    - **Property 3: Crash Detection Completeness** — for any session phase value drawn from `{booting, reconciling, gap_filling, operational, shutting_down, crashed}` combined with `session_dirty=1`, `_detect_previous_crash()` SHALL classify this as a prior crash and write an incident. `(session_dirty=1, phase='stopped')` SHALL NOT trigger crash detection.
    - Generate `(phase, session_dirty)` pairs via Hypothesis. Set up session_state, call `_detect_previous_crash()`. Assert crash detected for all dirty+non-stopped combos. Assert no crash for dirty+stopped.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 3: Crash Detection Completeness`
    - **Validates: Requirements 1.5, 9.1, 9.5**
    - _Requirements: 1.5, 9.1, 9.5_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_properties.py`
    - **Dependencies**: Task 7.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_3"`
    - **Estimated Complexity**: Medium

  - [x]* 17.4 Write property test for active strategies JSON round-trip (Property 4)
    - **Property 4: Active Strategies JSON Round-Trip** — for any list of valid strategy names (matching `[a-z][a-z0-9_]*`, 1-64 chars), serializing to the `active_strategies` TEXT column as JSON and reading back SHALL produce an identical list. Empty lists round-trip to `'[]'`.
    - Generate random lists of valid strategy names via Hypothesis. Write to session_state, read back, assert identical.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 4: Active Strategies JSON Round-Trip`
    - **Validates: Requirements 1.6**
    - _Requirements: 1.6_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_properties.py`
    - **Dependencies**: Task 3.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_4"`
    - **Estimated Complexity**: Low

  - [x]* 17.5 Write property test for net virtual position algebraic sum (Property 5)
    - **Property 5: Net Virtual Position Algebraic Sum** — for any set of virtual positions across N strategies (N ≥ 1) where each position has a `Decimal` quantity, the net per Contract_Identity SHALL equal the algebraic sum computed in `Decimal` with no float intermediate.
    - Generate random sets of `VirtualPosition` instances across multiple strategies via Hypothesis. Restore into ledger. Call `_compute_net_virtual_positions()`. Assert each Contract_Identity's net equals the `Decimal` sum.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 5: Net Virtual Position Algebraic Sum`
    - **Validates: Requirements 2.3, 2.4, 2.11**
    - _Requirements: 2.3, 2.4, 2.11_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_properties.py`
    - **Dependencies**: Task 7.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_5"`
    - **Estimated Complexity**: Medium

  - [x]* 17.6 Write property test for discrepancy classification correctness (Property 6)
    - **Property 6: Discrepancy Classification Correctness** — for any pair of `(net_virtual, physical)` dicts, each discrepancy SHALL be classified as exactly one of `"broker_extra"`, `"virtual_extra"`, or `"quantity_mismatch"`. Matching quantities produce zero discrepancies.
    - Generate random position dicts via Hypothesis. Run classification logic. Assert each discrepancy has exactly one type. Assert zero discrepancies when all match.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 6: Discrepancy Classification Correctness`
    - **Validates: Requirements 2.5, 2.6, 2.7, 2.8**
    - _Requirements: 2.5, 2.6, 2.7, 2.8_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_properties.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_6"`
    - **Estimated Complexity**: Medium

  - [x]* 17.7 Write property test for intentional close filtering (Property 7)
    - **Property 7: Intentional Close Filtering** — for any virtual position with `close_reason is not None`, `side == "FLAT"`, `quantity == 0`, if broker has no position for that Contract_Identity, no discrepancy raised. If broker DOES have a position, discrepancy raised.
    - Generate random intentionally-closed positions via Hypothesis. Test both cases (broker absent, broker present). Assert correct filtering.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 7: Intentional Close Filtering`
    - **Validates: Requirements 5.3, 5.4, 5.5**
    - _Requirements: 5.3, 5.4, 5.5_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_properties.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_7"`
    - **Estimated Complexity**: Medium

  - [x]* 17.8 Write property test for order matching by PermId set partition (Property 8)
    - **Property 8: Order Matching by PermId (Set Partition)** — for any set of local records L and broker orders B, PermId matching SHALL partition the union into three disjoint sets: `matched`, `unmatched_local`, `unknown_broker`. The sets are exhaustive and pairwise disjoint.
    - Generate random sets of PermIds for local and broker via Hypothesis. Run matching. Assert three sets are disjoint and exhaustive.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 8: Order Matching by PermId (Set Partition)`
    - **Validates: Requirements 3.3, 3.4, 3.5, 3.6, 4.1, 4.2**
    - _Requirements: 3.3, 3.4, 3.5, 3.6, 4.1, 4.2_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_8"`
    - **Estimated Complexity**: Medium

  - [x]* 17.9 Write property test for auto-adopt verification invariant (Property 9)
    - **Property 9: Auto-Adopt Verification Invariant** — for any set of discrepancies resolved via auto-adopt, the single verification re-comparison SHALL produce zero remaining discrepancies. If any remain, escalate to `FAILED`.
    - Generate random discrepancy sets via Hypothesis. Apply adoption. Run verification. Assert zero remaining.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 9: Auto-Adopt Verification Invariant`
    - **Validates: Requirements 6.4, 6.7**
    - _Requirements: 6.4, 6.7_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_properties.py`
    - **Dependencies**: Task 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_9"`
    - **Estimated Complexity**: Medium

  - [x]* 17.10 Write property test for OrderIdDispenser seeded flag monotonicity (Property 10)
    - **Property 10: OrderIdDispenser Seeded Flag Monotonicity** — for any sequence of N ≥ 1 calls to `seed()`, `is_seeded` SHALL be `False` before the first call and `True` after every call. Once `True`, never reverts to `False`.
    - Generate random sequences of `seed()` calls with valid positive integers via Hypothesis. Assert `is_seeded` transitions monotonically.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 10: OrderIdDispenser Seeded Flag Monotonicity`
    - **Validates: Requirements 8.2, 8.3**
    - _Requirements: 8.2, 8.3_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_properties.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_10"`
    - **Estimated Complexity**: Low

  - [x]* 17.11 Write property test for event validation accepts valid, rejects invalid (Property 11)
    - **Property 11: Event Validation Accepts Valid, Rejects Invalid** — for any event dict with all required fields present and valid types, validators return `True`. For any dict missing or wrong-typed fields, validators return `False` and log WARNING.
    - Generate random event dicts via Hypothesis (valid and invalid). Assert correct accept/reject behavior for all three validators.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 11: Event Validation Accepts Valid, Rejects Invalid`
    - **Validates: Requirements 13.6**
    - _Requirements: 13.6_
    - **Files Modified**: `tests/unit/execution/test_reconciliation_properties.py`
    - **Dependencies**: Task 7.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_11"`
    - **Estimated Complexity**: Medium

  - [x]* 17.12 Write property test for gateway callback field preservation (Property 12)
    - **Property 12: Gateway Callback Field Preservation** — for any valid `execDetails` callback invocation, the event dict pushed to janus SHALL contain all fields extracted from callback arguments. No field omitted or altered.
    - Generate random execution callback data via Hypothesis. Call `execDetails()` on mock gateway. Assert all fields present in the pushed event dict with correct values.
    - Tag test exactly: `# Feature: boot-reconciliation, Property 12: Gateway Callback Field Preservation`
    - **Validates: Requirements 12.2, 12.3**
    - _Requirements: 12.2, 12.3_
    - **Files Modified**: `tests/unit/gateway/test_gateway_executions.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_reconciliation_properties.py -v -k "property_12"`
    - **Estimated Complexity**: Medium

- [x] 18. Verify Layer 8
  - Ensure all checks pass: `pytest tests/unit/execution/test_reconciliation_properties.py -v` (all 12 property tests pass), `ruff check tests/` (zero violations), ask the user if questions arise.

- [x] 19. Layer 9 — Deferred live integration tests
  - [x]* 19.1 Stub live integration tests with `@pytest.mark.requires_tws`
    - Create `tests/integration/execution/test_reconciliation_live.py` with test stubs for:
      - `test_reqpositions_roundtrip` — real `reqPositions()` → collect → verify response format.
      - `test_reqallopenorders_roundtrip` — real `reqAllOpenOrders()` → collect → verify format.
      - `test_reqexecutions_roundtrip` — real `reqExecutions()` → collect → verify format.
      - `test_full_reconciliation_paper_mode` — connect paper, run full `BootReconciler.run()`.
    - All tests marked `@pytest.mark.requires_tws`, skipped by default.
    - Each stub contains a `pytest.skip("Deferred until TWS connection available")` body.
    - _Requirements: NFR-1_
    - **Files Modified**: `tests/integration/execution/test_reconciliation_live.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `pytest tests/integration/execution/test_reconciliation_live.py -v` (all skipped, zero errors)
    - **Estimated Complexity**: Low

- [x] 20. Final verification
  - Ensure all checks pass: `ruff check .` (zero violations), `ruff format --check .` (zero violations), `pytest tests/ -x --tb=short` (zero failures across full suite), `lint-imports` (all contracts pass), ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints (verification gates) ensure incremental validation after each layer
- Property tests validate universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All tests run without a live TWS connection (mock-first per spec_generation_framework.md §5a)
- Live integration tests are deferred behind `@pytest.mark.requires_tws`
- The `MockGateway` pattern injects events directly into the reconciler's `asyncio.Queue` — no real ibapi connection needed

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.0", "1.1", "1.2", "1.3", "5.1", "5.4"] },
    { "id": 1, "tasks": ["1.4", "1.5", "5.2", "5.3"] },
    { "id": 2, "tasks": ["1.6", "5.5"] },
    { "id": 3, "tasks": ["3.1", "3.2"] },
    { "id": 4, "tasks": ["3.3", "3.4", "3.5", "3.6"] },
    { "id": 5, "tasks": ["3.7"] },
    { "id": 6, "tasks": ["7.1"] },
    { "id": 7, "tasks": ["7.2", "7.5"] },
    { "id": 8, "tasks": ["7.3", "7.4"] },
    { "id": 9, "tasks": ["7.6"] },
    { "id": 10, "tasks": ["9.1"] },
    { "id": 11, "tasks": ["9.2", "11.3"] },
    { "id": 12, "tasks": ["9.3"] },
    { "id": 13, "tasks": ["11.1"] },
    { "id": 14, "tasks": ["11.2"] },
    { "id": 15, "tasks": ["11.4"] },
    { "id": 16, "tasks": ["13.1"] },
    { "id": 17, "tasks": ["13.2", "15.1", "15.2"] },
    { "id": 18, "tasks": ["17.1", "17.2", "17.3", "17.4", "17.5", "17.10", "17.11", "17.12"] },
    { "id": 19, "tasks": ["17.6", "17.7", "17.8"] },
    { "id": 20, "tasks": ["17.9"] },
    { "id": 21, "tasks": ["19.1"] }
  ]
}
```

# Implementation Plan: Manual Position Close Detection (Feature 9.2)

## Overview

Layered implementation of operator position management commands (flatten/reduce via CLI and API) and a periodic position monitor that detects external position changes (TWS desktop, IBKR mobile, broker-initiated margin liquidation). Layer 0 extracts shared reconciliation utilities from `BootReconciler` into `src/execution/_position_utils.py` (zero internal coupling) and extends `SystemConfig` with `MonitoringConfig`. Layer 1 extends `ExecutionManager` with `is_exit_order` pass-through, `_symbol_adjustment_locks` for atomic external-close adjustment, and `submit_operator_command()` for flatten/reduce signal construction. Layer 2 creates `src/execution/position_commands.py` with `PositionCommandHandler` (flatten/reduce validation and delegation). Layer 3 creates `src/execution/position_monitor.py` with the core polling loop, position collection, and discrepancy classification via batched `reqExecutions()`. Layer 4 implements the external close response protocol (pro-rata ledger adjustment, persistence, state transitions, rollback on failure, notification). Layer 5 creates `src/dashboard/position_routes.py` with a minimal FastAPI server hosting two REST endpoints. Layer 6 wires everything into `live.py` (subcommands, TaskGroup tasks, CLI handler, package exports). Layer 7 implements all 14 correctness property tests from the design document via Hypothesis. Layer 8 stubs deferred live integration tests behind `@pytest.mark.requires_tws`.

## Tasks

- [x] 1. Layer 0 — Leaf modifications (shared utilities extraction + config schema)
  - [x] 1.1 Create `src/execution/_position_utils.py` with three extracted utility functions
    - Create module with docstring, imports, module-level `logger = logging.getLogger(__name__)`.
    - Add `_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}`.
    - Add `DEFAULT_IDENTITY_SUFFIX: tuple[str, str, str] = ("STK", "SMART", "USD")`.
    - Implement `validate_position_event(event: dict[str, Any]) -> bool`:
      - Check `contract` dict with `symbol`, `secType`, `exchange`, `currency` (all strings).
      - Check `position` is numeric. Check `avg_cost` is numeric.
      - Return `True` if valid, `False` (with WARNING log) if not.
      - Logic extracted verbatim from `BootReconciler._validate_position_event()`.
    - Implement `build_contract_identity(contract_dict: dict[str, Any]) -> tuple[str, str, str, str]`:
      - Extract `(symbol, secType, exchange, currency)` from the contract dict.
      - Logic extracted verbatim from `BootReconciler._build_contract_identity()`.
    - Implement `compute_net_virtual_positions(ledger, physical_identity_map=None) -> dict[tuple[str, str, str, str], Decimal]`:
      - Iterate all strategies in `ledger.get_all_positions()`.
      - Map each symbol to its contract identity via `physical_identity_map` (falls back to `DEFAULT_IDENTITY_SUFFIX` when unmapped).
      - Sum quantities using `Decimal` arithmetic via `to_execution_decimal()`.
      - Logic mirrors `BootReconciler._compute_net_virtual_positions()` but accepts `physical_identity_map` parameter instead of reading from `self._last_physical_positions`.
    - Add `__all__` listing all four public names alphabetically.
    - _Requirements: 6.4, 11.2, 11.3_
    - **Files Modified**: `src/execution/_position_utils.py` (NEW)
    - **Dependencies**: None (standalone module)
    - **Testing Criteria**: `ruff check src/execution/_position_utils.py`
    - **Estimated Complexity**: Medium

  - [x] 1.2 Refactor `BootReconciler` private methods to delegate to `_position_utils` functions
    - Import `validate_position_event`, `build_contract_identity`, `compute_net_virtual_positions` from `src.execution._position_utils`.
    - Replace the body of `_validate_position_event()` with a delegation call to `_position_utils.validate_position_event()`.
    - Replace the body of `_build_contract_identity()` with a delegation call to `_position_utils.build_contract_identity()`.
    - Replace the body of `_compute_net_virtual_positions()` with a call to `_position_utils.compute_net_virtual_positions(self._ledger, self._last_physical_positions)`.
    - Remove `_DEFAULT_IDENTITY_SUFFIX` class constant (callers use `_position_utils.DEFAULT_IDENTITY_SUFFIX`).
    - Private methods become thin wrappers — public behavior unchanged.
    - _Requirements: 11.2_
    - **Files Modified**: `src/execution/reconciliation.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/reconciliation.py`
    - **Estimated Complexity**: Medium

  - [x] 1.3 Add `MonitoringConfig` Pydantic model to `src/core/config.py` and wire into `SystemConfig`
    - Add `MonitoringConfig(BaseModel)` with `model_config = {"frozen": True}`:
      - `position_poll_interval_sec: int = Field(default=30, ge=5, le=300)`
      - `position_monitor_enabled: bool = True`
      - `api_port: int = Field(default=8421, ge=1024, le=65535)`
    - Add `monitoring: MonitoringConfig = Field(default_factory=MonitoringConfig)` to `SystemConfig`.
    - _Requirements: 1.1, 1.3, 1.4, 1.5_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (leaf config model)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x]* 1.4 Write unit tests for Layer 0 modifications
    - Test `validate_position_event()` accepts valid position event with all required fields.
    - Test `validate_position_event()` rejects event missing `contract` dict.
    - Test `validate_position_event()` rejects event with non-numeric `position`.
    - Test `build_contract_identity()` extracts correct 4-tuple from contract dict.
    - Test `compute_net_virtual_positions()` — single strategy: net equals position qty.
    - Test `compute_net_virtual_positions()` — multi-strategy opposing: LONG 100 + SHORT 50 = net +50.
    - Test `compute_net_virtual_positions()` — uses `Decimal` arithmetic (no float).
    - Test `compute_net_virtual_positions()` — with `physical_identity_map` override.
    - Test `compute_net_virtual_positions()` — without `physical_identity_map` (falls back to `DEFAULT_IDENTITY_SUFFIX`).
    - Verify zero regressions in ALL existing reconciliation tests by running the full reconciliation test suite.
    - Test `MonitoringConfig()` defaults: `position_poll_interval_sec=30`, `position_monitor_enabled=True`, `api_port=8421`.
    - Test `MonitoringConfig(position_poll_interval_sec=4)` rejected (below `ge=5`).
    - Test `MonitoringConfig(position_poll_interval_sec=301)` rejected (above `le=300`).
    - Test `MonitoringConfig(api_port=1023)` rejected (below `ge=1024`).
    - Test `SystemConfig` with default `monitoring` section parses correctly.
    - Test `SystemConfig` with explicit `monitoring` section from YAML.
    - _Requirements: 1.1, 1.3, 1.4, 6.4, 11.2, 11.3, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_position_utils.py` (NEW), `tests/unit/core/test_config.py`
    - **Dependencies**: Tasks 1.1–1.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_utils.py tests/unit/core/test_config.py tests/unit/execution/test_reconciliation.py tests/unit/execution/test_reconciliation_integration.py tests/unit/execution/test_reconciliation_properties.py -v --tb=short`
    - **Estimated Complexity**: Medium

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/execution/_position_utils.py src/execution/reconciliation.py src/core/config.py` (zero violations), `pytest tests/unit/execution/ tests/unit/core/ -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 3. Layer 1 — ExecutionManager extensions (depends on Layer 0)
  - [x] 3.1 Add `is_exit_order: bool = False` parameter to `submit_signal()` and wire through to risk gate
    - Add `is_exit_order: bool = False` keyword parameter to `submit_signal()` method signature (after `strategy_type`).
    - Replace the hardcoded `is_exit_order=False` in the `self._risk_gate.evaluate()` call (currently at line ~1035) with the new parameter value.
    - No other logic changes — the parameter is passed through transparently.
    - _Requirements: 2.4, 3.6_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Layer 0 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Low

  - [x] 3.2 Add `_symbol_adjustment_locks` field and lock check in `submit_signal()`
    - Add `symbol_adjustment_locks: dict[str, asyncio.Event] | None = None` keyword parameter to `ExecutionManager.__init__()`. Store as `self._symbol_adjustment_locks = symbol_adjustment_locks if symbol_adjustment_locks is not None else {}`. When `None` (default), creates an empty dict for backward compatibility. When provided, shares the dict instance with `PositionMonitor` for symbol locking during external close adjustments.
    - In `submit_signal()`, after the signal validation steps and before the `self._risk_gate.evaluate()` call, insert a lock check:
      - If `symbol` is in `self._symbol_adjustment_locks` and the `asyncio.Event` is not set, await it with a 5-second timeout via `asyncio.wait_for()`.
      - On timeout, return `OrderResult(status="rejected", rejection_reason="symbol_locked_during_external_close_adjustment")`.
    - When `self._symbol_adjustment_locks` is empty (default) or the symbol is not present, no blocking occurs. No `hasattr` check needed — the field always exists after `__init__`.
    - _Requirements: 8.11_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Medium

  - [x] 3.3 Implement `submit_operator_command()` method on `ExecutionManager`
    - Add `async def submit_operator_command(self, *, strategy_name, symbol, target_quantity: Decimal, current_side: str, source: str = "cli") -> OrderResult`:
      - Determine signal direction: for flatten (target=0) use signal opposite to `current_side` (`-1` if LONG, `1` if SHORT); for reduce to non-zero use signal same as `current_side` (`1` if LONG, `-1` if SHORT).
      - Construct `SignalOutput` with `confidence=1.0`, `target_position_size=float(target_quantity)`, placeholder `stop_loss_price=float(avg_entry_price * Decimal("0.5"))`, `take_profit_price=float(avg_entry_price * Decimal("1.5"))`.
      - Look up `avg_entry_price` from the virtual ledger position.
      - Construct the contract using `EquityContract(symbol=symbol, exchange="SMART", currency="USD")` as default.
      - Call `self.submit_signal()` with `timeframe="1 day"` (Gate 4 freshness=`None`, always fresh), `bracket_policy=BracketPolicy.EXEMPT` (Gate 9 skipped), `is_exit_order=True` (Gate 3 no-fly permits exits, Gate 8 price cap skipped), `bar_close_time=datetime.now(UTC)`, `last_price=float(avg_entry_price)`.
    - _Requirements: 2.3, 2.4, 2.5, 2.6, 3.4, 3.5, 3.6, 10.1_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: High

  - [x]* 3.4 Write unit tests for Layer 1 ExecutionManager extensions
    - Test `submit_signal()` with `is_exit_order=True` passes the flag through to `risk_gate.evaluate()`.
    - Test `submit_signal()` with default `is_exit_order=False` — backward compatible.
    - Test symbol lock: `submit_signal()` blocks when symbol is in the injected `symbol_adjustment_locks` dict and event is not set.
    - Test symbol lock: `submit_signal()` proceeds immediately when event IS set in the injected dict.
    - Test symbol lock: `submit_signal()` returns rejected on 5-second timeout with injected locked symbol.
    - Test symbol lock: `submit_signal()` proceeds when symbol is NOT in the injected locks dict.
    - Test `submit_operator_command()` flatten from LONG — constructs signal with value `-1`, `target_position_size=0.0`.
    - Test `submit_operator_command()` flatten from SHORT — constructs signal with value `1`, `target_position_size=0.0`.
    - Test `submit_operator_command()` reduce from LONG with residual — signal value `1`, `target_position_size=float(residual)`.
    - Test `submit_operator_command()` reduce from SHORT with residual — signal value `-1`, `target_position_size=float(residual)`.
    - Test `submit_operator_command()` uses `BracketPolicy.EXEMPT` and `is_exit_order=True`.
    - Test `submit_operator_command()` uses `timeframe="1 day"`.
    - Test `submit_operator_command()` placeholder SL/TP pass `Field(gt=0)` validation.
    - _Requirements: 2.3, 2.4, 2.5, 3.4, 3.5, 8.11, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_execution.py`
    - **Dependencies**: Tasks 3.1–3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_execution.py -v -k "is_exit_order or symbol_lock or submit_operator_command"`
    - **Estimated Complexity**: High

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/execution/execution.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 5. Layer 2 — PositionCommandHandler (depends on Layer 1)
  - [x] 5.1 Create `src/execution/position_commands.py` with `CommandResult` dataclass and `PositionCommandHandler` class skeleton
    - Create module with docstring, imports, module-level logger.
    - Add `_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}`.
    - Add `_SYMBOL_PATTERN: re.Pattern[str] = re.compile(r"^[A-Z0-9._-]{1,20}$")`.
    - Implement `CommandResult` frozen dataclass with fields: `status: str` ("submitted" | "rejected" | "no_action" | "error"), `order_id: int | None = None`, `reason: str | None = None`.
    - Implement `PositionCommandHandler.__init__(self, execution_manager, ledger, state_persistence, *, audit_db_path=None)`.
    - Add `__all__` listing `CommandResult` and `PositionCommandHandler`.
    - _Requirements: 2.1, 3.1, 11.3_
    - **Files Modified**: `src/execution/position_commands.py` (NEW)
    - **Dependencies**: Layer 1 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_commands.py`
    - **Estimated Complexity**: Low

  - [x] 5.2 Implement `flatten()` method on `PositionCommandHandler`
    - Implement `async def flatten(self, strategy_name, symbol, *, source="cli") -> CommandResult`:
      - Step 1: Validate symbol against `_SYMBOL_PATTERN`. Return rejected if invalid.
      - Step 2: Verify strategy exists via `state_persistence.get_state()`. Catch `KeyError` → return rejected ("strategy_not_found").
      - Step 3: Look up position via `ledger.get_position(strategy_name, symbol)`.
      - Step 4: If quantity is zero → return `CommandResult(status="no_action")`.
      - Step 5: Check for in-flight flatten order in `order_audit` table: `SELECT COUNT(*) FROM order_audit WHERE strategy_name=? AND symbol=? AND status IN ('SUBMITTED','PARTIAL_FILL') AND rejection_reason LIKE 'operator_%'`. If found → return rejected ("flatten_already_in_flight").
      - Step 6: Record `risk_event` with `event_type="graceful_pause"`, `reason=f"operator_{source}_flatten_command"` (best-effort — log WARNING on failure, proceed).
      - Step 7: Call `execution_manager.submit_operator_command(strategy_name=..., symbol=..., target_quantity=Decimal("0"), current_side=position.side, source=source)`.
      - Step 8: Map `OrderResult` to `CommandResult` and return.
    - _Requirements: 2.1, 2.2, 2.3, 2.5, 2.6, 2.7, 2.8, 2.9, 2.10, 2.11, 10.5_
    - **Files Modified**: `src/execution/position_commands.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_commands.py`
    - **Estimated Complexity**: High

  - [x] 5.3 Implement `reduce()` method on `PositionCommandHandler`
    - Implement `async def reduce(self, strategy_name, symbol, quantity: float, *, source="cli") -> CommandResult`:
      - Step 1: Validate symbol against `_SYMBOL_PATTERN`.
      - Step 2: Validate quantity: `math.isfinite(quantity)` and `quantity > 0`.
      - Step 3: Verify strategy exists and is in `active` or `paused` state via `state_persistence.get_state()`. Reject if not found or wrong state.
      - Step 4: Look up position via `ledger.get_position()`. If side is `FLAT` → rejected ("no_position").
      - Step 5: If `Decimal(str(quantity)) > abs(current_position.quantity)` → rejected ("exceeds_position") with message including requested qty and current absolute position.
      - Step 6: Compute `target_quantity = abs(current_position.quantity) - Decimal(str(quantity))`.
      - Step 7: Record `risk_event` (best-effort, same as flatten).
      - Step 8: Call `execution_manager.submit_operator_command(strategy_name=..., symbol=..., target_quantity=target_quantity, current_side=position.side, source=source)`.
      - Step 9: Map `OrderResult` to `CommandResult` and return.
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 10.5_
    - **Files Modified**: `src/execution/position_commands.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_commands.py`
    - **Estimated Complexity**: High

  - [x]* 5.4 Write unit tests for Layer 2 PositionCommandHandler
    - Test `flatten()` — strategy exists, LONG position → `CommandResult(status="submitted")`.
    - Test `flatten()` — strategy exists, SHORT position → `CommandResult(status="submitted")`.
    - Test `flatten()` — strategy not found → rejected ("strategy_not_found").
    - Test `flatten()` — invalid symbol format → rejected (validation error).
    - Test `flatten()` — quantity is zero (FLAT) → `CommandResult(status="no_action")`.
    - Test `flatten()` — in-flight flatten exists → rejected ("flatten_already_in_flight").
    - Test `flatten()` — risk_event write failure → WARNING logged, flatten proceeds.
    - Test `flatten()` — submit_operator_command fails → result contains failure reason.
    - Test `reduce()` — valid reduce by partial quantity → submitted.
    - Test `reduce()` — quantity exceeds position → rejected ("exceeds_position").
    - Test `reduce()` — quantity exactly equals position → submitted (results in flat).
    - Test `reduce()` — FLAT position → rejected ("no_position").
    - Test `reduce()` — quantity is zero → rejected (validation).
    - Test `reduce()` — quantity is negative → rejected (validation).
    - Test `reduce()` — quantity is NaN or Inf → rejected (validation).
    - Test `reduce()` — strategy not in `active` or `paused` state → rejected.
    - Test `reduce()` — invalid symbol format → rejected.
    - _Requirements: 2.1, 2.2, 2.3, 2.7, 2.8, 2.9, 2.10, 2.11, 3.1, 3.2, 3.3, 3.7, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_position_commands.py` (NEW)
    - **Dependencies**: Tasks 5.1–5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_commands.py -v`
    - **Estimated Complexity**: High

- [x] 6. Verify Layer 2
  - Ensure all checks pass: `ruff check src/execution/position_commands.py` (zero violations), `pytest tests/unit/execution/test_position_commands.py -x --tb=short` (zero failures), `lint-imports` (all contracts pass).

- [x] 7. Layer 3 — PositionMonitor core (depends on Layer 0)
  - [x] 7.1 Create `src/execution/position_monitor.py` with class skeleton, constants, and consumer registration
    - Create module with docstring, imports from `_position_utils`, module-level logger.
    - Add `_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}` and `_DOMAIN_CORE: dict[str, str] = {"domain": "[SYSTEM.CORE]"}`.
    - Implement `DiscrepancyClassification` frozen dataclass with fields: `symbol`, `virtual_qty: Decimal`, `physical_qty: Decimal`, `delta: Decimal`, `classification: str`, `matched_perm_ids: list[int]`.
    - Implement `PositionMonitor.__init__(self, *, context, gateway, ledger, state_persistence, execution_manager, kill_switch_event, shutdown_event, notifier=None)`:
      - Store all dependencies. Extract `_poll_interval` from `config.monitoring.position_poll_interval_sec`.
      - Initialize `_consumer_queue: asyncio.Queue[dict[str, Any]]`, `_consumer_registered: bool = False`, `_last_check_time: datetime | None = None`, `_consecutive_timeout_count: int = 0`, `_consecutive_exception_count: int = 0`, `_timing_lag_counters: dict[str, int] = {}`.
      - Store `self._symbol_adjustment_locks` from the required `symbol_adjustment_locks: dict[str, asyncio.Event]` constructor parameter. This is the SAME dict instance injected into `ExecutionManager` from `live.py` — shared via constructor injection, not private attribute access (contracts.md §1).
    - Add class constants: `_MONITOR_EVENT_TYPES`, `_POSITION_END_TIMEOUT_DIVISOR`, `_POSITION_END_TIMEOUT_MAX`, `_MAX_CONSECUTIVE_TIMEOUTS`, `_MAX_CONSECUTIVE_EXCEPTIONS`, `_EXEC_RESPONSE_TIMEOUT`, `_EXEC_RETRY_DELAY`, `_STALE_TIMING_LAG_THRESHOLD`.
    - Implement `_register_consumer()` and `_deregister_consumer()` methods using `gateway.register_consumer()` / `gateway.deregister_consumer()`.
    - Add `__all__` listing `DiscrepancyClassification` and `PositionMonitor`.
    - _Requirements: 6.1, 6.8, 6.9, 11.1, 11.6_
    - **Files Modified**: `src/execution/position_monitor.py` (NEW)
    - **Dependencies**: Layer 0 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_monitor.py`
    - **Estimated Complexity**: Medium

  - [x] 7.2 Implement `run()` main loop and `_poll_cycle()` on PositionMonitor
    - Implement `async def run(self) -> None`:
      - Register as gateway consumer. On failure → log CRITICAL with `[SYSTEM.CORE]`, write incident, do NOT start polling (Req 6 AC-9).
      - Enter polling loop: `while not self._shutdown_event.is_set()`.
      - Sleep for `self._poll_interval` seconds via `asyncio.wait_for(self._shutdown_event.wait(), timeout=self._poll_interval)` to allow early wakeup on shutdown.
      - Before each cycle: check `kill_switch_event.is_set()` → skip. Check `gateway.is_connected` → skip if False (log DEBUG). Check session phase is `"operational"` → skip if not.
      - Call `_poll_cycle()`. Catch and handle exceptions per error matrix.
      - On exit: deregister consumer in `finally` block.
    - Implement `async def _poll_cycle(self) -> None`:
      - Call `gateway.request_positions()`. On exception → increment `_consecutive_exception_count`, skip cycle. If 3 consecutive → escalate to CRITICAL, halt loop.
      - Call `_collect_positions()` to gather physical positions. On timeout → increment `_consecutive_timeout_count`, discard, retry next interval. If 3 consecutive → CRITICAL + notification.
      - Reset timeout/exception counters on success.
      - Compute net virtual positions via `compute_net_virtual_positions(self._ledger, physical_identity_map)`.
      - Compare physical vs virtual for the union of all symbols. Detect discrepancies.
      - If discrepancies found → call `_classify_discrepancies()` → `_handle_external_close()` for confirmed external closes.
      - Log per-symbol classification: DEBUG if match, INFO for timing lag, WARNING for broker-extra, CRITICAL for external close.
      - Update `_last_check_time = datetime.now(UTC)`.
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 6.8, 11.5, 11.7_
    - **Files Modified**: `src/execution/position_monitor.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_monitor.py`
    - **Estimated Complexity**: High

  - [x] 7.3 Implement `_collect_positions()` with dynamic timeout
    - Implement `async def _collect_positions(self) -> dict[tuple[str, str, str, str], Decimal] | None`:
      - Compute timeout: `min(self._poll_interval / self._POSITION_END_TIMEOUT_DIVISOR, self._POSITION_END_TIMEOUT_MAX)`.
      - Drain events from `self._consumer_queue` until `position_end` type received or timeout.
      - Each dequeued event is checked by `type` field: `'position'` events are processed into the physical dict, `'position_end'` triggers collection termination. Any other event type (e.g., stray `exec_details` from a previous incomplete cycle) is silently discarded with a DEBUG log.
      - Validate each position event via `validate_position_event()`. Skip invalid, log WARNING.
      - Build physical dict: `{build_contract_identity(event["contract"]): to_execution_decimal(event["position"])}`.
      - Build `_physical_identity_map: dict[str, tuple[str, str, str, str]]` mapping symbol → full identity.
      - If ALL events fail validation → log WARNING, return `None`.
      - Return physical position dict, or `None` on timeout.
    - _Requirements: 6.2, 11.7_
    - **Files Modified**: `src/execution/position_monitor.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_monitor.py`
    - **Estimated Complexity**: Medium

  - [x] 7.4 Implement `_classify_discrepancies()` and `_fetch_execution_reports()`
    - Implement `async def _classify_discrepancies(self, discrepancies, physical_identity_map) -> list[DiscrepancyClassification]`:
      - Issue a single `gateway.request_executions()` call with filter time from `_last_check_time` (or process start time on first run).
      - Call `_fetch_execution_reports()` to collect and group fills by symbol.
      - Before per-symbol classification, collect all unique PermIds from all fills across all discrepant symbols into a single `set[int]`. Issue one `_batch_check_known_perm_ids(all_perm_ids)` call. Pass the resulting `known_perm_ids` set to each `_classify_single_symbol()` call.
      - For each discrepant symbol, call `_classify_single_symbol()`.
      - Return list of `DiscrepancyClassification` objects.
    - Implement `async def _fetch_execution_reports(self) -> dict[str, list[dict[str, Any]]] | None`:
      - Allocate request ID from `context.request_id_dispenser`.
      - Construct `ExecutionFilter` with time set to `_last_check_time.strftime("%Y%m%d-%H:%M:%S")`.
      - Call `gateway.request_executions(req_id, exec_filter)`.
      - Collect events from consumer queue until `exec_details_end` with 10-second timeout.
      - Same defensive filtering as `_collect_positions()`: only `'exec_details'` and `'exec_details_end'` events are processed. Other event types are discarded with a DEBUG log.
      - Group by symbol from `event["contract"]["symbol"]`.
      - On timeout: retry once after 5-second delay. If both fail → return `None`.
      - Return grouped dict or `None`.
    - _Requirements: 7.1, 7.6, 7.7, NFR-1_
    - **Files Modified**: `src/execution/position_monitor.py`
    - **Dependencies**: Task 7.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_monitor.py`
    - **Estimated Complexity**: High

  - [x] 7.5 Implement `_classify_single_symbol()` and `_batch_check_known_perm_ids()`
    - Implement `def _classify_single_symbol(self, symbol, delta, fills, known_perm_ids: set[int]) -> DiscrepancyClassification`:
      - If zero fills → classify as `"unexplained"` (escalate per Req 7 AC-8).
      - Compare each fill's `perm_id` against the `known_perm_ids: set[int]` parameter (pre-fetched by `_batch_check_known_perm_ids()`).
      - If ALL fills have matching PermIds AND net fill quantity exactly equals delta → classify as `"timing_lag"`. Update `_timing_lag_counters[symbol] += 1`.
      - If `_timing_lag_counters[symbol] >= _STALE_TIMING_LAG_THRESHOLD` → reclassify as `"stale_timing_lag"` (escalate).
      - If ANY fill has unmatched PermId → classify as `"external_close"`. Reset timing lag counter for symbol.
      - If all fills matched but net qty does NOT equal full delta → classify as `"unexplained"`.
      - On classification that resolves (match or external close) → reset `_timing_lag_counters[symbol]` to 0.
    - Implement `def _batch_check_known_perm_ids(self, perm_ids: set[int]) -> set[int]`:
      - Open a single independent read-only connection to audit DB.
      - Execute `SELECT perm_id FROM order_audit WHERE perm_id IN ({placeholders})` with the full set of PermIds.
      - Return the subset of PermIds that exist in the table as a `set[int]`.
      - Close the connection.
      - This batched approach avoids per-fill connection overhead (audit finding IMP-1).
    - _Requirements: 7.2, 7.3, 7.4, 7.8, 7.9_
    - **Files Modified**: `src/execution/position_monitor.py`
    - **Dependencies**: Task 7.4 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_monitor.py`
    - **Estimated Complexity**: High

  - [x]* 7.6 Write unit tests for Layer 3 PositionMonitor core
    - Test `PositionMonitor.__init__()` stores dependencies and initializes counters.
    - Test `_register_consumer()` calls `gateway.register_consumer()` with correct event types.
    - Test `_register_consumer()` failure → CRITICAL log, `_consumer_registered` remains `False`.
    - Test `run()` skips poll when kill switch is active.
    - Test `run()` skips poll when gateway is disconnected (log DEBUG).
    - Test `run()` skips poll when session phase is not `"operational"`.
    - Test `run()` deregisters consumer on exit (normal and exception).
    - Test `_poll_cycle()` — no discrepancies: no classification triggered.
    - Test `_poll_cycle()` — discrepancy detected: `_classify_discrepancies()` called.
    - Test `_poll_cycle()` — `request_positions()` exception: counter incremented, cycle skipped.
    - Test `_poll_cycle()` — 3 consecutive `request_positions()` exceptions: CRITICAL, loop halts.
    - Test `_collect_positions()` — collects until `position_end` received.
    - Test `_collect_positions()` — timeout returns `None`, counter incremented.
    - Test `_collect_positions()` — 3 consecutive timeouts → CRITICAL + notification.
    - Test `_collect_positions()` — dynamic timeout is `min(poll_interval/2, 15)`.
    - Test `_collect_positions()` — invalid events excluded, valid events kept.
    - Test `_collect_positions()` — stray `exec_details` events in queue are discarded (not consumed as position data).
    - Test `_fetch_execution_reports()` — stray `position` events in queue are discarded (not consumed as execution data).
    - Test `_classify_discrepancies()` — single batched `reqExecutions()` call (not per-symbol).
    - Test `_fetch_execution_reports()` — timeout → retry once after 5s → return `None` on second failure.
    - Test `_classify_single_symbol()` — all matched + exact delta → `"timing_lag"`.
    - Test `_classify_single_symbol()` — unmatched PermId → `"external_close"`.
    - Test `_classify_single_symbol()` — zero fills → `"unexplained"`.
    - Test `_classify_single_symbol()` — matched but net qty != delta → `"unexplained"`.
    - Test `_classify_single_symbol()` — timing lag 3 consecutive → `"stale_timing_lag"`.
    - Test `_classify_single_symbol()` — timing lag counter resets on resolution.
    - Test `_batch_check_known_perm_ids()` — returns matching subset for mixed known/unknown PermIds.
    - Test `_batch_check_known_perm_ids()` — empty input set returns empty set.
    - Test `_batch_check_known_perm_ids()` — all unknown returns empty set.
    - Test `_batch_check_known_perm_ids()` — single query (verify mock connection called once, not per-PermId).
    - Test broker-extra position (symbol in physical but not virtual) → WARNING log, no action.
    - Use mock gateway that records outbound calls and injects response events into consumer queue.
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 6.8, 6.9, 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8, 7.9, 11.1, 11.5, 11.7, NFR-1, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_position_monitor.py` (NEW)
    - **Dependencies**: Tasks 7.1–7.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor.py -v`
    - **Estimated Complexity**: High

- [x] 8. Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/position_monitor.py` (zero violations), `pytest tests/unit/execution/test_position_monitor.py -x --tb=short` (zero failures), `lint-imports` (all contracts pass).

- [x] 9. Layer 4 — PositionMonitor external close response (depends on Layer 3)
  - [x] 9.1 Implement `_handle_external_close()` — full response protocol
    - Implement `async def _handle_external_close(self, classifications: list[DiscrepancyClassification]) -> None`:
      - For each confirmed external close or escalated classification (`"external_close"`, `"unexplained"`, `"stale_timing_lag"`):
        - Step 1: Create `asyncio.Event` for symbol, add to `self._symbol_adjustment_locks` (the shared dict instance, injected via constructor). Event starts unset (locked).
        - Step 2: Call `_compute_pro_rata_adjustments()` to get per-strategy adjustments.
        - Step 3: Adjust virtual ledger positions via `ledger.restore_position()` for each affected strategy.
        - Step 3a: Update `VirtualLedger.restore_position()` docstring to add: 'Also called by `PositionMonitor._handle_external_close()` for runtime ledger corrections (Feature 9.2).' This documents the extended usage without changing any behavior.
        - Step 4: Persist adjusted positions via `state_persistence.persist_position()` for each. On ANY persist failure → call `_rollback_adjustments()`, write incident, halt polling loop, send CRITICAL notification.
        - Step 5: Transition affected `active` strategies to `paused` via `state_persistence.transition_state(name, "paused", reason="external_close_detected")`. Catch `StateTransitionError` / `KeyError` for non-active strategies → log WARNING, skip transition.
        - Step 6: Write `risk_event` per affected strategy: `event_type="risk_gate_rejection"`, `reason="external_close_detected"`, `severity="CRITICAL"`.
        - Step 7: Write incident journal via `state_persistence.write_incident()`.
        - Step 8: Send CRITICAL notification (if notifier configured).
        - Step 9: Set event (unlock symbol). Remove from `self._symbol_adjustment_locks`.
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.9, 8.10, 8.11, 10.2, 10.3, 10.4_
    - **Files Modified**: `src/execution/position_monitor.py`, `src/execution/execution.py`
    - **Dependencies**: Layer 3 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_monitor.py`
    - **Estimated Complexity**: High

  - [x] 9.2 Implement `_compute_pro_rata_adjustments()`
    - Implement `def _compute_pro_rata_adjustments(self, symbol: str, delta: Decimal) -> list[tuple[str, Decimal, Decimal]]`:
      - Iterate all strategies in `ledger.get_all_positions()` that hold the affected symbol.
      - Compute `total_virtual = sum(abs(strategy_position.quantity) for each)`.
      - Compute `ratio = min(abs(delta) / abs(total_virtual), Decimal("1"))` (cap at 1.0 for net-direction-flip case).
      - For each affected strategy: `adjustment = abs(strategy_position.quantity) * ratio`. Compute `qty_after = strategy_position.quantity - (adjustment * sign_of_delta_relative_to_strategy)`.
      - Ensure no strategy quantity crosses zero from adjustment.
      - Return list of `(strategy_name, qty_before, qty_after)` tuples.
    - _Requirements: 8.2, EC-1_
    - **Files Modified**: `src/execution/position_monitor.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_monitor.py`
    - **Estimated Complexity**: High

  - [x] 9.3 Implement `_rollback_adjustments()`
    - Implement `def _rollback_adjustments(self, adjustments: list[tuple[str, str, Decimal]]) -> None`:
      - For each `(strategy_name, symbol, original_quantity)` tuple: restore the virtual ledger position to `original_quantity` via `ledger.restore_position()`.
      - Log CRITICAL with each rollback operation.
    - _Requirements: 8.4_
    - **Files Modified**: `src/execution/position_monitor.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_monitor.py`
    - **Estimated Complexity**: Medium

  - [x] 9.4 Implement notification and incident journal methods on PositionMonitor
    - Implement `async def _notify(self, message: str, severity: str) -> None`:
      - If `self._notifier is None`, log at matching severity level and return.
      - Send via notifier with 10-second timeout, max 3 retries. On failure → log WARNING, continue.
    - Implement `def _write_incident(self, event_type: str, details: dict) -> None`:
      - Delegate to `self._state_persistence.write_incident(event_type=event_type, details=details)`.
      - Catch `(sqlite3.Error, OSError)` — log WARNING, continue.
    - _Requirements: 8.6, 8.8, 8.10_
    - **Files Modified**: `src/execution/position_monitor.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/position_monitor.py`
    - **Estimated Complexity**: Low

  - [x]* 9.5 Write unit tests for Layer 4 external close response
    - Test `_handle_external_close()` — single strategy, single symbol: ledger adjusted, persisted, paused, risk event written, incident written, notification sent.
    - Test `_handle_external_close()` — multi-strategy same symbol: pro-rata distribution applied correctly.
    - Test `_handle_external_close()` — strategy already paused: transition skipped, ledger still adjusted.
    - Test `_handle_external_close()` — strategy in `isolated` state: transition skipped, ledger adjusted.
    - Test `_handle_external_close()` — symbol lock set before adjustment, cleared after.
    - Test `_handle_external_close()` — persist_position failure: full rollback, polling halted, CRITICAL notification.
    - Test `_compute_pro_rata_adjustments()` — single strategy: full delta applied.
    - Test `_compute_pro_rata_adjustments()` — two strategies equal weight: delta split 50/50.
    - Test `_compute_pro_rata_adjustments()` — two strategies unequal: proportional to position size.
    - Test `_compute_pro_rata_adjustments()` — delta exceeds total virtual (direction flip): ratio capped at 1.0, all positions zeroed.
    - Test `_compute_pro_rata_adjustments()` — no strategy quantity goes below zero.
    - Test `_rollback_adjustments()` — restores all positions to original quantities.
    - Test `_notify()` with notifier: sends with timeout.
    - Test `_notify()` with `notifier=None`: logs at severity, no error.
    - Test `_notify()` with delivery failure: WARNING logged, continues.
    - Test `_write_incident()` — delegates to `state_persistence.write_incident()`. Catches errors gracefully.
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.9, 8.10, 8.11, 10.2, 10.3, 10.4, 11.4, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_position_monitor.py`
    - **Dependencies**: Tasks 9.1–9.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor.py -v -k "external_close or pro_rata or rollback or notify or write_incident"`
    - **Estimated Complexity**: High

- [x] 10. Verify Layer 4
  - Ensure all checks pass: `ruff check src/execution/position_monitor.py` (zero violations), `pytest tests/unit/execution/test_position_monitor.py -x --tb=short` (zero failures).

- [x] 11. Layer 5 — API routes (depends on Layer 2)
  - [x] 11.1 Create `src/dashboard/__init__.py` and `src/dashboard/position_routes.py` with Pydantic models and factory function
    - Create `src/dashboard/__init__.py` with empty package docstring.
    - Create `src/dashboard/position_routes.py` with docstring, imports, module-level logger.
    - Add `_STRATEGY_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")`.
    - Add `_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9._-]{1,20}$")`.
    - Implement `ReduceRequestBody(BaseModel)` with `model_config = {"strict": True}`, `quantity: float = Field(gt=0)`.
    - Implement `PositionCommandResponse(BaseModel)` with `status: str`, `order_id: int | None = None`, `reason: str | None = None`.
    - Implement `create_position_app(command_handler) -> FastAPI`:
      - Create `FastAPI(title="IBKR Live — Position Management", docs_url=None, redoc_url=None)`.
      - Add `POST /api/strategy/{name}/flatten/{symbol}` route:
        - Validate `name` against strategy pattern (1-64 chars). Invalid → HTTP 400.
        - Validate `symbol` against symbol pattern. Invalid → HTTP 400.
        - Call `command_handler.flatten(name, symbol, source="api")`.
        - Catch `KeyError` → HTTP 404. Catch `Exception` → HTTP 500 (log, sanitized message).
        - Map `CommandResult` to `PositionCommandResponse`.
      - Add `POST /api/strategy/{name}/reduce/{symbol}` route:
        - Same validation as flatten. Accept `ReduceRequestBody` JSON body.
        - Call `command_handler.reduce(name, symbol, body.quantity, source="api")`.
        - Same error handling as flatten. Pydantic validation failure → HTTP 422 (FastAPI auto).
        - Map result. Check lifecycle state rejection → HTTP 200 with `"rejected"`.
      - Return app.
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9_
    - **Files Modified**: `src/dashboard/__init__.py` (NEW), `src/dashboard/position_routes.py` (NEW)
    - **Dependencies**: Layer 2 must be complete
    - **Testing Criteria**: `ruff check src/dashboard/`
    - **Estimated Complexity**: Medium

  - [x]* 11.2 Write unit tests for Layer 5 API routes
    - Test flatten endpoint — valid request, submitted → HTTP 200 `{"status": "submitted", "order_id": N}`.
    - Test flatten endpoint — valid request, no position → HTTP 200 `{"status": "rejected", "reason": "no_position"}`.
    - Test flatten endpoint — invalid strategy name → HTTP 400.
    - Test flatten endpoint — invalid symbol → HTTP 400.
    - Test flatten endpoint — unknown strategy → HTTP 404.
    - Test flatten endpoint — strategy not in active/paused state → HTTP 200 `{"status": "rejected"}`.
    - Test flatten endpoint — internal error → HTTP 500 `{"status": "error"}`.
    - Test reduce endpoint — valid request → HTTP 200 `{"status": "submitted"}`.
    - Test reduce endpoint — quantity exceeds position → HTTP 200 `{"status": "rejected", "reason": "exceeds_position"}`.
    - Test reduce endpoint — missing quantity field → HTTP 422.
    - Test reduce endpoint — quantity zero → HTTP 422 (Pydantic `gt=0`).
    - Test reduce endpoint — non-numeric quantity → HTTP 422.
    - Test reduce endpoint — invalid symbol → HTTP 400.
    - Test reduce endpoint — unknown strategy → HTTP 404.
    - Use `httpx.AsyncClient` with `app=create_position_app(mock_handler)` for ASGI test client.
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, NFR-4_
    - **Files Modified**: `tests/unit/dashboard/test_position_routes.py` (NEW)
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/dashboard/test_position_routes.py -v`
    - **Estimated Complexity**: Medium

- [x] 12. Verify Layer 5
  - Ensure all checks pass: `ruff check src/dashboard/` (zero violations), `pytest tests/unit/dashboard/ -x --tb=short` (zero failures), `lint-imports` (all contracts pass).

- [x] 13. Layer 6 — live.py wiring + CLI + package exports (depends on all above)
  - [x] 13.1 Add `flatten` and `reduce` subcommands to `live.py` argument parser
    - Modify `_build_parser()` to use `parser.add_subparsers(dest="command")`.
    - Add `flatten` subparser with `--strategy` (required), `--symbol` (required), `--config` (optional, default `config/config.yaml`).
    - Add `reduce` subparser with `--strategy` (required), `--symbol` (required), `--quantity` (required, type=float), `--config` (optional, default `config/config.yaml`).
    - When `args.command is None` (no subcommand), run the gateway (existing behavior — backward compatible).
    - _Requirements: 4.1, 4.2_
    - **Files Modified**: `live.py`
    - **Dependencies**: Layers 0–5 must be complete
    - **Testing Criteria**: `ruff check live.py`
    - **Estimated Complexity**: Medium

  - [x] 13.2 Wire PositionMonitor, PositionCommandHandler, and FastAPI server into `_run_gateway()`
    - After reconciliation and kill switch monitor creation in `_run_gateway()`:
      - Create `PositionCommandHandler(execution_manager, ledger, state_persistence, audit_db_path=context.audit_db_path)`.
      - If `trading_mode != "dry_run"` AND `config.monitoring.position_monitor_enabled`:
        - Create `PositionMonitor(context=context, gateway=gateway, ledger=ledger, state_persistence=state_persistence, execution_manager=execution_manager, kill_switch_event=kill_switch_event, shutdown_event=shutdown_event, notifier=...)`.
        - Create `symbol_adjustment_locks: dict[str, asyncio.Event] = {}` in `_run_gateway()` BEFORE creating `ExecutionManager` or `PositionMonitor`. Pass `symbol_adjustment_locks=symbol_adjustment_locks` to both constructors. This ensures both classes share the same dict instance via constructor injection, with zero private attribute access (contracts.md §1).
        - Pass `symbol_adjustment_locks=symbol_adjustment_locks` to `ExecutionManager(...)` constructor alongside existing parameters.
        - Add `tg.create_task(position_monitor.run())` to the TaskGroup.
      - If `trading_mode == "dry_run"`: log INFO `[SYSTEM.CORE]` "Position monitor disabled: dry_run mode".
      - If NOT `position_monitor_enabled`: log INFO `[SYSTEM.CORE]` "Position monitoring disabled by configuration".
      - Create FastAPI app via `create_position_app(command_handler)`.
      - Create `uvicorn.Config(app, host="127.0.0.1", port=config.monitoring.api_port, log_level="warning")`.
      - Create `uvicorn.Server(api_config)` and add `tg.create_task(api_server.serve())` to the TaskGroup.
    - _Requirements: 1.2, 1.4, 1.5, 6.8, 9.1, 11.5_
    - **Files Modified**: `live.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `ruff check live.py`
    - **Estimated Complexity**: High

  - [x] 13.3 Implement `_run_cli_command()` handler in `live.py`
    - Implement `async def _run_cli_command(config, command, args) -> int`:
      - Validate `args.symbol` against `[A-Z0-9._-]{1,20}` regex. Invalid → print error, return 1.
      - Check kill switch lockfile `.kiro/KILLSWITCH_{MODE}`. Present → print error, return 1.
      - If `command == "reduce"`: validate `args.quantity` is positive and finite. Invalid → print error, return 1.
      - Construct `base_url = f"http://127.0.0.1:{config.monitoring.api_port}"`.
      - Use `httpx.AsyncClient(timeout=30.0)` to POST to the appropriate endpoint.
      - Catch `httpx.ConnectError` → print "cannot connect to live.py API server", return 1.
      - Parse JSON response. If `status_code >= 400` → print detail, return 1.
      - If `status == "submitted"` → print order_id, return 0.
      - Else → print reason, return 1.
    - Update `main()` to dispatch: if `args.command in ("flatten", "reduce")` → `sys.exit(asyncio.run(_run_cli_command(config, args.command, args)))`.
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 4.9_
    - **Files Modified**: `live.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `ruff check live.py`
    - **Estimated Complexity**: Medium

  - [x] 13.4 Update `src/execution/__init__.py` and create `tests/unit/dashboard/__init__.py`
    - Add imports and `__all__` entries for `CommandResult`, `PositionCommandHandler` (from `position_commands`), `DiscrepancyClassification`, `PositionMonitor` (from `position_monitor`).
    - Keep alphabetically sorted.
    - Create `tests/unit/dashboard/__init__.py` (empty, for test discovery).
    - _Requirements: NFR-2_
    - **Files Modified**: `src/execution/__init__.py`, `tests/unit/dashboard/__init__.py` (NEW)
    - **Dependencies**: Layers 2–4 must be complete
    - **Testing Criteria**: `ruff check src/execution/__init__.py && lint-imports`
    - **Estimated Complexity**: Low

  - [x]* 13.5 Write integration tests for full feature flow with mocked gateway
    - Test full flatten CLI flow: parser → POST to mock FastAPI → PositionCommandHandler.flatten → ExecutionManager.submit_operator_command → mocked submit_signal. Assert stdout and exit code.
    - Test full reduce CLI flow: same chain with quantity parameter.
    - Test CLI with kill switch lockfile present: exit code 1.
    - Test CLI with unreachable API server: httpx.ConnectError → exit code 1.
    - Test CLI with invalid symbol format: rejected before POST.
    - Test CLI reduce with quantity exceeding position: server returns rejected, exit code 1.
    - Test full position monitor poll cycle: mock gateway injects position events → no discrepancy → DEBUG log.
    - Test full position monitor external close detection: mock gateway injects discrepant positions + unmatched executions → strategy paused, ledger adjusted, risk_event written, incident written.
    - Test position monitor timing lag: matched fills → INFO log, no action.
    - Test position monitor disabled in dry_run: PositionMonitor not in TaskGroup.
    - Test position monitor disabled by config: `position_monitor_enabled=false` → INFO log, not started.
    - Test position monitor broker-extra: WARNING log, no state change.
    - Test dry_run flatten/reduce: commands work via simulated fills (Feature 9.1 path).
    - Use mock gateway, real `StatePersistence` with `tmp_path` databases, real `VirtualLedger`.
    - _Requirements: 1.2, 4.1, 4.4, 4.5, 4.8, 6.1, 6.5, 6.6, 7.3, 7.5, 8.1, 8.5, 9.1, 9.2, 9.3, NFR-4_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_integration.py` (NEW)
    - **Dependencies**: Tasks 13.1–13.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_integration.py -v`
    - **Estimated Complexity**: High

- [x] 14. Verify Layer 6
  - Ensure all checks pass: `ruff check live.py src/execution/__init__.py src/dashboard/` (zero violations), `pytest tests/ -x --tb=short` (zero regressions across full suite), `lint-imports` (all contracts pass), ask the user if questions arise.

- [x] 15. Layer 7 — Correctness property tests (all 14 design properties)
  - [x]* 15.1 Write property test for pro-rata distribution preserves total delta (Property 1)
    - **Property 1: Pro-rata distribution preserves total delta** — for any symbol with virtual positions across N strategies and any external close delta D, the sum of all per-strategy adjustments must equal D (within Decimal precision), and no strategy's adjusted quantity may have the opposite sign from its pre-adjustment quantity.
    - Generate random multi-strategy position sets and deltas via Hypothesis. Call `_compute_pro_rata_adjustments()`. Assert `sum(adjustments) == delta` and sign preservation.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 1: Pro-rata distribution preserves total delta`
    - **Validates: Requirements 8.2, EC-1**
    - _Requirements: 8.2_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py` (NEW)
    - **Dependencies**: Task 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_1"`
    - **Estimated Complexity**: Medium

  - [x]* 15.2 Write property test for net virtual position computation consistency (Property 2)
    - **Property 2: Net virtual position computation is consistent** — for any virtual ledger state with K strategies and M symbols, `compute_net_virtual_positions()` returns the same algebraic sum as manually iterating all positions — and the result is identical whether called via `BootReconciler` wrapper or `PositionMonitor`.
    - Generate random ledger states via Hypothesis. Call shared function and manual sum. Assert identical.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 2: Net virtual position computation is consistent`
    - **Validates: Requirements 6.4, 11.2**
    - _Requirements: 6.4, 11.2_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_2"`
    - **Estimated Complexity**: Medium

  - [x]* 15.3 Write property test for timing lag classification exactness (Property 3)
    - **Property 3: Timing lag classification is exact** — for any set of execution reports where every fill's PermId exists in `order_audit` and the net fill quantity exactly equals the observed discrepancy, classification must be `"timing_lag"`.
    - Generate matched fill sets via Hypothesis. Assert classification is `"timing_lag"`.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 3: Timing lag classification is exact`
    - **Validates: Requirements 7.3**
    - _Requirements: 7.3_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 7.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_3"`
    - **Estimated Complexity**: Medium

  - [x]* 15.4 Write property test for flatten produces zero-position delta (Property 4)
    - **Property 4: Flatten produces zero-position delta** — for any strategy with a non-zero position, flatten constructs a signal whose target is exactly `Decimal("0")`, producing a closing order for the full position size.
    - Generate random non-zero positions via Hypothesis. Call `submit_operator_command()` with `target_quantity=Decimal("0")`. Assert resulting signal `target_position_size == 0.0`.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 4: Flatten produces zero-position delta`
    - **Validates: Requirements 2.3**
    - _Requirements: 2.3_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_4"`
    - **Estimated Complexity**: Low

  - [x]* 15.5 Write property test for reduce never exceeds position (Property 5)
    - **Property 5: Reduce never exceeds position** — for any reduce command with 0 < Q ≤ P, the resulting delta has magnitude exactly Q and leaves residual exactly P - Q.
    - Generate random positions and valid reduce quantities via Hypothesis. Call `submit_operator_command()`. Assert delta magnitude and residual.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 5: Reduce never exceeds position`
    - **Validates: Requirements 3.1, 3.2**
    - _Requirements: 3.1, 3.2_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_5"`
    - **Estimated Complexity**: Low

  - [x]* 15.6 Write property test for flat position flatten is no-op (Property 6)
    - **Property 6: Flat position flatten is no-op** — for any strategy+symbol with quantity=0, flatten returns `CommandResult(status="no_action")` without submitting any order.
    - Generate flat positions via Hypothesis. Call `flatten()`. Assert no_action and no order submission.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 6: Flat position flatten is no-op`
    - **Validates: Requirements 2.2**
    - _Requirements: 2.2_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_6"`
    - **Estimated Complexity**: Low

  - [x]* 15.7 Write property test for symbol lock prevents concurrent submissions (Property 7)
    - **Property 7: Symbol lock prevents concurrent submissions** — for any symbol with an active adjustment lock, all `submit_signal()` calls block or return rejected — no order reaches the gateway during the adjustment window.
    - Set up locked symbol, attempt concurrent submissions via Hypothesis-generated signals. Assert all blocked or rejected.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 7: Symbol lock prevents concurrent submissions`
    - **Validates: Requirements 8.11**
    - _Requirements: 8.11_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_7"`
    - **Estimated Complexity**: Medium

  - [x]* 15.8 Write property test for broker-extra positions generate WARNING only (Property 8)
    - **Property 8: Broker-extra positions generate WARNING only** — for any symbol present in broker positions but absent from all virtual ledger strategies, the monitor logs WARNING and takes NO further action.
    - Generate broker-extra scenarios via Hypothesis. Assert WARNING logged, no ledger modification, no state change.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 8: Broker-extra positions generate WARNING only`
    - **Validates: Requirements 7.5**
    - _Requirements: 7.5_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_8"`
    - **Estimated Complexity**: Medium

  - [x]* 15.9 Write property test for stale timing lag escalation is monotonic (Property 9)
    - **Property 9: Stale timing lag escalation is monotonic** — for any symbol classified as timing lag for 3+ consecutive checks, every subsequent check reclassifies as stale_timing_lag until resolution.
    - Generate sequential timing lag scenarios via Hypothesis. Assert reclassification and counter behavior.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 9: Stale timing lag escalation is monotonic`
    - **Validates: Requirements 7.9**
    - _Requirements: 7.9_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 7.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_9"`
    - **Estimated Complexity**: Medium

  - [x]* 15.10 Write property test for dry run disables monitor completely (Property 10)
    - **Property 10: Dry run disables monitor completely** — for any config with `trading_mode == "dry_run"`, regardless of `position_monitor_enabled`, PositionMonitor is not instantiated, no `reqPositions()` issued, and INFO logged.
    - Verify via config-level testing: assert monitor task not created, INFO log present.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 10: Dry run disables monitor completely`
    - **Validates: Requirements 9.1**
    - _Requirements: 9.1_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 13.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_10"`
    - **Estimated Complexity**: Low

  - [x]* 15.11 Write property test for persist failure triggers full rollback (Property 11)
    - **Property 11: Persist failure triggers full rollback** — for any external close where `persist_position()` fails, all in-memory adjustments are rolled back, polling halts, and incident is written.
    - Inject persist failure via mock. Assert rollback, polling halt, incident.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 11: Persist failure triggers full rollback`
    - **Validates: Requirements 8.4**
    - _Requirements: 8.4_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 9.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_11"`
    - **Estimated Complexity**: Medium

  - [x]* 15.12 Write property test for external close pauses only active strategies (Property 12)
    - **Property 12: External close pauses only active strategies** — only strategies in `"active"` state are transitioned to `"paused"`. Others have positions adjusted but no transition.
    - Generate mixed-state strategy sets via Hypothesis. Assert only active strategies transitioned.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 12: External close pauses only active strategies`
    - **Validates: Requirements 8.5, 11.4**
    - _Requirements: 8.5, 11.4_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_12"`
    - **Estimated Complexity**: Medium

  - [x]* 15.13 Write property test for duplicate flatten rejection (Property 13)
    - **Property 13: Duplicate flatten rejection** — for any strategy+symbol with an in-flight flatten order, a second flatten returns rejected without submitting a duplicate.
    - Set up in-flight order in audit DB via Hypothesis. Call flatten. Assert rejected.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 13: Duplicate flatten rejection`
    - **Validates: Requirements 2.11**
    - _Requirements: 2.11_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_13"`
    - **Estimated Complexity**: Low

  - [x]* 15.14 Write property test for API response codes are deterministic (Property 14)
    - **Property 14: API response codes are deterministic** — for any valid request, HTTP status is 200 for business results, 400 for input validation, 404 for unknown strategy, 422 for invalid quantity, 500 for errors — mutually exclusive.
    - Generate random request scenarios via Hypothesis. Assert exactly one status code category per request.
    - Tag test exactly: `# Feature: manual-position-close-detection, Property 14: API response codes are deterministic`
    - **Validates: Requirements 5.3, 5.4, 5.5, 5.7, 5.8, 5.9**
    - _Requirements: 5.3, 5.4, 5.5, 5.7, 5.8, 5.9_
    - **Files Modified**: `tests/unit/execution/test_position_monitor_properties.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_position_monitor_properties.py -v -k "property_14"`
    - **Estimated Complexity**: Medium

- [x] 16. Verify Layer 7
  - Ensure all checks pass: `pytest tests/unit/execution/test_position_monitor_properties.py -v` (all 14 property tests pass), `ruff check tests/` (zero violations), ask the user if questions arise.

- [x] 17. Layer 8 — Deferred live integration tests
  - [x]* 17.1 Stub live integration tests with `@pytest.mark.requires_tws`
    - Create `tests/integration/execution/test_position_monitor_live.py` with test stubs for:
      - `test_reqpositions_position_monitor_roundtrip` — real `reqPositions()` → collect → verify format for monitor consumption.
      - `test_reqexecutions_classification_roundtrip` — real `reqExecutions()` → verify fill format for classification.
      - `test_flatten_via_api_paper_mode` — real flatten via API endpoint in paper mode.
      - `test_external_close_detection_paper_mode` — manually close a position in TWS, verify monitor detects it.
    - All tests marked `@pytest.mark.requires_tws`, skipped by default.
    - Each stub contains a `pytest.skip("Deferred until TWS connection available")` body.
    - _Requirements: NFR-4_
    - **Files Modified**: `tests/integration/execution/test_position_monitor_live.py` (NEW)
    - **Dependencies**: Layer 6 must be complete
    - **Testing Criteria**: `pytest tests/integration/execution/test_position_monitor_live.py -v` (all skipped, zero errors)
    - **Estimated Complexity**: Low

- [x] 18. Final verification
  - Ensure all checks pass: `ruff check .` (zero violations), `ruff format --check .` (zero violations), `pytest tests/ -x --tb=short` (zero failures across full suite), `lint-imports` (all contracts pass), ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints (verification gates) ensure incremental validation after each layer
- Property tests validate universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All tests run without a live TWS connection (mock-first per spec_generation_framework.md §5a)
- Live integration tests are deferred behind `@pytest.mark.requires_tws`
- The mock gateway pattern injects events directly into the monitor's `asyncio.Queue` — no real ibapi connection needed
- `_position_utils.py` extraction in Layer 0 MUST NOT break any existing reconciliation tests — the full reconciliation test suite is re-run as part of the Layer 0 verification gate
- The `_VALID_EVENT_TYPES` set in `StatePersistence` does NOT require modification — Feature 9.2 reuses `"risk_gate_rejection"` and `"graceful_pause"` which are already present
- In dry_run mode, the PositionMonitor is completely disabled; flatten/reduce commands still work via the Feature 9.1 simulated fill path

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.3"] },
    { "id": 1, "tasks": ["1.2"] },
    { "id": 2, "tasks": ["1.4"] },
    { "id": 3, "tasks": ["3.1", "7.1"] },
    { "id": 4, "tasks": ["3.2", "3.3", "7.2", "7.3"] },
    { "id": 5, "tasks": ["3.4", "7.4", "7.5"] },
    { "id": 6, "tasks": ["5.1", "7.6", "9.4"] },
    { "id": 7, "tasks": ["5.2", "5.3", "9.1"] },
    { "id": 8, "tasks": ["5.4", "9.2", "9.3"] },
    { "id": 9, "tasks": ["9.5", "11.1"] },
    { "id": 10, "tasks": ["11.2", "13.1", "13.4"] },
    { "id": 11, "tasks": ["11.3", "13.2", "13.3"] },
    { "id": 12, "tasks": ["13.5"] },
    { "id": 13, "tasks": ["15.1", "15.2", "15.3", "15.4", "15.5", "15.6", "15.7", "15.8"] },
    { "id": 14, "tasks": ["15.9", "15.10", "15.11", "15.12", "15.13", "15.14"] },
    { "id": 15, "tasks": ["17.1"] }
  ]
}
```

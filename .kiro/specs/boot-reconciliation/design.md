# Design Document

## Feature 4.6: Boot Reconciliation

---

## Overview

Feature 4.6 implements the mandatory boot reconciliation gate that executes on every `live.py` startup before any strategy can activate, generate signals, or submit orders. The reconciler verifies that the system's internal state (virtual ledger positions, order audit records, strategy lifecycle states) matches the broker's reality, handling three categories of discrepancy: positions, orders, and downtime events.

The feature creates one new module — `src/execution/reconciliation.py` — containing `BootReconciler`, `ReconciliationResult`, and Pydantic event validation models. It modifies six existing modules to extend interfaces: `VirtualPosition` gains `close_reason`, `VirtualLedger` gains `flatten_position()`, `ExecutionManager` accepts an external ledger, `OrderIdDispenser` gains `is_seeded`, `StatePersistence` gains phase tracking with schema migration, and `IBKRGateway` gains `request_executions()` with three new EWrapper callbacks.

A pre-task extends the gateway with `exec_details`, `exec_details_end`, and `commission_report` event types before the reconciler can consume them.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/gateway/gateway.py` :: `request_positions()` | Position request | Async method call: `await gateway.request_positions()` | No parameters. Calls `_check_outbound_preconditions()` + `_acquire_rate_limit()` → `EClient.reqPositions(self)`. Returns `None`. Raises `IBKRConnectionError` if not CONNECTED or kill switch set. | ✅ Lines 1216–1219 |
| `src/gateway/gateway.py` :: `request_open_orders()` | Open order request | Async method call: `await gateway.request_open_orders()` | No parameters. Calls `_check_outbound_preconditions()` + `_acquire_rate_limit()` → `EClient.reqAllOpenOrders(self)`. Returns `None`. | ✅ Lines 1221–1224 |
| `src/gateway/gateway.py` :: `register_consumer()` | Consumer registration | Direct method call | `name: str` (regex `[a-z][a-z0-9_]*`, 1-64 chars), `queue: asyncio.Queue[dict[str, Any]]`, `event_types: frozenset[str]`. Raises `ValueError` on invalid name, duplicate name, or unknown event types. | ✅ Lines 1043–1065 |
| `src/gateway/gateway.py` :: `deregister_consumer()` | Consumer deregistration | Direct method call | `name: str`. No-op if not registered. | ✅ Lines 1067–1070 |
| `src/gateway/gateway.py` :: `KNOWN_EVENT_TYPES` | Event type registry | Module-level constant | `frozenset[str]` with 20 entries currently. Design extends to 23 with `exec_details`, `exec_details_end`, `commission_report`. | ✅ Lines 92–120 |
| `src/gateway/gateway.py` :: `_next_valid_order_id` | TWS seed value | Instance attribute | `int | None`. Set in `nextValidId()` callback. Reset to `None` on disconnect. Read by `live.py` after `connect()`. | ✅ Lines 472–485 |
| `src/gateway/gateway.py` :: Position events | Janus async_q → dispatcher → consumer queue | Event dict: `{"type": "position", "timestamp": datetime, "account": str, "contract": dict, "position": float, "avg_cost": float}`. Terminal: `{"type": "position_end", "timestamp": datetime}`. | ✅ Lines 547–573 |
| `src/gateway/gateway.py` :: Open order events | Janus async_q → dispatcher → consumer queue | Event dict: `{"type": "open_order", "timestamp": datetime, "order_id": int, "contract": dict, "order": dict, "order_state": dict}`. Status: `{"type": "order_status", ...}`. Terminal: `{"type": "open_order_end", "timestamp": datetime}`. | ✅ Lines 575–624 |
| `src/gateway/order_ids.py` :: `OrderIdDispenser` | Order ID state | Constructor injection via `LiveContext.order_id_dispenser` | `seed(next_valid_id: int) -> None`: applies `max(current, next_valid_id)`. `allocate(count: int) -> tuple[int, ...]`. `next_id -> int` (property). `last_allocated_id -> int | None` (property). No `is_seeded` yet — design adds it. | ✅ Lines 1–245 |
| `src/execution/execution.py` :: `VirtualLedger` | In-memory position state | Constructor injection | `restore_position(position: VirtualPosition) -> None`. `on_fill(*, strategy_name, symbol, fill_qty: Decimal, fill_price: Decimal, perm_id: int, timestamp: datetime) -> VirtualPosition`. `get_all_positions() -> dict[str, dict[str, VirtualPosition]]`. `get_position(strategy_name, symbol) -> VirtualPosition`. | ✅ Lines 232–505 |
| `src/execution/execution.py` :: `VirtualPosition` | Position snapshot | Frozen dataclass | Fields: `strategy_name: str`, `symbol: str`, `side: str`, `quantity: Decimal`, `avg_entry_price: Decimal`, `entry_time: datetime`, `last_update_time: datetime`, `perm_id: int | None`, `unrealized_pnl: Decimal`, `realized_pnl: Decimal`. Design adds `close_reason: str | None = None`. | ✅ Lines 50–96 |
| `src/execution/execution.py` :: `ExecutionManager` | Order audit operations | Constructor injection | `mark_burned_orders() -> None`: opens own audit conn, transitions `PENDING_SUBMIT` with `perm_id IS NULL` to `BURNED`. `initialize_audit_db() -> None`. Constructor: `(context, gateway, kill_switch_event, risk_gate, notifier=None, state_persistence=None)`. Design adds `ledger: VirtualLedger | None = None`. | ✅ Lines 484–640 |
| `src/execution/state.py` :: `StatePersistence` | State DB adapter | Constructor injection | `rehydrate_positions(ledger: VirtualLedger) -> int`. `persist_position(position: VirtualPosition)`. `persist_trade(*, strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id, commission, realized_pnl_delta)`. `persist_fill(position, *, trade_time, side, fill_qty, fill_price, perm_id, commission, realized_pnl_delta)`. `_write_incident(*, event_type, details)`. `mark_clean_shutdown()`. Session state DDL: 6 columns today. Design adds `phase`, `pid`, `active_strategies`. | ✅ Lines 1–1570 |
| `src/core/precision.py` :: `to_execution_decimal()` | Float→Decimal conversion | Direct import | `(value: float | np.floating, *, quantize: str | None = None, epsilon: float = 1e-10) -> Decimal`. Raises `PrecisionError` on NaN/Inf. Returns `Decimal("0")` for negative zero. | ✅ Lines 34–101 |
| `src/core/context.py` :: `LiveContext` | Infrastructure dependencies | Constructor injection | Frozen dataclass: `config: SystemConfig`, `janus_queue`, `request_id_dispenser`, `audit_db_path: Path | None`, `state_db_path: Path | None`, `notifier: object | None`, `order_id_dispenser: OrderIdDispenser | None`, `rate_limiter: RateLimiterProtocol | None`. | ✅ Lines 33–70 |
| `src/core/config.py` :: `RiskConfig` | Reconciliation policy | Via `LiveContext.config.risk` | `reconciliation_policy: Literal["halt_and_alert", "auto_adopt"]`. Current default: `"halt_and_alert"`. Design changes default to `"auto_adopt"`. | ✅ Line 117 |
| `src/core/errors.py` :: Exception hierarchy | Error types | Direct import | `IBKRConnectionError`, `StateError`, `StateTransitionError`, `StateCorruptionError`, `PrecisionError`. `IBKR_ERROR_POLICIES: dict[int, ErrorPolicy]` for error classification. | ✅ Lines 43–400 |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `live.py` :: `_run_gateway()` | Reconciliation gate result | `await reconciler.run()` return value | `ReconciliationResult` enum: `PASSED`, `ADOPTED`, `FAILED`. Live.py proceeds to operational phase on `PASSED` or `ADOPTED`, exits on `FAILED`. | NEW — wired by this feature |
| `src/execution/state.py` :: `StatePersistence` | Phase transitions | `state_persistence.update_phase()` method calls | `phase: str` value from set `{"booting", "reconciling", "gap_filling", "operational", "shutting_down", "stopped", "crashed"}`. | NEW — method added by this feature |
| Feature 5.1 :: Strategy Dispatcher | Reconciliation completion signal | Implicit: strategies not activated until reconciliation passes | Boot sequence in `live.py` calls `reconciler.run()` before any strategy dispatch task starts. | PLANNED — not yet implemented |
| Feature 5.4 :: Kill Switch | Kill switch check during reconciliation | `kill_switch_event.is_set()` reads | `asyncio.Event` — checked at each major reconciliation step. Abort if set. | PLANNED — not yet implemented |
| Feature 5.5 :: Graceful Shutdown | Phase tracking for clean/dirty detection | `session_state.phase` column in `live_state.sqlite` | Phase value read by next boot's crash detection logic. | PLANNED — not yet implemented |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `live_state.sqlite` | `session_state` | UPDATE `phase`, `pid`, `active_strategies` columns | Phase transitions during reconciliation |
| `live_state.sqlite` | `strategy_positions` | INSERT OR REPLACE (via `persist_position()`) | Downtime fill recovery applied to VirtualLedger |
| `live_state.sqlite` | `strategy_trades` | INSERT (via `persist_trade()`) | Downtime fill recovery records trade |
| `live_state.sqlite` | `strategy_positions` | ALTER TABLE ADD COLUMN `close_reason` | Schema migration at startup |
| `audit.sqlite` | `order_audit` | UPDATE `status`, `filled_qty`, `remaining_qty`, etc. | Order reconciliation updates stale records |
| `logs/incidents/` | JSON files | CREATE | Crash detection, reconciliation failures, auto-adopt events |
| In-memory | `VirtualLedger._positions` | Mutation via `on_fill()` / `restore_position()` | Position rehydration and downtime fill recovery |

---

## Architecture

### Files Created

| File | Responsibility |
|------|---------------|
| `src/execution/reconciliation.py` | `BootReconciler` class, `ReconciliationResult` enum, Pydantic event validation models, internal helper dataclasses (`_UnmatchedOrder`, `_PositionDiscrepancy`) |

### Files Modified

| File | Change |
|------|--------|
| `src/core/const.py` | Add `ORPHAN_STRATEGY_NAME: Final[str] = "orphan"` constant |
| `src/gateway/gateway.py` | Add `request_executions()` outbound method; add `execDetails()`, `execDetailsEnd()`, `commissionReport()` EWrapper callbacks; extend `KNOWN_EVENT_TYPES` from 20→23; add 3 Pydantic event models (`ExecDetailsEvent`, `ExecDetailsEndEvent`, `CommissionReportEvent`) |
| `src/gateway/order_ids.py` | Add `_seeded: bool = False` flag to `__init__()`; set `True` in `seed()`; add `@property is_seeded -> bool` |
| `src/execution/execution.py` | Add `close_reason: str | None = None` field to `VirtualPosition`; add `close_reason: str | None = None` param to `VirtualLedger.on_fill()`; add `VirtualLedger.flatten_position()` method; add optional `ledger: VirtualLedger | None = None` param to `ExecutionManager.__init__()` |
| `src/execution/state.py` | Add `_migrate_session_state()` for `phase`/`pid`/`active_strategies` columns; add `update_phase()` method; modify `_upsert_session_state()` for new columns; add `close_reason` to position persist/read paths; add `get_session_state()` read method |
| `src/core/config.py` | Change `RiskConfig.reconciliation_policy` default from `"halt_and_alert"` to `"auto_adopt"` |
| `src/execution/__init__.py` | Add `BootReconciler`, `ReconciliationResult` to imports and `__all__` |
| `live.py` | Wire `BootReconciler` into boot sequence: create ledger externally → rehydrate → reconcile → pass ledger to `ExecutionManager` |

### Class Hierarchy

```
BootReconciler (new, standalone — composition only)
├── Uses: IBKRGateway (duck-typed via public async methods)
├── Uses: VirtualLedger (injected, shared with ExecutionManager)
├── Uses: StatePersistence (injected, for phase tracking + position persistence)
├── Uses: ExecutionManager (injected, for mark_burned_orders + audit DB reads)
├── Uses: LiveContext (injected, for config + paths)
├── Uses: to_execution_decimal() (for Decimal comparisons)
├── Uses: asyncio.Queue (temporary consumer queue for gateway events)
└── No inheritance (composition only, anti-overengineering §6)

ReconciliationResult (enum.Enum)
  PASSED, ADOPTED, FAILED
```

### Import DAG

```
src/execution/reconciliation.py
  → src/execution/execution.py    (VirtualLedger, VirtualPosition)
  → src/execution/state.py        (StatePersistence)
  → src/core/context.py           (LiveContext)
  → src/core/config.py            (SystemConfig)
  → src/core/precision.py         (to_execution_decimal)
  → src/core/errors.py            (IBKRConnectionError, StateError, PrecisionError)

src/execution/reconciliation.py does NOT import:
  → src/gateway/gateway.py         (gateway is duck-typed, received via constructor)
  → src/backtest/                  (enforced by import-linter)
```

---

## Components and Interfaces

### `src/execution/reconciliation.py` — ReconciliationResult

```python
import enum

class ReconciliationResult(enum.Enum):
    """Outcome of the boot reconciliation gate."""
    PASSED = "passed"      # All positions and orders match
    ADOPTED = "adopted"    # Discrepancies resolved via auto_adopt
    FAILED = "failed"      # Reconciliation failed — process must halt
```

### `src/execution/reconciliation.py` — Internal Helper Dataclasses

```python
from dataclasses import dataclass
from decimal import Decimal

@dataclass(frozen=True)
class _UnmatchedOrder:
    """A local order_audit record with no matching broker open order."""
    order_id: int
    perm_id: int | None
    strategy_name: str
    symbol: str
    status: str
    filled_qty: float
    remaining_qty: float

@dataclass(frozen=True)
class _PositionDiscrepancy:
    """A mismatch between net virtual and physical position."""
    contract_identity: tuple[str, str, str, str]  # (symbol, secType, exchange, currency)
    virtual_qty: Decimal
    physical_qty: Decimal
    delta: Decimal            # physical - virtual
    discrepancy_type: str     # "broker_extra" | "virtual_extra" | "quantity_mismatch"
```

### `src/execution/reconciliation.py` — BootReconciler

```python
import asyncio
import json
import logging
import os
import sqlite3
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from src.core.precision import to_execution_decimal


class BootReconciler:
    """Orchestrates the mandatory boot reconciliation sequence.

    Runs as a temporary consumer on the IBKRGateway dispatcher,
    collecting position, order, and execution events to verify
    internal state matches broker reality.

    All operations run on the asyncio thread. No cross-thread access.

    Parameters
    ----------
    context : LiveContext
        Shared infrastructure dependencies.
    gateway : IBKRGateway
        TWS connection (duck-typed — only public async methods used).
    ledger : VirtualLedger
        In-memory position state (pre-populated by rehydrate_positions).
    state_persistence : StatePersistence
        SQLite persistence adapter for live_state.sqlite.
    execution_manager : ExecutionManager
        For mark_burned_orders() and audit DB reads.
    notifier : object | None
        Optional TelegramNotifier (Feature 6.1). None until wired.
    kill_switch_event : asyncio.Event | None
        Kill switch event flag. Checked at each major reconciliation step.
        Received as separate parameter (not from LiveContext — LiveContext
        does not carry kill_switch_event). Matches ExecutionManager pattern.
    request_timeout_sec : float
        Timeout for each ibapi request-response cycle (default: 30s).
    position_grace_period_sec : float
        Post-position_end collection window for late events (default: 5s).
    """

    def __init__(
        self,
        context: LiveContext,
        gateway: Any,
        ledger: VirtualLedger,
        state_persistence: StatePersistence,
        execution_manager: ExecutionManager,
        notifier: Any | None = None,
        kill_switch_event: asyncio.Event | None = None,
        *,
        request_timeout_sec: float = 30.0,
        position_grace_period_sec: float = 5.0,
    ) -> None: ...

    async def run(self) -> ReconciliationResult:
        """Execute the full reconciliation sequence.

        Sequence:
          1. Check kill switch.
          2. Read previous session_state — detect crash.
          3. Phase transition: booting → reconciling.
          4. mark_burned_orders().
          5. Verify OrderIdDispenser seeded.
          6. Register as temporary gateway consumer.
          7. Order reconciliation (reqAllOpenOrders + PermId matching).
          8. Downtime fill recovery (reqExecutions for unmatched orders).
          9. Position reconciliation (reqPositions + algebraic sum comparison).
          10. If discrepancies: apply policy (halt_and_alert or auto_adopt).
          11. If adopted: verification pass (single re-comparison).
          12. Deregister consumer.
          13. Phase transition: reconciling → gap_filling or operational.
          14. Return result.

        Returns
        -------
        ReconciliationResult
            PASSED if everything matches.
            ADOPTED if auto_adopt resolved discrepancies.
            FAILED if halt required or verification failed.
        """

    # ── Private: Crash detection ─────────────────────────────────────

    def _detect_previous_crash(self) -> None:
        """Check session_state for prior crash (dirty + not stopped).

        Verifies PID is no longer running via os.kill(pid, 0) on Linux
        or ctypes.windll.kernel32.OpenProcess() on Windows.
        Writes incident journal on crash detection.
        Sends Telegram notification if notifier available.
        """

    def _is_pid_alive(self, pid: int) -> bool:
        """Platform-conditional PID liveness check.

        Linux: os.kill(pid, 0) — signal 0 checks existence.
        Windows: ctypes.windll.kernel32.OpenProcess() with
        PROCESS_QUERY_LIMITED_INFORMATION.
        Guarded by sys.platform == "win32".
        """

    # ── Private: Event collection ────────────────────────────────────

    async def _collect_events(
        self,
        end_event_type: str,
        *,
        grace_period_sec: float = 0.0,
    ) -> list[dict[str, Any]]:
        """Collect events from the consumer queue until end signal.

        Waits for events matching the end_event_type, then optionally
        waits an additional grace_period_sec for late-arriving events.
        Uses asyncio.wait_for() with self._request_timeout_sec.

        Raises asyncio.TimeoutError on timeout.
        """

    def _validate_position_event(self, event: dict[str, Any]) -> bool:
        """Validate a position event dict contains required fields.

        Required: contract (dict with symbol, secType, exchange, currency),
        position (numeric), avg_cost (numeric).
        Logs WARNING and returns False for invalid events.
        """

    def _validate_open_order_event(self, event: dict[str, Any]) -> bool:
        """Validate an open_order event dict.

        Required: order_id (int), perm_id (int), contract (dict).
        """

    def _validate_exec_details_event(self, event: dict[str, Any]) -> bool:
        """Validate an exec_details event dict.

        Required: perm_id (int), shares (numeric), price (numeric), side (str).
        """

    # ── Private: Order reconciliation ────────────────────────────────

    async def _reconcile_orders(self) -> list[_UnmatchedOrder]:
        """Request open orders, match against local audit records.

        Steps:
          1. request_open_orders() → collect until open_order_end.
          2. Query order_audit for status IN (SUBMITTED, PARTIAL_FILL).
          3. Match by perm_id.
          4. Update matched records (filled_qty, remaining_qty, status).
          5. Return list of unmatched local records.
          6. Log CRITICAL for unknown broker orders (no local match).
        """

    async def _recover_downtime_fills(
        self,
        unmatched: list[_UnmatchedOrder],
    ) -> None:
        """Use reqExecutions to detect fills/cancels during downtime.

        Steps:
          1. request_executions() with time filter since last heartbeat.
          2. Collect until exec_details_end.
          3. Match exec reports by PermId to unmatched orders.
          4. Apply fills to VirtualLedger via on_fill().
          5. Persist via state_persistence.persist_fill().
          6. Mark remaining unmatched as CANCELLED.
          7. Handle late commission_report events (best-effort enrichment).
        """

    # ── Private: Position reconciliation ─────────────────────────────

    async def _reconcile_positions(self) -> list[_PositionDiscrepancy]:
        """Request physical positions, compare against net virtual.

        Steps:
          1. request_positions() → collect with grace period.
          2. Build physical dict: {Contract_Identity: qty}.
          3. Compute net virtual: sum per Contract_Identity.
          4. Compare using Decimal arithmetic (exact match, no epsilon).
          4b. Query intentionally closed positions via
              `state_persistence.get_intentionally_closed_positions()` —
              returns symbols with close_reason for FLAT/zero-qty rows.
          5. Filter out intentionally closed positions.
          6. Return list of discrepancies.
        """

    def _compute_net_virtual_positions(
        self,
    ) -> dict[tuple[str, str, str, str], Decimal]:
        """Compute algebraic sum of virtual positions per Contract_Identity.

        Scans all strategies in the VirtualLedger, groups by
        (symbol, secType, exchange, currency), sums quantities.
        """

    def _build_contract_identity(
        self,
        contract_dict: dict[str, Any],
    ) -> tuple[str, str, str, str]:
        """Extract (symbol, secType, exchange, currency) from contract dict."""

    # ── Private: Policy enforcement ──────────────────────────────────

    def _apply_adoption(
        self,
        discrepancies: list[_PositionDiscrepancy],
    ) -> None:
        """Auto-adopt: adjust VirtualLedger to match broker positions.

        For broker-extra: assign to ORPHAN_STRATEGY_NAME (from src/core/const.py)
        strategy in ledger.
        For quantity mismatch: adjust the relevant strategy's position.
        Persists all adjustments. Logs WARNING + writes incident.
        """

    def _verify_after_adoption(self) -> list[_PositionDiscrepancy]:
        """Re-run position comparison exactly once after adoption.

        Returns remaining discrepancies (should be empty).
        """

    # ── Private: Utilities ───────────────────────────────────────────

    def _check_kill_switch(self) -> None:
        """Check self._kill_switch_event.is_set(). Raise on active."""

    async def _notify(self, message: str, severity: str) -> None:
        """Send notification via notifier. 10s timeout, no retry."""

    def _write_reconciliation_incident(
        self,
        event_type: str,
        details: dict[str, object],
    ) -> None:
        """Delegate incident write to state_persistence._write_incident()."""

    def _get_audit_conn(self) -> sqlite3.Connection:
        """Open own connection to audit.sqlite (WAL + NORMAL sync).

        Independent from ExecutionManager's private _get_audit_conn() —
        reconciler owns its own connection for testability.
        """
```

### `src/gateway/gateway.py` — New Outbound Method

```python
    async def request_executions(
        self,
        req_id: int,
        exec_filter: Any,
    ) -> None:
        """Request execution reports via EClient.reqExecutions().

        Parameters
        ----------
        req_id : int
            From RequestIdDispenser.
        exec_filter : ibapi.execution.ExecutionFilter
            Filter object with time field for since-when filtering.
        """
        self._check_outbound_preconditions("request_executions")
        await self._acquire_rate_limit()
        EClient.reqExecutions(self, req_id, exec_filter)
```

### `src/gateway/gateway.py` — New EWrapper Callbacks

```python
    def execDetails(
        self,
        reqId: int,
        contract: Contract,
        execution: Any,
        **kwargs: Any,
    ) -> None:
        """Push exec_details event to janus queue."""
        # Extracts: req_id, perm_id, order_id, exec_id, time, account,
        # exchange, side, shares, price, avg_price, cum_qty, contract dict.

    def execDetailsEnd(self, reqId: int, **kwargs: Any) -> None:
        """Push exec_details_end terminal event to janus queue."""

    def commissionReport(
        self,
        commissionReport: Any,
        **kwargs: Any,
    ) -> None:
        """Push commission_report event to janus queue."""
        # Extracts: exec_id, commission, currency, realized_pnl.
```

### `src/gateway/gateway.py` — KNOWN_EVENT_TYPES Extension

```python
# Extends from 20 to 23 entries:
KNOWN_EVENT_TYPES: frozenset[str] = frozenset({
    # ... existing 20 entries ...
    # Execution events (Feature 4.6)
    "exec_details",
    "exec_details_end",
    "commission_report",
})
```

### `src/gateway/gateway.py` — New Pydantic Event Models

```python
class ExecDetailsEvent(BaseGatewayEvent):
    """execDetails callback event."""
    type: str = "exec_details"
    req_id: int
    perm_id: int
    order_id: int
    exec_id: str
    time: str
    account: str
    exchange: str
    side: str
    shares: float
    price: float
    avg_price: float
    cum_qty: float
    contract: dict[str, Any]


class ExecDetailsEndEvent(BaseGatewayEvent):
    """execDetailsEnd terminal event."""
    type: str = "exec_details_end"
    req_id: int


class CommissionReportEvent(BaseGatewayEvent):
    """commissionReport callback event."""
    type: str = "commission_report"
    exec_id: str
    commission: float
    currency: str
    realized_pnl: float
```

### `src/gateway/order_ids.py` — is_seeded Property

```python
class OrderIdDispenser:
    def __init__(self, db_path: Path, start_id: int = 1) -> None:
        # ... existing init ...
        self._seeded: bool = False  # NEW

    def seed(self, next_valid_id: int) -> None:
        # ... existing logic ...
        with self._lock:
            # ... existing max logic ...
            self._seeded = True  # NEW

    @property
    def is_seeded(self) -> bool:
        """Whether seed() has been called (TWS nextValidId received)."""
        with self._lock:
            return self._seeded
```

### `src/execution/execution.py` — VirtualPosition Extension

```python
@dataclass(frozen=True)
class VirtualPosition:
    # ... existing 10 fields ...
    close_reason: str | None = None
    # Valid values: "strategy_exit", "kill_switch", "operator_flatten",
    #               "reconciliation_adopt", or None.
    # Set once at construction (frozen). Default None = no intentional close.
```

### `src/execution/execution.py` — VirtualLedger Extensions

```python
class VirtualLedger:
    def on_fill(
        self,
        *,
        strategy_name: str,
        symbol: str,
        fill_qty: Decimal,
        fill_price: Decimal,
        perm_id: int,
        timestamp: datetime,
        close_reason: str | None = None,  # NEW
    ) -> VirtualPosition:
        """Process a confirmed broker fill.

        When a fill reduces quantity to zero AND close_reason is provided,
        the resulting FLAT VirtualPosition is constructed with close_reason.
        """

    def flatten_position(
        self,
        strategy_name: str,
        symbol: str,
        close_reason: str,
    ) -> VirtualPosition:
        """Zero a position without a fill event.

        Used by kill switch and operator flatten. Sets quantity=0,
        side=FLAT, close_reason=close_reason. Preserves realized_pnl.
        No FIFO lot consumption (no fill price involved).

        Raises KeyError if strategy_name + symbol not in ledger.
        """
```

### `src/execution/execution.py` — ExecutionManager Extension

```python
class ExecutionManager:
    def __init__(
        self,
        context: LiveContext,
        gateway: Any,
        kill_switch_event: asyncio.Event,
        risk_gate: RiskGate,
        notifier: Any | None = None,
        state_persistence: Any | None = None,
        ledger: VirtualLedger | None = None,  # NEW
    ) -> None:
        # ... existing init ...
        # If ledger provided, use it; otherwise create fresh (backward compat)
        self._ledger = ledger if ledger is not None else VirtualLedger()
```

### `src/execution/state.py` — Extensions

```python
class StatePersistence:
    # ── Schema migration (Req 1.8) ───────────────────────────────────

    def _migrate_session_state(self) -> None:
        """Add phase, pid, active_strategies columns if missing.

        Idempotent: checks PRAGMA table_info before each ALTER.
        Defaults: phase='stopped', pid=NULL, active_strategies='[]'.
        """

    # ── Phase transitions (Req 1.3) ─────────────────────────────────

    def update_phase(self, phase: str) -> None:
        """Update session_state.phase with transition validation.

        Valid transitions:
          booting → reconciling
          reconciling → gap_filling | operational
          gap_filling → operational
          operational → shutting_down
          shutting_down → stopped
          any → crashed

        Raises StateTransitionError on invalid transitions.
        """

    def get_session_state(self) -> dict[str, Any] | None:
        """Read current session_state row. Returns None if no row exists."""

    # ── Modified: _upsert_session_state ──────────────────────────────

    def _upsert_session_state(self) -> None:
        """Now includes phase='booting', pid=os.getpid(),
        active_strategies='[]' in the INSERT OR REPLACE.
        """

    # ── Modified: persist_position / read paths ──────────────────────

    def persist_position(self, position: VirtualPosition) -> None:
        """Now includes close_reason TEXT column in the INSERT OR REPLACE."""

    def rehydrate_positions(self, ledger: VirtualLedger) -> int:
        """Now reads close_reason column from strategy_positions."""

    # ── New: close_reason column migration ───────────────────────────

    def _migrate_close_reason_column(self) -> None:
        """Add close_reason TEXT column to strategy_positions if missing.
        Idempotent via PRAGMA table_info check.
        """

    # ── New: intentional close query ─────────────────────────────────

    def get_intentionally_closed_positions(self) -> dict[tuple[str, str, str, str], str]:
        """Return intentionally closed FLAT positions with their close reasons.

        Queries strategy_positions for rows where ABS(quantity) = 0 AND
        close_reason IS NOT NULL. Returns dict mapping Contract_Identity
        (derived from symbol — secType/exchange/currency default to empty
        since strategy_positions does not store full contract identity)
        to close_reason string.

        Used by BootReconciler._reconcile_positions() to filter out
        intentional closes before raising discrepancies.

        Note: strategy_positions stores by (strategy_name, symbol) — not
        full Contract_Identity. The reconciler matches by symbol only for
        intentional close filtering, which is sufficient since a strategy
        can only have one position per symbol.
        """
```

### `src/core/config.py` — Default Change

```python
class RiskConfig(BaseModel):
    # ... existing fields ...
    reconciliation_policy: Literal["halt_and_alert", "auto_adopt"] = "auto_adopt"
    # Changed from "halt_and_alert" per Req 6.2
```

---

## Data Models

### Event Dict Validation Models (in `reconciliation.py`)

Lightweight Pydantic models for validating gateway events at the reconciliation trust boundary. Used on every event, not just DEBUG mode — reconciliation processes a small number of events (tens, not thousands), so validation overhead is negligible.

```python
from pydantic import BaseModel


class _PositionEventModel(BaseModel):
    """Validates position event from gateway."""
    model_config = {"strict": True}
    type: str
    contract: dict[str, Any]
    position: float
    avg_cost: float


class _OpenOrderEventModel(BaseModel):
    """Validates open_order event from gateway."""
    model_config = {"strict": True}
    type: str
    order_id: int
    perm_id: int
    contract: dict[str, Any]


class _ExecDetailsEventModel(BaseModel):
    """Validates exec_details event from gateway."""
    model_config = {"strict": True}
    type: str
    perm_id: int
    shares: float
    price: float
    side: str
```

### Existing Models Consumed (not modified)

- **`VirtualPosition`** (`src/execution/execution.py`) — extended with `close_reason` field.
- **`SignalOutput`** / **`SignalMetadata`** (`src/strategy/models.py`) — NOT consumed by reconciliation.
- **`SystemConfig`** (`src/core/config.py`) — `RiskConfig.reconciliation_policy` consumed.
- **`ErrorPolicy`** (`src/core/errors.py`) — NOT consumed directly; error classification is informational only.

---

## Thread Boundary Compliance

| Operation | Thread | Mechanism | Safety |
|---|---|---|---|
| Inbound position/order/exec events | ibapi callback thread → janus `sync_q.put()` → asyncio `async_q.get()` → dispatcher → reconciler's `asyncio.Queue` | Janus bridge (built in 4.1) | ✅ No direct cross-thread state mutation |
| Outbound `request_positions()`, `request_open_orders()`, `request_executions()` | asyncio thread (direct call on `EClient`) | Thread-safe via ibapi's internal `Connection.lock` | ✅ Per tech_constraints.md §2 |
| `VirtualLedger` mutations | asyncio thread only | Single-threaded access — no lock needed | ✅ All updates from reconciler's `run()` method |
| SQLite audit reads/writes | asyncio thread (synchronous `sqlite3.connect()` per-query) | ~50μs in WAL mode | ✅ No shared connection across threads |
| `StatePersistence` calls | asyncio thread only | Same persistent connection owned by `StatePersistence` | ✅ Heartbeat timer not running during reconciliation |
| `to_execution_decimal()` | asyncio thread | Pure function, no shared state | ✅ Thread-safe |
| Kill switch `asyncio.Event` reads | asyncio thread via `event.is_set()` | Read-only check from same loop | ✅ Safe within asyncio context |
| `OrderIdDispenser.is_seeded` | asyncio thread via `threading.Lock` | Lock protects read of `_seeded` flag | ✅ Acceptable per spec_phase_issues #13 |

---

## Database/Ledger Schemas

### session_state Migration DDL (Feature 4.6)

```sql
-- Idempotent: each ALTER only runs if column is missing
-- Checked via PRAGMA table_info(session_state)

ALTER TABLE session_state ADD COLUMN phase TEXT NOT NULL DEFAULT 'stopped';
ALTER TABLE session_state ADD COLUMN pid INTEGER;
ALTER TABLE session_state ADD COLUMN active_strategies TEXT DEFAULT '[]';
```

### strategy_positions Migration DDL (Feature 4.6)

```sql
-- Idempotent: only runs if close_reason column is missing

ALTER TABLE strategy_positions ADD COLUMN close_reason TEXT;
```

### Valid Phase Transitions (enforced by `update_phase()`)

```python
_VALID_PHASE_TRANSITIONS: dict[str, set[str]] = {
    "booting": {"reconciling"},
    "reconciling": {"gap_filling", "operational"},
    "gap_filling": {"operational"},
    "operational": {"shutting_down"},
    "shutting_down": {"stopped"},
    # Any phase can transition to "crashed"
}
# Special rule: any → "crashed" is always valid
```

### Session State Row (after migration)

```
id=1, session_dirty=1, process_start_time=<ISO>, last_heartbeat_time=<ISO>,
trading_mode="paper", active_strategy_count=0, phase="booting",
pid=12345, active_strategies="[]"
```

---

## Configuration Schema

### Modified Key

| Config Path | Type | Old Default | New Default | Consumed By |
|---|---|---|---|---|
| `risk.reconciliation_policy` | `Literal["halt_and_alert", "auto_adopt"]` | `"halt_and_alert"` | `"auto_adopt"` | `BootReconciler._reconcile_positions()` |

No new configuration keys introduced. The reconciliation timeout (30s) and grace period (5s) are constructor parameters on `BootReconciler`, not config values — they are infrastructure tuning, not operator-facing settings.

---

## Error Handling

### IBKR Request Failures

| Error Condition | Classification | Recovery |
|---|---|---|
| `IBKRConnectionError` from `request_positions()` | Fatal | Log CRITICAL `[ORDER.MGMT]`, deregister consumer, set `phase='crashed'`, write incident, return `FAILED` |
| `IBKRConnectionError` from `request_open_orders()` | Fatal | Same as above |
| `IBKRConnectionError` from `request_executions()` | Fatal | Same as above |
| `asyncio.TimeoutError` on position collection | Fatal | Log CRITICAL `[ORDER.MGMT]` with elapsed time, deregister consumer, return `FAILED` |
| `asyncio.TimeoutError` on order collection | Fatal | Same as above |
| `asyncio.TimeoutError` on execution collection | Degraded | Treat affected orders as unresolvable, fall through to `reconciliation_policy` |

### State/DB Failures

| Error Condition | Classification | Recovery |
|---|---|---|
| `StateError` from `rehydrate_positions()` | Fatal | Log CRITICAL, set `phase='crashed'`, return `FAILED` |
| `StateTransitionError` from `update_phase()` | Bug | Log ERROR, set `phase='crashed'`, return `FAILED` |
| `sqlite3.Error` during audit DB read | Fatal | Log CRITICAL, set `phase='crashed'`, return `FAILED` |
| `sqlite3.Error` during audit DB update | Non-critical | Log WARNING, continue (in-memory state is primary) |
| `PrecisionError` in `to_execution_decimal()` | Per-position | Log WARNING, skip position, continue |

### Reconciliation Policy Failures

| Error Condition | Classification | Recovery |
|---|---|---|
| Position discrepancy + `halt_and_alert` policy | Fatal (by policy) | Log CRITICAL, write incident, send notification, set `phase='crashed'`, `sys.exit(1)` |
| Position discrepancy + `auto_adopt` | Recoverable | Adjust ledger, persist, log WARNING, write incident, send notification, re-verify |
| Verification pass fails after adoption | Fatal (escalation) | Log CRITICAL regardless of policy, set `phase='crashed'`, return `FAILED` |
| Unknown broker order (no local audit record) | Per-policy | `halt_and_alert`: halt. `auto_adopt`: log CRITICAL, continue (no auto-cancel). |
| Kill switch set during reconciliation | Fatal | Abort immediately, set `phase='crashed'`, return `FAILED` |

### Notification Failures

| Error Condition | Classification | Recovery |
|---|---|---|
| Telegram delivery timeout (10s) | Non-critical | Log WARNING, continue — never blocks reconciliation |
| Telegram network error | Non-critical | Same |
| Notifier is None (Feature 6.1 not wired) | Expected | Log at matching severity level, continue |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture MUST NOT preclude scaling to 100+ without structural refactoring)
- Maximum concurrent strategies: 10 (same scalability principle applies)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS (Ubuntu/Debian)

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). PID liveness check uses `sys.platform == "win32"` guard.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency (no Celery, no RabbitMQ, no distributed queues)
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications (no PagerDuty, no Opsgenie, no multi-channel orchestration)
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY — `BootReconciler` is a single concrete class
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY
- [x] No generic middleware chains — explicit, named function calls only
- [x] No event bus abstractions — direct asyncio.Queue fan-out only
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — ibapi is the sole broker interface

### Specific Design Decisions
- `BootReconciler` is a concrete class, not an ABC. No polymorphic reconciliation interface.
- Event validation uses lightweight Pydantic models at the reconciliation boundary, not reusable across features — they are internal to `reconciliation.py`.
- The reconciler opens its own `sqlite3.Connection` to `audit.sqlite` (TD-1), matching the independent-connection pattern used by `ExecutionManager` and `StatePersistence`.
- Phase transition validation is a simple dict lookup in `update_phase()`, not a state machine framework.
- The orphan strategy name (`ORPHAN_STRATEGY_NAME = "orphan"` in `src/core/const.py`) is a centralized string constant, exempt from `BaseStrategy.name` regex validation.

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Notes |
|---|---|---|
| ☐ Closed Bars Only | N/A | Reconciliation does not consume or produce market data bars. It operates on position snapshots and order audit records. |
| ☐ 1-Minute Atomic Baseline | N/A | No bar interval processing. |
| ☐ UTC Normalization | ✅ PASS | All timestamps generated via `datetime.now(tz=UTC)`. ISO 8601 format for all stored values. Execution filter time formatted as `YYYYMMDD-HH:MM:SS` per ibapi requirements. |
| ☐ Contiguous Index | N/A | No DataFrame index management. |
| ☐ Parquet Filename Metadata | N/A | No Parquet I/O. |
| ☐ Cross-Timeframe Verification | N/A | No aggregation. |
| ☐ Staleness Guard | N/A | No market data feed monitoring. Reconciliation runs before data feeds are subscribed. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Notes |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | ✅ PASS | Position/order/exec events arrive via janus → dispatcher → reconciler's asyncio.Queue. Outbound `request_positions()`, `request_open_orders()`, `request_executions()` called directly from asyncio thread. |
| ☐ 3-Policy Order Lifecycle | N/A | Reconciliation does not submit or cancel orders. |
| ☐ GTC Bracket Children | N/A | No bracket construction. |
| ☐ 10-Gate Risk Matrix | N/A | No signal evaluation. |
| ☐ Signal Freshness Windows | N/A | No signal processing. |
| ☐ No-Fly Zone (Close) | N/A | No order submission. |
| ☐ Daily Strategy Wake | N/A | No strategy dispatch. |
| ☐ Write-Ahead Order Audit | N/A — but COMPLIANT | Reconciliation reads and updates existing audit records. It does not submit new orders, so write-ahead does not apply. However, all audit updates use synchronous commits. |
| ☐ PermId Tracking | ✅ PASS | All order matching uses PermId as primary key. Contract_Identity is used for position matching. Session-scoped OrderId is never used as the primary matching key. |
| ☐ Decimal Money Path | ✅ PASS | All quantity comparisons use `Decimal` via `to_execution_decimal()`. Position matching uses exact zero-delta comparison (no epsilon tolerance). |

---

## Test Boundary Design

### External Boundary

The external boundary is `IBKRGateway.request_positions()`, `request_open_orders()`, and `request_executions()`. In tests, the gateway is replaced by a duck-typed mock that directly injects events into the reconciler's consumer queue:

```python
class MockGateway:
    """Records outbound calls and injects response events into a queue."""
    def __init__(self, consumer_queue: asyncio.Queue):
        self.calls: list[tuple] = []
        self._queue = consumer_queue
        self._kill_switch = asyncio.Event()

    async def request_positions(self) -> None:
        self.calls.append(("request_positions",))
    async def request_open_orders(self) -> None:
        self.calls.append(("request_open_orders",))
    async def request_executions(self, req_id, exec_filter) -> None:
        self.calls.append(("request_executions", req_id))
    def register_consumer(self, name, queue, event_types) -> None:
        pass  # reconciler uses its own queue
    def deregister_consumer(self, name) -> None:
        pass

    async def inject_events(self, events: list[dict]) -> None:
        """Helper: feed events into the reconciler's queue."""
        for e in events:
            await self._queue.put(e)
```

### Test Tier Classification

| Tier | Scope | Marker |
|---|---|---|
| **Unit** | Event validation, Contract_Identity extraction, net virtual position computation, phase transition validation, PID liveness (mocked OS calls), crash detection, discrepancy classification, adoption logic, Decimal comparison, kill switch abort. | None (default) |
| **Integration (mocked boundary)** | Full `run()` flow: inject events → reconciliation → result. Order reconciliation + fill recovery → ledger update. Position reconciliation → policy enforcement → verification pass. Crash detection → incident journal. Gateway callback → event dict → consumer queue. | None (default) |
| **Integration (live connection)** | Real TWS: reqPositions round-trip, reqAllOpenOrders round-trip, reqExecutions round-trip. | `@pytest.mark.requires_tws` |

### Key Mock Patterns

- **Gateway events**: Injected directly into the reconciler's `asyncio.Queue` after `register_consumer()`.
- **Audit DB**: Real `sqlite3` in `tmp_path` — no mocking needed for SQLite.
- **StatePersistence**: Real instance with `tmp_path` databases — it's fully testable offline.
- **VirtualLedger**: Real instance — simple in-memory class, no external dependencies.
- **Notifier**: Mock object that records calls for assertion.
- **OS/platform**: `monkeypatch` for `os.kill()` and `ctypes.windll` in PID liveness tests.

---

## Forward-Compatibility Check (§9a)

| Later Feature | Dependency on 4.6 | How This Design Accommodates It |
|---|---|---|
| **5.1 — Strategy Dispatcher** | Reconciliation must complete before strategies activate | `BootReconciler.run()` returns `ReconciliationResult`. `live.py` gates strategy dispatch on `PASSED` or `ADOPTED`. |
| **5.2 — Capital Allocation** | Needs populated VirtualLedger at startup | Reconciliation populates the ledger (rehydration + downtime fills). The same ledger instance is passed to `ExecutionManager` and downstream to capital allocation. |
| **5.3 — Live Drift Monitor** | Needs accurate position state | Reconciliation ensures virtual positions match broker before drift monitoring begins. |
| **5.4 — Kill Switch** | Kill switch can fire during reconciliation | `_check_kill_switch()` called at each major step. Reconciliation aborts cleanly on kill switch activation. |
| **5.5 — Graceful Shutdown** | Phase tracking for crash detection | `session_state.phase` column tracks process lifecycle. `mark_clean_shutdown()` sets `phase='stopped'` + `session_dirty=0`. Next boot detects crash from `dirty=1, phase≠stopped`. |
| **6.2 — Dashboard** | Session state visibility | `get_session_state()` query method provides phase, PID, active strategies for dashboard health panel. |

---


## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Phase Transition Validity

*For any* `(from_phase, to_phase)` pair drawn from the complete set of session phases (`booting`, `reconciling`, `gap_filling`, `operational`, `shutting_down`, `stopped`, `crashed`), `update_phase()` SHALL succeed if and only if the pair appears in the valid transitions dict OR `to_phase == "crashed"`. All other pairs SHALL raise `StateTransitionError` with no database mutation.

**Validates: Requirements 1.3**

### Property 2: Schema Migration Idempotence

*For any* initial `session_state` table schema (with or without the `phase`, `pid`, `active_strategies` columns in any combination), calling `_migrate_session_state()` N times (N ≥ 1) SHALL always result in a table containing all three new columns. The second and subsequent calls SHALL be safe no-ops — no errors, no duplicate columns, no data loss in pre-existing columns.

**Validates: Requirements 1.1, 1.8**

### Property 3: Crash Detection Completeness

*For any* session phase value drawn from the set `{booting, reconciling, gap_filling, operational, shutting_down, crashed}` (i.e., every phase except `stopped`) combined with `session_dirty=1`, the `BootReconciler._detect_previous_crash()` SHALL classify this as a prior crash and write an incident journal entry. The combination `(session_dirty=1, phase='stopped')` SHALL NOT trigger crash detection.

**Validates: Requirements 1.5, 9.1, 9.5**

### Property 4: Active Strategies JSON Round-Trip

*For any* list of valid strategy names (matching `[a-z][a-z0-9_]*`, 1-64 chars), serializing it to the `active_strategies` TEXT column as JSON and reading it back SHALL produce an identical list. Empty lists SHALL round-trip to `'[]'`.

**Validates: Requirements 1.6**

### Property 5: Net Virtual Position Algebraic Sum

*For any* set of virtual positions across N strategies (N ≥ 1) where each position has a `Decimal` quantity (positive, negative, or zero), the net virtual position per Contract_Identity SHALL equal the algebraic sum `sum(position.quantity for all strategies holding that Contract_Identity)`. The sum SHALL be computed using `Decimal` arithmetic with no float intermediate.

**Validates: Requirements 2.3, 2.4, 2.11**

### Property 6: Discrepancy Classification Correctness

*For any* pair of `(net_virtual_positions, physical_positions)` dicts keyed by Contract_Identity, each discrepancy SHALL be classified as exactly one of: `"broker_extra"` (physical present, virtual absent), `"virtual_extra"` (virtual present, physical absent), or `"quantity_mismatch"` (both present, quantities differ). When all Contract_Identity keys have matching quantities, zero discrepancies SHALL be produced.

**Validates: Requirements 2.5, 2.6, 2.7, 2.8**

### Property 7: Intentional Close Filtering

*For any* virtual position with `close_reason` not None, `side == "FLAT"`, and `quantity == 0`, if the broker reports no position for that Contract_Identity, the reconciler SHALL NOT raise a discrepancy. If the broker DOES report a non-zero position for that same Contract_Identity, the reconciler SHALL raise a discrepancy regardless of the `close_reason` value.

**Validates: Requirements 5.3, 5.4, 5.5**

### Property 8: Order Matching by PermId (Set Partition)

*For any* set of local order records L (with PermIds) and broker open orders B (with PermIds), PermId matching SHALL partition the union into three disjoint sets: `matched = L ∩ B` (by PermId), `unmatched_local = L ∖ B`, and `unknown_broker = B ∖ L`. The three sets SHALL be exhaustive (`matched ∪ unmatched_local ∪ unknown_broker = L ∪ B`) and pairwise disjoint.

**Validates: Requirements 3.3, 3.4, 3.5, 3.6, 4.1, 4.2**

### Property 9: Auto-Adopt Verification Invariant

*For any* set of position discrepancies resolved via auto-adopt, the single verification re-comparison (not a loop) SHALL produce zero remaining discrepancies. If any discrepancy remains after the single verification pass, the reconciler SHALL escalate to `FAILED` regardless of policy setting.

**Validates: Requirements 6.4, 6.7**

### Property 10: OrderIdDispenser Seeded Flag Monotonicity

*For any* sequence of N ≥ 1 calls to `OrderIdDispenser.seed()` with valid positive integers, `is_seeded` SHALL be `False` before the first call and `True` after every call. Once `True`, it SHALL never revert to `False`.

**Validates: Requirements 8.2, 8.3**

### Property 11: Event Validation Accepts Valid, Rejects Invalid

*For any* event dict generated with all required fields present and valid types, `_validate_position_event()` / `_validate_open_order_event()` / `_validate_exec_details_event()` SHALL return `True`. *For any* event dict missing one or more required fields, or with a required field of wrong type, the corresponding validator SHALL return `False` and log WARNING.

**Validates: Requirements 13.6**

### Property 12: Gateway Callback Field Preservation

*For any* valid `execDetails` callback invocation with arguments `(reqId, contract, execution)`, the structured event dict pushed to `janus_queue.sync_q` SHALL contain `perm_id`, `order_id`, `exec_id`, `shares`, `price`, `side`, and `contract` fields extracted from the callback arguments. No field SHALL be omitted or have a different value than the source.

**Validates: Requirements 12.2, 12.3**

---

## Testing Strategy

### Dual Testing Approach

- **Unit tests**: Verify individual components in isolation — phase transitions, migration idempotence, event validation, Contract_Identity extraction, net position computation, discrepancy classification, intentional close filtering, PID liveness mocking, Decimal comparison, kill switch abort.
- **Property tests** (Hypothesis): Verify universal properties across randomized inputs — phase transition validity, migration idempotence, crash detection completeness, JSON round-trip, net algebraic sum, discrepancy classification, intentional close filtering, PermId set matching, auto-adopt verification, seeded flag monotonicity, event validation, callback field preservation.

### Property-Based Testing Configuration

- Library: **Hypothesis** (already in use project-wide)
- Minimum 100 iterations per property test
- Each property test references its design document property number
- Tag format: **Feature: boot-reconciliation, Property {N}: {title}**

### Coverage Target

- 100% line coverage for `src/execution/reconciliation.py` — part of the Live Order Path critical path per `tech_constraints.md` §5.
- Gateway extension methods (3 new callbacks + 1 outbound): covered in `tests/unit/gateway/`.
- Modified files (`execution.py`, `state.py`, `order_ids.py`): existing coverage maintained; new code paths tested.

### Test Organization

```
tests/unit/execution/
├── test_reconciliation.py             # Unit tests for BootReconciler
├── test_reconciliation_properties.py  # Property-based tests (12 properties)
├── test_reconciliation_integration.py # Multi-component mocked-boundary tests
├── test_execution.py                  # (existing) — updated for close_reason, flatten_position, ledger param
├── test_state.py                      # (existing) — updated for migration, phase tracking, close_reason
tests/unit/gateway/
├── test_gateway_executions.py         # New gateway callbacks + outbound method
├── test_gateway.py                    # (existing) — KNOWN_EVENT_TYPES count updated
tests/integration/execution/
├── test_reconciliation_live.py        # Deferred — @pytest.mark.requires_tws
```

### Key Test Scenarios

| Scenario | Type | Description |
|---|---|---|
| First-ever boot (EC-1) | Unit | No session_state row, no positions. Reconciliation passes trivially. |
| Clean restart (EC-2) | Unit | session_dirty=0, phase=stopped. No crash detected. Standard reconciliation. |
| Crash during trading (EC-3) | Integration | dirty=1, phase=operational. Downtime fills recovered via reqExecutions. |
| Multi-strategy opposing positions (EC-5) | Property | Strategy A long 100, B short 50. Net +50 matches broker +50. |
| Kill switch during reconciliation (EC-6) | Unit | kill_switch_event set mid-sequence. Abort, phase=crashed. |
| TWS disconnect during reconciliation (EC-7) | Unit | IBKRConnectionError from request_positions(). Failed result. |
| Orphan broker position (EC-9) | Integration | Broker has MSFT, ledger doesn't. Auto-adopt assigns to orphan strategy. |
| Intentional close (EC-10) | Property | Flat position with close_reason. Broker has no position. No discrepancy. |
| Partial fill during downtime (EC-11) | Integration | 60/100 filled during downtime. reqExecutions returns fill. Ledger updated. |
| Multiple downtime fills (EC-13) | Integration | 3 partial fills for same order. Applied sequentially for FIFO basis. |
| Phase migration idempotence | Property | Run migration 3 times on same DB. All columns present, no errors. |
| Event validation edge cases | Property | Missing fields, wrong types, extra fields. Accept/reject correctly. |
| PID liveness — Linux vs Windows | Unit | Monkeypatched os.kill / ctypes for both platforms. |
| Verification pass after adoption | Property | Adopt discrepancies, re-compare. Zero remaining. |
| reqExecutions timeout (EC-8) | Unit | 30s timeout. Unresolvable orders fall to policy. |
| Unknown broker order (EC-9 variant) | Unit | Broker order not in audit DB. CRITICAL log. Policy enforcement. |

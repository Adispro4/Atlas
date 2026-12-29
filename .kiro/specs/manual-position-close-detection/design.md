# Design Document — Feature 9.2: Manual Position Close Detection

## Overview

Feature 9.2 delivers three capabilities:

1. **System-managed position commands** — `PositionCommandHandler` in `src/execution/position_commands.py` processes flatten/reduce requests from CLI and API, routing them through `ExecutionManager.submit_operator_command()` (new method) which delegates to the existing `submit_signal()` pipeline with `BracketPolicy.EXEMPT` and `is_exit_order=True`.

2. **External close safety monitor** — `PositionMonitor` in `src/execution/position_monitor.py` runs as an independent `asyncio.Task` that periodically calls `gateway.request_positions()`, compares broker-reported physicals against virtual ledger net positions, classifies discrepancies via `gateway.request_executions()` cross-reference, and triggers strategy pauses + ledger correction on confirmed external closes.

3. **CLI and API entry points** — `live.py` gains `flatten` and `reduce` subcommands that POST to a minimal FastAPI server started alongside the main TaskGroup. `src/dashboard/position_routes.py` hosts two REST endpoints that delegate to `PositionCommandHandler`.

Shared reconciliation utilities (`validate_position_event`, `build_contract_identity`, `compute_net_virtual_positions`) are extracted from `BootReconciler` into `src/execution/_position_utils.py` so both `BootReconciler` and `PositionMonitor` consume a single implementation.

---

## Architecture

### 2.1 Module Dependency Diagram

```
live.py (boot wiring)
  │
  ├── src/execution/position_monitor.py  ← NEW
  │     ├── src/execution/_position_utils.py  ← NEW (shared utilities)
  │     ├── src/execution/execution.py  (VirtualLedger, ExecutionManager)
  │     ├── src/execution/state.py  (StatePersistence)
  │     ├── src/gateway/gateway.py  (IBKRGateway — position/exec events)
  │     └── src/core/context.py  (LiveContext)
  │
  ├── src/execution/position_commands.py  ← NEW
  │     ├── src/execution/execution.py  (ExecutionManager.submit_operator_command)
  │     ├── src/execution/state.py  (StatePersistence — risk events, lifecycle)
  │     └── src/core/context.py  (LiveContext)
  │
  ├── src/dashboard/position_routes.py  ← NEW
  │     └── src/execution/position_commands.py  (PositionCommandHandler)
  │
  └── src/execution/reconciliation.py  ← MODIFIED (delegates to _position_utils)
        └── src/execution/_position_utils.py  ← NEW
```

### 2.2 Files Created

| File | Responsibility |
|------|---------------|
| `src/execution/_position_utils.py` | Three standalone functions extracted from `BootReconciler`: `validate_position_event()`, `build_contract_identity()`, `compute_net_virtual_positions()` |
| `src/execution/position_monitor.py` | `PositionMonitor` class — periodic `reqPositions()` polling, discrepancy classification via `reqExecutions()`, external close response (ledger adjust, pause, alert) |
| `src/execution/position_commands.py` | `PositionCommandHandler` class — validates flatten/reduce requests, delegates to `ExecutionManager.submit_operator_command()`, returns structured results |
| `src/dashboard/__init__.py` | Empty package init (dashboard package created for first time) |
| `src/dashboard/position_routes.py` | Minimal FastAPI app with `POST /api/strategy/{name}/flatten/{symbol}` and `POST /api/strategy/{name}/reduce/{symbol}` routes |

### 2.3 Files Modified

| File | Change Summary |
|------|---------------|
| `src/core/config.py` | Add `MonitoringConfig` model with `position_poll_interval_sec`, `position_monitor_enabled`, `api_port`. Add to `SystemConfig`. |
| `src/execution/execution.py` | Add `submit_operator_command()` method. Add `is_exit_order: bool = False` parameter to `submit_signal()`. Add `_symbol_adjustment_locks: dict[str, asyncio.Event]` field. |
| `src/execution/reconciliation.py` | Delegate `_validate_position_event()`, `_build_contract_identity()`, `_compute_net_virtual_positions()` to `_position_utils.py`. Private methods become thin wrappers. |
| `src/execution/__init__.py` | Add `PositionCommandHandler`, `PositionMonitor` to imports and `__all__`. |
| `live.py` | Add `flatten`/`reduce` subcommands to parser. Add PositionMonitor task + minimal FastAPI server to TaskGroup. Wire CLI handlers. |

---

## Components and Interfaces

### 3.1 Global System Integration Matrix

### 3.1 Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/gateway/gateway.py` → `position()` callback | Broker position snapshot | janus queue → consumer queue fan-out | `dict` with keys: `type="position"`, `account: str`, `contract: dict` (conId, symbol, secType, exchange, currency), `position: float`, `avg_cost: float` | ✅ Verified lines 617–648 |
| `src/gateway/gateway.py` → `positionEnd()` callback | Terminal marker | janus queue → consumer queue fan-out | `dict` with keys: `type="position_end"`, `timestamp: datetime` | ✅ Verified lines 650–657 |
| `src/gateway/gateway.py` → `execDetails()` callback | Execution report | janus queue → consumer queue fan-out | `dict` with keys: `type="exec_details"`, `req_id: int`, `perm_id: int`, `order_id: int`, `exec_id: str`, `side: str`, `shares: float`, `price: float`, `contract: dict` | ✅ Verified lines 660–701 |
| `src/gateway/gateway.py` → `execDetailsEnd()` callback | Terminal marker | janus queue → consumer queue fan-out | `dict` with keys: `type="exec_details_end"`, `req_id: int` | ✅ Verified lines 703–718 |
| `src/execution/execution.py` → `VirtualLedger.get_all_positions()` | All virtual positions | Direct method call | `dict[str, dict[str, VirtualPosition]]` — outer key=strategy_name, inner key=symbol. Returns shallow copy. | ✅ Verified lines 231–241 |
| `src/execution/execution.py` → `VirtualLedger.get_position()` | Single position snapshot | Direct method call | `VirtualPosition` — frozen dataclass. Returns default FLAT if unknown pair. | ✅ Verified lines 192–217 |
| `src/execution/state.py` → `StatePersistence.get_state()` | Strategy lifecycle state | Direct method call | `str` — one of `VALID_TRANSITIONS` keys. Raises `KeyError` if unregistered. | ✅ Verified lines 1575–1589 |
| `src/execution/state.py` → `StatePersistence.get_intentionally_closed_positions()` | Intentionally closed positions | Direct method call | `dict[tuple[str, str], str]` — keys are `(strategy_name, symbol)`, values are `close_reason`. Filters `quantity=0 AND close_reason IS NOT NULL`. | ✅ Verified lines 1225–1245 |
| `src/core/config.py` → `SystemConfig` | Configuration | Constructor injection via `LiveContext.config` | Frozen Pydantic model. `monitoring.position_poll_interval_sec: int`, `monitoring.position_monitor_enabled: bool`, `monitoring.api_port: int`, `ibkr.trading_mode: str`. | ✅ (New section; verified parent model) |
| `src/core/context.py` → `LiveContext` | Infrastructure container | Constructor injection | Frozen dataclass: `config`, `janus_queue`, `request_id_dispenser`, `audit_db_path`, `state_db_path`, `notifier`, `order_id_dispenser`, `rate_limiter`. | ✅ Verified full class |

### 3.2 Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/execution/execution.py` → `ExecutionManager.submit_operator_command()` | Flatten/reduce order | Direct async method call | Returns `OrderResult` frozen dataclass: `status: str`, `order_id: int \| None`, `rejection_reason: str \| None`, `gate_result: GateResult \| None`. | NEW method (designed below) |
| `src/execution/state.py` → `StatePersistence.transition_state()` | Lifecycle pause | Direct method call | `transition_state(strategy_name: str, to_state: str, *, reason: str)`. Raises `StateTransitionError` on invalid transition, `KeyError` on unregistered. | ✅ Verified lines 1591–1690 |
| `src/execution/state.py` → `StatePersistence.persist_position()` | Updated position write | Direct method call | `persist_position(position: VirtualPosition) -> None`. `INSERT OR REPLACE` keyed on `UNIQUE(strategy_name, symbol)`. Synchronous commit. | ✅ Verified lines 2127–2163 |
| `src/execution/state.py` → `StatePersistence.write_risk_event()` | Audit event | Direct method call | `write_risk_event(*, strategy_name, symbol, event_type, reason, error_code=None, gate_number=None, severity=None) -> None`. Validates `event_type` against `_VALID_EVENT_TYPES`. Best-effort — logs WARNING on failure. | ✅ Verified lines 1968–2044 |
| `src/execution/state.py` → `StatePersistence.write_incident()` | Incident journal file | Direct method call | `write_incident(*, event_type: str, details: dict[str, object]) -> None`. Writes to `logs/incidents/`. No event_type validation (any string accepted). Best-effort. | ✅ Verified lines 2284–2297 |
| `src/gateway/gateway.py` → `IBKRGateway.request_positions()` | Outbound IBKR call | Direct async method call | `async request_positions() -> None`. Checks outbound preconditions, acquires rate limiter, calls `EClient.reqPositions()`. | ✅ Verified lines 1413–1416 |
| `src/gateway/gateway.py` → `IBKRGateway.request_executions()` | Outbound IBKR call | Direct async method call | `async request_executions(req_id: int, exec_filter: Any) -> None`. Takes `ibapi.execution.ExecutionFilter`. | ✅ Verified lines 1424–1437 |
| `src/dashboard/position_routes.py` | HTTP JSON responses | FastAPI route return | `{"status": "submitted"\|"rejected"\|"error", "order_id": int\|null, "reason": str\|null}` | NEW (designed below) |
| Feature 6.2 (Dashboard — PLANNED) | Full dashboard extension | FastAPI app consumed by the dashboard build | The minimal FastAPI app object will be extended with full HTMX routes. | PLANNED — not yet implemented |

### 3.3 State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `live_state.sqlite` | `strategy_positions` | UPDATE (via `persist_position`) | External close ledger adjustment (Req 8 AC-3) |
| `live_state.sqlite` | `strategy_state` | UPDATE `current_state` to `"paused"` | External close → `transition_state()` (Req 8 AC-5) |
| `audit.sqlite` | `strategy_transitions` | INSERT | Via `transition_state()` audit write (Req 8 AC-5) |
| `audit.sqlite` | `order_audit` | INSERT + UPDATE | Flatten/reduce orders via `submit_signal()` write-ahead (Req 2 AC-5, Req 10 AC-1) |
| `live_state.sqlite` | `risk_events` | INSERT | External close → `write_risk_event(event_type="risk_gate_rejection")` (Req 8 AC-7); operator command → `write_risk_event(event_type="graceful_pause")` (Req 2 AC-7) |
| `logs/incidents/` | JSON file | CREATE | External close → `write_incident(event_type="external_close_detected")` (Req 8 AC-8) |

**Event type validation note**: Both `"risk_gate_rejection"` and `"graceful_pause"` are already in `StatePersistence._VALID_EVENT_TYPES`. The incident journal's `write_incident()` accepts any string for `event_type` — no addition needed. No changes to `_VALID_EVENT_TYPES` are required.

---

## 4. Components and Interfaces

### 3.2 `src/execution/_position_utils.py` — Shared Reconciliation Utilities

Three standalone functions extracted from `BootReconciler`. No class, no state, no mutable globals.

```python
"""Shared position reconciliation utilities.

Extracted from ``BootReconciler`` (Feature 4.6) so both the boot
reconciler and the runtime ``PositionMonitor`` (Feature 9.2) share
a single implementation.  Pure functions — no state, no I/O.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.execution.execution import VirtualLedger

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

DEFAULT_IDENTITY_SUFFIX: tuple[str, str, str] = ("STK", "SMART", "USD")


def validate_position_event(event: dict[str, Any]) -> bool:
    """Validate a broker position event at the trust boundary.

    Checks: ``contract`` dict with ``symbol/secType/exchange/currency``
    strings, ``position`` numeric, ``avg_cost`` numeric.

    Returns ``True`` if valid, ``False`` (with WARNING log) if not.
    """
    ...


def build_contract_identity(
    contract_dict: dict[str, Any],
) -> tuple[str, str, str, str]:
    """Extract ``(symbol, secType, exchange, currency)`` from a gateway contract dict."""
    ...


def compute_net_virtual_positions(
    ledger: VirtualLedger,
    physical_identity_map: dict[str, tuple[str, str, str, str]] | None = None,
) -> dict[tuple[str, str, str, str], Decimal]:
    """Compute algebraic net position per contract identity.

    Iterates all strategy positions in *ledger*, maps each symbol
    to its contract identity via *physical_identity_map* (falls back
    to ``DEFAULT_IDENTITY_SUFFIX`` when unmapped), and sums quantities.

    Parameters
    ----------
    ledger : VirtualLedger
        In-memory position tracker.
    physical_identity_map : dict or None
        Symbol → full identity tuple.  When ``None``, all symbols use
        the default suffix ``("STK", "SMART", "USD")``.
    """
    ...
```

**`__all__`**: `["DEFAULT_IDENTITY_SUFFIX", "build_contract_identity", "compute_net_virtual_positions", "validate_position_event"]`

**BootReconciler migration**: The three existing private methods on `BootReconciler` become thin wrappers that delegate to the shared functions. The `_DEFAULT_IDENTITY_SUFFIX` class constant is removed; callers use `_position_utils.DEFAULT_IDENTITY_SUFFIX`. The `_compute_net_virtual_positions` wrapper handles the BootReconciler-specific fallback to `self._last_physical_positions` before calling the shared function.

### 3.3 `src/execution/position_commands.py` — PositionCommandHandler

```python
"""Operator position management — flatten and reduce commands.

Validates inputs, checks preconditions, delegates to
``ExecutionManager.submit_operator_command()``, and records
audit events.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.execution.execution import ExecutionManager, OrderResult, VirtualLedger
    from src.execution.state import StatePersistence

_SYMBOL_PATTERN: re.Pattern[str] = re.compile(r"^[A-Z0-9._-]{1,20}$")

@dataclass(frozen=True)
class CommandResult:
    """Immutable result from a flatten or reduce command.

    Maps directly to the JSON response for API endpoints and
    the stdout message for CLI handlers.
    """
    status: str          # "submitted" | "rejected" | "no_action" | "error"
    order_id: int | None = None
    reason: str | None = None


class PositionCommandHandler:
    """Processes operator-initiated flatten and reduce commands.

    Constructor-injected dependencies.  No gateway interaction —
    delegates all order submission to ``ExecutionManager``.
    """

    def __init__(
        self,
        execution_manager: ExecutionManager,
        ledger: VirtualLedger,
        state_persistence: StatePersistence,
        *,
        audit_db_path: Any | None = None,
    ) -> None: ...

    async def flatten(
        self,
        strategy_name: str,
        symbol: str,
        *,
        source: str = "cli",
    ) -> CommandResult:
        """Flatten a strategy's position in a symbol to zero.

        Steps:
          1. Validate symbol against ``_SYMBOL_PATTERN``.
          2. Verify strategy exists in ``state_persistence``
             (``get_state()``; ``KeyError`` → not found).
          3. Look up position via ``ledger.get_position()``.
          4. If quantity is zero → return ``CommandResult(status="no_action")``.
          5. Check for in-flight flatten order in ``order_audit``
             (status ``SUBMITTED``/``PARTIAL_FILL`` with matching
             strategy+symbol and ``rejection_reason="operator_flatten_command"``).
             If found → return ``CommandResult(status="rejected",
             reason="flatten_already_in_flight")``.
          6. Record ``risk_event`` with ``event_type="graceful_pause"``,
             ``reason=f"operator_{source}_flatten_command"`` (best-effort).
          7. Call ``execution_manager.submit_operator_command()``.
          8. Return ``CommandResult`` from the ``OrderResult``.
        """
        ...

    async def reduce(
        self,
        strategy_name: str,
        symbol: str,
        quantity: float,
        *,
        source: str = "cli",
    ) -> CommandResult:
        """Reduce a strategy's position by *quantity* units.

        Steps:
          1. Validate symbol against ``_SYMBOL_PATTERN``.
          2. Validate quantity: finite, > 0.
          3. Verify strategy exists and is in ``active`` or ``paused``
             state (``get_state()``; ``KeyError`` → not found).
          4. Look up position via ``ledger.get_position()``.
          5. If side is ``FLAT`` → return rejected ("no_position").
          6. If ``quantity > abs(current_position.quantity)`` → return
             rejected ("exceeds_position").
          7. Record ``risk_event`` (best-effort, same as flatten).
          8. Call ``execution_manager.submit_operator_command()``.
          9. Return ``CommandResult``.
        """
        ...
```

**`__all__`**: `["CommandResult", "PositionCommandHandler"]`

### 3.4 `src/execution/execution.py` — New `submit_operator_command()` Method

Two changes to `ExecutionManager`:

**Change 1**: Add `is_exit_order: bool = False` parameter to `submit_signal()` (line ~857), passed through to `risk_gate.evaluate()` instead of the current hardcoded `is_exit_order=False`.

**Change 2**: New method:

```python
async def submit_operator_command(
    self,
    *,
    strategy_name: str,
    symbol: str,
    target_quantity: Decimal,
    current_side: str,
    source: str = "cli",
) -> OrderResult:
    """Submit an operator-initiated flatten or reduce order.

    Constructs a ``SignalOutput`` that produces the correct delta
    when processed by ``submit_signal()``.  Bypasses signal-level
    validation (timeframe, bracket) by using:
      - ``timeframe="1 day"`` → Gate 4 freshness window is ``None``
        (always fresh)
      - ``bracket_policy=BracketPolicy.EXEMPT`` → Gate 9 skipped
      - ``is_exit_order=True`` → Gate 3 (no-fly) and Gate 8 (price
        cap) permit exit orders
      - ``bar_close_time=datetime.now(UTC)`` → within any freshness
        window

    **Design note (INC-1):** Requirements Req 2 AC-4 states 'Gate 4
    SHALL be SKIPPED.'  The implementation achieves this by passing
    ``timeframe='1 day'`` which has ``freshness_window=None`` in the
    risk gate's lookup table, making Gate 4 always-pass.  This avoids
    adding structural skip logic to the risk gate pipeline — the gate
    evaluates normally but can never fail for this timeframe.  The
    outcome is identical to skipping.

    Parameters
    ----------
    strategy_name : str
        Target strategy (must be registered).
    symbol : str
        Instrument ticker.
    target_quantity : Decimal
        Desired absolute position after the order fills.
        ``Decimal("0")`` for flatten.
    current_side : str
        Current position direction: ``"LONG"`` or ``"SHORT"``.
        Used to determine signal direction.
    source : str
        ``"cli"`` or ``"api"`` — recorded in audit trail.

    Returns
    -------
    OrderResult
        Same as ``submit_signal()`` — ``"submitted"``, ``"rejected"``,
        ``"validation_error"``, etc.
    """
```

**Signal construction logic**:
- For flatten (target=0): Use `signal` opposite to current direction (`-1` if LONG, `1` if SHORT), `target_position_size=0.0`.
- For reduce to non-zero: Use `signal` same as current direction (`1` if LONG, `-1` if SHORT), `target_position_size=float(target_quantity)`.
- For reduce to zero: Same as flatten.
- `metadata.stop_loss_price` and `metadata.take_profit_price` set to `avg_entry_price * 0.5` and `avg_entry_price * 1.5` respectively (placeholder values that pass `Field(gt=0)` validation; not used because `BracketPolicy.EXEMPT`).
- `confidence=1.0`.
- `last_price=float(avg_entry_price)` — used only for Gate 5/6 notional calculations. Gate 8 is skipped (`is_exit_order=True`).
- Contract constructed from symbol using `EquityContract(symbol=symbol, exchange="SMART", currency="USD")` as default. Future multi-asset support would resolve the correct contract type from the position's `sec_type`.

**Change 3**: Add `symbol_adjustment_locks: dict[str, asyncio.Event] | None = None` keyword parameter to `ExecutionManager.__init__()`. Store as `self._symbol_adjustment_locks = symbol_adjustment_locks if symbol_adjustment_locks is not None else {}`. The dict is created once in `live.py` and injected into both `ExecutionManager` and `PositionMonitor` constructors, so both classes share the same dict instance without accessing each other's private attributes (contracts.md §1 compliance). In `submit_signal()`, before the risk gate evaluation (after step 8, before step 9), add a lock check:

```python
# Step 8b: Symbol adjustment lock (Feature 9.2, Req 8 AC-11)
if self._symbol_adjustment_locks and symbol in self._symbol_adjustment_locks:
    lock_event = self._symbol_adjustment_locks[symbol]
    if not lock_event.is_set():
        try:
            await asyncio.wait_for(lock_event.wait(), timeout=5.0)
        except TimeoutError:
            return OrderResult(
                status="rejected",
                rejection_reason="symbol_locked_during_external_close_adjustment",
            )
```

When `self._symbol_adjustment_locks` is empty (default for backward compatibility) or the symbol is not present, no blocking occurs.

### 3.5 `src/execution/position_monitor.py` — PositionMonitor

```python
"""Runtime position monitor — detects external position changes.

Periodically polls ``reqPositions()`` via the gateway, compares
broker-reported physical positions against virtual ledger net
positions, classifies discrepancies via ``reqExecutions()`` cross-
reference, and triggers strategy pauses + ledger correction on
confirmed external closes.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from src.core.precision import to_execution_decimal
from src.execution._position_utils import (
    build_contract_identity,
    compute_net_virtual_positions,
    validate_position_event,
)

if TYPE_CHECKING:
    from pathlib import Path
    from src.core.context import LiveContext
    from src.execution.execution import ExecutionManager, VirtualLedger
    from src.execution.state import StatePersistence


@dataclass(frozen=True)
class DiscrepancyClassification:
    """Result of classifying a single symbol's discrepancy."""
    symbol: str
    virtual_qty: Decimal
    physical_qty: Decimal
    delta: Decimal
    classification: str  # "timing_lag" | "external_close" | "broker_extra" | "unexplained" | "stale_timing_lag"
    matched_perm_ids: list[int] = field(default_factory=list)


class PositionMonitor:
    """Periodic position discrepancy detector and response engine.

    Runs as an independent ``asyncio.Task`` started after boot
    reconciliation.  All external dependencies constructor-injected.
    """

    _POSITION_END_TIMEOUT_DIVISOR: float = 2.0
    _POSITION_END_TIMEOUT_MAX: float = 15.0
    _MAX_CONSECUTIVE_TIMEOUTS: int = 3
    _MAX_CONSECUTIVE_EXCEPTIONS: int = 3
    _EXEC_RESPONSE_TIMEOUT: float = 10.0
    _EXEC_RETRY_DELAY: float = 5.0
    _STALE_TIMING_LAG_THRESHOLD: int = 3

    def __init__(
        self,
        *,
        context: LiveContext,
        gateway: Any,
        ledger: VirtualLedger,
        state_persistence: StatePersistence,
        execution_manager: ExecutionManager,
        kill_switch_event: asyncio.Event,
        shutdown_event: asyncio.Event,
        symbol_adjustment_locks: dict[str, asyncio.Event],
        notifier: Any | None = None,
    ) -> None:
        self._context = context
        self._config = context.config
        self._gateway = gateway
        self._ledger = ledger
        self._state_persistence = state_persistence
        self._execution_manager = execution_manager
        self._kill_switch_event = kill_switch_event
        self._shutdown_event = shutdown_event
        self._symbol_adjustment_locks = symbol_adjustment_locks
        self._notifier = notifier

        self._poll_interval: int = self._config.monitoring.position_poll_interval_sec
        self._consumer_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._consumer_registered: bool = False
        self._last_check_time: datetime | None = None
        self._consecutive_timeout_count: int = 0
        self._consecutive_exception_count: int = 0
        self._timing_lag_counters: dict[str, int] = {}

    # ── Consumer Registration ────────────────────────────────────────

    _MONITOR_EVENT_TYPES: frozenset[str] = frozenset({
        "position", "position_end",
        "exec_details", "exec_details_end",
    })

    def _register_consumer(self) -> None:
        """Register as gateway consumer. Raises on failure."""
        ...

    def _deregister_consumer(self) -> None:
        """Deregister from gateway. No-op if not registered."""
        ...

    # ── Main Loop ────────────────────────────────────────────────────

    async def run(self) -> None:
        """Main polling loop.

        1. Register as gateway consumer.
        2. Loop: sleep → check guards → poll → classify → respond.
        3. Deregister on exit.
        """
        ...

    async def _poll_cycle(self) -> None:
        """Execute one position poll and comparison cycle.

        Steps:
          1. Call ``gateway.request_positions()``.
          2. Collect events until ``position_end`` with computed timeout.
          3. Parse physical positions using shared utilities.
          4. Compute net virtual positions.
          5. Compare and detect discrepancies.
          6. If discrepancies found → classify → respond.
          7. Update ``_last_check_time``.
        """
        ...

    # ── Position Collection ──────────────────────────────────────────

    async def _collect_positions(self) -> dict[tuple[str, str, str, str], Decimal] | None:
        """Collect position events from the consumer queue.

        Returns physical position dict or ``None`` on timeout.
        Computes timeout as ``min(poll_interval / 2, 15s)`` per Req 6 AC-2.

        Each dequeued event is checked by type: ``position`` events
        are processed, ``position_end`` triggers collection termination,
        and any other event type (e.g., stray ``exec_details`` from a
        previous incomplete cycle) is silently discarded with a DEBUG
        log.  Same defensive filtering applies to
        ``_fetch_execution_reports()``: only ``exec_details`` and
        ``exec_details_end`` events are processed; others are discarded.
        """
        ...

    # ── Discrepancy Classification ───────────────────────────────────

    async def _classify_discrepancies(
        self,
        discrepancies: list[tuple[str, Decimal, Decimal, Decimal]],
        physical_identity_map: dict[str, tuple[str, str, str, str]],
    ) -> list[DiscrepancyClassification]:
        """Classify all discrepancies via batched ``reqExecutions()``.

        Single ``request_executions()`` call per Req 7 AC-1 (NFR-1
        budget).  Fills grouped by symbol client-side.

        Before per-symbol classification, collect all unique PermIds
        across all fills from all discrepant symbols.  Issue a single
        ``_batch_check_known_perm_ids(all_perm_ids)`` call.  Pass the
        resulting ``known_perm_ids`` set to each
        ``_classify_single_symbol()`` call.

        Classification rules (Req 7):
          - All fills matched + net qty == delta → ``"timing_lag"``
          - Any fill unmatched → ``"external_close"``
          - Zero fills OR partial match → ``"unexplained"`` (escalate
            as external close per Req 7 AC-8)
          - Timing lag for ≥3 consecutive checks →
            ``"stale_timing_lag"`` (escalate per Req 7 AC-9)
        """
        ...

    async def _fetch_execution_reports(
        self,
    ) -> dict[str, list[dict[str, Any]]] | None:
        """Fetch execution reports grouped by symbol.

        Returns ``None`` if both attempts fail (10s timeout + 5s
        retry per Req 7 AC-7).
        """
        ...

    def _classify_single_symbol(
        self,
        symbol: str,
        delta: Decimal,
        fills: list[dict[str, Any]],
        known_perm_ids: set[int],
    ) -> DiscrepancyClassification:
        """Classify a single symbol's discrepancy against its fills.

        Compares each fill's ``perm_id`` against the pre-fetched
        ``known_perm_ids`` set (from ``_batch_check_known_perm_ids()``)
        rather than issuing per-fill DB queries.
        """
        ...

    def _batch_check_known_perm_ids(self, perm_ids: set[int]) -> set[int]:
        """Query order_audit for all given PermIds in a single query.

        Executes ``SELECT perm_id FROM order_audit WHERE perm_id IN (...)``
        with the full set.  Returns the subset of PermIds that exist
        in the table.  Opens one independent read-only connection to
        audit DB, executes one query, closes.  Avoids per-fill
        connection overhead (IMP-1 audit finding).
        """
        ...

    # ── External Close Response ──────────────────────────────────────

    async def _handle_external_close(
        self,
        classifications: list[DiscrepancyClassification],
    ) -> None:
        """Execute the external close response protocol.

        For each confirmed external close (Req 8):
          1. Lock symbol via ``_symbol_adjustment_locks``.
          2. Compute pro-rata distribution across affected strategies.
          3. Adjust virtual ledger positions via
             ``ledger.restore_position()`` for each affected strategy.
             **Note (IMP-2):** ``VirtualLedger.restore_position()`` is
             documented as 'startup rehydration only' but its mechanics
             (inject a position + synthetic FIFO lot) are exactly what
             runtime adjustment requires.  The implementation task will
             update the method's docstring to document this additional
             caller: 'Also called by ``PositionMonitor._handle_external_close()``
             for runtime ledger corrections (Feature 9.2).'
          4. Persist adjusted positions.
          5. Transition affected active strategies to ``paused``.
          6. Write risk events, incident journal, notification.
          7. Unlock symbol.
        """
        ...

    def _compute_pro_rata_adjustments(
        self,
        symbol: str,
        delta: Decimal,
    ) -> list[tuple[str, Decimal, Decimal]]:
        """Compute per-strategy position adjustments.

        Returns list of ``(strategy_name, qty_before, qty_after)``
        tuples.  Ratio = ``abs(delta) / abs(total_virtual)``, capped
        at 1.0.  No strategy quantity goes below zero.
        """
        ...

    def _rollback_adjustments(
        self,
        adjustments: list[tuple[str, str, Decimal]],
    ) -> None:
        """Rollback in-memory VirtualLedger adjustments on persist failure.

        Restores each strategy's position to its pre-adjustment
        quantity (Req 8 AC-4).
        """
        ...
```

**`__all__`**: `["DiscrepancyClassification", "PositionMonitor"]`

### 3.6 `src/dashboard/position_routes.py` — Minimal FastAPI Server

```python
"""Minimal FastAPI server for position management endpoints.

Bound to ``127.0.0.1`` per ``tech_constraints.md`` §7.
Feature 6.2 will extend this app with full HTMX dashboard routes.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from src.execution.position_commands import PositionCommandHandler


_STRATEGY_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9._-]{1,20}$")


class ReduceRequestBody(BaseModel):
    """JSON body for the reduce endpoint."""
    model_config = {"strict": True}
    quantity: float = Field(gt=0, description="Absolute shares/contracts to reduce")


class PositionCommandResponse(BaseModel):
    """JSON response for flatten/reduce endpoints."""
    status: str          # "submitted" | "rejected" | "error"
    order_id: int | None = None
    reason: str | None = None


def create_position_app(
    command_handler: PositionCommandHandler,
) -> FastAPI:
    """Factory: create FastAPI app with position management routes.

    Parameters
    ----------
    command_handler : PositionCommandHandler
        The command handler instance (created during live.py boot).

    Returns
    -------
    FastAPI
        App with two routes, ready for uvicorn.
    """
    app = FastAPI(title="IBKR Live — Position Management", docs_url=None, redoc_url=None)

    @app.post(
        "/api/strategy/{name}/flatten/{symbol}",
        response_model=PositionCommandResponse,
    )
    async def flatten_position(name: str, symbol: str) -> PositionCommandResponse:
        """Flatten a strategy's entire position in a symbol."""
        # Validate path parameters
        if not _STRATEGY_NAME_PATTERN.fullmatch(name) or len(name) > 64:
            raise HTTPException(status_code=400, detail="Invalid strategy name format")
        if not _SYMBOL_PATTERN.fullmatch(symbol):
            raise HTTPException(status_code=400, detail="Invalid symbol format")

        try:
            result = await command_handler.flatten(name, symbol, source="api")
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Strategy '{name}' not found")
        except Exception:
            logger.exception("Flatten endpoint error", extra=_DOMAIN)
            return PositionCommandResponse(status="error", reason="internal_server_error")

        return PositionCommandResponse(
            status=result.status if result.status != "no_action" else "rejected",
            order_id=result.order_id,
            reason=result.reason if result.reason else (
                "no_position" if result.status == "no_action" else None
            ),
        )

    @app.post(
        "/api/strategy/{name}/reduce/{symbol}",
        response_model=PositionCommandResponse,
    )
    async def reduce_position(name: str, symbol: str, body: ReduceRequestBody) -> PositionCommandResponse:
        """Reduce a strategy's position by a specified quantity."""
        if not _STRATEGY_NAME_PATTERN.fullmatch(name) or len(name) > 64:
            raise HTTPException(status_code=400, detail="Invalid strategy name format")
        if not _SYMBOL_PATTERN.fullmatch(symbol):
            raise HTTPException(status_code=400, detail="Invalid symbol format")

        try:
            result = await command_handler.reduce(name, symbol, body.quantity, source="api")
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Strategy '{name}' not found")
        except Exception:
            logger.exception("Reduce endpoint error", extra=_DOMAIN)
            return PositionCommandResponse(status="error", reason="internal_server_error")

        return PositionCommandResponse(
            status=result.status,
            order_id=result.order_id,
            reason=result.reason,
        )

    return app
```

### 3.7 `live.py` Modifications

**Parser changes**: Add `flatten` and `reduce` subcommands via `parser.add_subparsers(dest="command")`. When `args.command is None`, run the gateway (existing behavior). When `args.command == "flatten"` or `"reduce"`, call the CLI handler.

**CLI handler** (inside `live.py`):

```python
async def _run_cli_command(config: SystemConfig, command: str, args: Any) -> int:
    """Send a position command to the running live.py API server.

    Returns exit code: 0 on success, 1 on failure.
    """
    import httpx
    import math

    port = config.monitoring.api_port
    base_url = f"http://127.0.0.1:{port}"

    # Validate inputs before sending
    if not re.fullmatch(r"[A-Z0-9._-]{1,20}", args.symbol):
        print(f"Error: invalid symbol format: {args.symbol}", file=sys.stderr)
        return 1

    # Check kill switch lockfile
    mode = config.ibkr.trading_mode.upper()
    lockfile = Path(".kiro") / f"KILLSWITCH_{mode}"
    if lockfile.exists():
        print(f"Error: kill switch lockfile present: {lockfile}", file=sys.stderr)
        return 1

    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            if command == "flatten":
                url = f"{base_url}/api/strategy/{args.strategy}/flatten/{args.symbol}"
                resp = await client.post(url)
            elif command == "reduce":
                url = f"{base_url}/api/strategy/{args.strategy}/reduce/{args.symbol}"
                resp = await client.post(url, json={"quantity": args.quantity})
            else:
                return 1
        except httpx.ConnectError:
            print("Error: cannot connect to live.py API server — is the live system running?", file=sys.stderr)
            return 1

    data = resp.json()
    if resp.status_code >= 400:
        print(f"Error: {data.get('detail', resp.text)}", file=sys.stderr)
        return 1

    if data["status"] == "submitted":
        print(f"Order submitted: order_id={data['order_id']}")
        return 0
    else:
        print(f"Command {data['status']}: {data.get('reason', 'unknown')}", file=sys.stderr)
        return 1
```

**TaskGroup wiring**: Inside `_run_gateway()`, after creating the `PositionCommandHandler` and `PositionMonitor`:

```python
# Feature 9.2: Position management API server
from src.dashboard.position_routes import create_position_app
import uvicorn

# Shared symbol adjustment lock dict (contracts.md §1 — constructor injection).
# Created once here, injected into both ExecutionManager and PositionMonitor.
# ExecutionManager receives it via the symbol_adjustment_locks= constructor
# parameter (added when ExecutionManager is created earlier in the boot sequence).
symbol_adjustment_locks: dict[str, asyncio.Event] = {}

command_handler = PositionCommandHandler(
    execution_manager=execution_manager,
    ledger=ledger,
    state_persistence=state_persistence,
    audit_db_path=context.audit_db_path,
)

position_monitor = PositionMonitor(
    context=context,
    gateway=gateway,
    ledger=ledger,
    state_persistence=state_persistence,
    execution_manager=execution_manager,
    kill_switch_event=kill_switch_event,
    shutdown_event=shutdown_event,
    symbol_adjustment_locks=symbol_adjustment_locks,
    notifier=getattr(context, "notifier", None),
)

# Create and start minimal FastAPI server
app = create_position_app(command_handler)
api_config = uvicorn.Config(
    app,
    host="127.0.0.1",
    port=config.monitoring.api_port,
    log_level="warning",
)
api_server = uvicorn.Server(api_config)

# Inside TaskGroup:
tg.create_task(position_monitor.run())
tg.create_task(api_server.serve())
```

**Dry run mode**: When `trading_mode == "dry_run"`, the PositionMonitor is NOT started (Req 9 AC-1). The API server IS started (Req 9 AC-3 — CLI/API commands work in dry run via the dry run fill simulation path).

---

## Data Models

### 5.1 Pydantic Models

**`ReduceRequestBody`** (in `src/dashboard/position_routes.py`):
```python
class ReduceRequestBody(BaseModel):
    model_config = {"strict": True}
    quantity: float = Field(gt=0)
```

**`PositionCommandResponse`** (in `src/dashboard/position_routes.py`):
```python
class PositionCommandResponse(BaseModel):
    status: str
    order_id: int | None = None
    reason: str | None = None
```

### 5.2 Frozen Dataclasses

**`CommandResult`** (in `src/execution/position_commands.py`):
```python
@dataclass(frozen=True)
class CommandResult:
    status: str          # "submitted" | "rejected" | "no_action" | "error"
    order_id: int | None = None
    reason: str | None = None
```

**`DiscrepancyClassification`** (in `src/execution/position_monitor.py`):
```python
@dataclass(frozen=True)
class DiscrepancyClassification:
    symbol: str
    virtual_qty: Decimal
    physical_qty: Decimal
    delta: Decimal
    classification: str  # "timing_lag" | "external_close" | "broker_extra" | "unexplained" | "stale_timing_lag"
    matched_perm_ids: list[int] = field(default_factory=list)
```

### 5.3 Signal Construction for Operator Commands

The `submit_operator_command()` method constructs a `SignalOutput` internally:

```python
from src.strategy.models import SignalMetadata, SignalOutput

# Determine signal direction
if target_quantity == Decimal("0"):
    # Flatten: use opposite direction
    signal_value = -1 if current_side == "LONG" else 1
else:
    # Reduce with residual: use same direction
    signal_value = 1 if current_side == "LONG" else -1

signal = SignalOutput(
    signal=signal_value,
    confidence=1.0,
    target_position_size=float(target_quantity),
    metadata=SignalMetadata(
        stop_loss_price=float(avg_entry_price * Decimal("0.5")),
        take_profit_price=float(avg_entry_price * Decimal("1.5")),
    ),
)
```

The SL/TP values are placeholders that pass `Field(gt=0)` validation. They are not used because `BracketPolicy.EXEMPT` routes to `_construct_single_order()` which ignores bracket prices.

---

## Configuration Schema

### New `MonitoringConfig` model in `src/core/config.py`:

```python
class MonitoringConfig(BaseModel):
    """Position monitoring and management API configuration."""
    model_config = {"frozen": True}

    position_poll_interval_sec: int = Field(default=30, ge=5, le=300)
    position_monitor_enabled: bool = True
    api_port: int = Field(default=8421, ge=1024, le=65535)
```

### Addition to `SystemConfig`:

```python
class SystemConfig(BaseModel):
    ...
    monitoring: MonitoringConfig = Field(default_factory=MonitoringConfig)
```

### config.yaml example:

```yaml
monitoring:
  position_poll_interval_sec: 30
  position_monitor_enabled: true
  api_port: 8421
```

**Design note (INC-2):** The `api_port` field is a design-phase implementation detail introduced by the approved Trade-off 1 (minimal FastAPI server). Requirements Req 1 describes operator-facing monitoring configuration; the API port is infrastructure plumbing. It was not added to requirements because it does not represent a user-facing behavioral requirement — it is an internal deployment parameter.

---

## Database / Ledger Schemas

No new tables are created. Feature 9.2 writes to existing tables:

| Table | Database | Writes |
|---|---|---|
| `strategy_positions` | `live_state.sqlite` | `persist_position()` on external close ledger adjustment |
| `strategy_state` | `live_state.sqlite` | `transition_state()` to `"paused"` on external close |
| `risk_events` | `live_state.sqlite` | `write_risk_event()` for both external close and operator commands |
| `strategy_transitions` | `audit.sqlite` | Via `transition_state()` audit write |
| `order_audit` | `audit.sqlite` | Via `submit_signal()` write-ahead pattern for flatten/reduce orders |
| `logs/incidents/` | Filesystem | `write_incident()` for external close |

The `order_audit` table already has all needed columns including `rejection_reason` (used to tag flatten-in-flight detection: `rejection_reason LIKE 'operator_%_command'`).

---

## Thread Boundary Compliance

| Data Flow | Mechanism | Compliance |
|---|---|---|
| Broker position events → PositionMonitor | janus queue → gateway dispatcher → asyncio.Queue fan-out → consumer queue | ✅ Inbound via janus |
| Broker execution reports → PositionMonitor | Same janus → fan-out path | ✅ Inbound via janus |
| PositionMonitor → `gateway.request_positions()` | Direct async method call from asyncio thread | ✅ Outbound direct from asyncio |
| PositionMonitor → `gateway.request_executions()` | Direct async method call from asyncio thread | ✅ Outbound direct from asyncio |
| CLI → FastAPI server | HTTP POST to localhost | ✅ No thread boundary (separate process) |
| FastAPI route → `PositionCommandHandler` | Direct async method call within uvicorn's asyncio loop (same event loop as live.py) | ✅ Single asyncio thread |
| PositionMonitor → VirtualLedger | Direct method call from asyncio thread | ✅ Single thread, no lock needed |
| Symbol adjustment locks | `dict[str, asyncio.Event]` created in `live.py`, injected into both PositionMonitor and ExecutionManager via constructors — both on asyncio thread | ✅ Single thread, no threading.Lock needed |

**No threading.Lock or threading.Event used.** All coordination uses `asyncio.Event` (single-threaded).

---

## Error Handling

| Error Condition | Source | Classification | Recovery Action | Severity |
|---|---|---|---|---|
| `gateway.request_positions()` raises exception | Gateway disconnected or internal error | Transient | Skip cycle, increment counter. 3 consecutive → halt polling loop + incident + notification | WARNING → CRITICAL |
| `position_end` not received within timeout | IBKR slow response | Transient | Discard incomplete data, log WARNING, increment timeout counter. 3 consecutive → CRITICAL + notification | WARNING → CRITICAL |
| `gateway.request_executions()` timeout | IBKR slow response | Transient | Retry once after 5s. Second failure → classify as "unexplained", escalate | WARNING |
| `persist_position()` fails during external close | SQLite error | Fatal (for monitor) | Rollback all in-memory adjustments, halt polling permanently, write incident, CRITICAL notification | CRITICAL |
| `transition_state()` raises `StateTransitionError` | Strategy not in `active` state | Expected | Skip transition for that strategy, log WARNING, continue with ledger adjustment | WARNING |
| `transition_state()` raises `KeyError` | Strategy not registered | Expected | Skip transition, log WARNING, continue | WARNING |
| `write_risk_event()` fails before flatten command | SQLite error | Non-critical | Log WARNING, proceed with flatten (Req 2 AC-7) | WARNING |
| Kill switch activated during poll | External trigger | Abort | Exit polling loop immediately, do not modify state | N/A |
| Shutdown event set during poll | Graceful shutdown | Abort | Exit polling loop, deregister consumer | N/A |
| FastAPI route handler exception | Unexpected error | Recoverable | Return HTTP 500 with sanitized message (no traceback per tech_constraints.md §7) | ERROR |
| CLI httpx.ConnectError | API server unreachable | Fatal (for CLI) | Print error, exit code 1 | N/A |
| Consumer registration failure | Gateway issue | Fatal (for monitor) | Log CRITICAL, write incident, do NOT start polling loop (Req 6 AC-9) | CRITICAL |

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Pro-rata distribution preserves total delta

*For any* symbol with virtual positions across N strategies and any external close delta D, the sum of all per-strategy adjustments must equal D (within Decimal precision), and no strategy's adjusted quantity may have the opposite sign from its pre-adjustment quantity.

**Validates: Requirements 8.2, EC-1**

### Property 2: Net virtual position computation is consistent

*For any* virtual ledger state with K strategies and M symbols, `compute_net_virtual_positions()` must return the same algebraic sum as manually iterating all positions — and the result must be identical whether called from `BootReconciler` or `PositionMonitor`.

**Validates: Requirements 6.4, 11.2**

### Property 3: Timing lag classification is exact

*For any* set of execution reports where every fill's PermId exists in `order_audit` and the net fill quantity exactly equals the observed discrepancy, the classification must be `"timing_lag"` and no escalation action is taken.

**Validates: Requirements 7.3**

### Property 4: Flatten produces zero-position delta

*For any* strategy with a non-zero position (LONG qty > 0 or SHORT qty < 0), a flatten command must construct a signal whose signed_target is exactly `Decimal("0")`, producing a delta of exactly `-current_quantity` — resulting in a closing order for the full position size.

**Validates: Requirements 2.3**

### Property 5: Reduce never exceeds position

*For any* reduce command with requested quantity Q and current absolute position P where 0 < Q ≤ P, the resulting delta must have magnitude exactly Q and direction opposite to the current position, leaving a residual of exactly P - Q.

**Validates: Requirements 3.1, 3.2**

### Property 6: Flat position flatten is no-op

*For any* strategy+symbol pair where the virtual ledger reports quantity = 0 (FLAT), a flatten command must return `CommandResult(status="no_action")` without submitting any order or recording any risk event.

**Validates: Requirements 2.2**

### Property 7: Symbol lock prevents concurrent submissions

*For any* symbol where an external-close adjustment is in progress (lock Event not set), all `submit_signal()` calls for that symbol must block until the lock is released or return `"rejected"` on timeout — no order reaches the gateway during the adjustment window.

**Validates: Requirements 8.11**

### Property 8: Broker-extra positions generate WARNING only

*For any* symbol present in broker positions but absent from all virtual ledger strategies, the monitor must log at WARNING level and take NO further action — no ledger modification, no strategy state change, no incident journal.

**Validates: Requirements 7.5**

### Property 9: Stale timing lag escalation is monotonic

*For any* symbol classified as `"timing_lag"` for 3 or more consecutive poll cycles, every subsequent check must reclassify as `"stale_timing_lag"` and escalate — the counter never resets unless the discrepancy resolves (virtual == physical).

**Validates: Requirements 7.9**

### Property 10: Dry run disables monitor completely

*For any* configuration with `trading_mode == "dry_run"`, regardless of `position_monitor_enabled`, the `PositionMonitor` must not be instantiated, no `reqPositions()` call is issued, no consumer is registered, and an INFO log is emitted.

**Validates: Requirements 9.1**

### Property 11: Persist failure triggers full rollback

*For any* external close adjustment where `persist_position()` fails for any strategy, all in-memory VirtualLedger adjustments for ALL affected strategies must be rolled back to their pre-adjustment state, the polling loop must halt, and an incident journal entry must be written.

**Validates: Requirements 8.4**

### Property 12: External close pauses only active strategies

*For any* set of strategies holding the affected symbol, only strategies in `"active"` state are transitioned to `"paused"`. Strategies in `"paused"`, `"isolated"`, `"disabled"`, or `"flattened"` state have their positions adjusted but no lifecycle transition is attempted.

**Validates: Requirements 8.5, 11.4**

### Property 13: Duplicate flatten rejection

*For any* strategy+symbol pair that already has an order in `SUBMITTED` or `PARTIAL_FILL` status in `order_audit` tagged as an operator flatten, a second flatten command must return `CommandResult(status="rejected", reason="flatten_already_in_flight")` without submitting a duplicate order.

**Validates: Requirements 2.11**

### Property 14: API response codes are deterministic

*For any* valid request to the flatten or reduce endpoint, the HTTP status code is determined by the outcome: 200 for business results (submitted/rejected), 400 for input validation failure, 404 for unknown strategy, 422 for invalid quantity, 500 for unexpected errors — and these categories are mutually exclusive.

**Validates: Requirements 5.3, 5.4, 5.5, 5.7, 5.8, 5.9**

---

## Testing Strategy

### 11.1 Dual Testing Approach

**Property-based tests (Hypothesis)**: Properties 1–14 above, each with minimum 100 iterations. Generators produce random position states, ledger configurations, delta values, and classification scenarios.

**Unit tests**: Specific examples for each acceptance criterion, edge cases (EC-1 through EC-13), and error paths.

### 11.2 Test Tier Classification

| Tier | Scope | Tests |
|---|---|---|
| **Unit** | `_position_utils.py` (3 functions), `PositionCommandHandler` (flatten/reduce logic), `PositionMonitor` (classification, pro-rata, rollback), `submit_operator_command()` (signal construction), API route handlers | Default pytest run |
| **Integration (mocked)** | Full poll cycle: mock gateway → inject position events → verify classification → verify ledger state. Full flatten cycle: command → submit_signal → verify audit + ledger. | Default pytest run |
| **Integration (live)** | Real `reqPositions()` round-trip, real `reqExecutions()` timing, TWS position close detection | `@pytest.mark.requires_tws` |

### 11.3 Test Boundary Design

**External boundary**: `IBKRGateway.request_positions()` and `IBKRGateway.request_executions()`.

**Mock replaces**: Gateway methods are mocked to inject events directly into the consumer queue. The gateway's consumer registration is mocked to return the test-provided queue.

**Response shapes to simulate**:
- Position events: `[{"type": "position", "contract": {...}, "position": float, ...}, ..., {"type": "position_end"}]`
- Execution events: `[{"type": "exec_details", "perm_id": int, "shares": float, ...}, ..., {"type": "exec_details_end"}]`
- Timeout: no `position_end` event within timeout window
- Gateway disconnected: `gateway.is_connected` returns `False`

**Property test configuration**: `@settings(max_examples=100, deadline=None)`. Each property test tagged with: `# Feature: manual-position-close-detection, Property N: <title>`.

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
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code without `sys.platform` guards.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency (no Celery, no RabbitMQ, no distributed queues)
- [x] Single-process architecture (no microservices, no service mesh) — CLI talks to in-process API via localhost HTTP, not a separate service
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules) — FastAPI routes are the API boundary for external callers (CLI), not for inter-module communication
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications (no PagerDuty, no Opsgenie, no multi-channel orchestration)
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY — `PositionMonitor` and `PositionCommandHandler` are concrete classes, no factory
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY
- [x] No generic middleware chains — explicit, named function calls only
- [x] No event bus abstractions — direct asyncio.Queue fan-out only (reuses existing gateway consumer mechanism)
- [x] No ORM layers — raw SQLite with explicit SQL statements (reuses existing `StatePersistence` and `ExecutionManager._get_audit_conn()`)
- [x] No multi-broker abstractions — ibapi is the sole broker interface

---

## Guardrails Checklists

### 13.1 Timeline & Data Integrity Verification

| Check | Status | Notes |
|---|---|---|
| ☐ Closed Bars Only | N/A | Feature 9.2 does not consume bar data. Position polling is independent of bar delivery. |
| ☐ 1-Minute Atomic Baseline | N/A | No bar aggregation involved. |
| ☐ UTC Normalization | ✅ PASS | All timestamps use `datetime.now(UTC)`. `_last_check_time` is UTC. Execution filter time formatted via `.strftime("%Y%m%d-%H:%M:%S")` for IBKR. |
| ☐ Contiguous Index | N/A | No DataFrame construction. |
| ☐ Parquet Filename Metadata | N/A | No Parquet writes. |
| ☐ Cross-Timeframe Verification | N/A | No aggregation. |
| ☐ Staleness Guard | N/A | Feature uses position polling, not tick feeds. The monitor itself has a timeout/retry mechanism (Req 6 AC-2) but this is not the data staleness guard. |

### 13.2 Risk & Execution Safety Verification

| Check | Status | Notes |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | ✅ PASS | Position and execution events arrive via janus → consumer queue. `request_positions()` and `request_executions()` are direct outbound calls from asyncio thread. |
| ☐ 3-Policy Order Lifecycle | ✅ PASS | Flatten/reduce orders submitted via `submit_signal()` which reads `config.execution.lifecycle_policy` for TIF. |
| ☐ GTC Bracket Children | N/A | Operator commands use `BracketPolicy.EXEMPT` — no bracket children attached. |
| ☐ 10-Gate Risk Matrix | ✅ PASS | Flatten/reduce orders pass through all 10 gates via `submit_signal()`. Gate 3 permits exit orders, Gate 4 permits "1 day" timeframe (always-fresh), Gate 9 permits EXEMPT. |
| ☐ Signal Freshness Windows | ✅ PASS | Operator commands use `timeframe="1 day"` which maps to `None` in `_FRESHNESS_WINDOWS` (always fresh). |
| ☐ No-Fly Zone (Close) | ✅ PASS | Operator commands set `is_exit_order=True` — exit orders always permitted through no-fly zones per existing policy. |
| ☐ Daily Strategy Wake | N/A | PositionMonitor uses periodic polling, not daily-wake scheduling. |
| ☐ Write-Ahead Order Audit | ✅ PASS | Flatten/reduce orders go through `submit_signal()` which writes `PENDING_SUBMIT` to `order_audit` before `placeOrder()` (Step 12 in submit_signal). |
| ☐ PermId Tracking | ✅ PASS | Discrepancy classification matches fills by `PermId` against `order_audit`. Internal tracking uses PermId, not session-scoped OrderId. |
| ☐ Decimal Money Path | ✅ PASS | Virtual ledger quantities and delta computations use `decimal.Decimal` throughout. `to_execution_decimal()` used for all float→Decimal conversions. |

---

## Forward-Compatibility Check (§9a)

### Features that depend on Feature 9.2 (from Build Order §9):

| Feature | Dependency | How this design accommodates it |
|---|---|---|
| **6.2 FastAPI + HTMX Dashboard** | Lists 9.2 as a dependency via `9.*` | The minimal FastAPI app in `src/dashboard/position_routes.py` is created via a factory function `create_position_app()`. Feature 6.2 can import this factory, call it, and mount the returned app as a sub-application on the full dashboard app — or inline the routes directly. The `src/dashboard/` package is created by this feature, establishing the package structure Feature 6.2 will extend. The `api_port` config key lives in `MonitoringConfig` and can be moved to a dedicated `DashboardConfig` by Feature 6.2 without breaking Feature 9.2 (the monitor doesn't read the port). |
| **6.2a Signal Visualisation** | Indirectly via 9.2 | The `order_audit` rows produced by flatten/reduce commands are standard `submit_signal()` audit entries — Feature 6.2a can display them alongside signal-generated orders without special handling. |

No other Build Order entry lists Feature 9.2 as a direct dependency. The design does not foreclose any future feature.

---

### Decision Log

| ID | Decision | Rationale |
|---|---|---|
| D-1 | Use `timeframe="1 day"` for operator commands (not a custom timeframe) | Avoids modifying `VALID_TIMEFRAMES` in `src/strategy/base.py` (which shouldn't know about operator commands). "1 day" has `None` freshness (always fresh) and is not in `_NO_FLY_TIMEFRAMES` — both desired behaviors. |
| D-2 | Add `is_exit_order` parameter to `submit_signal()` | Minimal change — passes the flag through to `risk_gate.evaluate()` instead of hardcoding `False`. Enables Gate 3 (no-fly) and Gate 8 (price cap) to correctly handle exit orders from any caller. |
| D-3 | Use `avg_entry_price` as `last_price` for operator commands | Gate 8 (price cap) is skipped for exit orders (`is_exit_order=True`). The `last_price` is only used for Gate 5 (notional cap) and Gate 6 (concentration) calculations — `avg_entry_price` is a reasonable approximation for exit sizing. No snapshot price fetch needed. |
| D-4 | Symbol adjustment locks via shared `dict[str, asyncio.Event]` | Single asyncio thread — no threading.Lock needed. The dict is created in `live.py` and injected into both PositionMonitor and ExecutionManager constructors. Neither class accesses the other's private attributes (contracts.md §1 compliance). Both store it as `self._symbol_adjustment_locks` internally. |
| D-5 | Flatten in-flight detection via `order_audit` query | Queries `SELECT COUNT(*) FROM order_audit WHERE strategy_name=? AND symbol=? AND status IN ('SUBMITTED','PARTIAL_FILL') AND rejection_reason LIKE 'operator_%'`. Reuses existing audit infrastructure, no new table or column needed. |
| D-6 | Minimal FastAPI server in `live.py` TaskGroup | The server runs on the same event loop as the rest of the live system. `PositionCommandHandler.flatten()` and `.reduce()` are async methods that directly call `execution_manager.submit_operator_command()` — no cross-process communication, no RPC. |
| D-7 | CLI uses httpx POST to local API | The CLI process (separate invocation of `live.py flatten ...`) talks to the running live.py process via localhost HTTP. This is the only cross-process boundary and it uses the standard FastAPI/httpx stack already in the dependency list. |
| D-8 | Placeholder SL/TP in operator command signals | `SignalMetadata` requires `stop_loss_price > 0` and `take_profit_price > 0`. For EXEMPT bracket policy, these values are never used — `_construct_single_order()` ignores them. Placeholders (`avg_entry * 0.5` / `avg_entry * 1.5`) satisfy Pydantic validation without semantic meaning. |

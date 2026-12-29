# Design Document

## Feature 5.4: Kill Switch & Circuit Breakers

---

## Overview

This design implements the system's emergency safety mechanisms for live trading: the global kill switch (KS-01–KS-05), the daily circuit breaker, and gap scenario handling. These are the last line of defense against catastrophic capital loss.

The feature adds four new classes to `src/execution/risk.py` (per T-3 decision):

1. **`KillSwitchMonitor`** — Orchestrates trigger monitoring, drawdown evaluation, and the atomic liquidation protocol.
2. **`DailyCircuitBreaker`** — Tracks intraday PnL against session-start equity and triggers trading halt on breach.
3. **`LockfileTrigger`** — Polls for `.kiro/KILLSWITCH_{MODE}` lockfile at 500ms intervals.
4. **`CircuitBreakerState`** — Frozen dataclass capturing per-session daily breaker state.

Plus two `typing.Protocol` definitions: `DrawdownMonitor` (equity provider) and `KillSwitchTrigger` (pluggable activation sources).

The design modifies three existing modules:
- `src/execution/execution.py` — Add `sec_type` field to `VirtualPosition`, enhance `liquidate_all()` with per-asset collar logic.
- `src/execution/state.py` — Extend `_VALID_EVENT_TYPES`, add HWM column to `session_state`.
- `src/core/config.py` — Convert `gap_scenario_action` from `str` to `Literal`.

And extends `live.py` to wire `KillSwitchMonitor` into the boot sequence.

---

## Architecture

### Class Hierarchy

```
typing.Protocol
├── DrawdownMonitor           (async def get_equity() -> Decimal)
└── KillSwitchTrigger         (async def wait_for_trigger() -> None)

object
├── KillSwitchMonitor         (orchestrator — owns triggers, drawdown, liquidation)
├── DailyCircuitBreaker       (session-scoped halt state machine)
├── LockfileTrigger           (KillSwitchTrigger implementation — lockfile poller)
└── CircuitBreakerState       (frozen dataclass — per-session state snapshot)

VirtualPosition               (existing frozen dataclass — add sec_type field)
```

Max inheritance depth: 0 for all new classes (no inheritance). Protocol compliance via structural subtyping. Compliant with `contracts.md` §1 (max depth 2, composition over inheritance).

### Module Layout

| File | Change Type | Description |
|------|------------|-------------|
| `src/execution/risk.py` | MODIFY | Add `KillSwitchMonitor`, `DailyCircuitBreaker`, `LockfileTrigger`, `CircuitBreakerState`, `DrawdownMonitor` protocol, `KillSwitchTrigger` protocol, `TickBasedEquityProvider` |
| `src/execution/execution.py` | MODIFY | Add `sec_type` field to `VirtualPosition`, enhance `liquidate_all()` with per-asset collar |
| `src/execution/state.py` | MODIFY | Extend `_VALID_EVENT_TYPES`, add HWM column migration, add HWM persist/load methods |
| `src/core/config.py` | MODIFY | Convert `gap_scenario_action` to `Literal["flatten_and_halt", "alert_only"]` |
| `live.py` | MODIFY | Wire `KillSwitchMonitor` creation + task start after boot reconciliation |

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/execution/execution.py` :: `VirtualLedger.get_all_positions()` | All open positions per strategy per symbol | Direct method call | `dict[str, dict[str, VirtualPosition]]` — shallow copy. `VirtualPosition` has `quantity: Decimal`, `avg_entry_price: Decimal`, `side: str`, `symbol: str`. Adding `sec_type: str = "STK"`. | ✅ Verified at line 467 — returns `{strat: {sym: VirtualPosition}}` |
| `src/execution/execution.py` :: `ExecutionManager.liquidate_all()` | Emergency liquidation execution | Direct async method call | Returns `None`. Sets `_liquidation_in_progress`, calls `gateway.request_emergency_global_cancel()` then per-position `gateway.place_emergency_order()`. Currently hardcodes `MKT PRT` and `ibapi_contract = None` (I-4, I-5 — modified by this feature). | ✅ Verified at line 1800 |
| `src/gateway/gateway.py` :: `IBKRGateway.request_emergency_global_cancel()` | Cancel all working orders | Direct async method call | Returns `None`. Bypasses kill switch guard. Raises `IBKRConnectionError` if not CONNECTED. Acquires rate limiter token. | ✅ Verified at line 1508 |
| `src/gateway/gateway.py` :: `IBKRGateway.place_emergency_order(order_id, contract, order)` | Submit emergency liquidation order | Direct async method call | `order_id: int, contract: Any, order: Any`. Returns `None`. Bypasses kill switch guard. Raises `IBKRConnectionError` if not CONNECTED. Acquires rate limiter token. | ✅ Verified at line 1476 |
| `src/gateway/gateway.py` :: `IBKRGateway._connection_state` | Gateway connection status | Direct attribute read | `ConnectionState` enum: `DISCONNECTED`, `CONNECTING`, `CONNECTED`, `RECONNECTING`. | ✅ Verified — ConnectionState enum in gateway.py |
| `src/execution/state.py` :: `StatePersistence.write_risk_event(...)` | Audit risk events to `risk_events` table | Direct method call | Kwargs: `strategy_name: str`, `symbol: str`, `event_type: str`, `reason: str`, `error_code: int | None`, `gate_number: int | None`, `severity: str | None`. Validates `event_type` against `_VALID_EVENT_TYPES` frozenset — raises `ValueError` on unknown. Currently 3 types; this feature adds 2 more. | ✅ Verified at line 1691 |
| `src/execution/state.py` :: `StatePersistence.get_session_state()` | Read session_state singleton row | Direct method call | Returns `dict[str, object] | None`. Keys: `session_dirty`, `process_start_time`, `last_heartbeat_time`, `trading_mode`, `active_strategy_count`. This feature adds `high_water_mark_equity` column. | ✅ Verified — returns dict from session_state table |
| `src/core/config.py` :: `SystemConfig` | Validated system configuration | Constructor injection via `LiveContext.config` | Frozen Pydantic model. Risk keys used: `risk.kill_switch_max_drawdown_pct` (float, gt=0, le=100, default 5.0), `risk.daily_loss_limit_usd` (float, gt=0, default 10000), `risk.gap_scenario_action` (str → converting to Literal), `risk.drawdown_reference`, `risk.daily_drawdown_reference`. | ✅ Verified at line 109+ |
| `src/core/precision.py` :: `to_execution_decimal(value, *, quantize, epsilon)` | Float→Decimal conversion | Direct function call | Accepts `float | np.floating`, returns `Decimal`. Raises `PrecisionError` on NaN/Inf. | ✅ Verified — full implementation read |
| `src/core/context.py` :: `LiveContext` | Shared Phase 4 infrastructure | Constructor injection | Frozen dataclass: `config`, `janus_queue`, `request_id_dispenser`, `audit_db_path`, `state_db_path`, `notifier` (object | None), `order_id_dispenser`, `rate_limiter`. | ✅ Verified |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/execution/risk.py` :: `RiskGate.evaluate()` — Gate 1 | Kill switch active flag | Shared `asyncio.Event` reference | `kill_switch_event.is_set()` → `True` = REJECT ALL. Gate 1 already implemented and functional. The SAME `asyncio.Event` instance is shared. | ✅ Already consumes — verified at RiskGate line 244 |
| `src/execution/execution.py` :: `ExecutionManager.submit_signal()` | Kill switch active flag | Shared `asyncio.Event` reference | Checks `self._kill_switch_event.is_set()` before gateway submission. The SAME `asyncio.Event` instance. | ✅ Already consumes — verified in submit_signal flow |
| `src/execution/capital.py` :: `CapitalAllocator.__init__()` | Kill switch active flag | Shared `asyncio.Event` via constructor | `CapitalAllocator(config, ledger, kill_switch_event)` — constructor injection. Event checked in `check()` method. | ✅ Already consumes — verified constructor at line 90 |
| `src/execution/dispatcher.py` :: `StrategyDispatcher._dispatch_bar()` | Kill switch active flag | Shared `asyncio.Event` via constructor | Checked at Step 2 (early return) and Step 13 (race condition guard) of `_dispatch_bar()`. | ✅ Already consumes — verified at line 756 and 864 |
| `live.py` :: `_check_kill_switch()` | Lockfile existence on startup | Filesystem check via `pathlib.Path.exists()` | Already implemented. Checks `.kiro/KILLSWITCH_{MODE}` before LiveContext creation. `sys.exit(1)` if present. | ✅ Already implemented — verified in live.py |
| `src/execution/state.py` :: `risk_events` table | Kill switch / circuit breaker audit events | `write_risk_event()` method call | New event types: `"kill_switch_activation"`, `"daily_circuit_breaker_activation"`. Severity: CRITICAL / WARNING respectively. | ✅ Existing infrastructure — extended by this feature |
| Feature 5.5 (Graceful Shutdown) | Kill switch state (is_active), lockfile path | Public methods on KillSwitchMonitor | `PLANNED — not yet implemented`. Feature 5.5 depends on 5.4. Design exposes `is_active` property and lockfile path for 5.5 consumption. |
| Feature 6.2 (Dashboard) | Dashboard button trigger (KS-02) | In-process `asyncio.Event` wrapped in a `KillSwitchTrigger` | `PLANNED — not yet implemented`. Dashboard sets the event; trigger's `wait_for_trigger()` unblocks. Protocol ensures clean plug-in. |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `live_state.sqlite` | `session_state.high_water_mark_equity` | UPDATE (TEXT column, Decimal string) | On every HWM increase during drawdown evaluation |
| `live_state.sqlite` | `risk_events` | INSERT | On kill switch activation (CRITICAL) or daily circuit breaker trigger (WARNING) |
| `logs/incidents/` | `{timestamp}_kill_switch_activation.json` | CREATE FILE | On kill switch activation |
| `logs/incidents/` | `{timestamp}_daily_circuit_breaker_activation.json` | CREATE FILE | On daily circuit breaker trigger |
| `.kiro/KILLSWITCH_{MODE}` | Lockfile | CREATE FILE | On kill switch activation (Step 6 of liquidation protocol) |

---

## Components and Interfaces

### 1. `DrawdownMonitor` Protocol

```python
class DrawdownMonitor(Protocol):
    """Injectable protocol for mark-to-market equity providers.

    Implementations supply the latest account equity for drawdown
    computation. Feature 5.4 provides ``TickBasedEquityProvider``
    as the default Mode A implementation.
    """

    async def get_equity(self) -> Decimal:
        """Return the latest mark-to-market account equity.

        Returns
        -------
        decimal.Decimal
            Current account equity. Must be finite and non-negative.

        Raises
        ------
        Exception
            Implementations may raise on data-feed errors.
            KillSwitchMonitor handles exceptions gracefully.
        """
        ...  # pragma: no cover
```

### 2. `KillSwitchTrigger` Protocol

```python
class KillSwitchTrigger(Protocol):
    """Injectable protocol for external kill switch activation sources.

    Each trigger blocks (awaits) until its specific mechanism fires,
    then returns. The KillSwitchMonitor runs all triggers concurrently
    and activates on the FIRST one to return.
    """

    async def wait_for_trigger(self) -> None:
        """Block until this trigger's activation mechanism fires."""
        ...  # pragma: no cover
```

### 3. `LockfileTrigger`

```python
class LockfileTrigger:
    """Polls for ``.kiro/KILLSWITCH_{MODE}`` at 500ms intervals.

    v1 implementation of KillSwitchTrigger. Detection latency is at
    most 1 second (two poll cycles).
    """

    def __init__(self, lockfile_path: Path) -> None:
        """Initialize with the lockfile path to poll.

        Parameters
        ----------
        lockfile_path : Path
            Full path to ``.kiro/KILLSWITCH_{MODE}``.
        """

    async def wait_for_trigger(self) -> None:
        """Poll lockfile existence every 500ms. Return when found."""
```

### 4. `CircuitBreakerState` (frozen dataclass)

```python
@dataclass(frozen=True)
class CircuitBreakerState:
    """Per-session state snapshot for the daily circuit breaker.

    Created at each session reset (RTH open or process start).
    Discarded when a new session begins.
    """

    session_start_equity: Decimal
    daily_loss_limit: Decimal
    triggered: bool = False
    triggered_at: datetime | None = None
```

### 5. `DailyCircuitBreaker`

```python
class DailyCircuitBreaker:
    """Session-scoped daily trading halt state machine.

    Independent from KillSwitchMonitor — no shared mutable state.
    Uses decimal.Decimal exclusively for all PnL arithmetic.
    """

    def __init__(
        self,
        config: SystemConfig,
        gateway: object,
        state_persistence: StatePersistence,
        notifier: object | None = None,
    ) -> None: ...

    @property
    def is_halted(self) -> bool:
        """Return True if daily halt is currently active."""

    @property
    def state(self) -> CircuitBreakerState | None:
        """Return the current session's CircuitBreakerState, or None if not initialized."""

    def evaluate(self, current_equity: Decimal) -> bool:
        """Evaluate daily loss against session-start equity.

        Called by KillSwitchMonitor on every drawdown evaluation cycle.
        If the loss threshold is breached and not already halted,
        triggers the daily halt sequence (cancel non-bracket orders,
        set flag, log, alert).

        Parameters
        ----------
        current_equity : Decimal
            Latest mark-to-market account equity.

        Returns
        -------
        bool
            True if the daily halt was NEWLY triggered on this call.
            False if already halted or threshold not breached.
        """

    def try_session_reset(self, current_equity: Decimal, now_utc: datetime) -> None:
        """Reset state at RTH open boundary (09:30 US/Eastern).

        Called by KillSwitchMonitor before each evaluation cycle.
        Only resets if:
        - ``now_utc`` is at or after 09:30 US/Eastern on a trading day
        - No reset has occurred for the current trading day yet.
        """

    async def _cancel_non_bracket_orders(self) -> None:
        """Cancel working orders whose parent_id IS NULL.

        Bracket children (parent_id IS NOT NULL) are preserved.
        Skipped if gateway is not CONNECTED.
        """
```

### 6. `TickBasedEquityProvider`

```python
class TickBasedEquityProvider:
    """Default DrawdownMonitor for tick-based mode (Mode A).

    Computes equity by summing position value + cumulative realized PnL
    + initial equity. All arithmetic uses decimal.Decimal.
    """

    def __init__(
        self,
        ledger: VirtualLedger,
        initial_equity: Decimal,
    ) -> None: ...

    async def get_equity(self) -> Decimal:
        """Compute mark-to-market equity from virtual ledger positions.

        equity = initial_equity + sum(pos.quantity * pos.avg_entry_price
                 + pos.unrealized_pnl) for all open positions
                 + sum(pos.realized_pnl) for all positions (open + flat)

        Note: Uses avg_entry_price * quantity + unrealized_pnl as a
        proxy for current position value. In production with real MtM
        from tick data, unrealized_pnl is updated by the fill processor.
        """
```

### 7. `KillSwitchMonitor`

```python
class KillSwitchMonitor:
    """Orchestrates kill switch triggers, drawdown monitoring, and liquidation.

    Runs as a background asyncio.Task. Monitors:
    - External triggers (lockfile poller, future dashboard button)
    - Global drawdown vs HWM (periodic timer + fill-triggered)
    - Daily circuit breaker (delegated to DailyCircuitBreaker)
    - Gap scenario (first RTH check)
    """

    def __init__(
        self,
        *,
        config: SystemConfig,
        kill_switch_event: asyncio.Event,
        equity_provider: DrawdownMonitor,
        triggers: list[KillSwitchTrigger],
        execution_manager: object,  # ExecutionManager — provides liquidate_all()
        gateway: object,            # IBKRGateway — provides connection state
        state_persistence: StatePersistence,
        daily_circuit_breaker: DailyCircuitBreaker,
        notifier: object | None = None,
        initial_hwm: Decimal | None = None,
        evaluation_interval_seconds: float = 10.0,
    ) -> None:
        """Initialize the kill switch monitor.

        Parameters
        ----------
        triggers : list[KillSwitchTrigger]
            At least 1 trigger required. ValueError raised if empty.
        initial_hwm : Decimal | None
            Persisted HWM from previous session. If None, first
            equity reading becomes the initial HWM.
        evaluation_interval_seconds : float
            Periodic drawdown check interval. Minimum 1.0.
        """

    @property
    def is_active(self) -> bool:
        """Return True if the kill switch has been activated."""

    @property
    def high_water_mark(self) -> Decimal | None:
        """Return the current high-water mark equity, or None if not initialized."""

    async def run(self) -> None:
        """Main loop: run triggers + periodic drawdown evaluation concurrently.

        Runs until kill switch activates or task is cancelled.
        Never returns normally — either activates kill switch or is cancelled.

        Sequence:
        1. Start all trigger tasks concurrently.
        2. Start periodic drawdown evaluation loop.
        3. Wait for ANY trigger to fire OR drawdown to breach threshold.
        4. On activation: execute liquidation protocol.
        """

    async def _evaluate_drawdown(self, current_equity: Decimal) -> None:
        """Single drawdown evaluation cycle.

        Steps:
        1. Update HWM if equity exceeds current HWM.
        2. Compute drawdown_pct = ((hwm - equity) / hwm) * 100.
        3. Check gap scenario (first RTH check).
        4. If drawdown_pct >= threshold → activate kill switch.
        5. Delegate to DailyCircuitBreaker.evaluate().
        """

    async def _activate(self, trigger_source: str) -> None:
        """Execute the atomic liquidation protocol.

        6-step sequence with per-step timeouts:
        1. Set kill_switch_event (no timeout — synchronous).
        2. Global cancel (≤1s).
        3. Emergency orders via ExecutionManager.liquidate_all() (≤2s).
        4. Persist state + incident journal (≤500ms).
        5. Telegram alert (≤500ms).
        6. Create lockfile + sys.exit(1) (≤500ms).

        Total budget: 5 seconds via asyncio.wait_for().
        Each step has an individual timeout. Failure of any step
        does NOT prevent subsequent steps from executing.
        """

    def _create_lockfile(self) -> None:
        """Create .kiro/KILLSWITCH_{MODE} atomically.

        Uses write-to-temp + os.replace() for atomic creation.
        Failure logged at CRITICAL but does not abort liquidation.
        """

    def _write_kill_switch_incident(
        self,
        *,
        trigger_source: str,
        hwm_equity: Decimal,
        current_equity: Decimal,
        drawdown_pct: Decimal,
        positions: list[dict[str, object]],
    ) -> None:
        """Write standalone JSON incident file to logs/incidents/.

        Per T-2 decision: KillSwitchMonitor owns its own incident
        writing. Does NOT delegate to StatePersistence._write_incident().
        """

    def _persist_hwm(self, hwm: Decimal) -> None:
        """Persist HWM to session_state table via StatePersistence."""
```

### 8. `VirtualPosition` Enhancement

```python
# Add to existing frozen dataclass in src/execution/execution.py:
@dataclass(frozen=True)
class VirtualPosition:
    # ... existing fields ...
    close_reason: str | None = None
    sec_type: str = "STK"  # NEW — populated from ibapi Contract.secType on fill
```

### 9. `liquidate_all()` Enhancement

The existing `ExecutionManager.liquidate_all()` is modified to:

1. Read `pos.sec_type` for each position to determine order type and collar width.
2. Build a real ibapi `Contract` object (not `None`) using symbol + secType.
3. Apply per-asset emergency order construction per Requirement 13.

```python
# Per-asset collar logic inside liquidate_all():
def _build_emergency_order(
    self,
    pos: VirtualPosition,
    action: str,
    qty: Decimal,
) -> tuple[Any, Any]:
    """Build (ibapi_contract, ibapi_order) for emergency liquidation.

    Order type and collar width derived from pos.sec_type:
    - STK: MKT PRT (fallback LMT at 1% adverse)
    - FUT: LMT at 1% adverse
    - OPT: LMT at 2% adverse
    - CASH: MKT PRT
    - Unknown: LMT at 1% adverse + WARNING log

    Returns (contract, order) ready for place_emergency_order().
    """
```

---

## Data Models

### CircuitBreakerState

```python
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

@dataclass(frozen=True)
class CircuitBreakerState:
    session_start_equity: Decimal
    daily_loss_limit: Decimal
    triggered: bool = False
    triggered_at: datetime | None = None
```

No Pydantic model needed — this is internal state, not a trust boundary. The `frozen=True` constraint ensures immutability (new instance on state change).

### Incident Journal Schemas

Kill switch incident (JSON file in `logs/incidents/`):

```json
{
    "timestamp": "2025-01-15T14:30:22.123456+00:00",
    "event_type": "kill_switch_activation",
    "trigger_source": "LockfileTrigger",
    "hwm_equity": "105000.00",
    "current_equity": "99500.00",
    "drawdown_pct": "5.24",
    "positions": [
        {"strategy_name": "ma_cross", "symbol": "AAPL", "quantity": "100", "side": "LONG"}
    ],
    "config": {
        "kill_switch_max_drawdown_pct": 5.0,
        "trading_mode": "paper"
    }
}
```

Daily circuit breaker incident:

```json
{
    "timestamp": "2025-01-15T14:30:22.123456+00:00",
    "event_type": "daily_circuit_breaker_activation",
    "session_start_equity": "100000.00",
    "current_equity": "89500.00",
    "loss_amount": "10500.00",
    "daily_loss_limit_usd": 10000
}
```

---

## Database/Ledger Schemas

### session_state Table — HWM Column Migration

```sql
-- Idempotent migration (follows existing _migrate_session_state() pattern)
ALTER TABLE session_state ADD COLUMN high_water_mark_equity TEXT;
-- Stores decimal.Decimal as string representation. NULL until first HWM set.
```

### _VALID_EVENT_TYPES Extension

```python
# In StatePersistence class:
_VALID_EVENT_TYPES: frozenset[str] = frozenset({
    "risk_gate_rejection",
    "ibkr_rejection",
    "drift_escalation",
    "kill_switch_activation",           # NEW
    "daily_circuit_breaker_activation", # NEW
})
```

---

## Configuration Schema

### gap_scenario_action — Literal Conversion

```python
# In RiskConfig (src/core/config.py):
# BEFORE:
gap_scenario_action: str = "flatten_and_halt"

# AFTER:
gap_scenario_action: Literal["flatten_and_halt", "alert_only"] = "flatten_and_halt"
```

No new config keys are introduced. All configuration parameters used by this feature already exist in `RiskConfig`.

---

## Thread Boundary Compliance

### Kill Switch Event — asyncio.Event (Single-Threaded)

The `kill_switch_event` is an `asyncio.Event` created in the asyncio thread (`live.py::_run_gateway()`). It is:

- **Set** by `KillSwitchMonitor._activate()` — runs in the asyncio thread.
- **Read** by `RiskGate.evaluate()`, `ExecutionManager.submit_signal()`, `CapitalAllocator.check()`, `StrategyDispatcher._dispatch_bar()` — all in the asyncio thread.

No cross-thread access. The `asyncio.Event` is safe for single-threaded asyncio usage.

### call_soon_threadsafe Scoped Exception (C-09)

The existing `IBKRGateway._enqueue_kill_signal()` method uses `loop.call_soon_threadsafe()` to set the kill switch event from the ibapi callback thread. This is the **sole permitted** use of `call_soon_threadsafe()` per `tech_constraints.md` §2 scoped exception. Feature 5.4 does NOT use this path — all kill switch activation flows originate from the asyncio thread (drawdown timer, lockfile poller). The `_enqueue_kill_signal()` path exists for future heartbeat-timeout detection (Feature 4.1 already implemented it).

### Janus Inbound / Direct Outbound

- **Inbound**: Kill switch does NOT consume market data events directly. It reads position state from `VirtualLedger` (in-memory, asyncio thread) and mark-to-market equity from `DrawdownMonitor.get_equity()` (asyncio coroutine).
- **Outbound**: Emergency orders submitted via `gateway.place_emergency_order()` — direct EClient method call from asyncio thread, thread-safe via ibapi's internal Connection.lock. Acquires rate limiter token.

---

## Error Handling

| Error Source | Error Type | Classification | Recovery Action |
|---|---|---|---|
| `get_equity()` raises exception | Data feed error | Transient | Log WARNING `[ORDER.MGMT]`, skip evaluation cycle, retain previous valid equity. Increment consecutive failure counter. After 10 consecutive (T-5): escalate to ERROR. |
| `get_equity()` returns NaN/Inf/negative | Invalid equity | Transient | Log WARNING `[ORDER.MGMT]`, skip evaluation cycle, retain previous valid equity. Same counter. |
| HWM is zero or negative | Invalid reference | Guard | Log WARNING `[ORDER.MGMT]` "invalid HWM", skip percentage computation for this cycle. Do NOT trigger kill switch. |
| `gateway.request_emergency_global_cancel()` timeout | Network/TWS | Timeout (≤1s) | Log CRITICAL, proceed to Step 3 (emergency orders). Do NOT abort protocol. |
| `gateway.place_emergency_order()` raises `IBKRConnectionError` | Gateway disconnected | Fatal per-order | Log CRITICAL per remaining unsubmitted order, proceed to Step 4. Already-submitted orders remain on exchange. |
| Gateway not CONNECTED when kill switch fires | No broker connection | Degraded | Skip Steps 2 and 3. Log CRITICAL "Gateway not connected — operator must manage via TWS." Execute Steps 1, 4, 5, 6. Lockfile prevents restart. |
| Incident journal write fails | `sqlite3.Error`, `OSError`, `TypeError`, `ValueError` | Best-effort secondary | Log CRITICAL `[SYSTEM.CORE]` with exception details. Do NOT abort liquidation. |
| `write_risk_event()` fails | `sqlite3.Error` | Best-effort secondary | Caught by `StatePersistence.write_risk_event()` itself (logs WARNING internally). Do NOT abort liquidation. |
| Lockfile creation fails | `OSError` (permissions, disk full) | Best-effort secondary | Log CRITICAL `[SYSTEM.CORE]`. In-memory event already set, `sys.exit(1)` proceeds regardless. |
| Telegram alert fails | Network error, timeout | Best-effort secondary | 500ms timeout via `asyncio.wait_for()`. Log WARNING `[ORDER.MGMT]`. Continue to next step. |
| `KillSwitchTrigger.wait_for_trigger()` raises | Trigger-specific error | Trigger failure | Log ERROR `[SYSTEM.CORE]`, cancel that trigger's task. Other triggers continue. Single trigger failure does NOT activate kill switch. |
| Multiple triggers fire simultaneously | Race condition | Idempotent | `asyncio.Event.set()` is idempotent. First trigger starts liquidation; subsequent triggers observe event is set and return. |
| Daily breaker + kill switch fire simultaneously | Concurrent breach | Kill switch supersedes | Kill switch liquidation runs full protocol (global cancel + emergency orders). Daily breaker's partial-cancel is skipped. |

---

## Testing Strategy

### Test Tier Classification (§5a)

| Tier | Test Scope | Runs In | Marker |
|---|---|---|---|
| **Unit** | Kill switch state machine, drawdown computation (Decimal arithmetic), HWM monotonicity, lockfile creation/detection, CircuitBreakerState transitions, per-asset collar computation, gap scenario logic, session reset timing | Default `pytest` run | None |
| **Integration (mocked boundary)** | Full liquidation protocol with mocked gateway (mock `place_emergency_order`, `request_emergency_global_cancel`), fill callback → equity update → drawdown breach chain, trigger → monitor → liquidation end-to-end flow | Default `pytest` run | None |
| **Integration (live connection)** | Real `reqGlobalCancel()` + emergency order submission against paper TWS | `--run-tws` flag | `@pytest.mark.requires_tws` |

### Test Boundary Design

**What the mock replaces**: `IBKRGateway` — mock its `request_emergency_global_cancel()`, `place_emergency_order()`, and `_connection_state` attribute. `VirtualLedger` — inject synthetic positions via `get_all_positions()`. `DrawdownMonitor` — mock `get_equity()` to return controlled Decimal values. `StatePersistence` — mock `write_risk_event()`, `get_session_state()`, and session_state update methods. `notifier` — mock or `None`.

**Response shapes the mock must simulate**:
- `gateway.request_emergency_global_cancel()` — success (return `None`), timeout (`asyncio.TimeoutError`), connection error (`IBKRConnectionError`).
- `gateway.place_emergency_order()` — success, `IBKRConnectionError`.
- `gateway._connection_state` — `ConnectionState.CONNECTED`, `ConnectionState.DISCONNECTED`.
- `get_equity()` — valid Decimal, Decimal("NaN"), Decimal("-1"), exception.

### Property-Based Testing

This feature is well-suited for PBT:
- Drawdown computations are pure Decimal arithmetic with universal properties (HWM monotonicity, Decimal-only chain).
- Kill switch flag is a monotonic boolean with clear invariants.
- Per-asset collar computation is a pure function mapping (sec_type, action, last_price) → (order_type, limit_price).

Hypothesis will be used for property-based tests, minimum 100 examples each.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Monotonic kill switch flag

*For any* sequence of `kill_switch_event.set()` and `kill_switch_event.is_set()` calls within a single `KillSwitchMonitor` lifetime, once `is_set()` returns `True`, every subsequent call to `is_set()` SHALL return `True`. The event is never cleared.

**Validates: Requirements 1.1, 1.2**

### Property 2: HWM monotonicity

*For any* sequence of equity updates processed by `KillSwitchMonitor._evaluate_drawdown()`, the high-water mark value SHALL only increase or remain unchanged. It SHALL never decrease within a session.

**Validates: Requirements 2.1, 2.4**

### Property 3: Decimal-only arithmetic chain

*For any* drawdown computation (HWM comparison, drawdown percentage, daily loss delta, threshold comparison), every intermediate and final value SHALL be of type `decimal.Decimal`. No `float` or `numpy.float64` SHALL appear at any point in the computation chain.

**Validates: Requirements 2.5**

### Property 4: Independent state machines

*For any* combination of `(daily_breaker_triggered, kill_switch_triggered)`, the two state machines SHALL produce the correct composite outcome: daily-only halts new signals for the day, kill-switch-only triggers full liquidation, both-triggered triggers full liquidation (kill switch supersedes and the daily breaker's state becomes irrelevant).

**Validates: Requirements 2.4, 5.6**

### Property 5: Session reset clears daily state

*For any* session boundary transition (close → open), the daily circuit breaker state SHALL reset: `triggered` becomes `False`, `session_start_equity` is recaptured from the current mark-to-market equity. The previous session's state has no effect on the new session.

**Validates: Requirements 5.1, 5.4**

### Property 6: Bracket preservation on daily halt

*For any* daily halt activation, the set of cancelled orders SHALL NOT include any order whose `parent_id` in `order_audit` is non-null. Bracket children (stops, take-profits) remain on the exchange.

**Validates: Requirements 5.3**

### Property 7: Any-trigger activation

*For any* registered trigger, firing ANY single trigger SHALL activate the kill switch. The monitor does not wait for multiple triggers or require consensus.

**Validates: Requirements 6.1, 6.2**

### Property 8: Exactly one emergency order per open position

*For any* kill switch activation where the gateway is CONNECTED, the number of emergency liquidation orders submitted SHALL equal the number of entries in `VirtualLedger.get_all_positions()` with non-zero quantity. No position produces zero orders and no position produces more than one order.

**Validates: Requirements 4.5**

### Property 9: No post-activation orders

*For any* order submission attempt after `kill_switch_event.is_set()` returns `True`, the submission SHALL be rejected or aborted. No order reaches the gateway after activation, except emergency liquidation orders submitted by the liquidation protocol itself within Step 3.

**Validates: Requirements 4.8**

### Property 10: Step fault tolerance

*For any* kill switch activation, failure or timeout of any single step (2 through 5) SHALL NOT prevent execution of subsequent steps. The protocol always reaches Step 6 (lockfile + exit) regardless of prior step outcomes.

**Validates: Requirements 4.2, 4.3**

### Property 11: Per-asset collar correctness

*For any* position with known sec_type, action (BUY/SELL), and reference price, the emergency order's order_type and limit_price SHALL match the specified collar rules: STK→MKT PRT, FUT→LMT at 1%, OPT→LMT at 2%, CASH→MKT PRT. For SELL (closing long), limit_price = reference_price × (1 - collar_pct/100). For BUY (closing short), limit_price = reference_price × (1 + collar_pct/100).

**Validates: Requirements 13.1, 13.2**

### Property 12: Dual-process lockfile isolation

*For any* lockfile operations, a lockfile for mode X SHALL NEVER be checked, created, or deleted by a process running in mode Y. Each process derives its lockfile path exclusively from its own `config.ibkr.trading_mode` value.

**Validates: Requirements 8.1, 8.6**

### Property 13: Invalid equity isolation

*For any* `get_equity()` call that returns an invalid value or raises an exception, the KillSwitchMonitor SHALL not update the high-water mark, not trigger a drawdown breach based on the invalid value, and not crash. The previous valid equity remains the comparison baseline.

**Validates: Requirements 3.4**

### Property 14: Zero grace period for gap scenario

*For any* gap scenario where the first post-RTH equity update breaches the HWM drawdown threshold and `gap_scenario_action == "flatten_and_halt"`, the kill switch activates with zero additional equity samples — no sleep, no delay, no retry.

**Validates: Requirements 7.1**

### Property 15: Permanent incident records

*For any* incident files written to `logs/incidents/` by kill switch or circuit breaker activations, no code path within the system SHALL delete, rename, overwrite, or rotate those files after creation.

**Validates: Requirements 9.3**

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Closed Bars Only | N/A | Kill switch does not consume market data bars. It reads equity from `DrawdownMonitor` which aggregates position values. |
| ☑ 1-Minute Atomic Baseline | N/A | Kill switch does not perform bar aggregation or timeframe operations. |
| ☑ UTC Normalization | PASS | All timestamps in incident journals, risk events, and CircuitBreakerState use `datetime.now(UTC)`. Session boundary checks convert to US/Eastern for RTH comparison, then back to UTC for storage. |
| ☑ Contiguous Index | N/A | No DataFrame operations in kill switch code. |
| ☑ Parquet Filename Metadata | N/A | No Parquet I/O. |
| ☑ Cross-Timeframe Verification | N/A | No bar aggregation. |
| ☑ Staleness Guard | N/A — documented tradeoff | Kill switch does not subscribe to market data feeds. In Mode B (historical-wake), drawdown detection latency equals the base bar interval. Documented in Requirement 3 AC-3. T-4 decision: fatal disconnect → safety pause (Feature 5.5), not kill switch. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Janus Inbound / Direct Outbound | PASS | Kill switch does not consume janus events. Emergency orders call `gateway.place_emergency_order()` directly from asyncio thread — thread-safe via Connection.lock. |
| ☑ 3-Policy Order Lifecycle | N/A | Emergency liquidation orders use `tif="GTC"` unconditionally (to survive process exit). Not subject to lifecycle policy selection. |
| ☑ GTC Bracket Children | N/A | Emergency orders are standalone liquidation orders, not brackets. Daily breaker explicitly preserves existing bracket children (Property 6). |
| ☑ 10-Gate Risk Matrix | PASS | Emergency orders bypass the risk gate (they ARE the kill switch response). Gate 1 prevents all OTHER orders after activation. |
| ☑ Signal Freshness Windows | N/A | Kill switch does not process strategy signals. |
| ☑ No-Fly Zone (Close) | N/A | Emergency orders are not subject to no-fly zones. |
| ☑ Daily Strategy Wake | N/A | Kill switch runs continuously as a background task, independent of strategy scheduling. |
| ☑ Write-Ahead Order Audit | PASS | `ExecutionManager.liquidate_all()` writes `PENDING_SUBMIT` audit rows before calling `place_emergency_order()`. Existing code at line 1856 — unchanged by this feature. |
| ☑ PermId Tracking | PASS | Emergency orders receive PermId via subsequent `orderStatus()` callbacks (if the process survives long enough). The kill switch does not need PermId for its own logic — it fires and exits. |
| ☑ Decimal Money Path | PASS | All drawdown arithmetic, HWM tracking, threshold comparisons, daily loss computation, and equity summation use `decimal.Decimal` exclusively. Float→Decimal conversions route through `to_execution_decimal()`. |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (kill switch handles any number of positions — iterates `get_all_positions()`)
- Maximum concurrent strategies: 10 (no per-strategy limit in kill switch — monitors account-level)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). Lockfile uses `pathlib.Path`. No OS-specific code in v1 (lockfile trigger works identically on both platforms).
- [x] All paths use `pathlib.Path` (lockfile path, incident directory, log directory)
- [x] SQLite for all persistence (risk_events in live_state.sqlite, incidents as JSON files in logs/incidents/)
- [x] YAML for configuration (all kill switch config in existing config.yaml keys)
- [x] asyncio for concurrency (all monitoring loops, trigger tasks, timeouts via asyncio)
- [x] Single-process architecture (kill switch runs as asyncio.Task in the same event loop)
- [x] Direct Python imports (no RPC, no gRPC)
- [x] File-based logging (JSON incident files + structured log lines)
- [x] Telegram for notifications (via injected notifier, optional)
- [x] Headless-capable (no GUI, no interactive prompts, no matplotlib)

### Complexity Budget
- [x] No abstract factory patterns — `LockfileTrigger` is directly instantiated, not discovered
- [x] No plugin discovery — triggers are passed as an explicit list in constructor
- [x] No generic middleware chains — liquidation protocol is a sequential 6-step function
- [x] No event bus — kill switch uses a shared `asyncio.Event` (the simplest possible flag)
- [x] No ORM — raw SQLite with explicit SQL for risk_events and session_state
- [x] No multi-broker abstractions — ibapi is the sole broker interface

### Protocol Justification

Two protocols are introduced: `DrawdownMonitor` and `KillSwitchTrigger`. Both have concrete justifications:

- **`DrawdownMonitor`**: 2 implementations exist TODAY — `TickBasedEquityProvider` (Mode A, built in this feature) and the Mode B provider (uses historical bar close prices, described in Req 3.3, deferred to when a Mode B strategy is activated). The protocol is also needed per spec_phase_issues #29 (dual dispatch mode requires an equity provider that works in both modes).
- **`KillSwitchTrigger`**: 1 implementation built in v1 (`LockfileTrigger`), but the protocol is architecturally mandated by KS-02 (dashboard button) and KS-03 (platform-conditional IPC). The dashboard button trigger (Feature 6.2) is the defined second implementation. This matches the `BaseStrategy` exception in §6 — the protocol enables pluggable activation sources as a core safety design requirement.

---

## Forward-Compatibility Check (§9a)

### Feature 5.5 (Graceful Shutdown) — Depends on 5.4

**How this design accommodates it**: `KillSwitchMonitor` exposes `is_active` property and the `kill_switch_event` (asyncio.Event) is shared with all live-path components. Feature 5.5's shutdown module can check `is_active` to determine whether the process is exiting due to kill switch (exit code 1, lockfile present) vs graceful shutdown (exit code 0, no lockfile). The lockfile path is derivable from `config.ibkr.trading_mode` — no new interface needed.

**Per T-4 decision**: Fatal gateway disconnect does NOT trigger the kill switch. Feature 5.5 (Graceful Shutdown) is the natural home for disconnect-triggered shutdown logic. Kill switch fires only when it can take action (connected gateway for cancel + liquidate). If disconnected, kill switch still sets the event + creates lockfile + exits, but skips emergency orders (operator handles via TWS).

### Feature 6.2 (Dashboard) — Consumes kill switch trigger

**How this design accommodates it**: The `KillSwitchTrigger` protocol enables the dashboard button (KS-02) as a future trigger. The dashboard route handler will set an in-process `asyncio.Event`, and a thin `DashboardButtonTrigger` wrapper (whose `wait_for_trigger()` awaits that event) will be registered with the monitor. No modification to `KillSwitchMonitor` needed — just add the trigger to the list at construction time.

---

## Mermaid Diagrams

### Kill Switch Activation Flow

```mermaid
flowchart TD
    A[Kill Switch Trigger Fires] --> B[Step 1: Set asyncio.Event]
    B --> C[Step 2: Global Cancel ≤1s]
    C --> D{Gateway Connected?}
    D -- Yes --> E[Step 3: Emergency Orders ≤2s]
    D -- No --> F[Skip Steps 2-3, Log CRITICAL]
    E --> G[Step 4: Persist State + Incident ≤500ms]
    F --> G
    C -- Timeout/Error --> E
    E -- Timeout/Error --> G
    G --> H[Step 5: Telegram Alert ≤500ms]
    G -- Error --> H
    H --> I[Step 6: Create Lockfile + sys.exit 1]
    H -- Error --> I
```

### Drawdown Evaluation Cycle

```mermaid
flowchart TD
    A[Timer fires every 10s] --> B[get_equity from DrawdownMonitor]
    B --> C{Valid equity?}
    C -- No --> D[Log WARNING, skip cycle]
    C -- Yes --> E{equity > HWM?}
    E -- Yes --> F[Update HWM, persist]
    E -- No --> G[Compute drawdown_pct]
    F --> G
    G --> H{First RTH check?}
    H -- Yes --> I[Gap scenario check]
    H -- No --> J{drawdown_pct >= threshold?}
    I --> J
    J -- Yes --> K[Activate Kill Switch]
    J -- No --> L[Delegate to DailyCircuitBreaker]
    L --> M[Sleep until next cycle]
```

### Daily Circuit Breaker State Machine

```mermaid
stateDiagram-v2
    [*] --> Uninitialized : Process start
    Uninitialized --> Active : First RTH open equity capture
    Active --> Halted : Loss >= daily_loss_limit_usd
    Active --> Active : Loss < threshold
    Halted --> Halted : Remains halted until session reset
    Halted --> Active : Next RTH open (session reset)
    Active --> [*] : Kill switch supersedes
    Halted --> [*] : Kill switch supersedes
```

---

## live.py Wiring

The `_run_gateway()` coroutine is extended after boot reconciliation passes:

```python
# After reconciler.run() succeeds and before dispatcher start:

# 1. Load persisted HWM from session_state
session_data = state_persistence.get_session_state()
initial_hwm = None
if session_data and session_data.get("high_water_mark_equity"):
    try:
        initial_hwm = Decimal(session_data["high_water_mark_equity"])
        if initial_hwm <= Decimal("0"):
            initial_hwm = None
    except Exception:
        initial_hwm = None

# 2. Create equity provider
from src.core.precision import to_execution_decimal
equity_provider = TickBasedEquityProvider(
    ledger=ledger,
    initial_equity=to_execution_decimal(100_000.0),  # TODO: source from config or account query
)

# 3. Create lockfile trigger
lockfile_path = Path(".kiro") / f"KILLSWITCH_{config.ibkr.trading_mode.upper()}"
lockfile_trigger = LockfileTrigger(lockfile_path)

# 4. Create daily circuit breaker
daily_breaker = DailyCircuitBreaker(
    config=config,
    gateway=gateway,
    state_persistence=state_persistence,
    notifier=context.notifier,
)

# 5. Create kill switch monitor
kill_switch_monitor = KillSwitchMonitor(
    config=config,
    kill_switch_event=kill_switch_event,
    equity_provider=equity_provider,
    triggers=[lockfile_trigger],
    execution_manager=execution_manager,
    gateway=gateway,
    state_persistence=state_persistence,
    daily_circuit_breaker=daily_breaker,
    notifier=context.notifier,
    initial_hwm=initial_hwm,
)

# 6. Start monitor as background task (BEFORE dispatcher)
monitor_task = asyncio.create_task(kill_switch_monitor.run())

# ... then start dispatcher ...
```

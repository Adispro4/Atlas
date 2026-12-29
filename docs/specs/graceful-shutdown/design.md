# Design Document — Feature 5.5: Graceful Shutdown

## Overview

Feature 5.5 adds a `ShutdownManager` class to `src/execution/shutdown.py` that orchestrates orderly process teardown. It provides two modes — pause (halt signals, preserve positions and feeds) and full shutdown (persist state, disconnect, exit) — triggered by OS signals, programmatic API, or future dashboard routes. The kill switch (Feature 5.4) always preempts graceful shutdown.

The design introduces no new abstractions, event buses, or middleware. `ShutdownManager` is a composition-over-inheritance orchestrator that calls existing methods on `StatePersistence`, `IBKRGateway`, `ExecutionManager`, `VirtualLedger`, and `CapitalAllocator` in a defined sequence with per-phase timeout budgets.

---

## Architecture

### Component Relationship

```mermaid
graph TD
    SIG["OS Signal (SIGINT/SIGTERM)"] -->|loop.call_soon_threadsafe| SE["shutdown_event: asyncio.Event"]
    API["Dashboard / Programmatic"] -->|initiate(mode)| SM["ShutdownManager"]
    SE --> SM
    SM -->|Phase 1| SD_DISP["StrategyDispatcher.run() returns"]
    SM -->|Phase 1| SP_TRANS["StatePersistence.transition_state()"]
    SM -->|Phase 1| GW_CANCEL["Gateway.request_global_cancel() / cancel_order()"]
    SM -->|Phase 2| SP_HEART["StatePersistence.stop_heartbeat()"]
    SM -->|Phase 2| SP_HWM["StatePersistence.persist_hwm()"]
    SM -->|Phase 2| SP_SNAP["StatePersistence.write_shutdown_snapshot()"]
    SM -->|Phase 2| SP_CLEAN["StatePersistence.mark_clean_shutdown()"]
    SM -->|Phase 3| GW_DISC["Gateway.disconnect()"]
    SM -->|Phase 4| LOG_FLUSH["logging handler flush"]
    KS["KillSwitchMonitor"] -.->|sys.exit(1) preempts| SM
```

### Shutdown Flow (Full Mode)

```mermaid
sequenceDiagram
    participant Signal as OS Signal / API
    participant SM as ShutdownManager
    participant Disp as StrategyDispatcher
    participant SP as StatePersistence
    participant GW as IBKRGateway
    participant EM as ExecutionManager
    participant KSM as KillSwitchMonitor

    Signal->>SM: shutdown_event.set()
    SM->>SM: Check kill_switch_event (abort if set)
    SM->>SP: update_phase("shutting_down")

    rect rgb(230, 240, 255)
        Note over SM: Phase 1 — Signal Halt + Order Handling (10s)
        SM->>SP: persist_hwm(hwm)
        SM->>SP: transition_state(active→paused, reason="graceful_shutdown")
        SM->>SP: transition_state(isolated→paused, reason="graceful_shutdown")
        SM->>Disp: shutdown_event triggers task cancellation
        SM->>SM: Wait dispatcher drain (2s max)
        alt leave_orders_on_exchange == false
            SM->>GW: request_global_cancel()
            SM->>SM: Wait cancel confirmations (5s max)
        else leave_orders_on_exchange == true
            SM->>SM: Log working orders at INFO
        end
    end

    rect rgb(230, 255, 230)
        Note over SM: Phase 2 — State Persistence (10s)
        SM->>SP: stop_heartbeat() (final flush)
        SM->>SP: write_shutdown_snapshot(...)
        SM->>SP: create_backup()
        alt kill_switch_event NOT set
            SM->>SP: mark_clean_shutdown()
        end
    end

    rect rgb(255, 240, 230)
        Note over SM: Phase 3 — Gateway Disconnect (5s)
        SM->>GW: disconnect()
    end

    rect rgb(245, 245, 245)
        Note over SM: Phase 4 — Final Cleanup (5s)
        SM->>SM: Flush logging handlers
    end

    SM-->>Signal: return exit_code (0 or 2)
    
    Note over KSM: Runs concurrently throughout.<br/>If KSM fires sys.exit(1), SM is preempted.
```

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/gateway/gateway.py` → `IBKRGateway.is_connected` | Connection state | Property call | `bool` | ✅ line 437 |
| `src/gateway/gateway.py` → `IBKRGateway.disconnect()` | N/A (side effect) | `async` method call | Returns `None` | ✅ line 1078 |
| `src/gateway/gateway.py` → `IBKRGateway.cancel_order(order_id)` | N/A (side effect) | `async` method call | Returns `None` | ✅ line 1324 |
| `src/gateway/gateway.py` → `IBKRGateway.request_global_cancel()` | N/A (side effect) | `async` method call | Returns `None` | ✅ line 1409 |
| `src/execution/state.py` → `StatePersistence.get_all_states()` | Strategy states | Sync method call | `dict[str, str]` (name→state) | ✅ line 1777 |
| `src/execution/state.py` → `StatePersistence.get_cancellable_order_ids()` | Working order IDs | Sync method call | `list[int]` (parent_id IS NULL) | ✅ line 1375 |
| `src/execution/state.py` → `StatePersistence.transition_state(name, to_state, *, reason)` | N/A (side effect) | Sync method call | Returns `None`, raises `StateTransitionError` | ✅ line 1465 |
| `src/execution/state.py` → `StatePersistence.update_phase(phase)` | N/A (side effect) | Sync method call | Returns `None`, raises `StateTransitionError` | ✅ line 718 |
| `src/execution/state.py` → `StatePersistence.mark_clean_shutdown()` | N/A (side effect) | Sync method call | Returns `None` — sets `session_dirty=0`, `phase='stopped'` | ✅ line 703 |
| `src/execution/state.py` → `StatePersistence.persist_hwm(hwm: Decimal)` | N/A (side effect) | Sync method call | Returns `None` | ✅ line 815 |
| `src/execution/state.py` → `StatePersistence.stop_heartbeat()` | N/A (side effect) | `async` method call | Returns `None` — cancels timer, final flush | ✅ line 958 |
| `src/execution/state.py` → `StatePersistence.create_backup()` | N/A (side effect) | Sync method call | Returns `None` | ✅ line 988 |
| `src/execution/state.py` → `StatePersistence._heartbeat_batch_persist()` | N/A (side effect) | Sync method call | Returns `None` — PRIVATE, called for post-snapshot re-persist | ✅ line 911 |
| `src/execution/state.py` → `StatePersistence._write_incident(*, event_type, details)` | N/A (side effect) | Sync method call | Returns `None` — PRIVATE, called internally by `write_shutdown_snapshot()` | ✅ line 2082 |
| `src/execution/state.py` → `StatePersistence.write_risk_event(**kwargs)` | N/A (side effect) | Sync method call | Returns `None` | ✅ line 1837 |
| `src/execution/execution.py` → `VirtualLedger.get_all_positions()` | All positions | Sync method call | `dict[str, dict[str, VirtualPosition]]` | ✅ line 222 |
| `src/execution/execution.py` → `ExecutionManager` | Order submission guard | Constructor injection (`shutdown_event`) | `asyncio.Event` — NEW parameter | Planned |
| `src/execution/capital.py` → `CapitalAllocator.get_all_summaries()` | Capital snapshots | Sync method call | `dict[str, CapitalSummary]` | ✅ line 277 |
| `src/execution/risk.py` → `KillSwitchMonitor._hwm` | High-water mark | Direct attribute access | `Decimal | None` — PRIVATE | ✅ line ~670 |
| `src/execution/risk.py` → `TickBasedEquityProvider.get_equity()` | Current equity | `async` method call | `Decimal` | ✅ line 307 |
| `src/execution/dispatcher.py` → `StrategyDispatcher.run(shutdown_event)` | Shutdown coordination | `asyncio.Event` | Returns when event set or kill switch fires | ✅ line 1844 |
| `src/core/config.py` → `ShutdownConfig` | Shutdown mode/timeouts | Pydantic model field access | Frozen `BaseModel` | ✅ line 402 |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/dashboard/` (Feature 6.2) | Programmatic trigger | `await shutdown_manager.initiate("pause"\|"full")` | Returns `None` | PLANNED — not yet implemented |
| `src/dashboard/` (Feature 6.2) | Resume trigger | `await shutdown_manager.resume()` | Returns `bool` | PLANNED — not yet implemented |
| `src/execution/reconciliation.py` → `BootReconciler` | Clean shutdown flag | Reads `session_state.session_dirty` column | `0` = clean, `1` = dirty | ✅ Already exists |
| `live.py` | Exit code | `run_teardown()` return value | `int` (0=clean, 2=budget_exhausted) | NEW — this feature |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `live_state.sqlite` | `strategy_state.current_state` | UPDATE (active→paused, isolated→paused) | Phase 1: strategy transition |
| `live_state.sqlite` | `strategy_state.current_state` | UPDATE (paused→active) | Resume: strategy re-activation |
| `live_state.sqlite` | `session_state.session_dirty` | UPDATE (1→0) | Phase 2: `mark_clean_shutdown()` |
| `live_state.sqlite` | `session_state.phase` | UPDATE (operational→shutting_down) | Phase 1 start |
| `live_state.sqlite` | `session_state.phase` | UPDATE (→stopped) | Phase 2: `mark_clean_shutdown()` |
| `live_state.sqlite` | `session_state.high_water_mark_equity` | UPDATE | Phase 1: `persist_hwm()` |
| `live_state.sqlite` | `strategy_positions` | INSERT OR REPLACE | Phase 2: `stop_heartbeat()` final flush |
| `audit.sqlite` | `strategy_transitions` | INSERT | Every `transition_state()` call |
| `audit.sqlite` | `shutdown_snapshots` (NEW) | INSERT | Phase 2: `write_shutdown_snapshot()` |
| `audit.sqlite` | `risk_events` | INSERT | Phase 1: risk event for shutdown/pause |
| `logs/incidents/` | `{ts}_shutdown_snapshot.json` (NEW) | CREATE FILE | Phase 2: `write_shutdown_snapshot()` |
| `logs/incidents/` | `{ts}_graceful_pause.json` | CREATE FILE | Pause mode: incident record |

---

## Module Architecture

### Files Created

| File | Class | Responsibility |
|---|---|---|
| `src/execution/shutdown.py` | `ShutdownManager` | Orchestrates pause and full shutdown teardown sequences |

### Files Modified

| File | Change | Reason |
|---|---|---|
| `src/core/config.py` | Extend `ShutdownConfig` with per-phase timeouts + `total_budget_seconds` + `model_validator` | Req 13 |
| `src/execution/state.py` | Add `write_shutdown_snapshot()` public method; extend `_VALID_EVENT_TYPES` with `"graceful_shutdown"` and `"graceful_pause"`; add `shutdown_snapshots` DDL to `__aenter__()` | Req 5, Req 12 |
| `src/execution/execution.py` | Add `shutdown_event: asyncio.Event` constructor parameter; add guard in `submit_signal()` | Req 7 AC-5 |
| `live.py` | Replace `_signal_handler`; create `ShutdownManager`; wire teardown sequence | Req 1, Req 11 |

### Class Hierarchy

```
ShutdownManager (new, standalone — no inheritance)
├── Receives: gateway, state_persistence, ledger, execution_manager,
│             kill_switch_monitor, capital_allocator, equity_provider,
│             shutdown_event, kill_switch_event, config, dispatcher_task,
│             dispatcher, notifier, config_path
├── Methods: initiate(), run_teardown(), resume(), _phase1_*(), _phase2_*(), _phase3_*(), _phase4_*()
└── No ABC, no protocol — single concrete class
```

---

## Components and Interfaces

### ShutdownManager — Full Signature

```python
class ShutdownManager:
    """Orchestrates pause and full shutdown teardown sequences.

    Coordinates the four-phase shutdown protocol and the pause/resume
    lifecycle.  All dependencies injected via constructor — no global
    singletons, no monkey-patching.

    The kill switch (Feature 5.4) always preempts graceful shutdown.
    ShutdownManager never cancels, clears, or modifies the
    kill_switch_event or the KillSwitchMonitor task.
    """

    def __init__(
        self,
        *,
        config: SystemConfig,
        shutdown_event: asyncio.Event,
        kill_switch_event: asyncio.Event,
        gateway: IBKRGateway,
        state_persistence: StatePersistence,
        ledger: VirtualLedger,
        execution_manager: ExecutionManager,
        kill_switch_monitor: KillSwitchMonitor,
        capital_allocator: CapitalAllocator | None,
        equity_provider: TickBasedEquityProvider,
        dispatcher_task: asyncio.Task[None] | None,
        dispatcher: Any | None = None,
        notifier: Any | None = None,
        process_start_time: float | None = None,
        config_path: Path | None = None,
    ) -> None:
        """Initialize with all dependencies.

        Parameters
        ----------
        config : SystemConfig
            Validated system configuration (frozen Pydantic model).
        shutdown_event : asyncio.Event
            Shared event — set to initiate shutdown, cleared on resume.
        kill_switch_event : asyncio.Event
            Shared event — set by KillSwitchMonitor. Read-only for
            ShutdownManager (never set, cleared, or modified).
        gateway : IBKRGateway
            TWS connection for cancel_order, request_global_cancel,
            disconnect, and is_connected checks.
        state_persistence : StatePersistence
            SQLite persistence layer for strategy state, HWM, snapshots.
        ledger : VirtualLedger
            In-memory position tracker.
        execution_manager : ExecutionManager
            Provides on_order_status fill processing during drain.
        kill_switch_monitor : KillSwitchMonitor
            Provides _hwm attribute for snapshot. Never cancelled.
        capital_allocator : CapitalAllocator or None
            Provides get_all_summaries() for snapshot. None if not yet
            wired (Feature 5.2).
        equity_provider : TickBasedEquityProvider
            Provides get_equity() for snapshot equity value.
        dispatcher_task : asyncio.Task or None
            The StrategyDispatcher.run() task. ShutdownManager awaits
            its completion during Phase 1 after setting shutdown_event.
            None if dispatcher was never started.
        dispatcher : StrategyDispatcher or None
            The dispatcher instance. Used by resume() to re-invoke
            run(new_event). None if dispatcher was never created.
        notifier : object or None
            Optional Telegram notifier (Feature 6.1). None until then.
        process_start_time : float or None
            time.monotonic() value from process boot. Used for uptime
            in snapshot. None = uptime omitted from snapshot.
        config_path : Path or None
            Absolute path to the config YAML file for SHA-256 hash in
            snapshot. None = config_hash omitted from snapshot.
        """
        ...

    # ── State tracking ───────────────────────────────────────────────

    @property
    def shutdown_in_progress(self) -> bool:
        """Whether a shutdown or pause is currently in progress."""
        ...

    @property
    def is_paused(self) -> bool:
        """Whether the system is currently in pause mode."""
        ...

    @property
    def mode(self) -> str | None:
        """The active shutdown mode ('pause' or 'full'), or None."""
        ...

    # ── Public API ───────────────────────────────────────────────────

    async def initiate(self, mode: str) -> None:
        """Programmatic shutdown/pause trigger.

        Parameters
        ----------
        mode : str
            ``"pause"`` or ``"full"``.

        Raises
        ------
        ValueError
            If mode is not ``"pause"`` or ``"full"``.
        """
        ...

    async def run_teardown(self) -> int:
        """Execute the teardown sequence after shutdown_event is set.

        Called from ``live.py`` after the dispatcher exits.  Reads
        ``self._mode`` to determine pause vs full.

        Returns
        -------
        int
            Exit code: 0 = clean, 2 = budget exhausted.
        """
        ...

    async def resume(self) -> bool:
        """Resume from pause mode.

        Preconditions (all must pass):
          1. System is currently paused (``is_paused`` is True).
          2. Gateway is connected (``gateway.is_connected`` is True).
          3. Kill switch is not active.

        Returns
        -------
        bool
            True if resume succeeded, False if preconditions failed.

        Notes
        -----
        After creating the new ``asyncio.Event``, updates the
        ExecutionManager's shutdown event reference:
        ``self._execution_manager._shutdown_event = new_event`` —
        this ensures ``submit_signal()`` stops rejecting signals
        after resume.

        Re-invokes the dispatcher with the new event:
        ``self._dispatcher_task = asyncio.create_task(
        self._dispatcher.run(new_event))`` if ``self._dispatcher``
        is not None.
        """
        ...

    def register_signal_handlers(self, loop: asyncio.AbstractEventLoop) -> None:
        """Register SIGINT/SIGTERM handlers on the given event loop.

        On Linux: uses ``loop.add_signal_handler()``.
        On Windows: uses ``signal.signal()`` with
        ``loop.call_soon_threadsafe()``.

        Safe to call once during boot. Idempotent — second call is a
        no-op with WARNING log.
        """
        ...

    # ── Internal phase methods ───────────────────────────────────────

    async def _run_pause(self) -> int:
        """Execute pause-mode sequence. Returns exit code 0."""
        ...

    async def _run_full_shutdown(self) -> int:
        """Execute four-phase full shutdown. Returns 0 or 2."""
        ...

    async def _phase1_signal_halt(self) -> None:
        """Phase 1: halt signals, transition strategies, handle orders."""
        ...

    async def _phase2_state_persistence(self) -> None:
        """Phase 2: flush state, snapshot, backup, mark clean."""
        ...

    async def _phase3_gateway_disconnect(self) -> None:
        """Phase 3: disconnect from TWS."""
        ...

    async def _phase4_final_cleanup(self) -> None:
        """Phase 4: flush logging handlers."""
        ...

    async def _build_snapshot(self, *, trigger_source: str) -> dict[str, object]:
        """Construct the state snapshot dict for persistence.

        Async method — awaits equity_provider.get_equity().
        """
        ...

    def _resolve_mode(self) -> str:
        """Resolve shutdown mode from config, with fallback to 'full'."""
        ...
```

### ExecutionManager — Modified Constructor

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
        ledger: VirtualLedger | None = None,
        shutdown_event: asyncio.Event | None = None,  # NEW — Feature 5.5
    ) -> None:
        ...
        self._shutdown_event: asyncio.Event | None = shutdown_event
        ...
```

### ExecutionManager.submit_signal — New Guard

```python
async def submit_signal(self, ...) -> OrderResult:
    # NEW: shutdown guard — check before Step 1 validation
    if self._shutdown_event is not None and self._shutdown_event.is_set():
        reason = "shutdown_in_progress"
        logger.info(
            "Signal rejected: %s for strategy=%s",
            reason, strategy_name, extra=_DOMAIN,
        )
        return OrderResult(status="validation_error", rejection_reason=reason)

    # ... existing Step 1+ validation continues unchanged ...
```

### StatePersistence — New Public Method

```python
def write_shutdown_snapshot(
    self,
    snapshot_data: dict[str, object],
    mode: str,
    trigger_source: str,
) -> None:
    """Persist shutdown snapshot to audit.sqlite and logs/incidents/.

    Writes to ``shutdown_snapshots`` table in ``audit.sqlite`` and
    calls ``_write_incident()`` for the incident journal.  The two
    writes are independent — failure of one does not prevent the other.

    Parameters
    ----------
    snapshot_data : dict
        The complete snapshot dict (JSON-serializable).
    mode : str
        ``"pause"`` or ``"full"``.
    trigger_source : str
        ``"signal"``, ``"programmatic"``, or ``"dashboard"``.
    """
    import json

    snapshot_json = json.dumps(snapshot_data, default=str)
    now_iso = datetime.now(UTC).isoformat()

    # Write 1: audit.sqlite → shutdown_snapshots table
    try:
        audit_conn = sqlite3.connect(str(self._audit_db_path))
        try:
            audit_conn.execute("PRAGMA journal_mode=WAL")
            audit_conn.execute("PRAGMA synchronous=NORMAL")
            audit_conn.execute(
                "INSERT INTO shutdown_snapshots "
                "(snapshot_json, shutdown_mode, trigger_source, created_at) "
                "VALUES (?, ?, ?, ?)",
                (snapshot_json, mode, trigger_source, now_iso),
            )
            audit_conn.commit()
        finally:
            audit_conn.close()
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        logger.error(
            "Failed to write shutdown snapshot to audit.sqlite: %s",
            exc,
            extra=_DOMAIN,
        )

    # Write 2: logs/incidents/ → standalone JSON file
    try:
        self._write_incident(
            event_type="shutdown_snapshot",
            details=snapshot_data,
        )
    except (OSError, TypeError, ValueError) as exc:
        logger.warning(
            "Failed to write shutdown snapshot to incidents/: %s",
            exc,
            extra=_DOMAIN,
        )
```

### ShutdownConfig — Extended Model

```python
class ShutdownConfig(BaseModel):
    """Graceful shutdown configuration."""

    model_config = {"frozen": True}

    mode: Literal["pause", "full"] = "full"
    leave_orders_on_exchange: bool = True
    phase1_timeout_seconds: int = Field(default=10, gt=0)
    phase2_timeout_seconds: int = Field(default=10, gt=0)
    phase3_timeout_seconds: int = Field(default=5, gt=0)
    phase4_timeout_seconds: int = Field(default=5, gt=0)
    total_budget_seconds: int = Field(default=30, gt=0)

    @model_validator(mode="after")
    def _validate_phase_sum(self) -> ShutdownConfig:
        phase_sum = (
            self.phase1_timeout_seconds
            + self.phase2_timeout_seconds
            + self.phase3_timeout_seconds
            + self.phase4_timeout_seconds
        )
        if phase_sum > self.total_budget_seconds:
            msg = (
                f"Sum of phase timeouts ({phase_sum}s) exceeds "
                f"total_budget_seconds ({self.total_budget_seconds}s)"
            )
            raise ValueError(msg)
        return self
```

---

## Data Models

### Snapshot Structure (JSON schema, not a Pydantic model)

The snapshot is built as a plain `dict` inside `_build_snapshot()`, not as a Pydantic model. It crosses no trust boundary — it is written by `ShutdownManager` and read only by humans or future dashboard queries. Pydantic validation is not warranted here (anti-overengineering §6).

```python
{
    "shutdown_mode": "full",           # str: "pause" | "full"
    "trigger_source": "signal",        # str: "signal" | "programmatic" | "dashboard"
    "timestamp": "2026-09-...",        # str: UTC ISO-8601
    "trading_mode": "paper",           # str: from config.ibkr.trading_mode
    "process_uptime_seconds": 3600.5,  # float | None

    "strategy_states": {               # dict[str, str]: from get_all_states()
        "my_sma": "paused",
        "my_rsi": "disabled",
    },

    "positions": {                     # dict[str, list[dict]]: from get_all_positions()
        "my_sma": [
            {
                "symbol": "AAPL",
                "side": "LONG",
                "quantity": "100",     # str (Decimal → str)
                "avg_entry_price": "150.25",
                "unrealized_pnl": "250.00",
                "realized_pnl": "1200.50",
            }
        ]
    },

    "working_orders": [1001, 1002],    # list[int]: from get_cancellable_order_ids()

    "equity": "105000.00",             # str (Decimal → str)
    "high_water_mark": "106000.00",    # str (Decimal → str) | None

    "capital_summaries": {             # dict[str, dict] | None
        "my_sma": {
            "weight": "0.40",
            "allocated": "40000.00",
            "exposure": "15025.00",
            "available": "24975.00",
        }
    },

    "config_hash": "sha256:abc123...", # str: SHA-256 of config YAML file

    "shutdown_metadata": {
        "phase1_completed": True,
        "phase2_completed": True,
        "phase3_completed": True,
        "phase4_completed": True,
        "total_duration_seconds": 4.2,
        "exit_code": 0,
    },
}
```

All `Decimal` values are converted to `str` via `str(decimal_value)` for JSON serialization. No `float()` conversion anywhere in the snapshot path.

---

## Thread Boundary Compliance

### Signal Handler → asyncio Event Loop

The OS signal handler executes in the **main thread** (Python's signal delivery thread). The asyncio event loop runs on its own thread (or the main thread on some platforms). The signal handler MUST NOT call asyncio primitives directly.

**Pattern**:
- **Linux**: `loop.add_signal_handler(signal.SIGINT, shutdown_event.set)` — the loop handles the thread crossing internally.
- **Windows**: `signal.signal(signal.SIGINT, handler)` where `handler` calls `loop.call_soon_threadsafe(shutdown_event.set)` — explicitly crosses the thread boundary.

This is the ONLY use of `call_soon_threadsafe` in this feature. All subsequent teardown logic runs on the asyncio event loop.

### Janus Compliance

- **Inbound**: No new janus interactions. The gateway dispatcher continues processing inbound events during Phase 1 drain.
- **Outbound**: `request_global_cancel()` and `cancel_order()` are called from the asyncio thread — safe per `IBKRGateway`'s internal `Connection.lock`.

### No Shared Mutable State

`ShutdownManager` reads from `VirtualLedger`, `StatePersistence`, and `CapitalAllocator` — all from the asyncio thread. No cross-thread state access is introduced. The `shutdown_event` (`asyncio.Event`) is the sole coordination primitive.

---

## Database/Ledger Schemas

### New Table: `shutdown_snapshots` (in `audit.sqlite`)

```sql
CREATE TABLE IF NOT EXISTS shutdown_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_json TEXT NOT NULL,
    shutdown_mode TEXT NOT NULL,
    trigger_source TEXT NOT NULL,
    created_at TEXT NOT NULL
);
```

Created in `StatePersistence.__aenter__()` alongside existing `audit.sqlite` DDL.

### Existing Table Modifications

No schema changes to existing tables. The following tables are **mutated** during shutdown via existing methods:

| Table | Mutation | Method |
|---|---|---|
| `strategy_state` | UPDATE `current_state`, `previous_state`, `transition_reason`, `last_transition_at` | `transition_state()` |
| `session_state` | UPDATE `session_dirty`, `phase`, `last_heartbeat_time`, `high_water_mark_equity` | `mark_clean_shutdown()`, `persist_hwm()`, `update_phase()` |
| `strategy_positions` | INSERT OR REPLACE (final flush) | `_heartbeat_batch_persist()` via `stop_heartbeat()` |
| `strategy_transitions` (audit.sqlite) | INSERT | `transition_state()` internal audit write |
| `risk_events` | INSERT | `write_risk_event()` |

### Extended Constant: `_VALID_EVENT_TYPES`

```python
_VALID_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "risk_gate_rejection",
        "ibkr_rejection",
        "drift_escalation",
        "kill_switch_activation",
        "daily_circuit_breaker_activation",
        "graceful_shutdown",        # NEW — Feature 5.5
        "graceful_pause",           # NEW — Feature 5.5
    }
)
```

---

## Configuration Schema

### Extended `ShutdownConfig` Fields

| Field | Type | Default | Constraint | Req |
|---|---|---|---|---|
| `mode` | `Literal["pause", "full"]` | `"full"` | — | 13.1 |
| `leave_orders_on_exchange` | `bool` | `True` | — | 13.2 |
| `phase1_timeout_seconds` | `int` | `10` | `gt=0` | 13.3 |
| `phase2_timeout_seconds` | `int` | `10` | `gt=0` | 13.3 |
| `phase3_timeout_seconds` | `int` | `5` | `gt=0` | 13.3 |
| `phase4_timeout_seconds` | `int` | `5` | `gt=0` | 13.3 |
| `total_budget_seconds` | `int` | `30` | `gt=0` | 13.4 |

### Model Validator

`phase1 + phase2 + phase3 + phase4 <= total_budget_seconds` — enforced at config load time via `@model_validator(mode="after")`. `ValidationError` at startup if violated (fail-fast before any socket).

### config.yaml Example

```yaml
shutdown:
  mode: "full"
  leave_orders_on_exchange: true
  phase1_timeout_seconds: 10
  phase2_timeout_seconds: 10
  phase3_timeout_seconds: 5
  phase4_timeout_seconds: 5
  total_budget_seconds: 30
```

---

## Error Handling

### Error Handling Matrix

| Error Condition | Source | Classification | Recovery Action | Req |
|---|---|---|---|---|
| `StateTransitionError` from `transition_state()` | StatePersistence | Expected (strategy in wrong state) | Log WARNING, skip that strategy, continue others | 2.4 |
| `IBKRConnectionError` from `cancel_order()` | Gateway | Transient | Log WARNING with order_id, continue remaining cancels | 2.11 |
| `IBKRConnectionError` from `request_global_cancel()` | Gateway | Transient | Log WARNING, proceed to Phase 2 | 3.3 |
| `asyncio.TimeoutError` from `asyncio.wait_for()` | Phase timeout | Expected | Log WARNING with phase name + elapsed, proceed to next phase | 3.8 |
| `sqlite3.Error` from `write_shutdown_snapshot()` (audit DB) | StatePersistence | Transient | Log ERROR, continue teardown | 5.6 |
| `OSError` from `write_shutdown_snapshot()` (incident file) | StatePersistence | Transient | Log WARNING, continue teardown | 5.7 |
| `sqlite3.Error` from `mark_clean_shutdown()` | StatePersistence | Transient | Log WARNING, continue teardown (next boot detects dirty session) | EC-4 |
| `ValueError` from `initiate(invalid_mode)` | Caller | Programmer error | Raise to caller — event NOT set | 1.6 |
| `SystemExit` from kill switch `sys.exit(1)` | KillSwitchMonitor | Fatal (by design) | NOT caught — propagates through shutdown, kills process | 4.2 |
| Gateway already disconnected during Phase 3 | Gateway | Expected | `disconnect()` is idempotent — handles DISCONNECTED state | EC-3 |
| Budget exhaustion (cumulative > total_budget_seconds) | Wall clock | Expected | Log CRITICAL, skip remaining phases, return exit code 2 | 6.3 |
| `StateTransitionError` from `update_phase("shutting_down")` for pre-operational session | StatePersistence | Edge case (EC-7) | Use `"crashed"` special rule, log WARNING | EC-7 |

### Key Rule: No Bare `except Exception` in the Live Path

Every `try`/`except` in `ShutdownManager` catches specific exception types:
- `sqlite3.Error` for database operations
- `OSError` for file I/O
- `TypeError`, `ValueError` for serialization
- `asyncio.TimeoutError` for phase timeouts
- `IBKRConnectionError` for gateway operations
- `asyncio.CancelledError` is re-raised (never swallowed)
- `SystemExit` is never caught

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture does not preclude scaling — shutdown iterates over whatever strategies exist)
- Maximum concurrent strategies: 10
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). Signal handlers use `sys.platform == "win32"` guard.
- [x] All paths use `pathlib.Path` (config-derived paths for state DB, audit DB, incidents)
- [x] SQLite for all persistence (no PostgreSQL, no Redis)
- [x] YAML for configuration (no external config servers)
- [x] asyncio for concurrency (no Celery, no distributed queues)
- [x] Single-process architecture (no microservices)
- [x] Direct Python imports for module communication (no RPC)
- [x] File-based logging (no ELK stack)
- [x] Telegram for notifications (optional, graceful degradation if None)
- [x] Headless-capable (no GUI, no interactive prompts)

### Complexity Budget
- [x] No abstract factory patterns — `ShutdownManager` is the single concrete class
- [x] No plugin discovery — shutdown modes are "pause" and "full", hardcoded
- [x] No generic middleware chains — explicit phase methods `_phase1..4`
- [x] No event bus abstractions — single `asyncio.Event` for coordination
- [x] No ORM layers — raw SQLite in `StatePersistence`
- [x] No multi-broker abstractions — `IBKRGateway` is the sole gateway

### Design Decisions and Rationale

| Decision | Rationale |
|---|---|
| Snapshot as plain `dict`, not Pydantic model | Crosses no trust boundary. Written by ShutdownManager, read by humans. Pydantic adds complexity without safety benefit here. |
| No `ShutdownState` enum for phases | Four phases execute linearly, never revisited. An enum adds no value over sequential method calls. |
| `write_shutdown_snapshot()` as a single public method (not two separate methods) | The two writes (audit DB + incident file) always happen together. One method, two independent internal operations. Simpler API surface. |
| `shutdown_event` passed to `ExecutionManager` constructor (not runtime attribute) | Same pattern as `kill_switch_event`. Consistent, immutable after construction, testable. |
| No separate "drain queue" mechanism | The dispatcher task's cancellation + 2-second await provides the drain. No new queue machinery needed. |

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Closed Bars Only | N/A | Shutdown does not process bars or deliver data to strategies. |
| ☑ 1-Minute Atomic Baseline | N/A | Shutdown does not create or aggregate bars. |
| ☑ UTC Normalization | PASS | All timestamps in snapshot and incident journal use `datetime.now(UTC).isoformat()`. |
| ☑ Contiguous Index | N/A | Shutdown does not manipulate DataFrames. |
| ☑ Parquet Filename Metadata | N/A | Shutdown does not write Parquet files. |
| ☑ Cross-Timeframe Verification | N/A | Shutdown does not aggregate timeframes. |
| ☑ Staleness Guard | PASS | Resume (Req 2.13) checks data freshness before clearing shutdown_event. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Janus Inbound / Direct Outbound | PASS | No new janus interactions. Gateway calls (`cancel_order`, `request_global_cancel`, `disconnect`) made from asyncio thread. |
| ☑ 3-Policy Order Lifecycle | PASS | Working orders left on exchange or cancelled per `leave_orders_on_exchange` config. No TIF modification. |
| ☑ GTC Bracket Children | PASS | Bracket children (parent_id IS NOT NULL) are explicitly preserved during pause. `request_global_cancel()` in full shutdown cancels all — acceptable because process is exiting. |
| ☑ 10-Gate Risk Matrix | PASS | No new order submissions during shutdown. `submit_signal()` rejected with "shutdown_in_progress". |
| ☑ Signal Freshness Windows | N/A | No signals generated during shutdown. |
| ☑ No-Fly Zone (Close) | N/A | No entry orders during shutdown. |
| ☑ Daily Strategy Wake | N/A | Dispatcher stops all strategies including daily. |
| ☑ Write-Ahead Order Audit | N/A | No orders submitted during shutdown. |
| ☑ PermId Tracking | N/A | No new PermIds generated during shutdown. |
| ☑ Decimal Money Path | PASS | All equity, HWM, and PnL values in snapshot use `decimal.Decimal`, converted to `str` for JSON. Never `float`. |

---

## Test Boundary Design

### External Boundary

The external boundary for this feature is the `IBKRGateway` class. All gateway interactions (`cancel_order`, `request_global_cancel`, `disconnect`, `is_connected`) are called through the gateway's public async methods.

### What the Mock Replaces

Tests inject a mock gateway that:
- Records `cancel_order(order_id)` calls in a list for assertion
- Records `request_global_cancel()` calls
- Controls `is_connected` return value (True/False)
- `disconnect()` is a no-op async coroutine
- Can raise `IBKRConnectionError` for specific order IDs to test error resilience

### Mock Shape

```python
class MockGateway:
    def __init__(self) -> None:
        self._connected: bool = True
        self.cancel_order_calls: list[int] = []
        self.global_cancel_called: bool = False
        self.disconnect_called: bool = False
        self._cancel_failures: set[int] = set()  # order IDs that raise

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def cancel_order(self, order_id: int, order_cancel: Any = None) -> None:
        if order_id in self._cancel_failures:
            raise IBKRConnectionError("mock cancel failure")
        self.cancel_order_calls.append(order_id)

    async def request_global_cancel(self) -> None:
        self.global_cancel_called = True

    async def disconnect(self) -> None:
        self.disconnect_called = True
```

Similarly, `StatePersistence` is mocked with an in-memory dict tracking state transitions, and `VirtualLedger` is a real instance (lightweight, no external deps).

### Test Tier Classification

| Tier | Tests |
|---|---|
| **Unit** | ShutdownManager phase logic, timeout budget arithmetic, snapshot construction, mode resolution, signal handler idempotency, ExecutionManager shutdown guard, ShutdownConfig validation |
| **Integration (mocked boundary)** | Full pause→resume round-trip, full shutdown four-phase sequence, kill switch preemption during teardown, post-snapshot fill re-persist, budget exhaustion with early exit |
| **Integration (live connection)** | Deferred — `@pytest.mark.requires_tws`. Real `cancel_order` round-trip, real `request_global_cancel`, TWS disconnect timing. |

---

## Forward-Compatibility Check (§9a)

| Later Feature | Dependency on 5.5 | Accommodation |
|---|---|---|
| **6.2 — FastAPI + HTMX Dashboard** | Dashboard needs shutdown/pause/resume buttons that call `ShutdownManager.initiate()` and `resume()` | `initiate(mode)` and `resume()` are public async methods — callable from any coroutine context including a FastAPI route handler. No additional interface needed. |
| **8.2 — Universe Live Execution Path** | Universe strategy scheduled-wake tasks must be cancellable on shutdown | Strategy dispatch tasks are cancelled via the `shutdown_event` → `StrategyDispatcher.run()` mechanism, which is strategy-type-agnostic. The dispatcher's `_active_strategies` dict holds both `BaseStrategy` and future `BaseUniverseStrategy` tasks. No hardcoded single-symbol assumptions in shutdown. |

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Consolidation Notes (Redundancy Elimination)

Before listing properties, the following consolidations were applied:

1. **2.5 + 2.6** → Combined into Property 3 ("only entry orders are cancelled during pause; bracket children are preserved"). These are two views of the same filtering property.
2. **2.4 + 3.11** → Combined into Property 2 ("strategy transition filtering"). Both describe filtering strategies by current state before transition. Full shutdown adds `isolated` to the target set.
3. **4.5 + 4.7 + 3.10** → Combined into Property 5 ("kill switch preemption"). All describe behavior when `kill_switch_event` is set — whether before or during shutdown.
4. **3.2 + 3.8 + 6.1** → Combined into Property 6 ("timeout budget enforcement"). Phase ceiling, WARNING on timeout, and effective timeout formula are one property.
5. **2.10** (HWM persist ordering) is subsumed by the phase execution ordering in Property 4 — HWM persist is the first step of Phase 1.

### Property 1: Signal Idempotency

*For any* sequence of N ≥ 1 shutdown triggers (OS signals or `initiate()` calls) delivered to a `ShutdownManager`, the teardown sequence SHALL execute exactly once, and all triggers after the first SHALL produce a WARNING log without modifying shutdown state.

**Validates: Requirements 1.4, 1.5**

### Property 2: Strategy Transition Filtering

*For any* dict of strategy states, when entering pause mode or full shutdown Phase 1, only strategies whose current state is in the target set (`{"active"}` for pause, `{"active", "isolated"}` for full shutdown) SHALL be transitioned to `"paused"`, and all strategies in other states (`"paused"`, `"disabled"`, `"flattened"`) SHALL remain unchanged.

**Validates: Requirements 2.4, 3.11**

### Property 3: Entry Order vs Bracket Filtering on Pause

*For any* set of working orders, when entering pause mode, only orders with `parent_id IS NULL` and `status IN ('SUBMITTED', 'PARTIAL_FILL')` SHALL receive `cancel_order()` calls. Orders with `parent_id IS NOT NULL` (bracket children) SHALL never be cancelled.

**Validates: Requirements 2.5, 2.6**

### Property 4: Phase Ordering and HWM-First Guarantee

*For any* full shutdown execution, `persist_hwm()` SHALL be called before any `transition_state()` call, and the four phases SHALL execute in strict order (1 → 2 → 3 → 4) with no phase skipped unless the total budget is exhausted or the kill switch fires.

**Validates: Requirements 2.10, 3.1**

### Property 5: Kill Switch Preemption

*For any* shutdown attempt where `kill_switch_event.is_set()` is True (either before initiation or set during any teardown phase), the `ShutdownManager` SHALL execute zero teardown phases (if already set) or skip all remaining phases (if set mid-teardown), and SHALL never call `mark_clean_shutdown()`.

**Validates: Requirements 3.10, 4.5, 4.7**

### Property 6: Timeout Budget Enforcement

*For any* phase with ceiling `C` seconds and elapsed wall-clock time `E` since Phase 1 start, the effective timeout SHALL be `min(C, total_budget - E)`. If a phase exceeds its effective timeout, a WARNING SHALL be logged and the next phase SHALL begin immediately. If `E >= total_budget`, all remaining phases SHALL be skipped and exit code SHALL be 2.

**Validates: Requirements 3.2, 3.8, 6.1, 6.3**

### Property 7: Cancel Resilience

*For any* set of N entry orders where K ≤ N orders cause `cancel_order()` to raise an exception, all remaining N - K orders SHALL still receive `cancel_order()` calls, and the pause/shutdown sequence SHALL continue.

**Validates: Requirements 2.11**

### Property 8: Pause-Resume Round Trip

*For any* set of strategies that were in `"active"` state before a pause, after `pause()` followed by `resume()` (with all preconditions met), those strategies SHALL return to `"active"` state. Strategies that were in states other than `"active"` before pause SHALL remain in their pre-pause state.

**Validates: Requirements 2.12, 10.4**

### Property 9: Shutdown Submission Guard

*For any* signal submitted via `ExecutionManager.submit_signal()` while `shutdown_event.is_set()` is True, the result SHALL have `status="validation_error"` and `rejection_reason="shutdown_in_progress"`.

**Validates: Requirements 7.5**

### Property 10: Snapshot Completeness

*For any* system state (non-empty or empty strategy set, with or without positions, with or without working orders), the shutdown snapshot SHALL contain all required top-level keys: `shutdown_mode`, `trigger_source`, `timestamp`, `trading_mode`, `strategy_states`, `positions`, `working_orders`, `equity`, `high_water_mark`, `config_hash`, `shutdown_metadata`.

**Validates: Requirements 5.1**

### Property 11: Snapshot Decimal Serialization

*For any* `Decimal` value in the shutdown snapshot (equity, HWM, position quantities, PnL, capital summaries), the JSON-serialized representation SHALL be a string (via `str(decimal_value)`), never a float.

**Validates: Requirements 5.4**

### Property 12: Snapshot Write Independence

*For any* shutdown snapshot persistence where one of the two writes (audit.sqlite or incident file) fails, the other write SHALL still be attempted.

**Validates: Requirements 5.5**

### Property 13: Invalid Mode Rejection

*For any* string `m` not in `{"pause", "full"}`, calling `initiate(m)` SHALL raise `ValueError` and `shutdown_event.is_set()` SHALL remain `False`.

**Validates: Requirements 1.6**

### Property 14: ShutdownConfig Phase Sum Validation

*For any* combination of `phase1_timeout_seconds`, `phase2_timeout_seconds`, `phase3_timeout_seconds`, `phase4_timeout_seconds`, and `total_budget_seconds` where the phase sum exceeds `total_budget_seconds`, constructing `ShutdownConfig` SHALL raise `ValidationError`.

**Validates: Requirements 13.3, 13.4**

### Property 15: Dual-Process Isolation

*For any* trading mode in `{"live", "paper"}`, the snapshot `trading_mode` field SHALL match `config.ibkr.trading_mode`, and all file paths used during shutdown (state DB, audit DB, incident directory) SHALL be derived from the active config's `storage` section.

**Validates: Requirements 9.1, 9.2**

---

## Testing Strategy

### Dual Testing Approach

- **Property-based tests (Hypothesis)**: Verify universal properties across randomized inputs. Minimum 100 iterations per property test. Each test tagged with `# Feature: graceful-shutdown, Property N: <title>`.
- **Unit tests (pytest)**: Verify specific examples, edge cases, integration flows with mocked boundaries.

### Property-Based Testing Configuration

Library: **Hypothesis** (already in the project's test dependencies).

Each property test:
- Runs a minimum of 100 iterations (`@settings(max_examples=100)`)
- Uses `@given(...)` with appropriate strategies for input generation
- Is tagged with a comment: `# Feature: graceful-shutdown, Property N: <property_text>`

### Key Generators

- **Strategy state dicts**: `st.dictionaries(st.from_regex(r'[a-z][a-z0-9_]{0,10}'), st.sampled_from(["active", "paused", "isolated", "disabled", "flattened"]), min_size=0, max_size=10)`
- **Working order sets**: `st.lists(st.tuples(st.integers(min_value=1, max_value=100000), st.sampled_from([None, 42, 99])))` — (order_id, parent_id) pairs
- **Phase timeout combos**: `st.tuples(st.integers(1, 30), st.integers(1, 30), st.integers(1, 30), st.integers(1, 30), st.integers(1, 120))`
- **Shutdown modes**: `st.sampled_from(["pause", "full"])`
- **Invalid modes**: `st.text(min_size=1).filter(lambda s: s not in {"pause", "full"})`
- **Decimal values**: `st.decimals(min_value=0, max_value=10000000, places=2, allow_nan=False, allow_infinity=False)`

### Test File Structure

```
tests/unit/execution/test_shutdown.py          — ShutdownManager unit + property tests
tests/unit/execution/test_shutdown_config.py   — ShutdownConfig validation property tests
tests/unit/execution/test_execution_shutdown_guard.py — ExecutionManager shutdown guard tests
tests/unit/execution/test_state_snapshot.py    — write_shutdown_snapshot unit tests
tests/integration/execution/test_shutdown_flow.py  — Multi-component shutdown flows (mocked gateway)
tests/integration/execution/test_shutdown_tws.py   — @pytest.mark.requires_tws (deferred)
```

### What MUST Be Mocked vs. Live Connection

| Testable with mocks (develop now) | Needs live connection (test later) |
|---|---|
| Strategy transition filtering logic | Real `cancel_order` → broker confirmation |
| Phase timeout arithmetic and budget enforcement | Real `request_global_cancel` → broker confirmation |
| Snapshot construction and JSON serialization | Real `disconnect` timing with active orders |
| Signal handler idempotency (mock event loop) | TWS restart during shutdown |
| Kill switch preemption (set event mid-phase) | |
| Cancel resilience (mock failures on specific IDs) | |
| ExecutionManager shutdown guard (mock event) | |
| Resume precondition checks (mock gateway state) | |
| ShutdownConfig validation (pure Pydantic) | |
| Snapshot write independence (mock sqlite3.Error) | |

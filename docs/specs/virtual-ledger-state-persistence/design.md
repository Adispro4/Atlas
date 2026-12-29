# Design Document

## Feature 4.5: Virtual Ledger & State Persistence

---

## Overview

Feature 4.5 creates `src/execution/state.py` containing `StatePersistence` — the SQLite persistence adapter beneath the in-memory `VirtualLedger` (built in Feature 4.4). It handles position persistence, trade history, strategy lifecycle state machine, risk events table, session state tracking, rehydration at startup, periodic backups with rotation, and corruption recovery.

`StatePersistence` is injected into `ExecutionManager` as an optional dependency. All writes happen on the asyncio thread — blocking batch operations (`heartbeat`, `backup`) use `asyncio.to_thread()`. The in-memory `VirtualLedger` remains the authority for position state during a live session; SQLite is the durable copy for crash recovery.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Real Code |
|---|---|---|---|---|
| `src/execution/execution.py` :: `VirtualLedger.on_fill()` | `VirtualPosition` (frozen dataclass) | Direct method call return value | `VirtualPosition` with fields: `strategy_name: str`, `symbol: str`, `side: str`, `quantity: Decimal`, `avg_entry_price: Decimal`, `entry_time: datetime`, `last_update_time: datetime`, `perm_id: int \| None`, `unrealized_pnl: Decimal`, `realized_pnl: Decimal` | ✅ Verified at `execution.py` line ~297: `on_fill(*, strategy_name, symbol, fill_qty: Decimal, fill_price: Decimal, perm_id: int, timestamp: datetime) -> VirtualPosition` |
| `src/execution/execution.py` :: `VirtualLedger.get_all_positions()` | `dict[str, dict[str, VirtualPosition]]` | Direct method call | Shallow copy of `_positions` | ✅ Verified at `execution.py` line ~243: returns `{strat: dict(symbols) for strat, symbols in self._positions.items()}` |
| `src/execution/execution.py` :: `ExecutionManager.on_order_status()` | Fill event data: `fill_delta: float`, `fill_price: float`, `strategy_name: str`, `symbol: str`, `perm_id: int`, `action: str` | Called after `self._ledger.on_fill()` returns | Raw floats from event dict, converted to `Decimal` via `to_execution_decimal()` before passing to ledger | ✅ Verified at `execution.py` lines 1280-1298: `fill_qty_decimal = to_execution_decimal(fill_delta)`, action from `event.get("action", "BUY")` |
| `src/execution/execution.py` :: `ExecutionManager._write_risk_event()` | Risk event kwargs | Direct method call (stub replacement) | Keyword args: `strategy_name: str, symbol: str, event_type: str, reason: str, error_code: int \| None = None, gate_number: int \| None = None` | ✅ Verified at `execution.py` lines 512-558: stub with exactly these kwargs |
| `src/core/context.py` :: `LiveContext` | Infrastructure dependencies | Constructor injection | `LiveContext(frozen dataclass)` with `config: SystemConfig`, `state_db_path: Path \| None = None`, `audit_db_path: Path \| None = None`, `notifier: object \| None = None` | ✅ Verified at `context.py`: both fields default to `None` |
| `src/core/precision.py` :: `to_execution_decimal()` | Decimal conversion utility | Direct import | `(value: float \| np.floating, *, quantize: str \| None = None, epsilon: float = 1e-10) -> Decimal`. Raises `PrecisionError` on NaN/Inf. | ✅ Verified at `precision.py` |
| `src/core/config.py` :: `StorageConfig` | Database paths | Via `LiveContext.config.storage` | `live_state_db: str = "./data/live_state.sqlite"`, `audit_db: str = "./data/audit.sqlite"` | ✅ Verified at `config.py`: `StorageConfig` frozen model |
| `src/core/errors.py` :: `IBKR_ERROR_POLICIES` | Error code classification | Direct import | `dict[int, ErrorPolicy]` where `ErrorPolicy` has `severity`, `action`, `alert_level` | ✅ Verified at `errors.py`: 19 codes, codes 201/203 have severity="fatal" and alert_level="CRITICAL" |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/execution/execution.py` :: `ExecutionManager` | Persistence calls after fill | `state_persistence.persist_position()`, `persist_trade()`, `write_risk_event()` | Keyword args matching existing stub | Feature 4.5 wires this |
| Feature 4.6 :: Boot Reconciliation | Session state + positions | `session_state.session_dirty`, `strategy_positions` table, `rehydrate_positions()` | SQLite reads + method calls | PLANNED — not yet implemented |
| Feature 5.1 :: Strategy Dispatcher | Strategy lifecycle state | `get_state()`, `transition_state()`, `register_strategy()` | Method calls returning `str` / `dict[str, str]` | PLANNED — not yet implemented |
| Feature 5.2 :: Capital Allocation | Position data for capital calculations | `get_all_positions()`, `get_position_summary()` | `dict[str, dict[str, VirtualPosition]]` | PLANNED — not yet implemented |
| Feature 5.3 :: Live Drift Monitor | Trade history + realized PnL | `get_trades()`, position realized_pnl via `get_all_positions()` | `list[dict]` with `Decimal` monetary fields | PLANNED — not yet implemented |
| Feature 5.4 :: Kill Switch | Session state + drawdown data | `session_state` table, `get_position_summary()` | SQLite reads | PLANNED — not yet implemented |
| Feature 5.5 :: Graceful Shutdown | Clean shutdown marker | `mark_clean_shutdown()`, `stop_heartbeat()` | Method calls | PLANNED — not yet implemented |
| Feature 6.2 :: Dashboard | All query methods | `get_all_positions()`, `get_trades()`, `get_risk_events()`, `get_all_states()`, `get_position_summary()` | Method calls returning dicts/lists | PLANNED — not yet implemented |
| Feature 2.3 :: Download Safety Gate | Session liveness check | `session_state.session_dirty` + `strategy_positions` query | SQLite reads | Already implemented in download_service.py (reads DB directly) |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `live_state.sqlite` | `strategy_positions` | INSERT OR REPLACE | `persist_position()` on fill + heartbeat |
| `live_state.sqlite` | `strategy_trades` | INSERT (append-only) | `persist_trade()` on fill |
| `live_state.sqlite` | `strategy_state` | INSERT OR UPDATE | `transition_state()`, `register_strategy()` |
| `live_state.sqlite` | `risk_events` | INSERT (append-only) | `write_risk_event()` on gate rejection / IBKR error |
| `live_state.sqlite` | `session_state` | UPSERT (singleton row) | Startup, heartbeat, shutdown |
| `audit.sqlite` | `strategy_transitions` | INSERT (append-only) | Every lifecycle state transition |
| `data/backups/` | `live_state_{mode}_{ts}.sqlite` | File create + rotate | After fill persist + after heartbeat persist |

---

## Architecture

### Files Created

| File | Responsibility |
|---|---|
| `src/execution/state.py` | `StatePersistence` class — all SQLite I/O for `live_state.sqlite` |

### Files Modified

| File | Change |
|---|---|
| `src/core/errors.py` | Add `StateError`, `StateTransitionError`, `StateCorruptionError` to the exception hierarchy and `__all__` |
| `src/core/config.py` | Add `heartbeat_interval_sec: int = 30` and `max_backup_count: int = 5` to `StorageConfig` |
| `src/execution/execution.py` | (1) Add `state_persistence: StatePersistence \| None = None` constructor param to `ExecutionManager`. (2) After `self._ledger.on_fill()` in `on_order_status()`, call `state_persistence.persist_position()` + `persist_trade()`. (3) Replace `_write_risk_event()` stub body with delegation to `state_persistence.write_risk_event()`. (4) Add `VirtualLedger.restore_position()` method. |
| `src/execution/__init__.py` | Add `StatePersistence` to imports and `__all__` |
| `live.py` | Wire `state_db_path` and `audit_db_path` into `LiveContext` construction. Create `StatePersistence` instance with `async with` lifecycle. Pass to `ExecutionManager`. |

### Class Hierarchy

```
StatePersistence (new, standalone)
├── Owns: sqlite3.Connection to live_state.sqlite (persistent)
├── Uses: LiveContext (injected), VirtualLedger (injected for heartbeat/rehydrate)
├── Context manager: __aenter__ / __aexit__
├── No inheritance (composition only)
└── No ABC (single implementation, anti-overengineering §6)

StateError            → Exception (new, in errors.py)
StateTransitionError  → StateError (new, in errors.py)
StateCorruptionError  → StateError (new, in errors.py)
```

---

## Components and Interfaces

### StatePersistence (`src/execution/state.py`)

```python
class StatePersistence:
    """SQLite persistence adapter for live_state.sqlite.

    Manages position persistence, trade history, strategy lifecycle state,
    risk events, session state, periodic backups, and corruption recovery.

    Accessed exclusively from the asyncio thread. No cross-thread sharing.
    """

    def __init__(
        self,
        context: LiveContext,
        ledger: VirtualLedger,
    ) -> None:
        """Initialize StatePersistence from LiveContext.

        Raises StateError if context.state_db_path is None.
        Logs WARNING and disables audit writes if context.audit_db_path is None.

        Does NOT open the database connection — that happens in __aenter__.
        """

    async def __aenter__(self) -> "StatePersistence":
        """Open database, run integrity check + corruption recovery,
        create tables, initialize session state.

        Sequence:
          1. Create parent directories for state_db_path.
          2. Open sqlite3.Connection.
          3. Set PRAGMA journal_mode=WAL, synchronous=NORMAL.
          4. Run PRAGMA integrity_check (Req 9).
          5. If corrupt: attempt backup restoration (Req 9 AC3-4).
          6. Create all 5 tables via CREATE TABLE IF NOT EXISTS.
          7. Upsert session_state singleton row (session_dirty=1).

        Raises StateError on connection failure.
        Raises StateCorruptionError if corrupt + no valid backup.
        """

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object | None,
    ) -> None:
        """Close the persistent connection. Does NOT mark clean shutdown
        (that is done explicitly via mark_clean_shutdown before __aexit__).
        """

    # ── Position Persistence ─────────────────────────────────────────

    def persist_position(self, position: VirtualPosition) -> None:
        """Write a VirtualPosition to strategy_positions via INSERT OR REPLACE.

        Converts Decimal fields to float at the write boundary.
        Stores timestamps as ISO 8601 UTC TEXT.
        Synchronous — called from asyncio thread.

        Raises sqlite3.Error only (caught by caller). Does NOT catch
        broader exceptions.
        """

    def persist_trade(
        self,
        *,
        strategy_name: str,
        symbol: str,
        trade_time: datetime,
        side: str,
        quantity: Decimal,
        fill_price: Decimal,
        perm_id: int,
        commission: Decimal = Decimal("0"),
        realized_pnl_delta: Decimal = Decimal("0"),
    ) -> None:
        """Insert a trade record into strategy_trades.

        quantity is unsigned absolute value (sign captured by side column).
        Synchronous — called from asyncio thread.
        """

    def persist_fill(
        self,
        position: VirtualPosition,
        *,
        trade_time: datetime,
        side: str,
        fill_qty: Decimal,
        fill_price: Decimal,
        perm_id: int,
        commission: Decimal = Decimal("0"),
        realized_pnl_delta: Decimal = Decimal("0"),
    ) -> None:
        """Atomic persist of position update + trade insert in a single transaction.

        This is the primary entry point called by ExecutionManager after on_fill().
        Commits both or rolls back both.
        Also triggers a backup after commit.
        """

    # ── Heartbeat ────────────────────────────────────────────────────

    async def start_heartbeat(self) -> None:
        """Start the periodic heartbeat timer as an asyncio task.

        The timer runs at the configured interval (default 30s).
        Each heartbeat:
          1. Flushes all in-memory positions to SQLite via asyncio.to_thread().
          2. Updates session_state.last_heartbeat_time + active_strategy_count.
          3. Triggers a backup.
        """

    async def stop_heartbeat(self) -> None:
        """Cancel the heartbeat timer and run one final flush.

        Safe to call even if the timer was never started.
        """

    # ── Rehydration ──────────────────────────────────────────────────

    def rehydrate_positions(self, ledger: VirtualLedger) -> int:
        """Load persisted positions into the in-memory VirtualLedger.

        Reads all rows from strategy_positions where ABS(quantity) > 0.
        Converts monetary REAL columns to Decimal via to_execution_decimal.
        Sets unrealized_pnl to Decimal("0") for all loaded positions.
        Calls ledger.restore_position() for each valid row.

        Returns the count of positions loaded.

        Raises StateError on database read failure.
        Logs WARNING and skips rows where to_execution_decimal raises PrecisionError.
        """

    # ── Strategy Lifecycle State Machine ─────────────────────────────

    def register_strategy(
        self,
        strategy_name: str,
        initial_state: str = "discovered",
    ) -> None:
        """Register a new strategy in the strategy_state table.

        Idempotent: if strategy_name already exists, leaves the row unchanged.
        """

    def transition_state(
        self,
        strategy_name: str,
        to_state: str,
        *,
        reason: str = "",
    ) -> None:
        """Transition a strategy to a new lifecycle state.

        Validates the transition against the allowed transitions table.
        Atomically updates strategy_state in live_state.sqlite.
        Best-effort inserts a transition record into audit.sqlite.

        Raises StateTransitionError if the transition is invalid.
        Raises KeyError if strategy_name is not registered.
        """

    def get_state(self, strategy_name: str) -> str:
        """Return the current lifecycle state of a strategy.

        Raises KeyError if strategy_name is not in the strategy_state table.
        """

    def get_all_states(self) -> dict[str, str]:
        """Return {strategy_name: current_state} for all registered strategies."""

    # ── Risk Events ──────────────────────────────────────────────────

    def write_risk_event(
        self,
        *,
        strategy_name: str,
        symbol: str,
        event_type: str,
        reason: str,
        error_code: int | None = None,
        gate_number: int | None = None,
    ) -> None:
        """Insert a risk event row into the risk_events table.

        Validates event_type is in {"risk_gate_rejection", "ibkr_rejection"}.
        Derives severity internally: IBKR codes 201/203 → "CRITICAL",
        all others → "WARNING".
        Truncates reason to 500 characters.

        On sqlite3.Error: logs WARNING, does NOT raise.
        On ValueError (bad event_type): raises to caller.
        """

    # ── Session State ────────────────────────────────────────────────

    def mark_clean_shutdown(self) -> None:
        """Set session_dirty=0 and update last_heartbeat_time.

        Called by Feature 5.5 (Graceful Shutdown) as the final persistence
        operation before process exit.
        """

    # ── Backup & Recovery ────────────────────────────────────────────

    def create_backup(self) -> None:
        """Create a full SQLite backup via conn.backup().

        Backup filename: live_state_{mode}_{YYYYMMDD_HHMMSS}.sqlite
        Skips if a backup was already created in the same UTC second.
        Rotates old backups to maintain max_backup_count per mode.

        Synchronous — called via asyncio.to_thread() by heartbeat/fill paths.
        On failure: logs WARNING, does NOT raise.
        """

    # ── Query Interface ──────────────────────────────────────────────

    def get_all_positions(self) -> dict[str, dict[str, VirtualPosition]]:
        """Return all persisted positions grouped by strategy then symbol.

        Monetary REAL columns converted to Decimal via to_execution_decimal.
        """

    def get_positions_by_symbol(self, symbol: str) -> list[VirtualPosition]:
        """Return all positions across all strategies for a given symbol.

        Returns empty list if no positions exist for the symbol.
        """

    def get_position_summary(self) -> dict[str, object]:
        """Return aggregate statistics: position_count, strategy_count,
        total_notional (always None until Feature 5.4), per_strategy_realized_pnl.
        """

    def get_trades(
        self,
        strategy_name: str | None = None,
        symbol: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """Return recent trades filtered by optional strategy/symbol.

        Ordered by trade_time DESC. Capped at limit (1 ≤ limit ≤ 10000).
        Monetary REAL columns converted to Decimal via to_execution_decimal.
        """

    def get_risk_events(
        self,
        strategy_name: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """Return recent risk events filtered by optional strategy.

        Ordered by timestamp DESC. Capped at limit (1 ≤ limit ≤ 10000).
        """
```

### VirtualLedger.restore_position() (added to `src/execution/execution.py`)

```python
class VirtualLedger:
    # ... existing methods ...

    def restore_position(self, position: VirtualPosition) -> None:
        """Inject a persisted position into the in-memory ledger.

        Used exclusively by StatePersistence.rehydrate_positions() during
        startup. Creates a synthetic FIFO lot with price=avg_entry_price
        and remaining=abs(quantity) so subsequent on_fill() calls compute
        correct cost basis.

        Does NOT trigger any persistence (this IS the rehydration path).
        """
```

### New Exception Classes (added to `src/core/errors.py`)

```python
class StateError(Exception):
    """Raised for state persistence failures (DB open, read, write)."""
    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)

class StateTransitionError(StateError):
    """Raised when a strategy lifecycle transition is invalid."""
    def __init__(self, message: str) -> None:
        super().__init__(message)

class StateCorruptionError(StateError):
    """Raised when live_state.sqlite is corrupt and no valid backup exists."""
    def __init__(self, message: str) -> None:
        super().__init__(message)
```

---

## Thread Boundary Compliance

| Check | Status | Justification |
|---|---|---|
| Janus Inbound / Direct Outbound | N/A | Feature 4.5 does not interact with the ibapi thread or janus queue. All access is from the asyncio thread. |
| Cross-thread connection sharing | ✅ COMPLIANT | `StatePersistence` uses a single persistent `sqlite3.Connection` accessed exclusively from the asyncio thread. No `threading.Lock` needed. |
| `asyncio.to_thread()` for blocking I/O | ✅ COMPLIANT | Heartbeat batch persist and backup operations use `asyncio.to_thread()` to avoid blocking the event loop (Req 3 AC3, Req 8 AC2). |
| Serialization of `to_thread()` calls | ✅ COMPLIANT | The asyncio event loop naturally serializes `to_thread()` calls — only one is in flight at a time because the heartbeat awaits completion before the next iteration. Fill-triggered persists are synchronous (fast, within 5ms budget). |
| No shared mutable state between threads | ✅ COMPLIANT | `StatePersistence` and `VirtualLedger` are both accessed only from the asyncio thread. The ibapi thread pushes events to janus; by the time `ExecutionManager.on_order_status()` runs, we are already in the asyncio thread. |

---

## Data Models

### 6.1. `live_state.sqlite` — strategy_positions

```sql
CREATE TABLE IF NOT EXISTS strategy_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity REAL NOT NULL,
    avg_entry_price REAL NOT NULL,
    entry_time TEXT NOT NULL,
    last_update_time TEXT NOT NULL,
    perm_id INTEGER,
    unrealized_pnl REAL NOT NULL DEFAULT 0.0,
    realized_pnl REAL NOT NULL DEFAULT 0.0,
    UNIQUE(strategy_name, symbol)
);
```

### 6.2. `live_state.sqlite` — strategy_trades

```sql
CREATE TABLE IF NOT EXISTS strategy_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    trade_time TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity REAL NOT NULL,
    fill_price REAL NOT NULL,
    perm_id INTEGER NOT NULL,
    commission REAL NOT NULL DEFAULT 0.0,
    realized_pnl_delta REAL NOT NULL DEFAULT 0.0
);
```

### 6.3. `live_state.sqlite` — strategy_state

```sql
CREATE TABLE IF NOT EXISTS strategy_state (
    strategy_name TEXT PRIMARY KEY,
    current_state TEXT NOT NULL,
    previous_state TEXT,
    transition_reason TEXT,
    last_transition_at TEXT NOT NULL,
    isolation_count INTEGER NOT NULL DEFAULT 0,
    activated_at TEXT
);
```

### 6.4. `live_state.sqlite` — risk_events

```sql
CREATE TABLE IF NOT EXISTS risk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    event_type TEXT NOT NULL,
    gate_number INTEGER,
    error_code INTEGER,
    reason TEXT NOT NULL,
    severity TEXT NOT NULL
);
```

### 6.5. `live_state.sqlite` — session_state

```sql
CREATE TABLE IF NOT EXISTS session_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    session_dirty INTEGER NOT NULL,
    process_start_time TEXT NOT NULL,
    last_heartbeat_time TEXT NOT NULL,
    trading_mode TEXT NOT NULL,
    active_strategy_count INTEGER NOT NULL DEFAULT 0
);
```

### 6.6. `audit.sqlite` — strategy_transitions

```sql
CREATE TABLE IF NOT EXISTS strategy_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    reason TEXT,
    timestamp TEXT NOT NULL
);
```

---

## Configuration Schema

### New fields on `StorageConfig` (in `src/core/config.py`)

```python
class StorageConfig(BaseModel):
    model_config = {"frozen": True}

    # ... existing fields ...
    heartbeat_interval_sec: int = Field(default=30, ge=5, le=300)
    max_backup_count: int = Field(default=5, ge=1)
```

These fields use Pydantic's `Field(ge=..., le=...)` validators to enforce the ranges specified in Req 3 AC1 (heartbeat 5-300s) and Req 8 AC4 (backup count ≥ 1). A `ConfigurationError` propagates at startup if either is out of range.

No new config section is needed — these fields naturally belong on `StorageConfig` since they govern storage infrastructure behavior.

---

## Error Handling

| Error Source | Error Type | Classification | Recovery Action |
|---|---|---|---|
| `StatePersistence.__aenter__()` — cannot open DB | `sqlite3.OperationalError`, `OSError` | Fatal | Log CRITICAL `[ORDER.MGMT]`, raise `StateError` → process refuses to start |
| `StatePersistence.__aenter__()` — integrity check fails, no valid backup | `StateCorruptionError` | Fatal | Log CRITICAL, write incident journal, raise → process halts |
| `StatePersistence.__aenter__()` — integrity check fails, backup restored | Recovery | Recovered | Log WARNING with restored backup filename, continue init |
| `persist_fill()` — SQLite write fails | `sqlite3.Error` | Non-fatal (position) | Log CRITICAL `[ORDER.MGMT]`. In-memory ledger retains correct state. Next heartbeat retries. |
| `persist_fill()` — non-SQLite error | `TypeError`, etc. | Fatal (bug) | Propagate normally — not caught by persistence layer |
| Heartbeat persist — single failure | `sqlite3.Error` | Transient | Log WARNING, timer continues. Reset on next success. |
| Heartbeat persist — 3 consecutive failures | `sqlite3.Error` ×3 | Degraded | Log CRITICAL — crash recovery data may be stale. Timer still continues. |
| `transition_state()` — invalid transition | `StateTransitionError` | Caller error | Raise to caller. No DB mutation. |
| `transition_state()` — audit write fails | `Exception` (any) | Non-critical | Log WARNING (bare except on audit block ONLY), live_state transition already committed. |
| `write_risk_event()` — invalid event_type | `ValueError` | Caller error | Raise to caller. |
| `write_risk_event()` — SQLite write fails | `sqlite3.Error` | Non-critical | Log WARNING, do NOT raise. Order rejection flow continues. |
| `rehydrate_positions()` — DB read fails | `sqlite3.Error` | Fatal | Raise `StateError` — process cannot start without position state. |
| `rehydrate_positions()` — `PrecisionError` on a row | `PrecisionError` | Degraded | Log WARNING with strategy/symbol/column, skip row, continue. |
| `create_backup()` — disk full / permission | `OSError` | Non-critical | Log WARNING. Trading continues. Retry on next trigger. |
| `create_backup()` — old file can't be deleted | `OSError` | Non-critical | Log WARNING. Retry cleanup on next backup cycle. |
| Session state upsert at startup fails | `sqlite3.Error` | Fatal | Log CRITICAL, write incident, `sys.exit(1)`. |
| `get_state()` — unknown strategy | `KeyError` | Caller error | Raise to caller. |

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
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications (no PagerDuty, no Opsgenie, no multi-channel orchestration)
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY — `StatePersistence` is a concrete class, no ABC
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY
- [x] No generic middleware chains — explicit, named function calls only
- [x] No event bus abstractions — direct asyncio.Queue fan-out only
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — ibapi is the sole broker interface

---

## Test Boundary Design

### External Dependencies

`StatePersistence` has no external service dependencies. It interacts only with SQLite (local filesystem) and in-memory Python objects. No TWS connection, no network I/O, no janus queue.

### Test Tier Classification

| Tier | Scope | Marker |
|---|---|---|
| **Unit** | All `StatePersistence` methods, `VirtualLedger.restore_position()`, exception classes, config validation | None (default pytest) |
| **Integration (mocked boundary)** | Multi-component: `ExecutionManager` + `StatePersistence` fill flow, heartbeat timer lifecycle | None (default pytest) |
| **Integration (live connection)** | None — no external dependency | N/A |

### Test Infrastructure

- All tests use `tmp_path` fixtures for SQLite databases — no test writes to the project's `data/` directory.
- `VirtualLedger` instances are created fresh per test (no mocking needed — it's a simple in-memory class).
- `LiveContext` is constructed with mock fields: `config` from a minimal `SystemConfig`, `state_db_path` and `audit_db_path` pointing to `tmp_path` locations.
- No `@pytest.mark.requires_tws` tests — this feature is fully testable offline.

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Closed Bars Only | N/A | Feature 4.5 does not consume or produce market data bars. Persistence operates on fill events and position snapshots. |
| ☐ 1-Minute Atomic Baseline | N/A | No bar interval processing in this feature. |
| ☐ UTC Normalization | ✅ PASS | All timestamps stored as ISO 8601 UTC TEXT: `datetime.now(UTC).isoformat()`. Rehydration preserves original UTC timestamps from fills. `entry_time`, `last_update_time`, `trade_time`, `last_transition_at`, `process_start_time`, `last_heartbeat_time` — all UTC. |
| ☐ Contiguous Index | N/A | No DataFrame index management in this feature. |
| ☐ Parquet Filename Metadata | N/A | No Parquet I/O in this feature. |
| ☐ Cross-Timeframe Verification | N/A | No timeframe aggregation in this feature. |
| ☐ Staleness Guard | N/A | No market data feed monitoring in this feature. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | N/A | Feature 4.5 does not cross the thread boundary. All operations are asyncio-thread-only. |
| ☐ 3-Policy Order Lifecycle | N/A | Feature 4.5 does not construct or submit orders. |
| ☐ GTC Bracket Children | N/A | Feature 4.5 does not construct bracket orders. |
| ☐ 10-Gate Risk Matrix | N/A | Feature 4.5 does not evaluate risk gates. (It stores risk gate rejections in `risk_events` table but does not evaluate them.) |
| ☐ Signal Freshness Windows | N/A | Feature 4.5 does not process signals. |
| ☐ No-Fly Zone (Close) | N/A | Feature 4.5 does not evaluate no-fly zones. |
| ☐ Daily Strategy Wake | N/A | Feature 4.5 does not dispatch strategies. |
| ☐ Write-Ahead Order Audit | N/A | Feature 4.5 does not submit orders. (The existing write-ahead audit in `ExecutionManager` is unmodified.) |
| ☐ PermId Tracking | ✅ PASS | `strategy_positions.perm_id` and `strategy_trades.perm_id` store the IBKR permanent order ID from fill callbacks. Rehydration preserves `perm_id` for Feature 4.6 reconciliation. |
| ☐ Decimal Money Path | ✅ PASS | All monetary fields use `decimal.Decimal` in memory. Written to SQLite as `REAL` via `float()` at the write boundary. Read back via `to_execution_decimal()` at the read boundary. No `float` arithmetic in the money path. |

---

## Forward-Compatibility Check (§9a)

| Later Feature | Depends On 4.5 | How This Design Accommodates |
|---|---|---|
| **4.6 Boot Reconciliation** | Session state dirty flag, persisted positions, `rehydrate_positions()` | `session_state` table with `session_dirty` column enables Feature 4.6 to distinguish clean vs crash shutdown. `rehydrate_positions()` provides the exact API Feature 4.6 needs. `get_positions_by_symbol()` supports the reconciliation formula `sum(virtual_qty per strategy) == physical_qty`. |
| **5.1 Strategy Dispatcher** | Strategy lifecycle state machine, `register_strategy()`, `get_state()`, `transition_state()` | Full lifecycle state machine with `discovered → validated → backtested → promoted → active → paused/isolated/disabled/flattened` transitions. `register_strategy()` for strategy discovery. `get_state()` for activation checks. |
| **5.2 Capital Allocation** | Position data for capital calculations | `get_all_positions()` returns `dict[str, dict[str, VirtualPosition]]` with `Decimal` quantities and prices. `get_position_summary()` provides `per_strategy_realized_pnl: dict[str, Decimal]` for allocation computations. |
| **5.3 Live Drift Monitor** | Trade history, realized PnL | `get_trades()` returns trade history with `Decimal` monetary fields. Position `realized_pnl` is cumulative per strategy+symbol. |
| **5.4 Kill Switch** | Session state, aggregate PnL for drawdown monitoring | `get_position_summary()` provides aggregate position data. `session_state` table provides liveness tracking. Kill switch can read `session_dirty` to decide escalation. |
| **5.5 Graceful Shutdown** | `mark_clean_shutdown()`, `stop_heartbeat()` | Both methods exist with exact semantics Feature 5.5 needs. `stop_heartbeat()` runs a final flush before stopping. `mark_clean_shutdown()` sets `session_dirty=0`. |
| **6.2 Dashboard** | All query methods | `get_all_positions()`, `get_trades()`, `get_risk_events()`, `get_all_states()`, `get_position_summary()` provide all data the dashboard needs. All return standard Python dicts/lists serializable to JSON. |
| **8.2 Universe Live Execution** | Virtual ledger supports multiple symbols per strategy | `strategy_positions` uses `UNIQUE(strategy_name, symbol)` — supports N symbols per strategy with no schema change. `restore_position()` handles multiple positions per strategy. |

---

## Backup Priority via Natural Serialization

Req 8 AC7 requires backup operations to be lower priority than fill-triggered and heartbeat persists. The design achieves this without explicit priority queuing:

1. **Fill-triggered persist**: `persist_fill()` is synchronous (direct `conn.execute()` + `conn.commit()`, no `to_thread()`). It completes within the 5ms budget. The backup that follows is also synchronous within the same call — it runs after the persist completes.

2. **Heartbeat persist**: The heartbeat loop runs `_heartbeat_batch_persist()` via `asyncio.to_thread()`, which writes all positions, updates session state, then calls `create_backup()` — all within the same `to_thread()` invocation. Since `await asyncio.to_thread()` is sequential within the heartbeat loop, the next heartbeat cannot start until the current one (persist + backup) finishes.

3. **Serialization**: The asyncio event loop ensures only one `to_thread()` call is active at a time per `await` point. A fill-triggered persist (synchronous, fast) can interleave with a heartbeat `to_thread()` only at `await` boundaries. Since the fill persist is synchronous and runs on the asyncio thread directly, it cannot overlap with a `to_thread()` call that is currently occupying the worker thread — but it can run while the asyncio thread is idle (between `await` points). This naturally prioritizes fill persists over the slower heartbeat+backup batch.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Decimal Storage Round-Trip Precision

*For any* `decimal.Decimal` value representing a reasonable trading price or position quantity (within the range [1e-8, 1e12]), converting to `float` for SQLite storage and then converting back via `to_execution_decimal()` SHALL produce a value equal to the original when both are rendered via `str()`.

**Validates: Requirements 2.2, 4.2, 10.6**

### Property 2: Position Persistence Round-Trip

*For any* valid `VirtualPosition` with non-zero quantity, persisting it to `strategy_positions` via `persist_position()` and then reading it back via `get_all_positions()` SHALL produce a `VirtualPosition` whose `strategy_name`, `symbol`, `side`, `perm_id`, `entry_time`, and `last_update_time` are identical, and whose monetary fields (`quantity`, `avg_entry_price`, `unrealized_pnl`, `realized_pnl`) are equal when compared via their `str()` representations.

**Validates: Requirements 2.1, 10.1**

### Property 3: Atomic Fill Persistence

*For any* fill event, calling `persist_fill()` SHALL either commit both a `strategy_positions` update AND a `strategy_trades` insert in a single transaction, or commit neither. The trade count SHALL increase by exactly 1 on each successful `persist_fill()` call.

**Validates: Requirements 2.3, 2.4, 2.5**

### Property 4: Trade History Append-Only

*For any* sequence of N calls to `persist_fill()`, the `strategy_trades` table SHALL contain exactly N rows, each with a unique auto-incrementing `id`. No public method on `StatePersistence` SHALL delete or modify existing `strategy_trades` rows.

**Validates: Requirements 2.5, 6.4**

### Property 5: Rehydration Round-Trip with Unrealized PnL Reset

*For any* set of persisted `VirtualPosition` rows with non-zero quantity, calling `rehydrate_positions()` into a fresh `VirtualLedger` SHALL produce positions that match the persisted data in all fields except `unrealized_pnl`, which SHALL always be `Decimal("0")` regardless of the persisted value.

**Validates: Requirements 4.1, 4.3, 4.4**

### Property 6: FIFO Lot Reconstruction on Rehydration

*For any* rehydrated position with non-zero quantity, the `VirtualLedger`'s internal FIFO lot deque for that strategy+symbol SHALL contain exactly one synthetic lot with `price == avg_entry_price` and `remaining == abs(quantity)`.

**Validates: Requirement 4.5**

### Property 7: State Machine Transition Validity

*For any* `(from_state, to_state)` pair drawn from the full set of lifecycle states, `transition_state()` SHALL succeed if and only if the pair appears in the allowed transitions table. All other pairs SHALL raise `StateTransitionError` with no database mutation.

**Validates: Requirements 5.2, 5.3, 5.9**

### Property 8: Dual-Write on Transition

*For any* valid lifecycle state transition, the `strategy_state` row in `live_state.sqlite` SHALL reflect the new `current_state` AND `strategy_transitions` in `audit.sqlite` SHALL contain a corresponding row with matching `from_state`, `to_state`, `reason`, and `timestamp`.

**Validates: Requirements 5.4, 11.1**

### Property 9: Isolation Counter Auto-Disable at Three

*For any* strategy, after exactly 3 transitions to `isolated` within a single process lifetime, the strategy's state SHALL be `disabled` with `transition_reason == "max_isolation_count_reached"` and `isolation_count == 3`. The audit table SHALL contain both the third `isolated` transition and the subsequent auto-`disabled` transition.

**Validates: Requirement 5.5**

### Property 10: First Activation Timestamp Immutability

*For any* strategy that transitions to `active` N times (N ≥ 1), the `activated_at` column SHALL equal the UTC timestamp of the first `active` transition and SHALL NOT change on subsequent re-activations.

**Validates: Requirement 5.6**

### Property 11: Strategy Registration Idempotence

*For any* strategy name, calling `register_strategy()` twice with the same name SHALL leave the `strategy_state` row identical to its state after the first call. No error SHALL be raised on the duplicate.

**Validates: Requirement 5.8**

### Property 12: Risk Event Type Validation

*For any* string value of `event_type`, `write_risk_event()` SHALL succeed without error if and only if `event_type` is in `{"risk_gate_rejection", "ibkr_rejection"}`. All other values SHALL raise `ValueError`.

**Validates: Requirement 6.2**

### Property 13: Session State Singleton Invariant

*For any* sequence of session state operations (startup upsert, heartbeat updates, clean shutdown), the `session_state` table SHALL contain exactly one row with `id == 1`.

**Validates: Requirement 7.1**

### Property 14: Backup Produces Standalone Valid SQLite

*For any* database state, calling `create_backup()` SHALL produce a file that is independently openable via `sqlite3.connect()` and passes `PRAGMA integrity_check` returning `"ok"`.

**Validates: Requirements 8.1, 8.6**

### Property 15: Backup Rotation Maintains Maximum Count

*For any* sequence of N successful backups with `max_backup_count == M`, the number of backup files matching the current trading mode prefix SHALL never exceed M after rotation completes.

**Validates: Requirement 8.4**

### Property 16: Table Creation Idempotence

*For any* valid `state_db_path`, initializing `StatePersistence` twice against the same database SHALL produce identical table schemas. No data loss, no duplicate tables, no errors.

**Validates: Requirement 1.4**

### Property 17: Heartbeat Interval Config Validation

*For any* integer value of `heartbeat_interval_sec`, the `StorageConfig` model SHALL accept the value if and only if it is in the range [5, 300]. Values outside this range SHALL raise a Pydantic validation error at startup.

**Validates: Requirement 3.1**

### Property 18: Heartbeat Batch Persist Atomicity

*For any* set of N in-memory positions (1 ≤ N ≤ 100), a heartbeat persist SHALL write exactly N rows to `strategy_positions` within a single SQLite transaction — all committed atomically.

**Validates: Requirement 3.2**

### Property 19: Trade Query Filtering and Ordering

*For any* set of trades belonging to multiple strategies and symbols, `get_trades(strategy_name=X)` SHALL return only trades where `strategy_name == X`, ordered by `trade_time` descending, with result count not exceeding `limit`.

**Validates: Requirement 10.4**

### Property 20: Risk Events Append-Only

*For any* sequence of N calls to `write_risk_event()`, the `risk_events` table SHALL contain exactly N rows. No public method on `StatePersistence` SHALL delete or modify existing `risk_events` rows.

**Validates: Requirement 6.4**

---

## Testing Strategy

### Dual Testing Approach

- **Unit tests**: Verify specific examples, edge cases, and error conditions (tmp_path SQLite fixtures, no mocks needed for the DB).
- **Property tests**: Verify universal properties across generated inputs using `hypothesis` (minimum 100 iterations per property).

### Property-Based Testing Configuration

- Library: `hypothesis` (already a project dependency).
- Minimum iterations: 100 per property test.
- Tag format: `Feature: virtual-ledger-state-persistence, Property {N}: {text}`

### Test Organization

```
tests/unit/execution/
├── test_state.py                    # Unit tests for StatePersistence
├── test_state_properties.py         # Property-based tests (20 properties)
├── test_state_lifecycle.py          # Strategy state machine unit tests
├── test_state_backup.py             # Backup/rotation/corruption unit tests
├── test_state_integration.py        # ExecutionManager + StatePersistence flow
└── test_execution.py                # (existing) — updated for new constructor param
```

### Coverage Target

`src/execution/state.py` is part of the Live Order Path critical path. **Target: 100% line coverage** via `pytest-cov --cov-fail-under=100` per `tech_constraints.md` §5.

### Key Test Scenarios Beyond Properties

- EC-1: First launch (empty database) — all tables created, rehydration loads zero.
- EC-2: Crash between fill and persist — in-memory ledger has state, SQLite is stale.
- EC-3: Corrupt database at startup — integrity check fails, backup restoration attempted.
- EC-5: Strategy not in state table — `get_state()` raises `KeyError`.
- EC-8: Heartbeat timer cancelled during shutdown — final flush runs.
- EC-9: 100 positions batch persist — within 50ms budget.
- EC-11: Invalid state transition — `StateTransitionError` raised, no DB mutation.
- EC-12: 3rd isolation → auto-disable — two audit records produced.
- EC-13: `audit.sqlite` unavailable — transition succeeds in `live_state.sqlite`.
- EC-15: Decimal storage round-trip precision for trading prices.

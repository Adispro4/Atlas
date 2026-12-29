# Design Document — Feature 4.2: Order ID Dispenser & Rate Limiter

## Overview

This feature delivers two infrastructure components for the live trading path:

1. **OrderIdDispenser** (`src/gateway/order_ids.py`) — A thread-safe, monotonically increasing order ID allocator with SQLite persistence and TWS seeding. It is the sole source of order IDs in the system. It follows the same `threading.Lock` pattern as the existing `RequestIdDispenser` in `src/core/request_ids.py`, adding SQLite crash recovery, TWS self-healing seed via `max(persisted + 1, TWS_nextValidId)`, and multi-ID atomic allocation for bracket orders.

2. **AsyncTokenBucketRateLimiter** (`src/gateway/rate_limiter.py`) — An async token-bucket rate limiter enforcing the IBKR 50 msg/sec outbound message cap. It implements the `RateLimiterProtocol` already defined in `src/gateway/gateway.py` and is injected into `IBKRGateway` via the existing `rate_limiter` constructor parameter. All gateway outbound wrappers (`place_order`, `cancel_order`, `request_market_data`, etc.) already call `await self._acquire_rate_limit()`, so the limiter is a drop-in.

Both components live in `src/gateway/` and are consumed by the Execution Manager (Feature 4.4), Boot Reconciliation (Feature 4.6), and all subsequent live execution features.

### Key Design Decisions

| Decision | Choice | Rationale |
|----------|--------|-----------|
| Lock/persist boundary | Persist OUTSIDE the lock | Lock held ~microseconds for counter increment. SQLite write after lock release, before return to caller. Self-healing seed covers crash-between-lock-and-persist on restart. |
| Priority queue structure | Raw `heapq` with `(-priority, sequence, Future)` | Negation gives highest-priority-first from min-heap. Sequence counter breaks ties for FIFO within equal priority. Fine-grained control for cancellation cleanup and warning hysteresis. |
| Token refill clock | `time.monotonic()` | Simple, portable, not affected by NTP. No event loop reference needed. |
| New config keys | None | Rate limiter reads `config.ibkr.outbound_msg_rate_limit` (already exists, default 50). Queue depth threshold is a constructor parameter (default 25). Per-strategy priority is a Feature 4.4 config concern. |

---

## Architecture

### Component Placement

```
src/gateway/
├── __init__.py          # Add OrderIdDispenser, AsyncTokenBucketRateLimiter to __all__
├── gateway.py           # Existing — already consumes RateLimiterProtocol
├── order_ids.py         # NEW — OrderIdDispenser class
└── rate_limiter.py      # NEW — AsyncTokenBucketRateLimiter class

src/core/
├── context.py           # MODIFIED — add order_id_dispenser + rate_limiter fields

live.py                  # MODIFIED — boot sequence creates and wires both components
```

### Dependency DAG

```
src/core/config.py (SystemConfig)
         │
         ▼
src/gateway/order_ids.py ────────► sqlite3 (stdlib)
         │                          threading (stdlib)
         │                          pathlib (stdlib)
         │                          logging (stdlib)
         │
src/gateway/rate_limiter.py ─────► asyncio (stdlib)
         │                          heapq (stdlib)
         │                          time (stdlib)
         │                          logging (stdlib)
         │
         ▼
src/gateway/__init__.py (re-exports both)
         │
         ▼
src/core/context.py (TYPE_CHECKING-guarded import only)
         │
         ▼
live.py (runtime construction + wiring)
```

No new external dependencies. Both modules use stdlib only.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/gateway/gateway.py` → `nextValidId()` callback | Next valid order ID from TWS | `self._next_valid_order_id` attribute set in callback, then pushed as `{"type": "next_valid_id", "order_id": int}` event to janus | `int` | ✅ Verified: gateway.py nextValidId() sets self._next_valid_order_id = orderId and pushes event with "order_id": orderId |
| `src/core/config.py` → `IBKRConfig` | `outbound_msg_rate_limit` (int, default 50, ge=1) | Constructor injection via `SystemConfig.ibkr.outbound_msg_rate_limit` | `int` | ✅ Verified: IBKRConfig.outbound_msg_rate_limit: int = Field(default=50, ge=1) |
| `src/core/config.py` → `StorageConfig` | `live_state_db` path for SQLite persistence | Constructor injection via `SystemConfig.storage.live_state_db` | `str` (resolved to `pathlib.Path` by caller) | ✅ Verified: StorageConfig.live_state_db: str = "./data/live_state.sqlite" |
| `src/gateway/gateway.py` → `RateLimiterProtocol` | Protocol definition for rate limiter interface | Defined as `@runtime_checkable class RateLimiterProtocol(Protocol)` | `async def acquire(self) -> None` | ✅ Verified: @runtime_checkable Protocol with async def acquire(self) -> None |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/gateway/gateway.py` → `IBKRGateway.__init__()` | `AsyncTokenBucketRateLimiter` instance | Constructor parameter `rate_limiter: RateLimiterProtocol \| None` | Satisfies `RateLimiterProtocol` | ✅ Already wired — `_acquire_rate_limit()` called in all 8 outbound wrappers |
| `src/core/context.py` → `LiveContext` | Both component instances | New fields `order_id_dispenser` and `rate_limiter` on frozen dataclass | `OrderIdDispenser \| None`, `RateLimiterProtocol \| None` | MODIFIED — fields added by this feature |
| `src/execution/execution.py` (Feature 4.4) | `OrderIdDispenser.allocate(count=3)` for brackets, `allocate(count=1)` for singles | Method call via `context.order_id_dispenser.allocate(count=N)` | `tuple[int, ...]` | PLANNED — not yet implemented |
| `src/execution/execution.py` (Feature 4.4) | `rate_limiter.acquire(priority=N)` | Method call via `context.rate_limiter.acquire(priority=N)` | `async def acquire(*, priority: int = 0) -> None` | PLANNED — not yet implemented |
| Boot Reconciliation (Feature 4.6) | `OrderIdDispenser.seed(next_valid_id)` | Method call after reconnection | `seed(next_valid_id: int) -> None` | PLANNED — not yet implemented |
| `live.py` | Both component instances | Runtime construction in `_run_gateway()`, passed to `LiveContext` | See boot sequence below | MODIFIED — boot sequence extended |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `live_state.sqlite` | `order_id_state` (single row) | UPSERT (INSERT OR REPLACE) | Every `OrderIdDispenser.allocate()` call |

---

## Components and Interfaces

### 1. OrderIdDispenser — `src/gateway/order_ids.py`

```python
"""Centralized order ID allocator with SQLite persistence and TWS seeding.

Thread-safe monotonically increasing counter. Sole source of order IDs.
Persists to SQLite after every allocation for crash recovery.

Dependency constraints (architecture.md §4):
  - src/gateway/ MUST NOT import from src/backtest/ or src/execution/.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path


__all__: list[str] = ["OrderIdDispenser"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}


class OrderIdDispenser:
    """Thread-safe, monotonically increasing order ID allocator.

    A single instance MUST be shared across all modules that submit
    orders to TWS. IDs are never reused within or across process
    lifetimes.

    # threading.Lock acceptable here: protects atomic counter,
    # not application state (see tech.md §2 exception)

    Parameters
    ----------
    db_path
        Path to the SQLite database for persistence (e.g.,
        ``Path("./data/live_state.sqlite")``). Supports dual-process
        isolation (live vs paper) per architecture.md §1.
    start_id
        Initial seed value. Must be >= 1.

    Raises
    ------
    ValueError
        If ``start_id < 1``.
    """

    # Table name is a class constant, not user input. f-string interpolation
    # for identifiers is safe here. Value parameters use ? placeholders (Req 3 AC-9).
    _TABLE_NAME: str = "order_id_state"

    def __init__(self, db_path: Path, start_id: int = 1) -> None:
        if start_id < 1:
            msg = f"start_id must be >= 1, got {start_id}"
            raise ValueError(msg)

        self._db_path = db_path
        self._lock = threading.Lock()
        self._next_id: int = start_id
        self._has_allocated: bool = False

        # Ensure parent directory exists
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

        # Initialize DB and load persisted state
        self._init_db()
        self._load_persisted_state()

    def _init_db(self) -> None:
        """Create persistence table if it does not exist.

        Configures WAL journal mode + synchronous=NORMAL (SR-06).
        """
        conn = sqlite3.connect(str(self._db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {self._TABLE_NAME} ("
                "    id INTEGER PRIMARY KEY CHECK (id = 1),"
                "    last_allocated_id INTEGER NOT NULL,"
                "    updated_at TEXT NOT NULL"
                ")"
            )
            conn.commit()
        finally:
            conn.close()

    def _load_persisted_state(self) -> None:
        """Load last persisted ID from SQLite on startup.

        If the table is empty (first-ever run), relies on the
        constructor's start_id.
        """
        conn = sqlite3.connect(str(self._db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            cursor = conn.execute(
                f"SELECT last_allocated_id FROM {self._TABLE_NAME} WHERE id = ?",
                (1,),
            )
            row = cursor.fetchone()
            if row is not None:
                persisted_id = row[0]
                with self._lock:
                    # max(persisted + 1, current start_id)
                    self._next_id = max(persisted_id + 1, self._next_id)
                    self._has_allocated = True
                logger.info(
                    "Loaded persisted order ID: last_allocated=%d, next_id=%d",
                    persisted_id,
                    self._next_id,
                    extra=_DOMAIN,
                )
            else:
                logger.info(
                    "No persisted order ID found (first run), start_id=%d",
                    self._next_id,
                    extra=_DOMAIN,
                )
        finally:
            conn.close()

    def seed(self, next_valid_id: int) -> None:
        """Apply TWS nextValidId seed.

        Sets internal counter to ``max(current_next_id, next_valid_id)``.
        Safe to call multiple times (e.g., after reconnection).

        Parameters
        ----------
        next_valid_id
            Value from TWS ``nextValidId()`` callback. Must be >= 1.

        Raises
        ------
        ValueError
            If ``next_valid_id < 1``.
        """
        if not isinstance(next_valid_id, int) or next_valid_id < 1:
            msg = f"next_valid_id must be a positive integer, got {next_valid_id!r}"
            raise ValueError(msg)

        with self._lock:
            previous = self._next_id
            self._next_id = max(self._next_id, next_valid_id)

        if self._next_id > previous:
            logger.info(
                "TWS seed advanced counter: %d -> %d (nextValidId=%d)",
                previous,
                self._next_id,
                next_valid_id,
                extra=_DOMAIN,
            )
        elif next_valid_id < previous:
            logger.warning(
                "TWS nextValidId %d is lower than current counter %d — using persisted value",
                next_valid_id,
                previous,
                extra=_DOMAIN,
            )

    def allocate(self, count: int = 1) -> tuple[int, ...]:
        """Allocate ``count`` consecutive order IDs atomically.

        The lock is held only for the counter increment (~microseconds).
        SQLite persistence happens after lock release but before
        returning to the caller. Self-healing seed covers
        crash-between-lock-and-persist on restart.

        Parameters
        ----------
        count
            Number of consecutive IDs to allocate. Must be >= 1.
            Use ``count=3`` for bracket orders (parent + TP + SL).

        Returns
        -------
        tuple[int, ...]
            Tuple of ``count`` consecutive ascending integers.
            E.g., ``allocate(3)`` might return ``(100, 101, 102)``.

        Raises
        ------
        ValueError
            If ``count < 1``.
        """
        if count < 1:
            msg = f"count must be >= 1, got {count}"
            raise ValueError(msg)

        with self._lock:
            start = self._next_id
            self._next_id += count
            value_to_persist = self._next_id - 1
            self._has_allocated = True

        # Persist OUTSIDE the lock — ibapi thread can seed() while we write
        self._persist(value_to_persist)

        return tuple(range(start, start + count))

    def _persist(self, last_allocated_id: int) -> None:
        """Write last allocated ID to SQLite.

        Uses INSERT OR REPLACE on a single-row table (id=1 constraint).
        On failure, logs ERROR and continues — in-memory counter
        remains authoritative.
        """
        try:
            conn = sqlite3.connect(str(self._db_path))
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute(
                    f"INSERT OR REPLACE INTO {self._TABLE_NAME} "
                    "(id, last_allocated_id, updated_at) VALUES (?, ?, ?)",
                    (1, last_allocated_id, datetime.now(tz=UTC).isoformat()),
                )
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            logger.error(
                "Failed to persist order ID %d: %s",
                last_allocated_id,
                exc,
                extra=_DOMAIN,
            )

    @property
    def last_allocated_id(self) -> int | None:
        """Return the highest allocated ID, or None if no allocation yet.

        Returns None only when no allocate() call has been made in this
        process lifetime AND no persisted state was loaded. After loading
        persisted state or any allocate() call, returns the highest ID.
        Thread-safe read.
        """
        with self._lock:
            if not self._has_allocated:
                return None
            return self._next_id - 1

    @property
    def next_id(self) -> int:
        """Return the next ID that will be allocated (for diagnostics)."""
        with self._lock:
            return self._next_id
```

### 2. AsyncTokenBucketRateLimiter — `src/gateway/rate_limiter.py`

```python
"""Async token-bucket rate limiter with priority support.

Enforces the IBKR 50 msg/sec outbound message cap. Implements
RateLimiterProtocol from src/gateway/gateway.py.

Dependency constraints (architecture.md §4):
  - src/gateway/ MUST NOT import from src/backtest/ or src/execution/.
"""

from __future__ import annotations

import asyncio
import heapq
import logging
import time


__all__: list[str] = ["AsyncTokenBucketRateLimiter"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}


class AsyncTokenBucketRateLimiter:
    """Async token-bucket rate limiter with priority-based queuing.

    Satisfies ``RateLimiterProtocol`` (``isinstance`` check passes at
    runtime). When the bucket is empty, callers ``await acquire()``
    until a token becomes available — never rejected (Risk Gate #10).

    Priority queuing: higher ``priority`` values are served first.
    Ties broken by arrival order (FIFO). Default priority 0 gives
    pure FCFS when no caller specifies priority.

    Internal heap structure: ``(-priority, sequence_counter, asyncio.Future)``.
    Negation converts min-heap to max-priority-first.

    Parameters
    ----------
    capacity
        Maximum tokens (burst size). Must be >= 1.
    refill_rate
        Tokens per second. Must be > 0.
    queue_depth_threshold
        Pending waiter count above which a WARNING is logged (once,
        re-armed when count drops back to or below threshold).

    Raises
    ------
    ValueError
        If ``capacity < 1`` or ``refill_rate <= 0``.
    """

    def __init__(
        self,
        capacity: int = 50,
        refill_rate: float = 50.0,
        queue_depth_threshold: int = 25,
    ) -> None:
        if capacity < 1:
            msg = f"capacity must be >= 1, got {capacity}"
            raise ValueError(msg)
        if refill_rate <= 0:
            msg = f"refill_rate must be > 0, got {refill_rate}"
            raise ValueError(msg)

        self._capacity: int = capacity
        self._refill_rate: float = refill_rate
        self._tokens: float = float(capacity)  # start full
        self._last_refill_time: float = time.monotonic()

        # Priority wait queue: (-priority, sequence, Future)
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []
        self._sequence: int = 0

        # Queue depth monitoring with hysteresis
        self._queue_depth_threshold: int = queue_depth_threshold
        self._warning_armed: bool = True  # eligible to fire warning

        # Shutdown
        self._closed: bool = False

    async def acquire(self, *, priority: int = 0) -> None:
        """Acquire one token. Blocks if bucket is empty.

        Compatible with ``RateLimiterProtocol`` (``priority`` is
        keyword-only with default, so bare ``acquire()`` works).

        Parameters
        ----------
        priority
            Higher values served first when multiple callers wait.
            Default 0 = no priority advantage. Negative = lower than
            default. Unbounded range.

        Raises
        ------
        RuntimeError
            If the limiter has been closed via ``close()``.
        asyncio.CancelledError
            Propagated if the caller's task is cancelled while waiting.
        """
        if self._closed:
            msg = "Rate limiter is closed"
            raise RuntimeError(msg)

        self._refill()

        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return

        # Must wait for a token
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (-priority, self._sequence, future)
        self._sequence += 1
        heapq.heappush(self._waiters, entry)

        # Queue depth monitoring with hysteresis
        pending = self.pending_count
        if pending > self._queue_depth_threshold and self._warning_armed:
            logger.warning(
                "Rate limiter queue depth %d exceeds threshold %d",
                pending,
                self._queue_depth_threshold,
                extra=_DOMAIN,
            )
            self._warning_armed = False

        try:
            await future
        except asyncio.CancelledError:
            # Remove cancelled waiter without consuming a token
            self._remove_waiter(future)
            raise

    def _refill(self) -> None:
        """Lazy token refill based on elapsed monotonic time."""
        now = time.monotonic()
        elapsed = now - self._last_refill_time
        if elapsed > 0:
            self._tokens = min(
                float(self._capacity),
                self._tokens + elapsed * self._refill_rate,
            )
            self._last_refill_time = now

        # Wake waiters if tokens available
        self._wake_waiters()

    def _wake_waiters(self) -> None:
        """Grant tokens to highest-priority pending waiters."""
        while self._waiters and self._tokens >= 1.0:
            neg_prio, seq, future = heapq.heappop(self._waiters)
            if future.done():
                # Already cancelled — skip without consuming a token
                continue
            self._tokens -= 1.0
            future.set_result(None)

        # Re-arm warning hysteresis when depth drops to/below threshold
        if self.pending_count <= self._queue_depth_threshold:
            self._warning_armed = True

    def _remove_waiter(self, future: asyncio.Future[None]) -> None:
        """Remove a specific waiter from the heap (cancellation path).

        Marks the future as cancelled so _wake_waiters skips it.
        The entry remains in the heap (lazy deletion) to avoid O(n)
        heap rebuild. _wake_waiters already skips done() futures.
        """
        if not future.done():
            future.cancel()

    def close(self) -> None:
        """Shut down the limiter. Subsequent acquire() raises RuntimeError.

        Cancels all pending waiters.
        """
        self._closed = True
        while self._waiters:
            neg_prio, seq, future = heapq.heappop(self._waiters)
            if not future.done():
                future.cancel()

    @property
    def pending_count(self) -> int:
        """Number of callers currently waiting for tokens (non-negative).

        O(n) scan over the heap, skipping done/cancelled futures (lazy
        deletion). With ≤50 waiters at max throughput, this is sub-microsecond.
        A separate counter was considered but adds correctness complexity
        with lazy heap deletion that outweighs the performance gain at
        this scale.
        """
        return sum(1 for _, _, f in self._waiters if not f.done())

    @property
    def tokens_available(self) -> float:
        """Current token count in [0.0, capacity].

        Triggers a refill computation which may also wake pending waiters
        if tokens have accumulated since the last check. This is intentional —
        a diagnostic read should not leave stale waiters blocked when tokens
        are available.
        """
        self._refill()
        return self._tokens
```

### 3. LiveContext Modification — `src/core/context.py`

Two new optional fields added AFTER `notifier`:

```python
# Existing fields:
config: SystemConfig
janus_queue: janus.Queue[dict[str, object]]
request_id_dispenser: RequestIdDispenser
audit_db_path: Path | None = None
state_db_path: Path | None = None
notifier: object | None = None

# NEW fields (Feature 4.2):
order_id_dispenser: OrderIdDispenser | None = None
"""Centralized order ID allocator. None until Feature 4.2 wires it."""

rate_limiter: RateLimiterProtocol | None = None
"""Outbound message rate limiter. None until Feature 4.2 wires it."""
```

The `TYPE_CHECKING`-guarded imports block is extended with:

```python
if TYPE_CHECKING:
    from pathlib import Path

    import janus

    from src.core.config import SystemConfig
    from src.core.request_ids import RequestIdDispenser
    from src.gateway.order_ids import OrderIdDispenser         # NEW
    from src.gateway.gateway import RateLimiterProtocol        # NEW
```

Both fields default to `None`, preserving all existing call sites.

### 4. Gateway Package Exports — `src/gateway/__init__.py`

```python
from src.gateway.gateway import (
    KNOWN_EVENT_TYPES,
    ConnectionState,
    IBKRGateway,
    RateLimiterProtocol,
)
from src.gateway.order_ids import OrderIdDispenser
from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter


__all__: list[str] = [
    "AsyncTokenBucketRateLimiter",
    "ConnectionState",
    "IBKRGateway",
    "KNOWN_EVENT_TYPES",
    "OrderIdDispenser",
    "RateLimiterProtocol",
]
```

### 5. Boot Sequence Modification — `live.py` `_run_gateway()`

```python
async def _run_gateway(config: SystemConfig) -> None:
    import janus

    from src.core.context import LiveContext
    from src.core.request_ids import RequestIdDispenser
    from src.gateway.gateway import IBKRGateway
    from src.gateway.order_ids import OrderIdDispenser
    from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter

    janus_queue: janus.Queue[dict] = janus.Queue()
    request_id_dispenser = RequestIdDispenser(start_id=1000)

    # Order ID dispenser: persists to live_state.sqlite
    db_path = Path(config.storage.live_state_db).resolve()
    order_id_dispenser = OrderIdDispenser(db_path=db_path, start_id=1)

    # Rate limiter: reads capacity from config
    rate_limiter = AsyncTokenBucketRateLimiter(
        capacity=config.ibkr.outbound_msg_rate_limit,
        refill_rate=float(config.ibkr.outbound_msg_rate_limit),
    )

    context = LiveContext(
        config=config,
        janus_queue=janus_queue,
        request_id_dispenser=request_id_dispenser,
        order_id_dispenser=order_id_dispenser,
        rate_limiter=rate_limiter,
    )

    gateway = IBKRGateway(context, rate_limiter=rate_limiter)

    async with gateway:
        # Seed dispenser from TWS after connection handshake
        if gateway._next_valid_order_id is not None:
            order_id_dispenser.seed(gateway._next_valid_order_id)

        dispatcher_task = asyncio.create_task(gateway.run_dispatcher())

        logger.info("Live system running. Press Ctrl+C to shut down.", extra=_DOMAIN)

        try:
            await dispatcher_task
        except asyncio.CancelledError:
            logger.info("Dispatcher task cancelled -- shutting down", extra=_DOMAIN)

    rate_limiter.close()
    janus_queue.close()
    await janus_queue.wait_closed()
    logger.info("Live system stopped", extra=_DOMAIN)
```

**Key boot sequence changes**:
1. Create `OrderIdDispenser` with `db_path` from `config.storage.live_state_db` (resolved to absolute `Path`)
2. Create `AsyncTokenBucketRateLimiter` with capacity/refill from `config.ibkr.outbound_msg_rate_limit`
3. Pass both into `LiveContext` as named fields
4. Pass rate limiter directly to `IBKRGateway` constructor (existing `rate_limiter` param)
5. After `async with gateway:` (connection established, `nextValidId` received), seed the dispenser from `gateway._next_valid_order_id`
6. Call `rate_limiter.close()` during shutdown before closing janus

---

## Data Models

No new Pydantic models are introduced by this feature. The `OrderIdDispenser` and `AsyncTokenBucketRateLimiter` are plain Python classes. Their constructor parameters and return types are fully typed via standard annotations.

The `RateLimiterProtocol` already exists in `src/gateway/gateway.py` as:

```python
@runtime_checkable
class RateLimiterProtocol(Protocol):
    async def acquire(self) -> None: ...
```

`AsyncTokenBucketRateLimiter.acquire()` adds `priority` as a keyword-only argument with default 0, maintaining protocol compatibility: callers using `await limiter.acquire()` (no args) continue to work.

---

## Thread Boundary Compliance

### OrderIdDispenser — Cross-Thread Component

| Thread | Operation | Safety Mechanism |
|---|---|---|
| ibapi callback thread (Thread 2) | `seed(next_valid_id)` — called when `nextValidId()` fires | `threading.Lock` protects `_next_id` |
| asyncio event loop (Thread 3) | `allocate(count=N)` — called from execution manager | `threading.Lock` protects `_next_id` |
| asyncio event loop (Thread 3) | `_persist()` — SQLite write happens OUTSIDE lock | No cross-thread state mutation. New `sqlite3.connect()` per write (no shared connection). |

The `threading.Lock` in `OrderIdDispenser` protects an atomic counter, not application-level shared state. This is the documented exception per `spec_phase_issues.md` #13 and `tech_constraints.md` §2.

### AsyncTokenBucketRateLimiter — asyncio-Only Component

| Thread | Operation | Safety Mechanism |
|---|---|---|
| asyncio event loop (Thread 3) | `acquire()`, `close()`, property reads | Single-threaded asyncio access. No `threading.Lock`. No `threading.Event`. |

The rate limiter is NEVER accessed from the ibapi callback thread. All outbound gateway calls (`place_order`, `cancel_order`, etc.) run on the asyncio thread and call `await self._acquire_rate_limit()` before each EClient method call.

### Kill Switch Emergency Path

The kill switch (`_enqueue_kill_signal()` in `gateway.py`) calls `EClient.reqGlobalCancel()` DIRECTLY without the rate limiter. This is already implemented in Feature 4.1. The emergency bypass is a property of the CALLER (gateway decides to skip the limiter), not of the limiter itself — the limiter has no concept of "emergency mode."

---

## Database/Ledger Schemas

### `order_id_state` Table (in `live_state.sqlite`)

```sql
CREATE TABLE IF NOT EXISTS order_id_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_allocated_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
```

**Design choices**:
- **Single-row table**: `CHECK (id = 1)` constraint enforces exactly one row. `INSERT OR REPLACE` on the fixed `id=1` key updates in-place — no row accumulation.
- **`last_allocated_id`**: The highest ID returned from any `allocate()` call. On restart, the dispenser initializes to `max(last_allocated_id + 1, TWS_nextValidId)`.
- **`updated_at`**: ISO 8601 UTC timestamp of the last write. Diagnostic only — not used in recovery logic.
- **WAL journal mode + synchronous=NORMAL**: Consistent with project convention (SR-06). Set via PRAGMA on every connection open.
- **Parameterized queries**: All SQL operations use `?` placeholders — never string interpolation (Req 3, AC-18).

### SQLite Connection Pattern

Each `_persist()` call opens a fresh `sqlite3.connect()`, executes, commits, and closes. No persistent connection is held open. This is acceptable because:
1. SQLite is a local file — connection overhead is ~50μs.
2. The dispenser is called at most ~50 times/sec (rate limited), making the overhead negligible.
3. No risk of connection corruption from cross-thread access (each call gets its own connection).

---

## Configuration Schema

No new config keys are introduced. This feature reads two existing config values:

| Config Path | Type | Default | Consumer |
|---|---|---|---|
| `ibkr.outbound_msg_rate_limit` | `int` (ge=1) | 50 | `AsyncTokenBucketRateLimiter(capacity=..., refill_rate=...)` |
| `storage.live_state_db` | `str` | `"./data/live_state.sqlite"` | `OrderIdDispenser(db_path=Path(...).resolve())` |

The queue depth threshold (default 25) is a constructor parameter of `AsyncTokenBucketRateLimiter`, not a config key. Per-strategy priority mapping is a Feature 4.4 configuration concern.

---

## Error Handling

### OrderIdDispenser Error Matrix

| Error Condition | Classification | Action | Log Level |
|---|---|---|---|
| `start_id < 1` in constructor | Input validation | Raise `ValueError` immediately | N/A (caller handles) |
| `count < 1` in `allocate()` | Input validation | Raise `ValueError` immediately | N/A (caller handles) |
| `next_valid_id < 1` or non-integer in `seed()` | Input validation | Raise `ValueError` immediately | N/A (caller handles) |
| SQLite write failure in `_persist()` | Transient (disk full, permissions) | Log ERROR, continue with in-memory counter. Next successful `allocate()` writes the then-current value, closing the persistence gap. | `[SYSTEM.CORE]` ERROR |
| SQLite DB file missing at startup | Expected (first run / deleted) | Create fresh table, rely on TWS seed | `[SYSTEM.CORE]` INFO |
| SQLite table empty at startup | Expected (first-ever run) | Rely on constructor `start_id` or TWS seed | `[SYSTEM.CORE]` INFO |
| TWS seed lower than persisted value | Informational (TWS restarted) | Use persisted value (higher) | `[SYSTEM.CORE]` WARNING |
| TWS seed higher than current counter | Informational (manual TWS orders consumed IDs) | Advance counter to TWS value | `[SYSTEM.CORE]` INFO |
| IBKR error 10147 ("OrderId in use") | Fatal — structurally prevented | Gateway's existing error routing handles as `fatal` with `action="halt"`. Already classified in `IBKR_ERROR_POLICIES`. | `[SYSTEM.CORE]` CRITICAL (via gateway) |

### AsyncTokenBucketRateLimiter Error Matrix

| Error Condition | Classification | Action | Log Level |
|---|---|---|---|
| `capacity < 1` in constructor | Input validation | Raise `ValueError` immediately | N/A |
| `refill_rate <= 0` in constructor | Input validation | Raise `ValueError` immediately | N/A |
| `acquire()` called after `close()` | Post-shutdown usage | Raise `RuntimeError` immediately | N/A |
| `asyncio.CancelledError` while waiting | Task cancellation | Remove waiter from queue, no token consumed, propagate `CancelledError` | N/A (clean cancellation) |
| Queue depth exceeds threshold | Sustained overload | Log WARNING once (re-arm when depth drops to/below threshold) | `[SYSTEM.CORE]` WARNING |

---

## Test Boundary Design

### What Is Mocked

| Boundary | Mock Strategy |
|---|---|
| SQLite database | Use `tmp_path` fixture for real SQLite files in temp dirs — no mock needed, actual SQLite is fast and deterministic |
| TWS `nextValidId` | Call `dispenser.seed(value)` directly — no TWS connection needed |
| `asyncio` event loop | Standard `pytest-asyncio` fixtures — rate limiter tests run in a real event loop |
| `time.monotonic()` | Monkeypatch `time.monotonic` in rate limiter tests to control token refill timing |
| `threading.Lock` | No mock — use real threads to test concurrent access |

### What Does NOT Need a Mock

Both components are fully testable without any external connection. Neither component interacts with TWS directly — they are consumed by the gateway and execution layers which handle the TWS boundary.

### Test Tiers

| Tier | Scope | Marker |
|---|---|---|
| **Unit** | All OrderIdDispenser logic (allocation, seeding, persistence, edge cases). All rate limiter logic (token bucket, priority, cancellation, queue depth, close). | None (default `pytest` run) |
| **Unit — concurrent** | 10,000 allocations from concurrent threads (Req 11 AC-4). | None (default `pytest` run) |
| **Integration (mocked boundary)** | LiveContext construction with both components wired. Boot sequence flow: create → seed → allocate. | None (default `pytest` run) |
| **Integration (live connection)** | End-to-end: connect to TWS, receive `nextValidId`, seed dispenser, place order with rate-limited gateway. | `@pytest.mark.requires_tws` |

---

## Forward-Compatibility Check (§9a)

### Feature 4.4 — Execution Manager & Risk Gate (depends on 4.2)

**Needs from OrderIdDispenser**:
- `allocate(count=3)` returning `tuple[int, int, int]` for bracket orders ✅ — `allocate(count)` returns `tuple[int, ...]` of N consecutive IDs
- `allocate(count=1)` returning `tuple[int]` for single orders ✅ — same code path
- Accessible via `context.order_id_dispenser` ✅ — LiveContext field added

**Needs from rate limiter**:
- `await limiter.acquire(priority=N)` where N is per-strategy config ✅ — `priority` kwarg on `acquire()`, default 0
- Accessible via `context.rate_limiter` ✅ — LiveContext field added
- Protocol compatibility for type checking ✅ — satisfies `RateLimiterProtocol`

**No over-building**: The execution manager will add its own logic for mapping strategy names to priority values. The rate limiter doesn't know about strategies.

### Feature 4.6 — Boot Reconciliation (depends on 4.1, 4.5)

**Needs from OrderIdDispenser**:
- `seed(next_valid_id)` callable after reconnection ✅ — `seed()` uses `max()` formula, safe for repeated calls
- `last_allocated_id` property for checking persistence state ✅ — read-only property returning highest allocated ID or None

### Feature 5.4 — Kill Switch & Circuit Breakers (depends on 4.1, 4.4, 4.5)

**Needs from rate limiter**:
- Emergency bypass: kill switch calls `EClient.reqGlobalCancel()` directly ✅ — already implemented in `gateway.py._enqueue_kill_signal()`, does not touch the rate limiter
- No "emergency mode" on the limiter itself ✅ — bypass is caller-side, limiter is unaware

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Closed Bars Only | N/A | This feature does not process market data bars. Order IDs and rate limiting operate at the order submission layer. |
| ☐ 1-Minute Atomic Baseline | N/A | No bar aggregation involved. |
| ☐ UTC Normalization | ✅ | `updated_at` in `order_id_state` table uses `datetime.now(tz=UTC).isoformat()`. |
| ☐ Contiguous Index | N/A | No DataFrame operations. |
| ☐ Parquet Filename Metadata | N/A | No Parquet storage. |
| ☐ Cross-Timeframe Verification | N/A | No bar aggregation. |
| ☐ Staleness Guard | N/A | No market data feed. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | ✅ | OrderIdDispenser is seeded from the ibapi callback thread (via janus event path). Rate limiter is called from the asyncio thread before direct outbound EClient calls. Both components respect the thread boundary model. |
| ☐ 3-Policy Order Lifecycle | N/A | This feature provides IDs and rate limiting infrastructure, not order lifecycle policy. |
| ☐ GTC Bracket Children | N/A | Bracket TIF policy is an execution manager concern (Feature 4.4). `allocate(count=3)` provides the 3 consecutive IDs for brackets. |
| ☐ 10-Gate Risk Matrix | ✅ | Rate limiter is Gate #10 ("Rate limiter? token bucket has capacity → QUEUE, don't reject"). The limiter's `acquire()` blocks when empty (never rejects), exactly matching Gate #10 semantics. |
| ☐ Signal Freshness Windows | N/A | Signal freshness is a strategy dispatcher concern (Feature 5.1). |
| ☐ No-Fly Zone (Close) | N/A | No-fly zone enforcement is a risk gate concern (Feature 4.4). |
| ☐ Daily Strategy Wake | N/A | Strategy scheduling is a dispatcher concern (Feature 5.1). |
| ☐ Write-Ahead Order Audit | ✅ | OrderIdDispenser persists the highest allocated ID to SQLite BEFORE `allocate()` returns to the caller. The write-ahead guarantee: `allocate()` → persist → return IDs → caller does `placeOrder()`. If crash between persist and `placeOrder()`, the ID is burned (safe). |
| ☐ PermId Tracking | N/A | PermId tracking is an execution manager concern (Feature 4.4). OrderIdDispenser allocates session-scoped OrderIds; PermIds come from TWS callbacks. |
| ☐ Decimal Money Path | N/A | No monetary calculations in this feature. Order IDs are integers. Rate limiter tokens are float counts with no monetary semantics. |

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
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY — both classes are concrete, no factory
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY — four sizing rules are hardcoded in Phase 3, not this feature
- [x] No generic middleware chains — explicit, named function calls only
- [x] No event bus abstractions — direct asyncio.Queue fan-out only
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — ibapi is the sole broker interface

---

## Testing Strategy

### Dual Testing Approach

This feature is highly amenable to property-based testing. Both components are pure algorithmic logic with clear input/output behavior and universal properties that hold across wide input ranges.

- **Unit tests (example-based)**: Specific edge cases, error conditions, integration points
- **Property tests (Hypothesis)**: Universal properties across generated inputs (monotonicity, priority ordering, round-trip persistence, cancellation safety)
- **Concurrent tests**: 10,000 allocations from multiple threads verifying monotonicity

### Property-Based Testing Configuration

- Library: **Hypothesis** (already in the project — `.hypothesis/` directory exists)
- Minimum 100 iterations per property test
- Tag format: `Feature: order-id-dispenser-rate-limiter, Property N: {property_text}`
- CI profile: `deadline=None` (already configured in existing Hypothesis CI profile)

### Coverage Target

100% line coverage for both `src/gateway/order_ids.py` and `src/gateway/rate_limiter.py` via `pytest-cov --cov-fail-under=100` (mandated by `tech_constraints.md` §5 for the live order path).

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Monotonic Allocation Under Concurrency

*For any* sequence of `allocate(count)` calls from any number of concurrent threads, every returned ID SHALL be strictly greater than all previously returned IDs. No two calls shall ever return overlapping ID ranges, and no ID shall appear in more than one returned tuple, even across 10,000+ concurrent allocations.

**Validates: Requirements 1.1, 1.6, 4.2, 11.1, 11.4**

### Property 2: Consecutive Block Integrity

*For any* positive integer `count`, `allocate(count)` SHALL return a tuple of exactly `count` elements where each element equals `first_id + i` for `i` in `[0, count)`. The tuple length always equals `count`, elements are strictly ascending and consecutive, and the internal counter advances by exactly `count`.

**Validates: Requirements 1.3, 4.1, 4.4, 4.5**

### Property 3: Invalid Input Rejection

*For any* value `count < 1` passed to `allocate()`, a `ValueError` SHALL be raised without modifying the internal counter. *For any* value that is not a positive integer passed to `seed()`, a `ValueError` SHALL be raised without modifying the counter. *For any* `capacity < 1` or `refill_rate <= 0` passed to `AsyncTokenBucketRateLimiter`, a `ValueError` SHALL be raised at construction.

**Validates: Requirements 1.4, 2.5, 5.3**

### Property 4: Seed Monotonicity (Counter Never Decreases)

*For any* sequence of `seed(value)` calls with positive integers, the dispenser's `next_id` after each call SHALL be `max(previous_next_id, value)`. The counter SHALL never decrease as a result of seeding. Calling `seed()` multiple times with decreasing values leaves the counter at its highest-ever value.

**Validates: Requirements 2.1, 2.3**

### Property 5: Persistence Round-Trip

*For any* sequence of `allocate()` calls on a dispenser backed by a SQLite database, constructing a new `OrderIdDispenser` from the same database path SHALL produce a dispenser whose `next_id` is at least `last_allocated_id + 1` from the previous instance. No ID previously returned by the old instance SHALL ever be returned by the new instance.

**Validates: Requirements 2.2, 3.1, 3.4, 4.3**

### Property 6: Token Count Invariant

*For any* sequence of `acquire()` calls and time advances on an `AsyncTokenBucketRateLimiter` with capacity `C`, the `tokens_available` property SHALL always be in the range `[0.0, C]`. Immediately after construction, `tokens_available` SHALL equal `C` (full bucket). The `pending_count` property SHALL always be a non-negative integer.

**Validates: Requirements 5.2, 7.1, 7.4**

### Property 7: Token Consumption and Refill Correctness

*For any* `AsyncTokenBucketRateLimiter` with capacity `C` and refill_rate `R`, acquiring `N` tokens (where `N <= C`) from a full bucket SHALL reduce `tokens_available` to approximately `C - N`. After a time advance of `T` seconds, the token count SHALL increase by at most `T * R`, clamped to `C`. The refill SHALL use a monotonic clock source unaffected by wall-clock adjustments.

**Validates: Requirements 5.4, 5.6**

### Property 8: Cancellation Safety (No Token Leak)

*For any* set of pending waiters in the rate limiter, if a subset of them is cancelled via `asyncio.CancelledError`, no token SHALL be consumed for cancelled waiters, the remaining non-cancelled waiters SHALL still receive tokens in priority order when available, and the limiter's internal state SHALL remain consistent (no deadlock, no orphaned entries affecting future grants).

**Validates: Requirements 5.7**

### Property 9: Priority Ordering

*For any* set of callers blocked waiting for tokens with priorities `[p1, p2, ..., pN]`, when tokens become available they SHALL be granted in descending priority order. *For any* two waiters with equal priority, the one that called `acquire()` first (lower sequence number) SHALL be served first (FIFO). When all callers use the default priority of 0, the grant order SHALL be pure FCFS.

**Validates: Requirements 6.2, 6.5, 6.7**

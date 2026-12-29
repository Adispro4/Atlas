# Design Document — Feature 4.1: TWS Gateway & Janus Bridge

## Overview

Feature 4.1 delivers the foundational live-path infrastructure connecting the trading system to Interactive Brokers via ibapi. It implements the mandatory three-thread model (EReader → EClient.run() → asyncio dispatcher) with a janus queue bridging the ibapi callback thread to the main asyncio event loop.

The feature spans six deliverable areas:

1. **CLI Module Extraction** (Req 1) — Refactor `research.py` into `src/cli/` so `live.py` can share utilities.
2. **LiveContext** (Req 2) — Frozen dataclass bundling shared Phase 4 dependencies for constructor injection.
3. **IBKRGateway** (Reqs 3–12) — The central class managing TWS connection lifecycle, EWrapper callbacks, janus bridge, reconnection, consumer fan-out, outbound call interface, heartbeat monitor, kill switch bypass, and graceful disconnect.
4. **`live.py` Entry Point** (Req 13) — Skeleton entry point with config loading, logging setup, kill switch lockfile check, signal handlers, and asyncio event loop.
5. **Test Infrastructure** (Req 14) — `@pytest.mark.requires_tws` marker, `--run-tws` CLI flag, test directory scaffolding.
6. **Gateway Package** (Req 15) — `src/gateway/` directory structure, `__init__.py`, import-linter contracts, Ruff per-file-ignores.

The design follows the `ResearchClient` pattern (ibapi multiple-inheritance, `EWrapper`+`EClient`) adapted for async operation with janus as the sole thread→asyncio crossing mechanism.

---

## Architecture

### Thread Model

```
┌──────────────────────────────────────────────────────────────────────┐
│                        LIVE.PY PROCESS                               │
│                                                                      │
│  Thread 1: EReader (ibapi-owned)                                     │
│    socket.recv() → frame → ibapi internal queue.Queue                │
│                                                                      │
│  Thread 2: ibapi-msg-loop (gateway-owned daemon)                     │
│    EClient.run() → decode → EWrapper callbacks                       │
│    → janus_queue.sync_q.put(structured_event_dict)                   │
│                                                                      │
│  Thread 3: Main asyncio event loop                                   │
│    await janus_queue.async_q.get() → dispatcher                      │
│    → per-consumer asyncio.Queue.put_nowait(event)                    │
│                                                                      │
│  INBOUND:  EWrapper → sync_q.put() → async_q.get() → dispatcher     │
│  OUTBOUND: asyncio → EClient.placeOrder() (Connection.lock)          │
│  KILL:     any thread → loop.call_soon_threadsafe() → asyncio.Event  │
└──────────────────────────────────────────────────────────────────────┘
```

### Connection State Machine

```
    DISCONNECTED ──connect()──▶ CONNECTING ──nextValidId()──▶ CONNECTED
         ▲                                                       │
         │                                                       │
         │ (budget exhausted)                    (unexpected disconnect)
         │                                                       │
         └── RECONNECTING ◀─────────────────────────────────────┘
              │         ▲
              │         │  (backoff + retry)
              └─────────┘
```

Valid transitions:
- `DISCONNECTED → CONNECTING` (connect)
- `CONNECTING → CONNECTED` (nextValidId received)
- `CONNECTING → DISCONNECTED` (handshake timeout / failure)
- `CONNECTED → RECONNECTING` (unexpected connectionClosed / fatal global error)
- `CONNECTED → DISCONNECTED` (intentional disconnect)
- `RECONNECTING → CONNECTING` (retry attempt)
- `RECONNECTING → DISCONNECTED` (budget exhausted / kill switch)

---

## Components and Interfaces

### Module Architecture

#### New Files Created

| File | Responsibility |
|------|---------------|
| `src/gateway/__init__.py` | Public API exports via `__all__` |
| `src/gateway/gateway.py` | `IBKRGateway` class — connection lifecycle, janus bridge, dispatcher, reconnection, heartbeat, kill switch, outbound calls |
| `src/core/context.py` | `LiveContext` frozen dataclass |
| `src/cli/__init__.py` | Package init with `__all__` |
| `src/cli/shared.py` | Shared CLI utilities extracted from `research.py` |
| `src/cli/research/__init__.py` | Package init with `__all__` |
| `src/cli/research/commands.py` | All `_cmd_*` handlers, `_build_parser()`, `main()` |
| `live.py` | Entry point skeleton |
| `tests/unit/gateway/__init__.py` | Test package |
| `tests/unit/gateway/test_gateway.py` | Unit tests for IBKRGateway |
| `tests/unit/gateway/test_context.py` | Unit tests for LiveContext |
| `tests/unit/gateway/test_dispatcher.py` | Unit tests for dispatcher fan-out |
| `tests/unit/gateway/test_reconnection.py` | Unit tests for reconnection state machine |
| `tests/unit/gateway/test_heartbeat.py` | Unit tests for heartbeat monitor |
| `tests/integration/gateway/__init__.py` | Integration test package |

#### Files Modified

| File | Change |
|------|--------|
| `research.py` | Reduce to thin entry point + re-exports for backward compat |
| `pyproject.toml` | import-linter contracts for `src.gateway`, Ruff per-file-ignores update, `requires_tws` marker description |
| `tests/conftest.py` | Add `--run-tws` option and `requires_tws` skip logic |
| `src/core/config.py` | Add `daily_restart_window_start`, `daily_restart_window_end`, `daily_restart_tolerance_minutes` to `IBKRConfig`; tighten `heartbeat_timeout_sec` to `ge=4`; add `client_id_live != client_id_paper` validator |
| `src/core/__init__.py` | Add `LiveContext` to re-exports (consumed cross-package by `live.py`) |

### Class Hierarchy

```
ibapi.wrapper.EWrapper   ibapi.client.EClient
            ▲                     ▲
            │                     │
            └──── IBKRGateway ────┘  (multiple-inheritance, EXEMPT per contracts.md §1)
                    │
                    ├── Connection lifecycle (connect, disconnect, reconnect)
                    ├── EWrapper callback overrides (→ janus sync_q)
                    ├── Asyncio dispatcher (janus async_q → consumer queues)
                    ├── Outbound call wrappers (place_order, cancel_order, etc.)
                    ├── Heartbeat monitor (asyncio task)
                    ├── Reconnection state machine (asyncio task)
                    └── Kill switch bypass (_enqueue_kill_signal)
```

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/core/config.py` :: `load_and_validate_config(config_path: Path) -> SystemConfig` | Validated config | Direct function call | `SystemConfig` (frozen Pydantic model) | ✅ Returns `SystemConfig`, calls `sys.exit(1)` on failure. `IBKRConfig` has: `host: str`, `port: int`, `client_id_live: int`, `client_id_paper: int`, `heartbeat_timeout_sec: int`, `outbound_msg_rate_limit: int`, `trading_mode: Literal["live", "paper"]` |
| `src/core/config.py` :: `resolve_config_path(cli_path: str \| None = None) -> Path` | Config file path | Direct function call | `Path` | ✅ 3-tier resolution: CLI > `CONFIG_PATH` env > `./config/config.yaml` |
| `src/core/errors.py` :: `IBKR_ERROR_POLICIES` | Error classification table | Direct dict lookup | `dict[int, ErrorPolicy]` where `ErrorPolicy` is `@dataclass(frozen=True)` with `severity: Literal["fatal", "transient", "informational"]`, `max_retries: int`, `backoff_seconds: float`, `action: str`, `alert_level: str` | ✅ 16 codes: 110, 162, 201, 202, 203, 321, 326, 354, 366, 399, 404, 434, 2104, 2106, 2158, 2188, 10147 |
| `src/core/errors.py` :: `IBKRConnectionError(message: str, original_error: Exception \| None = None)` | Exception class | Raised | Subclass of `IBKRError(error_code=0, severity="fatal", message=message)` | ✅ |
| `src/core/errors.py` :: `ConfigurationError(Exception)` | Exception class | Raised | Plain exception | ✅ |
| `src/core/request_ids.py` :: `RequestIdDispenser(start_id: int = 1000)` | Request ID allocator | Constructor injection | `.next() -> int`, `.current -> int` (property). `threading.Lock` protected. | ✅ Note: NOT used for heartbeat `reqCurrentTime()` probes — ibapi's `reqCurrentTime()` takes zero parameters. |
| `src/core/const.py` :: `MIN_SUPPORTED_SERVER_VERSION` | Server version floor | Constant import | `Final[int] = 176` | ✅ |
| `src/core/logging.py` :: `configure_logging(log_dir, level, max_mb, retention_days, *, audit_db_path=None) -> sqlite3.Connection \| None` | Logging setup | Direct function call | Returns audit DB connection or None | ✅ Parameter types: `log_dir: Path`, `level: str`, `max_mb: int`, `retention_days: int`, `audit_db_path: Path \| None` |
| `src/core/types.py` :: `TickerId`, `OrderId` | Type aliases | Import | `type TickerId = int`, `type OrderId = int` | ✅ |
| `src/core/contracts.py` :: `ContractModel` | Contract union type | Constructor parameter | `EquityContract \| FutureContract \| OptionContract \| ForexContract`. Each has `.to_ibapi_contract() -> object` (returns ibapi `Contract`). All frozen. | ✅ |
| `ibapi.client.EClient` | TCP connection, outbound calls | Inheritance | ibapi multiple-inheritance pattern. `connect(host, port, clientId)`, `disconnect()`, `run()`, `isConnected()`, `placeOrder()`, `cancelOrder()`, `reqMktData()`, `reqCurrentTime()`, `reqPositions()`, `reqAllOpenOrders()`, `reqGlobalCancel()`, `serverVersion()` | ✅ vendored in `pythonclient/` |
| `ibapi.wrapper.EWrapper` | Inbound callbacks | Inheritance | `error()`, `nextValidId()`, `connectionClosed()`, `tickPrice()`, `tickSize()`, `historicalData()`, `historicalDataEnd()`, `orderStatus()`, `openOrder()`, `openOrderEnd()`, `position()`, `positionEnd()`, `currentTime()`, `contractDetails()`, `contractDetailsEnd()` | ✅ |
| `janus` (third-party) | Dual sync/async queue | Constructor-created | `janus.Queue()`. `.sync_q` for thread-side `.put()`, `.async_q` for asyncio-side `await .get()` | ✅ listed in `product_requirements.md` §7 |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/gateway/rate_limiter.py` (Feature 4.2) | Rate limiter protocol | Constructor injection into `IBKRGateway` | `RateLimiterProtocol` with `async acquire() -> None` | PLANNED — not yet implemented |
| `src/gateway/order_ids.py` (Feature 4.2) | `nextValidId` event | Janus queue consumer registration | Event dict `{"type": "next_valid_id", "order_id": int, "timestamp": datetime}` | PLANNED — not yet implemented |
| `src/data/live/feed_manager.py` (Feature 4.3) | Tick events | Janus queue consumer registration | Event dicts with `"type": "tick_price"` / `"tick_size"` | PLANNED — not yet implemented |
| `src/execution/execution.py` (Feature 4.4) | Order status / fill events | Janus queue consumer registration | Event dicts with `"type": "order_status"` / `"open_order"` | PLANNED — not yet implemented |
| `src/execution/risk.py` (Feature 4.4) | Error events, kill switch event | Janus queue consumer + `kill_switch_event` | Error event dicts, `asyncio.Event` | PLANNED — not yet implemented |
| `src/execution/state.py` (Feature 4.5) | Fill events, position events | Janus queue consumer registration | Event dicts with `"type": "order_status"` / `"position"` | PLANNED — not yet implemented |
| `live.py` (this feature) | Gateway lifecycle | Direct method calls | `connect()`, `disconnect()`, `run_dispatcher()` | Created in this feature |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| None | — | — | Feature 4.1 does not write to any database. State persistence begins in Feature 4.5. |

---

## Function & Method Signatures

### `src/core/context.py` — `LiveContext`

```python
from dataclasses import dataclass
from pathlib import Path

import janus

from src.core.config import SystemConfig
from src.core.request_ids import RequestIdDispenser


@dataclass(frozen=True)
class LiveContext:
    """Shared Phase 4 infrastructure dependencies.

    Constructor-injected into IBKRGateway and all Phase 4 classes.
    Not a singleton — constructed once in live.py, passed to all consumers.
    """

    config: SystemConfig
    janus_queue: janus.Queue[dict]
    request_id_dispenser: RequestIdDispenser
    audit_db_path: Path | None = None
    state_db_path: Path | None = None
    notifier: object | None = None  # Future: TelegramNotifier (Feature 6.1)
```

### `src/gateway/gateway.py` — Core Types and Protocols

```python
import asyncio
import enum
import logging
import threading
import time
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

import janus
from ibapi.client import EClient
from ibapi.common import BarData, TickerId
from ibapi.contract import Contract
from ibapi.wrapper import EWrapper

from src.core.config import SystemConfig
from src.core.const import MIN_SUPPORTED_SERVER_VERSION
from src.core.context import LiveContext
from src.core.errors import (
    IBKR_ERROR_POLICIES,
    ConfigurationError,
    ErrorPolicy,
    IBKRConnectionError,
)
from src.core.request_ids import RequestIdDispenser


# ── Connection State Enum ─────────────────────────────────────────────────

class ConnectionState(enum.Enum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    RECONNECTING = "RECONNECTING"


# ── Rate Limiter Protocol ─────────────────────────────────────────────────

@runtime_checkable
class RateLimiterProtocol(Protocol):
    async def acquire(self) -> None: ...


# ── Known Event Types (closed set — Property 9) ──────────────────────────

KNOWN_EVENT_TYPES: frozenset[str] = frozenset({
    # Connection events
    "connected",
    "connection_closed",
    "next_valid_id",
    # Error events
    "error",
    # Order events
    "order_status",
    "open_order",
    "open_order_end",
    # Market data events
    "tick_price",
    "tick_size",
    "historical_data",
    "historical_data_end",
    # Position events
    "position",
    "position_end",
    # Account events
    "current_time",
    # Contract events
    "contract_details",
    "contract_details_end",
    # System events
    "heartbeat_timeout",
    "kill_switch_activated",
    "reconnection_complete",
    "tws_fatal_disconnect",
})
```

### `IBKRGateway` — Constructor

```python
class IBKRGateway(EWrapper, EClient):
    """TWS connection manager with janus bridge and asyncio dispatcher.

    Multiple-inheritance pattern (EWrapper + EClient) — EXEMPT from
    depth-2 inheritance limit per contracts.md §1.
    """

    def __init__(
        self,
        context: LiveContext,
        *,
        rate_limiter: RateLimiterProtocol | None = None,
        consumer_queue_maxsize: int = 10_000,
        janus_depth_warning_threshold: int = 10_000,
    ) -> None:
        """
        Parameters
        ----------
        context : LiveContext
            Shared infrastructure dependencies.
        rate_limiter : RateLimiterProtocol | None
            Optional outbound message throttle. Feature 4.2 provides the
            concrete implementation.
        consumer_queue_maxsize : int
            Bounded size for per-consumer asyncio.Queue instances.
        janus_depth_warning_threshold : int
            Log WARNING if janus queue exceeds this depth (DN-1).
        """
```

### `IBKRGateway` — Connection Lifecycle Methods

```python
    async def connect(self) -> None:
        """Connect to TWS/IB Gateway. Blocks until handshake completes.

        Uses asyncio.to_thread() for the blocking EClient.connect() call.
        Validates server version against MIN_SUPPORTED_SERVER_VERSION.

        Raises
        ------
        IBKRConnectionError
            On socket failure, handshake timeout, server version mismatch,
            or thread creation failure.
        """

    async def disconnect(self) -> None:
        """Graceful disconnect: cancel heartbeat, close socket, join thread,
        drain janus queue, reset state. Safe to call multiple times.
        """

    async def __aenter__(self) -> "IBKRGateway":
        """Async context manager entry: connect and return self."""

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> bool:
        """Async context manager exit: disconnect, never suppress exceptions."""

    async def shutdown(self) -> None:
        """Full shutdown sequence. Alias for disconnect() — Feature 5.5 will
        extend with state persistence before calling disconnect().
        """
```

### `IBKRGateway` — Reconnection

```python
    async def _reconnection_loop(self) -> None:
        """Reconnection state machine with exponential backoff.

        RTH budget: 1s → 2s → 4s → 8s → 15s (30s cumulative).
        Daily restart window: cyclic backoff up to extended budget.
        On success: re-subscribe market data, emit reconnection event.
        On budget exhausted: emit tws_fatal_disconnect, transition to DISCONNECTED.
        """

    def _is_in_daily_restart_window(self) -> bool:
        """Check if current time falls within the TWS daily restart window.

        Uses config.ibkr.daily_restart_window_start/end (US/Eastern).
        """
```

### `IBKRGateway` — Dispatcher

```python
    async def run_dispatcher(self) -> None:
        """Main dispatch loop. Consumes from janus async_q and fans out
        to registered consumers based on event type filters.

        Runs as a long-lived asyncio task. Terminates when the gateway
        disconnects or the janus queue is closed.
        """

    def register_consumer(
        self,
        name: str,
        queue: asyncio.Queue[dict[str, Any]],
        event_types: frozenset[str],
    ) -> None:
        """Register a consumer for specific event types.

        Parameters
        ----------
        name : str
            Unique consumer name, 1-64 chars matching [a-z][a-z0-9_]*.
        queue : asyncio.Queue
            Bounded asyncio.Queue for event delivery.
        event_types : frozenset[str]
            Set of event type strings from KNOWN_EVENT_TYPES.

        Raises
        ------
        ValueError
            If name already registered, name invalid, or unknown event types.
        """

    def deregister_consumer(self, name: str) -> None:
        """Remove a consumer. No-op if not registered."""
```

### `IBKRGateway` — Outbound Calls

```python
    async def place_order(
        self, order_id: int, contract: Contract, order: Any
    ) -> None:
        """Submit an order via EClient.placeOrder().

        Raises IBKRConnectionError if not CONNECTED.
        Raises IBKRConnectionError if kill switch is active.
        Awaits rate_limiter.acquire() if rate limiter provided.
        """

    async def cancel_order(self, order_id: int, order_cancel: Any = "") -> None:
        """Cancel an order via EClient.cancelOrder()."""

    async def request_market_data(
        self,
        req_id: int,
        contract: Contract,
        generic_tick_list: str = "",
        snapshot: bool = False,
        regulatory_snapshot: bool = False,
    ) -> None:
        """Subscribe to market data via EClient.reqMktData().
        Stores subscription metadata for replay after reconnection.
        """

    async def cancel_market_data(self, req_id: int) -> None:
        """Cancel market data subscription. Removes from replay metadata."""

    async def request_positions(self) -> None:
        """Request all positions via EClient.reqPositions()."""

    async def request_open_orders(self) -> None:
        """Request all open orders via EClient.reqAllOpenOrders()."""

    async def request_current_time(self) -> None:
        """Request server time via EClient.reqCurrentTime()."""

    async def request_global_cancel(self, order_cancel: Any = "") -> None:
        """Cancel all orders via EClient.reqGlobalCancel()."""
```

### `IBKRGateway` — Heartbeat Monitor

```python
    async def _heartbeat_loop(self) -> None:
        """Heartbeat monitor task. Two-phase detection:

        Phase 1 (passive): No event for heartbeat_timeout_sec/2 → send reqCurrentTime().
        Phase 2 (active): No event for another heartbeat_timeout_sec/2 → declare dead.

        Suspends during DISCONNECTED/RECONNECTING states.
        Cancelled during intentional disconnect.
        """
```

### `IBKRGateway` — Kill Switch

```python
    def _enqueue_kill_signal(self) -> None:
        """Emergency kill switch bypass.

        Uses loop.call_soon_threadsafe() to set kill_switch_event.
        Callable from ANY thread. Only permitted use of call_soon_threadsafe
        in the codebase (scoped exception per tech_constraints.md §2).

        No shared state mutation beyond setting the asyncio.Event.
        Idempotent — subsequent calls are no-ops.
        """
```

### `IBKRGateway` — EWrapper Overrides

All callbacks preserve ibapi's exact signatures. Each pushes a structured event dict to `janus_queue.sync_q`:

```python
    # Connection callbacks
    def connectAck(self, **kwargs: Any) -> None: ...
    def nextValidId(self, orderId: int, **kwargs: Any) -> None: ...
    def connectionClosed(self, **kwargs: Any) -> None: ...

    # Error callback
    def error(
        self,
        reqId: TickerId,
        errorTime: int,
        errorCode: int,
        errorString: str,
        advancedOrderRejectJson: str = "",
        **kwargs: Any,
    ) -> None: ...

    # Market data callbacks
    def tickPrice(self, reqId: TickerId, tickType: int, price: float, attrib: Any, **kwargs: Any) -> None: ...
    def tickSize(self, reqId: TickerId, tickType: int, size: Any, **kwargs: Any) -> None: ...
    def historicalData(self, reqId: int, bar: BarData, **kwargs: Any) -> None: ...
    def historicalDataEnd(self, reqId: int, start: str, end: str, **kwargs: Any) -> None: ...

    # Order callbacks
    def orderStatus(
        self, orderId: int, status: str, filled: Any, remaining: Any,
        avgFillPrice: float, permId: int, parentId: int,
        lastFillPrice: float, clientId: int, whyHeld: str,
        mktCapPrice: float = 0.0, **kwargs: Any,
    ) -> None: ...
    def openOrder(
        self, orderId: int, contract: Contract, order: Any, orderState: Any, **kwargs: Any
    ) -> None: ...
    def openOrderEnd(self, **kwargs: Any) -> None: ...

    # Position callbacks
    def position(
        self, account: str, contract: Contract, pos: Any, avgCost: float, **kwargs: Any
    ) -> None: ...
    def positionEnd(self, **kwargs: Any) -> None: ...

    # Admin callbacks
    def currentTime(self, time_: int, **kwargs: Any) -> None: ...

    # Contract detail callbacks
    def contractDetails(self, reqId: int, contractDetails: Any, **kwargs: Any) -> None: ...
    def contractDetailsEnd(self, reqId: int, **kwargs: Any) -> None: ...
```

### `live.py` — Entry Point Signature

```python
def main() -> None:
    """Live trading system entry point.

    1. Parse --config CLI argument.
    2. Resolve config path via resolve_config_path().
    3. Load and validate config via load_and_validate_config().
    4. Call configure_logging() immediately after validation.
    5. Check for KILLSWITCH_{MODE} lockfile — exit(1) if present.
    6. Register SIGINT/SIGTERM handlers for graceful shutdown.
    7. Create LiveContext, IBKRGateway, run via asyncio.run().
    """
```

---

## Data Models

### Event Dict Schema

All events pushed to the janus queue follow this base pattern:

```python
{
    "type": str,        # From KNOWN_EVENT_TYPES
    "timestamp": datetime,  # UTC-aware, gateway-generated
    # ... event-specific fields
}
```

#### Pydantic Event Models (DEBUG-mode validation only)

Per Req 4 AC6: full Pydantic validation in DEBUG mode, lightweight assertion in production.

```python
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class BaseGatewayEvent(BaseModel):
    """Base model for all gateway events. DEBUG-mode validation only."""
    model_config = {"strict": True}
    type: str
    timestamp: datetime


class ConnectionEvent(BaseGatewayEvent):
    """Connected, connectionClosed, nextValidId events."""
    order_id: int | None = None  # Present only for nextValidId


class ErrorEvent(BaseGatewayEvent):
    """IBKR error event with full classification."""
    type: str = "error"
    req_id: int
    error_code: int
    error_string: str
    error_time: int
    severity: str
    error_policy: dict[str, Any]  # Serialized ErrorPolicy fields
    advanced_order_reject_json: str = ""


class TickPriceEvent(BaseGatewayEvent):
    """tickPrice callback event."""
    type: str = "tick_price"
    req_id: int
    tick_type: int
    price: float
    attribs: dict[str, bool] = Field(default_factory=dict)


class TickSizeEvent(BaseGatewayEvent):
    """tickSize callback event."""
    type: str = "tick_size"
    req_id: int
    tick_type: int
    size: float  # Converted from ibapi Decimal at boundary


class OrderStatusEvent(BaseGatewayEvent):
    """orderStatus callback event."""
    type: str = "order_status"
    order_id: int
    status: str
    filled: float
    remaining: float
    avg_fill_price: float
    perm_id: int
    parent_id: int
    last_fill_price: float
    client_id: int
    why_held: str
    mkt_cap_price: float = 0.0


class OpenOrderEvent(BaseGatewayEvent):
    """openOrder callback event."""
    type: str = "open_order"
    order_id: int
    contract: dict[str, Any]  # Serialized contract fields
    order: dict[str, Any]     # Serialized order fields
    order_state: dict[str, Any]  # Serialized order state


class PositionEvent(BaseGatewayEvent):
    """position callback event."""
    type: str = "position"
    account: str
    contract: dict[str, Any]
    position: float
    avg_cost: float


class HeartbeatTimeoutEvent(BaseGatewayEvent):
    """Heartbeat declared connection dead."""
    type: str = "heartbeat_timeout"
    last_event_timestamp: datetime
    silence_duration_seconds: float


class KillSwitchEvent(BaseGatewayEvent):
    """Kill switch activated."""
    type: str = "kill_switch_activated"
    source_thread: str


class ReconnectionEvent(BaseGatewayEvent):
    """Reconnection completed successfully."""
    type: str = "reconnection_complete"
    resubscribed_count: int


class FatalDisconnectEvent(BaseGatewayEvent):
    """Reconnection budget exhausted."""
    type: str = "tws_fatal_disconnect"
    budget_seconds: float
    attempts: int
```

### Consumer Registration Data

```python
@dataclass(frozen=True)
class _ConsumerEntry:
    """Internal registry entry for a registered consumer."""
    name: str
    queue: asyncio.Queue[dict[str, Any]]
    event_types: frozenset[str]
```

### Market Data Subscription Metadata

```python
@dataclass(frozen=True)
class _SubscriptionRecord:
    """Stored metadata for market data replay after reconnection."""
    req_id: int
    contract: Contract
    generic_tick_list: str
    snapshot: bool
    regulatory_snapshot: bool
```

---

## Thread Boundary Compliance

| Boundary | Mechanism | Rule |
|---|---|---|
| **Inbound** (ibapi → asyncio) | `janus_queue.sync_q.put()` on EClient thread → `await janus_queue.async_q.get()` on asyncio loop | Sole crossing mechanism for normal data flow |
| **Outbound** (asyncio → ibapi) | Direct `EClient.placeOrder()` etc. from asyncio thread | Thread-safe via ibapi's `Connection.lock` |
| **Emergency** (any thread → asyncio) | `loop.call_soon_threadsafe()` | ONLY for kill switch (`_enqueue_kill_signal`). Sets `asyncio.Event` — no shared state mutation |
| **Connect** (asyncio → blocking) | `asyncio.to_thread(EClient.connect, ...)` | ONLY permitted use of `asyncio.to_thread()` in gateway |

**Prohibited patterns enforced by this design:**
- No `asyncio.Queue.put()` from the ibapi thread
- No `threading.Lock` / `threading.Event` for cross-thread sync (except `RequestIdDispenser` per #13)
- No `asyncio.run_coroutine_threadsafe()`
- No `loop.call_soon_threadsafe()` for normal data flow
- No shared mutable state accessed from both threads without janus

---

## Configuration Schema

### New Fields in `IBKRConfig`

```python
class IBKRConfig(BaseModel):
    model_config = {"frozen": True}

    # Existing fields (unchanged)
    host: str = "127.0.0.1"
    port: int = Field(default=7497, ge=1, le=65535)
    client_id_live: int = Field(default=1, ge=0)
    client_id_paper: int = Field(default=2, ge=0)
    heartbeat_timeout_sec: int = Field(default=10, ge=4)  # CHANGED: ge=4 (was ge=1, DN-2)
    outbound_msg_rate_limit: int = Field(default=50, ge=1)
    trading_mode: Literal["live", "paper"] = "paper"

    # NEW fields for reconnection (Req 7)
    daily_restart_window_start: str = Field(
        default="23:40",
        pattern=r"^\d{2}:\d{2}$",
        description="Start of TWS daily restart window (HH:MM US/Eastern)"
    )
    daily_restart_window_end: str = Field(
        default="00:05",
        pattern=r"^\d{2}:\d{2}$",
        description="End of TWS daily restart window (HH:MM US/Eastern)"
    )
    daily_restart_tolerance_minutes: int = Field(
        default=10,
        ge=1,
        le=30,
        description="Extended reconnection budget during daily restart (minutes)"
    )

    # NEW validator: client_id_live != client_id_paper (Req 6 AC5)
    @model_validator(mode="after")
    def _validate_client_ids_differ(self) -> "IBKRConfig":
        if self.client_id_live == self.client_id_paper:
            raise ValueError(
                f"client_id_live ({self.client_id_live}) must differ from "
                f"client_id_paper ({self.client_id_paper}) for dual-process isolation"
            )
        return self
```

### config.yaml Additions

```yaml
ibkr:
  # ... existing fields ...
  daily_restart_window_start: "23:40"   # HH:MM US/Eastern
  daily_restart_window_end: "00:05"     # HH:MM US/Eastern (next day)
  daily_restart_tolerance_minutes: 10   # Extended reconnection budget
```

---

## Database/Ledger Schemas

Feature 4.1 does not create or modify any database tables. The gateway is a stateless connection manager — all persistence begins in Feature 4.5 (Virtual Ledger & State Persistence).

---

## Error Handling Matrix

### ErrorPolicy Action → Gateway Behavior Mapping (DN-4)

| `ErrorPolicy.action` | Gateway Behavior |
|---|---|
| `"log"` | Push error event to janus queue. No side effects. |
| `"raise"` | Push error event to janus. If fatal + `reqId == -1` (global) + state is `CONNECTED`: trigger reconnection. |
| `"halt"` | Push error event to janus. Log CRITICAL. Disconnect without entering reconnection loop. |
| `"retry"` | Push error event to janus. Downstream consumer handles retry logic using `ErrorPolicy.max_retries` and `backoff_seconds`. |
| `"truncate_and_resubmit"` | Push error event to janus. Downstream execution manager handles truncation. |

### Fallback Classification (unclassified codes)

| Condition | Severity | ErrorPolicy |
|---|---|---|
| `code < 2000` and not in `IBKR_ERROR_POLICIES` | `"fatal"` | `ErrorPolicy(severity="fatal", action="raise", alert_level="CRITICAL")` |
| `code >= 2000` and not in `IBKR_ERROR_POLICIES` | `"informational"` | `ErrorPolicy(severity="informational", action="log", alert_level="INFO")` |

### Severity → Log Level Mapping

| Severity | Log Level |
|---|---|
| `"fatal"` | `logging.ERROR` |
| `"transient"` | `logging.WARNING` |
| `"informational"` | `logging.INFO` |

### EWrapper Exception Safety (EC-9)

All EWrapper callback overrides wrap their body in a try/except that:
1. Catches `Exception` (not bare — specific to the callback scope).
2. Logs at ERROR with full traceback.
3. Does NOT crash the `EClient.run()` thread.
4. Does NOT push the internal exception to janus (it's a programming error, not an IBKR error).

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Closed Bars Only | N/A | Feature 4.1 is connection infrastructure. Bar construction and strategy delivery are Feature 4.3's responsibility. The gateway passes raw tick events to consumers without interpreting bar boundaries. |
| ☐ 1-Minute Atomic Baseline | N/A | Bar aggregation is Feature 4.3. The gateway does not aggregate bars. |
| ☐ UTC Normalization | ✅ PASS | All event dict `"timestamp"` fields use `datetime.now(tz=UTC)`. Reconnection window times are converted from US/Eastern to UTC internally. |
| ☐ Contiguous Index | N/A | DataFrame contiguity is Feature 4.3's responsibility. |
| ☐ Parquet Filename Metadata | N/A | No Parquet I/O in this feature. |
| ☐ Cross-Timeframe Verification | N/A | Aggregation verification is Feature 4.3. |
| ☐ Staleness Guard | N/A — but FORWARD-COMPAT note | Feature 4.3 will implement the staleness guard. The gateway's heartbeat monitor (Req 10) detects silent socket disconnections — a separate concern from data staleness. Feature 4.3 builds on top of the gateway's reconnection event to handle data staleness. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | ✅ PASS | Core design principle. All EWrapper callbacks → `sync_q.put()`. All outbound calls direct from asyncio via `Connection.lock`. |
| ☐ 3-Policy Order Lifecycle | N/A | Order lifecycle management is Feature 4.4. The gateway exposes `place_order()` / `cancel_order()` but does not interpret TIF policy. |
| ☐ GTC Bracket Children | N/A | Bracket enforcement is Feature 4.4. |
| ☐ 10-Gate Risk Matrix | N/A | Risk gates are Feature 4.4. |
| ☐ Signal Freshness Windows | N/A | Signal processing is Feature 5.1. |
| ☐ No-Fly Zone (Close) | N/A | Schedule enforcement is Feature 5.1. |
| ☐ Daily Strategy Wake | N/A | Strategy scheduling is Feature 5.1. |
| ☐ Write-Ahead Order Audit | N/A — but FORWARD-COMPAT note | Feature 4.4 implements write-ahead. The gateway's `place_order()` accepts an already-allocated `order_id` — it does NOT allocate IDs internally, preserving the caller's ability to persist before transmission. |
| ☐ PermId Tracking | N/A — but FORWARD-COMPAT note | Feature 4.5 implements PermId tracking. The gateway's `orderStatus` event dict includes `perm_id` as a top-level field, making it directly accessible to downstream consumers. |
| ☐ Decimal Money Path | N/A | No monetary calculations in the gateway. `tickSize` values are converted from ibapi's `Decimal` to `float` at the event dict boundary (signal layer uses `float64`). The execution layer (Feature 4.4) converts via `to_execution_decimal()` for the money path. |

---

## Test Boundary Design (Mock-First)

### External Boundary

The external boundary is the TCP socket connection to TWS/IB Gateway. Everything on this side of the boundary is testable with mocks:

| Component | Mock Strategy |
|---|---|
| `EClient.connect()` | Mock to control success/failure. Patch `isConnected()` return. |
| `EClient.run()` | Not called in unit tests. Events injected directly into `janus_queue.sync_q`. |
| `EClient.placeOrder()` etc. | Mock to assert call parameters. |
| `EWrapper` callbacks | Call directly on the gateway instance, assert events appear on `janus_queue.async_q`. |
| `serverVersion()` | Mock to return configurable version number. |
| `isConnected()` | Patch to control gateway state perception. |

### Test Tier Classification

| Tier | Tests |
|---|---|
| **Unit** | Event dict construction from EWrapper callbacks. Connection state machine transitions. Error classification + policy lookup. Consumer registration/deregistration. Dispatcher fan-out. Heartbeat timeout detection. Kill switch flag propagation. Reconnection backoff computation. Config validation (new fields). LiveContext construction + immutability. |
| **Integration (mocked boundary)** | Full connect → dispatch → disconnect lifecycle with mocked EClient. Reconnection cycle with simulated connectionClosed. Heartbeat probe → timeout → reconnection chain. Consumer backpressure (full queue → drop + warning). Kill switch during reconnection. |
| **Integration (live connection)** | TCP handshake with real TWS. Real `serverVersion()` check. `reqCurrentTime()` round-trip. Market data subscription flow. Deferred — marked `@pytest.mark.requires_tws`. |

### Mock Pattern (matches ResearchClient precedent)

```python
# Unit test example: verify error event construction
def test_error_callback_pushes_classified_event(gateway, janus_queue):
    """Call error() directly, assert event dict on async_q."""
    gateway.error(reqId=42, errorTime=1000, errorCode=162,
                  errorString="Pacing violation")
    event = janus_queue.sync_q.get_nowait()
    assert event["type"] == "error"
    assert event["error_code"] == 162
    assert event["severity"] == "transient"
```

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*



### Property 1: Thread Boundary Integrity (Event Dict Passthrough)

*For any* EWrapper callback invoked on the EClient thread with valid arguments, the structured event dict pushed to `janus_queue.sync_q` SHALL appear on `janus_queue.async_q` with identical content — no field modification, no field omission, no field addition between the sync push and async consumption.

**Validates: Requirements 4.2, 4.4**

### Property 2: Consumer Fan-Out Completeness

*For any* event dispatched through the Asyncio_Dispatcher and *for any* set of registered consumers, every consumer whose `event_types` filter set includes the event's `"type"` value SHALL receive exactly one copy of the event. No consumer SHALL receive events whose type is not in its filter set.

**Validates: Requirements 8.2, 8.3**

### Property 3: Connection State Machine Validity

*For any* sequence of connection lifecycle operations (connect, disconnect, connectionClosed, reconnect success, reconnect failure, kill switch), the IBKRGateway's `ConnectionState` SHALL only transition through the valid paths defined in the state machine diagram. No other state transitions SHALL occur.

**Validates: Requirements 3.1, 7.1, 7.8, 12.5**

### Property 4: Reconnection Backoff Monotonicity

*For any* reconnection cycle within a single budget window (RTH or daily restart), the delay sequence between successive attempts SHALL be monotonically non-decreasing, and the cumulative delay SHALL NOT exceed the active budget (30s for RTH, configurable for daily restart).

**Validates: Requirements 7.2**

### Property 5: Error Classification Determinism

*For any* IBKR error code, the classification via `IBKR_ERROR_POLICIES` lookup plus the fallback rule (code < 2000 → `"fatal"`, code ≥ 2000 → `"informational"`) SHALL return the same severity on every invocation. *For any* code present in `IBKR_ERROR_POLICIES`, the returned `ErrorPolicy` SHALL match the dict entry exactly.

**Validates: Requirements 9.1, 9.4**

### Property 6: Graceful Disconnect Idempotency

*For any* number of `disconnect()` calls N ≥ 1 on the same `IBKRGateway` instance, the second and subsequent calls SHALL be safe no-ops — no errors raised, no redundant `EClient.disconnect()` calls, and the final state SHALL be `DISCONNECTED`.

**Validates: Requirements 12.7**

### Property 7: Kill Switch Bypass Guarantee and Idempotency

*For any* number of `_enqueue_kill_signal()` calls N ≥ 1, the `kill_switch_event` SHALL be set after the first call and remain set. `reqGlobalCancel()` SHALL be called at most once (on the first call when state is `CONNECTED`). Subsequent calls SHALL be no-ops — no additional `reqGlobalCancel()`, no shared state mutation beyond the already-set `asyncio.Event`.

**Validates: Requirements 11.1, 11.5**

### Property 8: Consumer Backpressure Isolation

*For any* event dispatched when one or more consumers have full queues, the event SHALL still be delivered to all consumers with available queue capacity. A full queue on consumer A SHALL NOT prevent delivery to consumer B.

**Validates: Requirements 8.5**

### Property 9: Event Dict Schema Consistency

*For any* event dict pushed to the janus queue from any EWrapper callback, the dict SHALL contain a `"type"` key with a string value from `KNOWN_EVENT_TYPES` and a `"timestamp"` key with a UTC-aware `datetime` value. No event SHALL be pushed without these two fields.

**Validates: Requirements 4.2, 4.4**

### Property 10: Subscription State Preservation Across Reconnection

*For any* set of market data subscriptions active before a disconnect, and *for any* subscriptions explicitly cancelled during the outage, the set of `reqMktData()` calls issued after successful reconnection SHALL equal the active set minus the cancelled set.

**Validates: Requirements 7.4, 7.6**

### Property 11: CLI Extraction Backward Compatibility (Round-Trip)

*For any* name in the set of names previously importable via `from research import X`, the same import statement SHALL succeed after CLI extraction and resolve to the same function/class object (identity, not just equivalence).

**Validates: Requirements 1.4**

### Property 12: Outbound Call Rejection When Not Connected

*For any* outbound method call (`place_order`, `cancel_order`, `request_market_data`, etc.) and *for any* `ConnectionState` value other than `CONNECTED`, the method SHALL raise `IBKRConnectionError` without invoking the corresponding EClient method. Additionally, *for any* outbound call when `kill_switch_event` is set, the method SHALL raise `IBKRConnectionError`.

**Validates: Requirements 5.4, 11.3**

### Property 13: Config-Driven Connection Parameters

*For any* valid `IBKRConfig` with `trading_mode` set to `"live"` or `"paper"`, the `EClient.connect()` call SHALL use `client_id_live` when mode is `"live"` and `client_id_paper` when mode is `"paper"`, along with the configured `host` and `port`. No hardcoded connection parameters.

**Validates: Requirements 3.1, 6.1**

---

## Error Handling

### EWrapper Callback Exception Safety

Every EWrapper callback override wraps its body in a try/except structure:

```python
def someCallback(self, ..., **kwargs):
    try:
        event = { "type": "...", "timestamp": datetime.now(tz=UTC), ... }
        # DN-3: lightweight assertion in production mode
        assert "type" in event and "timestamp" in event
        self._janus_queue.sync_q.put(event)
        self._update_last_event_timestamp()
    except Exception:
        logger.error(
            "Unhandled exception in %s callback",
            "someCallback",
            exc_info=True,
            extra={"domain": "[SYSTEM.CORE]"},
        )
        # Do NOT re-raise — the EClient.run() thread must not crash
```

This pattern ensures:
- A bug in one callback does not crash the entire EClient.run() thread
- Internal exceptions are logged (not silenced — compliant with `tech_constraints.md` §6)
- The exception is NOT pushed to janus (it's a programming error, not an IBKR error)

### Reconnection Error Handling

The reconnection loop catches `IBKRConnectionError` and `Exception` per-attempt:
- `IBKRConnectionError` → expected failure, increment attempt counter, apply backoff
- `Exception` → unexpected failure, log at ERROR, treat as failed attempt

### Kill Switch During Reconnection (EC-11)

If `_enqueue_kill_signal()` is called while in `RECONNECTING` state:
1. Set `kill_switch_event` (prevent future outbound calls)
2. Abort the reconnection loop (break out of retry cycle)
3. Do NOT call `reqGlobalCancel()` (no TCP connection)
4. Transition to `DISCONNECTED`

### Production-Mode Event Assertion (DN-3)

In all logging levels (including production), each EWrapper callback includes a lightweight `assert "type" in event and "timestamp" in event` before `sync_q.put()`. This catches programming errors (missing key in a new override) with ~10ns overhead. Full Pydantic validation is only applied when `config.logging.level == "DEBUG"`.

### `advancedOrderRejectJson` Sanitization (DN-5)

The raw string from ibapi's `error()` callback is included as-is in the error event dict and logged to JSON lines. HTML-escaping for dashboard display is a Feature 6.2 concern — documented here for awareness, not implemented.

---

## Testing Strategy

### Property-Based Testing

This feature is suitable for property-based testing. The Hypothesis library (already a dev dependency at version 6.131.15) will be used. Each property test runs a minimum of 100 iterations.

**PBT Library**: `hypothesis`

### Dual Testing Approach

- **Unit tests**: Verify specific examples, edge cases, and error conditions. Focus on callback-to-event conversion, state machine transitions, config validation, and error classification.
- **Property tests**: Verify universal properties across all inputs. Focus on fan-out completeness, classification determinism, backoff monotonicity, idempotency, and schema consistency.

### Test Configuration

- Minimum 100 iterations per property test (Hypothesis default is 100, sufficient)
- Each property test tagged with: `# Feature: tws-gateway-janus-bridge, Property N: {property_text}`
- Property tests in `tests/unit/gateway/test_gateway_properties.py`
- Unit tests in `tests/unit/gateway/test_gateway.py`, `test_dispatcher.py`, `test_reconnection.py`, `test_heartbeat.py`, `test_context.py`
- Integration tests (mocked boundary) in `tests/unit/gateway/test_gateway_integration.py`
- Live connection tests in `tests/integration/gateway/test_gateway_live.py` (deferred, `@pytest.mark.requires_tws`)

### Tier Classification

| Tier | Test Files | Count Estimate |
|---|---|---|
| Unit (mock) | `test_gateway.py`, `test_dispatcher.py`, `test_reconnection.py`, `test_heartbeat.py`, `test_context.py`, `test_gateway_properties.py` | ~80–100 tests |
| Integration (mocked boundary) | `test_gateway_integration.py` | ~15–20 tests |
| Integration (live) | `tests/integration/gateway/test_gateway_live.py` | ~8–10 tests (deferred) |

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
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs) — Feature 4.1 has zero DB writes
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency (no Celery, no RabbitMQ, no distributed queues)
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications (no PagerDuty, no Opsgenie, no multi-channel orchestration) — Feature 6.1 concern; gateway exposes events on janus for the notifier to consume
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY — `RateLimiterProtocol` is a Protocol (not an ABC), and has zero implementations today. This is justified: it's a one-method typing interface (`acquire()`) that enables Feature 4.2 to inject its implementation without requiring gateway code changes. The protocol adds zero runtime cost and zero infrastructure.
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY
- [x] No generic middleware chains — explicit, named function calls only
- [x] No event bus abstractions — direct asyncio.Queue fan-out only. The dispatcher iterates registered consumers with explicit `put_nowait()` calls, not a pub/sub framework.
- [x] No ORM layers — raw SQLite with explicit SQL statements (no DB in this feature)
- [x] No multi-broker abstractions — ibapi is the sole broker interface

### Janus Queue Depth Monitoring (DN-1)

The gateway includes a periodic depth check (every 10 seconds) that logs WARNING if `janus_queue.sync_q.qsize()` exceeds the configurable `janus_depth_warning_threshold` (default: 10,000). This is a monitoring concern, not a flow-control mechanism — the queue remains unbounded (ibapi's bursty callback pattern makes bounded queues risky for data loss).

### Fan-Out Optimization Threshold (DN-6)

The dispatcher uses an O(N) scan across all registered consumers per event. At the current scale (10–15 consumers, <1000 events/sec), this is sub-microsecond per event. If consumer count grows past 50, an inverted index (`event_type → consumer set`) should be considered — but not built now. This note is documented for Feature 5.1 which adds the most consumers.

---

## Forward-Compatibility Check (§9a)

Features that list 4.1 as a dependency in the Build Order:

| Later Feature | Dependency Need | How This Design Accommodates |
|---|---|---|
| **4.2** — Order ID Dispenser & Rate Limiter | `nextValidId` event in janus; `RateLimiterProtocol` interface; gateway accepts rate limiter in constructor | ✅ `next_valid_id` event type defined in `KNOWN_EVENT_TYPES`. `RateLimiterProtocol` defined with `async acquire()`. Constructor accepts `rate_limiter: RateLimiterProtocol \| None`. |
| **4.3** — Live Market Data Feed & Bar Aggregator | Consumer registration for tick events; `request_market_data()` / `cancel_market_data()` outbound methods; tick events in janus | ✅ `tick_price` and `tick_size` in `KNOWN_EVENT_TYPES`. `register_consumer()` + `deregister_consumer()` API. `request_market_data()` / `cancel_market_data()` methods exposed. Subscription metadata stored for reconnection replay. |
| **4.4** — Execution Manager & Risk Gate | `place_order()` / `cancel_order()` outbound methods; `order_status` / `open_order` events; error events | ✅ All outbound methods exposed. `order_status`, `open_order`, `open_order_end`, `error` in `KNOWN_EVENT_TYPES`. `place_order()` accepts pre-allocated `order_id` (preserves write-ahead guarantee for 4.4). |
| **4.6** — Boot Reconciliation | `request_positions()` / `request_open_orders()` outbound methods; position/order events | ✅ Both methods exposed. `position`, `position_end`, `open_order`, `open_order_end` in `KNOWN_EVENT_TYPES`. |
| **5.4** — Kill Switch & Circuit Breakers | `_enqueue_kill_signal()` method; `kill_switch_event` asyncio.Event; `request_global_cancel()` | ✅ All three exposed. Kill switch bypasses janus via `call_soon_threadsafe()`. `kill_switch_event` is a public attribute readable by the risk module. |

No forward-compatibility gaps identified. The design accommodates all downstream consumers without over-building — each later feature will add its own business logic on top of these interfaces.

### Design-Phase Notes Disposition

| Note | Addressed In |
|---|---|
| DN-1: Janus queue depth monitoring | Anti-Overengineering section (periodic check, WARNING at threshold) |
| DN-2: Tighten `heartbeat_timeout_sec` to `ge=4` | Config schema section (`IBKRConfig` field constraint updated) |
| DN-3: Production-mode lightweight event assertion | Error Handling section (assert before `sync_q.put()`) |
| DN-4: ErrorPolicy action→behavior mapping | Error Handling Matrix section (complete mapping table) |
| DN-5: `advancedOrderRejectJson` sanitization | Error Handling section (documented as Feature 6.2 concern) |
| DN-6: Fan-out optimization threshold | Anti-Overengineering section (noted for Feature 5.1) |
| DN-7: Graceful disconnect event processing order | Forward-Compatibility section (Feature 5.5 owns ordered shutdown) |

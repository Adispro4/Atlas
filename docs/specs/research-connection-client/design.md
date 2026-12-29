# Design Document — Research Connection Client

## Overview

The Research Connection Client (`ResearchClient`) is a synchronous ibapi connection wrapper providing `research.py` with blocking access to IBKR's historical data and contract details APIs. It encapsulates the ibapi hybrid threading model (EReader thread + EClient.run() message loop) behind two public methods, handling connection lifecycle, error classification, and request ID allocation internally.

This is a **purely synchronous, threading-based** module. No asyncio, no janus queue, no event loop. The main thread blocks on `queue.Queue.get()` while EWrapper callbacks push results from the message loop thread.

---

## Architecture

### Global System Integration Matrix

#### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/core/config.py` | `IBKRConfig` sub-model | Constructor injection | Frozen Pydantic model |
| `src/core/request_ids.py` | `RequestIdDispenser` | Constructor injection | Thread-safe counter |
| `pythonclient/ibapi/` | EWrapper callbacks, BarData, ContractDetails | ibapi internal queue → EClient.run() → callbacks | Native ibapi types |
| TWS / IB Gateway | TCP socket data | ibapi Connection layer | Binary protocol |

#### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/data/historical/downloader.py` (Feature 2.2) | `list[dict]` (canonical bars) | Direct method call return value | `{"timestamp": datetime, "open": float, ...}` |
| `src/data/historical/downloader.py` (Feature 2.2) | `list[ContractDetails]` | Direct method call return value | Native ibapi `ContractDetails` objects |
| `research.py` | Connection lifecycle | Context manager protocol | `with ResearchClient(...) as client:` |

#### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| None | N/A | N/A | This feature is stateless — no database, no persistent state |

#### New Interfaces Introduced

| Interface | Consumer | Notes |
|---|---|---|
| `ResearchClient.connect()` / `disconnect()` | Feature 2.2 Historical Data Downloader | Lifecycle management |
| `ResearchClient.fetch_historical_data()` | Feature 2.2 Historical Data Downloader | One-shot historical bar retrieval |
| `ResearchClient.fetch_contract_details()` | Feature 2.2 Historical Data Downloader | Contract metadata retrieval |
| `RequestIdDispenser` (in `src/core/request_ids.py`) | Feature 2.2, Feature 4.1 (live gateway) | Shared ID allocation primitive |
| `IBKRConnectionError` (in `src/core/errors.py`) | Feature 2.2, Feature 4.1 | Connection failure exception |

---

## Components and Interfaces

### Module Architecture — Files Created/Modified

| File | Action | Responsibility |
|---|---|---|
| `src/core/request_ids.py` | **CREATE** | `RequestIdDispenser` class — thread-safe monotonic ID allocator |
| `src/core/errors.py` | **MODIFY** | Add `IBKRConnectionError(IBKRError)`, populate `IBKR_ERROR_CLASSIFICATION` |
| `src/core/__init__.py` | **MODIFY** | Export `IBKRConnectionError`, `RequestIdDispenser` |
| `src/data/__init__.py` | **CREATE** | Package init with `__all__` exporting `ResearchClient` |
| `src/data/research_client.py` | **CREATE** | `ResearchClient(EWrapper, EClient)` — main connection class |

### Class Hierarchy

```
ibapi.wrapper.EWrapper ─┐
                        ├─── ResearchClient (multiple inheritance, exempt per system_standards.md §2)
ibapi.client.EClient ───┘

Exception
└── IBKRError
    └── IBKRConnectionError
```

### Thread Model Diagram

```
Thread: Main (research.py caller)
  │
  ├── client.connect()
  │     ├── EClient.connect(host, port, clientId)  [starts EReader thread internally]
  │     ├── starts Message_Loop_Thread (daemon, name="ibapi-msg-loop")
  │     └── blocks on threading.Event waiting for nextValidId callback
  │
  ├── client.fetch_historical_data(...)
  │     ├── dispenser.next() → req_id
  │     ├── EClient.reqHistoricalData(req_id, ...)
  │     └── blocks on Response_Queue.get(timeout=60)
  │           ← historicalData callbacks push bars
  │           ← historicalDataEnd pushes sentinel
  │
  └── client.disconnect()
        ├── EClient.disconnect() [closes socket, EReader exits]
        └── Message_Loop_Thread.join(timeout=5)

Thread: EReader (ibapi-owned, started by EClient.connect)
  socket.recv() → frame → ibapi internal queue.Queue

Thread: ibapi-msg-loop (our daemon thread, runs EClient.run())
  ibapi queue.Queue.get() → decode → EWrapper callbacks
    ├── historicalData() → Response_Queue.put(bar_dict)
    ├── historicalDataEnd() → Response_Queue.put(END_SENTINEL)
    ├── error() → Response_Queue.put(error_signal) or log
    ├── contractDetails() → Response_Queue.put(details)
    ├── contractDetailsEnd() → Response_Queue.put(END_SENTINEL)
    ├── nextValidId() → threading.Event.set()
    └── connectionClosed() → Response_Queue.put(DISCONNECT_SENTINEL)
```

---

### Function & Method Signatures

#### `src/core/request_ids.py`

```python
import threading


class RequestIdDispenser:
    """Thread-safe monotonically increasing request ID allocator.

    # threading.Lock acceptable here: protects atomic counter,
    # not application state (see tech.md §2 exception)
    """

    def __init__(self, start_id: int = 1000) -> None: ...

    def next(self) -> int:
        """Allocate and return the next unique request ID. Thread-safe."""
        ...

    @property
    def current(self) -> int:
        """Return the last allocated ID (for persistence on shutdown)."""
        ...
```

#### `src/core/errors.py` — Additions

```python
class IBKRConnectionError(IBKRError):
    """Raised on fatal connection failures (handshake, socket, timeout)."""

    def __init__(self, message: str, original_error: Exception | None = None) -> None: ...


# Populated error classification dict
IBKR_ERROR_CLASSIFICATION: dict[int, str] = {
    162: "transient",
    321: "transient",
    326: "fatal",
    354: "fatal",
    366: "informational",
    2104: "informational",
    2106: "informational",
    2158: "informational",
}
```

#### `src/data/research_client.py`

```python
import logging
import queue
import threading
from datetime import datetime, timezone
from typing import Any

from ibapi.client import EClient
from ibapi.common import BarData, TickerId
from ibapi.contract import Contract, ContractDetails
from ibapi.wrapper import EWrapper

from src.core.config import IBKRConfig
from src.core.errors import IBKRConnectionError, IBKRError, IBKR_ERROR_CLASSIFICATION
from src.core.request_ids import RequestIdDispenser


logger = logging.getLogger(__name__)


class ResearchClient(EWrapper, EClient):
    """Synchronous ibapi connection wrapper for research.py.

    Provides blocking access to historical data and contract details APIs.
    Uses standard ibapi multiple-inheritance pattern (exempt per system_standards.md §2).

    Parameters
    ----------
    config : IBKRConfig
        Validated IBKR connection configuration (host, port, client IDs, trading_mode).
    request_id_dispenser : RequestIdDispenser
        Thread-safe ID allocator for all ibapi requests.
    """

    def __init__(self, config: IBKRConfig, request_id_dispenser: RequestIdDispenser) -> None: ...

    # ── Lifecycle ────────────────────────────────────────────────────────

    def connect(self) -> None:
        """Connect to TWS/IB Gateway. Blocks until handshake completes.

        Raises
        ------
        IBKRConnectionError
            On socket failure, handshake timeout (10s), or thread creation failure.
        """
        ...

    def disconnect(self) -> None:
        """Disconnect from TWS. Joins message loop thread (5s timeout).

        Safe to call multiple times. No-op if not connected.
        """
        ...

    def __enter__(self) -> "ResearchClient": ...
    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool: ...

    # ── Public API ───────────────────────────────────────────────────────

    def fetch_historical_data(
        self,
        contract: Contract,
        end_datetime: str,
        duration_str: str,
        bar_size: str,
        what_to_show: str = "TRADES",
        use_rth: int = 1,
    ) -> list[dict]:
        """Request historical OHLCV bars. Blocks until complete or timeout.

        Parameters
        ----------
        contract : Contract
            ibapi Contract object specifying the instrument.
        end_datetime : str
            IBKR-formatted datetime string ("YYYYMMDD HH:mm:ss TZ" or "").
        duration_str : str
            Duration string (e.g., "1 Y", "1 W", "3600 S").
        bar_size : str
            Bar size setting (e.g., "1 day", "5 mins").
        what_to_show : str
            Data type (default: "TRADES").
        use_rth : int
            1 = regular trading hours only, 0 = all hours.

        Returns
        -------
        list[dict]
            List of canonical bar dicts with keys:
            timestamp (datetime UTC), open, high, low, close, volume (all float).
            Empty list if error 366 (no data for period).

        Raises
        ------
        IBKRError
            On fatal error (code 354) or transient error after retry exhaustion.
        IBKRConnectionError
            On mid-request socket disconnect or timeout.
        """
        ...

    def fetch_contract_details(self, contract: Contract) -> list[ContractDetails]:
        """Request contract details. Blocks until complete or timeout (30s).

        Parameters
        ----------
        contract : Contract
            ibapi Contract object (may be partial/ambiguous).

        Returns
        -------
        list[ContractDetails]
            All matching contract details. Empty list if none match.

        Raises
        ------
        IBKRError
            On fatal or transient errors.
        IBKRConnectionError
            On mid-request socket disconnect or timeout.
        """
        ...

    # ── EWrapper Overrides ───────────────────────────────────────────────

    def error(
        self,
        reqId: TickerId,
        errorTime: int,
        errorCode: int,
        errorString: str,
        advancedOrderRejectJson: str = "",
    ) -> None: ...

    def historicalData(self, reqId: int, bar: BarData) -> None: ...
    def historicalDataEnd(self, reqId: int, start: str, end: str) -> None: ...
    def contractDetails(self, reqId: int, contractDetails: ContractDetails) -> None: ...
    def contractDetailsEnd(self, reqId: int) -> None: ...
    def connectAck(self) -> None: ...
    def nextValidId(self, orderId: int) -> None: ...
    def connectionClosed(self) -> None: ...
```

---

## Data Models

### No New Pydantic Schemas

This feature does not introduce new Pydantic data models. It operates with:
- **Input**: `IBKRConfig` (existing, from `src/core/config.py`) — already validated at startup
- **Output**: Plain `dict` (canonical bar schema) and native ibapi `ContractDetails` objects
- **Internal**: Sentinel objects on `queue.Queue` for inter-thread signaling

The Pydantic validation boundary is at the config layer (already validated before `ResearchClient` is instantiated). The research client operates below the Pydantic boundary — it produces raw data that the downstream Historical Data Downloader (Feature 2.2) will validate before storage.

### Canonical Bar Dict Schema (Output Format)

```python
{
    "timestamp": datetime(2024, 3, 15, 20, 0, 0, tzinfo=timezone.utc),  # UTC datetime
    "open": 172.50,      # float64
    "high": 173.20,      # float64
    "low": 171.80,       # float64
    "close": 172.95,     # float64
    "volume": 1234567.0, # float64 (converted from Decimal)
}
```

### Internal Queue Message Types

```python
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class _BarDataSignal:
    """Carries a single converted bar from the message loop to the main thread."""
    req_id: int
    bar: dict  # Canonical bar dict: {timestamp, open, high, low, close, volume}


@dataclass(frozen=True)
class _EndSignal:
    """Marks successful completion of a request."""
    req_id: int


@dataclass(frozen=True)
class _ErrorSignal:
    """Carries an error from the message loop thread to the main thread."""
    req_id: int
    error_code: int
    error_string: str


@dataclass(frozen=True)
class _ContractDetailsSignal:
    """Carries a single ContractDetails object from the message loop to the main thread."""
    req_id: int
    details: Any  # ibapi ContractDetails object


@dataclass(frozen=True)
class _DisconnectSignal:
    """Poison pill pushed on socket death (connectionClosed callback)."""
    pass
```

---

## Thread Boundary Compliance

| Check | Status | Justification |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | **N/A** | This is a synchronous research module. No asyncio, no janus. Uses `queue.Queue` for inter-thread communication (msg-loop → main thread). |
| ☐ No shared mutable state across threads | **PASS** | `queue.Queue` is the sole communication channel. `RequestIdDispenser` uses `threading.Lock` (acceptable per spec_phase_issues.md #13). |
| ☐ EReader thread unmodified | **PASS** | ibapi starts EReader internally via `EClient.connect()`. We never touch it. |
| ☐ EClient.run() on dedicated thread | **PASS** | Runs on `ibapi-msg-loop` daemon thread we create. |
| ☐ No asyncio primitives | **PASS** | Pure threading + queue.Queue + threading.Event. |

---

## Database/Ledger Schemas

None. This feature is stateless — no database reads or writes. Request ID persistence (for cross-session collision avoidance) is the responsibility of the `research.py` entry point orchestrating the client, not the client itself.

---

## Resource Cleanup Sequence

The `disconnect()` method and `__exit__` context manager enforce the following deterministic cleanup order. This sequence applies identically whether triggered by explicit `disconnect()`, context manager exit, or mid-request exception:

```
STEP 1: Close socket
  └── EClient.disconnect()
      ├── Closes the TCP socket (Connection.disconnect())
      ├── EReader thread detects closed socket → exits its recv loop
      └── EClient.run() loop sees isConnected()=False → exits naturally

STEP 2: Join message loop thread
  └── Message_Loop_Thread.join(timeout=5)
      ├── SUCCESS: Thread terminated cleanly
      └── TIMEOUT: Log WARNING, proceed (thread is daemon — will not block process exit)

STEP 3: Drain response queue (discard stale signals)
  └── while not Response_Queue.empty(): Response_Queue.get_nowait()
      └── Prevents stale _BarDataSignal/_ErrorSignal leaking into future requests

STEP 4: Reset internal state
  └── Clear active request tracking dict
  └── Reset connection flags (_connected, _handshake_complete)
```

**Exception safety**: If any step raises an unexpected exception, subsequent steps still execute (try/finally chain). The context manager's `__exit__` always calls `disconnect()` regardless of exception state and does not suppress exceptions (`return False`).

**Mid-request cleanup**: If a `_DisconnectSignal` is received during `fetch_historical_data()` or `fetch_contract_details()`, the method:
1. Discards all partial data collected for the active request
2. Removes the request ID from tracking
3. Raises `IBKRConnectionError` to the caller
4. The caller's `finally` block or context manager then triggers the full cleanup sequence above

---

## Configuration Schema

No new configuration keys. The `ResearchClient` reads from the existing `IBKRConfig` sub-model:

| Key | Type | Default | Used For |
|---|---|---|---|
| `ibkr.host` | `str` | `"127.0.0.1"` | TWS/Gateway host |
| `ibkr.port` | `int` | `7497` | TWS/Gateway port |
| `ibkr.client_id_live` | `int` | `1` | Client ID when `trading_mode == "live"` |
| `ibkr.client_id_paper` | `int` | `2` | Client ID when `trading_mode == "paper"` |
| `ibkr.trading_mode` | `str` | `"paper"` | Selects which client_id to use |

---

## Error Handling

| Error Source | Error Code | Classification | Recovery Action |
|---|---|---|---|
| `EClient.connect()` exception | N/A | Fatal | Raise `IBKRConnectionError`, halt |
| `nextValidId` timeout (10s) | N/A | Fatal | Raise `IBKRConnectionError`, halt |
| Message loop thread creation failure | N/A | Fatal | Call `EClient.disconnect()`, raise `IBKRConnectionError` |
| `fetch_*()` called when not connected | N/A | Fatal | Raise `IBKRConnectionError` immediately (pre-check guard) |
| IBKR error 162 (pacing violation) | 162 | Transient | Backoff 60s, retry once (2 attempts max), then raise `IBKRError` |
| IBKR error 321 (server validation) | 321 | Transient | Backoff 30s, retry up to 3× (4 attempts max), then raise `IBKRError` |
| IBKR error 326 (client ID in use) | 326 | Fatal | Raise `IBKRConnectionError` immediately, no retry |
| IBKR error 354 (not subscribed) | 354 | Fatal | Raise `IBKRError` immediately, no retry |
| IBKR error 366 (no data found) | 366 | Informational | Return empty list, no exception |
| IBKR errors 2104, 2106, 2158 | 2104+ | Informational | Log at INFO, no action |
| Unclassified code < 2000 | varies | Fatal (for request) | Log WARNING, raise `IBKRError` for active request |
| Unclassified code >= 2000 | varies | Informational | Log INFO, ignore |
| Socket disconnect mid-request | N/A | Fatal | `connectionClosed()` pushes poison pill, `IBKRConnectionError` raised |
| Response timeout (60s hist, 30s contract) | N/A | Fatal | Raise `IBKRConnectionError` |
| `error()` with reqId=-1 | varies | N/A | Log at appropriate level, do not affect active requests |

### Retry Logic Detail (Historical Data Only)

```
Error 162 (pacing):
  Attempt 1 → error received → discard partial bars → sleep 60s → retry full request
  Attempt 2 → error received → raise IBKRError(162, "transient")

Error 321 (server validation):
  Attempt 1 → error received → sleep 30s → retry
  Attempt 2 → error received → sleep 30s → retry
  Attempt 3 → error received → sleep 30s → retry
  Attempt 4 → raise IBKRError(321, "transient")
```

Contract details requests do NOT retry (not pacing-sensitive).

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
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings) — N/A, no file I/O in this module
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs) — N/A, stateless module
- [x] YAML for configuration (no etcd, no Consul, no config servers) — uses existing config
- [x] asyncio for concurrency (no Celery, no RabbitMQ, no distributed queues) — N/A, synchronous module
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications (no PagerDuty, no Opsgenie, no multi-channel orchestration) — N/A, no notifications
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY
- [x] No generic middleware chains — explicit, named function calls only
- [x] No event bus abstractions — direct queue.Queue for thread communication
- [x] No ORM layers — N/A, no database access
- [x] No multi-broker abstractions — ibapi is the sole broker interface

### Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Closed Bars Only | **N/A** | This client returns raw bars to the caller. It does not feed strategies directly. Bar completeness is the consumer's concern (Feature 2.2). |
| ☐ 1-Minute Atomic Baseline | **N/A** | The client accepts any `bar_size` parameter. Aggregation logic lives in Feature 4.3. |
| ☐ UTC Normalization | **PASS** | `BarData.date` (Unix epoch string when `formatDate=2`) is converted to UTC `datetime` at ingestion boundary inside `historicalData()` callback. |
| ☐ Contiguous Index | **N/A** | Client returns a flat list of bars. Index contiguity is enforced by the downstream consumer. |
| ☐ Parquet Filename Metadata | **N/A** | No Parquet I/O in this module. |
| ☐ Cross-Timeframe Verification | **N/A** | No aggregation in this module. |
| ☐ Staleness Guard | **N/A** | No live streaming. One-shot historical requests only. |

### Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | **N/A** | Synchronous module, no asyncio event loop. |
| ☐ 3-Policy Order Lifecycle | **N/A** | No order submission. |
| ☐ GTC Bracket Children | **N/A** | No order submission. |
| ☐ 10-Gate Risk Matrix | **N/A** | No order submission. |
| ☐ Signal Freshness Windows | **N/A** | No signal generation. |
| ☐ No-Fly Zone (Close) | **N/A** | No order submission. |
| ☐ Daily Strategy Wake | **N/A** | No strategy execution. |
| ☐ Write-Ahead Order Audit | **N/A** | No order submission. |
| ☐ PermId Tracking | **N/A** | No order tracking. |
| ☐ Decimal Money Path | **N/A** | No monetary calculations. Data is float64 OHLCV for historical research. |



---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Config-driven client ID selection

*For any* valid `IBKRConfig` instance, when `trading_mode == "paper"` the selected client ID SHALL equal `client_id_paper`, and when `trading_mode == "live"` the selected client ID SHALL equal `client_id_live`. No other field of the config affects client ID selection.

**Validates: Requirements 1.1**

### Property 2: Exception wrapping uniformity

*For any* exception raised by `EClient.connect()` (including `socket.error`, `socket.timeout`, `OSError`, `ConnectionRefusedError`, and any other `Exception` subclass), the `ResearchClient.connect()` method SHALL raise `IBKRConnectionError` wrapping the original error, never propagating the raw exception to the caller.

**Validates: Requirements 1.5**

### Property 3: Request ID allocation monotonicity and uniqueness

*For any* `RequestIdDispenser` with configurable `start_id`, and *for any* sequence of N concurrent allocations across M threads, all returned IDs SHALL be unique, strictly monotonically increasing, and every value SHALL be >= `start_id`.

**Validates: Requirements 5.2, 5.3, 5.7, 3.1, 4.1**

### Property 4: BarData to canonical dict conversion preserves data

*For any* valid `BarData` object with `formatDate=2` (Unix epoch string), the conversion to a canonical bar dict SHALL produce a dict where: `timestamp` is a UTC-aware `datetime` equal to the epoch value, `open/high/low/close` are identical float values to the BarData fields, and `volume` is `float(bar.volume)` (Decimal → float conversion).

**Validates: Requirements 3.4, 3.9**

### Property 5: Error code classification correctness

*For any* IBKR error code, the classification function SHALL return: `"transient"` for codes 162 and 321, `"fatal"` for codes 326 and 354, `"informational"` for codes 366, 2104, 2106, and 2158, `"fatal"` for any unclassified code < 2000, and `"informational"` for any unclassified code >= 2000.

**Validates: Requirements 6.1**

---

## Testing Strategy

### Property-Based Testing (Hypothesis)

This feature is suitable for property-based testing. The core logic contains pure functions and data transformations with clear input/output behavior and universal properties that hold across wide input spaces.

**Library**: [Hypothesis](https://hypothesis.readthedocs.io/) (already in use per `.hypothesis/` directory in project root)

**Configuration**: Minimum 100 iterations per property test.

**Tag format**: `# Feature: research-connection-client, Property N: <property_text>`

| Property | Test Target | Generator Strategy |
|---|---|---|
| Property 1 | Client ID selection logic | Generate random `IBKRConfig` with `trading_mode ∈ {"live", "paper"}`, random port/host/client_ids |
| Property 2 | Exception wrapping in `connect()` | Generate random `Exception` subclass instances, mock `EClient.connect` to raise them |
| Property 3 | `RequestIdDispenser` thread safety | Generate random `start_id` (1–100000), random N allocations (1–1000), random M threads (1–10) |
| Property 4 | Bar conversion function | Generate random `BarData` objects with valid float OHLC, Decimal volume, Unix epoch date strings |
| Property 5 | Error classification function | Generate random error codes (0–10000), verify against classification rules |

### Unit Tests (Example-Based)

Unit tests cover specific scenarios, integration points, and edge cases not suited for property testing:

| Test Area | Coverage |
|---|---|
| Connection lifecycle | `connect()` success, timeout, socket failure, thread failure |
| Disconnect | Normal, double-disconnect, thread join timeout |
| Context manager | Normal exit, exception exit |
| Historical data | Full flow (mock callbacks), empty result (366), timeout |
| Contract details | Full flow, empty result, timeout |
| Retry logic | Error 162 backoff + retry, error 321 retry exhaustion |
| Fatal errors | Error 354 immediate raise, unclassified < 2000 |
| Disconnect detection | `connectionClosed()` poison pill unblocks main thread |
| Partial data discard | Transient error after partial bars discards and retries |
| Request ID cleanup | IDs removed from tracking after completion/error |
| Constructor validation | `TypeError` on invalid config/dispenser |
| Logging compliance | Domain tag, correct levels per event type |

### Integration Tests

Integration tests with a mock TWS (simulating ibapi's behavior at the socket level) are deferred to Feature 2.2, which exercises the full download pipeline. The Research Client's unit tests use mock patching of `EClient` methods and simulated EWrapper callback invocations.

### Static Analysis

- `ruff check` — no print statements, no banned imports
- Verify `EWrapper` callback signatures match ibapi source
- Verify mandated comment in `RequestIdDispenser`
- Verify no `SystemConfig` import in `research_client.py`

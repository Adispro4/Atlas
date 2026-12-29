# Design Document

## Feature 4.4: Execution Manager & Risk Gate

---

## Overview

Feature 4.4 implements the live execution engine sitting between the strategy dispatcher (Feature 5.1, planned) and the TWS gateway (Feature 4.1, built). It receives validated signals from strategies, evaluates them through a 10-gate sequential risk pipeline, constructs bracket orders with dynamic stop-loss and take-profit levels, and submits them to IBKR via the gateway's outbound methods.

The feature creates the `src/execution/` package containing two modules:

- **`execution.py`** — `ExecutionManager` (signal intake, order construction, fill processing), `VirtualLedger` (in-memory per-strategy position tracking), `VirtualPosition` and `OrderResult` data models.
- **`risk.py`** — `RiskGate` (10-gate sequential validation), `GateResult` data model, `BracketPolicy` enum.

A pre-task adds `place_emergency_order()` and `request_emergency_global_cancel()` to `src/gateway/gateway.py` for kill-switch liquidation bypass.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/gateway/gateway.py` | Order submission | Async method call: `gateway.place_order(order_id, contract, order)` | `order_id: int`, `contract: Any` (ibapi Contract), `order: Any` (ibapi Order). Returns `None`. Raises `IBKRConnectionError` if disconnected or kill switch set. Internally acquires rate limiter token. | ✅ Lines 1150–1168 |
| `src/gateway/gateway.py` | Order cancellation | Async method call: `gateway.cancel_order(order_id, order_cancel)` | `order_id: int`, `order_cancel: Any` (ibapi OrderCancel, created internally if None). Returns `None`. | ✅ Lines 1170–1183 |
| `src/gateway/gateway.py` | Global cancel | Async method call: `gateway.request_global_cancel()` | No parameters. Returns `None`. Creates `OrderCancel()` internally. Raises `IBKRConnectionError` if disconnected or kill switch set. | ✅ Lines 1240–1247 |
| `src/gateway/gateway.py` | Order status events | Janus async_q → dispatcher → execution manager callback | `dict` with keys: `type="order_status"`, `timestamp: datetime`, `order_id: int`, `status: str`, `filled: float`, `remaining: float`, `avg_fill_price: float`, `perm_id: int`, `parent_id: int`, `last_fill_price: float`, `client_id: int`, `why_held: str`, `mkt_cap_price: float` | ✅ Lines 582–624 (orderStatus callback) |
| `src/gateway/order_ids.py` | Order ID allocation | Synchronous method call: `dispenser.allocate(count) -> tuple[int, ...]` | Returns tuple of `count` consecutive ascending ints. Protected by `threading.Lock`. Safe to call from asyncio thread. | ✅ Lines 197–229 |
| `src/gateway/rate_limiter.py` | Rate limiter advisory check | Property access: `limiter.pending_count -> int`, `limiter.tokens_available -> float` | `pending_count`: O(n) scan, sub-μs at ≤50 waiters. `tokens_available`: triggers lazy refill + waiter wake. `_queue_depth_threshold: int` (constructor param, default 25). | ✅ Lines 165–172, 175–188 |
| `src/core/precision.py` | Float→Decimal conversion | Function call: `to_execution_decimal(value, *, quantize=None, epsilon=1e-10) -> Decimal` | Accepts `float \| np.floating`. Raises `PrecisionError` on NaN, Inf. Returns `Decimal("0")` for negative zero. | ✅ Lines 34–101 |
| `src/core/context.py` | Infrastructure dependencies | Constructor injection: `LiveContext` frozen dataclass | Fields: `config: SystemConfig`, `janus_queue`, `request_id_dispenser`, `audit_db_path: Path \| None`, `state_db_path: Path \| None`, `notifier: object \| None`, `order_id_dispenser: OrderIdDispenser \| None`, `rate_limiter: RateLimiterProtocol \| None`. | ✅ Lines 33–70 |
| `src/core/config.py` | Risk thresholds | `SystemConfig.risk: RiskConfig` (frozen Pydantic) | `per_strategy_max_notional_usd: float`, `per_strategy_max_contracts: int`, `max_position_size_usd: float`, `concentration_limit_pct: float`. | ✅ Lines 91–102 |
| `src/core/config.py` | Execution lifecycle | `SystemConfig.execution: ExecutionConfig` (frozen Pydantic) | `lifecycle_policy: Literal["market_close", "indefinite", "time_bound"]`, `time_bound_default_seconds: int` (default 30, ge=1). | ✅ Lines 318–323 |
| `src/core/contracts.py` | Contract models | Constructor parameter to `submit_signal()` | `ContractModel = EquityContract \| FutureContract \| OptionContract \| ForexContract`. Each has `to_ibapi_contract() -> object`. All frozen Pydantic. | ✅ Lines 174–176 |
| `src/core/errors.py` | Error classification | Dict lookup: `IBKR_ERROR_POLICIES[code] -> ErrorPolicy` | `ErrorPolicy(frozen=True)`: `severity`, `max_retries`, `backoff_seconds`, `action`, `alert_level`. Execution codes: 110, 201, 202, 203, 399, 404, 434, 10147. | ✅ Lines 254–273 |
| `src/strategy/models.py` | Signal validation | Pydantic model: `SignalOutput` (`strict=True`) | `signal: int [-1,1]`, `confidence: float [0,1]`, `target_position_size: float ≥ 0`, `metadata: SignalMetadata` (has `stop_loss_price: float > 0`, `take_profit_price: float > 0`). | ✅ Lines 82–103 |
| `src/strategy/base.py` | Strategy interface | Method call: `strategy.on_fill(fill_event: dict[str, object]) -> None` | Informational callback. Return value ignored. Strategy name regex: `NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")`, `NAME_MAX_LENGTH = 64`. | ✅ Lines 39–40, 141–155 |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/execution/execution.py` → `src/gateway/gateway.py` | Order submission | `await gateway.place_order(order_id, contract, order)` | ibapi Contract + Order objects | ✅ Built |
| `src/execution/execution.py` → `audit.sqlite` | Order audit records | Synchronous `sqlite3` INSERT/UPDATE | `order_audit` table rows (§Database Schemas) | NEW — created by this feature |
| Feature 4.5 (Virtual Ledger Persistence) | Position state | `VirtualLedger.get_position()` / `get_all_positions()` public API | `VirtualPosition` frozen dataclass. Feature 4.5 adds SQLite persistence behind the same API. | PLANNED — not yet implemented |
| Feature 4.6 (Boot Reconciliation) | Order audit rows + virtual positions | SQLite query: `SELECT FROM order_audit WHERE status IN (...)` + `VirtualLedger` API | `order_audit` table + `VirtualPosition` interface | PLANNED — not yet implemented |
| Feature 5.1 (Strategy Dispatcher) | Signal submission | `await execution_manager.submit_signal(...)` | `OrderResult` return value | PLANNED — not yet implemented |
| Feature 5.2 (Capital Allocation) | Capital reservation check | Injectable `CapitalReservationChecker` protocol (Gate 7) | `check(strategy_name, notional) -> bool` | PLANNED — not yet implemented |
| Feature 5.4 (Kill Switch) | Emergency liquidation | `await execution_manager.liquidate_all()` | Reads `VirtualLedger.get_all_positions()`, submits emergency orders | PLANNED — not yet implemented |
| Feature 5.5 (Graceful Shutdown) | State snapshot | `VirtualLedger.get_all_positions()` | Reads current position state for final persistence | PLANNED — not yet implemented |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `audit.sqlite` | `order_audit` | INSERT `PENDING_SUBMIT` | Before every `place_order()` call (write-ahead) |
| `audit.sqlite` | `order_audit` | UPDATE status, perm_id, fill quantities | On every `order_status` callback from gateway |
| `audit.sqlite` | `order_audit` | UPDATE `BURNED` | Startup: rows with `PENDING_SUBMIT` and no `perm_id` |
| In-memory | `VirtualLedger._positions` | UPDATE quantity, avg_entry, PnL | On confirmed fill callback only (`filled > 0`) |
| In-memory | `VirtualLedger._positions` | INSERT (auto-create FLAT) | First signal for unknown strategy+symbol pair |

---

## Architecture

### Pre-Task: Gateway Emergency Methods

Add to `src/gateway/gateway.py`:

- `place_emergency_order(order_id, contract, order)` — Identical to `place_order()` but calls `_check_emergency_preconditions()` instead, which checks connection state and rate limiter but **skips** the kill switch guard.
- `request_emergency_global_cancel()` — Identical to `request_global_cancel()` but skips the kill switch guard.
- `_check_emergency_preconditions(method_name)` — Like `_check_outbound_preconditions()` but without the `kill_switch_event.is_set()` check.

### New Package: `src/execution/`

```
src/execution/
├── __init__.py      # Public API exports via __all__
├── execution.py     # ExecutionManager, VirtualLedger, VirtualPosition, OrderResult
└── risk.py          # RiskGate, GateResult, BracketPolicy
```

### Class Hierarchy

```
ExecutionManager (composition — no inheritance)
├── owns: VirtualLedger
├── uses: RiskGate
├── uses: IBKRGateway (duck-typed via outbound methods)
├── uses: OrderIdDispenser (from LiveContext)
├── uses: SystemConfig (from LiveContext)
└── uses: sqlite3 (audit DB — connection-per-write)

RiskGate (standalone — no inheritance)
├── uses: SystemConfig
├── uses: AsyncTokenBucketRateLimiter (advisory check only)
├── uses: asyncio.Event (kill switch)
└── uses: injectable protocols (RTH checker, capital checker)

VirtualLedger (standalone — no inheritance)
├── stores: dict[str, dict[str, VirtualPosition]]
└── uses: to_execution_decimal() for all Decimal arithmetic
```

### Import DAG

```
src/execution/execution.py
  → src/execution/risk.py        (RiskGate, GateResult, BracketPolicy)
  → src/gateway/gateway.py       (IBKRGateway type — duck-typed)
  → src/gateway/order_ids.py     (OrderIdDispenser)
  → src/core/context.py          (LiveContext)
  → src/core/config.py           (SystemConfig)
  → src/core/precision.py        (to_execution_decimal)
  → src/core/errors.py           (IBKRConnectionError, PrecisionError, IBKR_ERROR_POLICIES)
  → src/core/contracts.py        (ContractModel union, EquityContract, etc.)
  → src/core/types.py            (OrderId, PermId, StrategyName)
  → src/strategy/models.py       (SignalOutput, SignalMetadata)
  → src/strategy/base.py         (NAME_PATTERN, NAME_MAX_LENGTH)

src/execution/risk.py
  → src/core/config.py           (SystemConfig)
  → src/core/precision.py        (to_execution_decimal)

src/execution/__init__.py
  → src/execution/execution.py
  → src/execution/risk.py
```

No imports from `src/backtest/` — enforced by `import-linter`.

---

## Components and Interfaces

### `src/execution/risk.py`

```python
import enum
from dataclasses import dataclass
from datetime import datetime, tzinfo
from decimal import Decimal
from typing import Protocol

from src.core.config import SystemConfig


class BracketPolicy(enum.StrEnum):
    """Controls whether Gate 9 requires bracket attachment."""
    MANDATORY = "mandatory"
    EXEMPT = "exempt"


@dataclass(frozen=True)
class GateResult:
    """Immutable result from 10-gate risk evaluation."""
    outcome: str          # "accepted" | "rejected" | "truncated"
    gate_number: int      # 1–10 (the gate that determined the outcome)
    rejection_reason: str | None = None
    final_quantity: Decimal = Decimal("0")


class RTHChecker(Protocol):
    """Injectable protocol for Gate 2 (RTH check)."""
    def is_within_rth(self, symbol: str, now_utc: datetime) -> bool: ...


class CapitalReservationChecker(Protocol):
    """Injectable protocol for Gate 7 (capital reservation)."""
    def check(self, strategy_name: str, notional: Decimal) -> bool: ...


class RiskGate:
    def __init__(
        self,
        config: SystemConfig,
        kill_switch_event: asyncio.Event,
        rate_limiter: AsyncTokenBucketRateLimiter | None = None,
        rate_limiter_queue_depth_threshold: int = 25,
        rth_checker: RTHChecker | None = None,
        capital_checker: CapitalReservationChecker | None = None,
    ) -> None: ...

    def evaluate(
        self,
        *,
        strategy_name: str,
        symbol: str,
        action: str,                      # "BUY" | "SELL"
        quantity: Decimal,                 # Absolute delta quantity
        limit_price: Decimal | None,      # None for market orders
        last_price: Decimal,
        bar_close_time: datetime,
        timeframe: str,
        bracket_policy: BracketPolicy,
        stop_loss_price: Decimal | None,
        take_profit_price: Decimal | None,
        is_exit_order: bool,
        allow_outside_rth: bool = False,
        virtual_ledger: VirtualLedger,
        now_utc: datetime | None = None,  # Injectable for testing
    ) -> GateResult: ...
```

### `src/execution/execution.py`

```python
import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from src.core.context import LiveContext
from src.core.contracts import ContractModel
from src.core.types import OrderId, PermId
from src.execution.risk import BracketPolicy, GateResult, RiskGate
from src.strategy.models import SignalOutput


@dataclass(frozen=True)
class OrderResult:
    """Immutable result from submit_signal()."""
    status: str           # "submitted" | "rejected" | "validation_error" |
                          # "no_action" | "no_delta" | "aborted_kill_switch" |
                          # "submit_failed" | "audit_write_failed"
    order_id: int | None = None
    perm_id: int | None = None
    rejection_reason: str | None = None
    gate_result: GateResult | None = None


@dataclass(frozen=True)
class VirtualPosition:
    """Immutable snapshot of a per-strategy, per-symbol position."""
    strategy_name: str
    symbol: str
    side: str             # "LONG" | "SHORT" | "FLAT"
    quantity: Decimal      # Signed: positive=long, negative=short, 0=flat
    avg_entry_price: Decimal
    entry_time: datetime
    last_update_time: datetime
    perm_id: int | None
    unrealized_pnl: Decimal
    realized_pnl: Decimal


class VirtualLedger:
    def __init__(self) -> None: ...

    def get_position(self, strategy_name: str, symbol: str) -> VirtualPosition: ...
    def get_all_positions(self) -> dict[str, dict[str, VirtualPosition]]: ...
    def on_fill(
        self,
        *,
        strategy_name: str,
        symbol: str,
        fill_qty: Decimal,
        fill_price: Decimal,
        perm_id: int,
        timestamp: datetime,
    ) -> VirtualPosition: ...


class ExecutionManager:
    def __init__(
        self,
        context: LiveContext,
        gateway: Any,                         # Duck-typed to gateway outbound interface
        kill_switch_event: asyncio.Event,
        risk_gate: RiskGate,
        notifier: Any | None = None,          # Feature 6.1 TelegramNotifier
    ) -> None: ...

    async def submit_signal(
        self,
        strategy_name: str,
        signal: SignalOutput | dict[str, Any],
        contract: ContractModel,
        last_price: float,
        bar_close_time: datetime,
        timeframe: str,
        bracket_policy: BracketPolicy = BracketPolicy.MANDATORY,
        allow_outside_rth: bool = False,
    ) -> OrderResult: ...

    async def on_order_status(self, event: dict[str, object]) -> None: ...
    async def liquidate_all(self) -> None: ...
    def initialize_audit_db(self) -> None: ...
    def mark_burned_orders(self) -> None: ...
```

---

## Data Models

### Trust Boundary (Req 1 AC-8)

The signal validation trust boundary is at `SignalOutput` construction time. Pre-constructed `SignalOutput` instances passed to `submit_signal()` are considered pre-validated. Raw dicts are validated via `SignalOutput.model_validate()` at the intake boundary. `SignalOutput` uses `strict=True` — no silent type coercion.

### Existing Models Consumed (not modified)

- **`SignalOutput`** (`src/strategy/models.py`) — validates `signal ∈ {-1,0,1}`, `confidence ∈ [0,1]`, `target_position_size ≥ 0`, `metadata: SignalMetadata`.
- **`SignalMetadata`** (`src/strategy/models.py`) — validates `stop_loss_price > 0`, `take_profit_price > 0`. `extra="allow"` for strategy diagnostic fields.
- **`ContractModel`** (`src/core/contracts.py`) — discriminated union of `EquityContract | FutureContract | OptionContract | ForexContract`. All frozen.
- **`SystemConfig`** (`src/core/config.py`) — root config. `RiskConfig` and `ExecutionConfig` subsections consumed by the execution manager and risk gate.

### New Models (this feature)

`OrderResult`, `GateResult`, `VirtualPosition` — all frozen dataclasses (not Pydantic models). These are internal data transfer objects, not trust boundary validators. `BracketPolicy` is a `StrEnum`.

---

## Thread Boundary Compliance

| Operation | Thread | Mechanism | Safety |
|---|---|---|---|
| Inbound `order_status` events | ibapi callback thread → janus `sync_q.put()` → asyncio `async_q.get()` → dispatcher → `execution_manager.on_order_status()` | Janus bridge (built in 4.1) | ✅ No direct cross-thread state mutation |
| Outbound `place_order()` calls | asyncio thread (direct call on `EClient`) | Thread-safe via ibapi's internal `Connection.lock` | ✅ Per tech_constraints.md §2 |
| `OrderIdDispenser.allocate()` | Called from asyncio thread | Protected by `threading.Lock` (acceptable exception per spec_phase_issues #13) | ✅ Protects atomic counter only |
| `to_execution_decimal()` | asyncio thread | Pure function, no shared state | ✅ Thread-safe |
| SQLite audit writes | asyncio thread (synchronous `sqlite3.connect()` per write) | ~50μs in WAL mode. Same pattern as `OrderIdDispenser._persist()`. | ✅ No shared connection across threads |
| `VirtualLedger` mutations | asyncio thread only | Single-threaded access — no lock needed | ✅ All updates via `on_fill()` from dispatcher callback |
| Kill switch `asyncio.Event` | Set from asyncio thread via `call_soon_threadsafe()` (scoped exception per tech_constraints.md §2) | Read by Gate 1 via `event.is_set()` from asyncio thread | ✅ `asyncio.Event` is safe for same-loop reads |

---

## Database/Ledger Schemas

### `order_audit` Table (audit.sqlite)

```sql
CREATE TABLE IF NOT EXISTS order_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    perm_id INTEGER,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    order_type TEXT NOT NULL,
    quantity REAL NOT NULL,
    limit_price REAL,
    aux_price REAL,
    status TEXT NOT NULL,
    filled_qty REAL NOT NULL DEFAULT 0.0,
    remaining_qty REAL NOT NULL,
    avg_fill_price REAL,
    last_fill_price REAL,
    parent_id INTEGER,
    timeframe TEXT NOT NULL,
    error_code INTEGER,
    rejection_reason TEXT,
    created_at TEXT NOT NULL,
    submitted_at TEXT,
    last_updated_at TEXT NOT NULL,
    UNIQUE(order_id)
);
```

- **Journal mode**: WAL (`PRAGMA journal_mode=WAL`)
- **Sync mode**: `synchronous=NORMAL` (SR-06)
- **Connection pattern**: New `sqlite3.connect()` per write operation (same as `OrderIdDispenser`). No shared connection.
- **Parameterized queries**: All SQL uses `?` placeholders. No string interpolation.

---

## Configuration Schema

No new configuration keys are introduced. Feature 4.4 consumes existing keys from `SystemConfig`:

| Config Path | Type | Default | Consumed By |
|---|---|---|---|
| `risk.per_strategy_max_notional_usd` | `float` | 25000 | Gate 5 (size cap) |
| `risk.per_strategy_max_contracts` | `int` | 100 | Gate 5 (size cap) |
| `risk.max_position_size_usd` | `float` | 50000 | Gate 5 (global cap) |
| `risk.concentration_limit_pct` | `float` | 30.0 | Gate 6 (portfolio concentration) |
| `execution.lifecycle_policy` | `Literal["market_close","indefinite","time_bound"]` | `"market_close"` | TIF assignment on parent orders |
| `execution.time_bound_default_seconds` | `int` | 30 | Expiry monitor duration (time_bound only) |
| `storage.audit_db` | `str` | `"./data/audit.sqlite"` | Audit DB path (via `LiveContext.audit_db_path`) |

### Signal Freshness Windows (pre-built lookup dict at init)

```python
_FRESHNESS_WINDOWS: dict[str, timedelta] = {
    "1 min": timedelta(seconds=15),
    "5 mins": timedelta(seconds=30),
    "15 mins": timedelta(seconds=90),
    "1 hour": timedelta(minutes=5),
    "4 hours": timedelta(minutes=10),
    "1 day": None,  # Always fresh at scheduled wake
}
```

### No-Fly Zone Boundaries (computed per-call, DST-safe)

```python
from zoneinfo import ZoneInfo

_ET = ZoneInfo("US/Eastern")
# Session-close no-fly: 15:55–16:00 US/Eastern
# Computed per evaluate() call using zoneinfo (handles DST automatically).
# NOT cached at init — zoneinfo.ZoneInfo resolves the correct UTC offset
# for the current date on each call. The overhead is <1μs per call,
# well within the 1ms gate evaluation budget.
# Daily strategies exempt. Exit orders always pass.
```

---

## Error Handling Matrix

### IBKR Error Codes → Execution Manager Actions

| Code | Name | ErrorPolicy | Execution Manager Action |
|---|---|---|---|
| 110 | Price exceeds cap | `informational`, WARNING | Log WARNING, update audit row with error_code. Do NOT reject (IBKR handled it). |
| 201 | Order rejected | `fatal`, CRITICAL | Mark `REJECTED` in audit, deliver to strategy via `on_fill()` callback, alert via notifier. |
| 202 | Cancelled by broker | `informational`, WARNING | Update `CANCELLED` in audit. Alert if unexpected (order was not in pending cancel state). |
| 203 | Security unavailable | `fatal`, CRITICAL | Mark `REJECTED` in audit, flag symbol as untradeable, alert. |
| 399 | Order message error | `transient`, WARNING | Mark `REJECTED` in audit, log. Do NOT auto-retry. |
| 404 | Shares not available for short | `informational`, WARNING | Mark `REJECTED` in audit, skip. |
| 434 | Size exceeds max | `transient`, WARNING | Log, update audit. Truncation handled by Gate 5 before submission. If this fires, broker cap is more restrictive than our config — log WARNING with both values. |
| 10147 | OrderId in use | `fatal`, CRITICAL → `halt` | **FATAL**: Log CRITICAL, halt all submissions, escalate as dispenser failure. |

### Internal Error Handling

| Error Condition | Classification | Recovery |
|---|---|---|
| `PrecisionError` in `to_execution_decimal()` | Input validation failure | Return `OrderResult(status="validation_error")`, log ERROR |
| `IBKRConnectionError` from `place_order()` | Gateway disconnection | Update audit to `SUBMIT_FAILED`, log ERROR, do not retry |
| `sqlite3.Error` during audit INSERT | Persistence failure | **ABORT order** — do NOT call `place_order()`. Log CRITICAL, notify. |
| Exception in `strategy.on_fill()` | Strategy-side error | Log WARNING, continue processing. Never halt execution for strategy callback failure. |
| `asyncio.TimeoutError` in `liquidate_all()` | 5-second budget exceeded | Log CRITICAL with submitted/remaining positions summary, return. |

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
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY
- [x] No generic middleware chains — explicit, named function calls only
- [x] No event bus abstractions — direct asyncio.Queue fan-out only
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — ibapi is the sole broker interface

### Specific Design Decisions
- `RTHChecker` and `CapitalReservationChecker` are `Protocol` classes (duck typing), not ABCs. They exist because Feature 5.2 and Feature 4.3 will provide concrete implementations — Feature 4.4 provides stubs. This is the same pattern as `RateLimiterProtocol` in `gateway.py`.
- `VirtualLedger` is a concrete class, not an abstract interface. Feature 4.5 may subclass it or wrap it — but the public API (`get_position`, `get_all_positions`, `on_fill`) is designed so persistence can be layered underneath without changing callers.
- No middleware chain or plugin system for risk gates. The 10 gates are hard-coded in `evaluate()` as sequential `if` statements. Adding Gate 11 requires editing `risk.py`, not registering a plugin.

---

## Test Boundary Design

### External Boundary

The external boundary is `gateway.place_order()`, `gateway.cancel_order()`, `gateway.request_global_cancel()`, `gateway.place_emergency_order()`, and `gateway.request_emergency_global_cancel()`. In tests, the gateway is replaced by a duck-typed mock object with:

```python
class MockGateway:
    """Records outbound calls for assertion. Simulates success/failure."""
    def __init__(self): self.calls: list[tuple] = []
    async def place_order(self, order_id, contract, order): self.calls.append(("place_order", order_id, contract, order))
    async def cancel_order(self, order_id, order_cancel=None): self.calls.append(("cancel_order", order_id))
    async def request_global_cancel(self): self.calls.append(("global_cancel",))
    async def place_emergency_order(self, order_id, contract, order): self.calls.append(("emergency_order", order_id, contract, order))
    async def request_emergency_global_cancel(self): self.calls.append(("emergency_global_cancel",))
```

### Fill Event Injection

Fill callbacks are injected directly into `execution_manager.on_order_status(event_dict)` without going through the janus queue. The event dict schema matches the gateway's `orderStatus` callback output (verified in Integration Matrix).

### Test Tier Classification

| Tier | Scope | Marker |
|---|---|---|
| **Unit** | Risk gate evaluation (all 10 gates individually + sequencing), VirtualLedger (FIFO PnL, Decimal arithmetic, position tracking), OrderResult/GateResult construction, bracket order construction, audit DB writes, signal validation, freshness window lookup, no-fly zone logic | None (default) |
| **Integration (mocked boundary)** | Full submit_signal() flow: signal → gates → bracket → audit → mock gateway. Fill callback → ledger update → strategy.on_fill(). Emergency liquidation → mock gateway. Expiry monitor lifecycle. | None (default) |
| **Integration (live connection)** | Real order submission → fill callback round-trip. Real exchange error codes. | `@pytest.mark.requires_tws` |

---

## Forward-Compatibility Check (§9a)

| Later Feature | Dependency on 4.4 | How This Design Accommodates It |
|---|---|---|
| **4.5 — Virtual Ledger & State Persistence** | `VirtualLedger` API for SQLite persistence layer | `get_position()`, `get_all_positions()`, `on_fill()` are the public API. Feature 4.5 can subclass or wrap `VirtualLedger` to add persistence without changing callers. `VirtualPosition` is a frozen dataclass — easily serializable to SQL. |
| **4.6 — Boot Reconciliation** | `order_audit` table for unmatched order detection; `VirtualLedger` for position state; `mark_burned_orders()` for crash recovery | `order_audit` schema includes `perm_id`, `status`, `strategy_name` — sufficient for PermId matching. `mark_burned_orders()` sets `PENDING_SUBMIT` → `BURNED` on startup. |
| **5.1 — Strategy Dispatcher** | `submit_signal()` as intake point; `OrderResult` for dispatch decisions | `submit_signal()` accepts all parameters the dispatcher needs (strategy_name, signal, contract, last_price, bar_close_time, timeframe, bracket_policy). Returns `OrderResult` with sufficient detail for the dispatcher to handle. |
| **5.2 — Capital Allocation** | `CapitalReservationChecker` protocol for Gate 7 | Gate 7 accepts an injectable protocol. Feature 4.4 provides an always-pass stub. Feature 5.2 injects the real checker. |
| **5.4 — Kill Switch & Circuit Breakers** | `liquidate_all()` for emergency flatten; `kill_switch_event` for Gate 1 | `liquidate_all()` reads all positions, cancels all orders, submits collared emergency orders within 5s budget. Kill switch event is constructor-injected and checked in Gate 1 + before every `place_order()`. |
| **5.5 — Graceful Shutdown** | `VirtualLedger.get_all_positions()` for state snapshot | Returns full position map as `dict[str, dict[str, VirtualPosition]]`. |
| **8.2 — Universe Live Execution** | `BracketPolicy.EXEMPT` for universe orders; `submit_signal()` parameter | `bracket_policy` parameter on `submit_signal()` defaults to `MANDATORY`. Universe strategies pass `EXEMPT`. Gate 9 skips bracket check for `EXEMPT`. |
| **8.3 — Portfolio-Level Risk Policy** | `RiskGate` gate modifications for universe strategies | Gate 3 (no-fly), Gate 4 (freshness), Gate 9 (brackets) can be skipped based on `bracket_policy` and future parameters. The gate sequence is explicit (not pluggable), so Phase 8 will add conditional skips — no structural change needed. |

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Notes |
|---|---|---|
| ☐ Closed Bars Only | ✅ PASS | Execution manager receives `bar_close_time` parameter — it processes signals derived from closed bars. Does not access bar data directly. |
| ☐ 1-Minute Atomic Baseline | N/A | Execution manager does not construct or aggregate bars. Justified: it processes signals, not data. |
| ☐ UTC Normalization | ✅ PASS | `bar_close_time` validated as UTC timezone-aware datetime (Req 1 AC-11). No-fly zone boundaries converted to UTC. All `order_audit` timestamps in UTC ISO 8601. |
| ☐ Contiguous Index | N/A | Execution manager does not maintain DataFrames or bar sequences. Justified: it processes individual signals. |
| ☐ Parquet Filename Metadata | N/A | No Parquet I/O. Justified: execution path only. |
| ☐ Cross-Timeframe Verification | N/A | No aggregation. Justified: execution path only. |
| ☐ Staleness Guard | ✅ PASS (via Gate 4) | Gate 4 enforces timeframe-proportional signal freshness windows. Stale signals permanently discarded. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Notes |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | ✅ PASS | Fill callbacks arrive via janus → dispatcher → `on_order_status()`. Outbound `place_order()` called directly from asyncio thread. |
| ☐ 3-Policy Order Lifecycle | ✅ PASS | `lifecycle_policy` read from `config.execution.lifecycle_policy`. Maps to TIF: `market_close→DAY`, `indefinite→GTC`, `time_bound→DAY` + expiry monitor. |
| ☐ GTC Bracket Children | ✅ PASS | Both SL and TP children set `tif="GTC"` regardless of parent TIF (Req 3 AC-5). |
| ☐ 10-Gate Risk Matrix | ✅ PASS | Full 10-gate sequence implemented in `RiskGate.evaluate()` per execution_live.md §9. |
| ☐ Signal Freshness Windows | ✅ PASS | Gate 4 uses pre-built `_FRESHNESS_WINDOWS` lookup dict. Daily = always fresh. |
| ☐ No-Fly Zone (Close) | ✅ PASS | Gate 3 blocks 15:55–16:00 ET entries for 1-min through 4-hour. Daily exempt. Exits pass. UTC conversion via `zoneinfo`. |
| ☐ Daily Strategy Wake | N/A | Wake scheduling is Feature 5.1's responsibility. Execution manager receives signals agnostically. |
| ☐ Write-Ahead Order Audit | ✅ PASS | Synchronous `INSERT ... PENDING_SUBMIT` + `COMMIT` before any `place_order()` call (Req 4 AC-2). |
| ☐ PermId Tracking | ✅ PASS | `perm_id` captured on first `order_status` callback. All post-submission references use PermId (Req 8 AC-2). |
| ☐ Decimal Money Path | ✅ PASS | All monetary values converted via `to_execution_decimal()`. No `float` arithmetic in PnL, concentration, or capital paths. |

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Gate Ordering Invariant

*For any* signal submitted to the risk gate, gates SHALL be evaluated in strict order 1 through 10. If gate N rejects, no gate with number > N SHALL have been evaluated.

**Validates: Requirements 2.1**

### Property 2: Write-Ahead Guarantee

*For any* order that reaches the `place_order()` gateway call, an `order_audit` row with `status='PENDING_SUBMIT'` SHALL have been committed to disk before the call. No exception path SHALL bypass this sequence.

**Validates: Requirements 4.2, 4.3**

### Property 3: Decimal Consistency in Money Path

*For any* monetary value (PnL, position notional, capital check, price comparison, fee computation) flowing through the execution or risk gate path, the computation SHALL use `decimal.Decimal` exclusively. No `float` arithmetic SHALL appear between the `to_execution_decimal()` boundary and the SQLite/display boundary.

**Validates: Requirements 12.1, 12.3, 12.4, 12.5**

### Property 4: Virtual Ledger Fill-Only Mutation

*For any* state change in the virtual ledger's position records, the trigger SHALL be a confirmed fill from a broker callback with `filled > 0`. No other event type (submission, acknowledgment, cancellation, rejection) SHALL mutate virtual positions.

**Validates: Requirements 7.2**

### Property 5: Bracket Atomicity

*For any* bracket order where `bracket_policy == MANDATORY`, exactly 3 consecutive order IDs SHALL be allocated atomically, and all 3 audit rows (parent + TP + SL) SHALL be committed to disk before the first `place_order()` call.

**Validates: Requirements 3.2, 3.3, 3.8**

### Property 6: Kill Switch Supremacy

*While* `kill_switch_active` is set, zero non-emergency orders SHALL be submitted to the gateway via `place_order()`, regardless of signal validity or gate evaluation state. Only `place_emergency_order()` (liquidation path) bypasses this guard.

**Validates: Requirements 2.2, 10.9**

### Property 7: Idempotent Fill Processing

*For any* fill callback, processing the same callback (identical `perm_id`, `filled`, `remaining`, `avg_fill_price`) twice SHALL produce identical virtual ledger state. No double-counting of fills SHALL occur.

**Validates: Requirements 7.2**

### Property 8: Rejection Dual-Channel Audit

*For any* rejected order (risk gate rejection or IBKR broker rejection), exactly one audit row with the rejection reason SHALL exist in `order_audit`, AND exactly one JSON log line SHALL be emitted. The two channels SHALL contain consistent information.

**Validates: Requirements 9.1, 9.2**

### Property 9: Signal Freshness Permanence

*For any* signal that exceeds its timeframe-proportional freshness window, the signal SHALL be permanently discarded. No mechanism SHALL queue, retry, or re-evaluate a stale signal.

**Validates: Requirements 6.1, 6.2**

### Property 10: Input Validation Completeness

*For any* call to `submit_signal()`, every parameter (`strategy_name`, `contract`, `last_price`, `bar_close_time`, `timeframe`) SHALL be validated before the signal enters the risk gate pipeline. Invalid inputs SHALL result in an immediate `OrderResult(status="validation_error")` with no side effects on the virtual ledger, audit table, or gateway.

**Validates: Requirements 1.7, 1.9, 1.10, 1.11, 1.12**

### Property 11: FIFO Cost Basis Consistency

*For any* sequence of fills on the same strategy+symbol, realized PnL SHALL be computed using FIFO cost basis — closing fills realize against the earliest unrealized entry. The sum of realized PnL + unrealized PnL SHALL equal the true economic PnL computed from fill prices and quantities.

**Validates: Requirements 7.3**

### Property 12: Truncation is Gate 5 Exclusive

*For any* signal passing through the 10-gate risk pipeline, only Gate 5 (Static Size Cap) SHALL modify the order quantity. All other gates SHALL either accept (pass-through) or reject (stop pipeline) — never truncate.

**Validates: Requirements 2.6**

---

## Error Handling

### Exception Hierarchy

All exceptions raised within `src/execution/` use concrete types from `src/core/errors.py`:

- `IBKRConnectionError` — gateway disconnection during order submission
- `PrecisionError` — NaN/Inf/invalid value in `to_execution_decimal()`
- `sqlite3.Error` subclasses — audit DB write failures
- `pydantic.ValidationError` — signal validation failures (from `SignalOutput.model_validate()`)

No bare `except Exception` is used anywhere in the execution path (NFR-2). All handlers specify concrete types.

### Defensive Programming Patterns

1. **Kill switch re-check after audit write**: Between the synchronous audit commit and the async `place_order()` call, the kill switch flag is re-checked. If set during that window, the audit row is updated to `ABORTED_KILL_SWITCH` and the order is not submitted (EC-7).
2. **Liquidation-in-progress guard**: A `_liquidation_in_progress` flag prevents new `submit_signal()` calls from proceeding past Gate 1 while `liquidate_all()` is active (EC-13).
3. **Strategy on_fill() exception isolation**: `on_fill()` is wrapped in a try/except that logs WARNING and continues. A failing strategy callback never disrupts fill processing or other strategies (Req 7 AC-8).
4. **Idempotent fill detection**: `on_order_status()` tracks the last-seen `(perm_id, filled, remaining)` tuple. Duplicate callbacks are skipped (EC-5).

---

## Testing Strategy

### Dual Testing Approach

- **Unit tests**: Verify individual gates, VirtualLedger arithmetic, bracket construction, audit DB operations, signal validation edge cases, freshness window lookup, no-fly zone boundary computation.
- **Property tests** (Hypothesis): Verify universal properties across randomized inputs — gate ordering invariant, Decimal consistency, FIFO PnL correctness, idempotent fill processing, write-ahead guarantee, kill switch supremacy.

### Property-Based Testing Configuration

- Library: **Hypothesis** (already in use project-wide)
- Minimum 100 iterations per property test
- Each property test references its design document property number
- Tag format: **Feature: execution-manager-risk-gate, Property {N}: {title}**

### Coverage Target

- 100% line coverage for the live order path: `src/execution/execution.py` + `src/execution/risk.py` (mandated by `tech_constraints.md` §5).
- Pre-task gateway methods: covered in `tests/unit/gateway/`.

### Key Test Scenarios

| Scenario | Type | Description |
|---|---|---|
| All 10 gates individually | Unit | Each gate tested in isolation with inputs that trigger accept/reject/truncate |
| Gate sequence ordering | Property | Randomized signals verify no gate N+1 fires after gate N rejects |
| FIFO PnL computation | Property | Random fill sequences verify FIFO cost basis and realized+unrealized PnL identity |
| Bracket order construction | Unit | Verify 3 IDs allocated, transmit flags correct, prices assigned, GTC on children |
| Write-ahead audit | Integration | Verify audit row committed before mock gateway receives `place_order()` |
| Kill switch blocks all | Property | Set kill switch, send randomized valid signals, verify zero gateway calls |
| Emergency liquidation | Integration | Populate ledger, trigger `liquidate_all()`, verify global cancel + emergency orders |
| Duplicate fill rejection | Property | Send same fill callback twice, verify ledger state identical |
| Expiry monitor lifecycle | Integration | Submit `time_bound` order, fast-forward time, verify cancel issued |
| Signal validation edge cases | Unit | NaN price, naive datetime, unknown timeframe, invalid strategy name |


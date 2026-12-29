# Design Document — Feature 5.2: Capital Allocation & Weight Binding

## Overview

Feature 5.2 adds `src/execution/capital.py` containing two public names:

- **`CapitalSummary`** — a frozen dataclass providing a read-only view of a strategy's capital state (weight, allocated, exposure, available).
- **`CapitalAllocator`** — the runtime capital engine that (a) validates weight configuration at construction, (b) implements the `CapitalReservationChecker` protocol for Risk Gate 7, (c) computes per-strategy available capital from `VirtualLedger` positions, (d) gates strategy activation, and (e) provides visibility summaries for the dashboard.

All monetary arithmetic uses `decimal.Decimal`. No dedicated persistence — capital state is derived from three inputs: `SystemConfig.capital.strategy_weights`, `account_equity` (injected via setter), and `VirtualLedger` positions (read on every call).

The module integrates into the live execution path at two points:
1. **Activation gate** — called by `StrategyDispatcher._activate_single_strategy()` between the existing Step 5 (duplicate check) and Step 7 (DB state check), replacing the current Step 6 weight-existence check with a richer validation that also verifies equity availability and detects over-allocation from rehydrated positions.
2. **Gate 7 capital check** — injected into `RiskGate` via the existing `capital_checker` constructor parameter, evaluated on every signal that reaches the risk gate pipeline.

---

## Architecture

### Module Placement

```
src/execution/capital.py          ← NEW (this feature)
src/execution/__init__.py         ← MODIFIED (add CapitalAllocator, CapitalSummary to __all__)
src/execution/dispatcher.py       ← MODIFIED (inject CapitalAllocator, replace Step 6, add orphan logging)
```

### Dependency Direction

```
src/core/config.py (SystemConfig, CapitalConfig)  ──┐
src/core/precision.py (to_execution_decimal)        ──┤
src/core/errors.py (ConfigurationError)             ──┼──▶  src/execution/capital.py
src/execution/execution.py (VirtualLedger)          ──┤
asyncio (Event)                                     ──┘
```

No circular dependencies. `capital.py` imports from `src/core/` and reads from `VirtualLedger` (same package). It does NOT import from `src/gateway/`, `src/backtest/`, or `src/data/`.

### Class Diagram

```mermaid
classDiagram
    class CapitalReservationChecker {
        <<protocol>>
        +check(strategy_name: str, notional: Decimal) bool
    }

    class CapitalAllocator {
        -_config: SystemConfig
        -_ledger: VirtualLedger
        -_kill_switch_event: asyncio.Event
        -_weights: dict[str, Decimal]
        -_account_equity: Decimal | None
        +check(strategy_name: str, notional: Decimal) bool
        +validate_activation(strategy_name: str) None
        +update_account_equity(equity: Decimal) None
        +get_capital_summary(strategy_name: str) CapitalSummary
        +get_all_summaries() dict[str, CapitalSummary]
        +log_orphaned_weights(active_strategies: set[str]) None
        -_compute_exposure(strategy_name: str) Decimal
    }

    class CapitalSummary {
        <<frozen dataclass>>
        +strategy_name: str
        +weight: Decimal
        +allocated: Decimal
        +exposure: Decimal
        +available: Decimal
    }

    CapitalAllocator ..|> CapitalReservationChecker : implements
    CapitalAllocator --> CapitalSummary : produces
    CapitalAllocator --> VirtualLedger : reads positions
    CapitalAllocator --> SystemConfig : reads weights
```

---

## Components and Interfaces

### `CapitalSummary` — Frozen Dataclass

```python
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class CapitalSummary:
    """Read-only snapshot of a strategy's capital state.

    Not a Pydantic model — this is a computed view, not a validation
    boundary. All monetary fields use ``decimal.Decimal``.
    """

    strategy_name: str
    weight: Decimal
    allocated: Decimal   # equity × weight
    exposure: Decimal    # sum(abs(qty) × avg_entry_price) across all positions
    available: Decimal   # max(allocated - exposure, Decimal("0"))
```

### `CapitalAllocator` — Constructor

```python
import asyncio
import logging
import re
from decimal import Decimal

from src.core.config import SystemConfig
from src.core.errors import ConfigurationError
from src.core.precision import to_execution_decimal
from src.execution.execution import VirtualLedger

logger = logging.getLogger(__name__)

_ZERO = Decimal("0")
_ONE = Decimal("1")
_STRATEGY_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}
_ORDER_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
_SYSTEM_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

# Reuse validation constants from BaseStrategy (contracts.md §2)
_NAME_PATTERN: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]*$")
_NAME_MAX_LENGTH: int = 64


class CapitalAllocator:
    """Per-strategy capital envelope manager (CA-01 through CA-05).

    Implements the ``CapitalReservationChecker`` protocol consumed by
    Risk Gate 7 in ``src/execution/risk.py``.

    All monetary arithmetic uses ``decimal.Decimal`` exclusively.
    No dedicated persistence — capital state is derived from config,
    account equity, and VirtualLedger positions.

    Thread safety: accessed exclusively from the asyncio event loop
    thread. No ``threading.Lock`` needed (tech_constraints.md §2).
    """

    def __init__(
        self,
        config: SystemConfig,
        ledger: VirtualLedger,
        kill_switch_event: asyncio.Event,
    ) -> None:
```

**Constructor logic (executed once at startup):**

1. Store references: `self._config`, `self._ledger`, `self._kill_switch_event`.
2. Initialize `self._account_equity: Decimal | None = None`.
3. **Validate and convert weights** — iterate `config.capital.strategy_weights`:
   - For each `(key, value)` pair:
     - Validate key matches `_NAME_PATTERN` and `len(key) <= _NAME_MAX_LENGTH`. Raise `ConfigurationError` on mismatch.
     - Validate `value` is finite, `> 0.0`, and `≤ 1.0`. Raise `ConfigurationError` on violation (identify offending key and value).
     - Convert to `Decimal` via `to_execution_decimal(value)` and store in `self._weights: dict[str, Decimal]`.
   - Validate sum of all converted weights `≤ _ONE`. Raise `ConfigurationError` if exceeded.
4. **Log weight state**:
   - Empty weights → WARNING: "No strategies have capital allocated".
   - Sum < 1.0 → INFO: f"Unallocated capital fraction: {1 - total:.4f} held as cash reserve".
5. No I/O, no network, no database. Pure validation + Decimal conversion.

### `check()` — Gate 7 Protocol Implementation

```python
def check(self, strategy_name: str, notional: Decimal) -> bool:
    """Return True if the strategy has sufficient capital for the proposed order.

    Implements ``CapitalReservationChecker`` protocol (execution_live.md §9 Gate 7).
    """
```

**Sequential logic:**

1. **Kill switch check**: If `self._kill_switch_event.is_set()` → log WARNING with `_ORDER_DOMAIN`, return `False`.
2. **Zero/negative notional shortcut**: If `notional <= _ZERO` → return `True`.
3. **Unknown strategy check**: If `strategy_name not in self._weights` → log WARNING with `_ORDER_DOMAIN`, return `False`.
4. **Equity unavailable check**: If `self._account_equity is None` → log WARNING with `_STRATEGY_DOMAIN`, return `False`.
5. **Compute available**: `allocated = self._account_equity * self._weights[strategy_name]`, `exposure = self._compute_exposure(strategy_name)`, `available = allocated - exposure`.
6. **Decision**: return `available >= notional`.

### `_compute_exposure()` — Private Helper

```python
def _compute_exposure(self, strategy_name: str) -> Decimal:
    """Sum abs(quantity × avg_entry_price) for all positions of this strategy."""
```

**Logic:**
1. Call `self._ledger.get_all_positions()` → `dict[str, dict[str, VirtualPosition]]`.
2. Get `positions = all_positions.get(strategy_name, {})`.
3. Sum `abs(pos.quantity) * pos.avg_entry_price` for each `pos` in `positions.values()` where `pos.side != "FLAT"`.
4. Return the sum (or `_ZERO` if no positions).

**Complexity**: O(P) where P is the number of positions for that single strategy. Typically P < 10. Independent of the number of other strategies (O(1) in strategy count via dict lookup).

### `validate_activation()` — Activation Gate

```python
def validate_activation(self, strategy_name: str) -> None:
    """Raise ConfigurationError if the strategy cannot activate.

    Called from StrategyDispatcher._activate_single_strategy() between
    Step 5 (duplicate check) and Step 7 (DB state check).
    """
```

**Three checks in order (stop on first failure):**

1. **Check (a) — Weight exists**: If `strategy_name not in self._weights` → raise `ConfigurationError(f"Strategy '{strategy_name}' has no capital weight configured")`.
2. **Check (b) — Equity available**: If `self._account_equity is None` → raise `ConfigurationError(f"Strategy '{strategy_name}' cannot activate: account equity not yet available")`.
3. **Check (c) — Not over-allocated**: Compute `allocated = self._account_equity * self._weights[strategy_name]`, `exposure = self._compute_exposure(strategy_name)`. If `exposure > allocated` → raise `ConfigurationError(f"Strategy '{strategy_name}' is over-allocated: exposure={exposure}, allocated={allocated}")`.

### `update_account_equity()` — Equity Injection

```python
def update_account_equity(self, equity: Decimal) -> None:
    """Replace stored account equity with the provided value."""
```

**Logic:**

1. Validate: `equity.is_finite()` and `equity > _ZERO`. If invalid → log WARNING with `_SYSTEM_DOMAIN` (include rejected value), return without modifying state.
2. Log INFO with `_SYSTEM_DOMAIN`: previous equity value (or `None`) and new value.
3. Set `self._account_equity = equity`.

### `get_capital_summary()` — Per-Strategy View

```python
def get_capital_summary(self, strategy_name: str) -> CapitalSummary:
    """Return a read-only snapshot of the strategy's capital state.

    Raises KeyError if strategy_name is not in the weight config.
    """
```

**Logic:**

1. If `strategy_name not in self._weights` → raise `KeyError(strategy_name)`.
2. `weight = self._weights[strategy_name]`.
3. `allocated = self._account_equity * weight` if equity is not `None`, else `_ZERO`.
4. `exposure = self._compute_exposure(strategy_name)`.
5. `available = max(allocated - exposure, _ZERO)`.
6. Return `CapitalSummary(strategy_name=strategy_name, weight=weight, allocated=allocated, exposure=exposure, available=available)`.

### `get_all_summaries()` — Portfolio View

```python
def get_all_summaries(self) -> dict[str, CapitalSummary]:
    """Return one CapitalSummary per configured weight key."""
```

Returns `{name: self.get_capital_summary(name) for name in self._weights}`.

### `log_orphaned_weights()` — Post-Activation Audit

```python
def log_orphaned_weights(self, active_strategies: set[str]) -> None:
    """Log WARNING for each weight key that has no matching active strategy."""
```

**Logic:** For each `name in self._weights`, if `name not in active_strategies`, log WARNING with `_STRATEGY_DOMAIN`: f"Capital weight key '{name}' has no matching active strategy".

---

## Data Models

### CapitalSummary Fields

| Field | Type | Source | Notes |
|-------|------|--------|-------|
| `strategy_name` | `str` | Weight config key | Matches `BaseStrategy.name` pattern |
| `weight` | `Decimal` | `config.capital.strategy_weights` → `to_execution_decimal()` | Converted once at construction |
| `allocated` | `Decimal` | `account_equity × weight` | `Decimal("0")` when equity is `None` |
| `exposure` | `Decimal` | `sum(abs(qty) × avg_price)` from VirtualLedger | Per-strategy, all symbols summed |
| `available` | `Decimal` | `max(allocated - exposure, Decimal("0"))` | Floored at zero |

### Internal State

| Attribute | Type | Mutability | Notes |
|-----------|------|------------|-------|
| `_config` | `SystemConfig` | Immutable (frozen Pydantic) | Read-only reference |
| `_ledger` | `VirtualLedger` | External mutation (fills) | Read on every `check()`/`get_*()` call |
| `_kill_switch_event` | `asyncio.Event` | External mutation (kill switch) | Checked on every `check()` call |
| `_weights` | `dict[str, Decimal]` | Set once at construction | Never modified after `__init__` |
| `_account_equity` | `Decimal | None` | Updated via `update_account_equity()` | Starts as `None` |

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|--------------|-----------|-------------------|--------|----------------------|
| `src/core/config.py` → `SystemConfig.capital` | `CapitalConfig` (frozen Pydantic) | Constructor injection | `CapitalConfig` with `strategy_weights: dict[str, float]`, `reservation_mode: str` | ✅ Verified: `CapitalConfig(BaseModel)` at config.py line ~125. `strategy_weights` is `dict[str, float]` with `@model_validator` ensuring `sum ≤ 1.0`. |
| `src/execution/execution.py` → `VirtualLedger` | `dict[str, dict[str, VirtualPosition]]` | Constructor injection, read via `get_all_positions()` | `VirtualPosition` frozen dataclass with `quantity: Decimal`, `avg_entry_price: Decimal`, `side: str` | ✅ Verified: `VirtualLedger.get_all_positions()` returns `{strat: dict(symbols)}` shallow copy. `VirtualPosition.quantity` is `Decimal`, `avg_entry_price` is `Decimal`, `side` is `str`. |
| `src/core/precision.py` → `to_execution_decimal()` | `Decimal` | Direct function call | `float | np.floating` → `Decimal` via `Decimal(str(value))`. Raises `PrecisionError` on NaN/Inf. | ✅ Verified: signature `to_execution_decimal(value: float | np.floating, *, quantize: str | None = None, epsilon: float = _DEFAULT_EPSILON) -> Decimal`. |
| `asyncio.Event` (kill switch) | `bool` (via `.is_set()`) | Constructor injection, read on every `check()` | `True` = kill switch active | ✅ Verified: used identically by `RiskGate` in `risk.py` (Gate 1). |
| IBKR `accountSummary` callback (future) | `Decimal` (NetLiquidation) | `update_account_equity(equity)` called by gateway consumer | `Decimal` value from `to_execution_decimal(float_from_ibkr)` | PLANNED — wired in a future feature or manual injection in `live.py`. |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|--------------|-----------|-------------------|--------|----------------------|
| `src/execution/risk.py` → `RiskGate` (Gate 7) | `bool` | `CapitalReservationChecker.check()` protocol call at risk.py ~line 427 | `check(strategy_name: str, notional: Decimal) -> bool` | ✅ Verified: `RiskGate.__init__` accepts `capital_checker: CapitalReservationChecker | None = None`. Gate 7 calls `self._capital_checker.check(strategy_name, order_notional)` where `order_notional = current_qty * last_price` (both `Decimal`). |
| `src/execution/dispatcher.py` → `StrategyDispatcher._activate_single_strategy()` | `None | ConfigurationError` | Direct method call: `capital_allocator.validate_activation(strat_name)` | ✅ Verified: Current Step 6 (dispatcher.py ~line 1014) checks `strat_name not in self._config.capital.strategy_weights`. This feature replaces that check with `validate_activation()` which does the same check plus equity and over-allocation checks. |
| `src/execution/dispatcher.py` → `StrategyDispatcher._activate_strategies()` | `None` (logging side effect) | Direct method call: `capital_allocator.log_orphaned_weights(activated_names)` after activation loop | Called once after all strategies have been activated. | PLANNED — `_activate_strategies()` currently has no orphan-weight call. This feature adds it after the activation loop. |
| Feature 6.2 (Dashboard) | `dict[str, CapitalSummary]` | `get_all_summaries()` → serialized to JSON for HTMX rendering | `CapitalSummary` frozen dataclass with Decimal fields | PLANNED — not yet implemented. Dashboard will call `get_all_summaries()` and format for display. |
| Feature 5.3 (Drift Monitor) | `CapitalSummary` | `get_capital_summary()` → optional context | Per-strategy capital state | PLANNED — not yet implemented. |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|-------------|-----------|---------------|---------|
| (none) | — | — | — |

The `CapitalAllocator` performs NO state mutations. It reads from `VirtualLedger` (mutated by fill callbacks in `ExecutionManager`) and `SystemConfig` (immutable after boot). The only mutable field is `_account_equity`, updated via `update_account_equity()` — an in-memory value, not persisted.

---

## Dispatcher Integration — Step 6 Replacement

### Current Code (dispatcher.py ~line 1014)

```python
# ── Step 6: Capital weight check ─────────────────────────────────
if strat_name not in self._config.capital.strategy_weights:
    logger.error(
        "Strategy '%s' has no capital weight configured — skipping (no DB entry created)",
        strat_name,
        extra=_STRATEGY_DOMAIN,
    )
    return
```

### Replacement Code

```python
# ── Step 6: Capital allocation gate ──────────────────────────────
try:
    self._capital_allocator.validate_activation(strat_name)
except ConfigurationError as e:
    logger.error(
        "Strategy '%s' capital activation failed: %s",
        strat_name,
        str(e),
        extra=_STRATEGY_DOMAIN,
    )
    return
```

### Constructor Change

`StrategyDispatcher.__init__()` gains one new parameter:

```python
def __init__(
    self,
    context: Any,
    feed_manager: Any,
    execution_manager: Any,
    state_persistence: Any,
    gateway: Any,
    kill_switch_event: asyncio.Event,
    capital_allocator: Any | None = None,    # ← NEW (optional for backward compat)
    notifier: Any | None = None,
) -> None:
    ...
    self._capital_allocator = capital_allocator
```

When `capital_allocator is None`, Step 6 falls back to the existing simple weight-existence check (backward compatibility for tests that don't inject a CapitalAllocator).

### Post-Activation Orphan Logging

At the end of `_activate_strategies()`, after the `for name in strategy_names` loop:

```python
if self._capital_allocator is not None:
    self._capital_allocator.log_orphaned_weights(activated_names)
```

---

## Forward-Compatibility Check (§9a)

| Later Feature | Dependency on 5.2 | How This Design Accommodates |
|---------------|-------------------|------------------------------|
| 5.3 Live Drift Monitor | May read capital summary for drift context | `get_capital_summary()` is public, returns a frozen dataclass with all needed fields. No special interface required. |
| 5.4 Kill Switch & Circuit Breakers | Capital must freeze on kill switch | `check()` reads `kill_switch_event.is_set()` on every call — automatic freeze with no coupling to 5.4 code. |
| 5.5 Graceful Shutdown | Capital state persisted on shutdown | No capital-specific persistence needed — state is derived. Shutdown only needs to persist VirtualLedger positions (already handled by Feature 4.5). |
| 6.2 FastAPI + HTMX Dashboard | Displays capital utilization | `get_all_summaries()` returns `dict[str, CapitalSummary]` which serializes trivially to JSON for HTMX rendering. Decimal fields convert via `str()`. |
| 8.2 Universe Live Execution Path | Universe strategies use same capital check | Weight lookup is by strategy name string only. No assumption about single-symbol vs multi-symbol. `BaseUniverseStrategy` strategies will use the same `check()` interface with the same weight key semantics. |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture does not preclude scaling to 100+)
- Maximum concurrent strategies: 10 (same scalability principle)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code.
- [x] All paths use `pathlib.Path` — N/A (no file I/O in this module)
- [x] SQLite for all persistence — N/A (no persistence in this module)
- [x] YAML for configuration — reads existing `config.yaml` via `SystemConfig`
- [x] asyncio for concurrency — single-thread model, `asyncio.Event` for kill switch
- [x] Single-process architecture
- [x] Direct Python imports for module communication
- [x] File-based logging — uses `logging.getLogger(__name__)`
- [x] Telegram for notifications — N/A (no notifications in this module)
- [x] Headless-capable — no GUI dependencies

### Complexity Budget
- [x] No abstract factory patterns — `CapitalAllocator` is a concrete class
- [x] No plugin discovery mechanisms — single allocation model ("weighted")
- [x] No generic middleware chains — explicit method calls
- [x] No event bus abstractions — direct method calls
- [x] No ORM layers — no database in this module
- [x] No multi-broker abstractions — IBKR only

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|-------|--------|---------------|
| Closed Bars Only | N/A | Capital module does not consume market data bars |
| 1-Minute Atomic Baseline | N/A | No bar aggregation |
| UTC Normalization | N/A | No timestamps produced or consumed |
| Contiguous Index | N/A | No DataFrame processing |
| Parquet Filename Metadata | N/A | No Parquet I/O |
| Cross-Timeframe Verification | N/A | No timeframe aggregation |
| Staleness Guard | N/A | No market data feed |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|-------|--------|---------------|
| Janus Inbound / Direct Outbound | N/A | Capital module does not interact with broker I/O |
| 3-Policy Order Lifecycle | N/A | Capital module does not construct or manage orders |
| GTC Bracket Children | N/A | No order construction |
| 10-Gate Risk Matrix | ☑ PASS | Implements Gate 7 via `CapitalReservationChecker` protocol |
| Signal Freshness Windows | N/A | No signal processing |
| No-Fly Zone (Close) | N/A | No time-based gating |
| Daily Strategy Wake | N/A | No scheduling |
| Write-Ahead Order Audit | N/A | No order submission |
| PermId Tracking | N/A | No order tracking |
| Decimal Money Path | ☑ PASS | ALL capital/exposure/available arithmetic uses `decimal.Decimal`. Weights converted via `to_execution_decimal()` at construction. No `float` in any computation path. |

---

## Error Handling

| Error Condition | Exception Type | Scope | Recovery |
|----------------|----------------|-------|----------|
| Weight sum > `Decimal("1.0")` | `ConfigurationError` | Constructor | Fail-fast before any strategy activates. Operator fixes `config.yaml`. |
| Individual weight ≤ 0, NaN, Inf, or > 1.0 | `ConfigurationError` | Constructor | Fail-fast. Error message identifies the offending key and value. |
| Weight key doesn't match `^[a-z][a-z0-9_]*$` or exceeds 64 chars | `ConfigurationError` | Constructor | Fail-fast. Error message identifies the invalid key. |
| `to_execution_decimal()` raises `PrecisionError` on weight value | `PrecisionError` (propagated) | Constructor | Fail-fast. Should not occur for valid floats (NaN/Inf caught by prior validation). |
| Strategy name missing from weights at activation | `ConfigurationError` | `validate_activation()` | Strategy blocked from transitioning to `active`. Dispatcher logs and skips. |
| Account equity `None` at activation | `ConfigurationError` | `validate_activation()` | Strategy blocked until `update_account_equity()` called with valid value. |
| Over-allocated at activation (exposure > allocated) | `ConfigurationError` | `validate_activation()` | Strategy blocked. Operator adjusts weights or equity. |
| Invalid equity update (non-positive, NaN, Inf) | WARNING log | `update_account_equity()` | Previous equity retained. System continues with old value. |
| Unknown strategy in `check()` | `False` + WARNING log | `check()` | Order rejected at Gate 7. Strategy has no capital allocation. |
| Unknown strategy in `get_capital_summary()` | `KeyError` | `get_capital_summary()` | Programmer error — caller should only pass configured strategy names. |
| Kill switch active during `check()` | `False` + WARNING log | `check()` | Defense-in-depth. Gate 1 normally catches this first. |

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Capital Arithmetic Invariant with Per-Strategy Isolation

*For any* valid configuration of N strategies (N ≥ 1) with valid weights summing to ≤ 1.0, any positive account equity, and any set of VirtualLedger positions distributed across those strategies, the `CapitalSummary` for each strategy SHALL satisfy:
- `summary.allocated == account_equity * summary.weight`
- `summary.exposure == sum(abs(pos.quantity) * pos.avg_entry_price)` for only that strategy's own positions (no positions from other strategies contribute)
- `summary.available == max(summary.allocated - summary.exposure, Decimal("0"))`
- `summary.available + summary.exposure >= summary.allocated` (available is floored, so `available + exposure ≥ allocated` when `exposure ≤ allocated`, and `available == 0` otherwise)

**Validates: Requirements 1.1, 3.1, 3.2, 7.2**

### Property 2: Gate 7 Boolean Correctness

*For any* valid CapitalAllocator with account equity set and kill switch not active, and *for any* strategy name present in the weight configuration and *for any* positive notional value: `check(strategy_name, notional)` returns `True` if and only if `Available_Capital >= notional`, where `Available_Capital = (account_equity × weight) - exposure`.

Corollary: for zero or negative notional, `check()` always returns `True`. For unknown strategies or when equity is `None`, `check()` always returns `False` for positive notional.

**Validates: Requirements 4.2, 4.5, 4.6, 4.7, 3.3, 3.4**

### Property 3: Weight Validation Rejects Invalid Configurations

*For any* `strategy_weights` dictionary where at least one of the following holds: (a) any value is ≤ 0.0, NaN, or Inf, (b) any value exceeds 1.0, (c) the sum of values exceeds 1.0, or (d) any key does not match `^[a-z][a-z0-9_]*$` or exceeds 64 characters — constructing a `CapitalAllocator` SHALL raise `ConfigurationError`.

Conversely, *for any* `strategy_weights` dictionary where all values are in (0.0, 1.0], all values are finite, the sum ≤ 1.0, and all keys match the name pattern — construction SHALL succeed without error.

**Validates: Requirements 1.6, 1.7, 2.1, 2.4, 2.5**

### Property 4: Decimal Type Invariant

*For any* valid CapitalAllocator and *for any* strategy name in the weight configuration, every monetary field in the returned `CapitalSummary` (`weight`, `allocated`, `exposure`, `available`) SHALL be an instance of `decimal.Decimal`. No `float` or `numpy.float64` values appear in any field.

**Validates: Requirements 3.5, NFR-2**

### Property 5: Kill Switch Overrides All Capital Checks

*For any* CapitalAllocator where `kill_switch_event.is_set()` returns `True`, and *for any* strategy name (whether in the weight config or not) and *for any* notional value (positive, zero, or negative): `check()` SHALL return `False`.

**Validates: Requirements 8.1, 8.3**

### Property 6: Activation Gate Ordered Validation

*For any* strategy name and CapitalAllocator state, `validate_activation()` raises `ConfigurationError` if and only if at least one of these conditions holds (checked in this order):
- (a) strategy name not in weight configuration → error message contains "no capital weight"
- (b) account equity is `None` → error message contains "equity not yet available"
- (c) exposure > allocated (over-allocated) → error message contains "over-allocated"

When multiple conditions hold simultaneously, the error message SHALL identify the first failing check (a before b before c).

**Validates: Requirements 6.1, 6.2, 6.3, 9.4**

### Property 7: Invalid Equity Update Preserves Previous Value

*For any* CapitalAllocator with a previously set valid equity value E, and *for any* invalid equity input (non-positive, NaN, sNaN, or Infinity), calling `update_account_equity()` with the invalid input SHALL leave the internal equity unchanged at E, such that subsequent `get_capital_summary()` calls still use E for allocation calculations.

**Validates: Requirements 5.2**

---

## Testing Strategy

### Dual Testing Approach

**Property-based tests** (Hypothesis library — already in the project's dependencies):
- Minimum 100 iterations per property test.
- Each property test tagged with: `# Feature: capital-allocation-weight-binding, Property N: <title>`.
- Generators produce: random Decimal equity values (positive, finite), random weight dicts (valid and invalid), random VirtualPosition sets (multi-strategy, multi-symbol).

**Unit tests** (pytest, example-based):
- Specific examples for edge cases (EC-1 through EC-9).
- Logging verification (correct domain tags, message content).
- Structural checks (CapitalSummary is frozen, kill_switch_event is mandatory).
- Integration test: `RiskGate` with injected `CapitalAllocator` verifying Gate 7 rejection path.

### Property Test ↔ Property Mapping

| Test | Property | Iterations |
|------|----------|------------|
| `test_prop_capital_arithmetic_invariant` | Property 1 | 100+ |
| `test_prop_check_boolean_correctness` | Property 2 | 100+ |
| `test_prop_weight_validation` | Property 3 | 100+ |
| `test_prop_decimal_type_invariant` | Property 4 | 100+ |
| `test_prop_kill_switch_override` | Property 5 | 100+ |
| `test_prop_activation_gate_ordered` | Property 6 | 100+ |
| `test_prop_invalid_equity_preserves` | Property 7 | 100+ |

### Unit Test Coverage

| Test | Requirement | Type |
|------|-------------|------|
| `test_empty_weights_warns_and_continues` | Req 2.2 | Example |
| `test_unallocated_fraction_logs_info` | Req 2.3 | Example |
| `test_equity_none_returns_zero_allocated` | Req 1.8, EC-1 | Example |
| `test_equity_update_logs_info` | Req 5.3 | Example |
| `test_initial_equity_is_none` | Req 5.4 | Example |
| `test_kill_switch_mandatory_constructor_param` | Req 8.2 | Example |
| `test_summary_is_frozen_dataclass` | Req 7.1, 7.4 | Example |
| `test_unknown_strategy_summary_raises_keyerror` | Req 7.6 | Edge case |
| `test_empty_weights_all_summaries_returns_empty` | Req 7.7 | Edge case |
| `test_zero_notional_returns_true` | Req 4.7 | Edge case |
| `test_orphaned_weight_logging` | Req 1.3, EC-9 | Example |
| `test_risk_gate_integration_gate7_rejection` | Req 4.3 | Integration |
| `test_restart_idempotence` | Req 9.3 | Example |
| `test_fill_between_signal_and_order` | EC-5 | Example |
| `test_multi_symbol_exposure` | EC-6 | Example |

### Test Boundary Design

No external dependencies. `CapitalAllocator` is pure computation over injected `VirtualLedger` and `SystemConfig`. Tests construct:
- `VirtualLedger()` instances with positions injected via `restore_position()`.
- `SystemConfig` via `SystemConfig.model_validate({"capital": {"strategy_weights": {...}}, ...})` with minimal required fields.
- `asyncio.Event()` for kill switch (set/unset as needed).

No mocked boundaries. No TWS connection required. All tests run in the default `pytest` suite.

### Coverage Target

100% line coverage for `src/execution/capital.py` per `tech_constraints.md` §5 (critical path — live order path includes Gate 7).

---

## `__all__` Exports

`src/execution/capital.py`:
```python
__all__: list[str] = [
    "CapitalAllocator",
    "CapitalSummary",
]
```

`src/execution/__init__.py` — add to existing `__all__` and imports:
```python
from src.execution.capital import CapitalAllocator, CapitalSummary

# Added to __all__:
"CapitalAllocator",
"CapitalSummary",
```

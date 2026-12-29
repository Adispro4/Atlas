# Design Document — Zipline Portfolio Engine (Feature 3.3)

## Overview

The Zipline Portfolio Engine is a synchronous, research-only module that orchestrates multi-strategy portfolio simulation. It wraps validated `BaseStrategy` instances into Zipline's event-driven `TradingAlgorithm` loop with realistic capital allocation, runs a secondary vectorbt simulation using cached signals for cross-verification, computes comprehensive metrics, and persists results to the Strategy Registry SQLite database.

The module consists of three classes in a single file (`src/backtest/zipline_portfolio_engine.py`):

1. **`ZiplinePortfolioEngine`** — Top-level orchestrator (constructor-injected dependencies, single `run()` entry point)
2. **`ZiplineAdapter`** — Wraps strategies into a Zipline `TradingAlgorithm` subclass
3. **`VectorbtPortfolioAdapter`** — Secondary validation engine consuming cached signals

All Zipline and vectorbt imports are deferred to method bodies so the module can be imported without those libraries installed.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/backtest/vectorbt_screener.py` | Optimized parameters | Direct instantiation of strategy classes with params | `BaseStrategy` instances with `.parameters` dict |
| `src/backtest/zipline_bundle_ingest.py` | Compiled bcolz bundles | Filesystem read (ZIPLINE_ROOT) | Zipline bundle format at `data/zipline_bundles/` |
| `src/data/historical/parquet_store.py` | OHLCV DataFrames | `ParquetStore.read(symbol, sec_type, bar_size)` | `pd.DataFrame` (canonical schema: open/high/low/close/volume, UTC DatetimeIndex) |
| `src/core/config.py` | System configuration | Constructor injection | `SystemConfig` Pydantic model (frozen) |
| `src/strategy/base.py` | Strategy interface | Constructor injection of instances | `BaseStrategy` ABC implementations |
| `src/strategy/models.py` | Signal validation | Import and validate | `SignalOutput` Pydantic model |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `research/strategy_registry.sqlite` | Strategy baseline metrics + params | SQLite INSERT OR REPLACE | `strategies` table (schema below) |
| `src/backtest/reporting.py` (Feature 3.5) | `vbt.Portfolio` objects + equity curves | Return value from `run()` | `PortfolioSimResult` dataclass |
| `src/live/drift.py` (Feature 5.3) | Baseline metrics | SQLite SELECT from registry | `metrics_json` column (JSON string) |
| `src/backtest/evaluation.py` (Feature 3.4) | Strategy metrics + status | SQLite SELECT/UPDATE | `strategies` table |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `strategies` | INSERT OR REPLACE | Successful simulation completion |
| `strategy_registry.sqlite` | schema DDL | CREATE TABLE IF NOT EXISTS | First `run()` invocation on fresh DB |

---

## Architecture

### Files Created

| File | Purpose |
|------|---------|
| `src/backtest/zipline_portfolio_engine.py` | Main module: `ZiplinePortfolioEngine`, `ZiplineAdapter`, `VectorbtPortfolioAdapter` |

### Files Modified

| File | Change |
|------|--------|
| `src/core/errors.py` | Add `CapitalAllocationError` exception class |
| `src/backtest/__init__.py` | Export `ZiplinePortfolioEngine`, `ZiplineAdapter`, `VectorbtPortfolioAdapter` |

### Class Hierarchy

```
object
├── ZiplinePortfolioEngine          # Orchestrator
├── ZiplineAdapter                  # Zipline wrapper
│   └── _MultiStrategyAlgorithm     # Inner class (zipline.TradingAlgorithm subclass)
└── VectorbtPortfolioAdapter        # Vectorbt cross-verifier
```

Note: `_MultiStrategyAlgorithm` inherits from `zipline.TradingAlgorithm` (exempt from 2-level depth rule per `contracts.md §1`).

---

## Components and Interfaces

### `CapitalAllocationError` (in `src/core/errors.py`)

```python
class CapitalAllocationError(Exception):
    """Raised for capital allocation validation failures.

    Covers: invalid weight sums, negative weights, NaN/Inf weights,
    orphaned allocation keys, unallocated strategies, strategy count
    out of bounds (0 or >25).
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)
```

### `ZiplinePortfolioEngine`

```python
class ZiplinePortfolioEngine:
    """Top-level orchestrator for multi-strategy portfolio simulation.

    Constructor-injected dependencies. Single public method: run().
    All heavy initialization (DB schema, bundle validation) occurs inside run()
    before the simulation loop.
    """

    def __init__(
        self,
        system_config: SystemConfig,
        parquet_store: ParquetStore,
        bundle_ingest: ZiplineBundleIngest,
    ) -> None: ...

    def run(
        self,
        strategies: list[BaseStrategy],
        allocation_weights: dict[str, float],
        strategy_symbols: dict[str, str],
        sec_type: str = "STK",
        initial_capital: float = 100_000.0,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        tracking_error_threshold: float = 0.005,
        allow_overallocation: bool = False,
    ) -> PortfolioSimResult: ...
```

**`run()` execution sequence:**

```mermaid
flowchart TD
    A[run invoked] --> B[Zipline compatibility gate]
    B --> C[Validate allocation weights]
    C --> D[Validate strategy parameters & names]
    D --> E[Validate simulation config]
    E --> F[Validate bundle availability per symbol]
    F --> G[Initialize Strategy Registry DB schema]
    G --> H[Run Zipline simulation via ZiplineAdapter]
    H --> I{vectorbt importable?}
    I -->|Yes| J[Run VectorbtPortfolioAdapter with cached signals]
    I -->|No| K[Skip vectorbt validation]
    J --> L[Cross-verification gate]
    K --> L
    L --> M[Compute per-strategy metrics via MetricsCalculator]
    M --> N[Compute aggregate portfolio metrics]
    N --> O[Persist to Strategy Registry DB in transaction]
    O --> P[Return PortfolioSimResult]
```

### `ZiplineAdapter`

```python
class ZiplineAdapter:
    """Wraps BaseStrategy instances into a Zipline TradingAlgorithm simulation.

    Creates a single _MultiStrategyAlgorithm subclass instance that manages
    all strategies within one Zipline simulation run.

    Returns equity curve, signal cache, and trade records after simulation.
    """

    def __init__(
        self,
        strategies: list[BaseStrategy],
        allocation_weights: dict[str, float],
        system_config: SystemConfig,
        bundle_ingest: ZiplineBundleIngest,
    ) -> None: ...

    def run_simulation(
        self,
        initial_capital: float,
        start_date: datetime.date,
        end_date: datetime.date,
    ) -> ZiplineSimOutput: ...
```

**Internal `_MultiStrategyAlgorithm`:**

```python
class _MultiStrategyAlgorithm(TradingAlgorithm):
    """Single TradingAlgorithm subclass managing all strategies.

    Exempt from 2-level inheritance depth rule per contracts.md §1.
    """

    def initialize(self) -> None:
        """Configure slippage/commission models, store strategy refs + weights."""
        ...

    def handle_data(self, data: BarData) -> None:
        """Per-bar callback: iterate strategies, generate signals, cache, order."""
        ...
```

### `VectorbtPortfolioAdapter`

```python
class VectorbtPortfolioAdapter:
    """Secondary validation engine consuming cached signal arrays.

    Does NOT re-invoke generate_signals(). Uses signal cache from ZiplineAdapter.
    Runs per-strategy vbt.Portfolio.from_signals() with shifted signals.
    """

    def __init__(
        self,
        strategies: list[BaseStrategy],
        allocation_weights: dict[str, float],
        system_config: SystemConfig,
        parquet_store: ParquetStore,
    ) -> None: ...

    def run_validation(
        self,
        signal_cache: dict[str, list[int]],
        strategy_symbols: dict[str, str],
        sec_type: str,
        initial_capital: float,
        start_date: datetime.date,
        end_date: datetime.date,
    ) -> dict[str, object] | None: ...
```

---

## Data Models

### Pydantic Validation Models

```python
from pydantic import BaseModel, Field
import datetime


class PortfolioSimConfig(BaseModel):
    """Validates run() parameters before simulation begins."""

    model_config = {"strict": True, "frozen": True}

    initial_capital: float = Field(default=100_000.0, ge=1_000.0, le=1_000_000_000.0)
    start_date: datetime.date
    end_date: datetime.date
    tracking_error_threshold: float = Field(default=0.005, ge=0.0, le=1.0)
    allow_overallocation: bool = False

    @model_validator(mode="after")
    def _validate_date_range(self) -> "PortfolioSimConfig":
        if self.start_date >= self.end_date:
            raise ValueError(
                f"start_date ({self.start_date}) must be strictly before end_date ({self.end_date})"
            )
        return self


class AllocationWeightsModel(BaseModel):
    """Validates allocation weight constraints."""

    model_config = {"strict": True, "frozen": True}

    weights: dict[str, float]
    allow_overallocation: bool = False

    @model_validator(mode="after")
    def _validate_weights(self) -> "AllocationWeightsModel":
        for key, value in self.weights.items():
            if not math.isfinite(value):
                raise ValueError(f"Weight for '{key}' is not finite: {value}")
            if value < 0.0:
                raise ValueError(f"Weight for '{key}' is negative: {value}")
        if not self.allow_overallocation:
            total = sum(self.weights.values())
            if total > 1.0 + 1e-9:
                raise ValueError(f"Weight sum {total:.6f} exceeds 1.0")
        return self
```

### Result Dataclasses

```python
from dataclasses import dataclass, field
import numpy as np


@dataclass(frozen=True)
class TrackingErrorResult:
    """Cross-verification gate output."""

    aggregate_tracking_error: float | None
    per_strategy: dict[str, float]
    threshold_exceeded: bool


@dataclass(frozen=True)
class PortfolioSimResult:
    """Structured result object returned by ZiplinePortfolioEngine.run()."""

    per_strategy_equity_curves: dict[str, np.ndarray]
    per_strategy_metrics: dict[str, dict[str, float]]
    aggregate_metrics: dict[str, float]
    tracking_error: TrackingErrorResult | None
    vbt_portfolios: dict[str, object] | None  # dict[str, vbt.Portfolio] when available
    signal_cache: dict[str, list[int]]
```

### Internal Types

```python
@dataclass(frozen=True)
class ZiplineSimOutput:
    """Internal output from ZiplineAdapter.run_simulation()."""

    per_strategy_equity_curves: dict[str, np.ndarray]
    per_strategy_close: dict[str, np.ndarray]
    signal_cache: dict[str, list[int]]
    trade_records: dict[str, np.ndarray]
    trade_pnls: dict[str, np.ndarray]
```

---

## Database/Ledger Schemas

### Strategy Registry DB (`research/strategy_registry.sqlite`)

```sql
CREATE TABLE IF NOT EXISTS strategies (
    strategy_name TEXT PRIMARY KEY,
    source_hash TEXT NOT NULL,
    optimized_parameters TEXT NOT NULL,
    oos_split_ratio REAL NOT NULL,
    oos_bar_count INTEGER NOT NULL,
    is_bar_count INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'screened',
    metrics_json TEXT NOT NULL,
    selected_sizing_rule TEXT,
    sizing_parameters TEXT,
    sizing_adjusted_metrics TEXT
);
```

**Column constraints (enforced in Python, not SQL):**
- `strategy_name`: pattern `[a-z][a-z0-9_]*`, 1-64 chars
- `source_hash`: exactly 64 hex chars (SHA-256)
- `optimized_parameters`: valid JSON object, max 64KB serialized
- `oos_split_ratio`: (0.0, 1.0) exclusive
- `oos_bar_count`: >= 1
- `is_bar_count`: >= 1
- `timestamp`: ISO 8601 UTC
- `status`: one of `screened`, `sized`, `promoted`, `discarded`
- `metrics_json`: valid JSON object with finite floats (NaN/Inf → null)

**Pragmas applied on connection:**
```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=5000;
```

---

## Configuration Schema

No new config.yaml keys are introduced. The engine reads from existing keys:

| Key | Usage |
|-----|-------|
| `backtest.default_slippage_bps` | Slippage model for Zipline (`FixedBasisPointsSlippage`) and vectorbt |
| `backtest.transaction_costs` | Commission models per asset class |
| `backtest.oos_split_ratio` | Stored in registry for downstream sizing evaluator |
| `storage.strategy_registry_db` | Path to registry SQLite file |

---

## Thread Boundary Compliance

N/A — This is a synchronous research module invoked exclusively from `research.py`. No asyncio, no threading, no janus. Single-threaded execution throughout.

---

## Data Integrity Verification Checklist

| Check | Status | Justification |
|-------|--------|---------------|
| ☑ Closed Bars Only | PASS | Zipline's `handle_data()` fires on closed bars. Strategies never see partial bars. |
| ☐ 1-Minute Atomic Baseline | N/A | No new intervals created. Consumes existing base interval data. |
| ☑ UTC Normalization | PASS | Zipline bundles store UTC timestamps. ParquetStore serves UTC DatetimeIndex. |
| ☑ Contiguous Index | PASS | Bundle compilation (Feature 3.2) handles contiguity. Vectorbt reads from same store. |
| ☐ Parquet Filename Metadata | N/A | Reads existing files via ParquetStore. No writes to Parquet. |
| ☐ Cross-Timeframe Verification | N/A | Single timeframe per strategy in portfolio simulation. |
| ☐ Staleness Guard | N/A | Offline backtest, not live data. |
| ☐ Janus Inbound / Direct Outbound | N/A | No ibapi, no async. Synchronous research path. |
| ☐ Decimal Money Path | N/A | Backtest uses float64 per `tech_constraints.md §1` (Signal & Indicator Layer). |

---

## Error Handling

| Error | Classification | Recovery |
|---|---|---|
| `ZiplineCompatibilityError` | Fatal | Propagate immediately. No state cleanup needed. |
| `CapitalAllocationError` | Fatal (validation) | Raise before simulation starts. No cleanup. |
| `BundleIngestError` | Fatal (data) | Raise before simulation starts. |
| Config validation error | Fatal (validation) | Raise before simulation starts. |
| Strategy `generate_signals()` exception | Transient (per-bar) | Log ERROR, treat as signal=0, continue simulation. |
| Strategy timeout (>5000ms) | Transient (per-bar) | Log WARNING, treat as signal=0, continue simulation. |
| `SignalOutput` validation failure | Transient (per-bar) | Log WARNING, treat as signal=0, continue simulation. |
| SQLite write failure | Fatal (post-sim) | Log ERROR, raise to caller. |
| vectorbt `ImportError` | Informational | Log WARNING, skip cross-verification, continue. |
| `MetricsCalculator` NaN result | Informational | Log WARNING, include in results as-is. Convert to null in JSON. |
| Insufficient warmup bars for strategy | Informational (per-strategy) | Log WARNING, skip strategy until warmup met. |
| ParquetStore returns None | Informational (per-strategy) | Log WARNING, exclude from vectorbt validation. |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: up to 25 strategies, up to 10 instruments
- Single operator (no multi-tenant)
- Single broker (IBKR data via Parquet/bundles)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). `pathlib.Path` everywhere.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC)
- [x] File-based logging (no ELK stack, no Datadog)
- [x] Headless-capable (no GUI dependencies, no `fig.show()`, no interactive prompts)
- [x] No asyncio in this module (synchronous research path)

### Complexity Budget
- [x] No abstract factory patterns — direct class instantiation only
- [x] No plugin discovery mechanisms — three hardcoded classes in one file
- [x] No generic middleware chains — explicit method calls
- [x] No event bus abstractions — direct method calls between classes
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — Zipline + vectorbt are the two engines (hardcoded)
- [x] No interface with single implementation — all three classes are concrete

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Weight validation rejects invalid allocations

*For any* allocation weight dictionary where the sum exceeds 1.0 (beyond tolerance) with `allow_overallocation=False`, or where any individual weight is negative, NaN, or Inf, the `ZiplinePortfolioEngine.run()` method SHALL raise `CapitalAllocationError` without modifying any state.

**Validates: Requirements 2.4, 2.5, 2.7**

### Property 2: Strategy-weight bijection enforcement

*For any* set of strategies and allocation weights, if there exists an allocation key with no matching strategy name, OR a strategy name with no corresponding allocation key, the engine SHALL raise `CapitalAllocationError` identifying the orphaned/unallocated name.

**Validates: Requirements 2.8, 2.9, 2.10**

### Property 3: Signal cache round-trip consistency

*For any* simulation producing per-strategy signal arrays, the signal cache passed to the `VectorbtPortfolioAdapter` SHALL contain the same signal values that were generated during the Zipline simulation, guaranteeing both engines evaluate identical signal inputs.

**Validates: Requirements 4.8**

### Property 4: Next-bar-open fill enforcement (vectorbt signal shift)

*For any* non-zero signal at bar index `t` in the vectorbt signal array, the shifted array SHALL have that signal at index `t+1` (and index 0 is always False/0), ensuring no same-bar execution.

**Validates: Requirements 7.3, 7.4**

### Property 5: Metrics JSON serialization round-trip

*For any* valid metrics dictionary produced by `MetricsCalculator.compute_all()`, serializing to JSON (with NaN/Inf → null conversion) and deserializing back SHALL produce a dictionary with the same keys and equivalent finite numeric values.

**Validates: Requirements 6.9**

### Property 6: Strategy name validation

*For any* string input as a strategy name, it SHALL be accepted if and only if it matches `^[a-z][a-z0-9_]*$` with length 1-64, and rejected otherwise with a validation error.

**Validates: Requirements 9.8**

### Property 7: Aggregate tracking error computation

*For any* set of per-strategy tracking errors and their associated allocation weights, the aggregate portfolio-level tracking error SHALL equal the allocation-weighted sum of per-strategy absolute tracking errors.

**Validates: Requirements 5.2**

### Property 8: Strategy count bounds enforcement

*For any* strategy list with 0 strategies or more than 25 strategies, the engine SHALL raise `CapitalAllocationError` specifying the invalid count and the permitted range.

**Validates: Requirements 2.3**

---

## Testing Strategy

### Property-Based Testing (Hypothesis)

The feature involves pure validation logic, numeric computation, and data transformation — all well-suited to property-based testing. Use the `hypothesis` library (already present in `.hypothesis/` directory).

**Configuration:**
- Minimum 100 iterations per property test (`@settings(max_examples=100)`)
- Each test tagged with: `# Feature: zipline-portfolio-engine, Property N: <title>`

**Property tests cover:**
- Weight validation logic (Properties 1, 2, 8)
- Signal shift correctness (Property 4)
- JSON serialization round-trip (Property 5)
- Strategy name regex validation (Property 6)
- Tracking error weighted sum (Property 7)

### Unit Tests (pytest)

**Specific examples and edge cases:**
- Single strategy with weight 1.0 (degenerate portfolio)
- Weight of exactly 0.0 (tracking-only)
- `allow_overallocation=True` with weights summing to 1.5
- Strategy timeout (>5000ms) treated as signal=0
- Strategy exception treated as signal=0
- `vectorbt` not importable → graceful degradation
- Empty bundle directory → `BundleIngestError`
- Missing symbols in bundle → aggregated error message
- DB locked → retry with busy_timeout
- NaN metrics → converted to null in JSON
- `start_date >= end_date` → validation error
- `initial_capital` out of bounds → validation error

### Integration Tests

- Full simulation with 2-3 mock strategies on synthetic data
- Verify DB schema creation on fresh SQLite file
- Verify INSERT OR REPLACE semantics (re-run overwrites)
- End-to-end: strategy instantiation → simulation → metrics → DB write → read back

### Mock Strategy for Testing

```python
class _MockStrategy(BaseStrategy):
    """Deterministic test strategy with configurable signal pattern."""

    @property
    def name(self) -> str:
        return self._name

    @property
    def timeframe(self) -> TimeframeLiteral:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 20

    def generate_signals(self, data: pd.DataFrame) -> dict:
        # Deterministic: long when close > SMA(20), else flat
        sma = data["close"].rolling(20).mean().iloc[-1]
        signal = 1 if data["close"].iloc[-1] > sma else 0
        return {
            "signal": signal,
            "confidence": 0.8,
            "target_position_size": 100.0,
            "metadata": {"stop_loss_price": data["close"].iloc[-1] * 0.95,
                         "take_profit_price": data["close"].iloc[-1] * 1.10},
        }

    def on_fill(self, fill_event: dict) -> None:
        pass
```

---

## Performance Initialization Boundary

ALL heavy operations execute ONCE in `run()` before the simulation loop:
- DB schema initialization (CREATE TABLE IF NOT EXISTS)
- Bundle directory validation
- Symbol availability check (all symbols aggregated)
- Config parsing and Pydantic validation
- Strategy name/parameter validation

Inside `handle_data()` hot loop (per-bar):
- DataFrame construction via `data.history()`
- `generate_signals()` call with timeout
- Signal caching (dict append)
- `order_target_value()` submission

After simulation completes (batch):
- MetricsCalculator calls
- VectorbtPortfolioAdapter validation
- Cross-verification gate
- SQLite writes in a single transaction

---

## Key Design Decisions

| Decision | Rationale |
|----------|-----------|
| Single `TradingAlgorithm` subclass for all strategies | Idiomatic Zipline pattern. One simulation run = one algorithm instance. Strategies are iterated within `handle_data()`. |
| Signal cache as `dict[str, list[int]]` on ZiplineAdapter | Simple, explicit, testable. Avoids re-executing `generate_signals()` in vectorbt path. |
| `CapitalAllocationError` in `src/core/errors.py` | Alongside existing exceptions. Single import location. Exported via `__all__`. |
| `time.perf_counter()` for timeout (not asyncio) | Synchronous module. No event loop. Wall-clock measurement is appropriate. |
| Deferred imports for Zipline/vectorbt | Module importable without those libraries installed. Graceful degradation. |
| NaN → null in JSON serialization | Consistent with `SweepEngine._sanitize_metrics()` behavior. JSON spec has no NaN. |
| `INSERT OR REPLACE` keyed on strategy_name | Re-running simulation updates records. No duplicate accumulation. |
| WAL journal mode + busy_timeout=5000 | Concurrent reads from other processes (drift monitor, evaluation) while engine writes. |
| `bar_size = strategy.timeframe` for data reads | `BaseStrategy.timeframe` returns IBKR-format bar size strings (e.g., `"5 mins"`, `"1 day"`) which map directly to `ParquetStore.read(symbol, sec_type, bar_size)` parameter. No translation needed. |

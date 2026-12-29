# Design Document

## Feature 8.2: Universe Live Execution Path

---

## Overview

Feature 8.2 introduces the live execution path for universe/factor strategies. The core deliverable is a `UniverseRebalanceScheduler` class in `src/execution/universe_scheduler.py` that:

1. Wakes at configurable times (daily/weekly/monthly) per strategy.
2. Loads daily OHLCV from `ParquetStore`, performs inline freshness checking and optional refresh.
3. Fetches snapshot prices via `reqMktData(snapshot=True)` for current-day pricing.
4. Constructs a synthetic daily bar and calls `generate_portfolio()` on each active universe strategy.
5. Converts `PortfolioTarget` weights to share-quantity deltas against the virtual ledger.
6. Submits batch DAY-TIF orders through the existing `ExecutionManager` (bracket-exempt by default, ATR-bracket optional).
7. Tags every order with a `rebalance_id` UUID for audit trail grouping.

A companion `EODRefreshTask` runs daily post-close to keep ParquetStore fresh for the next rebalance cycle, with an optional morning retry pass.

Both the scheduler and EOD refresh task coexist with the single-symbol `StrategyDispatcher` as independent peers within the same `asyncio.TaskGroup` in `live.py`.

---

## Architecture

### Module Placement

```
src/execution/universe_scheduler.py   ← NEW: UniverseRebalanceScheduler, EODRefreshTask, internal helpers
src/execution/__init__.py             ← MODIFIED: add new public names to __all__
src/execution/risk.py                 ← MODIFIED: add strategy_type parameter to RiskGate.evaluate()
src/execution/execution.py            ← MODIFIED: add rebalance_id column to order_audit DDL
src/core/config.py                    ← MODIFIED: extend ExecutionConfig with universe fields
src/strategy/base_universe.py         ← MODIFIED: add bracket_policy property
src/cli/research/commands.py          ← MODIFIED: add --universe argument and _resolve_universe_symbols()
```

### Architectural Diagram

```mermaid
graph TB
    subgraph "live.py — asyncio.TaskGroup"
        SD["StrategyDispatcher<br>(single-symbol)"]
        URS["UniverseRebalanceScheduler<br>(universe strategies)"]
        EOD["EODRefreshTask<br>(daily post-close)"]
    end

    subgraph "Shared Infrastructure"
        EM["ExecutionManager"]
        RG["RiskGate"]
        VL["VirtualLedger"]
        CA["CapitalAllocator"]
        SP["StatePersistence"]
        GW["IBKRGateway"]
        PS["ParquetStore"]
        RL["RateLimiter"]
        KS["kill_switch_event"]
        SE["shutdown_event"]
    end

    URS -->|"submit_signal()"| EM
    URS -->|"get_position()"| VL
    URS -->|"get_capital_summary()"| CA
    URS -->|"transition_state()"| SP
    URS -->|"read() / write()"| PS
    URS -->|"request_market_data(snapshot=True)"| GW
    URS -->|"checks"| KS
    URS -->|"checks"| SE
    EM -->|"evaluate(strategy_type='universe')"| RG
    EM -->|"placeOrder()"| GW
    EOD -->|"request_historical_data()"| GW
    EOD -->|"write()"| PS
    SD -->|"submit_signal()"| EM
```

### Thread Boundary Compliance

| Direction | Mechanism | Compliance |
|-----------|-----------|------------|
| **Inbound** (IBKR → asyncio) | `janus_queue.async_q.get()` → event dicts dispatched to scheduler | ✅ tech_constraints.md §2 |
| **Outbound** (asyncio → IBKR) | Direct `gateway.request_market_data()`, `gateway.request_historical_data()` calls from asyncio thread | ✅ Thread-safe via ibapi `Connection.lock` |
| **Rate limiting** | All outbound calls go through shared `RateLimiter.acquire()` inside gateway methods | ✅ GW-07 50 msg/sec cap |
| **Kill switch** | `kill_switch_event.is_set()` checked at all cancellation checkpoints | ✅ No `call_soon_threadsafe` needed (scheduler is pure asyncio) |

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/core/config.py` → `SystemConfig` | Universe config | Constructor injection via `LiveContext.config` | `SystemConfig` (frozen Pydantic `BaseModel`) — specifically `config.execution` and `config.capital.strategy_weights` | ✅ Read code: `SystemConfig.execution: ExecutionConfig`, `SystemConfig.capital: CapitalConfig` |
| `src/core/context.py` → `LiveContext` | Shared infrastructure | Constructor injection | Frozen `@dataclass` with `config`, `janus_queue`, `request_id_dispenser`, `audit_db_path`, `state_db_path`, `notifier`, `order_id_dispenser`, `rate_limiter` | ✅ Read code: all 8 fields confirmed |
| `src/gateway/gateway.py` → `IBKRGateway` | Snapshot prices, historical bars | Direct async method calls | `request_market_data(req_id: int, contract: Any, generic_tick_list: str, snapshot: bool, regulatory_snapshot: bool) -> None`; `cancel_market_data(req_id: int) -> None`; `request_historical_data(req_id: int, contract: Any, end_date_time: str, duration_str: str, bar_size_setting: str, what_to_show: str, use_rth: int, format_date: int, keep_up_to_date: bool) -> None` | ✅ Read code: exact signatures confirmed at lines 1339, 1368, 1491 |
| `src/gateway/gateway.py` → janus async_q | Tick price events, snapshot end events, historical data events | `await janus_queue.async_q.get()` | Event dicts: `{"type": "TickPriceEvent", "req_id": int, "tick_type": int, "price": float, ...}`, `{"type": "TickSnapshotEndEvent", "req_id": int}`, `{"type": "HistoricalDataEvent", ...}`, `{"type": "HistoricalDataEndEvent", "req_id": int}` | ✅ Read code: gateway `_push_event()` puts structured dicts onto `janus_queue.sync_q` |
| `src/data/historical/parquet_store.py` → `ParquetStore` | Daily OHLCV DataFrames | Direct method call | `read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame | None`; `write(df: pd.DataFrame, symbol: str, sec_type: str, bar_size: str) -> Path` | ✅ Read code: exact signatures confirmed |
| `src/execution/execution.py` → `VirtualLedger` | Current positions | Direct method call | `get_position(strategy_name: str, symbol: str) -> VirtualPosition` — returns default FLAT if absent; `get_positions_for_strategy(strategy_name: str) -> dict[str, VirtualPosition]` | ✅ Read code: exact signatures confirmed. `VirtualPosition.quantity: Decimal`, `VirtualPosition.avg_entry_price: Decimal` |
| `src/execution/capital.py` → `CapitalAllocator` | Allocated capital | Direct method call | `get_capital_summary(strategy_name: str) -> CapitalSummary` — raises `KeyError` if not in weights; `CapitalSummary.allocated: Decimal` | ✅ Read code: confirmed. `validate_activation(strategy_name: str) -> None` raises `ConfigurationError` |
| `src/execution/state.py` → `StatePersistence` | Strategy states, session phase | Direct method call | `get_session_state() -> dict[str, object] | None`; `get_state(strategy_name: str) -> str` raises `KeyError`; `register_strategy(strategy_name: str, initial_state: str) -> None`; `transition_state(strategy_name: str, to_state: str, *, reason: str) -> None` | ✅ Read code: confirmed |
| `src/strategy/base_universe.py` → `BaseUniverseStrategy` | Strategy instances | Loaded via `load_strategy_class()` + instantiation | ABC with properties: `name: str`, `universe_symbols: list[str]`, `rebalance_frequency: RebalanceFrequencyLiteral`, `min_warmup_bars: int`; method: `generate_portfolio(universe_data: dict[str, pd.DataFrame]) -> PortfolioTarget | PortfolioTargetDict` | ✅ Read code: confirmed. No `bracket_policy` property yet — MUST be added |
| `src/strategy/validation_gate.py` → `load_strategy_class()` | Strategy class loading | Direct function call | `load_strategy_class(module_path: Path) -> type` — already discovers both `BaseStrategy` and `BaseUniverseStrategy` subclasses | ✅ Read code: confirmed. Already handles both base classes (lines 1114-1119). No `base_class` parameter needed — already filters for both |
| `src/strategy/validation_gate.py` → `validate_strategy_module()` | AST security scan | Direct function call | Existing function for VG-02 security gate | ✅ Confirmed available |
| `src/core/request_ids.py` → `RequestIdDispenser` | Unique request IDs | `dispenser.next() -> int` | Thread-safe monotonic int via `threading.Lock` | ✅ Read code: confirmed |
| `src/indicators/core.py` → `atr()` | ATR values for optional bracket computation | Direct function call | `atr(high: NDArray[np.float64], low: NDArray[np.float64], close: NDArray[np.float64], period: int) -> NDArray[np.float64]` | ✅ Read code: confirmed at line 710. Returns NaN for warmup positions. |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/execution/execution.py` → `ExecutionManager.submit_signal()` | Rebalance order signals | Direct async method call | `submit_signal(strategy_name: str, signal: Any, contract: Any, last_price: float, bar_close_time: datetime, timeframe: str, bracket_policy: Any = None, allow_outside_rth: bool = False) -> OrderResult` | ✅ Read code: confirmed. `signal` accepts `SignalOutput` or dict. `bracket_policy` defaults to `BracketPolicy.MANDATORY` if `None` — scheduler MUST pass `BracketPolicy.EXEMPT` explicitly. `last_price` is `float` (not Decimal). `OrderResult.status: str` = `"submitted"`, `"validation_error"`, `"flat_signal"`, `"zero_delta"`, `"risk_rejected"`, `"gateway_error"`, etc. |
| `src/execution/execution.py` → `ExecutionManager.register_strategy()` | Strategy registration for fill routing | Direct method call | `register_strategy(name: str, instance: Any) -> None` — overwrites silently | ✅ Read code: confirmed |
| `src/execution/risk.py` → `RiskGate.evaluate()` | Order evaluation | Called by ExecutionManager (not directly by scheduler) | Current signature has NO `strategy_type` param — **MUST be added** as `strategy_type: str = "single_symbol"` keyword-only arg | ⚠️ Modification required — new `strategy_type` parameter |
| `src/execution/state.py` → `StatePersistence` | State transitions, order audit | Direct method call | `transition_state()` for lifecycle management. Order audit via `ExecutionManager._write_ahead_audit()` — the `rebalance_id` column must be added to `_ORDER_AUDIT_DDL` in `execution.py` | ⚠️ Modification required — new `rebalance_id TEXT` column in DDL |
| `src/data/historical/parquet_store.py` → `ParquetStore.write()` | EOD refresh bars | Direct method call from `EODRefreshTask` | `write(df, symbol, sec_type, bar_size) -> Path` — scoped exception: live.py writing to ParquetStore for EOD refresh | ✅ Confirmed API exists |
| Feature 8.3 (Portfolio-Level Risk Policy) | Scheduler + positions | PLANNED — not yet implemented | Feature 8.3 consumes universe strategy positions from VirtualLedger and may add weight-limit/sector-cap gates. The current design's `strategy_type` parameter provides the hook. | PLANNED |
| Feature 8.4 (Theoretical Performance Monitor) | `rebalance_id` in order_audit | PLANNED — not yet implemented | Feature 8.4 consumes `rebalance_id`-tagged rows from `order_audit` for theoretical-vs-actual PnL comparison. The `rebalance_id TEXT` column added here is the data contract. | PLANNED |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `live_state.sqlite` | `strategy_state` | UPDATE `current_state`, `isolation_count` | Strategy activation, isolation, disable |
| `live_state.sqlite` | `strategy_positions` | UPDATE via `StatePersistence.persist_positions()` | Fill callbacks processed by ExecutionManager |
| `live_state.sqlite` | `strategy_transitions` (audit.sqlite) | INSERT | Every `transition_state()` call |
| `audit.sqlite` | `order_audit` | INSERT (PENDING_SUBMIT), UPDATE (status transitions) | Write-ahead audit + fill callbacks |
| `data/historical/*.parquet` | Parquet files | WRITE (append-and-rename) | EODRefreshTask daily post-close |

### Signature Mismatches and Required Modifications

1. **`RiskGate.evaluate()` — missing `strategy_type` parameter**: The current signature (17 keyword-only params) has no mechanism to skip gates for universe strategies. A new `strategy_type: str = "single_symbol"` keyword-only parameter must be added. All existing call sites use the default and are unaffected.

2. **`_ORDER_AUDIT_DDL` — missing `rebalance_id` column**: The current DDL has no `rebalance_id` column. Add `rebalance_id TEXT` (NULLable) after the `rejection_reason` column. Since the DDL uses `CREATE TABLE IF NOT EXISTS`, existing databases retain their schema — the column is added via a migration `ALTER TABLE` on first use.

3. **`BaseUniverseStrategy` — missing `bracket_policy` property**: The ABC has no `bracket_policy` property. Add a non-abstract property with default return `"exempt"`. Subclasses MAY override to return `"atr_bracket"`.

4. **`ExecutionManager.submit_signal()` — `rebalance_id` passthrough**: The current method signature has no `rebalance_id` parameter. Add an optional `rebalance_id: str | None = None` keyword-only parameter. The value is written to the `order_audit` row if provided. Existing callers are unaffected.

5. **`load_strategy_class()` — no change needed**: The function already discovers both `BaseStrategy` and `BaseUniverseStrategy` subclasses (verified in code). The scheduler uses it as-is and then performs its own `isinstance(cls, type) and issubclass(cls, BaseUniverseStrategy)` check.

---

## Components and Interfaces

### 1. UniverseRebalanceScheduler

```python
class UniverseRebalanceScheduler:
    """Orchestrates scheduled-wake rebalance cycles for universe strategies.

    Coexists with StrategyDispatcher as an independent peer within the
    same asyncio.TaskGroup in live.py.
    """

    def __init__(
        self,
        context: LiveContext,
        execution_manager: ExecutionManager,
        state_persistence: StatePersistence,
        capital_allocator: CapitalAllocator,
        parquet_store: ParquetStore,
        gateway: IBKRGateway,
        kill_switch_event: asyncio.Event,
        notifier: object | None = None,
    ) -> None: ...

    async def run(self, shutdown_event: asyncio.Event) -> None:
        """Main entry point — schedules and manages rebalance cycles.

        Awaits until either shutdown_event or kill_switch_event is set.
        """
        ...

    async def _wait_for_operational(
        self,
        shutdown_event: asyncio.Event,
    ) -> bool:
        """Block until session phase is 'operational'. Returns False if interrupted."""
        ...

    def _discover_strategies(self) -> list[_ActiveUniverseStrategy]:
        """Load and validate universe strategies from config."""
        ...

    def _activate_strategy(
        self,
        strategy_cls: type,
    ) -> _ActiveUniverseStrategy | None:
        """Instantiate, validate, register. Returns None on failure.

        Checks name collision against ExecutionManager._strategy_registry before
        calling register_strategy(). This pre-check is necessary because
        register_strategy() intentionally allows silent overwrites (used for
        reconnection re-registration in StrategyDispatcher). The scheduler must
        not overwrite an existing single-symbol strategy's registration.
        """
        ...

    async def _run_rebalance_cycle(
        self,
        active: _ActiveUniverseStrategy,
        shutdown_event: asyncio.Event,
    ) -> None:
        """Execute a complete rebalance: data → snapshot → signal → delta → orders."""
        ...

    def _compute_next_wake(
        self,
        strategy: _ActiveUniverseStrategy,
        now_et: datetime,
    ) -> datetime:
        """Compute the next wake time in UTC for a given strategy."""
        ...

    async def _sleep_until(
        self,
        target_utc: datetime,
        shutdown_event: asyncio.Event,
    ) -> bool:
        """Sleep with 60-second polling for cancellation. Returns False if interrupted."""
        ...

    def _already_rebalanced_today(
        self,
        strategy_name: str,
        rebalance_date: date,
    ) -> bool:
        """Check order_audit for existing rebalance_id for this strategy+date.

        Query: SELECT 1 FROM order_audit WHERE strategy_name = ?
        AND rebalance_id IS NOT NULL AND DATE(created_at) = ? LIMIT 1
        where the date parameter is the rebalance date in YYYY-MM-DD format.
        Uses SQLite's DATE() function to extract the calendar date from the
        created_at ISO timestamp.
        """
        ...
```

### 2. _ActiveUniverseStrategy (internal dataclass)

```python
@dataclasses.dataclass
class _ActiveUniverseStrategy:
    """Runtime state for an activated universe strategy."""
    instance: BaseUniverseStrategy
    name: str
    universe_symbols: list[str]
    rebalance_frequency: str
    min_warmup_bars: int
    bracket_policy: str           # "exempt" or "atr_bracket" (resolved)
    bracket_config: _BracketConfig | None  # ATR params if applicable
    next_wake_utc: datetime | None
    consecutive_failures: int = 0
```

### 3. SnapshotCollector (internal)

```python
class _SnapshotCollector:
    """Fetches current prices for universe symbols via reqMktData(snapshot=True).

    Two-phase operation:
      1. Issue phase: submit requests sequentially through rate limiter.
      2. Collection phase: await responses concurrently via dedicated consumer queue.

    The SnapshotCollector registers a temporary consumer with the gateway via
    gateway.register_consumer(name='_snapshot_collector', queue=self._event_queue,
    event_types=frozenset({'TickPriceEvent', 'TickSnapshotEndEvent'})) before
    starting the issue phase. The dedicated asyncio.Queue receives only
    snapshot-related events via the gateway's per-consumer fan-out mechanism
    (GW-06). After collection completes (or on abort), the collector calls
    gateway.deregister_consumer('_snapshot_collector') to clean up. The collector
    does NOT read from janus_queue.async_q directly — that would steal events
    intended for other consumers.
    """

    def __init__(
        self,
        gateway: IBKRGateway,
        request_id_dispenser: RequestIdDispenser,
        kill_switch_event: asyncio.Event,
        shutdown_event: asyncio.Event,
        snapshot_timeout_sec: int = 10,
    ) -> None: ...

    async def collect(
        self,
        symbols: list[str],
        contracts: dict[str, Any],
    ) -> dict[str, float]:
        """Return {symbol: last_price} for all successfully snapshotted symbols.

        Failed symbols are omitted from the result dict.
        """
        ...
```

### 4. DeltaComputationEngine (internal)

```python
class _DeltaComputationEngine:
    """Converts PortfolioTarget weights to share-quantity deltas.

    All arithmetic uses decimal.Decimal via to_execution_decimal().
    """

    @staticmethod
    def compute(
        portfolio_target: PortfolioTarget,
        snapshot_prices: dict[str, float],
        portfolio_equity: Decimal,
        current_positions: dict[str, VirtualPosition],
        rebalance_id: str,
    ) -> list[_DeltaOrder]:
        """Produce ordered list of (symbol, action, abs_qty, limit_price, rebalance_id).

        SELL orders precede BUY orders in the returned list.
        """
        ...
```

### 5. _DeltaOrder (internal dataclass)

```python
@dataclasses.dataclass(frozen=True)
class _DeltaOrder:
    """A single rebalance delta to submit."""
    symbol: str
    action: str            # "BUY" or "SELL"
    quantity: Decimal       # Absolute unsigned quantity
    limit_price: Decimal    # Snapshot price for LMT order
    rebalance_id: str
```

### 6. EODRefreshTask

```python
class EODRefreshTask:
    """Daily post-close task that refreshes ParquetStore for universe symbols.

    Runs at configurable post-close time (default 16:30 ET).
    Optional morning retry pass (default 08:00 ET) for failed symbols.
    """

    def __init__(
        self,
        context: LiveContext,
        gateway: IBKRGateway,
        parquet_store: ParquetStore,
        kill_switch_event: asyncio.Event,
        rebalance_lock: asyncio.Lock,
    ) -> None: ...

    async def run(self, shutdown_event: asyncio.Event) -> None:
        """Main loop — sleep until refresh time, then fetch daily bars."""
        ...

    async def _refresh_symbols(
        self,
        symbols: list[str],
        sec_type: str,
        shutdown_event: asyncio.Event,
    ) -> tuple[int, int]:
        """Fetch and write daily bars. Returns (success_count, fail_count)."""
        ...

    def _get_universe_symbols(self) -> list[str]:
        """Collect union of all active universe strategy symbols."""
        ...

    def _validate_bar(self, df: pd.DataFrame, symbol: str) -> bool:
        """Validate received bar against canonical schema before ParquetStore write."""
        ...
```

### 7. _BracketConfig (internal dataclass)

```python
@dataclasses.dataclass(frozen=True)
class _BracketConfig:
    """Per-strategy ATR bracket configuration."""
    atr_period: int = 14
    stop_loss_atr_multiplier: float = 2.0
    take_profit_atr_multiplier: float = 3.0
```

### 8. RiskGate.evaluate() — modified signature

```python
def evaluate(
    self,
    *,
    strategy_name: str,
    symbol: str,
    action: str,
    quantity: Decimal,
    limit_price: Decimal | None,
    last_price: Decimal,
    bar_close_time: datetime,
    timeframe: str,
    bracket_policy: BracketPolicy,
    stop_loss_price: Decimal | None,
    take_profit_price: Decimal | None,
    is_exit_order: bool,
    allow_outside_rth: bool = False,
    virtual_ledger: VirtualLedger | None = None,
    now_utc: datetime | None = None,
    strategy_type: str = "single_symbol",   # ← NEW
) -> GateResult:
    """Evaluate a signal through the 10-gate pipeline.

    When strategy_type == "universe":
      - Gate 3 (No-fly zone): SKIPPED
      - Gate 4 (Signal freshness): SKIPPED
      - Gate 9 (Bracket check): SKIPPED when bracket_policy == EXEMPT
    """
```

### 9. ExecutionManager.submit_signal() — modified signature

```python
async def submit_signal(
    self,
    strategy_name: str,
    signal: Any,
    contract: Any,
    last_price: float,
    bar_close_time: datetime,
    timeframe: str,
    bracket_policy: Any = None,
    allow_outside_rth: bool = False,
    rebalance_id: str | None = None,    # ← NEW
    strategy_type: str = "single_symbol",  # ← NEW (passed through to RiskGate)
) -> OrderResult:
```

### 10. BaseUniverseStrategy — added property

```python
# In src/strategy/base_universe.py
@property
def bracket_policy(self) -> str:
    """Bracket policy for orders from this strategy.

    Default is "exempt" (no SL/TP brackets).
    Override to return "atr_bracket" for dynamic ATR-based brackets.
    """
    return "exempt"
```

### 11. Config Extensions

```python
class UniverseBracketOverrideConfig(BaseModel):
    """Per-strategy bracket configuration override."""
    model_config = {"frozen": True}

    bracket_policy: Literal["exempt", "atr_bracket"]
    atr_period: int = Field(default=14, ge=2)
    stop_loss_atr_multiplier: float = Field(default=2.0, gt=0.0)
    take_profit_atr_multiplier: float = Field(default=3.0, gt=0.0)


# Added to ExecutionConfig:
class ExecutionConfig(BaseModel):
    # ... existing fields ...

    # ── Universe strategy fields (Feature 8.2) ───────────────────────
    universe_strategies: list[str] = Field(default_factory=list)
    # Each entry is a module stem name (e.g., "momentum_large_cap"), resolved to
    # src/strategy/implementations/{name}.py at activation time — matching the
    # pattern used by StrategyDispatcher._activate_single_strategy(). This is NOT
    # a Python import path or a full filesystem path.
    daily_wake_time_et: str = Field(default="15:30")
    weekly_rebalance_day: int = Field(default=0, ge=0, le=4)
    order_submission_deadline_et: str = Field(default="15:55")
    eod_refresh_time_et: str = Field(default="16:30")
    eod_refresh_enabled: bool = True
    snapshot_timeout_sec: int = Field(default=10, ge=1)
    snapshot_failure_alert_threshold_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    stale_inline_refresh_max: int = Field(default=10, ge=0, le=50)
    min_fresh_data_pct: float = Field(default=90.0, gt=0.0, le=100.0)
    universe_bracket_overrides: dict[str, UniverseBracketOverrideConfig] = Field(default_factory=dict)
    eod_refresh_retry_time_et: str = Field(default="08:00")
    eod_refresh_retry_enabled: bool = True
```

### 12. CLI Extension — `_resolve_universe_symbols()`

```python
# In src/cli/research/commands.py

def _resolve_universe_symbols(
    universe_arg: str,
    config: SystemConfig,
) -> list[str]:
    """Resolve universe strategy symbols from a name or 'all'.

    Returns a deduplicated list of symbols.
    Raises SystemExit on resolution failure.
    """
    ...
```

---

## Data Models

### New Pydantic Models

None required — `PortfolioTarget`, `SignalOutput`, `SignalMetadata` already exist. `UniverseBracketOverrideConfig` (above) is the only new Pydantic model.

### Internal Dataclasses

- `_ActiveUniverseStrategy` — mutable runtime state per strategy
- `_DeltaOrder` — frozen, one per rebalance delta
- `_BracketConfig` — frozen, per-strategy ATR parameters

### Database Schema Changes

**`order_audit` in `audit.sqlite` — add `rebalance_id TEXT` column:**

The DDL in `src/execution/execution.py` (`_ORDER_AUDIT_DDL`) is modified to include the column:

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
    rebalance_id TEXT,            -- NEW: UUID4 for rebalance cycle grouping (NULL for non-rebalance orders)
    created_at TEXT NOT NULL,
    submitted_at TEXT,
    last_updated_at TEXT NOT NULL,
    UNIQUE(order_id)
);
```

For existing databases where the table already exists, `ExecutionManager.initialize_audit_db()` adds a migration step:

```python
# After CREATE TABLE IF NOT EXISTS, attempt to add column if missing:
try:
    conn.execute("ALTER TABLE order_audit ADD COLUMN rebalance_id TEXT")
except sqlite3.OperationalError:
    pass  # Column already exists
```

### Config YAML Schema (new keys under `execution:`)

```yaml
execution:
  # ... existing fields ...

  # Universe strategy configuration (Feature 8.2)
  universe_strategies: []                    # list[str] — strategy module names
  daily_wake_time_et: "15:30"                # HH:MM US/Eastern
  weekly_rebalance_day: 0                    # 0=Mon, 1=Tue, ..., 4=Fri
  order_submission_deadline_et: "15:55"      # HH:MM US/Eastern
  eod_refresh_time_et: "16:30"              # HH:MM US/Eastern
  eod_refresh_enabled: true
  snapshot_timeout_sec: 10
  snapshot_failure_alert_threshold_pct: 0.0
  stale_inline_refresh_max: 10
  min_fresh_data_pct: 90.0
  universe_bracket_overrides: {}
  eod_refresh_retry_time_et: "08:00"
  eod_refresh_retry_enabled: true
```

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Delta computation produces correct signed quantities

*For any* valid `PortfolioTarget` (weights ≥ 0, sum ≤ 1.0), *for any* set of snapshot prices (positive finite), and *for any* existing virtual ledger positions (non-negative or non-positive quantities), the delta computation SHALL produce a delta list where: for every symbol, `current_position + signed_delta == floor((weight × equity) / price)`.

**Validates: Requirements 7.1, 7.2, 7.3**

### Property 2: Delta ordering — sells before buys

*For any* non-empty delta list produced by the delta computation engine, all `"SELL"` entries SHALL precede all `"BUY"` entries in the list ordering.

**Validates: Requirements 7.4, 8.9**

### Property 3: Decimal money path isolation

*For any* delta computation, the intermediate and final values for `portfolio_equity`, `target_shares`, `current_qty`, and `delta` SHALL all be `decimal.Decimal` instances. No `float` or `numpy.float64` value SHALL appear in any intermediate arithmetic step.

**Validates: Requirements 7.1 (Decimal constraint)**

### Property 4: Synthetic bar construction invariants

*For any* symbol with a valid previous close and a valid snapshot price, the constructed synthetic bar SHALL have: `open == previous_close`, `high == snapshot_price`, `low == snapshot_price`, `close == snapshot_price`, `volume == 0.0`, `synthetic == True`, and `timestamp` equal to the current trading day at 00:00 UTC.

**Validates: Requirements 4.3**

### Property 5: Data freshness gate — abort on insufficient coverage

*For any* universe with N total symbols, if the count of symbols with fresh data (latest bar ≥ T-1) after inline refresh attempts is less than `ceil(N × min_fresh_data_pct / 100)`, *then* the rebalance cycle SHALL be aborted and no orders SHALL be submitted.

**Validates: Requirements 5.3**

### Property 6: Kill switch halts all processing

*For any* point during a rebalance cycle, if `kill_switch_event.is_set()` becomes True at any cancellation checkpoint, *then* no subsequent snapshot requests, `generate_portfolio()` calls, or order submissions SHALL occur for that cycle.

**Validates: Requirements 14.1, 14.2, 14.3**

### Property 7: Rebalance ID uniqueness and tagging

*For any* rebalance cycle, all orders submitted in that cycle SHALL share the same `rebalance_id` UUID, and that UUID SHALL be unique across all rebalance cycles (UUID4 collision probability negligible).

**Validates: Requirements 15.1, 15.2**

### Property 8: Double-wake prevention

*For any* strategy, if a rebalance cycle has already been completed for the current rebalance period (verified by checking `order_audit` for orders with a `rebalance_id` matching the strategy name and rebalance date), *then* the scheduler SHALL NOT initiate another rebalance cycle for that period.

**Validates: Requirements 2.5**

### Property 9: Gate skipping for universe strategies

*For any* order evaluated with `strategy_type == "universe"`, Gate 3 (no-fly zone) and Gate 4 (signal freshness) SHALL be skipped. Gate 9 (bracket check) SHALL be skipped if and only if `bracket_policy == BracketPolicy.EXEMPT`. All other gates (1, 2, 5, 6, 7, 8, 10) SHALL be evaluated normally.

**Validates: Requirements 11.1, 11.2**

### Property 10: Bracket policy resolution order

*For any* universe strategy, the resolved bracket policy SHALL equal: (1) `config.execution.universe_bracket_overrides.{name}.bracket_policy` if the key exists, else (2) `strategy.bracket_policy` property value, else (3) `"exempt"`. Config overrides SHALL always take precedence over strategy-declared defaults.

**Validates: Requirements 17.1**

### Property 11: EOD bar validation before ParquetStore write

*For any* bar received during EOD refresh, the bar SHALL be written to ParquetStore if and only if all validation checks pass: (a) all 5 OHLCV columns present and non-null, (b) timestamp is timezone-aware UTC, (c) open/high/low/close are positive finite floats, (d) volume is non-negative. A bar failing any check SHALL be discarded.

**Validates: Requirements 10.6**

### Property 12: Strategy name collision detection

*For any* universe strategy being activated, if its `name` property matches any name already registered in `ExecutionManager._strategy_registry`, *then* activation SHALL be refused with an error log and the strategy SHALL remain in its prior state.

**Validates: Requirements 1.7 (step f)**

### Property 13: Snapshot price extraction with sentinel filtering

*For any* snapshot response, if the LAST price (tickType=4) is -1.0, ≤ 0.0, NaN, or infinite, *then* the close price (tickType=9) SHALL be used as fallback. If the close price also fails the same check, *then* the snapshot SHALL be classified as failed for that symbol.

**Validates: Requirements 3.4**

### Property 14: Inline refresh pacing compliance

*For any* inline refresh during a rebalance data loading pass, successive `reqHistoricalData` calls SHALL be separated by at least 11 seconds of `asyncio.sleep()`.

**Validates: Requirements 5.2 (11-second pacing)**

### Property 15: Config validation — wake before deadline

*For any* configuration, the parsed `daily_wake_time_et` SHALL be strictly earlier than `order_submission_deadline_et`. A violation SHALL raise `ConfigurationError` at startup.

**Validates: Requirements 16.2**

### Property 16: Consecutive failure isolation

*For any* universe strategy, if 3 consecutive rebalance failures occur (validation errors, exceptions, or timeouts — all contributing to the same counter), *then* the strategy SHALL be isolated. The counter SHALL reset to zero on any successful `generate_portfolio()` completion.

**Validates: Requirements 6.4, 6.5**

### Property 17: Orphaned position rehydration

*For any* universe strategy removed from `config.execution.universe_strategies` between restarts, if the strategy's positions still exist in `live_state.sqlite`, *then* boot reconciliation SHALL rehydrate those positions, include them in the position verification sum, and log a WARNING. The positions SHALL NOT be auto-flattened.

**Validates: Requirements 18.5**

### Property 18: Full exit delta for dropped symbols

*For any* symbol present in the virtual ledger under a universe strategy but absent from (or with weight 0.0 in) the `PortfolioTarget.positions`, the delta computation SHALL produce a SELL delta for the full current position quantity.

**Validates: Requirements 7.5**

---

## Error Handling

### Error Classification Matrix

| Error Source | Error Type | Classification | Recovery Action | Alert |
|---|---|---|---|---|
| `generate_portfolio()` | `asyncio.TimeoutError` | Transient | Skip cycle, increment failure counter. Isolate at 3 consecutive. | `[STRATEGY.EXEC] CRITICAL` |
| `generate_portfolio()` | Any exception | Transient | Skip cycle, increment failure counter. | `[STRATEGY.EXEC] CRITICAL` |
| `PortfolioTarget` validation | `ValidationError` | Transient | Skip cycle, increment failure counter. | `[STRATEGY.EXEC] ERROR` |
| Snapshot timeout | Per-symbol | Transient | Exclude symbol from rebalance. Alert if threshold exceeded. | `[SYSTEM.DATA] ERROR` + Telegram CRITICAL if > threshold |
| Snapshot error 354 | Not subscribed | Fatal (per symbol) | Permanently skip symbol for cycle. | `[SYSTEM.DATA] WARNING` |
| `reqHistoricalData` error 162 | Pacing violation | Transient | Wait 60s, retry once. Skip on 2nd failure. | `[SYSTEM.DATA] WARNING` |
| `reqHistoricalData` error 321 | Server error | Transient | Retry up to 3× with 30s waits. | `[SYSTEM.DATA] WARNING` |
| `reqHistoricalData` error 366 | No data found | Info | Record as expected gap, skip symbol. | `[SYSTEM.DATA] INFO` |
| `reqHistoricalData` error 354 | Not subscribed | Fatal (per symbol) | Skip symbol permanently for this cycle. | `[SYSTEM.DATA] WARNING` |
| Gateway disconnected during EOD refresh | Connection lost | Fatal (for cycle) | Abort remaining symbols, no retry this cycle. | `[SYSTEM.DATA] WARNING` |
| Kill switch activation | Global | Fatal | Abort all processing immediately. | Handled by kill switch protocol |
| Order submission — Gate 1 reject | Kill switch active | Fatal | Abort ALL remaining orders. | `[ORDER.MGMT] WARNING` |
| Order submission — Gate 2-9 reject | Risk violation | Recoverable | Log, skip order, continue remaining. | `[ORDER.MGMT] WARNING` |
| Order submission — Gateway error | Connection | Fatal (for cycle) | Abort remaining orders. Telegram CRITICAL. | `[ORDER.MGMT] CRITICAL` |
| `CapitalAllocator.get_capital_summary()` | `KeyError` | Configuration | Abort delta computation for strategy. | `[ORDER.MGMT] ERROR` |
| Allocated equity ≤ 0 | Runtime | Recoverable | Skip rebalance cycle. | `[ORDER.MGMT] ERROR` |
| Strategy name collision | Configuration | Blocking | Refuse activation. | `[STRATEGY.EXEC] ERROR` |
| Config validation failure | Startup | Fatal | `sys.exit(1)` via Pydantic | N/A |

### Scoped Exception: Bare `except Exception` in Isolation Path

The isolation protocol for universe strategies catches `Exception` broadly around `generate_portfolio()` to prevent unhandled strategy exceptions from crashing the scheduler. This is the same scoped exception pattern used by `StrategyDispatcher._run_strategy_task()` (Feature 5.1). The catch block logs the full traceback and routes to the isolation state machine.

---

## Testing Strategy

### Test Tier Classification

| Tier | Scope | Examples |
|---|---|---|
| **Unit** | All scheduler logic, delta computation, snapshot collection, config validation, gate skipping, bracket policy resolution, freshness checks, synthetic bar construction, deadline guards, wake time computation, double-wake prevention | No external dependencies — all IBKR interactions mocked |
| **Integration (mocked boundary)** | Full rebalance cycle with mock gateway, mock janus queue, real SQLite (tmp_path), real ParquetStore (tmp_path) | Multi-component flows: wake → data → snapshot → signal → delta → submit |
| **Integration (live connection)** | Real snapshot request round-trip, real `reqHistoricalData` for EOD refresh, real order submission for a paper account | `@pytest.mark.requires_tws` — deferred |

### Test Boundary Design

**External boundary**: `IBKRGateway` methods (`request_market_data`, `cancel_market_data`, `request_historical_data`).

**Mock replacement**: Inject a mock gateway that:
- Records all method calls and their arguments.
- Pushes synthetic `TickPriceEvent`, `TickSnapshotEndEvent`, `HistoricalDataEvent`, `HistoricalDataEndEvent` dicts directly into the test `janus.Queue.sync_q` to simulate IBKR responses.

**Additional mocks**:
- `StatePersistence` — real SQLite via `tmp_path`.
- `ExecutionManager` — mock or real (depending on test scope), with mock gateway and real risk gate.
- `CapitalAllocator` — real instance with injected equity.
- `ParquetStore` — real instance backed by `tmp_path`.
- `RequestIdDispenser` — real instance (counter-only, no external deps).

### Property-Based Testing

Property tests use `hypothesis` with minimum 100 iterations per test.

- **Property 1** (delta correctness): Generate random `PortfolioTarget` (0-20 positions, weights 0.0-1.0 summing ≤ 1.0), random snapshot prices (0.01-10000.0), random existing positions (-1000 to 1000 shares), random equity (1000-1000000). Verify delta invariant.
- **Property 2** (sell-before-buy): Same generators as Property 1. Verify ordering.
- **Property 3** (Decimal isolation): Same generators. Verify all intermediate values are `Decimal`.
- **Property 4** (synthetic bar): Generate random previous close (0.01-10000.0) and random snapshot price (0.01-10000.0). Verify bar fields.
- **Property 5** (freshness gate): Generate random symbol counts (1-500), random fresh/stale splits, random thresholds (1-100). Verify abort decision.
- **Property 9** (gate skipping): Generate random RiskGate inputs. Verify gate skip behavior per strategy_type.
- **Property 10** (bracket resolution): Generate random config overrides, strategy property values. Verify resolution order.
- **Property 13** (sentinel filtering): Generate random price values including -1.0, 0.0, NaN, Inf. Verify fallback logic.
- **Property 15** (config validation): Generate random HH:MM pairs. Verify wake < deadline constraint.
- **Property 18** (full exit delta): Generate random ledger positions and PortfolioTargets with dropped symbols. Verify SELL delta for full quantity.

### Unit Test Coverage

The following acceptance criteria are covered by example-based unit tests:

- Req 1.9: Empty `universe_strategies` → scheduler idles (SMOKE)
- Req 2.4: Weekend skip (EXAMPLE)
- Req 2.7: Sequential execution for coinciding wakes (EXAMPLE)
- Req 3.8: Kill switch during snapshot collection (EXAMPLE)
- Req 4.2: ParquetStore returns None → symbol excluded (EXAMPLE)
- Req 4.7: All symbols excluded → rebalance aborted (EXAMPLE)
- Req 6.2: `asyncio.to_thread` + `wait_for` wrapping (EXAMPLE)
- Req 9.1-9.4: Deadline guard enforcement (EXAMPLE)
- Req 10.7: Error code handling per classification (EXAMPLE for each code)
- Req 10.11: Rebalance lock contention (EXAMPLE)
- Req 10.13: Gateway disconnect during refresh (EXAMPLE)
- Req 10.14: Morning retry pass (EXAMPLE)
- Req 12.2: `on_fill()` exception handling (EXAMPLE)
- Req 13.1-13.5: Strategy isolation protocol (EXAMPLE)
- Req 16.1-16.7: Config validation (EXAMPLE for each constraint)
- Req 17.3-17.7: ATR bracket computation (EXAMPLE)
- Req 18.4-18.5: Boot reconciliation with expired orders and orphaned positions (EXAMPLE)
- Req 19.1-19.8: CLI `--universe` argument (EXAMPLE)
- Req 20.1-20.6: Package structure and exports (EXAMPLE)

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Notes |
|---|---|---|
| ☑ Closed Bars Only | PASS | Universe strategies receive completed daily bars from ParquetStore + a completed synthetic bar (snapshot-derived, not partial). `generate_portfolio()` never sees in-progress bars. |
| ☑ 1-Minute Atomic Baseline | N/A — justified | Universe strategies consume daily bars only. No intraday aggregation is performed. The daily bar in ParquetStore is the base unit. |
| ☑ UTC Normalization | PASS | All timestamps normalized to UTC: ParquetStore data is UTC-indexed, synthetic bar timestamp is `current_trading_day 00:00 UTC`, wake times converted to UTC internally, DST offset recomputed per wake event. |
| ☑ Contiguous Index | N/A — justified | Universe strategies consume a dict of DataFrames (one per symbol), not a single contiguous time series. Per-symbol contiguity is a property of the ParquetStore data (maintained by the normalizer). The scheduler verifies `min_warmup_bars` row count but does not assert contiguity — that's upstream's responsibility. |
| ☑ Parquet Filename Metadata | PASS | EODRefreshTask writes via `ParquetStore.write()` which handles the `{symbol}_{barsize}_{start}_{end}.parquet` rename convention. No direct file manipulation. |
| ☑ Cross-Timeframe Verification | N/A — justified | No multi-timeframe aggregation. Universe strategies operate on daily bars only. |
| ☑ Staleness Guard | PASS (adapted) | Inline freshness check during data loading (Req 5). Each symbol's latest bar date checked against T-1. Stale symbols optionally refreshed inline. `min_fresh_data_pct` gate controls go/no-go. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Notes |
|---|---|---|
| ☑ Janus Inbound / Direct Outbound | PASS | Snapshot responses arrive via janus async_q. Gateway calls (`request_market_data`, `request_historical_data`) are direct from asyncio thread. |
| ☑ 3-Policy Order Lifecycle | PASS | Universe orders use `tif="DAY"` (Req 8.4). The lifecycle_policy config is read by ExecutionManager; universe orders explicitly set DAY TIF. |
| ☑ GTC Bracket Children | PASS (conditional) | When `bracket_policy == "atr_bracket"`, bracket children use `tif="GTC"` per existing ExecutionManager bracket logic. When `bracket_policy == "exempt"`, no brackets are attached. |
| ☑ 10-Gate Risk Matrix | PASS (modified) | All 10 gates evaluated, with Gates 3, 4 skipped for `strategy_type == "universe"` and Gate 9 skipped when `bracket_policy == EXEMPT`. Logged at DEBUG per gate skip. |
| ☑ Signal Freshness Windows | PASS (skipped for universe) | Gate 4 skipped via `strategy_type` parameter — universe signals generated at wake time and submitted immediately. |
| ☑ No-Fly Zone (Close) | PASS (exempt) | Gate 3 skipped for universe strategies. Rebalance timing governed by `order_submission_deadline_et` instead. |
| ☑ Daily Strategy Wake | PASS (adapted) | Universe strategies wake at configurable time (default 15:30 ET). Deadline at 15:55 ET. Different from the single-symbol daily wake at 15:50 ET — the 20-minute window accommodates snapshot collection and data loading. |
| ☑ Write-Ahead Order Audit | PASS | All orders submitted through `ExecutionManager.submit_signal()` which performs write-ahead audit before `placeOrder()`. |
| ☑ PermId Tracking | PASS | Post-submission, orders tracked by PermId through existing `ExecutionManager.on_order_status()` flow. |
| ☑ Decimal Money Path | PASS | Delta computation uses `Decimal` exclusively via `to_execution_decimal()`. Conversion to `float` happens only at the `submit_signal()` boundary (which accepts `last_price: float`). |

---

## Anti-Overengineering Compliance

### Scope Confirmation

- Initial target scope: up to 500 symbols per universe, typical output ~20 positions.
- Maximum concurrent universe strategies: constrained by capital weights (sum ≤ 1.0 across all types).
- Single operator, single broker (IBKR only).
- Deployment: Windows local host AND headless Linux VPS.

### Technology Constraints Verified

- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). `zoneinfo.ZoneInfo("US/Eastern")` for timezone handling. `pathlib.Path` for all paths.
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

- [x] No abstract factory patterns — direct class instantiation
- [x] No plugin discovery mechanisms — strategies loaded from config list
- [x] No generic middleware chains — explicit function calls in scheduler
- [x] No event bus abstractions — janus queue consumed directly
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — ibapi is the sole broker interface

### Design Simplicity Notes

- `_SnapshotCollector`, `_DeltaComputationEngine`, and `_BracketConfig` are **private internal classes**, not public abstractions. They exist for code organization, not for extensibility.
- The scheduler does NOT introduce a separate event loop, task queue, or message bus. It is a single `async def run()` method with a sleep-wake loop.
- EODRefreshTask is a simple fetch loop, not a retry framework or job scheduler.
- No strategy discovery mechanism beyond reading `config.execution.universe_strategies` list and calling `load_strategy_class()`.

---

## Forward-Compatibility Check (§9a)

| Later Feature | Depends on 8.2 | How Current Design Accommodates |
|---|---|---|
| **8.3 — Portfolio-Level Risk Policy** | Universe strategy positions, gate modifications | The `strategy_type` parameter added to `RiskGate.evaluate()` provides the hook for Feature 8.3 to add weight-limit and sector-cap gates. Universe strategy positions are tracked in the standard `VirtualLedger` where 8.3 can query them. The `_ActiveUniverseStrategy` dataclass stores `bracket_policy` which 8.3 may extend. |
| **8.4 — Theoretical Performance Monitor** | `rebalance_id` in `order_audit` | The `rebalance_id TEXT` column in `order_audit` is the data contract 8.4 consumes. All universe orders carry this tag. Feature 8.4 will also need single-symbol tagging — the `rebalance_id` parameter on `submit_signal()` supports this without schema changes. |

No over-building performed: Feature 8.3's actual risk gates and Feature 8.4's `rebalance_cycles` table are NOT implemented here. Only the integration hooks (column, parameter) are included.

---

## Scoped Exceptions and Design Decisions

### Scoped Exception: `live.py` Writing to ParquetStore

`EODRefreshTask` runs within the `live.py` process and writes daily bars to `ParquetStore`. This is a scoped exception to the entry-point isolation rule (`architecture.md` §1: "`research.py` activates `src/data/`"). Justification: without automated EOD refresh, universe strategies would require manual `research.py update` runs between trading sessions, making daily rebalance impractical. The write path is limited to `ParquetStore.write()` calls for daily bars — no download orchestration, no metadata management, no normalization.

### Design Decision: `load_strategy_class()` Not Modified

The existing `load_strategy_class()` already discovers both `BaseStrategy` and `BaseUniverseStrategy` subclasses (verified in code). The scheduler calls it and then filters with `issubclass(cls, BaseUniverseStrategy)` itself, rather than adding a `base_class` parameter. This avoids modifying a shared function for a single consumer.

### Design Decision: Rebalance Lock Between Scheduler and EOD Refresh

An `asyncio.Lock` (`rebalance_lock`) coordinates between the scheduler and EOD refresh to prevent concurrent `reqHistoricalData` and snapshot requests from overwhelming the rate limiter. The scheduler acquires the lock before each rebalance cycle; the EOD refresh acquires it before issuing requests. Timeout: 30 minutes for EOD refresh; the scheduler never waits (it owns the primary time slot).

### Design Decision: Sequential Rebalance for Coinciding Strategies

When multiple universe strategies have the same wake time, they execute sequentially (not concurrently). This avoids: (a) doubling snapshot request volume, (b) interleaving delta orders for different strategies through the rate limiter, (c) complex capital reservation interactions. The `config.execution.universe_strategies` list order determines execution priority.

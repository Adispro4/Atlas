# Design Document — Strategy Dispatcher & Computation Budget (Feature 5.1)

## Overview

The `StrategyDispatcher` is the central orchestration class for live strategy execution. It hosts all active strategies as independent `asyncio.Task` instances within a `TaskGroup`, wraps every `generate_signals()` invocation with timing measurement, Pydantic validation, warmup gating, and error handling, and implements surgical strategy isolation on failure. The dispatcher supports two dispatch modes: Mode A (tick-based via `FeedManager`) and Mode B (historical-wake via `reqHistoricalData`), with per-strategy mode overrides and automatic daily fallback.

The three primary classes live in `src/execution/dispatcher.py`:

- **`StrategyDispatcher`** — lifecycle orchestration, bar delivery, signal submission, isolation protocol
- **`ComputationBudgetEnforcer`** — dual timing measurement (`perf_counter_ns` + `wait_for`), escalation state machine
- **`_HistoricalBarFetcher`** — lightweight Mode B historical bar collection and snapshot pricing

Two existing modules receive targeted modifications:

- **`src/execution/execution.py`** — new `register_strategy()` / `deregister_strategy()` encapsulation methods on `ExecutionManager`
- **`src/core/config.py`** — new fields on `ExecutionConfig` for dispatch mode configuration

---

## Architecture

### Module Placement

```
src/execution/
├── dispatcher.py          # NEW — StrategyDispatcher, ComputationBudgetEnforcer, _HistoricalBarFetcher
├── execution.py           # MODIFIED — register_strategy(), deregister_strategy()
├── reconciliation.py      # UNCHANGED — BootReconciler (dependency: session phase)
├── risk.py                # UNCHANGED — RiskGate (consumed via EM.submit_signal)
├── state.py               # MODIFIED — ALTER TABLE strategy_state ADD COLUMN dispatch_mode
├── __init__.py            # MODIFIED — add StrategyDispatcher to __all__
```

```
src/core/
├── config.py              # MODIFIED — ExecutionConfig new fields + validators
```

### Dependency DAG (runtime imports)

```mermaid
graph TD
    D[src/execution/dispatcher.py] -->|constructor injection| LC[src/core/context.py — LiveContext]
    D -->|duck-typed gateway| GW[src/gateway/gateway.py]
    D -->|subscribe/unsubscribe| FM[src/data/live/feed_manager.py]
    D -->|submit_signal, register/deregister| EM[src/execution/execution.py]
    D -->|transition_state, get_state, update_phase| SP[src/execution/state.py]
    D -->|validate_strategy_module, load_strategy_class| VG[src/strategy/validation_gate.py]
    D -->|SignalOutput.model_validate| SM[src/strategy/models.py]
    D -->|BaseStrategy type check| BS[src/strategy/base.py]
    D -->|BAR_PERIOD_SECONDS, DURATION_STR_MAP| CO[src/core/const.py]
    D -->|SystemConfig| CF[src/core/config.py]
```

No imports from `src/backtest/`, `src/dashboard/`, or `src/notifications/` (direct). The existing `import-linter` contract `"execution must not import backtest"` already covers `src/execution/dispatcher.py` without any new contract.

### Thread Boundary Compliance

| Operation | Thread | Mechanism |
|---|---|---|
| `generate_signals()` wrapping | asyncio event loop | `asyncio.wait_for()` |
| Bar event consumption (Mode A) | asyncio event loop | `asyncio.Queue.get()` |
| Historical bar collection (Mode B) | asyncio event loop | `gateway.request_historical_data()` (acquires rate limiter internally) |
| Snapshot quote (Mode B) | asyncio event loop | `gateway.request_market_data(snapshot=True)` |
| Kill switch monitoring | asyncio event loop | `asyncio.Event.is_set()` |
| `StatePersistence` DB writes | asyncio event loop | Synchronous SQLite (acceptable — sub-ms per write) |

No `threading.Lock` usage. No `asyncio.to_thread()` (all gateway methods are already async). No shared mutable state accessed from the ibapi thread.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO the dispatcher)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/data/live/feed_manager.py` — `FeedManager.subscribe()` | Bar subscription registration | Direct async method call | `subscribe(contract: Any, consumer_name: str, consumer_queue: asyncio.Queue[dict[str, Any]], timeframe: str, min_warmup_bars: int) -> None` | ✅ Signature matches `feed_manager.py` L286-292 |
| `src/data/live/feed_manager.py` — `FeedManager.get_bar_window()` | Rolling bar DataFrame | Direct method call | Returns `pd.DataFrame` with columns `[open, high, low, close, volume, synthetic]`, UTC DatetimeIndex. Returns empty DataFrame if no subscription/bars. | ✅ Verified `feed_manager.py` L523-570 |
| `src/data/live/feed_manager.py` — `FeedManager.get_last_price()` | Latest LAST tick price | Direct method call | `get_last_price(contract_key: int) -> float | None`. Returns `None` if no subscription or no tick received. | ✅ Verified `feed_manager.py` L963-967 |
| `src/data/live/feed_manager.py` — bar fan-out | Completed bar event dict | `asyncio.Queue[dict[str, Any]]` per consumer | Dict with keys: `type`, `con_id`, `symbol`, `timeframe`, `timestamp`, `open`, `high`, `low`, `close`, `volume`, `synthetic` | ✅ Verified `feed_manager.py` `_fan_out_bar()` L806-830 |
| `src/gateway/gateway.py` — `IBKRGateway.register_consumer()` | Event subscription | Direct method call | `register_consumer(name: str, queue: asyncio.Queue[dict[str, Any]], event_types: frozenset[str]) -> None`. Raises `ValueError` on invalid name or duplicate. | ✅ Verified `gateway.py` L1149-1180 |
| `src/gateway/gateway.py` — `IBKRGateway.request_historical_data()` | Historical bar request | Direct async method call | `request_historical_data(req_id: int, contract: Any, end_date_time: str, duration_str: str, bar_size_setting: str, what_to_show: str, use_rth: int, format_date: int, keep_up_to_date: bool) -> None` | ✅ Verified `gateway.py` L1481-1530 |
| `src/gateway/gateway.py` — `IBKRGateway.request_market_data()` | Snapshot quote request | Direct async method call | `request_market_data(req_id: int, contract: Any, generic_tick_list: str = "", snapshot: bool = False, regulatory_snapshot: bool = False) -> None` | ✅ Verified `gateway.py` L1329-1358 |
| `src/gateway/gateway.py` — historical data/tick events | Events from janus async_q | `asyncio.Queue` registered via `register_consumer()` | Dict with `type: "historical_data" | "historical_data_end" | "tick_price"` plus payload fields | ✅ Event types verified in `KNOWN_EVENT_TYPES` `gateway.py` L103-127 |
| `src/execution/state.py` — `StatePersistence.get_session_state()` | Session phase | Direct method call | Returns `dict[str, object] | None` with key `"phase"` (str). Returns `None` if no row. | ✅ Verified `state.py` L682-710 |
| `src/execution/state.py` — `StatePersistence.get_state()` | Strategy lifecycle state | Direct method call | `get_state(strategy_name: str) -> str`. Raises `KeyError` if not registered. | ✅ Verified `state.py` L1415-1430 |
| `src/execution/state.py` — `StatePersistence.get_all_states()` | All strategy states | Direct method call | `get_all_states() -> dict[str, str]`. Returns `{strategy_name: current_state}`. | ✅ Verified `state.py` L1432-1435 |
| `src/strategy/validation_gate.py` — `validate_strategy_module()` | VG-02 AST security scan | Direct function call | `validate_strategy_module(module_path: Path) -> ValidationResult`. `ValidationResult` has `is_valid: bool`, `violations: list`. | ✅ Verified `validation_gate.py` L1083+ |
| `src/strategy/validation_gate.py` — `load_strategy_class()` | Strategy class loader | Direct function call | `load_strategy_class(module_path: Path) -> type`. Raises `FileNotFoundError`, `ImportError`, `TypeError`. | ✅ Verified `validation_gate.py` L881-949 |
| `src/core/context.py` — `LiveContext` | Shared infrastructure | Constructor injection | Frozen dataclass: `config`, `janus_queue`, `request_id_dispenser`, `audit_db_path`, `state_db_path`, `notifier`, `order_id_dispenser`, `rate_limiter` | ✅ Verified `context.py` |
| `src/core/config.py` — `SystemConfig.strategy` | Budget config | Attribute access via `LiveContext.config` | `StrategyConfig` with `computation_time_budgets_ms: dict[str, int]`, `computation_time_budget_ms: int`, `budget_violation_warn_threshold: int`, `budget_violation_disable_threshold: int` | ✅ Verified `config.py` L189-240 |

### Downstream Dependencies (What CONSUMES the dispatcher's output)

| Target Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/execution/execution.py` — `ExecutionManager.submit_signal()` | Validated signal for risk evaluation | Direct async method call | `submit_signal(strategy_name: str, signal: Any, contract: Any, last_price: float, bar_close_time: datetime, timeframe: str, bracket_policy: Any = None, allow_outside_rth: bool = False) -> OrderResult` | ✅ Verified `execution.py` L757-767 |
| `src/execution/execution.py` — `ExecutionManager.register_strategy()` | Strategy instance for fill routing | Direct method call | **NEW method (Decision T3)**: `register_strategy(name: str, instance: Any) -> None` — wraps `_strategy_registry[name] = instance` | PLANNED — pre-task adds this |
| `src/execution/execution.py` — `ExecutionManager.deregister_strategy()` | Strategy removal from fill routing | Direct method call | **NEW method (Decision T3)**: `deregister_strategy(name: str) -> None` — wraps `_strategy_registry.pop(name, None)` | PLANNED — pre-task adds this |
| `src/execution/state.py` — `StatePersistence.register_strategy()` | Strategy DB registration | Direct method call | `register_strategy(strategy_name: str, initial_state: str = "discovered") -> None`. INSERT OR IGNORE. | ✅ Verified `state.py` L1273-1292 |
| `src/execution/state.py` — `StatePersistence.transition_state()` | Lifecycle state transition | Direct method call | `transition_state(strategy_name: str, to_state: str, *, reason: str = "") -> None`. Raises `KeyError`, `StateTransitionError`. Auto-disables at isolation_count >= 3. | ✅ Verified `state.py` L1294-1413 |
| `src/data/live/feed_manager.py` — `FeedManager.unsubscribe()` | Feed cleanup on deactivation | Direct async method call | `unsubscribe(contract: Any, consumer_name: str, timeframe: str) -> None` | ✅ Verified `feed_manager.py` L444-500 |
| `src/gateway/gateway.py` — `IBKRGateway.deregister_consumer()` | Event listener cleanup | Direct method call | `deregister_consumer(name: str) -> None`. No-op if not registered. | ✅ Verified `gateway.py` L1181-1186 |
| `src/gateway/gateway.py` — `IBKRGateway.cancel_order()` | Order cancellation during isolation | Direct async method call | `cancel_order(order_id: int, order_cancel: Any = None) -> None` | ✅ Verified `gateway.py` L1315-1328 |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `live_state.sqlite` | `strategy_state.current_state` | UPDATE | Activation (`"promoted" → "active"`), isolation (`"active" → "isolated"`), disable (`"isolated" → "disabled"`) |
| `live_state.sqlite` | `strategy_state.dispatch_mode` | UPDATE (new column) | Activation writes effective mode |
| `live_state.sqlite` | `strategy_state.isolation_count` | INCREMENT | Each transition to `"isolated"` |
| `audit.sqlite` | `strategy_transitions` | INSERT | Every `transition_state()` call (best-effort) |
| In-memory | `ExecutionManager._strategy_registry` | PUT / DELETE | `register_strategy()` / `deregister_strategy()` |
| In-memory | `VirtualLedger` positions | NO MUTATION by dispatcher | Positions retained on isolation (Req 4.7) |

### Interface Gaps and Notes

- **ExecutionManager has no per-strategy order cancellation method.** The isolation protocol (Req 4 AC-1 step b) needs to cancel all open orders for the isolated strategy. The dispatcher will query the audit DB for `order_audit` rows with `strategy_name = X AND status IN ('SUBMITTED', 'PARTIAL_FILL')` and call `gateway.cancel_order(order_id)` for each. This is a targeted approach that avoids adding a new method to EM and works with the existing audit schema.
- **`StatePersistence.transition_state()` auto-disables at `isolation_count >= 3`.** The dispatcher does NOT need to independently check isolation count — `transition_state()` handles the recursive `isolated → disabled` transition internally (verified in `state.py` L1396-1399). The dispatcher should catch `StateTransitionError` if the auto-disable transition fails.

---

## Components and Interfaces

### 1. `_ActiveStrategy` — Per-Strategy Runtime State

```python
@dataclasses.dataclass(frozen=False)
class _ActiveStrategy:
    """Mutable runtime state for one activated strategy."""

    name: str
    instance: BaseStrategy
    contract: Any  # ContractModel (EquityContract | FutureContract | ...)
    timeframe: str
    min_warmup_bars: int
    dispatch_mode: str  # "tick" | "historical_wake"
    task: asyncio.Task[None] | None = None
    consumer_queue: asyncio.Queue[dict[str, Any]] | None = None  # Mode A only
    budget_enforcer: ComputationBudgetEnforcer | None = None
    bars_delivered: int = 0
    data_exception_counter: int = 0
    has_waked_today: bool = False  # Daily strategies only — prevents double-wake
    rolling_window: collections.deque | None = None  # Mode B only — deque of bar dicts
    con_id: int = 0
```

### 2. `ComputationBudgetEnforcer`

```python
class ComputationBudgetEnforcer:
    """Dual timing measurement and escalation state machine.

    Uses time.perf_counter_ns() for precise measurement and
    tracks consecutive violations per strategy. Independent
    instances per strategy — no shared state.
    """

    def __init__(
        self,
        budget_ms: int,
        hard_kill_multiplier: float = 2.0,
        warn_threshold: int = 1,
        disable_threshold: int = 3,
    ) -> None: ...

    @property
    def consecutive_violations(self) -> int:
        """Current consecutive over-budget count."""
        ...

    @property
    def hard_kill_timeout_seconds(self) -> float:
        """Timeout for asyncio.wait_for() safety net."""
        ...

    def check(self, elapsed_ns: int) -> str:
        """Evaluate elapsed time against budget.

        Returns one of:
        - "ok" — within budget, counter reset to 0
        - "warn_skip" — over budget, counter incremented,
          counter >= warn_threshold → signal should be discarded
        - "disable" — counter reached disable_threshold → isolate
        """
        ...

    def reset(self) -> None:
        """Reset consecutive violation counter to zero.

        Called when a strategy is recovered from isolation
        (if recovery is ever implemented).
        """
        ...
```

### 3. `_HistoricalBarFetcher`

```python
class _HistoricalBarFetcher:
    """Lightweight Mode B historical bar collection.

    Allocates a req_id, calls gateway.request_historical_data(),
    listens for events on a dedicated asyncio.Queue registered with
    the gateway, collects bars with timeout, enforces 11s pacing.
    ~80 lines. No dependency on src/data/live/gap_fill.py.
    """

    # ── Pacing ──
    _PACING_SECONDS: float = 11.0

    def __init__(
        self,
        gateway: Any,
        request_id_dispenser: Any,
        consumer_queue: asyncio.Queue[dict[str, Any]],
    ) -> None:
        """Store gateway ref and dispenser. No I/O."""
        ...

    async def fetch_bars(
        self,
        contract: Any,
        bar_size_setting: str,
        duration_str: str,
        end_date_time: str = "",
        use_rth: int = 1,
        timeout_seconds: float = 60.0,
    ) -> list[dict[str, Any]]:
        """Fetch historical bars via reqHistoricalData.

        Returns list of bar dicts with keys: timestamp (datetime UTC),
        open, high, low, close, volume (all float), synthetic (bool=False).

        Enforces 11s pacing internally. Raises asyncio.TimeoutError
        if no historicalDataEnd received within timeout_seconds.
        """
        ...

    async def fetch_snapshot_price(
        self,
        contract: Any,
        timeout_seconds: float = 10.0,
    ) -> float | None:
        """Fetch a one-shot snapshot price via reqMktData(snapshot=True).

        Returns the LAST tick price, or None if snapshot fails or times out.
        Does NOT maintain a persistent subscription.
        """
        ...

    @staticmethod
    def fold_bars(constituents: list[dict[str, Any]]) -> dict[str, Any]:
        """Deterministic OHLCV fold for batch aggregation (Decision T2).

        open   = constituents[0]["open"]
        high   = max(b["high"] for b in constituents)
        low    = min(b["low"] for b in constituents)
        close  = constituents[-1]["close"]
        volume = sum(b["volume"] for b in constituents)
        timestamp = constituents[0]["timestamp"]
        synthetic = all(b.get("synthetic", False) for b in constituents)
        """
        ...
```

### 4. `StrategyDispatcher`

```python
class StrategyDispatcher:
    """Central orchestration for live strategy execution.

    Manages strategy activation/deactivation, bar delivery,
    signal generation wrapping, and isolation protocol.
    All external dependencies injected via constructor.
    """

    def __init__(
        self,
        context: LiveContext,
        feed_manager: Any,
        execution_manager: Any,
        state_persistence: Any,
        gateway: Any,
        kill_switch_event: asyncio.Event,
        notifier: Any | None = None,
    ) -> None:
        """Store dependencies. No I/O, no activation."""
        ...

    async def run(self, shutdown_event: asyncio.Event) -> None:
        """Main entry point. Starts TaskGroup, activates strategies,
        awaits shutdown or kill switch.

        Blocks until shutdown_event.is_set() or kill_switch_event.is_set(),
        then cancels all strategy tasks, awaits completion, returns None.
        """
        ...

    # ── Strategy Lifecycle ───────────────────────────────────────────

    async def _wait_for_operational(self) -> None:
        """Poll session_state phase until "operational" (Req 1 AC-5).

        Polls every 0.5s. Returns when phase == "operational".
        Exits immediately if kill_switch or shutdown fires.
        """
        ...

    async def _activate_strategies(self, task_group: asyncio.TaskGroup) -> None:
        """Load, validate, and activate all authorized strategies (Req 5).

        1. Read config.execution.strategies
        2. For each name:
           a. Resolve to src/strategy/implementations/{name}.py
           b. validate_strategy_module() — VG-02 AST security gate
           c. load_strategy_class() — get class
           d. Instantiate with stored parameters (if available)
           e. Validate name, timeframe, min_warmup_bars
           f. Duplicate name check (Decision T5)
           g. Verify name exists in capital.strategy_weights
           h. Check DB state — skip if "disabled"
           i. Register strategy in DB + EM + internal tracking
           j. Resolve dispatch mode (Req 9 AC-3)
           k. Subscribe to FeedManager (Mode A) or prepare polling (Mode B)
           l. Start dispatch task in TaskGroup
        """
        ...

    async def _activate_single_strategy(
        self,
        strategy_name: str,
        task_group: asyncio.TaskGroup,
        activated_names: set[str],
    ) -> None:
        """Activate one strategy. Logs and skips on any failure."""
        ...

    async def _deactivate_strategy(self, active: _ActiveStrategy, reason: str) -> None:
        """Cleanly deactivate a strategy (Req 5 AC-5).

        1. Cancel dispatch task
        2. Unsubscribe from FeedManager (Mode A) or stop polling (Mode B)
        3. Deregister from ExecutionManager
        4. Transition state via StatePersistence
        """
        ...

    async def _isolate_strategy(self, active: _ActiveStrategy, reason: str) -> None:
        """Execute the isolation protocol (Req 4 AC-1).

        Atomic sequence (best-effort completion):
        1. transition_state → "isolated"
        2. Cancel open orders for this strategy
        3. Unsubscribe from FeedManager / stop polling
        4. Deregister from ExecutionManager
        5. Log CRITICAL with positions
        6. Send HIGH-priority alert via notifier
        """
        ...

    async def _cancel_strategy_orders(self, strategy_name: str) -> None:
        """Cancel all open orders for a strategy.

        Queries audit DB for order_id where strategy_name matches
        and status IN ('SUBMITTED', 'PARTIAL_FILL'), then calls
        gateway.cancel_order() for each.
        """
        ...

    # ── Dispatch Mode Resolution ─────────────────────────────────────

    def _resolve_dispatch_mode(self, strategy_name: str, timeframe: str) -> str:
        """Determine effective dispatch mode (Req 9 AC-3).

        Priority: per-strategy override > daily auto-fallback > global default.
        Returns "tick" or "historical_wake".
        """
        ...

    # ── Mode A: Tick-Based Dispatch ──────────────────────────────────

    async def _dispatch_mode_a_loop(self, active: _ActiveStrategy) -> None:
        """Mode A consumer loop (Req 6).

        Awaits bar events on strategy's asyncio.Queue, then calls
        _dispatch_bar() for each completed bar. Exits on kill switch
        or task cancellation.
        """
        ...

    # ── Mode B: Historical-Wake Dispatch (Intraday) ──────────────────

    async def _dispatch_mode_b_loop(self, active: _ActiveStrategy) -> None:
        """Mode B intraday polling loop (Req 7).

        Sleeps until next bar boundary, fetches bars via
        _HistoricalBarFetcher, aggregates higher timeframes via
        fold_bars(), then calls _dispatch_bar(). Exits on kill
        switch or task cancellation.
        """
        ...

    def _compute_next_bar_boundary(self, timeframe: str, now_utc: datetime) -> datetime:
        """Compute the next bar boundary for Mode B polling alignment (Req 7 AC-2).

        Aligns to bar period boundaries (e.g., 5-min: HH:00, HH:05, HH:10, etc.).
        Only schedules within RTH.
        """
        ...

    async def _initial_warmup_fill(self, active: _ActiveStrategy) -> None:
        """Fetch initial bars for Mode B warmup (Req 7 AC-10).

        Requests min_warmup_bars + 50 bars in a single fetch.
        """
        ...

    # ── Mode B: Historical-Wake Dispatch (Daily) ─────────────────────

    async def _dispatch_daily_loop(self, active: _ActiveStrategy) -> None:
        """Scheduled-wake for daily strategies (Req 8).

        Sleeps until 15:50:00 US/Eastern on each trading day.
        Skips weekends. Fetches daily bars, constructs DataFrame
        with yesterday as the latest bar, generates signal,
        submits before 15:55:00 ET deadline.
        """
        ...

    def _is_trading_day(self, date: datetime) -> bool:
        """Check if date is a weekday (Req 8 AC-8).

        Returns False for Saturday/Sunday. Holiday detection deferred.
        """
        ...

    # ── Core Dispatch Logic ──────────────────────────────────────────

    async def _dispatch_bar(
        self,
        active: _ActiveStrategy,
        bar_close_time: datetime,
        df: pd.DataFrame,
        last_price: float | None,
    ) -> None:
        """Core dispatch: warmup check → budget enforcement →
        generate_signals() → validation → freshness → no-fly → submit.

        This is the common path for both Mode A and Mode B.

        Steps:
        1. Check strategy state is "active"
        2. Check kill_switch_event.is_set()
        3. Warmup gating: bars_delivered >= min_warmup_bars
        4. Wrap generate_signals(df) in asyncio.wait_for(hard_kill_timeout)
        5. Measure elapsed via perf_counter_ns
        6. Feed elapsed to ComputationBudgetEnforcer.check()
        7. If "disable" → isolate, return
        8. If "warn_skip" → discard signal, return
        9. Validate return via SignalOutput (skip if already SignalOutput)
        10. If signal == 0 → no-op, return
        11. Check kill switch again (race condition guard)
        12. Signal freshness check
        13. No-fly zone check (daily exempt)
        14. Submit to ExecutionManager.submit_signal()
        """
        ...

    # ── Signal Filtering ─────────────────────────────────────────────

    def _check_signal_freshness(
        self,
        bar_close_time: datetime,
        signal_time: datetime,
        timeframe: str,
    ) -> bool:
        """Return True if signal is fresh (Req 10).

        Computes elapsed = signal_time - bar_close_time.
        Compares against timeframe-proportional freshness window.
        Daily → always fresh.
        """
        ...

    def _check_no_fly_zone(self, timeframe: str, now_utc: datetime) -> bool:
        """Return True if submission is allowed (not in no-fly zone) (Req 11).

        Session close 15:55-16:00 US/Eastern blocks 1-min through 4-hour.
        Daily strategies exempt.
        """
        ...
```

### 5. `ExecutionManager` Additions (Decision T3)

```python
# Added to src/execution/execution.py

class ExecutionManager:
    # ... existing code ...

    def register_strategy(self, name: str, instance: Any) -> None:
        """Register a strategy instance for fill routing.

        Called by StrategyDispatcher during activation.
        Must be called before any signal submission for this strategy.
        """
        self._strategy_registry[name] = instance
        logger.info(
            "Strategy registered for fill routing: %s",
            name,
            extra=_DOMAIN,
        )

    def deregister_strategy(self, name: str) -> None:
        """Remove a strategy from fill routing.

        Called by StrategyDispatcher during deactivation or isolation.
        No-op if name not registered.
        """
        removed = self._strategy_registry.pop(name, None)
        if removed is not None:
            logger.info(
                "Strategy deregistered from fill routing: %s",
                name,
                extra=_DOMAIN,
            )
```

### 6. Configuration Schema Additions

```python
# Modified in src/core/config.py

class ExecutionConfig(BaseModel):
    """Order execution lifecycle configuration."""

    model_config = {"frozen": True}

    lifecycle_policy: Literal["market_close", "indefinite", "time_bound"] = "market_close"
    time_bound_default_seconds: int = Field(default=30, ge=1)

    # NEW — Feature 5.1 additions
    dispatch_mode: Literal["tick", "historical_wake"] = "tick"
    strategy_dispatch_modes: dict[str, str] = Field(default_factory=dict)
    strategies: list[str] = Field(default_factory=list)
    mode_b_mtm_snapshots: bool = True

    @model_validator(mode="after")
    def _validate_dispatch_modes(self) -> "ExecutionConfig":
        """Reject invalid per-strategy dispatch mode overrides."""
        valid_modes = {"tick", "historical_wake"}
        for name, mode in self.strategy_dispatch_modes.items():
            if mode not in valid_modes:
                raise ValueError(
                    f"Invalid dispatch mode '{mode}' for strategy '{name}'. "
                    f"Must be one of: {sorted(valid_modes)}"
                )
        return self

    @model_validator(mode="after")
    def _warn_orphan_dispatch_overrides(self) -> "ExecutionConfig":
        """Log WARNING for dispatch mode overrides not in strategies list.

        Cannot log from Pydantic validator (no logger context), so this
        collects orphans into a field that the dispatcher reads at startup.
        """
        orphan_keys = set(self.strategy_dispatch_modes) - set(self.strategies)
        # Orphans stored for runtime warning by dispatcher
        object.__setattr__(self, "_orphan_dispatch_keys", frozenset(orphan_keys))
        return self
```

**config.yaml example:**

```yaml
execution:
  lifecycle_policy: "market_close"
  time_bound_default_seconds: 30
  dispatch_mode: "tick"                    # Global default: "tick" | "historical_wake"
  strategies:                              # Authorized strategy names
    - "my_sma"
    - "my_rsi"
    - "my_daily_swing"
  strategy_dispatch_modes:                 # Per-strategy overrides (optional)
    my_daily_swing: "historical_wake"      # Override: daily uses historical-wake
  mode_b_mtm_snapshots: true               # Enable snapshot quotes for Mode B
```

---

## Data Models

No new Pydantic models are introduced. The dispatcher consumes existing models:

- **`SignalOutput`** (`src/strategy/models.py`) — validates `generate_signals()` return values. Fields: `signal: int [-1..1]`, `confidence: float [0..1]`, `target_position_size: float >= 0`, `metadata: SignalMetadata`.
- **`SignalMetadata`** — `stop_loss_price: float > 0`, `take_profit_price: float > 0`, extra fields allowed.
- **`SystemConfig`** (`src/core/config.py`) — `config.strategy` for budget params, `config.execution` for dispatch mode, `config.capital.strategy_weights` for weight validation.
- **`OrderResult`** (`src/execution/execution.py`) — returned by `submit_signal()`, checked for `status` field.

### Signal Freshness Windows (constant map in dispatcher)

```python
_FRESHNESS_WINDOWS: dict[str, timedelta | None] = {
    "1 min": timedelta(seconds=15),
    "5 mins": timedelta(seconds=30),
    "15 mins": timedelta(seconds=90),
    "1 hour": timedelta(minutes=5),
    "4 hours": timedelta(minutes=10),
    "1 day": None,  # Always fresh at scheduled wake
}
```

This duplicates the values already in `src/execution/risk.py` (`_FRESHNESS_WINDOWS`). The dispatcher performs its own freshness check BEFORE submitting to the execution manager. The risk gate (Gate 4) performs the definitive freshness check — the dispatcher's check is a fast-path optimization that avoids unnecessary `submit_signal()` calls. Both maps use the same values.

### Duration Strings for Mode B Initial Fill

```python
_WARMUP_DURATION_MAP: dict[str, str] = {
    "1 min": "1 W",
    "5 mins": "1 W",
    "15 mins": "2 W",
    "1 hour": "1 M",
    "4 hours": "1 M",
    "1 day": "1 Y",
}
```

Matches `DURATION_STR_MAP` in `src/core/const.py`.

---

## Database / Ledger Schemas

### Migration: `strategy_state` Table

```sql
ALTER TABLE strategy_state ADD COLUMN dispatch_mode TEXT;
```

- **Nullable**: existing rows without the column are handled gracefully (default `NULL`).
- **Applied by**: `StatePersistence._migrate_dispatch_mode()` — new idempotent migration method called from `__aenter__()` after existing migrations, before `_upsert_session_state()`.
- **Written by**: Dispatcher on activation — `UPDATE strategy_state SET dispatch_mode = ? WHERE strategy_name = ?`.

The dispatcher reads `dispatch_mode` for dashboard visibility (Feature 6.2) but does not use it for its own dispatch decisions — the effective mode is resolved from config at activation time and stored in `_ActiveStrategy.dispatch_mode`.

### Audit DB: Order Cancellation Query (for isolation protocol)

```sql
-- Used by _cancel_strategy_orders()
SELECT order_id FROM order_audit
WHERE strategy_name = ? AND status IN ('SUBMITTED', 'PARTIAL_FILL')
```

No schema changes to `order_audit`. The dispatcher reads it (read-only).

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Consolidation Rationale — Redundancy Elimination

After analyzing all 60+ acceptance criteria, the following consolidations were applied:

- AC 1.2 (exception isolation) + AC 4.3 (unhandled exception → isolate) + AC 4.5 (no process halt) → merged into Property 1 (fault isolation)
- AC 2.1 (warmup gating) + AC 2.8 (non-active state gating) → merged into Property 2 (dispatch gating)
- AC 3.4 (reset counter) + AC 3.5 (increment counter) + AC 3.6 (warn/skip) + AC 3.7 (disable) → merged into Property 3 (budget escalation state machine)
- AC 2.5 (validation failure no isolation) + AC 2.6 (non-flat submit) → merged into Property 4 (signal validation routing)
- AC 10.1-10.3 (freshness) + AC 11.1, 11.4 (no-fly) → merged into Property 5 (signal filtering)
- AC 14.1-14.4 (kill switch) → merged into Property 6 (kill switch halts all)
- AC 5.2 (weight check) + AC 5.4 (VG-02) + DT5 (duplicate name) → merged into Property 7 (activation gating)
- AC 4.1 (isolation sequence) + AC 4.2 (data exception threshold) → merged into Property 8 (isolation protocol completeness)
- AC 7.2 (bar boundary alignment) + AC 8.8 (weekend detection) → kept separate
- AC 7.6 (OHLCV fold) → standalone property (deterministic arithmetic)
- AC 6.2 (per-strategy queue) + AC 9.5 (mixed mode) → merged into Property 12 (task independence)

### Property 1: Fault Isolation Preserves Other Strategies

*For any* set of N concurrently active strategies, if one strategy's `generate_signals()` raises an unhandled `Exception`, the remaining N-1 strategies SHALL continue to receive bars and generate signals without interruption, and the faulting strategy SHALL transition to `"isolated"` state.

**Validates: Requirements 1.2, 4.3, 4.5**

### Property 2: Dispatch Gating — State and Warmup

*For any* strategy in any state other than `"active"`, and *for any* strategy with `bars_delivered < min_warmup_bars`, the dispatcher SHALL NOT invoke `generate_signals()` regardless of how many bar events arrive.

**Validates: Requirements 2.1, 2.8**

### Property 3: Budget Escalation State Machine

*For any* sequence of `generate_signals()` invocations for a single strategy, if `k` consecutive invocations exceed the timeframe budget and the preceding invocation was within budget, then: (a) after each over-budget invocation where counter >= `warn_threshold`, the produced signal SHALL be discarded; (b) when counter reaches `disable_threshold`, the strategy SHALL be disabled; (c) any within-budget invocation SHALL reset the consecutive counter to zero, making the next over-budget invocation start from count=1 again.

**Validates: Requirements 3.4, 3.5, 3.6, 3.7**

### Property 4: Signal Validation Routes Correctly Without Isolation

*For any* return value from `generate_signals()`, if the value fails `SignalOutput` Pydantic validation, the signal SHALL be discarded and logged at ERROR, but the strategy's isolation counter SHALL NOT be incremented and the strategy SHALL remain in `"active"` state. If the value passes validation and `signal == 0`, no submission shall occur. If `signal != 0`, the signal SHALL be submitted to `ExecutionManager.submit_signal()`.

**Validates: Requirements 2.3, 2.5, 2.6**

### Property 5: Signal Freshness and No-Fly Zone Filtering

*For any* non-flat signal with `bar_close_time` and `signal_time`, if `signal_time - bar_close_time` exceeds the timeframe's freshness window, the signal SHALL be permanently discarded. *For any* intraday strategy (1-min through 4-hour), if the current time falls within the session-close no-fly zone (15:55-16:00 US/Eastern), entry signals SHALL be blocked. Daily strategies SHALL be exempt from both checks (freshness: always fresh at scheduled wake; no-fly: exempt per execution_live.md §4).

**Validates: Requirements 10.1, 10.2, 10.3, 11.1, 11.4**

### Property 6: Kill Switch Halts All Signal Processing

*For any* set of active strategies, when `kill_switch_event.is_set()` becomes True, the dispatcher SHALL: (a) not invoke `generate_signals()` on any strategy, (b) not submit any signal to `ExecutionManager` — even if a `generate_signals()` call was in-flight when the kill switch fired and has since returned a valid signal, (c) cancel all Mode B polling loops and stop Mode A bar consumption.

**Validates: Requirements 14.1, 14.2, 14.3, 14.4**

### Property 7: Activation Gating — Weight, Security, and Uniqueness

*For any* strategy name in `config.execution.strategies`: (a) if the name is not present in `config.capital.strategy_weights`, activation SHALL be rejected with ERROR log; (b) if `validate_strategy_module()` returns any ERROR-severity violation, activation SHALL be rejected; (c) if a previously activated strategy already claims the same `BaseStrategy.name`, the second strategy SHALL be rejected with ERROR log. No rejected strategy SHALL have a DB entry with state `"active"`.

**Validates: Requirements 5.2a, 5.3f, 5.4**

### Property 8: Isolation Protocol Completeness

*For any* isolation trigger (budget violation, data exception threshold, unhandled exception), the dispatcher SHALL execute all steps of the isolation protocol in order (state transition → order cancellation → unsubscribe → deregister → log → notify). If any step from (b) through (f) raises an exception, the remaining steps SHALL still execute (best-effort). The strategy's positions in the virtual ledger SHALL NOT be removed or zeroed.

**Validates: Requirements 4.1, 4.7**

### Property 9: Data Exception Threshold

*For any* strategy, the consecutive data exception counter SHALL increment on each failed bar delivery and reset to zero on any successful delivery. When the counter reaches exactly 5, isolation SHALL be triggered with reason `"consecutive_data_exceptions"`.

**Validates: Requirements 4.2**

### Property 10: OHLCV Fold Determinism

*For any* list of N constituent bar dicts (N ≥ 1), the `fold_bars()` static method SHALL produce a bar dict where: `open == constituents[0]["open"]`, `high == max(all highs)`, `low == min(all lows)`, `close == constituents[-1]["close"]`, `volume == sum(all volumes)`, `timestamp == constituents[0]["timestamp"]`.

**Validates: Requirements 7.6**

### Property 11: Mode B Bar Boundary Alignment

*For any* intraday timeframe and *any* current UTC timestamp during RTH, `_compute_next_bar_boundary()` SHALL return a timestamp that is aligned to the timeframe's bar period (e.g., for 5-min: minute is a multiple of 5, seconds and microseconds are zero) and is strictly in the future relative to the input timestamp.

**Validates: Requirements 7.2**

### Property 12: Per-Strategy Task and Queue Independence

*For any* N strategies activated (in any mix of Mode A and Mode B), each SHALL have its own independent `asyncio.Task` and (for Mode A) its own `asyncio.Queue`. No strategy task SHALL share a queue with another strategy. Cancellation of one task SHALL not affect another task.

**Validates: Requirements 1.1, 6.2, 9.5**

### Property 13: Dispatch Mode Resolution Priority

*For any* strategy name and timeframe, the effective dispatch mode SHALL be: (a) the per-strategy override from `config.execution.strategy_dispatch_modes[name]` if present; (b) else `"historical_wake"` if `timeframe == "1 day"`; (c) else the global `config.execution.dispatch_mode`. No other resolution path exists.

**Validates: Requirements 8.1, 9.3**

### Property 14: Daily Strategy Single-Wake Per Trading Day

*For any* daily strategy, the dispatcher SHALL invoke the scheduled wake at most once per trading day. If the current day is Saturday or Sunday, the wake SHALL be skipped entirely.

**Validates: Requirements 8.6, 8.8**

### Property 15: Daily Strategy Lookahead Prevention

*For any* daily strategy at wake time, the DataFrame passed to `generate_signals()` SHALL have yesterday's completed daily bar as the most recent row. Today's incomplete bar SHALL NOT be present in the DataFrame.

**Validates: Requirements 8.4**

### Property 16: Mode B Initial Warmup Fill

*For any* Mode B strategy with `min_warmup_bars = W`, the initial historical data fetch SHALL request at least `W + 50` bars so that the rolling window reaches the required depth before the first `generate_signals()` invocation.

**Validates: Requirements 7.10**

### Property 17: Mode B Pacing Feasibility Check

*For any* set of Mode B strategies at the same intraday timeframe, if the total pacing cost (`count × 11 seconds`) exceeds the bar period in seconds, activation of the strategy that exceeds the limit SHALL be rejected with ERROR log.

**Validates: Requirements 7.11**

### Property 18: Hard Timeout Kill is Terminal

*For any* strategy, if `asyncio.wait_for()` raises `TimeoutError` (hard kill at 2× budget), the strategy SHALL be immediately disabled via the isolation protocol with reason `"hard_timeout_kill"`. The escalation counter SHALL NOT be evaluated — the hard kill bypasses the state machine entirely.

**Validates: Requirements 3.8**

### Property 19: Boot Phase Gating

*For any* session phase other than `"operational"`, the dispatcher SHALL NOT activate any strategies or dispatch any signals, regardless of how many strategies are configured or how many bar events are queued.

**Validates: Requirements 1.5**

### Property 20: Config Validation — Invalid Dispatch Mode Rejection

*For any* value of `config.execution.dispatch_mode` or entry in `config.execution.strategy_dispatch_modes` that is not `"tick"` or `"historical_wake"`, the `ExecutionConfig` Pydantic validator SHALL raise `ValidationError` at config load time (fail-fast before any socket).

**Validates: Requirements 15.5, 15.6**

---

## Error Handling

### Error Classification Matrix

| Error Source | Error Type | Classification | Recovery Action | Log Level | Alert |
|---|---|---|---|---|---|
| `validate_strategy_module()` returns ERROR violation | Strategy load failure | Non-recoverable per strategy | Skip activation, log details | `[STRATEGY.EXEC] ERROR` | No |
| `load_strategy_class()` raises `FileNotFoundError` | Strategy file missing | Non-recoverable per strategy | Skip activation | `[STRATEGY.EXEC] ERROR` | No |
| `load_strategy_class()` raises `ImportError` | Strategy syntax/import error | Non-recoverable per strategy | Skip activation | `[STRATEGY.EXEC] ERROR` | No |
| Strategy `name` not in `capital.strategy_weights` | Config mismatch | Non-recoverable per strategy | Skip activation, no DB entry | `[STRATEGY.EXEC] ERROR` | No |
| Duplicate `BaseStrategy.name` detected | Config collision | Non-recoverable per strategy | Skip second strategy | `[STRATEGY.EXEC] ERROR` | No |
| DB state is `"disabled"` | Previous disable | Expected | Skip activation, log | `[STRATEGY.EXEC] WARNING` | No |
| `generate_signals()` raises `Exception` | Unhandled strategy error | Recoverable (isolation) | Isolate strategy | `[STRATEGY.EXEC] CRITICAL` | HIGH |
| `asyncio.wait_for()` raises `TimeoutError` | Hard timeout kill | Terminal | Disable strategy immediately | `[STRATEGY.EXEC] CRITICAL` | HIGH |
| `ComputationBudgetEnforcer.check()` returns `"disable"` | Budget violations | Terminal | Disable via isolation | `[STRATEGY.EXEC] CRITICAL` | HIGH |
| `ComputationBudgetEnforcer.check()` returns `"warn_skip"` | Budget violation | Warning | Discard signal, continue | `[STRATEGY.EXEC] WARNING` | No |
| `SignalOutput` validation fails | Bad signal | Signal-level defect | Discard signal, no isolation | `[STRATEGY.EXEC] ERROR` | No |
| Signal freshness expired | Stale signal | Expected filtering | Discard permanently | `[STRATEGY.EXEC] WARNING` | No |
| No-fly zone active | Time-based block | Expected filtering | Block entry signal | `[STRATEGY.EXEC] INFO` | No |
| `FeedManager.get_bar_window()` returns empty DataFrame when warmup should be met | Data exception | Counted | Increment counter, skip | `[SYSTEM.DATA] WARNING` | No |
| 5 consecutive data exceptions | Data failure | Threshold reached | Isolate strategy | `[STRATEGY.EXEC] CRITICAL` | HIGH |
| Feed stale (`FeedManager.is_stale`) | Data quality | Transient | Block signal generation | `[SYSTEM.DATA] WARNING` | No |
| Mode B `reqHistoricalData` timeout / pacing error | Fetch failure | Transient | Skip cycle, increment counter | `[SYSTEM.DATA] WARNING` | No |
| Mode B snapshot request failure | Price source failure | Transient | Fall back to bar close price | `[SYSTEM.DATA] WARNING` | No |
| `StatePersistence.transition_state()` raises `StateTransitionError` | Invalid transition | Non-recoverable | Log ERROR, continue best-effort | `[STRATEGY.EXEC] ERROR` | No |
| Isolation step (b)-(f) raises exception | Isolation partial failure | Best-effort | Log step failure, continue remaining | `[STRATEGY.EXEC] ERROR` | No |
| `kill_switch_event.is_set()` during dispatch | Emergency halt | Terminal | Halt all signals, cancel loops | `[STRATEGY.EXEC] CRITICAL` | N/A (kill switch handles) |

### Scoped `except Exception` in Live Path

The dispatcher uses a scoped `except Exception` in exactly ONE location: wrapping `generate_signals()` for strategy isolation. This is the documented acceptable exception to the "no bare `except Exception` in live path" rule (execution_live.md §2 mandates "unhandled exception in `generate_signals()` → isolation"; friction log 2026-09-09 confirmed this).

```python
async def _invoke_generate_signals(
    strategy: BaseStrategy, df: pd.DataFrame,
) -> SignalDict | SignalOutput:
    """Thin coroutine wrapper for the synchronous generate_signals().

    BaseStrategy.generate_signals() is synchronous (no await).
    Wrapping in a coroutine allows asyncio.wait_for() to apply
    its timeout via task cancellation. Runs in the event loop
    thread — no asyncio.to_thread() (tech_constraints.md §2).
    """
    return strategy.generate_signals(df)

# In _dispatch_bar():
try:
    result = await asyncio.wait_for(
        _invoke_generate_signals(active.instance, df),
        timeout=enforcer.hard_kill_timeout_seconds,
    )
except asyncio.TimeoutError:
    # Hard kill — immediate disable
    await self._isolate_strategy(active, "hard_timeout_kill")
    return
except Exception:
    # Scoped exception: catch ANY Exception for strategy isolation
    # (execution_live.md §2, friction log 2026-09-09)
    logger.critical(
        "Unhandled exception in generate_signals() for strategy=%s",
        active.name,
        exc_info=True,
        extra=_STRATEGY_DOMAIN,
    )
    await self._isolate_strategy(active, "unhandled_signal_exception")
    return
```

**Note on `generate_signals()` invocation**: `BaseStrategy.generate_signals()` is defined as a synchronous method (not `async`). It is wrapped in a thin `_invoke_generate_signals()` coroutine so that `asyncio.wait_for()` can apply its timeout via task cancellation. This runs in the event loop thread — `asyncio.to_thread()` is NOT used (prohibited by `tech_constraints.md` §2 except for initial `EClient.connect()`). Since `generate_signals()` is pure computation with no awaits, the hard kill timeout fires via task cancellation at the 2× budget boundary.

---

## Testing Strategy

### PBT Applicability Assessment

This feature contains pure algorithmic logic (budget escalation state machine, bar boundary alignment, OHLCV fold, dispatch mode resolution, signal filtering) with clear input/output behavior and wide input spaces. Property-based testing is appropriate for the core logic. Integration tests cover the multi-component orchestration.

### Property-Based Testing Library

**Hypothesis** (already installed — `.hypothesis/` directory present in workspace root).

Each property test runs minimum 100 iterations. Tag format: `# Feature: strategy-dispatcher-computation-budget, Property N: <text>`

### Test Tier Classification

| Tier | Scope | Runs In | Marker | Count |
|---|---|---|---|---|
| **Unit** | Budget enforcer state machine, bar boundary computation, OHLCV fold, mode resolution, signal freshness/no-fly checks, config validation | Default `pytest` | None | ~40 tests |
| **Unit (PBT)** | Properties 1-20 via Hypothesis | Default `pytest` | None | ~20 property tests |
| **Integration (mocked)** | Full activation → dispatch → signal → submit flow, isolation protocol end-to-end, mixed Mode A + Mode B, kill switch during dispatch | Default `pytest` | None | ~15 tests |
| **Integration (live)** | Real TWS bar delivery → dispatcher, real `reqHistoricalData` for Mode B | `--run-tws` or `TWS_HOST` | `@pytest.mark.requires_tws` | ~5 tests (deferred) |

### Test Boundary Design

**External boundary**: The `gateway` parameter (duck-typed). Tests inject a mock gateway with methods:
- `request_historical_data()` — mock that pushes synthetic `historical_data` + `historical_data_end` events to the dispatcher's consumer queue
- `request_market_data(snapshot=True)` — mock that pushes a `tick_price` event
- `cancel_order()` — mock that records cancellation calls
- `register_consumer()` / `deregister_consumer()` — mock that records consumer registration

**FeedManager mock**: Provides `subscribe()`, `unsubscribe()`, `get_bar_window()`, `get_last_price()` with configurable return values.

**StatePersistence mock**: In-memory implementation with `register_strategy()`, `transition_state()`, `get_state()`, `get_all_states()`, `get_session_state()`, `update_phase()`.

**ExecutionManager mock**: Records `submit_signal()` calls, provides `register_strategy()`, `deregister_strategy()`.

### What's Mocked vs Live

| Testable with mocks (unit + integration) | Needs live connection (deferred) |
|---|---|
| Budget enforcer state machine | Real bar delivery through full tick → accumulator → aggregator pipeline |
| Isolation protocol sequence | Real `reqHistoricalData` latency and pacing behavior |
| Signal freshness + no-fly filtering | Real snapshot quote via `reqMktData` |
| Mode resolution logic | Real TWS restart survival during Mode B polling |
| OHLCV fold arithmetic | |
| Bar boundary alignment | |
| Kill switch signal halt | |
| Activation gating (weight, VG-02, duplicates) | |
| Mixed Mode A + B in same TaskGroup | |
| Daily wake scheduling + weekend skip | |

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
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code. `zoneinfo` for timezone handling.
- [x] All paths use `pathlib.Path` (strategy file resolution via `Path("src/strategy/implementations") / f"{name}.py"`)
- [x] SQLite for all persistence (strategy_state, audit.sqlite read-only)
- [x] YAML for configuration (ExecutionConfig additions in config.yaml)
- [x] asyncio for concurrency (TaskGroup, Queue, Event, wait_for)
- [x] Single-process architecture (dispatcher is an in-process class)
- [x] Direct Python imports for module communication (no RPC)
- [x] File-based logging (structured JSON via existing logging infrastructure)
- [x] Telegram for notifications (via injected notifier, not imported directly)
- [x] Headless-capable (no GUI, no interactive prompts)

### Complexity Budget
- [x] No abstract factory patterns — `StrategyDispatcher` is the single concrete orchestrator
- [x] No plugin discovery — strategy names resolved by file convention
- [x] No generic middleware chains — explicit `_dispatch_bar()` function
- [x] No event bus abstractions — direct `asyncio.Queue` fan-out from FeedManager
- [x] No ORM layers — raw SQLite for audit DB query and state migration
- [x] No multi-broker abstractions — ibapi is the sole broker

### Specific Anti-Overengineering Decisions

1. **`_HistoricalBarFetcher` is NOT a reusable library** — it's a private helper class inside `dispatcher.py`. It does not share code with `GapFillCoordinator` (different complexity level, different error handling, different lifecycle). Duplicating 12 lines of OHLCV fold logic is preferable to a cross-package dependency.

2. **`fold_bars()` is a static method, NOT a shared utility** — the same fold logic exists in `TimeframeAggregator._fold()` but the dispatcher's version is batch-mode (list of dicts in → one dict out), not streaming. Replicating 12 lines avoids importing from `src/data/live/aggregator.py`.

3. **No `DispatcherProtocol` interface** — there is exactly one implementation. No ABC, no protocol, no interface.

4. **No generic "strategy loading framework"** — the `_activate_single_strategy()` method contains all loading logic inline. If a second loading path is needed later (e.g., hot-reload), it can be extracted then.

5. **Signal freshness check duplicates `RiskGate` Gate 4 values** — this is intentional. The dispatcher's check is a fast-path optimization. The risk gate performs the authoritative check. Both use the same constant map from `execution_live.md §4`.

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Closed Bars Only | PASS | Mode A: FeedManager only delivers completed bars via `_fan_out_bar()`. Mode B: `reqHistoricalData(keepUpToDate=False)` returns only completed bars. Daily: yesterday's bar only. |
| ☑ Configurable Base Bar Interval | PASS | Mode B polling aligns to `config.data.base_bar_interval` via `BAR_PERIOD_SECONDS`. No hardcoded "5 mins". |
| ☑ UTC Normalization | PASS | All internal timestamps are UTC. `bar_close_time` in dispatch is UTC. No-fly zone boundaries converted from US/Eastern to UTC via `zoneinfo`. |
| ☑ Contiguous Index | PASS | Mode A: FeedManager guarantees contiguity via placeholder bars. Mode B: historical bars are inherently contiguous (IBKR returns complete series). |
| ☑ Parquet Filename Metadata | N/A | Dispatcher does not write to Parquet. |
| ☑ Cross-Timeframe Verification | PASS | Mode A: `TimeframeAggregator._verify()` runs on every emission. Mode B: `fold_bars()` uses same deterministic arithmetic; verification is implicit (batch fold from raw constituents). |
| ☑ Staleness Guard | PASS | Mode A: dispatcher checks feed staleness before dispatch (Req 6 AC-6). Mode B: not applicable (no persistent feed). |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Janus Inbound / Direct Outbound | PASS | Mode B events collected from gateway consumer queue (janus async side). All outbound calls (`request_historical_data`, `request_market_data`, `cancel_order`) go through gateway methods that are direct EClient calls. |
| ☑ 3-Policy Order Lifecycle | PASS | Dispatcher does not set TIF — delegates to `ExecutionManager.submit_signal()` which applies lifecycle policy. |
| ☑ GTC Bracket Children | PASS | Dispatcher does not construct brackets — delegates to `ExecutionManager`. |
| ☑ 10-Gate Risk Matrix | PASS | Every signal passes through `ExecutionManager.submit_signal()` which evaluates all 10 gates via `RiskGate`. |
| ☑ Signal Freshness Windows | PASS | Dispatcher performs fast-path freshness check (Req 10). Risk Gate 4 performs authoritative check. |
| ☑ No-Fly Zone (Close) | PASS | Dispatcher blocks intraday entries during 15:55-16:00 ET (Req 11). Daily exempt. |
| ☑ Daily Strategy Wake | PASS | 15:50 ET wake, order submission before 15:55 ET deadline (Req 8). |
| ☑ Write-Ahead Order Audit | PASS | Dispatcher does not write to audit DB directly — `ExecutionManager.submit_signal()` handles write-ahead. |
| ☑ PermId Tracking | PASS | Dispatcher does not track PermIds — `ExecutionManager` handles post-submission tracking. |
| ☑ Decimal Money Path | PASS | Dispatcher does not perform monetary calculations. PnL and drawdown are `ExecutionManager` / `RiskGate` responsibility. |

---

## Forward-Compatibility Check (§9a)

### Features That Depend on 5.1

| Feature | Dependency | How Current Design Accommodates |
|---|---|---|
| **5.2 Capital Allocation & Weight Binding** | Dispatcher validates weight existence during activation (Req 5 AC-2). Feature 5.2 will implement the full `CapitalAllocator` that computes available capital. | The dispatcher's weight check is a fail-fast gate, not the allocation logic. `_ActiveStrategy` does not store capital amounts — Feature 5.2 will add that when needed. No premature allocation abstractions. |
| **5.3 Live Drift Monitor** | Drift monitor needs to know which strategies are active and their baseline metrics. | Dispatcher writes `"active"` state to `strategy_state` table. Drift monitor can query `get_all_states()` for active strategies. No direct coupling — drift monitor reads DB state independently. |
| **5.4 Kill Switch & Circuit Breakers** | Kill switch needs to halt all signal processing. | Dispatcher monitors `kill_switch_event` (asyncio.Event) at every dispatch boundary. Kill switch module sets this event. Clean interface — no direct method call on dispatcher needed. |
| **5.5 Graceful Shutdown** | Shutdown needs to stop all strategy tasks cleanly. | Dispatcher's `run()` accepts `shutdown_event: asyncio.Event`. Setting this event triggers task cancellation and clean exit. Shutdown module sets this event. |
| **6.2 Dashboard** | Dashboard needs to display strategy states and dispatch modes. | `strategy_state` table has `current_state`, `dispatch_mode` (new column), `isolation_count`. Dashboard reads these via `StatePersistence`. No direct dispatcher API needed for read-only display. |
| **8.2 Universe Live Execution Path** | Universe strategies need scheduled-wake dispatch without persistent market data. | Mode B historical-wake + daily scheduled-wake patterns provide the foundation. `BaseUniverseStrategy` (Phase 8) can reuse `_dispatch_daily_loop()` pattern with a different `generate_portfolio()` call. The dispatcher does NOT hardcode `BaseStrategy` as the only strategy type — dispatch mode resolution and the TaskGroup hosting are type-agnostic. However, adding universe strategy support will require extending the activation and dispatch logic (new requirement at Phase 8 spec time, not now). |

### Tensions Identified

- **Feature 8.2 (Universe)**: The current `_dispatch_bar()` method calls `generate_signals()` and validates via `SignalOutput`. Universe strategies use `generate_portfolio()` and return `PortfolioTarget`. Adding universe support will require a parallel dispatch path. The current design does NOT prematurely abstract this — no `DispatchStrategy` interface or generic dispatch hook. When 8.2 is specified, it will add a `_dispatch_portfolio()` method alongside the existing `_dispatch_bar()`. This is the correct anti-overengineering trade-off: build for today's single interface, extend when the second interface arrives.

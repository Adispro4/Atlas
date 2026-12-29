# Design Document: Entry Priority & Ranking System (Feature 9.6)

## Overview

Feature 9.6 adds a configurable signal ranking engine that scores and sorts pending entry signals when multiple strategies compete for limited capital. The engine sits between the strategy dispatcher (signal producer) and the execution manager (order submitter), operating as an intermediary that collects, ranks, and forwards signals in priority order.

The implementation spans two packages:
- **`src/core/ranking.py`** — Pure scoring functions (dependency-free, importable by backtest).
- **`src/execution/ranking.py`** — Async batch coordinator (`SignalRanker`), stateless ranking logic (`RankingCycle`), and audit persistence.

When disabled (`ranking.enabled: false`, the default), all code paths are transparent pass-throughs that preserve the existing arrival-order submission behaviour.

---

## Architecture

### Module Layout

```
src/
├── core/
│   └── ranking.py           # NEW — momentum_score, strength_score, vol_adj_return_score, compute_composite_score
├── execution/
│   ├── ranking.py            # NEW — SignalRanker, RankingCycle, BatchEntry, UniverseDeltaEntry, _SignalBatch
│   └── dispatcher.py         # MODIFIED — inject SignalRanker, replace submit_signal() with enqueue()/notify_skip()
│   └── universe_scheduler.py # MODIFIED — route rebalance orders through SignalRanker.rank_universe_orders()
└── core/
    ├── config.py             # MODIFIED — add RankingConfig to SystemConfig
    └── __init__.py           # MODIFIED — no new re-exports needed (scoring functions accessed via src.core.ranking directly)
```

### Class Hierarchy

```
src/core/ranking.py (no classes — module-level pure functions)
  ├── momentum_score()
  ├── strength_score()
  ├── vol_adj_return_score()
  └── compute_composite_score()

src/execution/ranking.py
  ├── BatchEntry           (frozen dataclass — one signal in a batch)
  ├── UniverseDeltaEntry   (frozen dataclass — one delta order from a universe rebalance)
  ├── RankedSignal         (frozen dataclass — scored signal with outcome)
  ├── _SignalBatch         (mutable dataclass — internal batch state, not exported)
  ├── RankingCycle         (class — stateless per-cycle ranking logic)
  └── SignalRanker         (class — async batch coordinator + audit persistence)
```

### Dependency DAG

```
src/core/ranking.py
  └── imports: numpy, src/indicators/core.py (rsi, adx, atr)
  └── imported by: src/execution/ranking.py, src/backtest/ (Feature 9.7, PLANNED)

src/execution/ranking.py
  └── imports: src/core/ranking.py, src/core/precision.py, src/core/config.py, src/core/errors.py
  └── imported by: src/execution/dispatcher.py, src/execution/universe_scheduler.py
```

No circular dependencies. `src/core/ranking.py` is dependency-free from `src/execution/` (Req 11.1–11.2).

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/execution/dispatcher.py` `StrategyDispatcher._dispatch_bar()` (line ~920) | Validated `SignalOutput` + contract + price + DataFrame | `await signal_ranker.enqueue(entry)` replaces `await self._execution_manager.submit_signal(...)` | `BatchEntry` frozen dataclass | ✅ Read lines 680–750 (constructor), 740–940 (_dispatch_bar flow). submit_signal call at line 925 is the replacement point. |
| `src/execution/dispatcher.py` (flat/failure paths) | Skip notification | `await signal_ranker.notify_skip(timeframe, bar_close_time)` | Two positional args: `str`, `datetime` | ✅ Return points at Steps 1–3, 6–10, 12, 14–15 all need notify_skip calls when ranking is enabled. |
| `src/execution/capital.py` `CapitalAllocator.get_capital_summary(name)` (line ~254) | Strategy capital state | Direct method call | Returns `CapitalSummary(strategy_name: str, weight: Decimal, allocated: Decimal, exposure: Decimal, available: Decimal)`. Raises `KeyError` if name not in weights. | ✅ Read lines 254–280. All fields are `Decimal`. |
| `src/execution/capital.py` `CapitalAllocator.get_all_summaries()` (line ~282) | All strategies' capital state | Direct method call | Returns `dict[str, CapitalSummary]` | ✅ Read lines 282–284. |
| `src/execution/universe_scheduler.py` `_submit_rebalance_orders()` (line ~2224) | Universe delta orders + prices | `await signal_ranker.rank_universe_orders(...)` replaces direct submit_signal loop | `list[UniverseDeltaEntry]` | ✅ Read lines 2224–2310. Currently iterates `delta_orders`, constructs `SignalOutput` per order, calls `submit_signal()`. Portfolio target weight available from `portfolio_target.positions[symbol]`. |
| `src/indicators/core.py` `rsi(data, period)` (line 301) | RSI indicator values | Direct function call from `src/core/ranking.py` | Accepts `NDArray[np.float64]` + `int`, returns `NDArray[np.float64]`. First `period` outputs are `np.nan`. | ✅ Read lines 301–360. |
| `src/indicators/core.py` `adx(high, low, close, period)` (line 927) | ADX indicator values | Direct function call from `src/core/ranking.py` | Accepts 3× `NDArray[np.float64]` + `int`, returns `NDArray[np.float64]`. First `2*period - 1` outputs are `np.nan`. | ✅ Read lines 926–960. |
| `src/indicators/core.py` `atr(high, low, close, period)` (line 710) | ATR indicator values | Direct function call from `src/core/ranking.py` | Accepts 3× `NDArray[np.float64]` + `int`, returns `NDArray[np.float64]`. First `period - 1` outputs are `np.nan`. | ✅ Read lines 710–740. |
| `src/core/precision.py` `to_execution_decimal(value, *, quantize, epsilon)` (line ~24) | Float→Decimal conversion | Direct function call | Accepts `float | np.floating`, returns `Decimal`. | ✅ Read lines 24–50. |
| `src/core/config.py` `SystemConfig` (line 917) | Ranking configuration | Field access on frozen Pydantic model | `SystemConfig.ranking: RankingConfig` (new field) | ✅ Read lines 917–995. New `ranking` field follows same pattern as existing sections. |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/execution/execution.py` `ExecutionManager.submit_signal()` (line ~870) | Ranked signals for risk gate evaluation | `await self._execution_manager.submit_signal(strategy_name, signal, contract, last_price, bar_close_time, timeframe, bracket_policy, allow_outside_rth, rebalance_id, strategy_type, is_exit_order)` | Full parameter set. `strategy_type` is `"single_symbol"` or `"universe"`. `is_exit_order` defaults to `False`. | ✅ Read lines 868–920. Full parameter signature confirmed. |
| `audit.sqlite` | Ranking audit rows | Synchronous SQLite INSERT via WAL mode connection | One row per signal per `RankingCycle` in `signal_rankings` table | NEW table — DDL defined below |
| Feature 9.7 (Portfolio Simulator) | Scoring functions for backtest ranking | `from src.core.ranking import compute_composite_score` | Same function signature as live path | PLANNED — not yet implemented |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `audit.sqlite` | `signal_rankings` | INSERT (one row per signal per cycle) | Every completed `RankingCycle` when `ranking.enabled=true` and batch has ≥2 signals |
| None | — | — | No mutations to `live_state.sqlite`. Ranking is read-only w.r.t. positions and orders. |

---

## Components and Interfaces

### 1. Pure Scoring Functions — `src/core/ranking.py`

```python
"""Pure scoring functions for entry priority ranking.

All functions are stateless, perform no I/O, and import only from
src/indicators/core, numpy, and Python stdlib.

Import boundary (enforced by import-linter):
  ALLOWED:  numpy, src.indicators.core, Python stdlib
  FORBIDDEN: src.execution, src.gateway, src.backtest, src.data,
             src.dashboard, src.notifications
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np

from src.indicators.core import adx, atr, rsi

if TYPE_CHECKING:
    from numpy.typing import NDArray

__all__: list[str] = [
    "compute_composite_score",
    "momentum_score",
    "strength_score",
    "vol_adj_return_score",
]


def momentum_score(
    close: NDArray[np.float64],
    period: int,
) -> np.float64:
    """Rate-of-change momentum score at the last bar.

    Formula: (close[-1] - close[-1 - period]) / close[-1 - period]

    Returns np.float64(0.0) when:
    - Array has fewer than period + 1 elements.
    - close[-1 - period] == 0.0 (zero denominator).
    - Result is NaN.
    """
    ...


def strength_score(
    high: NDArray[np.float64],
    low: NDArray[np.float64],
    close: NDArray[np.float64],
    rsi_period: int,
    adx_period: int | None = None,
) -> np.float64:
    """Combined RSI + ADX trend strength score at the last bar.

    Formula: (rsi_value / 100.0 + adx_value / 100.0) / 2.0

    When adx_period is None, both RSI and ADX use rsi_period
    (matching Req 2.3's "same period for both" default).

    Returns np.float64(0.0) when:
    - Array has fewer than max(rsi_period + 1, 2 * adx_period) elements
      (minimum for ADX to produce a non-NaN output).
    - Either indicator value at index -1 is NaN.
    """
    ...


def vol_adj_return_score(
    high: NDArray[np.float64],
    low: NDArray[np.float64],
    close: NDArray[np.float64],
    atr_period: int,
    return_period: int | None = None,
) -> np.float64:
    """Volatility-adjusted return score at the last bar.

    Formula: (close[-1] - close[-1 - return_period]) / atr_value

    When return_period is None, it defaults to atr_period.

    Returns np.float64(0.0) when:
    - Array has fewer than max(atr_period, return_period) + 1 elements.
    - ATR at index -1 is 0.0 (zero denominator) or NaN.
    - Result is NaN.
    """
    ...


def compute_composite_score(
    close: NDArray[np.float64],
    high: NDArray[np.float64],
    low: NDArray[np.float64],
    weights: dict[str, float],
    lookback_periods: dict[str, int],
) -> float:
    """Compute weighted composite score from the three scoring components.

    Formula:
      score = (momentum_weight × momentum_score)
            + (strength_weight × strength_score)
            + (vol_adj_weight × vol_adj_return_score)

    Weight keys: "momentum", "strength", "vol_adj_return".
    Lookback keys: "momentum_period", "strength_rsi_period",
      "strength_adx_period", "vol_adj_atr_period", "vol_adj_return_period".
    Missing weight keys default to 0.0. Missing lookback keys default to 14.

    Returns 0.0 when all weights are 0.0 or all component scores are 0.0.
    """
    ...
```

**Design rationale for dual-period parameters**: Req 2.3 specifies that `strength_score` "uses the same `period` for both" RSI and ADX, and similarly `vol_adj_return_score` uses the same `period` for ATR and return calculation. The config schema (Req 3.7) however provides five separate lookback keys including distinct `strength_rsi_period`/`strength_adx_period` and `vol_adj_atr_period`/`vol_adj_return_period`. The functions accept an optional second period parameter that defaults to the first when omitted, satisfying both the single-period simplicity of Req 2 and the fine-grained configurability of Req 3. `compute_composite_score()` always passes both periods explicitly from the resolved lookback dict.

### 2. Batch Entry Models — `src/execution/ranking.py`

```python
@dataclass(frozen=True)
class BatchEntry:
    """One validated non-flat signal awaiting ranking."""

    strategy_name: str
    signal: SignalOutput               # Validated Pydantic model (signal ∈ {-1, 1})
    contract: Any                      # ibapi Contract object
    last_price: float                  # Closing price of the triggering bar
    bar_close_time: datetime           # UTC, from dispatcher
    timeframe: str                     # e.g. "5 mins", "1 hour"
    close: NDArray[np.float64]         # Pre-extracted OHLCV column for scoring
    high: NDArray[np.float64]          # Pre-extracted
    low: NDArray[np.float64]           # Pre-extracted
    arrival_order: int                 # Monotonic counter for tiebreaking
    rebalance_id: str                  # UUID hex for audit/theoretical monitor


@dataclass(frozen=True)
class UniverseDeltaEntry:
    """One delta order from a universe strategy rebalance cycle."""

    strategy_name: str
    symbol: str
    action: str                        # "BUY" or "SELL"
    quantity: float                    # Absolute delta quantity
    limit_price: float                 # Snapshot price
    target_weight: float               # Absolute weight from PortfolioTarget.positions[symbol]
    signal: SignalOutput               # Pre-constructed by universe scheduler
    contract: Any                      # ibapi Contract
    is_exit: bool                      # True when delta < 0 (reducing/closing position)
    bracket_policy: Any                # BracketPolicy enum value
    rebalance_id: str


@dataclass(frozen=True)
class RankedSignal:
    """Scored signal with ranking outcome — used for audit persistence."""

    ranking_cycle_id: str              # UUID4 hex
    bar_timestamp: str                 # ISO 8601 UTC
    timeframe: str
    strategy_name: str
    strategy_type: str                 # "single_symbol" or "universe"
    symbol: str
    signal_direction: int              # 1 or -1
    raw_score: float                   # Composite score
    rank_position: int                 # 1-based within tier
    outcome: str                       # "submitted" | "capital_exhausted" | etc.
    estimated_notional: float          # USD
    available_capital: float           # USD, remaining at evaluation point
    tier: int                          # 1 or 2
    created_at: str                    # ISO 8601 UTC
```

### 3. Internal Batch State — `src/execution/ranking.py`

```python
@dataclass
class _SignalBatch:
    """Mutable internal state for one (timeframe, bar_close_time) batch.

    Not exported. Created on first enqueue/skip for a given bar close,
    discarded after ranking completes.
    """

    timeframe: str
    bar_close_time: datetime
    expected_count: int                # Active strategies for this timeframe
    received_count: int = 0            # enqueue() + notify_skip() calls
    entries: list[BatchEntry] = field(default_factory=list)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    executed: bool = False             # Guard against double ranking execution
```

### 4. RankingCycle — Pure Ranking Logic

```python
class RankingCycle:
    """Stateless per-cycle ranking computation.

    Accepts a frozen snapshot of batch entries, config, and capital state.
    Produces a list of RankedSignal records and an ordered submission list.
    No I/O, no side effects, no async — pure synchronous logic.
    """

    def __init__(
        self,
        entries: list[BatchEntry],
        ranking_config: RankingConfig,
        capital_summaries: dict[str, CapitalSummary],
        strategy_parameters: dict[str, dict[str, Any]],
        kill_switch_active: bool,
        cycle_id: str,
    ) -> None: ...

    def execute(self) -> tuple[list[BatchEntry], list[RankedSignal]]:
        """Run Tier 1 (optionally Tier 2) ranking.

        Returns:
          - Ordered list of BatchEntry to submit (in submission order).
          - Complete list of RankedSignal for audit persistence (all signals,
            including rejected ones).
        """
        ...

    def _score_entry(self, entry: BatchEntry) -> float:
        """Compute composite score for one signal using resolved weights/lookbacks."""
        ...

    def _resolve_weights(self, strategy_name: str) -> dict[str, float]:
        """Resolve per-strategy weight overrides → global → 0.0 fallback."""
        ...

    def _resolve_lookbacks(self, strategy_name: str) -> dict[str, int]:
        """Resolve per-strategy lookback overrides → global → 14 fallback."""
        ...

    def _tier1_rank(
        self,
        scored: list[tuple[BatchEntry, float]],
    ) -> tuple[list[BatchEntry], list[RankedSignal]]:
        """Per-strategy capital-constrained ranking (Tier 1)."""
        ...

    def _tier2_rank(
        self,
        tier1_accepted: list[tuple[str, list[BatchEntry]]],
        tier1_audit: list[RankedSignal],
    ) -> tuple[list[BatchEntry], list[RankedSignal]]:
        """Cross-strategy priority ordering (Tier 2). Called only when enabled."""
        ...
```

**Tier 1 algorithm** (per-strategy):
1. Group `scored` entries by `strategy_name`.
2. For each group, query `capital_summaries[strategy_name].available` → `remaining: Decimal`.
3. If `available <= 0` → all signals get `outcome="capital_exhausted"`, skip group.
4. Sort group by score descending, using `(strategy_name, symbol)` alphabetical as tiebreaker (EC-3).
5. Iterate sorted group. For each entry:
   - `delta_qty = abs(entry.signal.target_position_size)` (float, from signal layer)
   - `notional = to_execution_decimal(delta_qty) * to_execution_decimal(entry.last_price)` → `Decimal`
   - If `notional <= remaining`: mark `outcome="submitted"`, deduct `remaining -= notional`.
   - Else: mark `outcome="capital_exhausted"`, do NOT deduct, continue (lower-notional signal may still fit).
6. Collect all submissions and audit records.

**Tier 2 algorithm** (cross-strategy, when `cross_strategy_enabled=true`):
1. Build strategy ordering: `strategy_priority` list first, then remaining strategies alphabetically.
2. Compute account-level remaining capital: `sum(summary.available for summary in all_summaries)` → `Decimal`.
3. Iterate strategy ordering. For each strategy:
   - Take that strategy's Tier-1-accepted signals (already sorted by score).
   - Per-strategy ceiling: `min(account_remaining, strategy_allocated)` (Req 5.6).
   - Iterate signals: if `notional <= ceiling_remaining` and `notional <= account_remaining` → submit.
   - Else: `outcome="cross_strategy_capital_exhausted"`, skip.
4. Replace Tier 1 audit records with Tier 2 records (Tier 2 is authoritative when enabled).

### 5. SignalRanker — Async Coordinator

```python
class SignalRanker:
    """Async batch coordinator for signal ranking and submission.

    Manages batch lifecycle, coordinates across strategy tasks via
    asyncio.Event, delegates ranking logic to RankingCycle, persists
    audit records to signal_rankings table.

    All methods run exclusively in the asyncio event loop thread.
    No threading.Lock needed (tech_constraints.md §2).
    """

    def __init__(
        self,
        config: SystemConfig,
        capital_allocator: CapitalAllocator,
        execution_manager: ExecutionManager,
        kill_switch_event: asyncio.Event,
        shutdown_event: asyncio.Event | None = None,
        audit_db_path: Path | None = None,
        notifier: Any | None = None,
    ) -> None: ...

    # ── Public API ───────────────────────────────────────────────

    def set_active_count(self, timeframe: str, count: int) -> None:
        """Set expected strategy count for a timeframe.

        Called by StrategyDispatcher during strategy activation (Layer 5).
        Updated when strategies are activated/deactivated/isolated.
        """
        ...

    async def enqueue(self, entry: BatchEntry) -> None:
        """Add a non-flat validated signal to the current batch.

        When ranking.enabled=false: pass-through to submit_signal().
        When ranking.enabled=true: adds to batch, blocks until ranking
        and submission complete for the entire batch.
        """
        ...

    async def notify_skip(self, timeframe: str, bar_close_time: datetime) -> None:
        """Notify that a strategy completed for this bar without a signal.

        Called for flat signals, failures, warmup, freshness/no-fly rejections.
        When ranking.enabled=false: no-op (immediate return).
        """
        ...

    async def rank_universe_orders(
        self,
        strategy_name: str,
        entries: list[UniverseDeltaEntry],
        bar_close_time: datetime,
    ) -> None:
        """Rank and submit universe strategy delta orders.

        When universe_ranking_enabled=false: submits in original order.
        When universe_ranking_enabled=true: splits exit/entry, ranks by
        abs(target_weight) descending within each group, submits exits
        first, then entries with capital check.
        """
        ...

    def initialize_db(self) -> None:
        """Create signal_rankings table if it does not exist. WAL mode."""
        ...

    # ── Private methods ──────────────────────────────────────────

    def _get_or_create_batch(
        self, timeframe: str, bar_close_time: datetime,
    ) -> _SignalBatch: ...

    async def _execute_ranking(self, batch: _SignalBatch) -> None:
        """Score, sort, submit, audit, then set done_event."""
        ...

    def _persist_audit(self, records: list[RankedSignal]) -> None:
        """Write audit rows in a single SQLite transaction. WAL mode."""
        ...

    def _get_audit_conn(self) -> sqlite3.Connection:
        """Open or reuse a WAL-mode connection to audit.sqlite."""
        ...
```

**Batch coordination flow** (Mode A — parallel strategy tasks):

```
Strategy Task A: generate_signals() → validate → enqueue(entry_a) → await done_event
Strategy Task B: generate_signals() → validate → enqueue(entry_b) → await done_event
Strategy Task C: generate_signals() → flat    → notify_skip()    → return immediately

notify_skip() increments received_count → 3 == expected_count(3)
  → batch complete → _execute_ranking() → submit ranked signals → set done_event

Task A wakes up → return from _dispatch_bar()
Task B wakes up → return from _dispatch_bar()
```

**Timeout handling**: If a strategy task is delayed (slow generate_signals not yet reached the enqueue/skip point), `enqueue()` waits for `done_event` with a timeout derived from the timeframe's maximum computation budget × 2. If timeout fires and batch hasn't been executed yet, ranking proceeds with available entries. Late arrivals after execution are submitted individually as pass-through (fallback to arrival-order).

### 6. Dispatcher Modifications — `src/execution/dispatcher.py`

**Constructor change** — add `signal_ranker` parameter:

```python
def __init__(
    self,
    context: Any,
    feed_manager: Any,
    execution_manager: Any,
    state_persistence: Any,
    gateway: Any,
    kill_switch_event: asyncio.Event,
    capital_allocator: Any | None = None,
    notifier: Any | None = None,
    theoretical_monitor: Any | None = None,
    signal_ranker: SignalRanker | None = None,     # NEW
) -> None:
    ...
    self._signal_ranker = signal_ranker
```

**`_dispatch_bar()` modifications**:

1. **Early-return paths (Steps 1–3, 6–10, 14–15)**: Each path that returns before reaching Step 16 gains a `notify_skip()` call when ranking is enabled:
   ```python
   if self._signal_ranker is not None:
       await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
   ```

2. **Flat signal path (Step 12)**: Same `notify_skip()` call before returning.

3. **Submission path (Step 16)**: Replace direct `submit_signal()` call with:
   ```python
   if self._signal_ranker is not None:
       entry = BatchEntry(
           strategy_name=active.name,
           signal=validated,
           contract=active.contract,
           last_price=last_price if last_price is not None else 0.0,
           bar_close_time=bar_close_time,
           timeframe=active.timeframe,
           close=df["close"].values,      # Pre-extracted NDArray
           high=df["high"].values,
           low=df["low"].values,
           arrival_order=self._next_arrival_order(),
           rebalance_id=rebalance_id,
       )
       await self._signal_ranker.enqueue(entry)
   else:
       await self._execution_manager.submit_signal(...)
   ```

4. **Strategy activation (Layer 5)**: After activating strategies for a timeframe, call:
   ```python
   if self._signal_ranker is not None:
       count = sum(1 for s in self._active_strategies.values()
                   if s.timeframe == timeframe)
       self._signal_ranker.set_active_count(timeframe, count)
   ```

### 7. Universe Scheduler Modifications — `src/execution/universe_scheduler.py`

In `_submit_rebalance_orders()`, replace the direct `submit_signal()` loop with:

```python
if self._signal_ranker is not None:
    universe_entries = [
        UniverseDeltaEntry(
            strategy_name=strategy.name,
            symbol=delta.symbol,
            action=delta.action,
            quantity=float(delta.quantity),
            limit_price=float(delta.limit_price),
            target_weight=abs(portfolio_target.positions.get(delta.symbol, 0.0)),
            signal=signal_output,
            contract=contract,
            is_exit=(delta.action == "SELL" and delta.quantity > 0)
                     or (delta.action == "BUY" and delta.quantity < 0),
            bracket_policy=bracket_policy,
            rebalance_id=rebalance_id,
        )
        for delta, signal_output, contract in prepared_orders
    ]
    await self._signal_ranker.rank_universe_orders(
        strategy_name=strategy.name,
        entries=universe_entries,
        bar_close_time=now_utc,
    )
else:
    # Original sequential submission loop (unchanged)
    ...
```

Constructor injection: add `signal_ranker: SignalRanker | None = None` parameter.

---

## Data Models

### Configuration Schema — `RankingConfig`

Added to `src/core/config.py`:

```python
class RankingConfig(BaseModel):
    """Entry priority ranking configuration (Feature 9.6)."""

    model_config = {"frozen": True}

    enabled: bool = False
    """Master toggle. When false, all ranking bypassed (arrival-order submission)."""

    cross_strategy_enabled: bool = False
    """Tier 2 toggle. When true, strategies ordered by strategy_priority list."""

    universe_ranking_enabled: bool = False
    """Universe delta-order ranking toggle."""

    weights: dict[str, float] = Field(
        default_factory=lambda: {
            "momentum": 0.4,
            "strength": 0.3,
            "vol_adj_return": 0.3,
        },
    )
    """Component blend weights. Keys: "momentum", "strength", "vol_adj_return"."""

    lookback_periods: dict[str, int] = Field(
        default_factory=lambda: {
            "momentum_period": 14,
            "strength_rsi_period": 14,
            "strength_adx_period": 14,
            "vol_adj_atr_period": 14,
            "vol_adj_return_period": 14,
        },
    )
    """Per-component lookback periods."""

    strategy_priority: list[str] = Field(default_factory=list)
    """Ordered strategy names for Tier 2 (descending priority). Empty = alphabetical."""

    # ── Class-level constants ────────────────────────────────────
    _VALID_WEIGHT_KEYS: ClassVar[frozenset[str]] = frozenset({
        "momentum", "strength", "vol_adj_return",
    })
    _VALID_LOOKBACK_KEYS: ClassVar[frozenset[str]] = frozenset({
        "momentum_period", "strength_rsi_period", "strength_adx_period",
        "vol_adj_atr_period", "vol_adj_return_period",
    })
    _STRATEGY_NAME_RE: ClassVar[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]*$")

    @model_validator(mode="after")
    def _validate_when_enabled(self) -> "RankingConfig":
        """Validate weights, lookbacks, and priority list when ranking is enabled."""
        if not self.enabled:
            return self

        # Validate weight keys
        for key in self.weights:
            if key not in RankingConfig._VALID_WEIGHT_KEYS:
                raise ConfigurationError(
                    f"ranking.weights contains unrecognized key '{key}'. "
                    f"Valid keys: {sorted(RankingConfig._VALID_WEIGHT_KEYS)}"
                )

        # Validate weight values: finite, non-negative
        for key, val in self.weights.items():
            if not isinstance(val, (int, float)):
                raise ConfigurationError(f"ranking.weights.{key} must be numeric, got {type(val).__name__}")
            if not math.isfinite(val):
                raise ConfigurationError(f"ranking.weights.{key} = {val} is not finite")
            if val < 0:
                raise ConfigurationError(f"ranking.weights.{key} = {val} is negative")

        # Validate lookback keys
        for key in self.lookback_periods:
            if key not in RankingConfig._VALID_LOOKBACK_KEYS:
                raise ConfigurationError(
                    f"ranking.lookback_periods contains unrecognized key '{key}'. "
                    f"Valid keys: {sorted(RankingConfig._VALID_LOOKBACK_KEYS)}"
                )

        # Validate lookback values: 1..500
        for key, val in self.lookback_periods.items():
            if not isinstance(val, int) or val < 1 or val > 500:
                raise ConfigurationError(
                    f"ranking.lookback_periods.{key} = {val} outside valid range [1, 500]"
                )

        # Validate strategy_priority names
        seen: set[str] = set()
        for name in self.strategy_priority:
            if not RankingConfig._STRATEGY_NAME_RE.fullmatch(name):
                raise ConfigurationError(
                    f"ranking.strategy_priority entry '{name}' invalid: "
                    "must match [a-z][a-z0-9_]*"
                )
            if name in seen:
                raise ConfigurationError(
                    f"ranking.strategy_priority contains duplicate '{name}'"
                )
            seen.add(name)

        return self
```

Added to `SystemConfig`:

```python
class SystemConfig(BaseModel):
    ...
    ranking: RankingConfig = Field(default_factory=RankingConfig)
```

### Database Schema — `signal_rankings` table in `audit.sqlite`

```sql
CREATE TABLE IF NOT EXISTS signal_rankings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ranking_cycle_id TEXT NOT NULL,
    bar_timestamp TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    strategy_name TEXT NOT NULL,
    strategy_type TEXT NOT NULL,
    symbol TEXT NOT NULL,
    signal_direction INTEGER NOT NULL,
    raw_score REAL NOT NULL,
    rank_position INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    estimated_notional REAL NOT NULL,
    available_capital REAL NOT NULL,
    tier INTEGER NOT NULL,
    created_at TEXT NOT NULL
)
```

Index for query performance:

```sql
CREATE INDEX IF NOT EXISTS idx_signal_rankings_cycle
    ON signal_rankings(ranking_cycle_id);

CREATE INDEX IF NOT EXISTS idx_signal_rankings_strategy
    ON signal_rankings(strategy_name, bar_timestamp);
```

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Closed Bars Only | N/A | Ranking receives signals that have already passed the dispatcher's bar-completeness gate. Ranking does not access bar data directly — scoring functions receive pre-extracted numpy arrays from the dispatcher's rolling window, which contains only closed bars. |
| ☑ 1-Minute Atomic Baseline | N/A | Ranking does not interact with bar aggregation. Operates on signals produced from already-aggregated timeframes. |
| ☑ UTC Normalization | PASS | `bar_close_time` in `BatchEntry` is UTC (sourced from dispatcher which normalizes to UTC). Audit `bar_timestamp` and `created_at` are ISO 8601 UTC. |
| ☑ Contiguous Index | N/A | Ranking does not process DataFrames or verify bar contiguity. |
| ☑ Parquet Filename Metadata | N/A | Ranking does not read/write Parquet. |
| ☑ Cross-Timeframe Verification | N/A | Ranking processes each timeframe's batch independently (EC-7). |
| ☑ Staleness Guard | N/A | Signal freshness is checked by the dispatcher (Step 14) before enqueue. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Janus Inbound / Direct Outbound | N/A | Ranking runs entirely in the asyncio event loop thread. No thread boundary crossing, no janus interaction. |
| ☑ 3-Policy Order Lifecycle | PASS | Ranking does not set TIF policies. Orders inherit their TIF from the downstream `submit_signal()` path. |
| ☑ GTC Bracket Children | PASS | Ranking does not modify bracket configuration. Bracket policy is passed through to `submit_signal()` unmodified. |
| ☑ 10-Gate Risk Matrix | PASS | Ranking does NOT modify the 10-gate pipeline. Ranked signals are submitted through the standard `submit_signal()` path, which invokes the full 10-gate evaluation. Gate 7 (capital reservation) remains the authoritative check (Req 4.6). |
| ☑ Signal Freshness Windows | PASS | Dispatcher checks freshness in `_dispatch_bar()` Step 14 before calling `enqueue()`. Gate 4 re-checks at submission. Ranking does not need its own freshness check. |
| ☑ No-Fly Zone (Close) | PASS | Dispatcher checks no-fly zone in Step 15 before `enqueue()`. Gate 3 re-checks at submission. |
| ☑ Daily Strategy Wake | PASS | Daily strategies wake at 15:50 ET per data_pipeline.md §15. Ranking processes their signals identically. |
| ☑ Write-Ahead Order Audit | N/A | Ranking audit (`signal_rankings`) is separate from order_audit. The write-ahead guarantee for `order_audit` is handled by `ExecutionManager` downstream. |
| ☑ PermId Tracking | N/A | Ranking operates before order submission. PermIds are assigned by ibapi after `placeOrder()`. |
| ☑ Decimal Money Path | PASS | All capital comparisons use `Decimal`. `CapitalAllocator.get_capital_summary()` returns `Decimal` fields. Notional estimation converts `delta_quantity` and `last_price` via `to_execution_decimal()`. Running remaining-capital arithmetic is pure `Decimal` (NFR-2). |

---

## Forward-Compatibility Check (§9a)

| Later Feature | Dependency | How This Design Accommodates It |
|---|---|---|
| **9.7 Portfolio Simulator** | Depends on 9.6 | `compute_composite_score()` and individual scoring functions in `src/core/ranking.py` are dependency-free from `src/execution/`. The simulator can `from src.core.ranking import compute_composite_score` without pulling execution-layer dependencies. `RankingCycle`'s Tier 1 algorithm (score → sort → capital-constrained selection) is encapsulated as a class that accepts data via constructor — the simulator can instantiate it with mock capital summaries. No changes to the live-path `SignalRanker` needed for 9.7. |

No other features in the Build Order table depend on 9.6.

---

## Error Handling

### Error Classification Matrix

| Error Condition | Classification | Action | Alert |
|---|---|---|---|
| `CapitalAllocator.get_capital_summary()` raises `KeyError` for a strategy | Fatal (config defect) | Skip all signals for that strategy. Log CRITICAL `[ORDER.MGMT]`. | HIGH — Telegram + dashboard (Req 4.11). |
| `last_price` unavailable (0.0 or None) for a signal's symbol | Operational | Skip that signal. Log WARNING `[ORDER.MGMT]` as `price_unavailable`. Continue to next signal. | No (Req 4.9). |
| `available <= 0` from `CapitalAllocator` | Operational (expected) | Skip all signals for that strategy with `capital_exhausted`. Log WARNING `[ORDER.MGMT]`. | No (Req 4.10). |
| Kill switch active at cycle start | Safety | Abort entire cycle. Log CRITICAL `[ORDER.MGMT]`. Submit no signals. | No (kill switch already triggered its own alerts). |
| Kill switch set mid-cycle (between scoring and submission) | Safety | Abort remaining submissions. Signals already submitted are handled by execution manager's kill switch guard. Log CRITICAL. | No (EC-5). |
| Shutdown event set during cycle | Safety | Same as kill switch — abort, no further submissions (EC-10). | No. |
| Scoring function receives array shorter than min lookback | Expected | Function returns `np.float64(0.0)`. Signal participates in ranking at neutral score. No exception raised. | No (Req 2.7, EC-8). |
| Scoring function produces NaN | Expected | Function returns `np.float64(0.0)`. No exception raised. | No (Req 2.8). |
| Zero denominator in scoring function | Expected | Function returns `np.float64(0.0)`. No exception raised. | No (Req 2.9). |
| Audit SQLite write failure | Transient | Log WARNING `[ORDER.MGMT]`. Proceed with signal submission — audit failure does not block order flow. | No (Req 8.4). |
| Invalid per-strategy `ranking_weights` override | Config defect (non-fatal) | Log WARNING `[ORDER.MGMT]` with strategy_name and invalid key/value. Fall back to global config value for that component. | No (Req 3.9). |
| Batch timeout (not all strategies reported) | Operational | Proceed with available entries. Late arrivals submitted individually as pass-through. Log WARNING `[ORDER.MGMT]`. | No. |
| `submit_signal()` raises exception for a ranked signal | Transient | Log ERROR `[ORDER.MGMT]`. Continue submitting remaining signals — one signal's failure does not abort the cycle. | No (handled by ExecutionManager internally). |

### Exception Types

- `ConfigurationError` (from `src/core/errors`) — raised during config validation for invalid ranking config values. Terminates startup.
- No new exception types introduced. All runtime errors are handled via classification above (log + continue or abort).

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Scoring function NaN-safety

*For any* `numpy.float64` input array (including arrays containing NaN values, arrays shorter than the lookback period, and arrays with zero values at critical denominators), every scoring function (`momentum_score`, `strength_score`, `vol_adj_return_score`, `compute_composite_score`) SHALL return a finite `float64` value (never NaN, never Inf).

**Validates: Requirements 2.7, 2.8, 2.9**

### Property 2: Composite score determinism

*For any* valid OHLCV arrays, weight dict, and lookback-period dict, calling `compute_composite_score` twice with identical inputs SHALL produce the exact same `float` result.

**Validates: Requirements 2.6, 11.3**

### Property 3: Ranking order monotonicity

*For any* Signal_Batch with two or more signals having distinct Composite_Scores, the submission list produced by Tier 1 ranking SHALL be ordered such that each signal's Composite_Score is ≥ the next signal's Composite_Score (strictly non-increasing).

**Validates: Requirements 1.2, 4.3**

### Property 4: Tiebreaker determinism

*For any* Signal_Batch where two or more signals share the same Composite_Score, the submission order among tied signals SHALL be deterministic: sorted by `(strategy_name, symbol)` ascending within a strategy group.

**Validates: Requirements 4.3**

### Property 5: Capital estimation uses Decimal exclusively

*For any* Ranking_Cycle execution, all intermediate values in the capital estimation chain — `remaining_capital`, `notional`, and all comparisons between them — SHALL be `decimal.Decimal` instances. No `float` value SHALL appear in any comparison or arithmetic operation within the capital estimation path.

**Validates: Requirements 4.4**

### Property 6: Capital exhaustion is conservative

*For any* Ranking_Cycle, the total estimated notional of signals marked `outcome="submitted"` SHALL NOT exceed the strategy's `available` capital from `CapitalAllocator.get_capital_summary()`.

**Validates: Requirements 4.4, 4.5**

### Property 7: Disabled ranking preserves arrival order

*For any* Signal_Batch processed when `ranking.enabled=false`, the submission order SHALL be identical to the order signals arrived (i.e. the `arrival_order` field), with no reordering, no scoring, and no audit rows written.

**Validates: Requirements 1.1, 1.5**

### Property 8: Single-signal bypass

*For any* Signal_Batch containing exactly one non-flat signal, that signal SHALL be forwarded to `submit_signal()` without computing a Composite_Score and without writing any `signal_rankings` audit rows.

**Validates: Requirements 1.4**

### Property 9: Universe exit-before-entry ordering

*For any* universe rebalance order set with `universe_ranking_enabled=true`, all exit orders (delta < 0) SHALL appear before all entry orders (delta > 0) in the submission sequence.

**Validates: Requirements 6.3**

### Property 10: Universe absolute-weight ranking

*For any* universe rebalance order set with `universe_ranking_enabled=true`, within each group (exits and entries separately), orders SHALL be sorted by absolute target weight descending.

**Validates: Requirements 6.1**

### Property 11: Config validation rejects invalid weights

*For any* `RankingConfig` where `enabled=true` and any weight value is negative, NaN, or Inf, config validation SHALL raise `ConfigurationError`.

**Validates: Requirements 10.2**

### Property 12: Audit completeness

*For any* Ranking_Cycle with `ranking.enabled=true` and ≥2 signals in the batch, the number of `signal_rankings` audit rows written SHALL equal the number of signals in the batch — every signal gets exactly one row regardless of outcome.

**Validates: Requirements 8.1, 8.2**

### Property 13: Tier 2 respects strategy priority order

*For any* Ranking_Cycle with `cross_strategy_enabled=true` and multiple strategy groups, the submission order across strategy groups SHALL follow the `strategy_priority` list ordering — strategies listed earlier get first claim on account-level capital, regardless of individual signal scores.

**Validates: Requirements 5.1, 5.3**

### Property 14: Unlisted strategies come last in Tier 2

*For any* Ranking_Cycle with `cross_strategy_enabled=true`, strategies NOT present in `strategy_priority` SHALL appear after all listed strategies in the submission order, in alphabetical order.

**Validates: Requirements 5.4**

### Property 15: Kill switch aborts all submissions

*For any* Ranking_Cycle where the kill switch event is set (either before or during the cycle), zero signals SHALL be submitted to the execution manager after the flag is detected.

**Validates: Requirements 4.7**

### Property 16: Scoring function import isolation

*For any* import resolution of `src/core/ranking.py`, the transitive import closure SHALL contain zero modules from `src/execution/`, `src/gateway/`, `src/backtest/`, `src/data/`, `src/dashboard/`, or `src/notifications/`.

**Validates: Requirements 11.1, 11.2**

### Property 17: Per-strategy weight override fallback

*For any* strategy with a `ranking_weights` override containing a subset of the three component keys, the missing keys SHALL resolve to the global config weight, and the explicitly provided keys SHALL override the global values.

**Validates: Requirements 3.3, 3.4**

### Property 18: Tier 2 per-strategy ceiling

*For any* Tier 2 execution, a single strategy's submitted notional SHALL NOT exceed that strategy's own `allocated` capital, even if account-level capital remains.

**Validates: Requirements 5.6**

---

## Testing Strategy

### Property-Based Testing (PBT)

PBT is appropriate for this feature because:
- Scoring functions are pure functions with clear input/output behavior and a large input space (arbitrary numpy arrays, period values, weight combinations).
- Ranking ordering and capital estimation have universal properties (monotonicity, conservation, determinism) that hold across all valid inputs.
- Config validation has boundary conditions best explored through generated inputs.

**Library**: `hypothesis` (already in the project's test dependencies).

**Configuration**: Minimum 100 iterations per property test.

**Tag format**: `# Feature: entry-priority-ranking-system, Property N: <description>`

Each correctness property above maps to one `hypothesis` property-based test. Generator strategies:
- OHLCV arrays: `st.lists(st.floats(min_value=0.01, max_value=10000.0), min_size=1, max_size=500)` → `np.array(..., dtype=np.float64)`
- Period values: `st.integers(min_value=1, max_value=200)`
- Weights: `st.dictionaries(keys=st.sampled_from(["momentum", "strength", "vol_adj_return"]), values=st.floats(min_value=0.0, max_value=10.0, allow_nan=False, allow_infinity=False))`
- BatchEntry lists: composite strategy generating 1-20 entries with random scores, strategy names, symbols, quantities, and prices.

### Unit Tests

Specific example-based tests for:
- Each scoring function with hand-calculated expected values (known RSI, ADX, ATR inputs).
- `compute_composite_score` with all-zero weights → 0.0.
- Config validation: negative weight, NaN weight, Inf weight, unrecognized key, lookback out of range, duplicate strategy_priority names.
- Single-signal batch bypass (no scoring, no audit).
- Empty batch (no processing).
- Kill switch mid-cycle abort.
- CapitalAllocator KeyError handling (CRITICAL log + notification).
- `last_price` unavailable → skip signal.
- Per-strategy weight override with partial keys.
- Tier 2 ordering with some strategies in priority list and some not.
- Universe exit-before-entry ordering with mixed deltas.
- Audit row count matches batch size.
- Batch timeout behavior (proceed with partial entries).
- Dry-run mode: identical ranking behavior (no `if dry_run` branching in ranking code).

### Integration Tests (mocked boundary)

- Full dispatcher → ranker → execution manager flow with 3 strategies producing signals for the same bar close. Mock ExecutionManager to capture submission order. Verify Composite_Score ordering.
- Universe scheduler → ranker → execution manager with 5 delta orders (2 exits + 3 entries). Verify exit-before-entry and weight ordering.
- Tier 1 + Tier 2 flow: 3 strategies, 2 in priority list. Verify cross-strategy ordering respects priority.
- Ranking disabled: verify signals submitted in arrival order, no audit rows.

### Test File Locations

```
tests/
├── unit/
│   ├── core/
│   │   ├── test_ranking.py            # Scoring functions + compute_composite_score (Properties 1, 2, 16)
│   │   └── test_config.py             # RankingConfig validation (Property 11) — added to existing file
│   └── execution/
│       ├── test_ranking.py            # RankingCycle + SignalRanker + audit persistence (Properties 3–10, 12, 15, 17, 18)
│       ├── test_dispatcher.py         # Dispatcher ↔ ranking integration (Property 13) — added to existing file
│       └── test_universe_scheduler.py # Universe scheduler ↔ ranking integration (Property 14) — added to existing file
```

Test file layout consolidates all execution-layer ranking tests into `tests/unit/execution/test_ranking.py` (including audit persistence tests), following the Monte Carlo and Walk-Forward pattern of one test file per source module. Dispatcher and universe scheduler integration tests go in their respective existing test files.

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture does not preclude scaling to 100+)
- Maximum concurrent strategies: 10
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code.
- [x] All paths use `pathlib.Path`
- [x] SQLite for all persistence (signal_rankings in audit.sqlite)
- [x] YAML for configuration (ranking section in config.yaml)
- [x] asyncio for concurrency (batch coordination via asyncio.Event)
- [x] Single-process architecture
- [x] Direct Python imports for module communication
- [x] File-based logging (structured domain-tagged logging)
- [x] Headless-capable (no GUI dependencies)

### Complexity Budget
- [x] No abstract factory patterns — three named scoring functions dispatched by dict key lookup
- [x] No plugin discovery mechanisms — scoring components are hardcoded
- [x] No generic middleware chains — explicit method calls in RankingCycle.execute()
- [x] No event bus abstractions — direct asyncio.Event for batch coordination
- [x] No ORM layers — raw SQLite with parameterized SQL statements
- [x] No multi-broker abstractions — ibapi-specific contract objects passed through

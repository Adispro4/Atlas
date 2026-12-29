# Design Document — Feature 5.3: Live Drift Monitor

## Overview

The Live Drift Monitor (`DriftMonitor`) compares a strategy's real-time execution performance against its backtest baseline metrics stored in the Strategy Registry DB. It runs as an asyncio task within the live process, computing metrics over dual time windows (rolling + since-inception) and triggering escalating interventions (warn → pause → flatten) when σ deviation thresholds are breached.

A single new file — `src/execution/drift.py` — contains all drift logic including 7 independently-implemented metric functions. No imports from `src/backtest/`. Three existing files receive small, additive modifications: `src/core/config.py` (DriftConfig extension), `src/execution/state.py` (drift_evaluations DDL + write/read methods, write_risk_event severity parameter), and `src/core/errors.py` (DriftError exception).

### Key Design Decisions (User-Approved)

| # | Decision | Rationale |
|---|---|---|
| D1 | Extend existing `write_risk_event()` with `"drift_escalation"` event type and optional `severity` override | Single write path, one table, minimal change |
| D2 | `"WARNING"` for warn, `"HIGH"` for pause, `"CRITICAL"` for flatten | Matches `execution_live.md` §14 severity routing |
| D3 | `drift_evaluations` DDL in `StatePersistence._init_audit_db()` audit.sqlite init | Centralizes all schema management in one class |
| D4 | Bar-based annualization: `bars_per_year = (390.0 / bar_duration_minutes) × 252` | Matches backtest MetricsCalculator scaling — σ comparison valid when both sides use same factor |
| D5 | Forward-compatible notifier hook via `LiveContext.notifier` with `None` guard | No blocking dependency on Feature 6.1 |

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/execution/state.py` → `StatePersistence` | Strategy trades (fill history) | Method call: `self._conn.execute("SELECT ... FROM strategy_trades ...")` | SQLite rows: `(strategy_name TEXT, symbol TEXT, trade_time TEXT, side TEXT, quantity REAL, fill_price REAL, perm_id INTEGER, commission REAL, realized_pnl_delta REAL)` | ✅ DDL at `_DDL_STRATEGY_TRADES`, `persist_trade()` writes these columns |
| `src/execution/state.py` → `StatePersistence` | Strategy positions (unrealized PnL) | Method call: `self._conn.execute("SELECT ... FROM strategy_positions ...")` | SQLite rows: `(strategy_name TEXT, ..., unrealized_pnl REAL, realized_pnl REAL)` | ✅ DDL at `_DDL_STRATEGY_POSITIONS`, `persist_position()` writes `float(position.unrealized_pnl)` |
| `src/execution/state.py` → `StatePersistence` | Strategy lifecycle state | Method call: `get_state(strategy_name) -> str` | `str` — one of: `"active"`, `"paused"`, `"isolated"`, `"disabled"`, `"flattened"` | ✅ Raises `KeyError` if not registered |
| `src/execution/state.py` → `StatePersistence` | Strategy activated_at timestamp | Method call: `self._conn.execute("SELECT activated_at FROM strategy_state ...")` | `str | None` — ISO 8601 UTC or NULL | ✅ Column exists in `_DDL_STRATEGY_STATE`, set on first `active` transition |
| `src/execution/capital.py` → `CapitalAllocator` | Starting equity for curve construction | Method call: `get_capital_summary(strategy_name) -> CapitalSummary` | `CapitalSummary` frozen dataclass — `allocated: Decimal`. Raises `KeyError` if not in weights. | ✅ Returns `Decimal`, not `float`. Drift converts to `float` for numpy at boundary. |
| `src/execution/execution.py` → `ExecutionManager` | Position data for flatten sequence | Method call: `flatten_position(strategy_name, symbol, close_reason) -> VirtualPosition` | Returns `VirtualPosition` frozen dataclass. Raises `KeyError` if no position. | ✅ Signature verified: `flatten_position(self, strategy_name: str, symbol: str, close_reason: str) -> VirtualPosition` |
| `src/execution/execution.py` → `VirtualLedger` | Active positions for flatten enumeration | Method call: `ledger.get_positions_for_strategy(strategy_name)` → `dict[str, VirtualPosition]` | Per-strategy per-symbol positions with `quantity: Decimal` | ✅ Public method on `VirtualLedger`, accessed via `ExecutionManager.ledger` property |
| `strategy_registry.sqlite` → `strategies` table | OOS baseline metrics | Read-only SQLite connection per query | `metrics_json TEXT` column — JSON blob with 5-key structured format: `{"is_metrics": {...}, "oos_metrics": {...}, "data_start_date": ..., "data_end_date": ..., "bar_size": ...}` | ✅ DDL at `_STRATEGIES_TABLE_DDL`, writer is `_serialize_structured_metrics()` |
| `src/core/config.py` → `SystemConfig` | Drift configuration | Constructor injection via `LiveContext.config.drift` | `DriftConfig` frozen Pydantic model (extended in this feature) | ✅ Current fields: `rolling_window_days`, `evaluation_frequency`, `sigma_warn/pause/flatten` |
| `src/core/context.py` → `LiveContext` | Infrastructure container | Constructor injection | Frozen dataclass — `config`, `audit_db_path`, `state_db_path`, `notifier` | ✅ No `strategy_registry_db` field — drift reads from `config.storage.strategy_registry_db` |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/execution/state.py` → `StatePersistence` | Lifecycle transitions | Method call: `transition_state(strategy_name, to_state, *, reason=...)` | `str` args. Raises `StateTransitionError` on invalid transition, `KeyError` on unregistered. | ✅ Implemented |
| `src/execution/state.py` → `StatePersistence` | Risk events | Method call: `write_risk_event(*, strategy_name, symbol, event_type, reason, severity=...)` | Keyword args. `event_type="drift_escalation"`, `severity` explicitly set. **Requires modification**: add `severity` param + extend `_VALID_EVENT_TYPES`. | ⚠️ Modification needed (Decision D1) |
| `audit.sqlite` → `drift_evaluations` table | Evaluation records | Direct INSERT via `StatePersistence` method (new) | See DDL below. **New table** created via `StatePersistence._init_audit_db()`. | 🆕 New (Decision D3) |
| `src/execution/execution.py` → `ExecutionManager` | Flatten positions | Method call: `flatten_position(strategy_name, symbol, close_reason)` | `close_reason="drift_flatten"` | ✅ Implemented |
| `src/execution/dispatcher.py` → `StrategyDispatcher` | Order cancellation for flatten | Method call: `_cancel_strategy_orders(strategy_name)` | Via dispatcher reference passed to DriftMonitor | ✅ Implemented — drift calls dispatcher.cancel method |
| `src/dashboard/` (Feature 6.2) | Dashboard data API | Method call: `get_strategy_drift_state()`, `get_aggregate_drift_state()`, `get_drift_history()` | Frozen dataclasses — see signatures below | PLANNED — not yet implemented |
| `LiveContext.notifier` (Feature 6.1) | Telegram alerts for flatten tier | Method call: `notifier.send_alert(severity=..., message=...)` | `severity: str`, `message: str`. Guarded: `if self._notifier is not None` | PLANNED — not yet implemented |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `audit.sqlite` | `drift_evaluations` | INSERT (1 or 2 rows per strategy per evaluation) | Every EOD and intraday evaluation cycle |
| `live_state.sqlite` | `risk_events` | INSERT | Escalation at warn/pause/flatten tier |
| `live_state.sqlite` | `strategy_state` | UPDATE `current_state` | Drift-triggered pause or flatten |
| `audit.sqlite` | `strategy_transitions` | INSERT (via `transition_state` best-effort audit) | Drift-triggered pause or flatten |

### Object Type Consistency Notes

- **`CapitalSummary.allocated` is `Decimal`**, not `float`. DriftMonitor converts via `float(summary.allocated)` at the equity curve construction boundary — this is acceptable because the allocated value is an input to numpy metric computation (signal/indicator layer per tech_constraints.md §1), not a monetary calculation.
- **`strategy_trades.realized_pnl_delta` is stored as `REAL`** (float) in SQLite. DriftMonitor reads it into `Decimal` via `to_execution_decimal()` for PnL summation, then converts the cumulative equity curve to `np.float64` for metric computation.
- **`strategy_positions.unrealized_pnl` is stored as `REAL`** (float). Same boundary pattern.

---

## Architecture

### New File: `src/execution/drift.py`

Single new module containing all drift logic. Class and function layout:

```
src/execution/drift.py
├── Module-level constants
│   ├── _VALID_METRIC_NAMES: frozenset[str]  (9 names)
│   ├── _HIGHER_IS_WORSE: frozenset[str]     {"max_drawdown", "slippage"}
│   ├── _SEVERITY_MAP: dict[str, str]        {warn→WARNING, pause→HIGH, flatten→CRITICAL}
│   ├── _SUB_PERIOD_DAYS: int = 5
│   └── _MIN_SUB_PERIODS: int = 4
├── 7 Pure metric functions (numpy, stateless)
│   ├── drift_sharpe_ratio(equity_curve, trade_pnls, bars_per_year) -> float
│   ├── drift_sortino_ratio(equity_curve, trade_pnls, bars_per_year) -> float
│   ├── drift_calmar_ratio(equity_curve, trade_pnls, bars_per_year) -> float
│   ├── drift_max_drawdown(equity_curve) -> float
│   ├── drift_win_rate(trade_pnls) -> float
│   ├── drift_profit_factor(trade_pnls) -> float
│   └── drift_avg_return_per_trade(trade_pnls) -> float
├── Helper functions
│   ├── _sample_std(values: NDArray[np.float64]) -> float
│   ├── _compute_bars_per_year(bar_size: str, strategy_timeframe: str, has_bar_size: bool) -> float
│   └── _compute_slippage_bps(fill_price: float, signal_price: float) -> float | None
├── Frozen dataclasses (dashboard API types)
│   ├── SlippageStats
│   ├── MetricDeviation
│   ├── DriftEvaluation
│   ├── DriftStrategyState
│   └── DriftAggregate
└── DriftMonitor class
    ├── __init__(context, state_persistence, execution_manager, capital_allocator, dispatcher, notifier)
    ├── load_baseline(strategy_name) -> dict[str, float] | None
    ├── evaluate_strategy(strategy_name) -> DriftEvaluation | None
    ├── run_eod_evaluation() -> list[DriftEvaluation]
    ├── run_intraday_evaluation() -> list[DriftEvaluation]
    ├── run_startup_catchup() -> list[DriftEvaluation]
    ├── record_slippage(strategy_name, fill_price, signal_price, trade_time)
    ├── get_strategy_drift_state(strategy_name) -> DriftStrategyState | None
    ├── get_aggregate_drift_state() -> DriftAggregate
    └── get_drift_history(strategy_name, limit, offset) -> list[dict[str, object]]
```

### Modified Files

| File | Change | Scope |
|---|---|---|
| `src/core/config.py` | Extend `DriftConfig` with 6 new fields + add `PerStrategyDriftOverride` model | ~50 lines added |
| `src/execution/state.py` | Add `drift_evaluations` DDL, `write_drift_evaluation()`, `get_drift_evaluations()`, `get_last_evaluation_at()`. Extend `_VALID_EVENT_TYPES`. Add `severity` param to `write_risk_event()`. | ~80 lines added |
| `src/core/errors.py` | Add `DriftError` exception class | ~15 lines |
| `src/execution/__init__.py` | Add `DriftMonitor` + dataclass exports to `__all__` | ~5 lines |

---

## Components and Interfaces

### Function & Method Signatures

### Pure Metric Functions (numpy, no pandas, no I/O)

All 7 functions are module-level in `src/execution/drift.py`. They are semantically equivalent to the corresponding functions in `src/backtest/metrics.py` but independently implemented with no shared code (Req 11, architecture.md §4).

```python
def _sample_std(values: NDArray[np.float64]) -> float:
    """Sample std (ddof=1). Returns NaN for < 2 observations."""

def drift_sharpe_ratio(
    equity_curve: NDArray[np.float64],
    trade_pnls: NDArray[np.float64] | None,
    bars_per_year: float,
) -> float:
    """Annualized Sharpe: mean(returns) / std(returns) * sqrt(bars_per_year).
    Returns NaN if < 2 points or std == 0."""

def drift_sortino_ratio(
    equity_curve: NDArray[np.float64],
    trade_pnls: NDArray[np.float64] | None,
    bars_per_year: float,
) -> float:
    """Annualized Sortino: mean(returns) / downside_std(returns) * sqrt(bars_per_year).
    Returns NaN if < 2 points or no downside returns."""

def drift_calmar_ratio(
    equity_curve: NDArray[np.float64],
    trade_pnls: NDArray[np.float64] | None,
    bars_per_year: float,
) -> float:
    """Calmar: annualized_return / abs(max_drawdown).
    Returns NaN if max_drawdown == 0 or < 2 points."""

def drift_max_drawdown(
    equity_curve: NDArray[np.float64],
) -> float:
    """Peak-to-trough percentage decline (non-positive).
    Returns NaN if empty."""

def drift_win_rate(
    trade_pnls: NDArray[np.float64],
) -> float:
    """Fraction of positive trades. Returns NaN if empty."""

def drift_profit_factor(
    trade_pnls: NDArray[np.float64],
) -> float:
    """Gross profits / abs(gross losses). Returns NaN if no losers or empty."""

def drift_avg_return_per_trade(
    trade_pnls: NDArray[np.float64],
) -> float:
    """Mean of trade PnL array. Returns NaN if empty."""
```

**Annualization difference from `src/backtest/metrics.py`**: The backtest metrics use a hardcoded `TRADING_DAYS_PER_YEAR = 252` constant and compute daily returns from the equity curve. The drift metrics accept an explicit `bars_per_year` parameter computed from the strategy's bar size, using the formula `(390.0 / bar_duration_minutes) × 252`. This makes drift metrics consistent with the backtest baseline when both are computed on the same bar size, and allows the drift monitor to handle any bar granularity without code changes.

**Special-case metrics**: `num_trades` is a direct `len(trade_pnls)` count, not a metric function. `slippage` is computed from the slippage observation cache. Both are handled as special cases in `_compute_metrics()`, exempt from the 7-function pattern.

### Helpers

```python
def _compute_bars_per_year(
    bar_size: str | None,
    strategy_timeframe: str,
    has_bar_size: bool,
) -> float:
    """Derive annualization factor from bar_size (preferred) or strategy timeframe.

    Uses BAR_SIZE_MINUTES from src.core.const for the lookup.
    Formula: (390.0 / bar_duration_minutes) × 252
    For daily: bars_per_year = 252.
    """

def _compute_slippage_bps(
    fill_price: float,
    signal_price: float,
) -> float | None:
    """Compute slippage in basis points. Returns None if signal_price <= 0."""
```

### DriftMonitor Class

```python
class DriftMonitor:
    """Live drift analysis engine (DR-01 through DR-08).

    Computes live performance metrics, compares against backtest baselines,
    triggers escalating interventions. Runs entirely in the asyncio thread.
    """

    def __init__(
        self,
        context: LiveContext,
        state_persistence: StatePersistence,
        execution_manager: ExecutionManager,
        capital_allocator: CapitalAllocator,
        dispatcher: Any,  # StrategyDispatcher — TYPE_CHECKING only to avoid circular import
        notifier: object | None = None,
    ) -> None:
        """Inject all dependencies. No I/O in constructor."""

    def load_baseline(self, strategy_name: str) -> dict[str, float] | None:
        """Load OOS baseline from strategy_registry.sqlite. Read-only, open/close per call.

        Returns dict of metric_name → float, or None if registry entry
        is absent, malformed, or missing oos_metrics.
        Caches in memory per strategy for process lifetime.
        Re-queries on reactivation (called again after state transition back to active).
        """

    def _resolve_config(self, strategy_name: str) -> _ResolvedDriftConfig:
        """Merge per-strategy overrides → global config → hardcoded defaults.

        Returns a frozen internal dataclass with resolved sigma thresholds,
        tracked_metrics, escalation_metrics, absolute_thresholds, and slippage_scalar.
        """

    def _query_trades(
        self,
        strategy_name: str,
        since: datetime | None,
        until: datetime,
    ) -> list[tuple[str, float, float]]:
        """Query strategy_trades by delegating to `self._state_persistence.get_strategy_trades()`.

        Converts datetime args to ISO 8601 strings for the StatePersistence call.
        Returns list of (trade_time_iso, fill_price, realized_pnl_delta) tuples
        ordered by trade_time ASC.
        """

    def _build_equity_curve(
        self,
        trades: list[tuple[str, float, float]],
        starting_equity: float,
    ) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
        """Build equity curve and trade_pnls array from trade list.

        equity_curve[0] = starting_equity
        equity_curve[i+1] = equity_curve[i] + realized_pnl_delta[i]
        trade_pnls = array of realized_pnl_delta values.
        """

    def _compute_metrics(
        self,
        equity_curve: NDArray[np.float64],
        trade_pnls: NDArray[np.float64],
        bars_per_year: float,
        tracked_metrics: list[str],
    ) -> dict[str, float]:
        """Compute all tracked metrics. Returns metric_name → float dict."""

    def _compute_sigma_deviation(
        self,
        metric_name: str,
        live_value: float,
        baseline_value: float,
        rolling_metric_std: float,
    ) -> float | None:
        """Compute σ deviation. Returns None if std is 0/NaN or undefined.

        For lower-is-worse metrics: (baseline - live) / std
        For higher-abs-is-worse (max_drawdown): (abs(live) - abs(baseline)) / std
        For slippage (higher is worse, same direction as max_drawdown):
        (live_slippage - baseline_slippage) / rolling_slippage_std.
        The baseline for slippage is sourced from `config.yaml → backtest.default_slippage_bps`
        (default 2 bps), NOT from the Strategy Registry DB.
        """

    def _compute_rolling_metric_variability(
        self,
        trades: list[tuple[str, float, float]],
        starting_equity: float,
        bars_per_year: float,
        metric_name: str,
    ) -> float:
        """Compute metric std over non-overlapping 5-trading-day sub-periods.

        Returns NaN if fewer than 4 sub-periods available.
        """

    def _determine_escalation_tier(
        self,
        sigma_deviations: dict[str, float | None],
        live_metrics: dict[str, float],
        config: _ResolvedDriftConfig,
    ) -> tuple[str, str, float]:
        """Determine worst escalation tier across all metrics.

        Returns (tier: "none"|"warn"|"pause"|"flatten",
                 worst_metric_name: str,
                 worst_deviation: float).

        Checks both σ and absolute thresholds. Highest tier wins.
        """

    def evaluate_strategy(self, strategy_name: str) -> DriftEvaluation | None:
        """Full evaluation cycle for one strategy (both windows).

        Compute metrics for any strategy in a recognized lifecycle state.
        Trigger escalation actions ONLY when `StatePersistence.get_state() == 'active'`.
        Persists to drift_evaluations table. Triggers escalation if needed.
        Does NOT raise on evaluation failure — logs ERROR, returns None.
        """

    async def _execute_flatten(self, strategy_name: str, reason: str) -> None:
        """Cancel orders → flatten positions → transition state. 5s budget.

        Each step wrapped in try/except — continues on failure.
        """

    async def run_eod_evaluation(self) -> list[DriftEvaluation]:
        """Mandatory EOD pass for all active strategies, alphabetical order.

        Waits 30s grace period after market close for pending fills.
        Offloads heavy computation via asyncio.to_thread() when trade count > threshold.
        """

    async def run_intraday_evaluation(self) -> list[DriftEvaluation]:
        """Periodic intraday pass. Skips strategies with zero new trades since last eval."""

    async def run_startup_catchup(self) -> list[DriftEvaluation]:
        """Catch-up evaluation on startup when gap detected since last EOD."""

    def record_slippage(
        self,
        strategy_name: str,
        fill_price: float,
        signal_price: float,
        trade_time: str,
    ) -> None:
        """Record a slippage observation. Called per fill event."""

    # ── Dashboard API (Req 9) ──────────────────────────────────────

    def get_strategy_drift_state(self, strategy_name: str) -> DriftStrategyState | None:
        """Current drift state for dashboard. Returns None if never evaluated."""

    def get_aggregate_drift_state(self) -> DriftAggregate:
        """Aggregate tier counts across all monitored strategies."""

    def get_drift_history(
        self,
        strategy_name: str,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, object]]:
        """Paginated historical evaluation records from audit.sqlite."""
```

### StatePersistence Additions

```python
# In StatePersistence class:

def write_drift_evaluation(
    self,
    *,
    strategy_name: str,
    evaluation_timestamp: str,
    evaluation_type: str,       # "eod" | "intraday"
    window_type: str,           # "rolling" | "inception"
    metrics_json: str,          # JSON dict of metric_name → value
    baseline_json: str,         # JSON dict of baseline metric_name → value
    sigma_json: str,            # JSON dict of metric_name → sigma_deviation
    escalation_tier: str,       # "none" | "warn" | "pause" | "flatten"
    worst_metric: str,
    worst_sigma: float,
    slippage_mean: float | None,
    slippage_median: float | None,
    slippage_p95: float | None,
    slippage_max: float | None,
    slippage_count: int,
    regime_context: str | None,
) -> None:
    """Insert into drift_evaluations in audit.sqlite. Best-effort — logs WARNING on failure."""

def get_drift_evaluations(
    self,
    strategy_name: str,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, object]]:
    """Read from drift_evaluations in audit.sqlite. Ordered by evaluation_timestamp DESC."""

def get_last_evaluation_at(
    self,
    strategy_name: str,
) -> str | None:
    """MAX(evaluation_timestamp) from drift_evaluations for this strategy. Returns None if no rows."""

def get_strategy_trades(
    self,
    strategy_name: str,
    since: str | None = None,
    until: str | None = None,
) -> list[tuple[str, str, float, float]]:
    """Query strategy_trades from live_state.sqlite.
    
    Returns list of (trade_time_iso, symbol, fill_price, realized_pnl_delta)
    ordered by trade_time ASC. Filters by strategy_name and optional
    time range [since, until].
    """
```

### Modified `write_risk_event` Signature

```python
def write_risk_event(
    self,
    *,
    strategy_name: str,
    symbol: str,
    event_type: str,
    reason: str,
    error_code: int | None = None,
    gate_number: int | None = None,
    severity: str | None = None,  # NEW — when provided, overrides auto-derived severity
) -> None:
```

When `severity` is `None` (existing behavior), the method auto-derives severity from IBKR error codes as before. When `severity` is explicitly provided (drift escalation path), it is used directly — no auto-derivation.

Update the method's docstring to list all 3 valid event types (`risk_gate_rejection`, `ibkr_rejection`, `drift_escalation`) and document the new `severity` parameter behavior.

---

## Data Models

### Pydantic Data Schemas

### DriftConfig Extension (in `src/core/config.py`)

```python
class PerStrategyDriftOverride(BaseModel):
    """Per-strategy drift config overrides."""
    model_config = {"frozen": True, "strict": True}

    sigma_warn: float | None = None
    sigma_pause: float | None = None
    sigma_flatten: float | None = None
    escalation_metrics: list[str] | None = None
    tracked_metrics: list[str] | None = None
    absolute_thresholds: dict[str, dict[str, float]] | None = None
```

`PerStrategyDriftOverride` uses `strict=True` because overrides come from external YAML input and require strict type coercion; the parent `DriftConfig` relies on Field validators instead.

```python
class DriftConfig(BaseModel):
    """Live drift monitoring configuration."""
    model_config = {"frozen": True}

    rolling_window_days: int = Field(default=30, ge=1)
    evaluation_frequency: str = "end_of_session"
    sigma_warn: float = Field(default=1.5, gt=0)
    sigma_pause: float = Field(default=2.0, gt=0)
    sigma_flatten: float = Field(default=3.0, gt=0)

    # New fields (Req 10):
    intraday_evaluation_interval_minutes: int = Field(default=0, ge=0, le=480)
    escalation_metrics: list[str] = Field(default=["sharpe", "max_drawdown"])
    tracked_metrics: list[str] = Field(
        default=["sharpe", "sortino", "calmar", "max_drawdown",
                 "win_rate", "profit_factor", "avg_return_per_trade", "num_trades",
                 "slippage"]
    )
    absolute_thresholds: dict[str, dict[str, float]] = Field(default_factory=dict)
    per_strategy_overrides: dict[str, PerStrategyDriftOverride] = Field(default_factory=dict)
    slippage_scalar: Literal["mean", "median"] = "mean"

    @model_validator(mode="after")
    def _validate_drift_config(self) -> DriftConfig:
        valid = {"sharpe", "sortino", "calmar", "max_drawdown",
                 "win_rate", "profit_factor", "avg_return_per_trade", "num_trades",
                 "slippage"}
        # tracked_metrics: each must be valid
        for m in self.tracked_metrics:
            if m not in valid:
                raise ValueError(f"Invalid tracked metric: '{m}'")
        # escalation_metrics: non-empty subset of tracked_metrics
        if not self.escalation_metrics:
            raise ValueError("escalation_metrics must not be empty")
        tracked_set = set(self.tracked_metrics)
        for m in self.escalation_metrics:
            if m not in tracked_set:
                raise ValueError(f"escalation_metric '{m}' not in tracked_metrics")
        # sigma ordering: warn < pause < flatten
        if not (self.sigma_warn < self.sigma_pause < self.sigma_flatten):
            raise ValueError("sigma thresholds must be strictly ordered: warn < pause < flatten")
        # absolute_thresholds: keys must be in tracked_metrics
        for m in self.absolute_thresholds:
            if m not in tracked_set:
                raise ValueError(f"absolute_threshold metric '{m}' not in tracked_metrics")
        # per_strategy_overrides: validate sigma ordering where overridden
        for name, ovr in self.per_strategy_overrides.items():
            w = ovr.sigma_warn if ovr.sigma_warn is not None else self.sigma_warn
            p = ovr.sigma_pause if ovr.sigma_pause is not None else self.sigma_pause
            f = ovr.sigma_flatten if ovr.sigma_flatten is not None else self.sigma_flatten
            if not (w < p < f):
                raise ValueError(
                    f"per_strategy_override '{name}': sigma thresholds not strictly ordered"
                )
            if ovr.escalation_metrics is not None:
                ot = set(ovr.tracked_metrics) if ovr.tracked_metrics is not None else tracked_set
                for em in ovr.escalation_metrics:
                    if em not in ot:
                        raise ValueError(
                            f"per_strategy_override '{name}': escalation metric '{em}' not in tracked_metrics"
                        )
        return self
```

### Frozen Dataclasses (in `src/execution/drift.py`)

```python
@dataclass(frozen=True)
class SlippageStats:
    mean_bps: float       # NaN if count < 5
    median_bps: float     # NaN if count < 5
    p95_bps: float        # NaN if count < 5
    max_bps: float        # NaN if count < 5
    count: int

@dataclass(frozen=True)
class MetricDeviation:
    metric_name: str
    live_value: float
    baseline_value: float
    sigma_deviation: float | None  # None if σ comparison skipped
    absolute_breach: str | None    # "warn" | "pause" | "flatten" | None

@dataclass(frozen=True)
class DriftEvaluation:
    strategy_name: str
    evaluation_timestamp: str       # ISO 8601 UTC
    evaluation_type: str            # "eod" | "intraday"
    window_type: str                # "rolling" | "inception"
    metrics: dict[str, float]       # metric_name → live value
    baseline: dict[str, float]      # metric_name → baseline value
    deviations: list[MetricDeviation]
    escalation_tier: str            # "none" | "warn" | "pause" | "flatten"
    worst_metric: str
    worst_sigma: float
    slippage: SlippageStats
    regime_context: str | None      # DR-08 placeholder, always None

@dataclass(frozen=True)
class DriftStrategyState:
    strategy_name: str
    latest_evaluation: DriftEvaluation | None
    current_tier: str               # "none" | "warn" | "pause" | "flatten"
    baseline_metrics: dict[str, float]
    rolling_metrics: dict[str, float]
    inception_metrics: dict[str, float]
    slippage: SlippageStats
    last_evaluation_at: str | None  # ISO 8601 UTC or None

@dataclass(frozen=True)
class DriftAggregate:
    tier_counts: dict[str, int]     # {"none": N, "warn": N, "pause": N, "flatten": N}
    warn_strategies: list[str]
    pause_strategies: list[str]
    flatten_strategies: list[str]
```

### DriftError Exception (in `src/core/errors.py`)

```python
class DriftError(Exception):
    """Raised for drift monitor operational errors.

    Not used for σ threshold breaches (those are escalation actions,
    not errors). Used for: registry DB read failures, metric computation
    errors, configuration resolution failures.
    """

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)
```

---

## Thread Boundary Compliance

| Operation | Thread | Mechanism | Justification |
|---|---|---|---|
| Trade/position queries from `live_state.sqlite` | Asyncio (main) | Synchronous `sqlite3` single-statement queries (< 5ms) | Acceptable per NFR-2 — same pattern as `StatePersistence` |
| Registry baseline read from `strategy_registry.sqlite` | Asyncio (main) | Synchronous `sqlite3.connect()` → query → close (< 5ms) | One-off per strategy activation. Read-only. |
| Drift evaluation (metric computation) | Asyncio (main) OR `asyncio.to_thread()` | Synchronous numpy computation. If trade count > configurable threshold (default 500), offloaded via `asyncio.to_thread()` | NFR-1: < 50ms for ≤ 1000 trades. NFR-2: ≤ 5ms event loop blocking |
| `drift_evaluations` INSERT into `audit.sqlite` | Asyncio (main) | Synchronous `sqlite3` via `StatePersistence` connection-per-write pattern | Best-effort — failure logged, not retried |
| `risk_events` INSERT into `live_state.sqlite` | Asyncio (main) | Synchronous via existing `write_risk_event()` | Same pattern as risk gate rejections |
| Lifecycle transition | Asyncio (main) | Synchronous via `transition_state()` | Same pattern as `StrategyDispatcher._isolate_strategy()` |
| Flatten sequence (cancel orders) | Asyncio (main) | Async — `await dispatcher._cancel_strategy_orders()` | Dispatcher method is already async |
| Notifier alert | Asyncio (main) | Async — `await notifier.send_alert()` with `None` guard | Feature 6.1 pattern — non-blocking |

No `threading.Lock` is used. No shared mutable state between threads. All drift operations run in the asyncio event loop thread.

---

## Database / Ledger Schemas

### New Table: `drift_evaluations` (in `audit.sqlite`)

```sql
CREATE TABLE IF NOT EXISTS drift_evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    evaluation_timestamp TEXT NOT NULL,
    evaluation_type TEXT NOT NULL,       -- "eod" | "intraday"
    window_type TEXT NOT NULL,           -- "rolling" | "inception"
    metrics_json TEXT NOT NULL,          -- JSON: {"sharpe": 1.2, "max_drawdown": -0.05, ...}
    baseline_json TEXT NOT NULL,         -- JSON: {"sharpe": 1.5, "max_drawdown": -0.03, ...}
    sigma_json TEXT NOT NULL,            -- JSON: {"sharpe": 1.8, "max_drawdown": 2.3, ...}
    escalation_tier TEXT NOT NULL,       -- "none" | "warn" | "pause" | "flatten"
    worst_metric TEXT NOT NULL,
    worst_sigma REAL NOT NULL,
    slippage_mean REAL,
    slippage_median REAL,
    slippage_p95 REAL,
    slippage_max REAL,
    slippage_count INTEGER NOT NULL DEFAULT 0,
    regime_context TEXT                  -- Nullable, DR-08 placeholder
);

CREATE INDEX IF NOT EXISTS idx_drift_eval_strategy_ts
    ON drift_evaluations (strategy_name, evaluation_timestamp);
```

This DDL is added to `StatePersistence._init_audit_db()` (called from `__aenter__()`) alongside the existing `strategy_transitions` DDL, executed against `audit.sqlite`.

### Existing Tables Read (no schema changes)

- `strategy_trades` in `live_state.sqlite` — read `trade_time`, `fill_price`, `realized_pnl_delta`
- `strategy_positions` in `live_state.sqlite` — read `unrealized_pnl`
- `strategy_state` in `live_state.sqlite` — read `current_state`, `activated_at`
- `risk_events` in `live_state.sqlite` — write via `write_risk_event()`
- `strategies` in `strategy_registry.sqlite` — read `metrics_json`

### `write_risk_event` Extension

No schema change to `risk_events` table. The `severity` TEXT column already accepts any string value (no CHECK constraint). The code change is adding `severity: str | None = None` parameter to `write_risk_event()` and extending `_VALID_EVENT_TYPES` to include `"drift_escalation"`.

---

## Configuration Schema

### Extended `drift` Section in `config.yaml`

```yaml
drift:
  rolling_window_days: 30               # int, ge=1 (existing)
  evaluation_frequency: "end_of_session" # str (existing, unused by drift — kept for compat)
  sigma_warn: 1.5                        # float, gt=0 (existing)
  sigma_pause: 2.0                       # float, gt=0 (existing)
  sigma_flatten: 3.0                     # float, gt=0 (existing)

  # New fields:
  intraday_evaluation_interval_minutes: 0   # int, 0=disabled, 1-480=interval
  escalation_metrics:                        # list[str], non-empty subset of tracked_metrics
    - "sharpe"
    - "max_drawdown"
  tracked_metrics:                           # list[str], all 9 by default
    - "sharpe"
    - "sortino"
    - "calmar"
    - "max_drawdown"
    - "win_rate"
    - "profit_factor"
    - "avg_return_per_trade"
    - "num_trades"
    - "slippage"
  absolute_thresholds: {}                    # dict[str, dict[str, float]]
    # Example: {"sharpe": {"floor": 0.5}, "max_drawdown": {"ceiling": -0.40}}
  per_strategy_overrides: {}                 # dict[str, PerStrategyDriftOverride]
    # Example: {"my_sma": {"sigma_warn": 2.0, "sigma_pause": 2.5, "sigma_flatten": 4.0}}
  slippage_scalar: "mean"                    # "mean" | "median"
```

### Startup Validation Errors (all raise `ConfigurationError`)

| Condition | Error Message |
|---|---|
| `escalation_metrics` is empty | `"escalation_metrics must not be empty"` |
| `escalation_metrics` entry not in `tracked_metrics` | `"escalation_metric '{m}' not in tracked_metrics"` |
| `sigma_warn >= sigma_pause` or `sigma_pause >= sigma_flatten` | `"sigma thresholds must be strictly ordered: warn < pause < flatten"` |
| `absolute_thresholds` key not in `tracked_metrics` | `"absolute_threshold metric '{m}' not in tracked_metrics"` |
| Per-strategy override fails sigma ordering | `"per_strategy_override '{name}': sigma thresholds not strictly ordered"` |
| Per-strategy override `escalation_metrics` not subset of its `tracked_metrics` | `"per_strategy_override '{name}': escalation metric '{em}' not in tracked_metrics"` |
| `intraday_evaluation_interval_minutes` outside 0–480 | Pydantic Field constraint `ge=0, le=480` |
| `tracked_metrics` entry not in valid set | `"Invalid tracked metric: '{m}'"` |

---

## Error Handling

| Error Condition | Classification | Recovery Action | Logging |
|---|---|---|---|
| `strategy_registry.sqlite` missing/locked/corrupt | Transient | Observation-only mode (no σ comparison) | `[STRATEGY.EXEC] WARNING` with strategy name + error |
| `metrics_json` NULL or malformed | Transient | Observation-only mode | `[STRATEGY.EXEC] WARNING` with parse error |
| Individual baseline metric key absent | Info | Skip σ for that metric only | `[STRATEGY.EXEC] DEBUG` identifying key |
| `< 2` trades in window | Info | Mark `insufficient_data`, skip σ comparison | `[STRATEGY.EXEC] INFO` with strategy + window |
| `rolling_metric_std == 0` or `< 4` sub-periods | Info | Skip σ for that metric, absolute thresholds still apply | `[STRATEGY.EXEC] DEBUG` |
| Baseline metric is `0.0` or `NaN` | Info | Skip σ for that metric | `[STRATEGY.EXEC] DEBUG` |
| `signal_price <= 0` for slippage | Info | Skip that fill's slippage computation | `[STRATEGY.EXEC] WARNING` with strategy, symbol, price |
| `drift_evaluations` INSERT failure (disk full, locked) | Transient | Log once, do NOT retry. Escalation still proceeds. | `[STRATEGY.EXEC] WARNING` |
| `risk_events` INSERT failure | Transient | Log once, continue. Escalation still proceeds. | `[STRATEGY.EXEC] WARNING` |
| `StatePersistence.transition_state()` raises `StateTransitionError` | Expected | Catch, log INFO, do NOT retry | `[STRATEGY.EXEC] INFO` "transition already handled" |
| `StatePersistence.transition_state()` raises `KeyError` | Unexpected | Log ERROR, continue evaluating other strategies | `[STRATEGY.EXEC] ERROR` |
| `ExecutionManager.flatten_position()` raises `KeyError` | Expected | Log WARNING (position may have been closed), continue flatten sequence | `[STRATEGY.EXEC] WARNING` |
| `CapitalAllocator.get_capital_summary()` raises `KeyError` | Expected | Use `Decimal("100000")` fallback as starting equity, log WARNING | `[STRATEGY.EXEC] WARNING` — strategy not in weight config |
| Unhandled exception during single strategy evaluation | Unexpected | Skip that strategy, continue others (NFR-3) | `[STRATEGY.EXEC] ERROR` with full traceback |
| `ConfigurationError` at startup from invalid drift config | Fatal | `sys.exit(1)` via Pydantic validation | Pydantic error propagated |

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Baseline retrieval round-trip

*For any* valid `oos_metrics` dict stored in `strategy_registry.sqlite` and any strategy name, loading the baseline via `load_baseline()` SHALL return a dict whose keys and float values exactly match the stored `oos_metrics` keys and values.

**Validates: Requirements 1.1, 1.5**

### Property 2: Partial or malformed baseline triggers observation-only mode

*For any* `metrics_json` that is NULL, malformed JSON, missing the `oos_metrics` key, or contains a valid `oos_metrics` dict with a subset of the 9 expected metric keys, `load_baseline()` SHALL return a dict containing only the valid keys present (or `None` when completely invalid), and σ-based escalation SHALL be skipped for exactly the metrics whose baseline values are absent.

**Validates: Requirements 1.2, 1.3, 1.4**

### Property 3: Rolling window trade filtering

*For any* set of `strategy_trades` rows with varying `trade_time` values and a configured `rolling_window_days`, the rolling window computation SHALL include exactly the trades whose `trade_time` falls within `(now − rolling_window_days calendar days, now]` and exclude all others.

**Validates: Requirement 2.1**

### Property 4: Metric function determinism and analytical correctness

*For any* valid `numpy.float64` equity curve array with 2+ points and any valid `bars_per_year > 0`, each of the 7 drift metric functions (plus `num_trades` and `slippage` as special-case computations) SHALL (a) produce an identical result on repeated calls with the same input, and (b) match the expected analytical result within `1e-10` relative tolerance for known synthetic curves.

**Validates: Requirements 2.2, 11.2, AC-20, AC-21**

### Property 5: Equity curve construction from cumulative PnL

*For any* sequence of `realized_pnl_delta` values and a positive starting equity value, the constructed equity curve SHALL satisfy: `equity_curve[0] == starting_equity` and `equity_curve[i] == starting_equity + sum(realized_pnl_delta[0:i])` for all valid indices.

**Validates: Requirement 2.6**

### Property 6: Annualization factor formula

*For any* valid bar size string in `BAR_SIZE_MINUTES`, `_compute_bars_per_year(bar_size, ...)` SHALL return exactly `(390.0 / bar_duration_minutes) × 252`, and for `"1 day"` it SHALL return `252.0`.

**Validates: Requirement 2.7**

### Property 7: Sigma-to-tier monotonic mapping

*For any* computed σ deviation value and any triple of strictly-ordered thresholds `(warn_σ < pause_σ < flatten_σ)`, the escalation tier SHALL be: `"none"` if `σ < warn_σ`, `"warn"` if `warn_σ ≤ σ < pause_σ`, `"pause"` if `pause_σ ≤ σ < flatten_σ`, `"flatten"` if `σ ≥ flatten_σ`.

**Validates: Requirement 3.1**

### Property 8: Worst-tier-wins across metrics and windows

*For any* evaluation producing per-metric σ deviations across both rolling and inception windows, the final escalation tier SHALL equal the maximum tier triggered by any single metric in any single window. No averaging, no composite score.

**Validates: Requirements 3.2, AC-03**

### Property 9: Configuration hierarchy resolution

*For any* configuration with global defaults and per-strategy overrides, the resolved configuration for a strategy SHALL use per-strategy values where present, falling back to global values for unspecified fields, with hardcoded defaults as the final fallback.

**Validates: Requirement 3.3**

### Property 10: Sigma deviation formula correctness

*For any* baseline value, live value, and rolling_metric_std > 0, the σ deviation SHALL equal `(baseline - live) / std` for lower-is-worse metrics and `(abs(live) - abs(baseline)) / std` for `max_drawdown`.

**Validates: Requirement 3.4**

### Property 11: Absolute and sigma threshold max-tier composition

*For any* metric with both σ-based and absolute threshold configurations, the escalation tier for that metric SHALL be the higher of the two independent evaluations. Neither mechanism can lower the tier determined by the other.

**Validates: Requirements 3.5, AC-05**

### Property 12: Non-active strategy escalation skip

*For any* strategy whose lifecycle state is `"paused"`, `"isolated"`, `"disabled"`, or `"flattened"`, the drift evaluation SHALL compute and record metrics but SHALL NOT call `transition_state()`.

**Validates: Requirements 3.8, 12.3**

### Property 13: Slippage formula correctness

*For any* `fill_price > 0` and `signal_price > 0`, the computed slippage SHALL equal `abs(fill_price - signal_price) / signal_price × 10000` basis points.

**Validates: Requirement 4.1**

### Property 14: Slippage distribution statistics correctness

*For any* non-empty array of slippage basis point values, the computed `SlippageStats` SHALL have `mean_bps == np.mean(values)`, `median_bps == np.median(values)`, `p95_bps == np.percentile(values, 95)`, `max_bps == np.max(values)`, and `count == len(values)`.

**Validates: Requirement 4.2**

### Property 15: EOD evaluation covers all active strategies in order

*For any* set of strategies with lifecycle state `"active"` at EOD trigger time, the EOD evaluation SHALL produce results for every active strategy, processed in lexicographic order by `strategy.name`.

**Validates: Requirements 5.1, 5.5**

### Property 16: Evaluation record count per cycle

*For any* evaluation of a strategy where both rolling and inception windows have sufficient data (≥ 2 trades), exactly 2 `drift_evaluations` records SHALL be written. Where only one window qualifies, exactly 1 record SHALL be written.

**Validates: Requirement 7.1**

### Property 17: Escalation severity mapping

*For any* drift escalation event written to `risk_events`, the severity SHALL be `"WARNING"` for `warn` tier, `"HIGH"` for `pause` tier, and `"CRITICAL"` for `flatten` tier.

**Validates: Requirements 7.3, AC-04**

### Property 18: Dashboard API completeness

*For any* strategy with at least one completed drift evaluation, `get_strategy_drift_state()` SHALL return a `DriftStrategyState` containing non-null `latest_evaluation`, `baseline_metrics`, `rolling_metrics`, `inception_metrics`, `slippage`, and `last_evaluation_at` fields.

**Validates: Requirement 9.1**

### Property 19: Aggregate tier counts sum to total monitored strategies

*For any* call to `get_aggregate_drift_state()`, the sum of all values in `tier_counts` SHALL equal the total number of monitored strategies.

**Validates: Requirement 9.3**

### Property 20: Configuration validation rejects invalid drift config

*For any* `DriftConfig` where `escalation_metrics` is empty, or contains a metric not in `tracked_metrics`, or sigma thresholds are not strictly ordered, or `absolute_thresholds` references a metric not in `tracked_metrics`, the Pydantic model constructor SHALL raise `ValidationError`.

**Validates: Requirements 10.2, 10.3, 10.4, 10.5**

---

## Testing Strategy

### Dual Testing Approach

- **Property-based tests** (Hypothesis): Verify universal properties across randomized inputs. Minimum 100 iterations per property. Library: `hypothesis`.
- **Unit tests** (pytest): Verify specific examples, edge cases, integration wiring, and error handling.

### Property-Based Test Configuration

Each property test references its design document property:

```python
# Tag format: Feature: live-drift-monitor, Property N: [property text]

@given(...)
@settings(max_examples=100)
def test_property_1_baseline_round_trip(...):
    """Feature: live-drift-monitor, Property 1: Baseline retrieval round-trip"""
```

### Test Tier Classification

| Tier | Scope | Count | Marker |
|---|---|---|---|
| Unit | Metric functions, sigma computation, tier mapping, config validation, slippage computation, equity curve construction | ~30 tests | None (default) |
| Property (Hypothesis) | Properties 1–20 | ~20 tests | None (default) |
| Integration (mocked) | Full evaluate_strategy flow, EOD pass, flatten sequence, startup catch-up, StatePersistence write/read | ~15 tests | None (default) |

### Test Boundary Design

**External boundary**: `strategy_registry.sqlite` — the only resource outside the live process's normal state.

**Mock strategy**: For all tests, the registry DB is a temporary SQLite file created per test with the `strategies` DDL pre-populated with synthetic rows. No real data needed.

**What the mock replaces**:
- `StatePersistence`: real instance backed by temporary SQLite files (not mocked — tested with real SQL)
- `ExecutionManager.flatten_position()`: mocked — returns synthetic `VirtualPosition`
- `CapitalAllocator.get_capital_summary()`: mocked — returns fixed `CapitalSummary`
- `StrategyDispatcher._cancel_strategy_orders()`: mocked — async no-op
- `LiveContext.notifier`: `None` (Feature 6.1 not built)

No live TWS connection required for any test.

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (drift evaluates per-strategy, not per-instrument — no scaling concern)
- Maximum concurrent strategies: 10 (sequential alphabetical evaluation, ~500ms total for 10 strategies)
- Single operator (no multi-tenant)
- Single broker (IBKR only — metric baseline comes from registry, not broker-specific)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code.
- [x] All paths use `pathlib.Path`
- [x] SQLite for all persistence (drift_evaluations in audit.sqlite)
- [x] YAML for configuration (drift.* in config.yaml)
- [x] asyncio for concurrency (EOD/intraday scheduling as asyncio tasks)
- [x] Single-process architecture
- [x] Direct Python imports for module communication
- [x] File-based logging (`[STRATEGY.EXEC]` domain tag)
- [x] Telegram for notifications (via `LiveContext.notifier` with `None` guard)
- [x] Headless-capable (no GUI, no interactive prompts)

### Complexity Budget
- [x] No abstract factory patterns — `DriftMonitor` is a single concrete class
- [x] No plugin discovery — 7 metric functions are module-level, called by name from a dict
- [x] No generic middleware chains — explicit method calls
- [x] No event bus — direct method calls between drift, state, execution
- [x] No ORM layers — raw SQLite with explicit SQL
- [x] No multi-broker abstractions

---

## MTF, Risk & Data Guardrails Imprinting

### Timeline & Data Integrity

| Check | Status | Justification |
|---|---|---|
| ☐ Closed Bars Only | N/A | Drift reads from `strategy_trades` (fill history), not bars. Strategies that produced these fills already received closed bars only. |
| ☐ 1-Minute Atomic Baseline | N/A | Drift does not consume or aggregate bars. |
| ☑ UTC Normalization | PASS | All `trade_time` values in `strategy_trades` are ISO 8601 UTC (written by `StatePersistence.persist_trade()`). `evaluation_timestamp` is UTC. EOD scheduling converts from US/Eastern to UTC. |
| ☐ Contiguous Index | N/A | Drift does not build DataFrames with DatetimeIndex. Equity curves are numpy arrays indexed by ordinal position. |
| ☐ Parquet Filename Metadata | N/A | Drift does not read/write Parquet files. |
| ☐ Cross-Timeframe Verification | N/A | Drift does not aggregate bars. |
| ☐ Staleness Guard | N/A | Drift evaluates historical fill data, not live ticks. |

### Risk & Execution Safety

| Check | Status | Justification |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | N/A | Drift does not interact with the ibapi thread or janus queue. |
| ☐ 3-Policy Order Lifecycle | N/A | Drift does not construct orders. |
| ☐ GTC Bracket Children | N/A | Drift does not construct brackets. |
| ☐ 10-Gate Risk Matrix | N/A | Drift does not submit orders. |
| ☐ Signal Freshness Windows | N/A | Drift does not generate or forward signals. |
| ☐ No-Fly Zone (Close) | N/A | Drift does not submit orders. |
| ☐ Daily Strategy Wake | N/A | Drift evaluates at EOD (16:00 + 30s grace), distinct from daily strategy wake (15:50). |
| ☐ Write-Ahead Order Audit | N/A | Drift does not place orders. |
| ☐ PermId Tracking | N/A | Drift reads trades but does not track order lifecycle. |
| ☑ Decimal Money Path | PASS | PnL summation uses `decimal.Decimal`. Conversion to `float64` via `to_execution_decimal()` boundary only for numpy metric functions. Threshold comparisons (`σ * threshold`) done in float because σ is a statistical ratio, not a monetary value — this is the signal/indicator layer per tech_constraints.md §1. |

---

## Forward-Compatibility Check (§9a)

### Features That Depend on Feature 5.3

| Feature | Dependency | How This Design Accommodates It |
|---|---|---|
| **6.2 — FastAPI + HTMX Dashboard** | Drift data for display panels (positions, drift status, history) | Three frozen-dataclass dashboard methods exposed: `get_strategy_drift_state()`, `get_aggregate_drift_state()`, `get_drift_history()`. Return types are plain dataclasses (not Pydantic), matching Req 9.5. Pagination pattern matches `get_risk_events()`. Dashboard can call these without knowing drift internals. |

### Not Building Dashboard Functionality

The design exposes a data API only. No routes, templates, SSE push, or FastAPI integration. Feature 6.2's spec will define how to consume these methods.

---

## Test Boundary Design (§5a)

### External Boundary

The only external resource is `strategy_registry.sqlite` (research-side DB, read-only from live process). This is replaced in tests by a temporary SQLite file with the `strategies` DDL.

### What the Mock Replaces

| Component | Real | Test |
|---|---|---|
| `strategy_registry.sqlite` | File at `config.storage.strategy_registry_db` | Temp SQLite per test with synthetic rows |
| `live_state.sqlite` | File at `context.state_db_path` | Real `StatePersistence` backed by temp SQLite |
| `audit.sqlite` | File at `context.audit_db_path` | Real `StatePersistence` backed by temp SQLite |
| `ExecutionManager` | Live instance connected to gateway | Mock with `flatten_position()` returning synthetic `VirtualPosition` |
| `CapitalAllocator` | Live instance tracking account equity | Mock returning fixed `CapitalSummary(allocated=Decimal("100000"))` |
| `StrategyDispatcher` | Live instance managing strategy tasks | Mock with async no-op `_cancel_strategy_orders()` |
| `LiveContext.notifier` | Telegram notifier (Feature 6.1) | `None` — notifier not built yet |

### No Live Connection Required

All drift tests run without any TWS connection, network access, or external service dependency. The only I/O is temporary SQLite files created and destroyed per test.

# Design Document

## Feature 9.3: Monte Carlo Simulation

## Overview

This design specifies `src/backtest/monte_carlo.py` — a single-file module providing `MonteCarloSimulator`, a class that reshuffles trade sequences (or daily equity changes) from backtest results across N iterations to produce probability distributions of outcomes (confidence intervals, risk-of-ruin probabilities, drawdown distributions). The module follows the same standalone pattern as `stress_test.py` and `sensitivity.py`: CLI entry via `research.py monte-carlo`, programmatic API for downstream consumers, no embedding in `ResearchPipeline.run_full()`.

The simulator accepts raw NumPy arrays (no live-path dependencies), computes per-iteration metrics via direct function calls from `METRIC_REGISTRY`, persists results to `strategy_registry.sqlite`, and generates Plotly charts and Markdown reports. All heavy dependencies (plotly, kaleido, scipy) are lazy-imported.

**Requirements Addressed**: All 17 functional requirements (Req 1–17), 8 NFRs (NFR-1–NFR-8), and 23 edge cases (E1–E19) from `requirements.md`.

---

## Architecture

### Module Placement

```
src/backtest/monte_carlo.py    ← NEW (single file, all models + simulator + helper)
src/core/errors.py             ← MODIFIED (add MonteCarloError)
src/backtest/__init__.py       ← MODIFIED (add exports)
src/cli/research/commands.py   ← MODIFIED (add _cmd_monte_carlo + parser)
```

### Dependency DAG

```
src/backtest/monte_carlo.py
    ├─── src/backtest/metrics.py          (METRIC_REGISTRY functions, MetricsCalculator)
    ├─── src/backtest/_numpy_fallback.py   (TRADE_RECORD_DTYPE)
    ├─── src/core/const.py                 (BAR_SIZE_MINUTES, VALID_BAR_SIZES)
    ├─── src/core/errors.py                (MonteCarloError)
    ├─── [lazy] plotly.graph_objects       (chart generation)
    ├─── [lazy] plotly.io                  (write_html, write_image)
    ├─── [lazy] scipy.stats                (parametric distribution fitting)
    └─── pydantic                          (result models)

_regenerate_trade_data() helper (same file, NOT a method):
    ├─── src/backtest/vectorbt_screener.py (VectorbtAdapter)
    ├─── src/data/historical/parquet_store.py (ParquetStore)
    ├─── src/strategy/validation_gate.py   (load_strategy_class)
    ├─── src/core/config.py                (SystemConfig)
    └─── src/core/errors.py                (MonteCarloError)
```

No imports from `src/gateway/`, `src/execution/`, `src/dashboard/`, or `src/notifications/`. No circular dependencies.

### Separation of Concerns

The `MonteCarloSimulator` class accepts raw NumPy arrays and has zero knowledge of where trade data comes from. The `_regenerate_trade_data()` module-level function handles registry-based trade regeneration. The CLI handler (`_cmd_monte_carlo`) orchestrates: it calls `_regenerate_trade_data()` when the user provides `--strategy` without explicit data, then passes the arrays to `MonteCarloSimulator.run()`.

```
CLI handler (_cmd_monte_carlo)
    ├── [if --strategy without --daily-equity-file]
    │       _regenerate_trade_data() → (equity, pnls, records, bar_size)
    ├── [if --daily-equity-file]
    │       _load_daily_equity_file() → daily_equity array
    └── MonteCarloSimulator.run(trade_pnls=..., trade_records=..., daily_equity=..., ...)
            ├── _validate_inputs()
            ├── _execute_iterations()  [hot loop]
            ├── _compute_percentiles()
            ├── _compute_ruin_probabilities()
            ├── _persist_result()
            ├── _generate_charts()
            └── _generate_report()
```

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/backtest/metrics.py` | `METRIC_REGISTRY` dict + individual metric functions (`total_return`, `max_drawdown`, `sharpe_ratio`, `sortino_ratio`, `calmar_ratio`, `win_rate`, `profit_factor`, `num_trades`) | Direct import | `dict[str, MetricFn]` where `MetricFn = Callable[[NDArray[np.float64], NDArray[np.float64] \| None], float]` | ✅ Read `metrics.py` lines 447–472 |
| `src/backtest/metrics.py` | `MetricsCalculator.compute_all()` | Direct method call (original baseline only) | `(equity_curve: NDArray, trade_pnls=None, trade_records=None, bar_duration_minutes=5.0, close=None) -> dict[str, float]` | ✅ Read `metrics.py` lines 520–546 |
| `src/backtest/metrics.py` | `TRADING_DAYS_PER_YEAR` | Direct import | `int` (value: 252) | ✅ Read `metrics.py` line 58 |
| `src/backtest/_numpy_fallback.py` | `TRADE_RECORD_DTYPE` | Direct import | `np.dtype` with 7 fields: `entry_bar(int64)`, `exit_bar(int64)`, `entry_price(float64)`, `exit_price(float64)`, `pnl(float64)`, `return_pct(float64)`, `duration_bars(int64)` | ✅ Read `_numpy_fallback.py` lines 36–45 |
| `src/core/const.py` | `BAR_SIZE_MINUTES` | Direct import | `dict[str, float]` — keys are IBKR bar size strings, values are trading minutes per bar | ✅ Read `const.py` lines 186–227 |
| `src/core/const.py` | `VALID_BAR_SIZES` | Direct import | `frozenset[str]` — all IBKR-supported barSizeSetting strings | ✅ Read `const.py` line 122 |
| `src/core/errors.py` | `MonteCarloError` | Direct import | `Exception` subclass with `message: str` attribute (same pattern as `StressTestError`) | NEW — to be added |
| `src/backtest/vectorbt_screener.py` | `VectorbtAdapter.execute_vectorized()` | Direct method call (in `_regenerate_trade_data` only) | `(price_data: dict[str, NDArray], param_grid: list[dict], indicators, entry_rule, exit_rule, ...) -> tuple[NDArray, list[NDArray], list[NDArray]]` | ✅ Read `vectorbt_screener.py` lines 230–277 |
| `src/data/historical/parquet_store.py` | `ParquetStore.read()` | Direct method call (in `_regenerate_trade_data` only) | `(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame \| None` | ✅ Read `parquet_store.py` lines 157–209 |
| `src/strategy/validation_gate.py` | `load_strategy_class()` | Direct function call (in `_regenerate_trade_data` only) | `(module_path: Path) -> type` | ✅ Read `validation_gate.py` lines 1058–1127 |
| `src/core/config.py` | `SystemConfig` | Constructor injection (in `_regenerate_trade_data` only) | Pydantic model — `.backtest` provides commission/slippage config | ✅ Consistent with `stress_test.py` pattern |
| `strategy_registry.sqlite` | `strategies` table | SQLite parameterized query (in `_regenerate_trade_data` only) | Columns: `strategy_name TEXT`, `optimized_parameters TEXT (JSON)`, `metrics_json TEXT (JSON)`, `source_hash TEXT`, `status TEXT` | ✅ Consistent with `stress_test.py` `_load_strategy_params()` |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/backtest/__init__.py` | Re-exported public names | Direct import | `MonteCarloSimulator`, `MonteCarloResult`, `RuinProbability`, `DrawdownDistribution` | NEW — added to `__all__` |
| `src/cli/research/commands.py` | CLI handler | Argparse subcommand dispatch | `_cmd_monte_carlo(args, config) -> int` | NEW — added to parser and dispatch |
| `strategy_registry.sqlite` | `monte_carlo_results` table | SQLite INSERT | Schema per Requirement 10 | NEW table |
| `src/backtest/reporting.py` | Markdown sub-report | Filesystem convention | `research/reports/{strategy_name}/monte_carlo/monte_carlo_report.md` | PLANNED — `reporting.py` will detect and embed this in a future enhancement. No code change to `reporting.py` in this feature. |
| Feature 6.2 (Dashboard) | Query `monte_carlo_results` | SQLite SELECT | Dashboard reads table for MC results panel | PLANNED — not yet implemented |
| Feature 7.1 (AI Generation) | Programmatic `MonteCarloSimulator.run()` | Python API | Returns `MonteCarloResult` Pydantic model | PLANNED — not yet implemented |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `monte_carlo_results` | INSERT (one row per run) | `MonteCarloSimulator._persist_result()` |
| Filesystem | `research/reports/{name}/monte_carlo/*.html` | CREATE/OVERWRITE | `MonteCarloSimulator._generate_charts()` |
| Filesystem | `research/reports/{name}/monte_carlo/*.png` | CREATE/OVERWRITE | `MonteCarloSimulator._generate_charts()` |
| Filesystem | `research/reports/{name}/monte_carlo/monte_carlo_report.md` | CREATE/OVERWRITE | `MonteCarloSimulator._generate_report()` |

---

## Components and Interfaces

### Module-Level Constants

```python
__all__: list[str] = [
    "DrawdownDistribution",
    "MonteCarloResult",
    "MonteCarloSimulator",
    "RuinProbability",
]

_STRATEGY_NAME_PATTERN: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

_MC_METRICS_TRADE: tuple[str, ...] = (
    "total_return", "max_drawdown", "sharpe", "sortino",
    "calmar", "win_rate", "profit_factor", "num_trades",
)
_MC_METRICS_DAILY: tuple[str, ...] = (
    "total_return", "max_drawdown", "sharpe", "sortino", "calmar",
)

_MAX_ITERATIONS: int = 1_000_000
_MIN_ITERATIONS: int = 10
_MIN_TRADES: int = 5
_MIN_DAILY_EQUITY: int = 6
_CHUNK_MEMORY_LIMIT: int = 4_000_000_000  # 4 GB
_MAX_SAMPLED_CURVES: int = 10_000
_MAX_RUIN_THRESHOLDS: int = 100
_DEFAULT_PERCENTILES: list[float] = [5.0, 25.0, 50.0, 75.0, 95.0]
_DEFAULT_RUIN_THRESHOLDS: list[float] = [25.0, 50.0, 75.0]
```

### `MonteCarloError` (in `src/core/errors.py`)

```python
class MonteCarloError(Exception):
    """Raised for Monte Carlo simulation failures.

    Covers: strategy not found in Registry DB, invalid strategy name,
    trade data regeneration failures, and general MC orchestration errors.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)
```

Follows the exact pattern of `StressTestError` and `CorrelationError`: `message` attribute stored explicitly for structured error reporting.

### Pydantic Result Models (Req 15)

All models use `model_config = {"frozen": True}`. Models do NOT use `strict=True` because JSON round-tripping requires float-key coercion (Req 15 AC 4).

#### NaN-to-None Validator

A shared `@field_validator` (mode `"before"`) converts non-finite floats to `None` on applicable `float | None` fields. Implementation:

```python
from pydantic import BaseModel, Field, field_validator
import math

def _nan_to_none(v: object) -> object:
    """Convert NaN/Inf float values to None for Pydantic fields."""
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v
```

Applied via `@field_validator` on `DrawdownDistribution` fields and via dict-level validators on `percentile_results`, `original_metrics`, and `summary_stats` inner dict values.

#### `RuinProbability`

```python
class RuinProbability(BaseModel):
    """Single ruin threshold result."""
    model_config = {"frozen": True}

    threshold_pct: float = Field(gt=0.0, le=100.0)
    probability: float = Field(ge=0.0, le=1.0)
```

**Validates**: Req 8 AC 5.

#### `DrawdownDistribution`

```python
class DrawdownDistribution(BaseModel):
    """Drawdown distribution statistics across all iterations."""
    model_config = {"frozen": True}

    mean: float | None = None
    std: float | None = None
    median: float | None = None
    iqr_low: float | None = None    # 25th percentile
    iqr_high: float | None = None   # 75th percentile
    min_dd: float | None = None     # smallest per-iteration max drawdown
    max_dd: float | None = None     # largest per-iteration max drawdown

    @field_validator("mean", "std", "median", "iqr_low", "iqr_high", "min_dd", "max_dd", mode="before")
    @classmethod
    def _coerce_nan(cls, v: object) -> object:
        return _nan_to_none(v)
```

**Validates**: Req 8 AC 5, Req 15 AC 1/3.

#### `MonteCarloResult`

```python
class MonteCarloResult(BaseModel):
    """Root result model for a Monte Carlo simulation run."""
    model_config = {"frozen": True}

    run_id: str                     # UUID4
    strategy_name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    method: Literal["bootstrap", "permutation", "block_bootstrap", "parametric"]
    equity_mode: Literal["additive", "multiplicative"]
    input_mode: Literal["trades", "daily_equity"]
    n_iterations: int = Field(ge=10)
    n_trades: int = Field(ge=5)
    initial_capital: float = Field(gt=0)
    percentiles_config: list[float]
    ruin_thresholds_config: list[float]
    percentile_results: dict[str, dict[float, float | None]]
    ruin_probabilities: list[RuinProbability]
    drawdown_distribution: DrawdownDistribution
    original_metrics: dict[str, float | None]
    summary_stats: dict[str, dict[str, float | None]]
    chart_paths: list[str] = Field(default_factory=list)
    report_path: str | None = None
    persisted: bool = False
    duration_seconds: float = Field(ge=0.0)
    created_at: str                 # ISO 8601 UTC

    @field_validator("percentile_results", mode="before")
    @classmethod
    def _coerce_percentile_results(cls, v: object) -> object:
        """Coerce string float keys from JSON back to float, NaN values to None."""
        if not isinstance(v, dict):
            return v
        result: dict[str, dict[float, float | None]] = {}
        for metric_name, pct_dict in v.items():
            if isinstance(pct_dict, dict):
                result[str(metric_name)] = {
                    float(k): _nan_to_none(val) for k, val in pct_dict.items()
                }
            else:
                result[str(metric_name)] = pct_dict
        return result

    @field_validator("original_metrics", "summary_stats", mode="before")
    @classmethod
    def _coerce_nested_nan(cls, v: object) -> object:
        """Convert NaN/Inf to None in nested dict values."""
        if not isinstance(v, dict):
            return v
        result: dict[str, object] = {}
        for key, val in v.items():
            if isinstance(val, dict):
                result[str(key)] = {k2: _nan_to_none(v2) for k2, v2 in val.items()}
            else:
                result[str(key)] = _nan_to_none(val)
        return result
```

**Validates**: Req 15 AC 1–5.

### `MonteCarloSimulator` Class

```python
class MonteCarloSimulator:
    """Orchestrates Monte Carlo simulation on trade data or daily equity series.

    Accepts raw NumPy arrays. Has no knowledge of strategy registries,
    ParquetStore, or VectorbtAdapter. Chart and persistence are optional
    side effects controlled by constructor-injected paths.

    Parameters
    ----------
    registry_db_path : Path | None
        Path to strategy_registry.sqlite for result persistence.
        None → skip persistence, set persisted=False.
    output_dir : Path | None
        Directory for chart files and Markdown report.
        None → skip chart and report generation.
    """

    def __init__(
        self,
        registry_db_path: Path | None = None,
        output_dir: Path | None = None,
    ) -> None: ...

    def run(
        self,
        trade_pnls: NDArray[np.float64] | None = None,
        trade_records: NDArray[np.float64] | None = None,
        daily_equity: NDArray[np.float64] | None = None,
        method: str = "bootstrap",
        n_iterations: int = 1000,
        equity_mode: str = "additive",
        initial_capital: float = 100_000.0,
        percentiles: list[float] | None = None,
        ruin_thresholds_pct: list[float] | None = None,
        block_size: int = 10,
        distribution: str = "normal",
        random_seed: int | None = None,
        bar_size: str | None = None,
        strategy_name: str = "unnamed",
        show_best_worst: int = 5,
        curve_sample_method: str = "stride",
    ) -> MonteCarloResult: ...
```

**Validates**: Req 14 AC 1–5, Req 1–9 (parameters).

### `run()` Method — Execution Flow

```
1. _validate_inputs() → (data_pool, input_mode, effective_return_pcts)
2. Compute bars_per_year from bar_size via BAR_SIZE_MINUTES
3. Construct RNG: np.random.default_rng(random_seed)
4. Compute original baseline metrics via MetricsCalculator.compute_all()  [ONCE]
5. Reconstruct original equity curve
6. Determine chunked vs non-chunked mode
7. FOR EACH iteration (or chunk of iterations):
   a. Resample data_pool via selected method
   b. Reconstruct equity curve
   c. Compute per-iteration metrics (8 direct METRIC_REGISTRY calls)
   d. Compute per-iteration max drawdown from peak
   e. Store equity curve (if within sample budget) + metric values
8. Aggregate: percentiles, ruin probabilities, drawdown distribution, summary stats
9. Build MonteCarloResult model
10. _persist_result() → set persisted flag
11. _generate_charts() → populate chart_paths
12. _generate_report() → populate report_path
13. Return MonteCarloResult
```

**Validates**: Req 9 AC 1–6, Req 14 AC 2–3.

### Private Methods

#### `_validate_inputs(...)` → `tuple[NDArray, str, NDArray | None]`

Returns `(data_pool, input_mode, return_pcts)`:
- `data_pool`: The 1-D array to reshuffle (trade PnLs, daily dollar changes, or daily pct changes).
- `input_mode`: `"trades"` or `"daily_equity"`.
- `return_pcts`: The return percentage array for multiplicative mode (from `trade_records["return_pct"]` or daily pct changes), or `None` for additive mode.

Validation sequence (Req 1 AC 1–17):
1. Priority: if `trade_pnls` or `trade_records` present → trade mode (ignore `daily_equity` with WARNING per AC 11).
2. If both `trade_pnls` and `trade_records`: validate length match (AC 2), PnL consistency within 1e-10 (AC 2).
3. If only `trade_records`: extract PnL from `trade_records["pnl"]` (AC 7).
4. Validate dtype of `trade_records` against `TRADE_RECORD_DTYPE` (AC 6).
5. Validate minimum trade count ≥ 5 (AC 5).
6. Validate no non-finite values in effective PnL source (AC 8).
7. If daily equity mode: validate length ≥ 6 (AC 12), no non-finite values (AC 13), compute changes.
8. If multiplicative + daily equity: validate no non-positive values (AC 14), no pct change ≤ -1.0 (Req 6 AC 8).
9. If multiplicative + trade mode: validate `trade_records` present with finite `return_pct` (Req 6 AC 4), no `return_pct` ≤ -1.0 (Req 6 AC 6).
10. Validate `initial_capital` is positive finite (Req 6 AC 5).
11. Validate `daily_equity[0]` positive finite when used as implicit `initial_capital` (AC 17).
12. All-empty check last (AC 16).

#### Resampling Methods

Each returns a 1-D `NDArray[np.float64]` of the same length as input.

```python
def _resample_permutation(self, data: NDArray, rng: np.random.Generator) -> NDArray:
    """Req 2: uniform random permutation without replacement."""
    return rng.permutation(data)

def _resample_bootstrap(self, data: NDArray, rng: np.random.Generator) -> NDArray:
    """Req 3: sampling with replacement."""
    return rng.choice(data, size=len(data), replace=True)

def _resample_block_bootstrap(
    self, data: NDArray, rng: np.random.Generator, block_size: int,
) -> NDArray:
    """Req 4: circular block extraction with replacement."""
    n = len(data)
    result_parts: list[NDArray] = []
    accumulated = 0
    while accumulated < n:
        start = rng.integers(0, n)
        needed = min(block_size, n - accumulated)
        indices = np.arange(start, start + needed) % n
        result_parts.append(data[indices])
        accumulated += needed
    return np.concatenate(result_parts)

def _resample_parametric(
    self, data: NDArray, rng: np.random.Generator, distribution: str,
) -> NDArray:
    """Req 5: fit distribution, sample synthetic sequence."""
    n = len(data)
    if distribution == "normal":
        mu = float(np.mean(data))
        sigma = float(np.std(data, ddof=1))
        if sigma == 0.0:
            logger.warning(...)
            return np.full(n, mu, dtype=np.float64)
        return rng.normal(mu, sigma, size=n).astype(np.float64)
    elif distribution == "student_t":
        try:
            from scipy.stats import t as t_dist  # lazy import
        except ImportError:
            raise ImportError(
                "scipy is required for parametric simulation with Student-t. "
                "Install via `uv add scipy`."
            )
        df, loc, scale = t_dist.fit(data)
        return t_dist.rvs(df, loc=loc, scale=scale, size=n, random_state=rng).astype(np.float64)
```

**Validates**: Req 2–5.

#### `_reconstruct_equity(shuffled, initial_capital, equity_mode)` → `NDArray`

```python
def _reconstruct_equity(
    self, shuffled: NDArray, initial_capital: float, equity_mode: str,
) -> NDArray:
    """Build cumulative equity curve from reshuffled data.

    Returns array of length len(shuffled) + 1 (includes initial capital point).
    """
    if equity_mode == "additive":
        equity = np.empty(len(shuffled) + 1, dtype=np.float64)
        equity[0] = initial_capital
        np.cumsum(shuffled, out=equity[1:])
        equity[1:] += initial_capital
        return equity
    else:  # multiplicative
        equity = np.empty(len(shuffled) + 1, dtype=np.float64)
        equity[0] = initial_capital
        np.cumprod(1.0 + shuffled, out=equity[1:])
        equity[1:] *= initial_capital
        return equity
```

**Validates**: Req 6 AC 2–3, 7.

#### `_compute_iteration_metrics(equity, pnls, bars_per_year, input_mode)` → `dict[str, float]`

Calls 8 metric functions directly from `METRIC_REGISTRY` — **NOT** `MetricsCalculator.compute_all()`. This is the performance-critical design decision (D2).

```python
def _compute_iteration_metrics(
    self,
    equity: NDArray[np.float64],
    pnls: NDArray[np.float64] | None,
    bars_per_year: float,
    input_mode: str,
) -> dict[str, float]:
    metrics_to_compute = _MC_METRICS_TRADE if input_mode == "trades" else _MC_METRICS_DAILY
    results: dict[str, float] = {}
    for name in metrics_to_compute:
        fn = METRIC_REGISTRY[name]
        raw = fn(equity, pnls)
        # Apply bar-size-aware annualization for time-scaled metrics
        if name in ("sharpe", "sortino", "calmar") and np.isfinite(raw):
            # Registry functions assume 252 bars/year (daily).
            # Scale: result * sqrt(bars_per_year) / sqrt(252) for Sharpe/Sortino,
            # or result * (bars_per_year / 252) / ... for Calmar.
            # More precisely, re-derive from the equity curve directly:
            raw = self._annualize_metric(name, equity, pnls, bars_per_year)
        results[name] = raw
    return results
```

The `_annualize_metric()` helper computes Sharpe/Sortino/Calmar with the correct `bars_per_year` factor:

```python
def _annualize_metric(
    self, name: str, equity: NDArray, pnls: NDArray | None, bars_per_year: float,
) -> float:
    if len(equity) < 2:
        return float("nan")
    returns = np.diff(equity) / equity[:-1]
    mean_r = float(np.mean(returns))
    if name == "sharpe":
        std = float(np.std(returns, ddof=1)) if len(returns) >= 2 else float("nan")
        if std == 0.0 or np.isnan(std):
            return float("nan")
        return mean_r / std * np.sqrt(bars_per_year)
    elif name == "sortino":
        downside = returns[returns < 0]
        if len(downside) < 2:
            return float("nan")
        ds_std = float(np.std(downside, ddof=1))
        if ds_std == 0.0 or np.isnan(ds_std):
            return float("nan")
        return mean_r / ds_std * np.sqrt(bars_per_year)
    elif name == "calmar":
        dd = float(np.min((equity - np.maximum.accumulate(equity)) / np.maximum.accumulate(equity)))
        if dd == 0.0:
            return float("nan")
        total_ret = (equity[-1] - equity[0]) / equity[0]
        n_periods = len(equity) - 1
        ann_ret = total_ret * (bars_per_year / n_periods)
        return ann_ret / abs(dd)
    return float("nan")
```

**Validates**: Req 7 AC 3, Req 9 AC 5, NFR-8.

#### `_compute_max_drawdown_from_peak(equity)` → `float`

Single-pass running-peak computation for ruin analysis (Req 8 AC 3):

```python
def _compute_max_drawdown_from_peak(self, equity: NDArray[np.float64]) -> float:
    peak = np.maximum.accumulate(equity)
    with np.errstate(divide="ignore", invalid="ignore"):
        dd_pct = np.where(peak > 0, (peak - equity) / peak * 100.0, 0.0)
    return float(np.max(dd_pct))
```

Returns percentage (0–100+), not fraction. This differs from `METRIC_REGISTRY["max_drawdown"]` which returns a negative fraction.

**Validates**: Req 8 AC 3.

### Chunked Mode Algorithm (NFR-7)

When `n_iterations × (n_data_points + 1) × 8 > _CHUNK_MEMORY_LIMIT`:

```
chunk_size = max(1, floor(_CHUNK_MEMORY_LIMIT / ((n_data_points + 1) * 8)))
n_chunks = ceil(n_iterations / chunk_size)

# Pre-allocate per-iteration 1-D arrays for metrics and max drawdown
metric_arrays: dict[str, NDArray]  # shape (n_iterations,) per metric
max_dd_array: NDArray              # shape (n_iterations,)
final_equity_array: NDArray        # shape (n_iterations,)

# Track sampled equity curves for fan chart
sampled_curves: list[NDArray]      # at most _MAX_SAMPLED_CURVES

for chunk_idx in range(n_chunks):
    chunk_start = chunk_idx * chunk_size
    chunk_end = min(chunk_start + chunk_size, n_iterations)
    actual_chunk = chunk_end - chunk_start

    # Pre-allocate chunk equity matrix: (actual_chunk, n_data_points + 1)
    equity_chunk = np.empty((actual_chunk, n_data_points + 1), dtype=np.float64)

    for i in range(actual_chunk):
        global_idx = chunk_start + i
        shuffled = resample(data_pool, rng)  # method dispatch
        equity_chunk[i] = reconstruct_equity(shuffled, initial_capital, equity_mode)
        metrics = compute_iteration_metrics(equity_chunk[i], shuffled_pnls, ...)
        for name, val in metrics.items():
            metric_arrays[name][global_idx] = val
        max_dd_array[global_idx] = compute_max_drawdown_from_peak(equity_chunk[i])
        final_equity_array[global_idx] = equity_chunk[i, -1]

    # Sample curves from this chunk using selected method
    sampled_curves.extend(sample_curves(equity_chunk, ...))

# After all chunks: aggregate percentiles, ruin, drawdown dist from 1-D arrays
```

**Validates**: NFR-7 AC 1–2, NFR-2.

### Equity Curve Sampling Strategies (D4)

Two methods for selecting which equity curves to keep for fan chart rendering when in chunked mode:

#### Stride Sampling (Default)

```python
def _sample_curves_stride(self, equity_matrix: NDArray, max_curves: int) -> NDArray:
    """Select every Nth curve. Deterministic."""
    n = equity_matrix.shape[0]
    if n <= max_curves:
        return equity_matrix.copy()
    stride = max(1, n // max_curves)
    indices = np.arange(0, n, stride)[:max_curves]
    return equity_matrix[indices]
```

#### Reservoir Sampling (Vitter's Algorithm R)

```python
def _sample_curves_reservoir(
    self, equity_matrix: NDArray, max_curves: int, rng: np.random.Generator,
) -> NDArray:
    """Unbiased uniform sampling. Non-deterministic on chunk boundaries."""
    n = equity_matrix.shape[0]
    if n <= max_curves:
        return equity_matrix.copy()
    reservoir = equity_matrix[:max_curves].copy()
    for i in range(max_curves, n):
        j = rng.integers(0, i + 1)
        if j < max_curves:
            reservoir[j] = equity_matrix[i]
    return reservoir
```

When NOT in chunked mode, all equity curves are available — no sampling needed.

**Validates**: D4 decision.

### `_regenerate_trade_data()` Module-Level Helper (Req 16)

```python
def _regenerate_trade_data(
    strategy_name: str,
    system_config: SystemConfig,
    parquet_store: ParquetStore,
    registry_db_path: Path,
    implementations_dir: Path = Path("src/strategy/implementations"),
) -> tuple[NDArray[np.float64], NDArray[np.float64] | None, NDArray[np.float64] | None, str]:
    """Regenerate trade data from registry parameters.

    Returns (equity_curve, trade_pnls, trade_records, bar_size).
    """
```

**Flow** (mirrors `StressTestRunner._load_strategy_params()` + `_execute_simulation()`):

1. Validate `strategy_name` against `_STRATEGY_NAME_PATTERN` (Req 16 AC 2).
2. Open `registry_db_path`, query `strategies` table for `optimized_parameters`, `metrics_json`, `source_hash` (Req 16 AC 1).
3. If not found → raise `MonteCarloError` with available strategy names (Req 16 AC 3).
4. Parse `optimized_parameters` JSON → `dict[str, float]`.
5. Extract `bar_size` from `metrics_json` (fallback `"5 mins"` with WARNING per Req 16 AC 5).
6. Resolve strategy class file: `implementations_dir / f"{strategy_name}.py"`.
7. Call `load_strategy_class(module_path)` → strategy class.
8. Extract `parameter_space` from class (same pattern as `StressTestRunner._execute_simulation()`).
9. Load price data from `ParquetStore.read(symbol, sec_type, bar_size)`.
10. Construct `VectorbtAdapter` with `system_config.backtest` commission/slippage.
11. Execute single-pass backtest: `adapter.execute_vectorized(price_data, [parameters], ...)`.
12. If zero trades → raise `MonteCarloError` (Req 16 AC 4).
13. Return `(equity_curve_1d, trade_pnls_1d, trade_records_1d, bar_size)`.

**Validates**: Req 16 AC 1–6.

---

## Data Models

### Database Schema — `monte_carlo_results` Table

```sql
CREATE TABLE IF NOT EXISTS monte_carlo_results (
    run_id TEXT PRIMARY KEY,
    strategy_name TEXT NOT NULL,
    method TEXT NOT NULL,
    equity_mode TEXT NOT NULL,
    input_mode TEXT NOT NULL,
    n_iterations INTEGER NOT NULL,
    n_trades INTEGER NOT NULL,
    initial_capital REAL NOT NULL,
    percentile_config TEXT NOT NULL,
    ruin_thresholds_config TEXT NOT NULL,
    percentile_results TEXT NOT NULL,
    ruin_probabilities TEXT NOT NULL,
    drawdown_distribution TEXT NOT NULL,
    original_metrics TEXT NOT NULL,
    summary_stats TEXT NOT NULL,
    bar_size TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mc_strategy ON monte_carlo_results(strategy_name);
```

All TEXT columns storing JSON use `json.dumps()` for serialization. All dynamic values use `?` parameterized queries. No string formatting.

**Validates**: Req 10 AC 1–6.

### Configuration Schema

No new `config.yaml` keys. MC is configured entirely via CLI arguments and programmatic parameters. The `_regenerate_trade_data()` helper reads existing `system_config.backtest` for commission/slippage. No changes to `SystemConfig`.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

**Reflection — Redundancy Analysis**

Before finalizing properties, redundancy analysis was performed:
- Properties for "permutation preserves values" and "permutation preserves sum" are NOT redundant: preserving individual values (sorted equality) is stronger than preserving sum. However, since sorted equality implies sum preservation, the sum property (2.4) is subsumed by the values property (2.1). **Remove the sum-only property; keep the stronger sorted-equality property** which also proves the sum invariant.
- "Bootstrap elements from original pool" and "bootstrap length equals input length" can be combined into a single property.
- "Block bootstrap length equals input length" and "block bootstrap elements from pool" can be combined into a single property.
- Daily equity mode metric exclusion (1.15) and percentile accuracy (7.2) are independent — both kept.
- DrawdownDistribution NaN→None and MonteCarloResult round-trip cover different aspects — both kept.

### Property 1: Permutation preserves exact trade values

*For any* 1-D float64 array of trade PnL values and any random seed, running the permutation method SHALL produce an iteration array that, when sorted, is identical to the sorted original array.

**Validates: Requirements 2.1, 2.4**

### Property 2: Deterministic seeding produces identical results

*For any* valid set of MC inputs (trade data or daily equity) and any fixed random seed, two consecutive calls to `run()` with identical arguments SHALL produce `MonteCarloResult` instances with equal `percentile_results`, `ruin_probabilities`, and `summary_stats`.

**Validates: Requirements 2.2, 3.2, NFR-6**

### Property 3: Bootstrap produces valid resampled sequences

*For any* 1-D float64 array of trade PnL values, running the bootstrap method SHALL produce iteration arrays where (a) the length equals the original array length, and (b) every element in the resampled array exists in the original array.

**Validates: Requirements 3.1, 3.5**

### Property 4: Block bootstrap produces correct-length sequences with valid elements

*For any* 1-D float64 array of at least 5 trades and any `block_size` ≥ 2, running the block bootstrap method SHALL produce iteration arrays where (a) the length equals exactly `n_trades`, and (b) every element exists in the original array.

**Validates: Requirements 4.1, 4.3, 4.4**

### Property 5: Additive equity reconstruction identity

*For any* 1-D float64 PnL array and positive initial capital, the additive equity curve SHALL satisfy `equity[i+1] == initial_capital + sum(pnls[0:i+1])` for all valid indices i.

**Validates: Requirements 6.2, 6.7**

### Property 6: Multiplicative equity reconstruction identity

*For any* 1-D float64 return percentage array where all values are strictly greater than -1.0, and any positive initial capital, the multiplicative equity curve SHALL satisfy `equity[i+1] == initial_capital * product(1 + returns[0:i+1])` for all valid indices i.

**Validates: Requirements 6.3, 6.7**

### Property 7: 50th percentile equals median

*For any* completed MC simulation with at least 10 iterations, the 50th percentile value for each metric in `percentile_results` SHALL equal `np.median()` of the per-iteration values for that metric (within floating-point tolerance of 1e-10).

**Validates: Requirements 7.1, 7.3**

### Property 8: Ruin probability correctness for all-positive trades

*For any* trade PnL array where all values are strictly positive and any initial capital > 0, the ruin probability for every threshold SHALL be exactly 0.0, because the equity curve is monotonically increasing and no drawdown occurs.

**Validates: Requirements 8.3, 8.4**

### Property 9: Daily equity mode excludes trade-level metrics

*For any* valid daily equity series, the `percentile_results` dict in the returned `MonteCarloResult` SHALL NOT contain keys `"win_rate"`, `"profit_factor"`, or `"num_trades"`.

**Validates: Requirements 1.15, 7.3**

### Property 10: MonteCarloResult JSON round-trip

*For any* valid `MonteCarloResult` instance, `MonteCarloResult.model_validate_json(result.model_dump_json())` SHALL produce a model instance that is equal to the original.

**Validates: Requirements 15.4**

### Property 11: NaN-to-None conversion in DrawdownDistribution

*For any* `DrawdownDistribution` constructed with `float('nan')` or `float('inf')` values, all seven numeric fields SHALL be `None` after construction.

**Validates: Requirements 15.3**

### Property 12: Non-finite PnL values are rejected

*For any* 1-D float64 array containing at least one NaN or ±Inf value, `MonteCarloSimulator.run()` SHALL raise `ValueError` reporting the count of non-finite entries.

**Validates: Requirements 1.8, 1.13**

---

## Error Handling

### Error Handling Matrix

| Error Condition | Exception Type | Recovery | Log Level | Req |
|---|---|---|---|---|
| Invalid strategy name pattern | `MonteCarloError` | Fail-fast, no DB access | ERROR | 16.2 |
| Strategy not found in registry | `MonteCarloError` | Fail-fast with available names | ERROR | 16.3 |
| Trade data regeneration failure | `MonteCarloError` | Fail-fast with remediation hint | ERROR | 16.4 |
| Invalid method string | `ValueError` | Fail-fast | — | 2.1, 3.1, 4.1, 5.1 |
| Invalid equity_mode string | `ValueError` | Fail-fast | — | 6.1 |
| Invalid distribution string | `ValueError` | Fail-fast with valid options | — | 5.4 |
| Trade count < 5 | `ValueError` | Fail-fast with actual count | — | 1.5 |
| Daily equity < 6 values | `ValueError` | Fail-fast with actual count | — | 1.12 |
| `daily_equity[0]` not positive finite | `ValueError` | Fail-fast | — | 1.17 |
| Non-finite values in input | `ValueError` | Fail-fast with count | — | 1.8, 1.13 |
| Multiplicative without `return_pct` | `ValueError` | Fail-fast | — | 6.4 |
| `return_pct` ≤ -1.0 | `ValueError` | Fail-fast | — | 6.6 |
| n_iterations outside [10, 1M] | `ValueError` | Fail-fast | — | 9.1 |
| initial_capital not positive finite | `ValueError` | Fail-fast | — | 6.5 |
| Percentiles outside (0, 100) or empty | `ValueError` | Fail-fast | — | 7.2 |
| Ruin thresholds ≤ 0 or > 100 | `ValueError` | Fail-fast | — | 8.2 |
| Ruin thresholds > 100 entries | `ValueError` | Fail-fast | — | 8.2 |
| block_size < 2 | `ValueError` | Fail-fast | — | 4.2 |
| block_size > n_trades | Clamp + WARNING | Continue | WARNING | 4.2 |
| show_best_worst > n_iterations/2 | Clamp + WARNING | Continue | WARNING | 11.2 |
| Both trade and daily equity provided | Continue in trade mode + WARNING | Continue | WARNING | 1.11 |
| scipy not installed for student_t | `ImportError` | Fail-fast with install hint | — | 5.5 |
| TRADE_RECORD_DTYPE mismatch | `TypeError` | Fail-fast with expected/actual dtype | — | 1.6 |
| PnL mismatch between arrays > 1e-10 | Prefer `trade_records["pnl"]` + WARNING | Continue | WARNING | 1.2 |
| Length mismatch trade_pnls vs records | `ValueError` | Fail-fast with both lengths | — | 1.2 |
| Zero-variance PnL (parametric) | All samples = constant + WARNING | Continue | WARNING | 5.3 |
| MetricsCalculator exception per-iter | Skip iteration + WARNING | Continue; abort if >10% fail | WARNING | 9.6 |
| SQLite write failure | Return with `persisted=False` | Continue | ERROR | 10.5 |
| plotly/kaleido unavailable | Skip charts | Continue | WARNING | 11.6 |
| write_image() failure | Skip PNG only | Continue | WARNING | 11.6 |
| File I/O error on report | Skip report | Continue | WARNING | 12.1 |
| Timing warning (>50k iters) | Log estimated time | Continue | WARNING | 9.2 |
| Memory warning (>50k iters) | Log memory implications | Continue | WARNING | NFR-2 |
| Chunked mode activated | Log chunk size and count | Continue | INFO | NFR-7 |

---

## Testing Strategy

### Property-Based Testing (Hypothesis)

MC is well-suited for property-based testing. The core logic is pure computation on NumPy arrays with clear mathematical invariants.

**Library**: `hypothesis` (already a project dependency)

**Configuration**: Minimum 100 iterations per property test (`@settings(max_examples=100)`)

**Tag format**: `# Feature: monte-carlo-simulation, Property N: <property text>`

Each of the 12 correctness properties above becomes a single property-based test.

### Unit Tests (Example-Based)

| Test | Validates |
|---|---|
| Both inputs None → ValueError | Req 1 AC 4, E1 |
| 4 trades → ValueError, 5 trades → success | Req 1 AC 5 |
| daily_equity length 5 → ValueError, length 6 → success | Req 1 AC 12 |
| Multiplicative without trade_records → ValueError | Req 6 AC 4 |
| All trades identical PnL → collapsed CI | E1 |
| show_best_worst=0 → no overlay | Req 11 AC 2 |
| Frozen model → mutation raises error | Req 15 AC 1 |
| Parametric with scipy mock fail → ImportError | Req 5 AC 5 |
| SQLite read-only path → persisted=False | Req 10 AC 5 |
| plotly mock unavailable → empty chart_paths | Req 11 AC 6 |
| Strategy name with SQL injection chars → ValueError | E13 |
| Daily equity with first value = 0 → ValueError | E21 |
| Ruin thresholds > 100 entries → ValueError | E14 |
| bar_size not in VALID_BAR_SIZES → ValueError (CLI) | Req 13 AC 7 |
| n_iterations outside range → ValueError | Req 9 AC 1 |
| Bootstrap method is default when not specified | AC-17 |
| Parameterized SQL (inspect all SQL strings for `?`) | AC-18 |

### Integration Tests

| Test | Validates |
|---|---|
| Full CLI flow: `_cmd_monte_carlo` with fixture trade data → result + files | AC-1 |
| Trade data regeneration via registry → valid arrays → MC completes | AC-19 |
| Chunked mode (n_iterations=100000, n_trades=100) → correct results | AC-20 |

### Test Directory

Tests go in `tests/unit/backtest/test_monte_carlo.py` and `tests/integration/backtest_pipeline/test_monte_carlo_integration.py`.

---

## Chart Generation (Req 11)

### Equity Fan Chart

```python
def _generate_equity_fan_chart(
    self,
    result: MonteCarloResult,
    sampled_curves: NDArray,
    original_equity: NDArray,
    best_worst_curves: tuple[NDArray, NDArray] | None,
    output_dir: Path,
) -> list[str]:
```

Layers (back to front):
1. Individual iteration curves: semi-transparent lines (opacity ≤ 0.05, width ≤ 1px), capped at 200 (Req 11 AC 8).
2. Percentile band regions: shaded fills between symmetric pairs (5th/95th, 25th/75th).
3. Median line: 50th percentile.
4. Best N curves: green-shaded lines (opacity ≥ 0.6, width ≥ 1.5px, labelled "Best N").
5. Worst N curves: red-shaded lines (opacity ≥ 0.6, width ≥ 1.5px, labelled "Worst N").
6. Original curve: solid line, opacity ≥ 0.9, width ≥ 2px, distinct colour, labelled "Original".

**Validates**: Req 11 AC 1–2, 8, Req 17 AC 3.

### Drawdown Distribution Histogram

Histogram of per-iteration max drawdown values with vertical lines for each ruin threshold.

**Validates**: Req 11 AC 1.

### Output

Files saved to `research/reports/{strategy_name}/monte_carlo/`:
- `mc_equity_fan_{strategy_name}.html` + `.png` (1200×700)
- `mc_drawdown_dist_{strategy_name}.html` + `.png` (1200×700)

Lazy imports: `plotly.graph_objects`, `plotly.io`. If unavailable → WARNING, skip. If `write_image()` fails (kaleido) → WARNING, skip PNG only, HTML still attempted.

**Validates**: Req 11 AC 3–7.

---

## Markdown Report Template (Req 12)

```markdown
### Monte Carlo Simulation Summary

| Parameter | Value |
|---|---|
| Method | {method} |
| Iterations | {n_iterations} |
| Equity Mode | {equity_mode} |
| Input Mode | {input_mode} |
| Initial Capital | ${initial_capital:,.2f} |
| Data Points | {n_trades} |

### Confidence Intervals

| Metric | Original | {p1}th | {p2}th | {p3}th | {p4}th | {p5}th |
|---|---|---|---|---|---|---|
| Total Return | {orig_total_return} | ... | ... | ... | ... | ... |
| Max Drawdown | {orig_max_drawdown} | ... | ... | ... | ... | ... |
| Sharpe Ratio | ... | ... | ... | ... | ... | ... |
| Sortino Ratio | ... | ... | ... | ... | ... | ... |
| Calmar Ratio | ... | ... | ... | ... | ... | ... |
| Win Rate | ... | ... | ... | ... | ... | ... |
| Profit Factor | ... | ... | ... | ... | ... | ... |

### Risk of Ruin

| Threshold | Probability |
|---|---|
| {threshold_1}% drawdown | {probability_1}% |
| ... | ... |

### Drawdown Distribution

| Statistic | Value |
|---|---|
| Mean | {mean}% |
| Std Dev | {std}% |
| Median | {median}% |
| 25th Percentile | {iqr_low}% |
| 75th Percentile | {iqr_high}% |
| Minimum | {min_dd}% |
| Maximum | {max_dd}% |

![Equity Fan](mc_equity_fan_{strategy_name}.png)

![Drawdown Distribution](mc_drawdown_dist_{strategy_name}.png)
```

Formatting: ratios to 4 decimal places, percentages to 2 decimal places with `%`, monetary values to 2 decimal places, NaN → "N/A". Headings start at H3 (`###`), max H5.

When PNG unavailable: omit image links, add note "Chart images unavailable (headless renderer not installed)."

**Validates**: Req 12 AC 1–8, Req 17 AC 1–2.

---

## Forward-Compatibility Check (§9a)

| Later Feature | Dependency on 9.3 | How This Design Accommodates |
|---|---|---|
| **6.2 (Dashboard)** | Will query `monte_carlo_results` table and serve chart HTML files | `monte_carlo_results` has indexed `strategy_name` column. Chart HTML files at predictable paths under `research/reports/`. Schema is fully self-contained (no foreign key constraints beyond convention). |
| **7.1 (AI Generation)** | Agent invokes `MonteCarloSimulator.run()` programmatically | `run()` accepts raw arrays, returns `MonteCarloResult` Pydantic model, raises exceptions on failure (Req 14 AC 2–3). No stdout, no sys.exit(), no interactive prompts. |
| **9.7 (Portfolio Simulator)** | May produce trade data MC consumes | MC accepts generic `trade_pnls` and `trade_records` arrays. Portfolio Simulator output → MC input is array-level compatibility — no coupling. |
| **3.8 (ResearchPipeline)** | `run_monte_carlo()` method could be added | MC has a clean programmatic API. Pipeline can call `MonteCarloSimulator.run()` and `_regenerate_trade_data()` without changes to MC. |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture does not preclude scaling)
- Maximum concurrent strategies: 10
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). `pathlib.Path` throughout.
- [x] All paths use `pathlib.Path`
- [x] SQLite for all persistence
- [x] YAML for configuration (no new config keys)
- [x] asyncio for concurrency — N/A (single-threaded research path)
- [x] Single-process architecture
- [x] Direct Python imports
- [x] File-based logging via `logging.getLogger(__name__)`
- [x] Telegram for notifications — N/A (research-only)
- [x] Headless-capable — no `fig.show()`, no GUI

### Complexity Budget
- [x] No abstract factory patterns — direct if/elif dispatch for methods
- [x] No plugin discovery — four methods hardcoded
- [x] No generic middleware chains
- [x] No event bus abstractions
- [x] No ORM — raw SQLite with parameterized queries
- [x] No multi-broker abstractions

---

## Thread Boundary Compliance

N/A — MC is a research-only feature, runs in the `research.py` CLI process. Single-threaded execution, no asyncio, no janus. No thread boundary concerns apply.

---

## Timeline & Data Integrity Checklist

All items N/A for this feature — MC operates on post-backtest trade results, not raw market data or live feeds.

| Check | Status | Justification |
|---|---|---|
| Closed Bars Only | N/A | MC does not consume bars; operates on trade arrays |
| 1-Minute Atomic Baseline | N/A | No bar aggregation |
| UTC Normalization | N/A | No timestamp processing |
| Contiguous Index | N/A | No DataFrame index |
| Parquet Filename Metadata | N/A | No Parquet writes |
| Cross-Timeframe Verification | N/A | No timeframe aggregation |
| Staleness Guard | N/A | No live data |

## Risk & Execution Safety Checklist

All items N/A — MC is research-only, no live orders, no risk gates.

| Check | Status | Justification |
|---|---|---|
| Janus Inbound / Direct Outbound | N/A | No live connection |
| 3-Policy Order Lifecycle | N/A | No orders |
| GTC Bracket Children | N/A | No orders |
| 10-Gate Risk Matrix | N/A | No orders |
| Signal Freshness Windows | N/A | No signals |
| No-Fly Zone | N/A | No orders |
| Daily Strategy Wake | N/A | No strategy dispatch |
| Write-Ahead Order Audit | N/A | No orders |
| PermId Tracking | N/A | No orders |
| Decimal Money Path | N/A | Research-only, float64 acceptable per tech_constraints.md §1 |

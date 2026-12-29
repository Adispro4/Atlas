# Design Document — Vectorbt Screener & Parameter Sweep (Feature 3.1)

## Overview

The Vectorbt Screener & Parameter Sweep engine is a research-only backtesting component that screens trading strategies across multiple symbols and parameter combinations using vectorbt's vectorized simulation capabilities. It reads historical OHLCV data from the Parquet store, constructs multi-dimensional parameter grids from declarative range definitions, executes vectorized backtests with realistic transaction friction, computes institutional-grade metrics, ranks candidates via weighted multi-criteria scoring, validates top-N candidates on out-of-sample data, and serializes results to structured JSON.

The engine is invoked exclusively through the `research.py` CLI (`sweep` subcommand) and never loaded in the live execution environment. All vectorbt imports are deferred (function-scope only) to maintain live environment isolation. A pure NumPy fallback path provides exact mathematical parity when numba JIT is unavailable.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|--------------|-----------|-------------------|--------|
| `src/data/historical/parquet_store.py` | OHLCV DataFrames | Direct method call (`ParquetStore.read()`) | `pd.DataFrame` with UTC DatetimeIndex, float64 columns |
| `src/core/config.py` | `SystemConfig` (backtest section) | `load_and_validate_config()` at startup | Frozen Pydantic model |
| `src/strategy/base.py` | `BaseStrategy` subclass with `parameter_space` attribute | Dynamic import + class attribute inspection | Python class |
| `src/strategy/validation_gate.py` | `ValidationResult` | Direct call to `validate_strategy_module()` | Dataclass |
| `src/strategy/validation_gate.py` | Determinism verification | Direct call to `verify_strategy_determinism()` | bool (pass/fail) |
| `src/indicators/core.py` | Indicator functions (sma, ema, rsi, etc.) | Direct import | Pure functions: `np.ndarray → np.ndarray` |
| `src/indicators/adapter.py` | `DataFrameAdapter.extract()` | Static method call | `pd.DataFrame → np.ndarray` (float64) |
| `research/sweep_config.yaml` | Sweep-specific settings | `yaml.safe_load()` + Pydantic validation | YAML → frozen Pydantic model |
| `src/data/historical/download_service.py` | StandaloneDownloadService | Direct construction in CLI pre-hook (optional, gated by --auto-download) | Synchronous blocking download |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|--------------|-----------|-------------------|--------|
| `research/optimized_params/` | Optimized parameter JSON files | File write via `pathlib.Path` | JSON (Performance_Profile schema) |
| Future: `src/backtest/zipline_portfolio_engine.py` (Feature 3.3) | Top parameters for portfolio simulation | JSON file read (interim handoff) | Same JSON schema |
| Future: Strategy Registry DB (Feature 3.3) | Backtest metrics for drift baseline | SQLite INSERT (migration from JSON) | Registry schema |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|-------------|-----------|---------------|---------|
| Filesystem | `research/optimized_params/{strategy}_{sec_type}/{bar_size}/{symbol}.json` | CREATE/OVERWRITE | Sweep completion per symbol |
| None | No database mutations | — | This feature is stateless; reads config + data, writes JSON only |

---

## Architecture

### Module Structure

```
src/backtest/
├── __init__.py              # Public API: __all__ exports
├── vectorbt_screener.py     # SweepEngine + VectorbtAdapter
├── metrics.py               # METRIC_REGISTRY + individual metric functions
├── parameter_sweep.py       # ParameterSpace, ParamRange, RankingEngine, SignalRule types, IndicatorDef
├── _numpy_fallback.py       # Pure NumPy portfolio simulator (exact parity fallback)
└── _types.py                # Internal type aliases (not exported)
```

### Component Diagram

```mermaid
graph TD
    CLI["research.py sweep subcommand"]
    VG["ValidationGate"]
    SE["SweepEngine"]
    VA["VectorbtAdapter"]
    NF["NumPy Fallback"]
    PS["ParameterSpace"]
    RE["RankingEngine"]
    MC["METRIC_REGISTRY"]
    PQ["ParquetStore"]
    IC["indicators/core"]
    CFG["SystemConfig + SweepConfig"]
    OUT["JSON Output"]

    CLI --> CFG
    CLI --> VG
    CLI --> SE
    SE --> PS
    SE --> VA
    SE --> RE
    SE --> MC
    SE --> PQ
    SE --> OUT
    VA --> IC
    VA --> NF
    VA -.->|"vectorbt available"| VBT["vbt.Portfolio"]
    VA -.->|"numba unavailable"| NF
    PS --> CFG
    RE --> MC
```

### Execution Flow

```mermaid
sequenceDiagram
    participant CLI as research.py
    participant SE as SweepEngine
    participant VG as ValidationGate
    participant PS as ParameterSpace
    participant PQ as ParquetStore
    participant VA as VectorbtAdapter
    participant RE as RankingEngine
    participant FS as Filesystem

    CLI->>SE: run_sweep(strategy_name, symbols, bar_size, sec_type)
    SE->>VG: validate_strategy_module(strategy_path)
    VG-->>SE: ValidationResult (must be valid)
    SE->>PS: build_grid(strategy.parameter_space)
    PS-->>SE: parameter_grid (Cartesian product)
    SE->>PQ: read(symbol, sec_type, bar_size) for each symbol
    PQ-->>SE: OHLCV DataFrames
    SE->>SE: split IS/OOS (temporal, configurable ratio)
    SE->>VA: execute_sweep(is_data, param_grid, indicators, rules)
    VA-->>SE: equity_curves + trade_records
    SE->>RE: rank(metrics, weights, polarity)
    RE-->>SE: ranked_candidates (top-N)
    SE->>VA: execute_sweep(oos_data, top_n_params)
    VA-->>SE: oos_metrics
    SE->>FS: write JSON (per symbol)
```

---

## Components and Interfaces

### Signal Rule Type System

```python
# src/backtest/parameter_sweep.py

from pydantic import BaseModel, Field
from typing import Literal


class SignalRule(BaseModel):
    """Base for all declarative signal rules. JSON-serializable, immutable."""
    model_config = {"frozen": True}
    rule_type: str


class CrossAbove(SignalRule):
    """Fires when indicator_a crosses above indicator_b."""
    rule_type: Literal["cross_above"] = "cross_above"
    indicator_a: str  # output_name from IndicatorDef
    indicator_b: str


class CrossBelow(SignalRule):
    """Fires when indicator_a crosses below indicator_b."""
    rule_type: Literal["cross_below"] = "cross_below"
    indicator_a: str
    indicator_b: str


class ThresholdAbove(SignalRule):
    """Fires when indicator exceeds a threshold (parameterized)."""
    rule_type: Literal["threshold_above"] = "threshold_above"
    indicator: str
    threshold_param: str  # references a ParameterSpace field name


class ThresholdBelow(SignalRule):
    """Fires when indicator drops below a threshold (parameterized)."""
    rule_type: Literal["threshold_below"] = "threshold_below"
    indicator: str
    threshold_param: str


class TimeInBars(SignalRule):
    """Fires after N bars in a position (time-based exit)."""
    rule_type: Literal["time_in_bars"] = "time_in_bars"
    bar_count_param: str  # references a ParameterSpace field name
```

### Indicator Declaration

```python
class IndicatorDef(BaseModel):
    """Declares one indicator computation for the vectorized sweep."""
    model_config = {"frozen": True}
    func: str           # function name in src/indicators/core (e.g., "sma")
    input_col: str      # OHLCV column (e.g., "close", "high")
    param_key: str      # references ParameterSpace field for the period/param
    output_name: str    # label for computed output (used in SignalRules)
    secondary_inputs: dict[str, str] = Field(default_factory=dict)
```

### ParameterSpace and ParamRange

```python
class ParamRange(BaseModel):
    """Single parameter range: (start, stop, step). Immutable."""
    model_config = {"frozen": True}
    start: float
    stop: float
    step: float = Field(ge=0.0)  # 0 = single value mode

    @model_validator(mode="after")
    def _validate_range(self) -> "ParamRange":
        if self.step > 0 and self.start > self.stop:
            raise ValueError(
                f"start ({self.start}) must be <= stop ({self.stop}) "
                f"when step ({self.step}) is positive"
            )
        return self

    def generate_values(self) -> list[float]:
        """Generate discrete parameter values from this range."""
        if self.step == 0:
            return [self.start]
        n_steps = int(round((self.stop - self.start) / self.step))
        return [self.start + i * self.step for i in range(n_steps + 1)]


class ParameterSpace(BaseModel):
    """Strategy parameter space definition. Lives as class attribute on strategy."""
    model_config = {"frozen": True}
    parameters: dict[str, ParamRange]
    indicators: list[IndicatorDef]
    entry_rule: SignalRule
    exit_rule: SignalRule

    def grid_cardinality(self) -> int:
        """Compute total Cartesian product size."""
        cardinality = 1
        for param_range in self.parameters.values():
            cardinality *= len(param_range.generate_values())
        return cardinality
```

### SweepConfig (Research-Isolated Configuration)

```python
# src/backtest/parameter_sweep.py

class MetricWeights(BaseModel):
    """Configurable metric weights for ranking."""
    model_config = {"frozen": True}
    sharpe: float = 0.30
    sortino: float = 0.20
    max_drawdown: float = 0.20
    calmar: float = 0.10
    win_rate: float = 0.10
    profit_factor: float = 0.10

    @model_validator(mode="after")
    def _validate_positive_sum(self) -> "MetricWeights":
        total = (self.sharpe + self.sortino + self.max_drawdown +
                 self.calmar + self.win_rate + self.profit_factor)
        if total <= 0:
            raise ValueError(f"Metric weights must sum to a positive value, got {total}")
        return self


class PolarityConfig(BaseModel):
    """Polarity direction: 'positive' means higher is better."""
    model_config = {"frozen": True}
    sharpe: Literal["positive", "negative"] = "positive"
    sortino: Literal["positive", "negative"] = "positive"
    max_drawdown: Literal["positive", "negative"] = "negative"
    calmar: Literal["positive", "negative"] = "positive"
    win_rate: Literal["positive", "negative"] = "positive"
    profit_factor: Literal["positive", "negative"] = "positive"


class PruningConfig(BaseModel):
    """Pre-ranking pruning thresholds."""
    model_config = {"frozen": True}
    min_trades: int = Field(default=10, ge=0)
    min_sharpe: float = 0.0


class SelectionConfig(BaseModel):
    """Top-N selection and resource limits."""
    model_config = {"frozen": True}
    top_n: int = Field(default=5, ge=1)
    max_grid_size: int = Field(default=100_000, ge=1)
    max_memory_mb: int = Field(default=4096, ge=128)


class SweepConfig(BaseModel):
    """Root sweep configuration loaded from research/sweep_config.yaml."""
    model_config = {"frozen": True}
    metrics: MetricWeights = Field(default_factory=MetricWeights)
    polarity: PolarityConfig = Field(default_factory=PolarityConfig)
    normalization: Literal["min_max"] = "min_max"
    selection: SelectionConfig = Field(default_factory=SelectionConfig)
    pruning: PruningConfig = Field(default_factory=PruningConfig)
```

### SweepEngine

```python
# src/backtest/vectorbt_screener.py

class DataAvailabilityReport(BaseModel):
    """Report of data availability status per symbol."""
    model_config = {"frozen": True}
    fully_available: list[str]      # symbols with complete date range coverage
    partially_available: dict[str, str]  # symbol → description of gap/truncation
    missing: list[str]              # symbols with no data file at all


class SweepEngine:
    """Orchestrates the full parameter sweep pipeline.

    Init-phase only: all validation, config loading, data I/O, and
    memory estimation happen during construction. The sweep loop
    operates on raw NumPy arrays exclusively.
    """

    def __init__(
        self,
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        parquet_store: ParquetStore,
    ) -> None: ...

    def run_sweep(
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        sec_type: str,
    ) -> dict[str, Path]:
        """Execute full sweep pipeline. Returns dict of symbol → output JSON path.
        
        Strategy resolution: CLI constructs path as src/strategy/implementations/{name}.py,
        then calls validate_strategy_module(path) which handles import + full VG-01–VG-05 validation.
        """
        ...

    def _load_data(
        self, symbols: list[str], sec_type: str, bar_size: str,
        start_date: datetime | None = None, end_date: datetime | None = None,
    ) -> tuple[dict[str, pd.DataFrame], DataAvailabilityReport]:
        """Load and validate OHLCV data for all symbols.
        
        Returns (loaded_data_dict, availability_report).
        Filters to [start_date, end_date] if provided.
        Reports which symbols are fully/partially/not available.
        """
        ...

    def _split_temporal(
        self, data: pd.DataFrame, oos_ratio: float
    ) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Split data into IS and OOS segments chronologically."""
        ...

    def _estimate_memory_mb(
        self, grid_size: int, symbol_count: int, bar_count: int, n_indicators: int
    ) -> float:
        """Estimate memory with 3x safety multiplier.
        
        Base formula: (5_ohlcv + n_indicators + 3_signals_equity) * grid * bars * 8 bytes
        Safety multiplier: 3x to account for intermediate allocations.
        """
        ...

    def _partition_grid(
        self, param_grid: list[dict[str, float]], max_memory_mb: int,
        symbol_count: int, bar_count: int
    ) -> list[list[dict[str, float]]]:
        """Partition grid into batches fitting within memory budget."""
        ...

    def _write_results(
        self, results: list[dict], metadata: dict, output_dir: Path, symbol: str
    ) -> Path:
        """Serialize results to JSON file."""
        ...
```

### VectorbtAdapter

```python
# src/backtest/vectorbt_screener.py

class VectorbtAdapter:
    """Translates declarative signal rules into vectorized boolean arrays.

    Computes indicators for all parameter values, applies signal rules,
    and runs vectorbt Portfolio simulation (or NumPy fallback).
    """

    def __init__(
        self,
        slippage_bps: int,
        commission_rate: float,
        commission_minimum: float,
        commission_maximum_pct: float,
    ) -> None: ...

    def execute_vectorized(
        self,
        price_data: dict[str, np.ndarray],  # {"open": ..., "high": ..., etc}
        param_grid: list[dict[str, float]],
        indicators: list[IndicatorDef],
        entry_rule: SignalRule,
        exit_rule: SignalRule,
    ) -> tuple[np.ndarray, list[np.ndarray]]:
        """Run vectorized backtest. Returns (equity_curves_2d, trade_records).

        equity_curves_2d: shape (n_bars, n_combinations)
        trade_records: list of arrays per combination
        """
        ...

    def _compute_indicators(
        self,
        price_data: dict[str, np.ndarray],
        indicators: list[IndicatorDef],
        param_grid: list[dict[str, float]],
    ) -> dict[str, np.ndarray]:
        """Compute all indicators for all parameter combinations.

        Returns dict mapping output_name → 2D array (n_bars, n_combinations).
        """
        ...

    def _apply_signal_rules(
        self,
        indicator_outputs: dict[str, np.ndarray],
        entry_rule: SignalRule,
        exit_rule: SignalRule,
        param_grid: list[dict[str, float]],
    ) -> tuple[np.ndarray, np.ndarray]:
        """Apply entry/exit rules to indicator outputs.

        Returns (entries_2d, exits_2d) boolean arrays of shape (n_bars, n_combinations).

        TimeInBars implementation: Upon detecting an entry signal at index t, suppress all
        subsequent entry signals for the next N bars (mutual exclusion). Place exit=True at
        index t+N. Uses cumulative look-ahead filter: after each entry, zero-out entries[t+1:t+N]
        and set exits[t+N]=True. Operates in a single forward pass over the boolean array.
        """
        ...

    def _run_vectorbt_simulation(
        self,
        close: np.ndarray,
        entries: np.ndarray,
        exits: np.ndarray,
    ) -> tuple[np.ndarray, list]:
        """Run vbt.Portfolio.from_signals with friction applied."""
        ...

    def _run_numpy_fallback(
        self,
        close: np.ndarray,
        entries: np.ndarray,
        exits: np.ndarray,
    ) -> tuple[np.ndarray, list]:
        """Pure NumPy fallback with exact parity to vectorbt results."""
        ...
```

### Auto-Download Pre-Hook (CLI Layer)

```python
# research.py sweep command — auto-download pre-hook

def _auto_download_missing(
    missing_symbols: list[str],
    partial_symbols: dict[str, str],
    sec_type: str,
    bar_size: str,
    start_date: datetime,
    end_date: datetime,
    config: SystemConfig,
) -> None:
    """Blocking pre-hook: download missing data via StandaloneDownloadService.
    
    Only called when --auto-download flag is set.
    Respects IBKR 11-second pacing.
    Logs per-symbol progress at INFO level.
    Raises IBKRConnectionError if TWS unavailable.
    """
    ...
```

### verify_strategy_determinism (Upstream Dependency)

```python
# Added to src/strategy/validation_gate.py (public function)

def verify_strategy_determinism(
    strategy_class: type,
    synthetic_data: pd.DataFrame | None = None,
    iterations: int = 3,
) -> bool:
    """Feed identical data N times and verify byte-identical output.
    
    If synthetic_data is None, generates a default 100-bar OHLCV DataFrame.
    Returns True if all iterations produce identical results.
    """
    ...
```

### RankingEngine

```python
# src/backtest/parameter_sweep.py

class RankingEngine:
    """Normalizes metrics and computes weighted composite scores."""

    def __init__(self, sweep_config: SweepConfig) -> None: ...

    def rank(
        self, metrics: list[dict[str, float]]
    ) -> list[tuple[int, float]]:
        """Rank candidates by composite score.

        Returns list of (original_index, composite_score) in descending order.
        """
        ...

    def _normalize_min_max(
        self, values: np.ndarray
    ) -> np.ndarray:
        """Min-max normalize values to [0, 1] range."""
        ...

    def _apply_polarity(
        self, metric_name: str, values: np.ndarray
    ) -> np.ndarray:
        """Multiply by -1 for negative-polarity metrics."""
        ...
```

### METRIC_REGISTRY

```python
# src/backtest/metrics.py

import numpy as np
from typing import Callable


TRADING_DAYS_PER_YEAR: int = 252

# Type alias for metric functions
MetricFn = Callable[[np.ndarray, np.ndarray | None], float]
# signature: (equity_curve, trade_pnls_or_None) -> float


def sharpe_ratio(equity_curve: np.ndarray, trade_pnls: np.ndarray | None = None) -> float:
    """Annualized Sharpe ratio (excess return / std dev, 252 days)."""
    ...

def sortino_ratio(equity_curve: np.ndarray, trade_pnls: np.ndarray | None = None) -> float:
    """Annualized Sortino ratio (excess return / downside deviation, 252 days)."""
    ...

def max_drawdown(equity_curve: np.ndarray, trade_pnls: np.ndarray | None = None) -> float:
    """Maximum peak-to-trough percentage decline (negative value)."""
    ...

def calmar_ratio(equity_curve: np.ndarray, trade_pnls: np.ndarray | None = None) -> float:
    """Annualized return / abs(max drawdown). NaN if max_dd == 0."""
    ...

def win_rate(equity_curve: np.ndarray, trade_pnls: np.ndarray | None = None) -> float:
    """Profitable trades / total trades. NaN if zero trades."""
    ...

def profit_factor(equity_curve: np.ndarray, trade_pnls: np.ndarray | None = None) -> float:
    """Gross profits / abs(gross losses). NaN if zero trades or zero losses."""
    ...


METRIC_REGISTRY: dict[str, MetricFn] = {
    "sharpe": sharpe_ratio,
    "sortino": sortino_ratio,
    "max_drawdown": max_drawdown,
    "calmar": calmar_ratio,
    "win_rate": win_rate,
    "profit_factor": profit_factor,
}

# Default polarity for ranking normalization
METRIC_POLARITY: dict[str, str] = {
    "sharpe": "positive",
    "sortino": "positive",
    "max_drawdown": "negative",
    "calmar": "positive",
    "win_rate": "positive",
    "profit_factor": "positive",
}
```

### MetricsCalculator

```python
# src/backtest/metrics.py

class MetricsCalculator:
    """Thin stateless wrapper over METRIC_REGISTRY.
    
    Provides a unified public interface for computing all metrics
    in a single call. Routes to the underlying pure functions.
    """
    
    def compute_all(
        self, equity_curve: np.ndarray, trade_pnls: np.ndarray | None = None
    ) -> dict[str, float]:
        """Compute all registered metrics and return as a dict."""
        return {name: fn(equity_curve, trade_pnls) for name, fn in METRIC_REGISTRY.items()}
```

### NumPy Fallback

```python
# src/backtest/_numpy_fallback.py

import numpy as np


def simulate_portfolio(
    close: np.ndarray,
    entries: np.ndarray,
    exits: np.ndarray,
    slippage_bps: int,
    commission_rate: float,
    commission_minimum: float,
    commission_maximum_pct: float,
    initial_capital: float = 100_000.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Pure NumPy portfolio simulation with exact vectorbt parity.

    Explicitly resolves position tracking state vectors. Applies transaction
    slippage and commission at execution bar interface.

    Parameters
    ----------
    close : 1-D or 2-D array (n_bars,) or (n_bars, n_combos)
    entries : boolean array matching close shape
    exits : boolean array matching close shape
    slippage_bps : basis points per side
    commission_rate : per-share rate
    commission_minimum : minimum commission per order
    commission_maximum_pct : max commission as % of trade value

    Returns
    -------
    equity_curves : array of same shape as close
    trade_pnls : 1-D array of per-trade PnL (flattened across combos)
    """
    ...


def _apply_slippage(price: float, direction: int, bps: int) -> float:
    """Apply adverse slippage. BUY: price * (1 + bps/10000), SELL: price * (1 - bps/10000)."""
    ...


def _compute_commission(
    trade_value: float, shares: float,
    rate: float, minimum: float, maximum_pct: float
) -> float:
    """Compute commission with floor and cap enforcement."""
    ...
```

---

## Data Models

### Output JSON Schema

```python
# Pydantic models for output serialization validation

class SweepMetadata(BaseModel):
    """Metadata header for each output JSON file."""
    model_config = {"frozen": True}
    strategy_name: str
    symbol: str
    bar_size: str
    sec_type: str
    source_hash: str  # SHA-256 of strategy .py file content
    timestamp: str  # UTC ISO 8601
    oos_split_ratio: float
    total_combinations: int
    grid_batches: int


class MetricsProfile(BaseModel):
    """Metric values for a single candidate."""
    model_config = {"frozen": True}
    sharpe: float
    sortino: float
    max_drawdown: float
    calmar: float
    win_rate: float
    profit_factor: float


class PerformanceProfile(BaseModel):
    """Single ranked candidate result."""
    model_config = {"frozen": True}
    rank: int
    parameters: dict[str, float]
    is_metrics: MetricsProfile
    oos_metrics: MetricsProfile
    composite_score: float


class SweepOutput(BaseModel):
    """Root output structure for one symbol's sweep results."""
    model_config = {"frozen": True}
    metadata: SweepMetadata
    results: list[PerformanceProfile]
```

### Output Directory Layout

```
research/optimized_params/
└── {strategy_name}_{sec_type}/
    └── {bar_size}/
        ├── AAPL.json
        ├── MSFT.json
        └── TSLA.json
```

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Range Generation Correctness

*For any* valid ParamRange with step > 0 (where start <= stop), the generated value sequence SHALL start at `start`, increment by `step`, and contain only values <= `stop`. When step == 0, the generated sequence SHALL be exactly `[start]`.

**Validates: Requirements 1.2, 1.3**

### Property 2: Invalid Range Rejection

*For any* ParamRange where (start > stop and step > 0) OR (step < 0), construction SHALL raise a validation error.

**Validates: Requirements 1.4, 1.5**

### Property 3: ParameterSpace JSON Round-Trip

*For any* valid ParameterSpace instance, serializing to JSON via `model_dump_json()` and deserializing via `model_validate_json()` SHALL produce an equivalent object.

**Validates: Requirements 1.6**

### Property 4: Grid Cardinality Invariant

*For any* set of ParamRange definitions, the grid cardinality SHALL equal the product of individual range value-list lengths.

**Validates: Requirements 1.8**

### Property 5: Grid Size Limit Enforcement

*For any* set of ParamRange definitions whose Cartesian product exceeds `max_grid_size`, grid construction SHALL raise an error containing the actual cardinality and the configured limit.

**Validates: Requirements 1.9**

### Property 6: Temporal Split Correctness

*For any* OHLCV DataFrame with N bars and split ratio R, the IS segment SHALL contain the first `floor(N * (1 - R))` bars and the OOS segment SHALL contain the remaining bars, with `max(IS.index) < min(OOS.index)` (no temporal leakage).

**Validates: Requirements 3.1, 3.5**

### Property 7: Date Range Intersection

*For any* set of DataFrames with UTC DatetimeIndex, the common overlap SHALL equal the intersection of all individual date ranges, such that `result.start == max(all starts)` and `result.end == min(all ends)`.

**Validates: Requirements 2.5**

### Property 8: Metric Computation Parity

*For any* equity curve of length >= 2 and trade PnL array, each metric in METRIC_REGISTRY SHALL produce a value matching its independent reference formula: Sharpe = (mean(returns) * sqrt(252)) / (std(returns) * sqrt(252)), Sortino = (mean(returns) * sqrt(252)) / (downside_std * sqrt(252)), max_drawdown = min(cumulative_drawdown_series), Calmar = annualized_return / abs(max_drawdown), win_rate = count(pnl > 0) / count(all), profit_factor = sum(positive_pnls) / abs(sum(negative_pnls)).

**Validates: Requirements 5.4, 5.5, 5.6, 5.7, 5.8, 5.9**

### Property 9: Slippage Computation Correctness

*For any* trade price and slippage_bps value, BUY fills SHALL execute at `price * (1 + bps/10000)` and SELL fills SHALL execute at `price * (1 - bps/10000)` — always adverse to the trader.

**Validates: Requirements 6.1, 6.2**

### Property 10: Commission Bounds Enforcement

*For any* trade, the computed commission SHALL satisfy: `commission >= commission_minimum` AND `commission <= trade_value * commission_maximum_pct / 100`.

**Validates: Requirements 6.4, 6.5**

### Property 11: Normalization Produces Valid Range

*For any* array of metric values with at least 2 distinct values, min-max normalization SHALL produce values in [0.0, 1.0] with min mapping to 0.0 and max mapping to 1.0.

**Validates: Requirements 7.2**

### Property 12: Polarity Correction Inverts Ranking Direction

*For any* negative-polarity metric (max_drawdown), after polarity correction and normalization, the least-negative value SHALL receive the highest normalized score.

**Validates: Requirements 7.3**

### Property 13: Composite Score Is Dot Product

*For any* set of normalized metric values and weight vector, the composite score SHALL equal the dot product: `sum(normalized_i * weight_i for i in active_metrics)`.

**Validates: Requirements 7.4**

### Property 14: Ranking Is Descending by Composite Score

*For any* set of candidates with computed composite scores, the ranked output SHALL be sorted in strictly non-increasing order of composite score.

**Validates: Requirements 7.5**

### Property 15: Zero-Weight Metric Exclusion

*For any* weight configuration where a metric weight is zero, changing that metric's value across candidates SHALL NOT affect the composite score or ranking order.

**Validates: Requirements 7.6**

### Property 16: Weight Validation Rejects Non-Positive Sum

*For any* set of metric weights that sum to a value <= 0, the SweepConfig validation SHALL reject with a descriptive error.

**Validates: Requirements 11.4**

### Property 17: Top-N Selection Count

*For any* ranked candidate list of length L and configured top_n = N, exactly `min(N, L)` candidates SHALL be selected for OOS validation.

**Validates: Requirements 8.1**

### Property 18: Output Sorted by IS Composite Score

*For any* sweep output results array, the `rank` field SHALL correspond to non-increasing `composite_score` values.

**Validates: Requirements 8.4**

### Property 19: Output Path Construction

*For any* (strategy_name, sec_type, bar_size, symbol) tuple, the output file path SHALL be `research/optimized_params/{strategy_name}_{sec_type}/{bar_size}/{symbol}.json`.

**Validates: Requirements 9.1, 9.2**

### Property 20: Output JSON Schema Conformance

*For any* sweep output, the JSON structure SHALL validate against the `SweepOutput` Pydantic model (containing metadata with all required fields, and results as a list of PerformanceProfile objects each containing rank, parameters, is_metrics, oos_metrics, and composite_score).

**Validates: Requirements 9.3**

### Property 21: Per-Symbol Error Resilience

*For any* multi-symbol sweep where one symbol raises an exception, all other symbols SHALL complete their sweeps and produce output files.

**Validates: Requirements 13.1**

### Property 22: Float64 Precision Invariant

*For any* price data passing through the indicator computation and simulation pipeline, all intermediate arrays SHALL have dtype `np.float64`.

**Validates: Requirements 4.7**

### Property 23: Memory Batching Fits Budget

*For any* grid whose estimated memory exceeds `max_memory_mb`, the grid SHALL be partitioned into batches where each batch's estimated memory is <= `max_memory_mb`.

**Validates: Requirements 4.8**

### Property 24: Data Availability Report Completeness

*For any* set of requested symbols, the DataAvailabilityReport SHALL satisfy: `len(fully_available) + len(partially_available) + len(missing) == len(requested_symbols)` — every symbol appears in exactly one category.

**Validates: Requirements 15.2**

---

## Error Handling

### Error Classification Matrix

| Error Condition | Classification | Recovery Action | Exit Code |
|----------------|---------------|-----------------|-----------|
| Strategy not found by name | Fatal | Log ERROR, abort | 1 |
| Strategy fails Validation Gate | Fatal | Log ERROR with violation list, abort | 1 |
| Strategy fails determinism check | Fatal | Log ERROR, abort | 1 |
| `sweep_config.yaml` missing/invalid | Fatal | Log ERROR, abort | 1 |
| Grid cardinality exceeds max_grid_size | Fatal | Log ERROR with actual vs max, abort | 1 |
| No symbols loaded (all missing) | Fatal | Log ERROR, abort | 1 |
| vectorbt not installed | Fatal | Raise `ImportError` with install instructions | 1 |
| `MemoryError` from vectorbt | Fatal | Log CRITICAL, suggest grid reduction, abort | 1 |
| Single symbol missing from ParquetStore | Transient | Log WARNING, skip symbol, continue | 0 |
| Single symbol exception during sweep | Transient | Log ERROR, skip symbol, continue | 0 |
| IBKR connection unavailable (--auto-download) | Fatal | Log ERROR with missing data ranges, abort | 1 |
| Auto-download fails for individual symbol | Transient | Log WARNING, skip symbol, continue | 0 |
| IS segment too short for warmup | Transient | Log WARNING, skip symbol, continue | 0 |
| All candidates have NaN scores (one symbol) | Transient | Log WARNING, write empty results, continue | 0 |
| numba JIT fails at import time | Informational | Log WARNING, use NumPy fallback, continue | 0 |
| Common date range shorter than individual | Informational | Log WARNING with overlap details, continue | 0 |
| Memory budget triggers batching | Informational | Log WARNING with batch count, continue | 0 |

### Error Hierarchy Extension

```python
# Added to src/core/errors.py (or kept within src/backtest/ scope)

class SweepConfigurationError(ConfigurationError):
    """Raised for sweep-specific configuration failures (grid too large, invalid weights, etc.)."""

class SweepExecutionError(Exception):
    """Raised for non-recoverable sweep execution failures."""
```

---

## Testing Strategy

### Property-Based Testing (Hypothesis)

The feature involves pure functions (metric computation, range generation, normalization, ranking) with clear input/output behavior and universal properties — ideal for PBT. The project already uses `hypothesis==6.131.15`.

**Library**: `hypothesis` (already in dev dependencies)
**Minimum iterations**: 100 per property test
**Tag format**: `# Feature: vectorbt-screener, Property {N}: {title}`

### Test Plan

| Category | Scope | Count | Tool |
|----------|-------|-------|------|
| Property tests | ParamRange generation, metrics, normalization, ranking, slippage, commission, JSON round-trip | ~23 properties | hypothesis |
| Unit tests | SweepConfig validation, edge cases (zero trades, NaN), output serialization | ~15 tests | pytest |
| Integration tests | Full sweep pipeline (mocked ParquetStore + mocked vectorbt), CLI arg parsing | ~8 tests | pytest |
| Parity tests | NumPy fallback vs vectorbt (known input, exact match) | ~3 tests | pytest |

### Coverage Target

- `src/backtest/metrics.py`: 100% (critical path — metric correctness is foundational)
- `src/backtest/parameter_sweep.py`: 100% (validation, ranking, range generation)
- `src/backtest/_numpy_fallback.py`: 100% (parity guarantee)
- `src/backtest/vectorbt_screener.py`: 80%+ (integration points mocked)

---

## Thread Boundary Compliance

**N/A for this feature.** The sweep engine is invoked exclusively from `research.py`, which is a synchronous single-threaded CLI application. No janus queues, no asyncio, no threading is involved.

- `research.py` uses blocking synchronous execution.
- No shared state with `live.py`.
- No async primitives required.

---

## Configuration Schema

### New Keys in `pyproject.toml`

```toml
[project.optional-dependencies]
research = [
    "vectorbt>=0.26.0",
    "pandas>=2.0.0",
]
```

### New File: `research/sweep_config.yaml`

```yaml
metrics:
  sharpe: 0.30
  sortino: 0.20
  max_drawdown: 0.20
  calmar: 0.10
  win_rate: 0.10
  profit_factor: 0.10

polarity:
  sharpe: positive
  sortino: positive
  max_drawdown: negative
  calmar: positive
  win_rate: positive
  profit_factor: positive

normalization: min_max

selection:
  top_n: 5
  max_grid_size: 100000
  max_memory_mb: 4096

pruning:
  min_trades: 10
  min_sharpe: 0.0
```

### Existing Config Reference (`config.yaml → backtest`)

```yaml
backtest:
  default_slippage_bps: 2
  oos_split_ratio: 0.3
  transaction_costs:
    equities: { model: "per_share", rate: 0.005, minimum: 1.00, maximum_pct: 0.5 }
```

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture MUST NOT preclude scaling to 100+ without structural refactoring — handled via per-symbol iteration and memory batching)
- Maximum concurrent strategies: 10 (same scalability principle applies — one sweep per invocation)
- Single operator (no multi-tenant)
- Single broker (IBKR only — costs read from IBKR-specific config)
- Deployment targets: Windows local host AND headless Linux VPS (Ubuntu/Debian)

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). All paths via `pathlib.Path`.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs) — this feature uses JSON output only, no database mutations
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency — N/A (synchronous research.py execution)
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications — N/A (research CLI has no notifications)
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY — `METRIC_REGISTRY` is a flat dict, not a factory
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY — strategy loaded by name, no plugin system
- [x] No generic middleware chains — explicit function calls in SweepEngine.run_sweep()
- [x] No event bus abstractions — direct sequential orchestration
- [x] No ORM layers — JSON file output, no database
- [x] No multi-broker abstractions — ibapi is sole broker interface (not relevant here; costs from IBKR config)

---

## Timeline and Data Integrity Checklist

| Check | Status | Justification |
|-------|--------|---------------|
| ☐ Closed Bars Only | N/A | The sweep engine reads completed historical data from Parquet store. No live/partial bars involved. |
| ☐ 1-Minute Atomic Baseline | N/A | This feature reads pre-stored bars at the requested bar size. No real-time aggregation. |
| ☐ UTC Normalization | ✅ PASS | ParquetStore delivers UTC DatetimeIndex. SweepEngine validates UTC before combining. |
| ☐ Contiguous Index | ✅ PASS | Data loaded from normalized Parquet files (Feature 2.4 ensures contiguity). SweepEngine uses overlapping range only. |
| ☐ Parquet Filename Metadata | N/A | This feature reads from Parquet store (does not write Parquet). |
| ☐ Cross-Timeframe Verification | N/A | Single bar size per sweep. No multi-timeframe aggregation. |
| ☐ Staleness Guard | N/A | Historical data only. No real-time feed involved. |

---

## Risk and Execution Safety Checklist

| Check | Status | Justification |
|-------|--------|---------------|
| ☐ Janus Inbound / Direct Outbound | N/A | `research.py` is synchronous. No TWS connection. No janus queue. |
| ☐ 3-Policy Order Lifecycle | N/A | No real orders submitted. Vectorized simulation only. |
| ☐ GTC Bracket Children | N/A | No real brackets. Simulation-only fills. |
| ☐ 10-Gate Risk Matrix | N/A | No live risk gates. Research pipeline only. |
| ☐ Signal Freshness Windows | N/A | Historical data. No signal timing concerns. |
| ☐ No-Fly Zone (Close) | N/A | No live trading session. |
| ☐ Daily Strategy Wake | N/A | No scheduled wakes. CLI-invoked. |
| ☐ Write-Ahead Order Audit | N/A | No order submission. |
| ☐ PermId Tracking | N/A | No broker orders. |
| ☐ Decimal Money Path | N/A | Research metrics use float64 (signal/indicator layer per tech_constraints §1). No live capital or real money involved. |

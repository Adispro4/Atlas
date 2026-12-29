# Design Document — Feature 8.1: BaseUniverseStrategy Interface & Universe Backtest Adapter

## Overview

Feature 8.1 introduces the universe/factor strategy subsystem to the research path. It delivers two core capabilities: (1) a `BaseUniverseStrategy` abstract base class that parallels the existing `BaseStrategy` but operates on a universe of instruments and outputs portfolio-level targets, and (2) a standalone `UniverseBacktestAdapter` that simulates periodic rebalancing with realistic transaction costs and turnover tracking.

The design is additive — `BaseUniverseStrategy` coexists with `BaseStrategy` and shares the same validation gate, strategy registry, and evaluation pipeline. No existing interfaces are replaced. The backtest adapter is a self-contained NumPy/Pandas engine that reads daily OHLCV from `ParquetStore`, avoiding any Zipline dependency.

Key design principles:
- **Composition over inheritance**: `UniverseBacktestAdapter` composes `ParquetStore`, `MetricsCalculator`, and `SystemConfig` — no deep hierarchies.
- **Strategy-agnostic execution**: strategies receive `dict[str, pd.DataFrame]` and return `PortfolioTarget` — the adapter handles all simulation mechanics.
- **Measure-and-warn timeout**: `generate_portfolio()` always runs to completion. Timeouts are advisory, never discarding results.
- **Research-path only**: no TWS connections, no async, no janus. Feature 8.2 handles the live execution path.

---

## Architecture

### Module Structure

```
src/strategy/
├── base.py                  # BaseStrategy ABC (unchanged)
├── base_universe.py         # NEW: BaseUniverseStrategy ABC + load_universe() + RebalanceFrequencyLiteral
├── models.py                # ADD: PortfolioTarget, PortfolioTargetDict
├── validation_gate.py       # MODIFY: universe strategy support in all gates
├── registry.py              # (unchanged)
├── implementations/         # (unchanged)
└── __init__.py              # MODIFY: export new names

src/backtest/
├── universe_adapter.py      # NEW: UniverseBacktestAdapter + UniverseBacktestResult
├── evaluation.py            # MODIFY: TurnoverEvaluator + EVALUATOR_REGISTRY + EvaluationPipeline
├── zipline_portfolio_engine.py  # MODIFY: _STRATEGIES_TABLE_DDL + migration
├── metrics.py               # (unchanged — consumed, not modified)
├── pipeline.py              # (unchanged — _ensure_source_column pattern reused)
└── __init__.py              # MODIFY: export new names

src/core/
└── config.py                # MODIFY: BacktestConfig gains 2 fields

src/cli/research/
└── commands.py              # MODIFY: add universe-backtest subcommand + parser
```

### Class Hierarchy

```
abc.ABC
├── BaseStrategy           (existing — single-symbol, bar-by-bar)
│   └── ... concrete strategies
└── BaseUniverseStrategy   (new — multi-symbol, scheduled rebalance)
    └── ... concrete universe strategies

AbstractStrategyEvaluator  (existing ABC)
├── ZeroSharpeEvaluator    (existing)
├── SharpeRatioEvaluator   (existing)
├── MaxDrawdownEvaluator   (existing)
└── TurnoverEvaluator      (new)
```

### Dependency DAG (Feature 8.1 Scope)

```
src/core/config.py          ← BacktestConfig extended
        ↑
src/strategy/base_universe.py   (new — depends on core only)
src/strategy/models.py          (new models — depends on pydantic only)
        ↑
src/strategy/validation_gate.py (modified — imports base_universe)
        ↑
src/backtest/universe_adapter.py (new — imports strategy, core, data)
src/backtest/evaluation.py       (modified — new evaluator)
        ↑
src/cli/research/commands.py     (modified — new subcommand)
```

No circular dependencies. `src/strategy/` does not import from `src/backtest/`, `src/gateway/`, or `src/execution/`. `src/backtest/` does not import from `src/gateway/` or `src/execution/`.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/data/historical/parquet_store.py` `ParquetStore.read()` | OHLCV daily bars | Direct method call | `pd.DataFrame \| None` — returns None if no file exists for the symbol | ✅ Read source |
| `src/core/config.py` `SystemConfig` | Backtest config, transaction costs, slippage | Constructor injection | `BacktestConfig` Pydantic model (frozen) | ✅ Read source |
| `src/backtest/metrics.py` `MetricsCalculator.compute_all()` | Performance metrics from equity curve | Direct method call | `dict[str, float]` — keys include `sharpe`, `max_drawdown`, `total_return`, `num_trades`, `sortino`, `calmar`, etc. | ✅ Read source |
| `src/strategy/base_universe.py` `load_universe()` | Symbol list from YAML/JSON file | Module-level function call | `list[str]` | NEW (this feature creates it) |
| `src/strategy/base_universe.py` `BaseUniverseStrategy` | Strategy instance with `generate_portfolio()` | Constructor injection to adapter | ABC instance with `universe_symbols`, `rebalance_frequency`, `min_warmup_bars`, `generate_portfolio()` | NEW (this feature creates it) |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/backtest/evaluation.py` `EvaluationPipeline` | IS/OOS metrics for quality gates | Dict passed to `evaluate()` | `dict[str, float \| None]` — `evaluate()` takes `in_sample_metrics`, `out_of_sample_metrics` | ✅ Read source |
| `strategy_registry.sqlite` `strategies` table | Strategy registration with universe metadata | SQLite INSERT/UPDATE | Row with `strategy_type='universe'`, `metrics_json` containing `universe_metrics` + `universe_name` keys | ✅ Read DDL |
| `src/cli/research/commands.py` | CLI output rendering | Direct function call | `UniverseBacktestResult` Pydantic model | ✅ Read structure |
| PLANNED: `src/execution/` (Feature 8.2) | `BaseUniverseStrategy` interface + `PortfolioTarget` model | Python import | ABC + Pydantic model — not yet implemented | PLANNED |
| PLANNED: `src/execution/` (Feature 8.3) | `strategy_type` column for bracket exemption policy | SQLite query | `strategy_type = 'universe'` discriminator | PLANNED |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `strategies` | INSERT (new) or UPDATE (re-run) | `--register` CLI flag on `universe-backtest` command |
| `strategy_registry.sqlite` | `strategies.strategy_type` | SET `'universe'` | Registration of universe strategy results |
| `strategy_registry.sqlite` | `strategies.metrics_json` | SET with `universe_metrics` + `universe_name` keys | Registration with turnover and universe metadata |

### New Interfaces Introduced

| Interface | Consumers (Current) | Consumers (Future) |
|---|---|---|
| `BaseUniverseStrategy` ABC | `UniverseBacktestAdapter`, `validation_gate.py`, CLI | Feature 8.2 (live dispatcher), Feature 8.3 (risk policy) |
| `PortfolioTarget` model | `UniverseBacktestAdapter`, `validation_gate.py` | Feature 8.2 (live execution path) |
| `TurnoverEvaluator` | `EvaluationPipeline` via `EVALUATOR_REGISTRY` | None beyond current consumers |
| `UniverseBacktestResult` model | CLI `_cmd_universe_backtest` | Feature 3.8 `ResearchPipeline` (if extended for universe strategies) |
| `load_universe()` | CLI, `UniverseBacktestAdapter` | Feature 8.2 (load universe for live scheduling) |
| `verify_universe_strategy_determinism()` | CLI (pre-backtest check) | Feature 8.2 (pre-activation check) |

---

## Components and Interfaces

### 1. BaseUniverseStrategy ABC (`src/strategy/base_universe.py`)

```python
import abc
import re
from typing import Literal, TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from src.strategy.models import PortfolioTarget, PortfolioTargetDict

# Reuse from base.py — no duplication
from src.strategy.base import NAME_MAX_LENGTH, NAME_PATTERN

RebalanceFrequencyLiteral = Literal["daily", "weekly", "monthly"]

VALID_REBALANCE_FREQUENCIES: frozenset[str] = frozenset({"daily", "weekly", "monthly"})

MAX_UNIVERSE_SIZE: int = 500


class BaseUniverseStrategy(abc.ABC):
    """Abstract base class for universe/factor strategies.
    
    Parallel to BaseStrategy. Scans a universe of instruments and outputs
    a PortfolioTarget with target position weights.
    """

    def __init__(self, parameters: dict[str, float] | None = None) -> None:
        self._parameters: dict[str, float] = {} if parameters is None else dict(parameters)
        # Validate universe_symbols on instantiation
        symbols = self.universe_symbols
        if not isinstance(symbols, list):
            msg = f"universe_symbols must be a list, got {type(symbols).__name__}"
            raise ValueError(msg)
        if not (1 <= len(symbols) <= MAX_UNIVERSE_SIZE):
            msg = f"universe_symbols must contain 1-{MAX_UNIVERSE_SIZE} elements, got {len(symbols)}"
            raise ValueError(msg)
        for i, s in enumerate(symbols):
            if not isinstance(s, str) or len(s) == 0:
                msg = f"universe_symbols[{i}] must be a non-empty string, got {s!r}"
                raise ValueError(msg)
        if len(set(symbols)) != len(symbols):
            dupes = [s for s in symbols if symbols.count(s) > 1]
            msg = f"universe_symbols contains duplicates: {sorted(set(dupes))}"
            raise ValueError(msg)

    @property
    def parameters(self) -> dict[str, float]:
        return dict(self._parameters)

    @property
    @abc.abstractmethod
    def name(self) -> str: ...

    @property
    @abc.abstractmethod
    def universe_symbols(self) -> list[str]: ...

    @property
    @abc.abstractmethod
    def rebalance_frequency(self) -> RebalanceFrequencyLiteral: ...

    @property
    @abc.abstractmethod
    def min_warmup_bars(self) -> int: ...

    @abc.abstractmethod
    def generate_portfolio(
        self, universe_data: dict[str, pd.DataFrame],
    ) -> "PortfolioTarget | PortfolioTargetDict": ...

    @abc.abstractmethod
    def on_fill(self, fill_event: dict[str, object]) -> None: ...
```

### 2. `load_universe()` Function (`src/strategy/base_universe.py`)

```python
def load_universe(path: Path) -> list[str]:
    """Load and validate a universe definition file (YAML or JSON).

    Parameters
    ----------
    path : Path
        Path to .yaml or .json universe definition file.

    Returns
    -------
    list[str]
        Validated list of symbol strings.

    Raises
    ------
    FileNotFoundError
        If path does not exist.
    ValueError
        If file content is invalid (wrong structure, constraint violations).
    """
```

Validation rules (from Req 3 AC-2):
- File must parse to a `dict` (not list, string, or None).
- Must contain a `symbols` key with a list of 1–500 unique non-empty strings, no leading/trailing whitespace, max 20 chars each.
- Optional `name` key (non-empty string, max 64 chars).
- No unrecognized keys beyond `symbols` and `name`.
- Uses `yaml.safe_load()` for `.yaml`/`.yml`, `json.loads()` for `.json`.

### 3. PortfolioTarget Model (`src/strategy/models.py`)

```python
from pydantic import BaseModel, Field, model_validator

class PortfolioTarget(BaseModel):
    """Target portfolio output from generate_portfolio().
    
    Frozen, strict mode. Validates weight constraints at construction.
    """
    model_config = {"strict": True, "frozen": True}

    positions: dict[str, float]
    confidence: float = Field(ge=0.0, le=1.0)
    metadata: dict[str, object]

    @model_validator(mode="after")
    def _validate_positions(self) -> "PortfolioTarget":
        if len(self.positions) > 500:
            msg = f"positions contains {len(self.positions)} entries, max 500"
            raise ValueError(msg)
        weight_sum = 0.0
        for symbol, weight in self.positions.items():
            if not symbol:  # empty string key
                raise ValueError("position key must be non-empty string")
            if not isinstance(weight, float):
                raise ValueError(f"weight for '{symbol}' must be float, got {type(weight).__name__}")
            import math
            if math.isnan(weight) or math.isinf(weight):
                raise ValueError(f"weight for '{symbol}' must be finite, got {weight}")
            if weight < 0.0:
                raise ValueError(f"weight for '{symbol}' must be non-negative, got {weight}")
            weight_sum += weight
        if weight_sum > 1.0 + 1e-9:  # small epsilon for float rounding
            raise ValueError(f"sum of weights {weight_sum:.6f} exceeds 1.0")
        return self


class PortfolioTargetDict(TypedDict, total=False):
    """Static typing companion for PortfolioTarget."""
    positions: dict[str, float]
    confidence: float
    metadata: dict[str, object]
```

### 4. UniverseBacktestAdapter (`src/backtest/universe_adapter.py`)

```python
class UniverseBacktestAdapter:
    """Portfolio simulation engine for BaseUniverseStrategy instances.
    
    Iterates over rebalance dates, calls generate_portfolio(), computes
    weight deltas, applies transaction costs and slippage, tracks daily
    equity and per-rebalance turnover.
    """

    def __init__(
        self,
        parquet_store: ParquetStore,
        config: SystemConfig,
        metrics_calculator: MetricsCalculator | None = None,
    ) -> None: ...

    def run(
        self,
        strategy: BaseUniverseStrategy,
        sec_type: str,
        start_date: date,
        end_date: date,
        initial_capital: float = 100_000.0,
        universe_name: str = "",
        rebalance_fixed_cost_usd: float = 0.0,
    ) -> UniverseBacktestResult: ...
```

#### Core Simulation Algorithm

```
1. Load OHLCV data for each symbol in strategy.universe_symbols from ParquetStore
   → Exclude symbols with no data (log WARNING)
   → Build universe_data: dict[str, pd.DataFrame]

2. Compute trading day index = intersection of all loaded symbols' DatetimeIndexes
   → Filter to [start_date, end_date]

3. Compute rebalance dates from trading day index:
   - daily: every trading day
   - weekly: every Monday (or next trading day if Monday is holiday)
   - monthly: first trading day of each calendar month

4. Drop last rebalance date if no t+1 trading day exists (no fill prices)

5. Validate: >= 2 executable rebalance dates, else raise error

6. For each rebalance date t:
   a. Build truncated universe_data (rows up to and including t) for symbols
      with >= min_warmup_bars rows available
   b. Start timer (time.perf_counter())
   c. Call strategy.generate_portfolio(universe_data_truncated)
      → On exception: log ERROR, skip rebalance (keep previous portfolio),
        increment exception counter, continue
   d. Measure elapsed time
      → If > timeout: log WARNING, increment timeout_exceeded_rebalances
        (but STILL USE the result)
   e. Validate result via PortfolioTarget.model_validate()
      → On ValidationError: log ERROR, skip rebalance, increment exception counter
   f. Filter out symbols not in universe_symbols (log WARNING per offending symbol)
   g. Compute weight deltas: new_weights - drifted_old_weights
   h. Apply fill prices at t+1 open (next-open convention)
   i. Apply slippage: BUY at open*(1+bps/10000), SELL at open*(1-bps/10000)
   j. Apply per-trade transaction costs on dollar value of each delta
   k. Apply rebalance_fixed_cost_usd
   l. Update portfolio holdings at new weights
   m. Record per-rebalance turnover = sum(abs(delta)) / 2

7. Between rebalances: mark-to-market daily at close prices
   → Track daily portfolio equity

8. Check 50% exception guard: if exception_count > 50% of executed rebalances → abort

9. Compute IS/OOS split at floor(n_rebalance_dates * (1 - oos_split_ratio))
   → Compute metrics separately via MetricsCalculator.compute_all(bar_duration_minutes=390.0)

10. Build and return UniverseBacktestResult
```

#### Drifted Weight Computation

At each rebalance, `old_weight` for turnover computation is the **drifted** weight — each symbol's current market value divided by total portfolio equity. This reflects price changes since the prior rebalance. It is NOT the target weight from the prior rebalance.

```python
# Drifted weights just before rebalance at time t
for symbol in held_symbols:
    market_value = shares[symbol] * close_prices[symbol][t]
    drifted_weight[symbol] = market_value / total_portfolio_equity
```

#### Next-Open Fill Convention (No Lookahead)

Trades triggered by `generate_portfolio()` at rebalance date `t` fill at the **open price of date t+1**. This prevents lookahead bias — the strategy sees data up to and including `t` but trades execute at the next day's open.

### 5. UniverseBacktestResult Model (`src/backtest/universe_adapter.py`)

```python
class UniverseBacktestResult(BaseModel):
    """Structured result from a universe backtest simulation."""
    model_config = {"frozen": True}

    strategy_name: str = Field(pattern=r"^[a-z][a-z0-9_]*$", min_length=1, max_length=64)
    universe_name: str = Field(min_length=1, max_length=64)
    rebalance_frequency: str  # "daily" | "weekly" | "monthly"
    sec_type: str
    bar_size: str
    start_date: str  # ISO 8601
    end_date: str  # ISO 8601
    initial_capital: float = Field(gt=0)
    is_metrics: dict[str, float | None]
    oos_metrics: dict[str, float | None]
    turnover_metrics: dict[str, float]
    equity_curve_is: list[float] = Field(min_length=1)
    equity_curve_oos: list[float] = Field(min_length=1)
    rebalance_dates: list[str]
    per_rebalance_turnover: list[float]
    holdings_per_rebalance: list[int]
    symbols_traded: int = Field(ge=0)
    source_hash: str = Field(min_length=1)
    timeout_exceeded_rebalances: int = Field(ge=0, default=0)

    @model_validator(mode="after")
    def _validate_list_lengths(self) -> "UniverseBacktestResult":
        n = len(self.rebalance_dates)
        if len(self.per_rebalance_turnover) != n:
            raise ValueError("per_rebalance_turnover length != rebalance_dates length")
        if len(self.holdings_per_rebalance) != n:
            raise ValueError("holdings_per_rebalance length != rebalance_dates length")
        return self
```

### 6. TurnoverEvaluator (`src/backtest/evaluation.py`)

```python
class TurnoverEvaluator(AbstractStrategyEvaluator):
    """Discard universe strategies with excessive annualized turnover."""

    def __init__(self, threshold: float = 12.0) -> None:
        self._threshold = threshold

    @property
    def metric_name(self) -> str:
        return "turnover"

    @property
    def threshold(self) -> float:
        return self._threshold

    def evaluate(
        self,
        in_sample_metrics: dict[str, float | None],  # noqa: ARG002
        out_of_sample_metrics: dict[str, float | None],
    ) -> bool:
        """Return True (discard) if OOS annualized_turnover exceeds threshold.
        
        Returns False (pass) for non-universe strategies (missing key),
        None/NaN/Inf values, or values within threshold.
        """
        val = out_of_sample_metrics.get("annualized_turnover")
        if val is None:
            return False
        if math.isnan(val) or math.isinf(val):
            return False
        return val > self._threshold
```

Registration in `EVALUATOR_REGISTRY`:
```python
EVALUATOR_REGISTRY: dict[str, type[AbstractStrategyEvaluator]] = {
    "zero_sharpe": ZeroSharpeEvaluator,
    "sharpe": SharpeRatioEvaluator,
    "max_drawdown": MaxDrawdownEvaluator,
    "turnover": TurnoverEvaluator,  # NEW
}
```

EvaluationPipeline threshold branching addition:
```python
# In EvaluationPipeline.__init__(), after the existing elif chain:
elif name == "turnover":
    threshold = evaluator_thresholds.get("max_annualized_turnover", 12.0)
    self._evaluators.append(cls(threshold=threshold))
```

### 7. Validation Gate Extensions (`src/strategy/validation_gate.py`)

#### FORBIDDEN_IMPORT_PREFIXES Update (S-1 Fix)

```python
# Before (stale — src.live no longer exists):
FORBIDDEN_IMPORT_PREFIXES: tuple[str, ...] = ("src.live", "src.backtest")

# After (reflects Track C C-01 package split):
FORBIDDEN_IMPORT_PREFIXES: tuple[str, ...] = ("src.gateway", "src.execution", "src.backtest")
```

#### `load_strategy_class()` Extension

The existing function scans for `BaseStrategy` subclasses only. Extended to discover either base class:

```python
# Before:
strategy_classes = [
    obj for obj in vars(module).values()
    if isinstance(obj, type) and issubclass(obj, BaseStrategy) and obj is not BaseStrategy
]

# After (import BaseUniverseStrategy at top):
from src.strategy.base_universe import BaseUniverseStrategy

strategy_classes = [
    obj for obj in vars(module).values()
    if isinstance(obj, type)
    and (
        (issubclass(obj, BaseStrategy) and obj is not BaseStrategy)
        or (issubclass(obj, BaseUniverseStrategy) and obj is not BaseUniverseStrategy)
    )
]
```

#### `validate_strategy()` Extension

Gate 1 (inheritance) accepts either base class. Gate 3 (property values) branches by type:

```python
# Gate 1: Inheritance check
if not (isinstance(strategy_class, type) and (
    issubclass(strategy_class, BaseStrategy) or
    issubclass(strategy_class, BaseUniverseStrategy)
)):
    # ... violation

# Gate 3: Property checks — branch by strategy type
is_universe = issubclass(strategy_class, BaseUniverseStrategy)
if is_universe:
    violations.extend(_validate_universe_properties(instance, class_name))
else:
    violations.extend(_validate_properties(instance, class_name))

# Gate 4: Method signature — branch by strategy type
if is_universe:
    violations.extend(_check_method_signature(
        strategy_class, "generate_portfolio",
        expected_params={"universe_data": dict},
        expected_return=None,  # PortfolioTarget or dict
    ))
else:
    violations.extend(_check_method_signature(
        strategy_class, "generate_signals",
        expected_params={"data": pd.DataFrame},
        expected_return=dict,
    ))
# on_fill check is identical for both
```

New helper `_validate_universe_properties()`:
```python
def _validate_universe_properties(instance: object, class_name: str) -> list[Violation]:
    """Validate property values for a BaseUniverseStrategy instance.
    
    Checks: name (same rules as BaseStrategy), universe_symbols (list of
    1-500 non-empty strings), rebalance_frequency (one of daily/weekly/monthly),
    min_warmup_bars (int >= 1, not bool).
    """
```

#### `validate_strategy_module()` Extension

Gate 5 (class discovery) updated to find either base class (same change as `load_strategy_class()`). Gate 6 delegates to the updated `validate_strategy()` which handles both types.

#### `verify_universe_strategy_determinism()` Function

```python
def verify_universe_strategy_determinism(
    strategy_class: type,
    synthetic_universe_data: dict[str, pd.DataFrame] | None = None,
    iterations: int = 3,
) -> bool:
    """Verify generate_portfolio() is deterministic.
    
    Follows the same pattern as verify_strategy_determinism():
    - Clamp iterations to min 2
    - Generate synthetic data for 5 symbols (SYN_A..SYN_E) using _generate_synthetic_ohlcv()
    - Call generate_portfolio() N times with deep-copied universe_data
    - Serialize via model_dump() + json.dumps(sort_keys=True, default=str)
    - Compare all outputs against first — return True only if byte-identical
    """
```

### 8. Config Extensions (`src/core/config.py`)

```python
class BacktestConfig(BaseModel):
    # ... existing fields ...
    
    # NEW fields for Feature 8.1:
    universe_computation_timeout_sec: int | None = Field(default=120, ge=1)
    rebalance_fixed_cost_usd: float = Field(default=0.0, ge=0.0)
```

The `universe_computation_timeout_sec` field uses `int | None` — when `None`, no timeout warning is issued. When set, `ge=1` enforces the minimum at startup via Pydantic validation.

The `evaluator_thresholds` default dict in `BacktestConfig` gains the `max_annualized_turnover` key:
```python
evaluator_thresholds: dict[str, float] = Field(
    default_factory=lambda: {
        "sharpe_degradation_limit": 0.35,
        "max_drawdown_ratio_limit": 1.5,
        "max_annualized_turnover": 12.0,  # NEW
    }
)
```

### 9. Strategy Registry DDL Update (`src/backtest/zipline_portfolio_engine.py`)

The `_STRATEGIES_TABLE_DDL` constant gains the `strategy_type` column:

```python
_STRATEGIES_TABLE_DDL: str = """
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
    sizing_adjusted_metrics TEXT,
    strategy_type TEXT NOT NULL DEFAULT 'single_symbol'
);
""".strip()
```

Migration function for existing databases (following the `_ensure_source_column()` pattern in `pipeline.py`):

```python
def _ensure_strategy_type_column(conn: sqlite3.Connection) -> None:
    """Add strategy_type column if absent. Idempotent."""
    rows = conn.execute("PRAGMA table_info(strategies)").fetchall()
    existing_columns: set[str] = {row[1] for row in rows}
    if existing_columns and "strategy_type" not in existing_columns:
        conn.execute(
            "ALTER TABLE strategies ADD COLUMN strategy_type TEXT NOT NULL DEFAULT 'single_symbol'"
        )
        logger.info("Added 'strategy_type' column to strategies table", extra=_DOMAIN)
```

### 10. CLI Subcommand (`src/cli/research/commands.py`)

New subparser `universe-backtest` added to `_build_parser()`:

```python
# Arguments:
# --strategy <module_path>   Path to the strategy .py file (required)
# --universe <name_or_path>  Universe definition file name or path (required)
# --bar-size <size>          Default: "1 day"
# --start <date>             YYYYMMDD (optional — defaults to earliest data)
# --end <date>               YYYYMMDD (optional — defaults to latest data)
# --sec-type <type>          Default: "STK"
# --initial-capital <float>  Default: 100000.0
# --rebalance-cost <float>   Default: 0.0
# --register                 Flag: persist results to Strategy Registry
```

New command handler `_cmd_universe_backtest()`:

```python
def _cmd_universe_backtest(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute a universe strategy backtest and optionally register results."""
    # 1. Load strategy class via load_strategy_class()
    # 2. Verify it's a BaseUniverseStrategy subclass (not BaseStrategy)
    # 3. Resolve universe file: direct path → fallback to research/universes/{name}.yaml/.json
    # 4. Validate strategy via validate_strategy_module()
    # 5. Run determinism check via verify_universe_strategy_determinism()
    # 6. Resolve start/end dates from ParquetStore if omitted
    # 7. Instantiate UniverseBacktestAdapter and call run()
    # 8. Print performance summary via metrics.format_stats()
    # 9. Print turnover summary
    # 10. If --register: persist to Strategy Registry with strategy_type='universe'
    #     and run evaluation pipeline (including TurnoverEvaluator if configured)
    # Return 0 on success, 1 on error
```

Universe file resolution order (Req 11 AC-5):
1. Direct path: `args.universe` as-is
2. Fallback: `research/universes/{args.universe}.yaml`
3. Fallback: `research/universes/{args.universe}.json`

---

## Data Models

### PortfolioTarget — Pydantic Schema

| Field | Type | Constraints | Description |
|---|---|---|---|
| `positions` | `dict[str, float]` | Keys non-empty, values non-negative + finite, sum ≤ 1.0, max 500 entries | Symbol → target weight |
| `confidence` | `float` | `[0.0, 1.0]` | Aggregate confidence |
| `metadata` | `dict[str, object]` | No structural constraint (operator-authored strategies trusted) | Audit trail |

Empty `positions` dict is valid (go-to-cash signal). Weight sum epsilon: `1e-9` tolerance for float rounding.

### UniverseBacktestResult — Pydantic Schema

| Field | Type | Constraints | Description |
|---|---|---|---|
| `strategy_name` | `str` | Pattern `^[a-z][a-z0-9_]*$`, 1–64 chars | Strategy identifier |
| `universe_name` | `str` | 1–64 chars | Universe definition name |
| `rebalance_frequency` | `str` | `daily\|weekly\|monthly` | Rebalance cadence |
| `sec_type` | `str` | — | Asset class |
| `bar_size` | `str` | — | Always `"1 day"` for universe adapter |
| `start_date` | `str` | ISO 8601 | Simulation start |
| `end_date` | `str` | ISO 8601 | Simulation end |
| `initial_capital` | `float` | > 0 | Starting portfolio equity |
| `is_metrics` | `dict[str, float\|None]` | Must include `sharpe`, `max_drawdown`, `total_return`, `num_trades` | In-sample performance metrics |
| `oos_metrics` | `dict[str, float\|None]` | Same keys as IS | Out-of-sample performance metrics |
| `turnover_metrics` | `dict[str, float]` | Keys: `mean_turnover`, `annualized_turnover`, `total_trades`, `total_cost_usd` | Turnover summary |
| `equity_curve_is` | `list[float]` | min 1 element | Daily IS equity values |
| `equity_curve_oos` | `list[float]` | min 1 element | Daily OOS equity values |
| `rebalance_dates` | `list[str]` | ISO 8601 dates | All executed rebalance dates |
| `per_rebalance_turnover` | `list[float]` | Same length as `rebalance_dates`, each ≥ 0 | Turnover per rebalance |
| `holdings_per_rebalance` | `list[int]` | Same length as `rebalance_dates`, each ≥ 0 | Number of held symbols per rebalance |
| `symbols_traded` | `int` | ≥ 0 | Distinct symbols that had non-zero weight at any rebalance |
| `source_hash` | `str` | Non-empty | SHA-256 of strategy source file |
| `timeout_exceeded_rebalances` | `int` | ≥ 0, default 0 | Count of rebalances where timeout was exceeded (advisory only) |

Cross-field validator: `len(rebalance_dates) == len(per_rebalance_turnover) == len(holdings_per_rebalance)`.

### Strategy Registry — `metrics_json` Extension for Universe Strategies

When `strategy_type = 'universe'`, the `metrics_json` blob gains two top-level keys alongside existing `is_metrics`/`oos_metrics`:

```json
{
  "is_metrics": { "sharpe": 1.2, "max_drawdown": -0.15, ... },
  "oos_metrics": { "sharpe": 0.9, "max_drawdown": -0.22, ... },
  "universe_metrics": {
    "mean_turnover": 0.15,
    "annualized_turnover": 7.8,
    "total_trades": 245,
    "holdings_per_rebalance": [20, 18, 22, ...],
    "per_rebalance_turnover": [0.12, 0.18, 0.09, ...]
  },
  "universe_name": "sp500"
}
```

### Universe Definition File Schema

```yaml
# research/universes/sp500.yaml
name: "sp500"          # optional — defaults to filename stem
symbols:               # required — 1-500 unique non-empty strings
  - AAPL
  - MSFT
  - GOOGL
  # ... up to 500
```

Validation rules: no keys other than `symbols` and `name`. Each symbol: non-empty, no leading/trailing whitespace, max 20 characters.

### Transaction Cost Application

Per-trade cost = `cost_model(abs(weight_delta) * portfolio_equity)` where `cost_model` is read from `config.backtest.transaction_costs[sec_type]`:

| Model | Formula | Example (equities) |
|---|---|---|
| `per_share` | `max(rate * shares, minimum)` capped at `maximum_pct * dollar_value` | $0.005/share, $1.00 min, 0.5% max |
| `per_contract` | `rate * contracts` | $0.85/contract (futures) |
| `basis_points` | `rate * dollar_value / 10000` | 0.2 bps (FX) |

Slippage: BUY at `open * (1 + slippage_bps / 10000)`, SELL at `open * (1 - slippage_bps / 10000)`.

---

## Forward-Compatibility Check (§9a)

| Later Feature | Dependency on 8.1 | How This Design Accommodates |
|---|---|---|
| **8.2 — Universe Live Execution Path** | `BaseUniverseStrategy` ABC with `rebalance_frequency`, `generate_portfolio()`, `PortfolioTarget` model, `strategy_type` column | All provided. `BaseUniverseStrategy` exposes `rebalance_frequency` as an abstract property for the live scheduler. `PortfolioTarget` is the validated output model. `strategy_type = 'universe'` discriminates bracket exemption. |
| **8.3 — Portfolio-Level Risk Policy** | `strategy_type` column for bracket exemption policy, `PortfolioTarget.positions` for weight-limit enforcement | `strategy_type` column added to DDL. `PortfolioTarget.positions` contains validated weights. The risk gate can query `strategy_type` to skip Gate 9 (bracket) per execution_live.md §9. |

No other features in the build order depend on 8.1.

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture supports up to 500 without structural change)
- Maximum concurrent strategies: 10 (same principle)
- Single operator (no multi-tenant)
- Single broker (IBKR only — research path does not touch broker)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code.
- [x] All paths use `pathlib.Path`
- [x] SQLite for all persistence
- [x] YAML for configuration
- [x] asyncio for concurrency — N/A (research path is synchronous)
- [x] Single-process architecture
- [x] Direct Python imports for module communication
- [x] File-based logging
- [x] Telegram for notifications — N/A (research path has no notifications)
- [x] Headless-capable (no GUI, no interactive prompts)

### Complexity Budget
- [x] No abstract factory — `UniverseBacktestAdapter` is a single concrete class
- [x] No plugin discovery — YAML + JSON formats hardcoded in `load_universe()`
- [x] No generic middleware chains — explicit function calls throughout
- [x] No event bus — direct method calls
- [x] No ORM — raw SQLite with explicit SQL
- [x] No multi-broker abstractions — research path only
- [x] `TurnoverEvaluator` is the 4th evaluator alongside 3 existing ones — pattern already established

---

## Timeline & Data Integrity Verification

| Check | Status | Justification |
|---|---|---|
| ☑ Closed Bars Only | PASS | Adapter reads completed daily bars from ParquetStore. No partial bar exposure. |
| ☑ UTC Normalization | PASS | ParquetStore stores UTC DatetimeIndex. Adapter passes UTC data to `generate_portfolio()`. |
| ☑ Contiguous Index | PASS | ParquetStore validates contiguity. Adapter validates `min_warmup_bars` availability. |
| ☐ 1-Minute Atomic Baseline | N/A | Universe adapter reads daily bars directly from ParquetStore, not aggregated from a base interval. |
| ☐ Cross-Timeframe Verification | N/A | Single timeframe (daily) — no aggregation. |
| ☐ Staleness Guard | N/A | Research path reads from disk, not live feed. |
| ☐ Parquet Filename Metadata | N/A | Adapter reads via `ParquetStore.read()`, does not manage files. |

## Risk & Execution Safety Verification

| Check | Status | Justification |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | N/A | Research path — no TWS connection. |
| ☐ 3-Policy Order Lifecycle | N/A | No real orders. |
| ☐ GTC Bracket Children | N/A | No brackets — universe strategies exempt per US-08. |
| ☐ 10-Gate Risk Matrix | N/A | Research path simulation only. |
| ☐ Signal Freshness Windows | N/A | Scheduled rebalance model, not bar-driven. |
| ☐ No-Fly Zone (Close) | N/A | Research path. |
| ☐ Daily Strategy Wake | N/A | Research path. |
| ☐ Write-Ahead Order Audit | N/A | No real orders. |
| ☐ PermId Tracking | N/A | No real orders. |
| ☑ Decimal Money Path | N/A | Backtest adapter uses float64 per signal-layer convention (tech_constraints.md §1). No live money path in Feature 8.1. Feature 8.2 will use Decimal for the live money path. |



---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: PortfolioTarget Round-Trip Serialization

*For any* valid `PortfolioTarget` instance (non-negative finite weights summing to ≤ 1.0, confidence in [0,1], non-empty string keys), calling `model_dump()` and then `PortfolioTarget.model_validate()` on the resulting dict SHALL produce an equivalent object with identical field values.

**Validates: Requirements 2.1, 2.2, 2.3**

### Property 2: PortfolioTarget Weight Constraint Invariants

*For any* `PortfolioTarget` that passes validation, all position weight values SHALL be non-negative and finite, all position keys SHALL be non-empty strings, the sum of all weights SHALL be ≤ 1.0, and the number of entries SHALL be ≤ 500. Conversely, *for any* positions dict where any weight is negative, NaN, Inf, or where the sum exceeds 1.0, validation SHALL raise `ValidationError`.

**Validates: Requirements 2.3**

### Property 3: Universe File Validation Round-Trip

*For any* valid universe definition content (a dict with a `symbols` key containing 1–500 unique non-empty strings of max 20 chars with no leading/trailing whitespace, and an optional `name` key of 1–64 chars), writing it to a YAML file and calling `load_universe()` SHALL return the exact symbol list. *For any* invalid content (missing `symbols`, empty list, duplicates, extra keys, non-dict structure, or symbols violating constraints), `load_universe()` SHALL raise `ValueError` with a message identifying the specific violation.

**Validates: Requirements 3.2, 3.3, 3.7**

### Property 4: Constructor Defensive Copy

*For any* dict passed as `parameters` to `BaseUniverseStrategy.__init__()`, the `parameters` property SHALL return an equal dict, but mutating the returned dict SHALL NOT affect the internal state — a subsequent call to `parameters` SHALL return the original values unchanged.

**Validates: Requirements 1.5**

### Property 5: Universe Symbols Validation

*For any* list of symbols that violates the constraints (length 0 or > 500, contains empty strings, contains duplicates), instantiating a `BaseUniverseStrategy` concrete subclass SHALL raise `ValueError` with a message identifying the specific violation. *For any* list of 1–500 unique non-empty strings, instantiation SHALL succeed.

**Validates: Requirements 1.7**

### Property 6: Turnover of Identical Portfolios Is Zero

*For any* portfolio held before rebalance and a `PortfolioTarget` with the same weights (after drift), the computed per-rebalance turnover SHALL be 0.0. More generally, *for any* pair of old and new weight vectors, turnover = `sum(abs(new - old)) / 2` SHALL be in the range [0.0, 1.0], and SHALL equal 0.0 when the vectors are identical.

**Validates: Requirements 5.1, 5.2**

### Property 7: Annualized Turnover Scaling

*For any* mean per-rebalance turnover value and rebalance frequency, the annualized turnover SHALL equal `mean_turnover × annualization_factor` where the factor is 252 for daily, 52 for weekly, and 12 for monthly.

**Validates: Requirements 5.2**

### Property 8: Slippage Is Adverse

*For any* trade simulated by the adapter with non-zero slippage, BUY fill prices SHALL be strictly greater than the open price and SELL fill prices SHALL be strictly less than the open price. With zero slippage, fill prices SHALL equal the open price exactly.

**Validates: Requirements 4.5**

### Property 9: IS/OOS Split Boundary Is Deterministic

*For any* total number of rebalance dates `n ≥ 2` and OOS split ratio in (0, 1), the IS/OOS boundary index SHALL equal `floor(n × (1 - oos_split_ratio))`. IS dates are indices `[0, boundary)` and OOS dates are `[boundary, n)`. Neither partition SHALL be empty.

**Validates: Requirements 4.7**

### Property 10: TurnoverEvaluator Threshold Comparison

*For any* finite OOS `annualized_turnover` value and threshold, the evaluator SHALL return True (discard) if and only if `annualized_turnover > threshold`. *For any* OOS metrics dict where `annualized_turnover` is missing, None, NaN, or Inf, the evaluator SHALL return False (pass).

**Validates: Requirements 9.2, 9.4**

### Property 11: Determinism Verification Detects Non-Deterministic Strategies

*For any* concrete `BaseUniverseStrategy` subclass whose `generate_portfolio()` returns identical output for identical input, `verify_universe_strategy_determinism()` SHALL return True. *For any* subclass whose output varies across calls with identical input, the function SHALL return False.

**Validates: Requirements 1.3, 7.2**

### Property 12: Result Model List Length Consistency

*For any* `UniverseBacktestResult` that passes validation, `len(rebalance_dates) == len(per_rebalance_turnover) == len(holdings_per_rebalance)`. *For any* construction where these lengths differ, validation SHALL raise `ValidationError`.

**Validates: Requirements 12.4**

### Property 13: Registry Migration Idempotency

*For any* SQLite database, running `_ensure_strategy_type_column()` twice SHALL be a no-op — the second call SHALL neither error nor modify data. The column SHALL exist after both calls with default value `'single_symbol'`.

**Validates: Requirements 6.2**

---

## Error Handling

### Error Classification Matrix

| Error Condition | Classification | Recovery Action | Log Level | Domain Tag |
|---|---|---|---|---|
| `ParquetStore.read()` returns `None` for a symbol | Expected (data gap) | Exclude symbol from simulation, continue | WARNING | `[SYSTEM.DATA]` |
| `generate_portfolio()` raises any exception during rebalance | Transient (strategy bug) | Skip rebalance, keep previous portfolio, count toward 50% abort guard | ERROR | `[SYSTEM.DATA]` |
| `PortfolioTarget.model_validate()` raises `ValidationError` | Expected (bad output) | Skip rebalance, keep previous portfolio, count toward 50% abort guard | ERROR | `[SYSTEM.DATA]` |
| Symbol in `PortfolioTarget` not in `universe_symbols` | Expected (strategy bug) | Exclude symbol from rebalance, use remaining valid symbols | WARNING | `[SYSTEM.DATA]` |
| Weight sum > 1.0 | Expected (constraint violation) | Pydantic rejects at validation, skip rebalance | ERROR | `[SYSTEM.DATA]` |
| All symbols missing data | Fatal | Abort simulation, return error result with zero metrics | ERROR | `[SYSTEM.DATA]` |
| < 2 executable rebalance dates after filtering | Fatal | Raise descriptive `ValueError` | ERROR | `[SYSTEM.DATA]` |
| > 50% of executed rebalances failed (exceptions only) | Fatal | Abort simulation, return error result with failure summary | ERROR | `[SYSTEM.DATA]` |
| Timeout exceeded on `generate_portfolio()` | Advisory | Log WARNING, use result normally, increment `timeout_exceeded_rebalances` | WARNING | `[SYSTEM.DATA]` |
| Universe file not found (direct + fallback paths) | Fatal (at load time) | Raise `FileNotFoundError` listing all searched paths | ERROR | `[SYSTEM.DATA]` |
| Universe file malformed (bad YAML/JSON, wrong structure) | Fatal (at load time) | Raise `ValueError` with file path and specific issue | ERROR | `[SYSTEM.DATA]` |
| `config.universe_computation_timeout_sec < 1` | Fatal (at startup) | Pydantic validation rejects, fail-fast before any socket | — | — |
| Strategy not a `BaseUniverseStrategy` subclass (CLI) | Fatal (at CLI time) | Exit code 1, log error indicating wrong base class | ERROR | `[STRATEGY.EXEC]` |
| `--start` >= `--end` date range validation (CLI) | Fatal (at CLI time) | Exit code 1, log date range error | ERROR | `[SYSTEM.DATA]` |
| `metadata` JSON exceeds 1 MB | Advisory | Log WARNING (observability), do NOT reject | WARNING | `[SYSTEM.DATA]` |
| No `t+1` trading day for final rebalance date | Expected | Drop that rebalance date, log WARNING | WARNING | `[SYSTEM.DATA]` |
| IS or OOS period has < 3 rebalance dates | Advisory | Log WARNING (metrics may be unreliable), proceed | WARNING | `[SYSTEM.DATA]` |
| Zero-volume day on rebalance execution date | Expected | Use forward-filled close as fill price, log WARNING | WARNING | `[SYSTEM.DATA]` |

### Exception Hierarchy

No new exception classes are introduced. Feature 8.1 uses:
- `ValueError` — for universe file validation, insufficient rebalance dates, and all input constraint violations.
- `FileNotFoundError` — for missing universe definition files.
- `pydantic.ValidationError` — for `PortfolioTarget` and `UniverseBacktestResult` validation failures (caught, not raised to caller).

Strategy-side exceptions during `generate_portfolio()` are caught by the adapter and treated as skipped rebalances — they never propagate to the CLI.

### 50% Abort Guard — Precise Counting Rules

The abort guard counts **only** rebalances where `generate_portfolio()` was actually invoked and either:
- Raised an exception, or
- Produced output that failed `PortfolioTarget.model_validate()`

It does **not** count:
- Timeout-exceeded rebalances (these used the result successfully)
- Rebalance dates dropped because no `t+1` fill date exists
- The final dropped rebalance (never attempted)

Abort threshold: `exception_count > floor(executed_rebalance_count * 0.5)`

---

## Testing Strategy

### Dual Testing Approach

**Property-based tests (Hypothesis)**: Verify universal correctness properties across randomized inputs. Each property test runs a minimum of 100 iterations with Hypothesis's default settings. Tests tagged with feature and property number.

**Unit tests (pytest)**: Verify specific examples, edge cases, integration points, and error conditions. Cover the concrete scenarios that property tests handle in aggregate.

### PBT Applicability Assessment

Feature 8.1 is well-suited for property-based testing:
- Pure functions with clear input/output: `PortfolioTarget` validation, turnover computation, IS/OOS split, slippage computation.
- Universal invariants: weight sum ≤ 1.0, turnover in [0, 1], defensive copy isolation.
- Large input space: arbitrary position dicts, arbitrary symbol lists, arbitrary equity curves.
- Cost-effective: all operations are in-memory NumPy/Pandas — 100+ iterations are cheap.

### Property Test Configuration

- Library: **Hypothesis** (already in project, `.hypothesis/` directory present)
- Minimum iterations: 100 per property
- Tag format: `# Feature: universe-strategy-backtest-adapter, Property N: <property_text>`
- Each correctness property from the design maps to exactly one Hypothesis test

### Property Test Plan

| Property # | Test Function | Hypothesis Strategies | Key Assertion |
|---|---|---|---|
| 1 | `test_portfolio_target_round_trip` | Generate valid positions dicts, confidence, metadata | `model_validate(model_dump(pt)) == pt` |
| 2 | `test_portfolio_target_weight_invariants` | Generate position dicts (valid + invalid) | Valid: all invariants hold. Invalid: `ValidationError` raised |
| 3 | `test_universe_file_round_trip` | Generate valid/invalid universe content dicts | Valid: parsed symbols match. Invalid: `ValueError` raised |
| 4 | `test_parameters_defensive_copy` | Generate random `dict[str, float]` | Mutation of returned dict doesn't affect internal state |
| 5 | `test_universe_symbols_validation` | Generate symbol lists (valid + boundary + invalid) | Valid: instantiation succeeds. Invalid: `ValueError` |
| 6 | `test_turnover_identical_portfolios_zero` | Generate weight vectors | Identical portfolios → turnover = 0. Turnover always in [0, 1] |
| 7 | `test_annualized_turnover_scaling` | Generate mean_turnover floats + frequency | `annualized == mean * factor` |
| 8 | `test_slippage_adverse` | Generate open prices + slippage bps | BUY fill > open, SELL fill < open |
| 9 | `test_is_oos_split_deterministic` | Generate n (≥2) + ratio (0,1) | `boundary == floor(n * (1 - ratio))`, neither partition empty |
| 10 | `test_turnover_evaluator_threshold` | Generate turnover values + thresholds | `val > threshold` ⟺ discard. Missing/NaN/Inf → pass |
| 11 | `test_determinism_verification` | Provide deterministic + non-deterministic strategy stubs | Deterministic → True, non-deterministic → False |
| 12 | `test_result_model_list_lengths` | Generate triples of lists with matched/mismatched lengths | Matched → valid. Mismatched → `ValidationError` |
| 13 | `test_migration_idempotent` | Run migration 1-3 times on same DB | Column exists, no error, default = 'single_symbol' |

### Unit Test Plan

| Test Area | Test Cases | Key Assertions |
|---|---|---|
| **BaseUniverseStrategy ABC** | Missing abstract method raises `TypeError`; valid subclass instantiates; `on_fill()` returns None | ABC enforcement, constructor behavior |
| **PortfolioTarget edge cases** | Empty positions (valid); exactly 500 entries (valid); 501 entries (rejected); weight sum exactly 1.0 (valid); single NaN weight (rejected) | Boundary cases not covered by property generators |
| **load_universe()** | Valid YAML; valid JSON; file not found; empty file; list instead of dict; missing `symbols` key; extra keys; whitespace in symbols; 20-char max symbol | Each error path produces a descriptive message |
| **UniverseBacktestAdapter.run()** | 3-symbol daily rebalance with known prices → verify equity curve, turnover, cost; single-symbol universe; all symbols missing → error result; generate_portfolio raises → skip rebalance; >50% failures → abort | End-to-end adapter behavior with controlled data |
| **Next-open convention** | Verify fill prices use `t+1` open, not `t` close or `t+1` close | Lookahead prevention |
| **TurnoverEvaluator** | Threshold = 12.0, turnover = 11.9 → pass; 12.1 → discard; missing key → pass; NaN → pass; Inf → pass | Boundary and edge cases |
| **Validation gate** | Universe strategy with bad `rebalance_frequency` → violation; bad `universe_symbols` → violation; `generate_portfolio` method missing → violation; AST scan catches banned import | Gate-by-gate verification |
| **FORBIDDEN_IMPORT_PREFIXES** | Assert tuple equals `("src.gateway", "src.execution", "src.backtest")` | S-1 fix verification |
| **Registry migration** | New DB has column; legacy DB gains column; re-run is no-op | Schema correctness |
| **CLI** | `--strategy` not a universe strategy → exit 1; `--universe` not found → exit 1; `--start >= --end` → exit 1; successful run prints summary | CLI argument handling |
| **Config** | `universe_computation_timeout_sec = None` accepted; `= 0` rejected; `rebalance_fixed_cost_usd = -1` rejected | Pydantic validation |

### Test File Layout

```
tests/unit/strategy/
├── test_base_universe.py          # BaseUniverseStrategy ABC + load_universe()
├── test_models_portfolio.py       # PortfolioTarget + PortfolioTargetDict
├── test_validation_gate_universe.py  # Universe strategy validation gate extensions

tests/unit/backtest/
├── test_universe_adapter.py       # UniverseBacktestAdapter + UniverseBacktestResult
├── test_evaluation_turnover.py    # TurnoverEvaluator + EVALUATOR_REGISTRY extension

tests/unit/core/
├── test_config_universe.py        # BacktestConfig new fields (may merge into existing test_config.py)

tests/unit/cli/
├── test_cmd_universe_backtest.py  # CLI subcommand tests
```

### Coverage Target

All new modules (`base_universe.py`, `universe_adapter.py`, additions to `models.py`, `evaluation.py`, `validation_gate.py`, `config.py`) — **80% line coverage minimum** per tech_constraints.md §5 (standard path for backtest modules).

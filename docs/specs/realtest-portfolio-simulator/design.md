# Design Document — RealTest-Style Portfolio Simulator (Feature 9.7)

## Overview

The Portfolio Simulator is a single-pass, bar-by-bar simulation engine that lives in `src/backtest/portfolio_simulator.py`. It reads OHLCV data from `ParquetStore`, processes config-driven strategies (`SimulationConfig` Pydantic models), and produces trade-by-trade output compatible with downstream analysis tools (Monte Carlo 9.3, MAE/MFE 9.5, reporting 3.5, metrics).

The engine is additive — it does NOT replace vectorbt or Zipline. It fills a distinct niche: cross-symbol ranking at each bar, integrated position sizing, configurable fill models, and portfolio-level capital constraints during simulation. Strategies are defined as YAML configuration objects, not Python classes.

### Key Architectural Properties

- **Precomputation**: All indicator arrays computed once per symbol before the simulation loop starts. The loop indexes into precomputed arrays — no per-bar recomputation.
- **Composition over inheritance**: `PortfolioSimulator` composes `ParquetStore`, `MetricsCalculator`, ranking functions, and sizing rule models via constructor injection. No deep class hierarchies.
- **Research-only**: No imports from `src/gateway/`, `src/execution/`, `src/dashboard/`, `src/notifications/`. No async. No threading.
- **Deterministic**: Byte-identical output for identical inputs. No unseeded RNG. No I/O during the simulation loop.

---

## Architecture

### Module Architecture

**Files Created:**

| File | Responsibility |
|------|---------------|
| `src/backtest/portfolio_simulator.py` | `PortfolioSimulator` class, `SimulationConfig` models, `OpenPosition` dataclass, simulation loop, fill logic, exit handling, persistence |
| `src/core/errors.py` (modified) | Add `SimulationError` exception class |
| `src/backtest/__init__.py` (modified) | Re-export new public names |

**Files Read (not modified):**

| File | Usage |
|------|-------|
| `src/data/historical/parquet_store.py` | `ParquetStore.read()` for OHLCV data |
| `src/indicators/core.py` | All 10 indicator functions |
| `src/indicators/adapter.py` | `DataFrameAdapter.extract()` for column extraction |
| `src/core/ranking.py` | `momentum_score`, `strength_score`, `vol_adj_return_score`, `compute_composite_score` |
| `src/backtest/sizing_rules.py` | `SizingRuleConfig` union + individual rule models |
| `src/backtest/metrics.py` | `MetricsCalculator.compute_all()` |
| `src/backtest/_numpy_fallback.py` | `TRADE_RECORD_DTYPE` for downstream conversion |
| `src/backtest/trade_analysis.py` | `adapt_from_numpy()` for MAE/MFE compatibility |
| `src/core/const.py` | `BAR_SIZE_MINUTES`, `RANKING_DEFAULT_LOOKBACK`, `VALID_BAR_SIZES` |
| `src/core/config.py` | `SystemConfig`, `BacktestConfig`, `TransactionCostConfig` |

### Class Hierarchy

```
PortfolioSimulator           — main engine (composition, no inheritance)
  ├── SimulationConfig       — Pydantic model (strategy definition)
  │   ├── IndicatorCondition — Pydantic model (single entry/exit condition)
  │   │   ├── IndicatorRef   — Pydantic model (indicator operand)
  │   │   └── float          — numeric constant operand (discriminated union)
  │   ├── ExitStopConfig     — Pydantic model (stop-loss definition)
  │   ├── ExitLimitConfig    — Pydantic model (profit-target definition)
  │   ├── RankingConfig      — Pydantic model (ranking expression)
  │   └── SizingRuleConfig   — existing union from sizing_rules.py
  ├── OpenPosition           — mutable dataclass (position tracking)
  ├── SimulationResult       — frozen Pydantic model (run output)
  └── SimulationTradeRecord  — NumPy structured dtype + converter functions
```

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/data/historical/parquet_store.py` | OHLCV DataFrame | `ParquetStore.read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame \| None` | DataFrame with `open`, `high`, `low`, `close`, `volume` columns + optional `synthetic`, UTC DatetimeIndex. Returns `None` if file absent. | ✅ Verified L158-188 |
| `src/indicators/adapter.py` | 1-D float64 array | `DataFrameAdapter.extract(df: pd.DataFrame, column: str) -> NDArray[np.float64]` static method | Contiguous copy, float64 dtype | ✅ Verified L52 |
| `src/indicators/core.py` | Indicator arrays | Direct function calls (10 functions). Single-output: `sma(data, period)`, `ema(data, period)`, `rsi(data, period)`, `atr(high, low, close, period)`, `adx(high, low, close, period)`, `obv(close, volume)`, `vwap(price, volume, session_start_indices=None)`. Multi-output: `macd(data, fast_period=12, slow_period=26, signal_period=9) -> tuple[3]`, `bollinger_bands(data, period=20, num_std=2.0) -> tuple[3]`, `stochastic(high, low, close, k_period=14, d_period=3) -> tuple[2]` | NDArray[np.float64] or tuple of NDArrays | ✅ Verified all 10 signatures |
| `src/core/ranking.py` | Scoring scalars | `momentum_score(close, period) -> np.float64`, `strength_score(high, low, close, rsi_period, adx_period=None) -> np.float64`, `vol_adj_return_score(high, low, close, atr_period, return_period=None) -> np.float64`, `compute_composite_score(close, high, low, weights, lookback_periods) -> float` | np.float64 or float scalar. Returns 0.0 on all edge cases (short array, NaN, zero denominator) | ✅ Verified all 4 signatures |
| `src/backtest/sizing_rules.py` | Sizing rule config | `SizingRuleConfig = FixedFractionalRule \| ATRScaledRule \| VolatilityTargetingRule \| FractionalKellyRule`. All frozen Pydantic `BaseModel` with typed fields. | Discriminated union on `rule_type` Literal field | ✅ Verified |
| `src/core/const.py` | Constants | `BAR_SIZE_MINUTES: dict[str, float]`, `RANKING_DEFAULT_LOOKBACK: int = 14`, `VALID_BAR_SIZES: frozenset[str]` | Immutable dicts/frozenset | ✅ Verified |
| `src/core/config.py` | Config models | `SystemConfig.backtest: BacktestConfig` → `default_slippage_bps: int` (default 2), `transaction_costs: dict[str, TransactionCostConfig]`. `TransactionCostConfig`: `model: str`, `rate: float`, `minimum: float`, `maximum_pct: float` | Frozen Pydantic models | ✅ Verified |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/backtest/metrics.py` | Equity curve + trades | `MetricsCalculator().compute_all(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] \| None = None, trade_records: NDArray[np.float64] \| None = None, bar_duration_minutes: float = 5.0, close: NDArray[np.float64] \| None = None) -> dict[str, float]` | Returns dict of metric name → float. `trade_records` must be `TRADE_RECORD_DTYPE` structured array. | ✅ Verified L516-556 |
| `src/backtest/monte_carlo.py` | Trade PnLs | `MonteCarloSimulator().run(trade_pnls: NDArray[np.float64] \| None = None, trade_records: NDArray[np.float64] \| None = None, ...) -> MonteCarloResult` | Accepts 1-D float64 trade PnL array OR `TRADE_RECORD_DTYPE` structured array | ✅ Verified L1110 |
| `src/backtest/trade_analysis.py` | Trade records | `adapt_from_numpy(trade_records: NDArray, close_prices: NDArray[np.float64], side: str \| list[str], quantity: float = 1.0) -> list[TradeRecord]` | Requires `TRADE_RECORD_DTYPE` array + separate `close_prices` array + per-trade `side` list + `quantity`. Validates `entry_bar < exit_bar`, non-finite, positive prices. | ✅ Verified L1170-1230 |
| `src/backtest/_numpy_fallback.py` | TRADE_RECORD_DTYPE | Import constant | `np.dtype([("entry_bar", np.int64), ("exit_bar", np.int64), ("entry_price", np.float64), ("exit_price", np.float64), ("pnl", np.float64), ("return_pct", np.float64), ("duration_bars", np.int64)])` — 7 fields | ✅ Verified L37-45 |
| `research.py` | CLI integration | `simulate` subcommand calls `PortfolioSimulator.run()` | Returns `SimulationResult` Pydantic model | PLANNED — CLI handler added by this feature |
| `strategy_registry.sqlite` | `simulation_runs` table | SQLite INSERT via `sqlite3` | See DDL in Database/Ledger Schemas section | PLANNED — new table |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `simulation_runs` | INSERT (append-only, never overwrite) | On simulation completion (both success and error) |

**Note on `vol_adj_return_score` signature**: The prompt text listed the parameter order as `(close, high, low, atr_period, roc_period)`. The actual code signature is `(high, low, close, atr_period, return_period)`. The design uses the real signature.

---

## Components and Interfaces

### 1. PortfolioSimulator

The main engine class. Constructor-injected with all dependencies.

```python
class PortfolioSimulator:
    """Bar-by-bar portfolio simulation engine with cross-symbol ranking.

    Reads OHLCV data from ParquetStore, evaluates config-driven strategies,
    enforces portfolio-level capital constraints, and produces trade-by-trade
    output compatible with downstream analysis tools.

    No imports from src/gateway/, src/execution/, src/dashboard/, src/notifications/.
    """

    def __init__(
        self,
        parquet_store: ParquetStore,
        system_config: SystemConfig,
        registry_db_path: Path | None = None,
    ) -> None: ...

    def run(
        self,
        strategies: list[SimulationConfig] | SimulationConfig,
        symbols: list[str],
        bar_size: str,
        sec_type: str = "STK",
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float = 100_000.0,
        max_positions: int = 20,
        max_positions_per_strategy: int | None = None,
        max_position_pct: float = 100.0,
        label: str | None = None,
    ) -> SimulationResult: ...
```

**Internal methods** (private, not part of public API):

```python
    def _load_and_validate_data(
        self,
        symbols: list[str],
        sec_type: str,
        bar_size: str,
        start_date: str | None,
        end_date: str | None,
    ) -> dict[str, pd.DataFrame]: ...

    def _align_dataframes(
        self,
        symbol_data: dict[str, pd.DataFrame],
    ) -> tuple[dict[str, pd.DataFrame], pd.DatetimeIndex]: ...

    def _precompute_indicators(
        self,
        strategies: list[SimulationConfig],
        symbol_data: dict[str, pd.DataFrame],
    ) -> dict[str, dict[str, NDArray[np.float64]]]: ...

    def _build_indicator_dispatch(self) -> dict[str, Callable[..., Any]]: ...

    def _evaluate_entry_signal(
        self,
        condition: IndicatorCondition,
        indicator_cache: dict[str, NDArray[np.float64]],
        bar_idx: int,
    ) -> bool: ...

    def _evaluate_exit_conditions(
        self,
        position: OpenPosition,
        strategy: SimulationConfig,
        bar_data: dict[str, float],
        indicator_cache: dict[str, NDArray[np.float64]],
        bar_idx: int,
    ) -> tuple[bool, str, float]: ...

    def _compute_position_size(
        self,
        strategy: SimulationConfig,
        symbol: str,
        fill_price: float,
        equity: float,
        indicator_cache: dict[str, NDArray[np.float64]],
        bar_idx: int,
        max_position_pct: float,
        completed_trades: list[dict[str, float]],
    ) -> float: ...

    def _compute_ranking_score(
        self,
        strategy: SimulationConfig,
        symbol: str,
        symbol_data: dict[str, pd.DataFrame],
        bar_idx: int,
    ) -> float: ...

    def _apply_slippage(
        self,
        price: float,
        is_buy: bool,
        slippage_bps: int,
    ) -> float: ...

    def _compute_commission(
        self,
        quantity: float,
        price: float,
        sec_type: str,
    ) -> float: ...

    def _persist_run(
        self,
        result: SimulationResult,
    ) -> bool: ...
```

### 2. Indicator Dispatch Table

Built once at simulation init. Maps indicator name strings to `src/indicators/core.py` functions. Serves as the indicator allowlist (Req 2 AC-7).

```python
INDICATOR_DISPATCH: dict[str, Callable[..., Any]] = {
    "sma": core.sma,           # (data, period) -> NDArray
    "ema": core.ema,           # (data, period) -> NDArray
    "rsi": core.rsi,           # (data, period) -> NDArray
    "macd": core.macd,         # (data, fast_period, slow_period, signal_period) -> tuple[3]
    "bollinger_bands": core.bollinger_bands,  # (data, period, num_std) -> tuple[3]
    "atr": core.atr,           # (high, low, close, period) -> NDArray
    "adx": core.adx,           # (high, low, close, period) -> NDArray
    "stochastic": core.stochastic,  # (high, low, close, k_period, d_period) -> tuple[2]
    "vwap": core.vwap,         # (price, volume, session_start_indices) -> NDArray
    "obv": core.obv,           # (close, volume) -> NDArray
}
```

**Multi-output selector mapping** (resolves output_selector string to tuple index):

```python
MULTI_OUTPUT_SELECTORS: dict[str, dict[str, int]] = {
    "macd": {"macd_line": 0, "signal_line": 1, "histogram": 2},
    "bollinger_bands": {"upper": 0, "middle": 1, "lower": 2},
    "stochastic": {"percent_k": 0, "percent_d": 1},
}
```

**Input column mapping** — each indicator function has a fixed set of required OHLCV columns:

```python
INDICATOR_INPUT_COLUMNS: dict[str, list[str]] = {
    "sma": ["close"],           # single column, configurable via IndicatorRef.column
    "ema": ["close"],
    "rsi": ["close"],
    "macd": ["close"],
    "bollinger_bands": ["close"],
    "atr": ["high", "low", "close"],  # fixed multi-column
    "adx": ["high", "low", "close"],
    "stochastic": ["high", "low", "close"],
    "vwap": ["close", "volume"],      # price + volume
    "obv": ["close", "volume"],
}
```

For single-column indicators (`sma`, `ema`, `rsi`, `macd`, `bollinger_bands`), the `IndicatorRef.column` field overrides which OHLCV column is used as the primary input (default: `"close"`). For multi-column indicators (`atr`, `adx`, `stochastic`, `vwap`, `obv`), the column inputs are fixed by the function signature.

### 3. Indicator Cache Key Convention

Precomputed indicator arrays are stored in a nested dict keyed by `(symbol, cache_key)` where `cache_key` is a deterministic string built from the indicator name, input columns, **alphabetically sorted** parameters, and output selector:

```
"{indicator_name}_{column}_{param1}={val1}_{param2}={val2}[_{output_selector}]"
```

Parameters are sorted by key name to ensure deterministic cache keys regardless of dict insertion order.

Examples:
- `"sma_close_period=10"` — SMA of close with period 10
- `"macd_close_fast_period=12_slow_period=26_signal_period=9_macd_line"` — MACD line
- `"rsi_close_period=14"` — RSI of close with period 14
- `"atr_high_low_close_period=14"` — ATR (fixed columns)

This deduplication prevents recomputing the same indicator array when multiple strategies or conditions reference identical parameters.

Additionally, `_precompute_indicators()` SHALL pre-extract the raw OHLCV arrays (`open`, `high`, `low`, `close`, `volume`) per symbol via `DataFrameAdapter.extract()` once and store them in the indicator cache under keys `"_raw_open"`, `"_raw_high"`, `"_raw_low"`, `"_raw_close"`, `"_raw_volume"`. These pre-extracted arrays are used by `_compute_ranking_score()` and `_compute_position_size()` to avoid redundant `DataFrameAdapter.extract()` calls during the simulation loop.

`_compute_ranking_score()` reads from the pre-extracted raw arrays in the indicator cache (e.g. `indicator_cache[symbol]["_raw_close"]`) rather than calling `DataFrameAdapter.extract()` per bar. This keeps the per-bar ranking cost O(1) for array lookup instead of O(N) for column extraction.

### 4. OpenPosition Dataclass

Mutable dataclass tracking a single open position.

```python
@dataclass
class OpenPosition:
    """Tracks a single open position during simulation.

    Mutable — fields updated as the position evolves.
    Dict-based lookup by (strategy_name, symbol) tuple key.
    """
    strategy_name: str
    symbol: str
    side: str              # "LONG" | "SHORT"
    quantity: float
    entry_price: float     # after slippage
    entry_bar: int         # index into common DatetimeIndex
    stop_price: float | None
    target_price: float | None
    ranking_score: float
    sizing_rule: str       # rule_type name
    capital_at_entry: float
    fill_model: str
    entry_commission: float
```

### 5. SimulationTradeRecord NumPy Dtype

Rich structured array dtype for per-trade output. 18 fields.

```python
SIMULATION_TRADE_DTYPE = np.dtype([
    ("strategy_name", "U64"),       # strategy name (max 64 chars)
    ("symbol", "U16"),              # ticker symbol
    ("side", "U5"),                 # "LONG" or "SHORT"
    ("entry_bar", np.int64),        # bar index
    ("exit_bar", np.int64),         # bar index
    ("entry_price", np.float64),    # after slippage
    ("exit_price", np.float64),     # after slippage
    ("quantity", np.float64),
    ("pnl", np.float64),           # after all costs
    ("return_pct", np.float64),
    ("duration_bars", np.int64),
    ("ranking_score", np.float64),
    ("sizing_rule", "U20"),         # rule type name
    ("capital_at_entry", np.float64),
    ("fill_model", "U10"),          # "NEXT_OPEN" | "SAME_CLOSE" | "LIMIT"
    ("exit_type", "U12"),           # "stop" | "limit" | "rule" | "end_of_data"
    ("commission", np.float64),     # entry + exit combined
    ("slippage_cost", np.float64),  # total adverse adjustment in dollars
])
```

**Converter functions:**

```python
def to_trade_records(
    sim_trades: NDArray,
) -> NDArray:
    """Convert SimulationTradeRecord array to TRADE_RECORD_DTYPE.

    Extracts the 7 fields required by downstream consumers:
    entry_bar, exit_bar, entry_price, exit_price, pnl, return_pct, duration_bars.
    """

def to_trade_pnls(
    sim_trades: NDArray,
) -> NDArray[np.float64]:
    """Extract 1-D trade PnL array for MonteCarloSimulator.run()."""

def to_trade_analysis_input(
    sim_trades: NDArray,
    close_prices: NDArray[np.float64],
) -> tuple[NDArray, list[str], NDArray[np.float64]]:
    """Return (TRADE_RECORD_DTYPE array, sides list, close_prices) for adapt_from_numpy().

    The sides list is extracted from the 'side' field of each trade record.
    close_prices is passed through unchanged for MAE/MFE excursion computation.
    """
```

---

## Data Models

### SimulationConfig

```python
class IndicatorRef(BaseModel):
    """Reference to an indicator function for use as a condition operand.

    Attributes:
        indicator: Name of the indicator function (must be in INDICATOR_DISPATCH).
        column: Primary OHLCV input column (default: "close"). Only used for
            single-column indicators (sma, ema, rsi, macd, bollinger_bands).
            Multi-column indicators (atr, adx, stochastic, vwap, obv) use
            fixed column sets per their function signatures.
        params: Numeric parameters passed to the indicator function (e.g. period=14).
        output_selector: Required for multi-output indicators (macd, bollinger_bands,
            stochastic). Selects which output array to use.
    """
    model_config = {"frozen": True, "strict": True}

    indicator: str
    column: str = "close"
    params: dict[str, int | float] = Field(default_factory=dict)
    output_selector: str | None = None


class IndicatorCondition(BaseModel):
    """A single entry or exit condition using the named-operand model.

    The `left` operand is always an indicator reference.
    The `right` operand is either an indicator reference (for cross rules)
    or a numeric constant (for threshold rules).

    Pydantic discriminated union on the `right` field:
    - If `rule` is "cross_above" or "cross_below" → `right` must be IndicatorRef.
    - If `rule` is "threshold_above" or "threshold_below" → `right` must be float.
    """
    model_config = {"frozen": True, "strict": True}

    left: IndicatorRef
    right: IndicatorRef | float
    rule: Literal["cross_above", "cross_below", "threshold_above", "threshold_below"]


class ExitStopConfig(BaseModel):
    """Stop-loss configuration.

    Modes:
    - "atr": stop = entry ± ATR × multiplier (sign depends on direction)
    - "pct": stop = entry × (1 ∓ pct/100) (sign depends on direction)
    - "fixed": stop = entry ∓ offset (sign depends on direction)
    - "absolute": stop = price (fixed price level)

    Only the field matching the selected mode is required; others default to None.
    A model validator enforces that the active mode's field is set.
    """
    model_config = {"frozen": True, "strict": True}

    mode: Literal["atr", "pct", "fixed", "absolute"]
    multiplier: float | None = Field(default=2.0, gt=0.0)   # ATR mode
    pct: float | None = Field(default=None, gt=0.0)          # Pct mode
    offset: float | None = Field(default=None, gt=0.0)       # Fixed mode
    price: float | None = Field(default=None, gt=0.0)        # Absolute mode

    @model_validator(mode="after")
    def _validate_active_mode_field(self) -> Self:
        """Enforce that the active mode's required field is set."""
        field_map = {"atr": "multiplier", "pct": "pct", "fixed": "offset", "absolute": "price"}
        required_field = field_map[self.mode]
        if getattr(self, required_field) is None:
            raise ValueError(f"mode={self.mode!r} requires {required_field} to be set (got None)")
        return self


class ExitLimitConfig(BaseModel):
    """Profit-target configuration. Same modes as ExitStopConfig."""
    model_config = {"frozen": True, "strict": True}

    mode: Literal["atr", "pct", "fixed", "absolute"]
    multiplier: float | None = Field(default=3.0, gt=0.0)   # ATR mode
    pct: float | None = Field(default=None, gt=0.0)          # Pct mode
    offset: float | None = Field(default=None, gt=0.0)       # Fixed mode
    price: float | None = Field(default=None, gt=0.0)        # Absolute mode

    @model_validator(mode="after")
    def _validate_active_mode_field(self) -> Self:
        """Enforce that the active mode's required field is set."""
        field_map = {"atr": "multiplier", "pct": "pct", "fixed": "offset", "absolute": "price"}
        required_field = field_map[self.mode]
        if getattr(self, required_field) is None:
            raise ValueError(f"mode={self.mode!r} requires {required_field} to be set (got None)")
        return self


class RankingConfig(BaseModel):
    """Ranking expression for entry candidate prioritisation.

    Maps to src/core/ranking.py scoring functions.
    """
    model_config = {"frozen": True, "strict": True}

    score: Literal["momentum", "strength", "vol_adj_return", "composite"] = "momentum"
    period: int = Field(default=14, ge=1)
    weights: dict[str, float] = Field(default_factory=dict)       # composite only
    lookback_periods: dict[str, int] = Field(default_factory=dict) # composite only


class LimitPriceConfig(BaseModel):
    """Limit price for LIMIT fill model entries."""
    model_config = {"frozen": True, "strict": True}

    mode: Literal["fixed", "offset_pct"]
    price: float | None = None        # fixed mode
    offset_pct: float | None = None   # offset_pct mode: entry at close * (1 - offset_pct/100) for BUY


class SimulationConfig(BaseModel):
    """Complete strategy definition as a configuration object.

    Pydantic strict=True validates all fields at instantiation.
    Serializable to/from JSON via model_dump_json()/model_validate_json().
    """
    model_config = {"frozen": True, "strict": True}

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$", min_length=1, max_length=64)
    direction: Literal["long", "short", "both"] = "long"
    entry_setup: list[IndicatorCondition] = Field(min_length=1)
    entry_rank: RankingConfig = Field(default_factory=RankingConfig)
    quantity: SizingRuleConfig | None = None  # None = all-in sizing
    exit_rule: list[IndicatorCondition] | None = None
    exit_stop: ExitStopConfig | None = None
    exit_limit: ExitLimitConfig | None = None
    fill_model: Literal["NEXT_OPEN", "SAME_CLOSE", "LIMIT"] = "NEXT_OPEN"
    limit_price: LimitPriceConfig | None = None
    atr_period: int = Field(default=14, ge=1)  # ATR period for stop/target computation
```

**Validators on SimulationConfig:**

```python
    @model_validator(mode="after")
    def _validate_indicator_names(self) -> Self:
        """Verify all indicator names are in INDICATOR_DISPATCH (Req 2 AC-7)."""

    @model_validator(mode="after")
    def _validate_multi_output_selectors(self) -> Self:
        """Verify multi-output indicators have output_selector (Req 2 AC-8)."""

    @model_validator(mode="after")
    def _validate_limit_fill_model(self) -> Self:
        """Verify LIMIT fill_model has limit_price defined (Req 7 AC-1)."""

    @model_validator(mode="after")
    def _validate_cross_rule_operands(self) -> Self:
        """Verify cross rules have IndicatorRef right, threshold rules have float right."""
```

### SimulationResult

```python
class SimulationResult(BaseModel):
    """Frozen output of a simulation run."""
    model_config = {"frozen": True}

    run_id: str                          # UUID4
    label: str | None
    strategies: list[SimulationConfig]
    symbols: list[str]
    bar_size: str
    sec_type: str
    start_date: str | None               # ISO 8601
    end_date: str | None                 # ISO 8601
    initial_capital: float
    final_equity: float
    num_bars: int
    num_trades: int
    equity_curve: list[float]            # serializable (from NDArray)
    metrics: dict[str, float]
    per_strategy_metrics: dict[str, dict[str, float]]
    trade_records_list: list[dict[str, object]]  # serializable trade records
    started_at: str                      # ISO 8601 UTC
    completed_at: str                    # ISO 8601 UTC
    duration_seconds: float
    persisted: bool
    status: str                          # "completed" | "error"
    error_message: str | None
```

The `SimulationResult` also carries non-serialized NumPy arrays accessible via properties:

```python
    @property
    def equity_curve_array(self) -> NDArray[np.float64]:
        """Equity curve as NumPy float64 array."""
        return np.array(self.equity_curve, dtype=np.float64)

    @property
    def trade_pnls_array(self) -> NDArray[np.float64]:
        """1-D trade PnL array for MonteCarloSimulator."""
        return np.array([t["pnl"] for t in self.trade_records_list], dtype=np.float64)
```

---

## Thread Boundary Compliance

Not applicable — Feature 9.7 is research-only. No async, no threading, no janus queue, no ibapi connections. The simulator runs synchronously in the `research.py` process. All data access is via `ParquetStore.read()` (file I/O) and `sqlite3` (local DB).

---

## Database/Ledger Schemas

### simulation_runs Table (strategy_registry.sqlite)

```sql
CREATE TABLE IF NOT EXISTS simulation_runs (
    run_id TEXT PRIMARY KEY,
    run_label TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    duration_seconds REAL NOT NULL,
    config_json TEXT NOT NULL,
    symbols_json TEXT NOT NULL,
    bar_size TEXT NOT NULL,
    sec_type TEXT NOT NULL,
    start_date TEXT,
    end_date TEXT,
    initial_capital REAL NOT NULL,
    final_equity REAL NOT NULL,
    num_trades INTEGER NOT NULL,
    metrics_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'completed',
    error_message TEXT
);
```

- INSERT-only: each run gets a new UUID4 row. No updates, no deletes.
- `config_json`: JSON array of `SimulationConfig.model_dump()` dicts.
- `symbols_json`: JSON array of symbol strings.
- `metrics_json`: JSON dict of metric name → float from `MetricsCalculator.compute_all()`.

---

## Configuration Schema

No new `config.yaml` keys. The simulator reads existing keys:

| Config Key | Usage |
|---|---|
| `backtest.default_slippage_bps` | Default slippage in basis points (default: 2) |
| `backtest.transaction_costs` | Per-asset-class commission model |

Run-level parameters (`initial_capital`, `max_positions`, `max_position_pct`) are passed as arguments to `PortfolioSimulator.run()`, not stored in config.yaml. This keeps the simulator stateless per-invocation.

---

## Error Handling

| Error | Classification | Recovery Action |
|---|---|---|
| `SimulationConfig` invalid fields | Fatal (pre-simulation) | Raise `ValidationError` — simulation does not start |
| Symbol not in ParquetStore | Recoverable | Log WARNING, exclude symbol. If ALL symbols excluded → raise `SimulationError` |
| Missing OHLCV columns in DataFrame | Fatal (pre-simulation) | Raise `SimulationError` with symbol name and missing columns |
| Zero/negative prices in OHLCV | Fatal (pre-simulation) | Raise `SimulationError` with symbol and first offending bar |
| Non-monotonic DatetimeIndex | Fatal (pre-simulation) | Raise `SimulationError` with symbol and first out-of-order timestamp (EC-16) |
| Duplicate timestamps | Fatal (pre-simulation) | Raise `SimulationError` with symbol and first duplicate (EC-17) |
| Non-UTC or naive DatetimeIndex | Fatal (pre-simulation) | Raise `SimulationError` (EC-18) |
| Indicator computation exception | Recoverable (per-bar) | Log WARNING, skip that symbol for that bar |
| NaN/Inf indicator output at bar | Recoverable (per-bar) | Log DEBUG, skip signal evaluation for that (strategy, symbol) pair |
| Zero ATR at entry (sizing fails) | Recoverable (per-bar) | Log DEBUG, skip entry |
| Zero/negative/NaN position size | Recoverable (per-bar) | Log DEBUG, skip entry |
| Capital exhausted for entry | Recoverable (per-bar) | Log DEBUG, skip entry |
| Max positions reached | Recoverable (per-bar) | Skip all pending entries for this bar |
| LIMIT order not filled | Recoverable (per-bar) | Cancel order, return reserved capital |
| Signal at final bar (NEXT_OPEN) | Recoverable | Discard pending entry (no next bar exists) |
| SQLite persistence failure | Recoverable | Log WARNING, set `persisted=False`, return in-memory results |
| Memory budget estimate > 2 GB | Informational | Log WARNING, proceed with simulation |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture MUST NOT preclude scaling to 100+ without structural refactoring)
- Maximum concurrent strategies: 10 (same scalability principle applies)
- Single operator (no multi-tenant)
- Single broker (IBKR only — data from ParquetStore)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code without `sys.platform` guards.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency — N/A (research-only, synchronous execution)
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC)
- [x] File-based logging (no ELK stack, no Datadog)
- [x] Headless-capable (no GUI dependencies, no interactive prompts)

### Complexity Budget
- [x] No abstract factory patterns — direct instantiation of indicator functions via dispatch dict
- [x] No plugin discovery mechanisms — 10 indicators hardcoded in dispatch table
- [x] No generic middleware chains — explicit function calls
- [x] No event bus abstractions — direct loop iteration
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — ibapi data via ParquetStore only

---

## Forward-Compatibility Check (§9a)

| Later Feature | Dependency on 9.7 | How this design accommodates it |
|---|---|---|
| **9.9 — Execution Timing Choice** | Modifies `portfolio_simulator.py` fill logic | `fill_model` is a string Literal field on `SimulationConfig`. Fill logic uses a single `_resolve_fill_price()` method that branches on the `fill_model` value. Adding new fill modes requires only: (1) extending the Literal type, (2) adding a branch in `_resolve_fill_price()`. No structural changes needed. |
| **6.2 — Dashboard** | Displays simulation results | `SimulationResult` is a Pydantic model with all fields serializable to JSON. `simulation_runs` table is queryable. Dashboard can read results without importing the simulator. |
| **6.2b — Backtest Assumptions Config Page** | Per-strategy research config | `SimulationConfig` is serializable to JSON/YAML. The `fill_model`, slippage, and commission settings are explicit fields that a UI can expose as form inputs. |

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Closed Bars Only | COMPLIANT | Simulator processes fully closed bars from ParquetStore. No partial bar access. All signals at bar close t, entries filled at bar t+1 (NEXT_OPEN) or bar t close (SAME_CLOSE). |
| ☑ 1-Minute Atomic Baseline | COMPLIANT | Simulator reads whatever bar size is configured. Uses `BAR_SIZE_MINUTES` from `src/core/const.py` for annualization. No hardcoded bar sizes. |
| ☑ UTC Normalization | COMPLIANT | Data validation rejects non-UTC DatetimeIndex (EC-18). All timestamps are UTC throughout. |
| ☑ Contiguous Index | COMPLIANT | Simulator aligns DataFrames to common DatetimeIndex and forward-fills gaps. Contiguity ensured by alignment step. |
| ☑ Parquet Filename Metadata | N/A | Simulator is a read-only consumer of ParquetStore. Does not write Parquet files. |
| ☑ Cross-Timeframe Verification | N/A | Simulator operates on a single bar size per run. No multi-timeframe aggregation. |
| ☑ Staleness Guard | N/A | Research-only, offline data. No live feed. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | N/A | Research-only. No broker connection. |
| ☐ 3-Policy Order Lifecycle | N/A | Simulated orders, not real orders. |
| ☐ GTC Bracket Children | N/A | Simulated brackets, not real brackets. |
| ☐ 10-Gate Risk Matrix | N/A | Simulator has its own capital/position constraints. Not the live risk gate. |
| ☐ Signal Freshness Windows | N/A | Offline simulation. No signal staleness. |
| ☐ No-Fly Zone (Close) | N/A | No real trading hours enforcement in simulation. |
| ☐ Daily Strategy Wake | N/A | Bar-by-bar simulation, not scheduled wake. |
| ☐ Write-Ahead Order Audit | N/A | No real orders. Persistence is post-simulation. |
| ☐ PermId Tracking | N/A | No broker order IDs in simulation. |
| ☐ Decimal Money Path | N/A | Research-only. `numpy.float64` per `tech_constraints.md` §1 Signal & Indicator Layer. |

---

## Test Boundary Design

No external dependencies. All tests use synthetic OHLCV DataFrames constructed in-memory. `ParquetStore` is injected via constructor and mocked in tests with a thin wrapper that returns pre-built DataFrames.

**Mock strategy:**
- `MockParquetStore`: Returns synthetic DataFrames from a dict. Implements `read(symbol, sec_type, bar_size) -> DataFrame | None`.
- No file system interaction in unit tests.
- `strategy_registry.sqlite` persistence tested with `":memory:"` SQLite connections.

**All tests run without any external connection or file system state.**

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Determinism

*For any* valid list of `SimulationConfig` objects, set of OHLCV DataFrames, initial capital, and symbol list, invoking `PortfolioSimulator.run()` twice with identical arguments SHALL produce byte-identical equity curves and trade records.

**Validates: Requirements 1.8**

### Property 2: Config round-trip

*For any* valid `SimulationConfig` object, serializing via `model_dump_json()` and deserializing via `model_validate_json()` SHALL produce an object that compares equal to the original via `==`.

**Validates: Requirements 2.6**

### Property 3: Equity invariant

*For any* bar index `t` in any simulation, `equity[t]` SHALL equal `cash + sum(position.quantity * close[symbol][t])` for all open positions at that bar.

**Validates: Requirements 1.4**

### Property 4: Exit-before-entry capital reuse

*For any* simulation where a position closes at bar `t` and a new entry would be considered at bar `t`, the capital freed by the exit SHALL be available for the new entry at that same bar.

**Validates: Requirements 1.2**

### Property 5: Signal rule semantics

*For any* indicator arrays `left` and `right`, a `cross_above` signal at bar `t` SHALL imply `left[t-1] <= right[t-1]` AND `left[t] > right[t]`. A `cross_below` signal at bar `t` SHALL imply `left[t-1] >= right[t-1]` AND `left[t] < right[t]`. A `threshold_above` at bar `t` SHALL imply `indicator[t] > threshold`. A `threshold_below` at bar `t` SHALL imply `indicator[t] < threshold`.

**Validates: Requirements 3.2**

### Property 6: Warmup suppression

*For any* simulation, no entry signal SHALL fire at any bar index less than the computed warmup end for that (strategy, symbol) pair, where warmup end is the first bar at which all referenced indicator outputs are non-NaN plus 1 for crossing rules.

**Validates: Requirements 3.3**

### Property 7: Single position per pair

*For any* bar in any simulation, there SHALL be at most one open position per (strategy_name, symbol) pair.

**Validates: Requirements 3.4**

### Property 8: Ranking order with deterministic tie-breaking

*For any* bar where multiple entry signals fire and capital is constrained, filled candidates SHALL have ranking scores greater than or equal to skipped candidates' scores. When scores are equal, filled candidates SHALL have lexicographically earlier symbol names than skipped candidates.

**Validates: Requirements 4.1, 4.4, 14.2**

### Property 9: Position size cap

*For any* entry in any simulation, `position_notional` (quantity × fill_price) SHALL not exceed `max_position_pct / 100.0 * equity_at_entry`.

**Validates: Requirements 5.3, 6.6**

### Property 10: Max positions limit

*For any* bar in any simulation, the total count of open positions across all strategies SHALL not exceed `max_positions`.

**Validates: Requirements 6.4**

### Property 11: Capital sufficiency

*For any* entry that is filled, the position notional plus estimated transaction costs SHALL not exceed the available capital at the time of fill.

**Validates: Requirements 6.7**

### Property 12: No lookahead (NEXT_OPEN)

*For any* entry with `fill_model == "NEXT_OPEN"`, the `entry_bar` in the trade record SHALL be strictly greater than the bar at which the signal fired.

**Validates: Requirements 7.2**

### Property 13: Exit priority

*For any* bar where multiple exit conditions trigger simultaneously for a single position, the chosen exit type SHALL follow the fixed priority order: `stop` > `limit` > `rule`.

**Validates: Requirements 8.1, 8.5**

### Property 14: Friction effect

*For any* simulation, running with `slippage_bps > 0` SHALL produce different PnL than running with `slippage_bps == 0` (given at least one trade is completed). Slippage is always adverse: BUY fills higher, SELL fills lower.

**Validates: Requirements 9.1**

### Property 15: PnL formula correctness

*For any* completed trade, `pnl` SHALL equal `(exit_price - entry_price) * quantity - commission - slippage_cost` for LONG trades, and `(entry_price - exit_price) * quantity - commission - slippage_cost` for SHORT trades, where `entry_price` and `exit_price` are post-slippage fill prices.

**Validates: Requirements 10.3, 15.2**

### Property 16: Trade record invariants

*For any* trade record in any simulation, `entry_bar >= 0`, `entry_bar < exit_bar`, `entry_price > 0`, `exit_price > 0`, and `quantity > 0`.

**Validates: Requirements 10.5**

### Property 17: Downstream compatibility

*For any* simulation that produces at least one trade, `to_trade_records()` SHALL produce a valid `TRADE_RECORD_DTYPE` structured array that is accepted by `adapt_from_numpy()` without raising `TradeAnalysisError`.

**Validates: Requirements 10.2**

### Property 18: Extra columns invariance

*For any* simulation, adding non-OHLCV columns to the input DataFrames SHALL not change the equity curve or trade records.

**Validates: Requirements 1.6**

### Property 19: Run ID uniqueness

*For any* two calls to `PortfolioSimulator.run()`, the returned `run_id` values SHALL be distinct UUID4 strings.

**Validates: Requirements 11.3**

---

## Testing Strategy

### Dual Testing Approach

- **Property tests (Hypothesis)**: Validate the 19 correctness properties above across randomly generated inputs. Minimum 100 iterations per property.
- **Unit tests (pytest)**: Specific examples, edge cases (EC-1 through EC-18), integration with MetricsCalculator, SQLite persistence, CLI argument parsing.

### Property-Based Testing (Hypothesis)

PBT is appropriate for this feature because:
- The simulator is a pure function (OHLCV data + config → trade records + equity curve). No external services.
- Universal properties (determinism, invariants, PnL formulas) hold across a wide input space.
- Input variation (different prices, configs, capital levels) reveals edge cases.

**Framework**: Hypothesis (already in the project's test dependencies).

**Tag format**: Each PBT test tagged with `# Feature: realtest-portfolio-simulator, Property N: <title>`.

**Custom Hypothesis strategies** to generate:
- `st_ohlcv_dataframe(min_bars, max_bars)` — generates valid OHLCV DataFrames with monotonic UTC index, positive prices, high >= low, open/close within [low, high].
- `st_simulation_config()` — generates valid SimulationConfig with random indicator conditions.
- `st_indicator_condition()` — generates valid IndicatorCondition with proper operand types.

### Unit Test Coverage

**Critical paths** (100% branch coverage target):
- Simulation loop: exit evaluation, entry evaluation, fill logic
- Position sizing: all 4 rules + edge cases (zero ATR, Kelly cold-start)
- Capital management: deduction, return, exhaustion
- Data validation: all 6 validation checks

**Standard paths** (80% line coverage target):
- CLI argument parsing and YAML loading
- SQLite persistence
- Converter functions (`to_trade_records`, `to_trade_pnls`, `to_trade_analysis_input`)

### Test File Location

```
tests/unit/backtest/test_portfolio_simulator.py        — unit + property tests
tests/unit/backtest/test_simulation_config.py          — Pydantic model validation
tests/unit/backtest/test_simulation_trade_records.py   — dtype + converter tests
```

---

## Simulation Loop Pseudocode

```
run(strategies, symbols, ...):
    # Phase 1: Validate configs (Pydantic)
    # Phase 2: Load and validate OHLCV data
    # Phase 3: Align DataFrames to common DatetimeIndex
    # Phase 4: Precompute ALL indicator arrays (vectorized, once per symbol)
    # Phase 5: Simulation loop
    for bar_idx in range(warmup_end, num_bars):
        # 5a. Evaluate EXIT conditions for all open positions
        for (strat, sym), position in list(open_positions.items()):
            triggered, exit_type, exit_price = _evaluate_exit_conditions(...)
            if triggered:
                close position → record trade → return capital to pool
        
        # 5b. Collect ENTRY candidates across all strategies/symbols
        candidates = []
        for strategy in strategies:
            for symbol in symbols:
                if (strategy.name, symbol) in open_positions:
                    continue  # suppress while position open
                if all entry_setup conditions fire:
                    score = _compute_ranking_score(...)
                    candidates.append((strategy, symbol, score))
        
        # 5c. RANK candidates (descending score, ties by symbol name)
        candidates.sort(key=lambda c: (-c.score, c.symbol))
        
        # 5d. Fill candidates in ranked order (capital + position limits)
        for strategy, symbol, score in candidates:
            if open_position_count >= max_positions:
                break
            if strategy_position_count >= max_positions_per_strategy:
                continue
            
            fill_price = _resolve_fill_price(strategy, symbol, bar_idx)
            quantity = _compute_position_size(...)
            notional = quantity * fill_price + commission
            
            if notional > available_capital:
                continue  # skip, don't reduce size
            
            open_positions[(strategy.name, symbol)] = OpenPosition(...)
            available_capital -= notional
        
        # 5e. Process pending LIMIT orders
        # 5f. Update equity curve: cash + mark-to-market all positions
    
    # Phase 6: Close remaining positions at final bar's close
    # Phase 7: Compute metrics via MetricsCalculator
    # Phase 8: Persist to SQLite (if registry_db_path provided)
    # Phase 9: Return SimulationResult
```

---

## Mermaid: Simulation Data Flow

```mermaid
flowchart TD
    A[ParquetStore.read] --> B[Load & Validate OHLCV]
    B --> C[Align to Common Index]
    C --> D[Precompute Indicator Arrays]
    D --> E[Simulation Loop]
    
    E --> F{For each bar}
    F --> G[Exit: Evaluate stops/targets/rules]
    G --> H[Entry: Collect candidates]
    H --> I[Rank by score]
    I --> J[Fill in ranked order]
    J --> K[Update equity curve]
    K --> F
    
    F -->|End of data| L[Close remaining positions]
    L --> M[MetricsCalculator.compute_all]
    M --> N[SimulationResult]
    N --> O[Persist to simulation_runs]
    N --> P[to_trade_records / to_trade_pnls]
    P --> Q[MonteCarloSimulator / adapt_from_numpy]
```

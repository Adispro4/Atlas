# Design Document — MAE/MFE Trade Analysis (Feature 9.5)

## Overview

This design specifies `src/backtest/trade_analysis.py` — a purely additive research module that computes Maximum Adverse Excursion (MAE) and Maximum Favorable Excursion (MFE) for historical trade records, generates scatter and distribution plots, and persists structured results to JSON + SQLite.

The module follows the `MonteCarloSimulator` constructor-injection pattern: `TradeAnalyzer(registry_db_path, output_dir)` with optional persistence/charting gated by `None` constructor params. It is invoked exclusively from `research.py trade-analysis` — no live-path interaction.

### NaN Handling Design Decision

The tolerant NaN approach (D-3) is authoritative for this design. Within a trade's holding period, `np.nanmin`/`np.nanmax` skip individual NaN bars. A trade is excluded only if ALL `high`/`low` values in its holding period are NaN. This supersedes the strict Requirement 3 AC 8 wording ("IF any high or low value…contains NaN…skip that trade") in favor of the more specific NFR-2 AC 2 ("handle NaN values…gracefully — NaN highs/lows…SHALL be excluded from the min/max scan using `np.nanmin` / `np.nanmax`") and the Edge Cases table ("Use `np.nanmin` / `np.nanmax` to skip NaN bars. If ALL bars…are NaN, set MAE = MFE = NaN"). Later, more-specific requirements take precedence.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/data/historical/parquet_store.py` | OHLCV price data | `ParquetStore.read(symbol, sec_type, bar_size) -> pd.DataFrame \| None` | UTC DatetimeIndex, lowercase columns (`open`, `high`, `low`, `close`, `volume`), optional `synthetic` column | ✅ Real code verified |
| `src/backtest/_numpy_fallback.py` | Trade records from vectorbt/NumPy simulation | Direct import of `TRADE_RECORD_DTYPE` structured array | `np.dtype([("entry_bar", int64), ("exit_bar", int64), ("entry_price", float64), ("exit_price", float64), ("pnl", float64), ("return_pct", float64), ("duration_bars", int64)])` — NO `side`, NO `quantity` | ✅ Real code verified |
| `src/backtest/vectorbt_screener.py` | VectorbtAdapter simulation output | `_run_vectorbt_simulation()` returns `(equity_curves_2d, trade_pnls_list, trade_records_list)` where `trade_records_list` contains `TRADE_RECORD_DTYPE` structured arrays | See TRADE_RECORD_DTYPE above. Direction column available via `portfolio.trades.records_readable["Direction"]` for mixed strategies. | ✅ Real code verified |
| `src/backtest/adhoc_builder.py` | Ad-hoc backtest results | `AdhocBacktestResult` Pydantic model (does NOT expose individual trade records) — adapter must accept `TRADE_RECORD_DTYPE` array + close + side directly from the runner, not from the result model | `AdhocBacktestResult` fields: `strategy_label`, `symbol`, `metrics`, `num_trades`, etc. | ✅ Real code verified |
| `src/indicators/core.py` | Indicator functions for entry-factor computation | Direct function call via dispatch table — `sma(data, period)`, `ema(data, period)`, `rsi(data, period)`, `macd(data, ...)`, `bollinger_bands(data, ...)`, `atr(high, low, close, period)`, `adx(high, low, close, period)`, `stochastic(high, low, close, ...)`, `vwap(price, volume, ...)`, `obv(close, volume)` | All accept `NDArray[np.float64]` (1-D), return `NDArray[np.float64]` (1-D or tuple for multi-output) | ✅ Real code verified |
| `src/indicators/adapter.py` | DataFrame-to-array extraction | `DataFrameAdapter.extract(df, column) -> NDArray[np.float64]` — static method, returns independent contiguous copy | Raises `KeyError` (column absent) or `TypeError` (can't cast to float64) | ✅ Real code verified |
| `src/core/const.py` | Bar size constants | Direct import of `BAR_PERIOD_SECONDS`, `VALID_BAR_SIZES`, `BAR_SIZE_MINUTES` | `dict[str, int]`, `frozenset[str]`, `dict[str, float]` respectively | ✅ Real code verified |
| `src/strategy/validation_gate.py` | Strategy class loading | `load_strategy_class(module_path: Path) -> type` — takes a `Path`, NOT a strategy name | Raises `FileNotFoundError`, `ImportError`, `TypeError` | ✅ Real code verified |
| `strategy_registry.sqlite` | Strategy metadata (optimized params, bar_size) | SQLite query: `SELECT optimized_parameters, metrics_json FROM strategies WHERE strategy_name = ?` | `optimized_parameters`: JSON string → `dict[str, float]`; `metrics_json`: JSON string → dict with optional `bar_size` key | Pattern verified from monte_carlo `_regenerate_trade_data()` |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `strategy_registry.sqlite` | Analysis summary row | SQLite INSERT into `trade_analysis_results` table | See §Database/Ledger Schemas | NEW table |
| `research/trade_analysis/{strategy_name}/{symbol}/` | JSON result + charts (PNG + HTML) | File system write via `pathlib.Path` | `TradeAnalysisResult.model_dump_json()` + plotly figure files | NEW output directory |
| Feature 6.2a (Signal Visualisation & Trade Plots) | Structured result data for dashboard display | `TradeAnalysisResult` Pydantic model + `trade_analysis_results` SQLite table | JSON-serializable Pydantic model | PLANNED — not yet implemented |
| `src/cli/research/commands.py` | CLI handler dispatches to `TradeAnalyzer` | Direct import + method call from `_cmd_trade_analysis()` | Returns `TradeAnalysisResult` | NEW handler function |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `trade_analysis_results` | INSERT (append-only, one row per analysis run) | `TradeAnalyzer.analyze()` completion |
| Filesystem | `research/trade_analysis/{strategy_name}/{symbol}/` | CREATE dir + WRITE files (JSON + PNG + HTML) | `TradeAnalyzer.analyze()` completion |

---

## Architecture

### Module Structure

```
src/backtest/trade_analysis.py    ← ALL models, analyzer class, adapters, chart functions
src/core/errors.py                ← TradeAnalysisError (single new exception)
src/backtest/__init__.py          ← Re-exports added to __all__
src/cli/research/commands.py      ← _cmd_trade_analysis() handler + trade-analysis parser
research.py                       ← Re-export for backward compatibility (if needed)
```

### Class Hierarchy

```
TradeAnalyzer                      ← Constructor-injected orchestrator (no ABC)
├── .analyze()                     ← Main entry: computation + charts + persistence
├── ._compute_excursions()         ← Vectorized MAE/MFE core
├── ._remap_to_finer_resolution()  ← Bar index re-mapping for price granularity override
├── ._compute_entry_factors()      ← Indicator dispatch + value extraction
├── ._compute_aggregate_stats()    ← Mean/median/std/percentiles
├── ._generate_charts()            ← Plotly scatter + histogram generation
├── ._persist_json()               ← JSON file write
├── ._persist_sqlite()             ← SQLite summary row insert
└── ._write_figure()               ← PNG + HTML figure write (mirrors ChartRenderer pattern)

Adapter functions (module-level):
├── adapt_from_numpy()             ← TRADE_RECORD_DTYPE + close + side → list[TradeRecord]
├── adapt_from_zipline()           ← VectorbtPortfolioAdapter records → list[TradeRecord]
├── adapt_from_adhoc()             ← TRADE_RECORD_DTYPE + close + side (from runner) → list[TradeRecord]
└── adapt_from_csv()               ← CSV file → list[TradeRecord]
```

### Dependency DAG (no circular imports)

```
src/core/const.py         ← imported by trade_analysis.py
src/core/errors.py        ← imported by trade_analysis.py
src/indicators/core.py    ← imported by trade_analysis.py (module-level, for INDICATOR_DISPATCH)
src/indicators/adapter.py ← imported by trade_analysis.py (module-level, for DataFrameAdapter)
src/backtest/_numpy_fallback.py ← imported by trade_analysis.py (TRADE_RECORD_DTYPE)
src/data/historical/parquet_store.py ← NOT imported; ParquetStore passed via caller
```

No imports from `src/gateway/`, `src/execution/`, `src/dashboard/`, or `src/notifications/`.

---

## Components and Interfaces

### Pydantic Data Models

```python
from pydantic import BaseModel, Field
from typing import Literal

class TradeRecord(BaseModel):
    """Single completed round-trip trade for MAE/MFE analysis."""
    model_config = {"frozen": True, "strict": True}

    entry_bar: int = Field(ge=0)
    exit_bar: int = Field(ge=0)
    entry_price: float = Field(gt=0)
    exit_price: float = Field(gt=0)
    side: Literal["LONG", "SHORT"]
    pnl: float
    quantity: float = Field(gt=0)
    position_size: float | None = Field(default=None, gt=0)  # entry_price * quantity if omitted


class EntryFactorConfig(BaseModel):
    """Configuration for entry-factor indicator analysis."""
    model_config = {"frozen": True, "strict": True}

    indicator_name: str         # Must match a key in INDICATOR_DISPATCH
    params: dict[str, int | float] = Field(default_factory=dict)
    output_index: int = Field(default=0, ge=0)  # For multi-output indicators


class ExcursionRecord(BaseModel):
    """Per-trade excursion result with all three value modes."""
    model_config = {"frozen": True}

    entry_bar: int
    exit_bar: int
    entry_price: float
    exit_price: float
    side: str
    pnl: float
    quantity: float
    duration_bars: int

    # Raw price-difference excursion (the base unit)
    mae_price: float           # max(0, adverse price diff)
    mfe_price: float           # max(0, favorable price diff)

    # Dollar amount = price_diff × quantity
    mae_dollar: float
    mfe_dollar: float

    # Percent of entry price = (price_diff / entry_price) × 100
    mae_pct_entry: float
    mfe_pct_entry: float

    # Percent of position notional = (dollar / position_notional) × 100
    mae_pct_position: float
    mfe_pct_position: float

    entry_factor_value: float | None = None  # NaN stored as None for JSON


class AggregateStats(BaseModel):
    """Aggregate statistics for MAE or MFE across all trades."""
    model_config = {"frozen": True}

    mean: float | None = None
    median: float | None = None
    std: float | None = None
    pct_10: float | None = None
    pct_25: float | None = None
    pct_75: float | None = None
    pct_90: float | None = None


class TradeAnalysisResult(BaseModel):
    """Complete result from a MAE/MFE analysis run."""
    model_config = {"frozen": True}

    # Metadata
    run_id: str                          # UUID4
    strategy_name: str
    symbol: str
    bar_size: str
    price_bar_size: str | None = None    # Finer resolution override, if used
    value_mode: str                      # "dollar" | "percent_entry" | "percent_position"
    analysis_start: str                  # ISO 8601 UTC
    analysis_end: str                    # ISO 8601 UTC
    total_trade_count: int               # Input trade count
    qualifying_trade_count: int          # Trades with valid excursions
    skipped_trade_count: int             # Out-of-bounds + all-NaN trades

    # Per-trade records
    excursion_records: list[ExcursionRecord]

    # Aggregate statistics (in the selected value_mode)
    mae_stats: AggregateStats
    mfe_stats: AggregateStats

    # Optimal distances (90th percentile in selected mode)
    optimal_stop_distance: float | None = None    # MAE 90th percentile
    optimal_target_distance: float | None = None  # MFE 90th percentile

    # Chart file paths (relative to output directory)
    chart_files: list[str] = Field(default_factory=list)

    # Entry factor metadata
    entry_factor_config: EntryFactorConfig | None = None

    # Timing
    created_at: str              # ISO 8601 UTC
    computation_seconds: float
```

### Indicator Dispatch Table (D-4)

```python
from src.indicators.core import (
    adx, atr, bollinger_bands, ema, macd, obv, rsi, sma, stochastic, vwap,
)

# (function, input_columns, is_multi_output, num_outputs)
INDICATOR_DISPATCH: dict[str, tuple] = {
    "sma":             (sma,             ["close"],                False, 1),
    "ema":             (ema,             ["close"],                False, 1),
    "rsi":             (rsi,             ["close"],                False, 1),
    "macd":            (macd,            ["close"],                True,  3),
    "bollinger_bands": (bollinger_bands, ["close"],                True,  3),
    "atr":             (atr,             ["high", "low", "close"], False, 1),
    "adx":             (adx,             ["high", "low", "close"], False, 1),
    "stochastic":      (stochastic,      ["high", "low", "close"], True,  2),
    "vwap":            (vwap,            ["close", "volume"],      False, 1),
    "obv":             (obv,             ["close", "volume"],      False, 1),
}
```

This table is defined at module scope inside `trade_analysis.py`. Resolution via `eval()`/`exec()`/`compile()` is prohibited per `tech_constraints.md` §3. The indicator imports are at module level since `INDICATOR_DISPATCH` is a module-level constant referencing live function objects. Deferring imports while referencing them in a module-scope dict is not possible. The import cost of `src/indicators/core` is negligible (pure NumPy, no external dependencies).

### TradeAnalyzer Class

```python
class TradeAnalyzer:
    """Orchestrates MAE/MFE computation, charting, and persistence.

    Follows the MonteCarloSimulator constructor-injection pattern:
    persistence and charting are optional — pass None to skip.
    """

    def __init__(
        self,
        registry_db_path: Path | None = None,
        output_dir: Path | None = None,
    ) -> None: ...

    def analyze(
        self,
        trades: list[TradeRecord],
        price_df: pd.DataFrame,
        bar_size: str,
        strategy_name: str,
        symbol: str,
        *,
        value_mode: str = "percent_entry",
        price_bar_size: str | None = None,
        finer_price_df: pd.DataFrame | None = None,
        entry_factor: EntryFactorConfig | None = None,
        histogram_bins: int = 30,
    ) -> TradeAnalysisResult:
        """Run complete MAE/MFE analysis.

        Parameters
        ----------
        trades : list[TradeRecord]
            One or more validated trade records.
        price_df : pd.DataFrame
            OHLCV DataFrame at the backtest bar size (UTC DatetimeIndex).
        bar_size : str
            IBKR bar size string for the backtest data.
        strategy_name : str
            Strategy name for output labeling and SQLite.
        symbol : str
            Instrument symbol.
        value_mode : str
            One of "dollar", "percent_entry", "percent_position".
        price_bar_size : str | None
            Finer resolution bar size. If provided, finer_price_df must also
            be provided (or will be loaded from ParquetStore if caller supplies it).
        finer_price_df : pd.DataFrame | None
            Pre-loaded finer-resolution OHLCV data. If None and price_bar_size
            is set, the caller is responsible for loading and passing it.
        entry_factor : EntryFactorConfig | None
            Optional indicator to compute at each entry bar.
        histogram_bins : int
            Number of bins for distribution histograms (2–200).

        Returns
        -------
        TradeAnalysisResult
            Complete analysis including per-trade excursions, aggregates,
            chart paths, and metadata.
        """

    # ── Internal methods ──────────────────────────────────────────────

    def _compute_excursions(
        self,
        trades: list[TradeRecord],
        high: NDArray[np.float64],
        low: NDArray[np.float64],
        n_bars: int,
    ) -> list[ExcursionRecord | None]:
        """Vectorized excursion computation for all trades.

        Returns a list parallel to `trades` — None for skipped trades
        (out-of-bounds or all-NaN holding period).
        """

    def _remap_to_finer_resolution(
        self,
        trades: list[TradeRecord],
        coarse_df: pd.DataFrame,
        fine_df: pd.DataFrame,
        coarse_bar_size: str,
    ) -> tuple[NDArray[np.float64], NDArray[np.float64], list[tuple[int, int]]]:
        """Re-map trade entry/exit to finer-resolution bar indices.

        Returns (fine_high, fine_low, mapped_ranges) where mapped_ranges
        is a list of (fine_entry_idx, fine_exit_idx) per trade.
        """

    def _compute_entry_factors(
        self,
        trades: list[TradeRecord],
        price_df: pd.DataFrame,
        config: EntryFactorConfig,
    ) -> list[float | None]:
        """Compute indicator value at each trade's entry bar.

        Returns a list parallel to `trades` — None for NaN (warmup).
        """

    def _compute_aggregate_stats(
        self,
        values: NDArray[np.float64],
    ) -> AggregateStats:
        """Compute mean, median, std, and percentiles for a values array.

        Filters out NaN/Inf before computation. Returns AggregateStats
        with all fields None if no valid values remain.
        """

    def _generate_charts(
        self,
        records: list[ExcursionRecord],
        value_mode: str,
        base_name: str,
        histogram_bins: int,
    ) -> list[str]:
        """Generate scatter + distribution plots via plotly.

        Returns list of chart file paths relative to output_dir.
        Skips scatter plots if < 2 trades. Skips histograms if < 2 trades.
        """

    def _persist_json(
        self,
        result: TradeAnalysisResult,
        strategy_name: str,
        symbol: str,
    ) -> Path:
        """Write TradeAnalysisResult as JSON to output directory.

        Atomic write: write to .tmp then rename.
        """

    def _persist_sqlite(
        self,
        result: TradeAnalysisResult,
    ) -> None:
        """Insert summary row into trade_analysis_results table.

        CREATE TABLE IF NOT EXISTS on first call.
        """

    def _write_figure(
        self,
        fig: object,
        base_name: str,
    ) -> tuple[str | None, str]:
        """Write plotly figure to PNG + HTML.

        Returns (png_filename_or_none, html_filename).
        Mirrors ChartRenderer._write_figure() pattern.
        """
```

### Adapter Functions

```python
def adapt_from_numpy(
    trade_records: NDArray,
    close_prices: NDArray[np.float64],
    side: str | list[str],
    *,
    quantity: float = 1.0,
) -> list[TradeRecord]:
    """Convert TRADE_RECORD_DTYPE structured array to TradeRecord list.

    Parameters
    ----------
    trade_records : NDArray
        Structured array with TRADE_RECORD_DTYPE fields.
    close_prices : NDArray[np.float64]
        Close price array. Length must be > max(exit_bar).
    side : str | list[str]
        "LONG" or "SHORT" for uniform, or per-trade list.
    quantity : float
        Default quantity for all trades (TRADE_RECORD_DTYPE has no qty).

    Raises
    ------
    TradeAnalysisError
        If close_prices length insufficient, NaN/Inf in numeric fields,
        non-positive prices, or entry_bar >= exit_bar.
    """


def adapt_from_zipline(
    trade_records: NDArray,
    close_prices: NDArray[np.float64],
    side: str | list[str],
    *,
    quantity: float = 1.0,
) -> list[TradeRecord]:
    """Convert VectorbtPortfolioAdapter trade records to TradeRecord list.

    Delegates to adapt_from_numpy() — same TRADE_RECORD_DTYPE format.
    """


def adapt_from_adhoc(
    trade_records: NDArray,
    close_prices: NDArray[np.float64],
    side: str | list[str],
    *,
    quantity: float = 1.0,
) -> list[TradeRecord]:
    """Convert adhoc runner trade records to TradeRecord list.

    Delegates to adapt_from_numpy() — same TRADE_RECORD_DTYPE format.
    """


def adapt_from_csv(
    csv_path: Path,
) -> list[TradeRecord]:
    """Read trades from CSV file.

    Required columns: entry_bar, exit_bar, entry_price, exit_price,
    side, pnl, quantity. Extra columns silently ignored.

    Safety constraints enforced:
    - File must be a regular file (not directory, symlink outside project, device)
    - File size <= 100 MB
    - First line must parse as CSV header with all required columns
    - NaN/Inf validation on all numeric fields

    Returns empty list for zero-row CSV (after header).
    """
```

### CLI Handler Pattern

```python
def _cmd_trade_analysis(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the trade-analysis subcommand.

    Regenerates trade data from strategy registry, computes MAE/MFE,
    generates charts, persists results.

    Flow:
    1. Validate args (strategy name, symbols, bar sizes, value-mode, bins)
    2. Resolve registry DB + ParquetStore paths from config
    3. For each symbol:
       a. Load strategy class + optimized_parameters from registry
       b. Load OHLCV from ParquetStore
       c. Run single-pass backtest via VectorbtAdapter to get trade records
       d. Determine side from strategy's parameter_space (short_entry_rules)
       e. Adapt trade records via adapt_from_numpy()
       f. Optionally load finer-resolution price data
       g. Construct TradeAnalyzer, call .analyze()
       h. Print summary table to stdout
    4. Return 0 on success, 1 on error
    """
```

The CLI argparse subparser adds:

| Argument | Type | Default | Validation |
|---|---|---|---|
| `--strategy` | str (required) | — | `[a-z][a-z0-9_]*`, 1–64 chars |
| `--symbols` | str (required) | — | `_parse_symbols_arg()`, `[A-Z0-9._]+`, 1–50 symbols |
| `--bar-size` | str | `"5 mins"` | `∈ VALID_BAR_SIZES` |
| `--sec-type` | str | `"STK"` | `_validate_sec_type()` |
| `--start` | str | None | `_parse_date()` → YYYYMMDD |
| `--end` | str | None | `_parse_date()` → YYYYMMDD |
| `--price-bar-size` | str | None | `∈ VALID_BAR_SIZES`, must have shorter period than `--bar-size` |
| `--value-mode` | str | `"percent_entry"` | `∈ {"dollar", "percent_entry", "percent_position"}` |
| `--bins` | int | 30 | 2–200 |
| `--entry-factor` | str | None | Must match key in `INDICATOR_DISPATCH` |
| `--entry-factor-params` | str | None | Valid JSON → `dict[str, int\|float]` |

---

## Data Models

### TradeRecord Validation Rules

| Field | Type | Constraint | Validation Error Message |
|---|---|---|---|
| `entry_bar` | int | `>= 0` | "entry_bar must be non-negative, got {value}" |
| `exit_bar` | int | `>= 0` | "exit_bar must be non-negative, got {value}" |
| entry_bar vs exit_bar | — | `entry_bar < exit_bar` | "entry_bar ({e}) must be strictly less than exit_bar ({x})" |
| `entry_price` | float | `> 0`, finite | "entry_price must be positive and finite, got {value}" |
| `exit_price` | float | `> 0`, finite | "exit_price must be positive and finite, got {value}" |
| `pnl` | float | finite | "pnl must be finite, got {value}" |
| `quantity` | float | `> 0`, finite | "quantity must be positive and finite, got {value}" |
| `position_size` | float \| None | `> 0` if provided, finite | "position_size must be positive and finite, got {value}" |
| `side` | str | `∈ {"LONG", "SHORT"}` | "side must be 'LONG' or 'SHORT', got '{value}'" |

The `entry_bar < exit_bar` cross-field validation is enforced via a Pydantic `model_validator(mode="after")`.

When `position_size` is None, it is computed as `entry_price * quantity` during the `analyze()` method (not in the model validator — the model stays pure data, the analyzer applies business defaults).

### Value Mode Selection

| Mode | MAE Formula | MFE Formula |
|---|---|---|
| `"dollar"` | `mae_price × quantity` | `mfe_price × quantity` |
| `"percent_entry"` | `(mae_price / entry_price) × 100` | `(mfe_price / entry_price) × 100` |
| `"percent_position"` | `(mae_dollar / position_notional) × 100` | `(mfe_dollar / position_notional) × 100` |

All three modes are always computed for every trade (stored in `ExcursionRecord`). The `value_mode` parameter controls which mode is used for aggregate statistics, chart axes, and the CLI summary table.

### Excursion Computation — Core Algorithm

```python
# Vectorized for the entire trade list — no Python-level per-bar iteration.
# Extract high/low arrays once, then slice per trade.

high = price_df["high"].to_numpy(dtype=np.float64)
low = price_df["low"].to_numpy(dtype=np.float64)

for trade in trades:
    h_slice = high[trade.entry_bar : trade.exit_bar + 1]  # inclusive
    l_slice = low[trade.entry_bar : trade.exit_bar + 1]

    if np.all(np.isnan(h_slice)) or np.all(np.isnan(l_slice)):
        # ALL NaN → skip trade, log WARNING
        continue

    if trade.side == "LONG":
        mae_price = max(0.0, trade.entry_price - np.nanmin(l_slice))
        mfe_price = max(0.0, np.nanmax(h_slice) - trade.entry_price)
    else:  # SHORT
        mae_price = max(0.0, np.nanmax(h_slice) - trade.entry_price)
        mfe_price = max(0.0, trade.entry_price - np.nanmin(l_slice))
```

### Finer-Resolution Bar Re-Mapping (Req 4)

When `price_bar_size` override is configured:

1. Look up `BAR_PERIOD_SECONDS[bar_size]` (coarse) and `BAR_PERIOD_SECONDS[price_bar_size]` (fine).
2. Validate: fine period < coarse period. Otherwise → `TradeAnalysisError`.
3. For each trade, compute the time span:
   - `coarse_entry_ts = coarse_df.index[trade.entry_bar]`
   - `coarse_exit_end_ts = coarse_df.index[trade.exit_bar] + timedelta(seconds=BAR_PERIOD_SECONDS[bar_size])`
4. Find all fine-resolution bars where `coarse_entry_ts <= fine_df.index < coarse_exit_end_ts`.
5. If zero fine bars found in the span → skip trade with WARNING.
6. Use the first and last fine bars in this range as the mapped entry/exit indices.
7. Run excursion computation on the fine-resolution `high`/`low` arrays.

### Entry-Factor Computation (Req 8, D-4)

```python
def _compute_entry_factors(self, trades, price_df, config):
    func, input_cols, is_multi, num_outputs = INDICATOR_DISPATCH[config.indicator_name]

    # Extract input arrays via DataFrameAdapter
    arrays = [DataFrameAdapter.extract(price_df, col) for col in input_cols]

    # Call indicator function
    result = func(*arrays, **config.params)

    # Select output for multi-output indicators
    if is_multi:
        if config.output_index >= num_outputs:
            raise TradeAnalysisError(...)
        indicator_array = result[config.output_index]
    else:
        indicator_array = result

    # Extract value at each trade's entry bar
    return [
        None if np.isnan(indicator_array[t.entry_bar]) else float(indicator_array[t.entry_bar])
        for t in trades
    ]
```

---

## Database/Ledger Schemas

### trade_analysis_results (strategy_registry.sqlite)

```sql
CREATE TABLE IF NOT EXISTS trade_analysis_results (
    run_id TEXT PRIMARY KEY,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    bar_size TEXT NOT NULL,
    price_bar_size TEXT,
    trade_count INTEGER NOT NULL,
    qualifying_trade_count INTEGER NOT NULL,
    mean_mae REAL,
    median_mae REAL,
    mean_mfe REAL,
    median_mfe REAL,
    optimal_stop_distance REAL,
    optimal_target_distance REAL,
    value_mode TEXT NOT NULL,
    entry_factor_name TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ta_strategy
    ON trade_analysis_results(strategy_name);
```

Each `analyze()` call inserts a NEW row (append-only), preserving full analysis history per Requirement 9 AC 3. No REPLACE or UPSERT.

### JSON Output File Structure

```
research/trade_analysis/{strategy_name}/{symbol}/
├── {strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}.json
├── {strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}_mae_vs_pnl.html
├── {strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}_mae_vs_pnl.png
├── {strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}_mfe_vs_pnl.html
├── {strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}_mfe_vs_pnl.png
├── {strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}_mae_vs_mfe.html
├── {strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}_mae_vs_mfe.png
├── {strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}_mae_dist.html
├── {strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}_mae_dist.png
├── {strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}_mfe_dist.html
└── {strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}_mfe_dist.png
```

Filename sanitization: bar_size spaces replaced with underscores, timestamp formatted as `YYYYMMDD_HHMMSS`. PNG files only produced when kaleido is available (same pattern as `ChartRenderer._write_figure()`).

---

## Configuration Schema

No new `config.yaml` keys. The feature uses existing configuration:

| Config Path | Usage |
|---|---|
| `config.storage.historical_data_path` | Resolve ParquetStore root |
| `config.storage.strategy_registry_db` | Resolve SQLite path for persistence |
| `config.backtest.default_slippage_bps` | Slippage for trade regeneration |
| `config.backtest.transaction_costs` | Commission rates for trade regeneration |
| `config.data.base_bar_interval` | Fallback bar size when registry has none |

---

## Thread Boundary Compliance

**NOT APPLICABLE** — This feature is research-only, invoked exclusively from `research.py` in a single-threaded synchronous context. No asyncio event loop, no janus queues, no TWS connection, no ibapi threads. All I/O is synchronous file system + SQLite.

---

## Error Handling

| Error Condition | Exception / Action | Severity | Log Level |
|---|---|---|---|
| Empty trades list | Raise `TradeAnalysisError("At least one trade is required")` | Fatal for call | ERROR |
| Invalid TradeRecord fields | Pydantic `ValidationError` propagated | Fatal for call | ERROR |
| `value_mode` not in valid set | Raise `TradeAnalysisError` | Fatal for call | ERROR |
| `histogram_bins` outside [2, 200] | Raise `TradeAnalysisError` | Fatal for call | ERROR |
| Trade entry/exit out of price_df bounds | Skip trade, continue | Non-fatal | WARNING |
| All bars NaN in holding period | Skip trade, set MAE=MFE=NaN | Non-fatal | WARNING |
| Some bars NaN in holding period | Use nanmin/nanmax, continue | Non-fatal | DEBUG |
| Finer price data unavailable | Fall back to backtest bar size | Non-fatal | WARNING |
| Zero fine bars in mapped holding period | Skip trade, continue | Non-fatal | WARNING |
| Invalid indicator name | Raise `TradeAnalysisError` | Fatal for call | ERROR |
| Indicator params validation failure | Raise `TradeAnalysisError` wrapping indicator's error | Fatal for call | ERROR |
| Entry factor NaN (warmup) | Attach None, exclude from scatter | Non-fatal | DEBUG |
| < 2 qualifying trades | Skip charts (scatter + histogram), produce result | Non-fatal | WARNING |
| JSON write failure | Raise `TradeAnalysisError`, clean up .tmp file | Fatal for call | ERROR |
| SQLite write failure | Raise `TradeAnalysisError` | Fatal for call | ERROR |
| CSV file not found / not regular file | Raise `TradeAnalysisError` | Fatal for call | ERROR |
| CSV file exceeds 100 MB | Raise `TradeAnalysisError` | Fatal for call | ERROR |
| CSV missing required columns | Raise `TradeAnalysisError` naming missing column | Fatal for call | ERROR |
| Price_bar_size not in VALID_BAR_SIZES | Raise `TradeAnalysisError` | Fatal for call | ERROR |
| Price_bar_size period >= backtest bar size | Raise `TradeAnalysisError` | Fatal for call | ERROR |
| Zero qualifying trades | Produce result with empty records, NaN stats | Non-fatal | INFO |
| kaleido unavailable | Skip PNG, produce HTML only | Non-fatal | WARNING |

---

## Chart Specifications

### Scatter Plot: MAE vs PnL (Req 6, AC 1)

- X-axis: MAE in selected `value_mode`
- Y-axis: Trade PnL as percent of entry price
- Color: PnL sign (green=profit, red=loss) — OR entry factor value (continuous scale) when configured
- Overlay: linear regression trend line with slope, intercept, R² in legend (4 decimal places)
- When entry factor configured: sort points by entry factor ascending so higher values render on top

### Scatter Plot: MFE vs PnL (Req 6, AC 2)

- Same layout as MAE-vs-PnL, X-axis is MFE

### Scatter Plot: MAE vs MFE (Req 6, AC 3)

- X-axis: MAE, Y-axis: MFE (both in selected mode)
- Color: PnL sign (green=positive, red=zero-or-negative) — ALWAYS PnL-sign, not entry factor
- Overlay: regression trend line

### Histogram: MAE Distribution (Req 7, AC 1)

- Configurable bins (default 30, range 2–200)
- Vertical mean line annotated with numeric value (2 decimal places)
- NaN/Inf values excluded from histogram and mean

### Histogram: MFE Distribution (Req 7, AC 2)

- Same layout as MAE histogram

### Rendering Rules

- All charts rendered headless via plotly `write_html()` + `write_image()` (PNG when kaleido available)
- NO `fig.show()` calls
- Linear regression computed via `np.polyfit(x, y, 1)` + `np.corrcoef(x, y)` for R²
- Fewer than 2 trades → skip all chart generation, log WARNING

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture MUST NOT preclude scaling to 100+ without structural refactoring) — ✅ Per-symbol analysis, no hard caps
- Maximum concurrent strategies: 10 — ✅ N/A (offline analysis, one strategy at a time)
- Single operator — ✅
- Single broker — ✅
- Deployment targets: Windows + Linux VPS — ✅ pathlib.Path throughout

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code.
- [x] All paths use `pathlib.Path`
- [x] SQLite for persistence
- [x] YAML for configuration (uses existing config.yaml)
- [x] asyncio for concurrency — N/A (synchronous research path)
- [x] Single-process architecture
- [x] Direct Python imports for module communication
- [x] File-based logging (`logging.getLogger(__name__)`)
- [x] Telegram for notifications — N/A (no alerting)
- [x] Headless-capable (no `fig.show()`, plotly write_html/write_image only)

### Complexity Budget
- [x] No abstract factory patterns — `TradeAnalyzer` is a concrete class
- [x] No plugin discovery — `INDICATOR_DISPATCH` is a static dict
- [x] No generic middleware chains — direct method calls
- [x] No event bus abstractions — direct function calls
- [x] No ORM layers — raw SQLite with explicit SQL
- [x] No multi-broker abstractions — N/A (research-only)

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Closed Bars Only | N/A | Research-only analysis consuming completed historical data from ParquetStore. No live bar construction. |
| ☐ 1-Minute Atomic Baseline | N/A | Reads existing Parquet data at configured bar size. No new aggregation. |
| ☐ UTC Normalization | ✅ PASS | `price_df` expected with UTC DatetimeIndex. Timestamps in results are ISO 8601 UTC. |
| ☐ Contiguous Index | N/A | Operates on bar indices, not DatetimeIndex alignment. Finer-resolution re-mapping uses timestamp comparison but does not generate bars. |
| ☐ Parquet Filename Metadata | N/A | Reads from ParquetStore, does not write Parquet files. |
| ☐ Cross-Timeframe Verification | N/A | No aggregation produced. |
| ☐ Staleness Guard | N/A | No live data feeds. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | N/A | No TWS connection. Research-only. |
| ☐ 3-Policy Order Lifecycle | N/A | No order submission. |
| ☐ GTC Bracket Children | N/A | No bracket orders. |
| ☐ 10-Gate Risk Matrix | N/A | No risk gate evaluation. |
| ☐ Signal Freshness Windows | N/A | No live signals. |
| ☐ No-Fly Zone (Close) | N/A | No trading. |
| ☐ Daily Strategy Wake | N/A | No live scheduling. |
| ☐ Write-Ahead Order Audit | N/A | No order submission. |
| ☐ PermId Tracking | N/A | No order tracking. |
| ☐ Decimal Money Path | N/A | Research-only float64 computation per `tech_constraints.md` §1 (signal/indicator layer). No real-money calculations. |

---

## Forward-Compatibility Check (§9a)

| Later Feature | Dependency on 9.5 | How Current Design Accommodates |
|---|---|---|
| **6.2a — Signal Visualisation & Trade Plots** | Consumes MAE/MFE analysis results for dashboard display | `TradeAnalysisResult` is a frozen Pydantic model with JSON serialization. The `trade_analysis_results` SQLite table provides the structured query interface. Chart files (HTML) are directly embeddable. The design does not foreclose any dashboard consumption pattern. |

No other Build Order entry lists Feature 9.5 as a dependency.

---

## Testing Strategy

### PBT Applicability Assessment

This feature is highly suitable for property-based testing:
- Pure computational functions with clear input/output behavior (excursion math, adapter transformations)
- Universal properties that hold across all valid trades (non-negativity, symmetry, round-trips)
- Input space is large (arbitrary trade records, price series, indicator configs)
- All core logic is testable with in-memory data (no external dependencies)

### Test Framework

- **Property-based tests**: Hypothesis library (already installed and used throughout the project)
- **Unit tests**: pytest (standard)
- **Minimum 100 iterations** per property test

### Test Boundary Design

All components are unit-testable without external dependencies:

| Component | Mock Strategy |
|---|---|
| `TradeAnalyzer.analyze()` | Construct synthetic price DataFrames + TradeRecord lists in-memory |
| `adapt_from_numpy()` | Construct TRADE_RECORD_DTYPE arrays directly |
| `adapt_from_csv()` | Write temporary CSV files via `tmp_path` fixture |
| `_compute_entry_factors()` | Use real indicator functions on synthetic data |
| `_persist_sqlite()` | In-memory SQLite via `":memory:"` or `tmp_path` |
| `_persist_json()` | Write to `tmp_path` directory |
| Chart generation | Verify plotly figure objects (assert traces, layout) without writing files |
| CLI handler | Mock `ParquetStore`, mock registry DB, capture stdout |

No external dependencies (TWS, live data, etc.) — all tests run in the default pytest collection.

### Test File Organization

```
tests/unit/backtest/test_trade_analysis.py              ← Unit tests (specific examples, edge cases)
tests/unit/backtest/test_trade_analysis_properties.py    ← Hypothesis property tests
```


## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: MAE Non-Negativity Invariant

*For any* valid trade (LONG or SHORT) and any OHLCV price data with at least one non-NaN bar in the holding period, the computed MAE SHALL be greater than or equal to zero.

**Validates: Requirements 3.1, 3.3**

### Property 2: MFE Non-Negativity Invariant

*For any* valid trade (LONG or SHORT) and any OHLCV price data with at least one non-NaN bar in the holding period, the computed MFE SHALL be greater than or equal to zero.

**Validates: Requirements 3.2, 3.4**

### Property 3: MAE Upper Bound for LONG Trades

*For any* LONG trade with entry price P and price data where all low values are non-negative, the computed MAE (in price units) SHALL be less than or equal to P. (The price cannot go below zero, so the maximum adverse move from entry is P itself.)

**Validates: Requirements 3.1**

### Property 4: MFE Consistency with Trade PnL

*For any* profitable LONG trade (exit_price > entry_price), the computed MFE (in price units) SHALL be greater than or equal to `exit_price - entry_price`. The MFE captures the peak favorable excursion, which must be at least as large as the final profit margin.

**Validates: Requirements 3.2**

### Property 5: Side Symmetry (Metamorphic)

*For any* trade with entry price P and the same OHLCV price data, computing excursions as LONG and then as SHORT SHALL produce: `LONG_MAE == SHORT_MFE` and `LONG_MFE == SHORT_MAE` within floating-point tolerance (`math.isclose(rel_tol=1e-9)`). In other words, what is adverse for one direction is favorable for the opposite.

**Validates: Requirements 3.1, 3.2, 3.3, 3.4**

### Property 6: Value Mode Round-Trip

*For any* trade with computed excursions, `mae_dollar / quantity` SHALL equal `mae_price` within floating-point tolerance (`math.isclose(rel_tol=1e-9)`). Similarly, `mfe_dollar / quantity` SHALL equal `mfe_price`. This verifies the dollar-to-price conversion is internally consistent.

**Validates: Requirements 5.1, 5.2, 5.3**

### Property 7: Adapter Round-Trip (NumPy)

*For any* valid `TRADE_RECORD_DTYPE` structured array with non-NaN, non-Inf, positive price fields and `entry_bar < exit_bar`, converting to `list[TradeRecord]` via `adapt_from_numpy()` and then extracting `entry_bar`, `exit_bar`, `entry_price`, `exit_price`, `pnl` SHALL produce values identical to the original structured array fields.

**Validates: Requirements 2.1, 2.2, 2.3**

### Property 8: CSV Adapter Round-Trip

*For any* list of valid TradeRecord objects, writing them to a CSV file with the required columns and then reading them back via `adapt_from_csv()` SHALL produce TradeRecord objects with identical field values (within floating-point tolerance for numeric fields).

**Validates: Requirements 2.4**

### Property 9: Aggregate Statistics Consistency

*For any* non-empty set of excursion values (no NaN), the reported mean SHALL equal `sum(values) / count` within floating-point tolerance, and the reported median SHALL equal `np.median(values)` within floating-point tolerance.

**Validates: Requirements 9.1**

### Property 10: Entry Factor Completeness

*For any* trade where the entry bar index is at or beyond the indicator's warmup period, the entry factor value SHALL be finite (not NaN). *For any* trade where the entry bar index is within the warmup period (entry_bar < warmup bars), the entry factor value SHALL be NaN (None).

**Validates: Requirements 8.3, 8.4**

### Property 11: Holding Period Inclusivity

*For any* trade, the excursion computation SHALL scan both the entry bar and the exit bar. Verified by: setting all bars outside `[entry_bar, exit_bar]` to extreme values (very high or very low) and confirming they do not affect the computed MAE or MFE.

**Validates: Requirements 3.5**

### Property 12: Monotonicity of Percentile-Based Stop/Target

*For any* non-empty set of MAE values, the MAE at the Nth percentile SHALL be less than or equal to the MAE at the (N+1)th percentile. The same monotonicity applies to MFE percentiles.

**Validates: Requirements 9.1**

### Property 13: Position Size Default Computation

*For any* TradeRecord where `position_size` is None, the analyzer SHALL compute `position_size = entry_price × quantity`. The `percent_position` mode excursion SHALL then equal `(dollar_excursion / (entry_price × quantity)) × 100`.

**Validates: Requirements 1.4, 5.3**

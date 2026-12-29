# Design Document — Feature 3.9: Correlation & Portfolio Fit Analysis

## Overview

Feature 3.9 delivers `CorrelationAnalyzer` in `src/backtest/correlation.py` — a standalone orchestrator class that computes Pearson correlation coefficients on daily log-returns between a candidate strategy's equity curve and (a) benchmark ETF proxies and (b) all registered strategies matching a status filter. The analyzer supports three computation modes: OOS-only (using the out-of-sample portion of equity curves), full-period (using the entire curve), or both — with a configurable `classification_basis` controlling which correlation set drives the hard classification decisions (redundancy, replacement, diversification). Results persist to `strategy_registry.sqlite`, visualisations render headlessly via plotly, and a thin `run_correlation()` wrapper integrates the class into `ResearchPipeline` (Feature 3.8).

This is a research-path-only feature. All computation uses `numpy.float64`. No imports from `src/live/`, no `decimal.Decimal`, no asyncio. Invoked exclusively from `research.py`.

---

## Architecture

### Module Layout

| File | Action | Responsibility |
|------|--------|---------------|
| `src/backtest/correlation.py` | **CREATE** | `CorrelationAnalyzer` class, all Pydantic result models, helper functions |
| `src/core/errors.py` | MODIFY | Add `CorrelationError` exception class + update `__all__` |
| `src/core/config.py` | MODIFY | Add `CorrelationConfig` sub-model, add `correlation` field to `SystemConfig` |
| `src/backtest/pipeline.py` | MODIFY | Add `run_correlation()` public method to `ResearchPipeline` |
| `src/backtest/__init__.py` | MODIFY | Add new exported names |
| `research.py` | MODIFY | Add `correlation` subcommand |
| `tests/unit/backtest/test_correlation.py` | **CREATE** | Unit and property-based tests |

### Class Hierarchy

```
object
  └── CorrelationAnalyzer       # Standalone orchestrator (no ABC, no inheritance)
```

No new ABCs, no factory patterns, no plugin discovery. `CorrelationAnalyzer` is a concrete class composed from injected dependencies.

### Dependency DAG (no cycles)

```
src/core/config.py (CorrelationConfig)
src/core/errors.py (CorrelationError)
    ↑
src/backtest/correlation.py (CorrelationAnalyzer)
    ↑ imports from ↓
    ├── src/data/historical/parquet_store.py (ParquetStore)
    ├── src/backtest/vectorbt_screener.py (VectorbtAdapter)
    ├── src/backtest/parameter_sweep.py (ParameterSpace)
    ├── src/strategy/validation_gate.py (validate_strategy_module)
    └── src/core/config.py (SystemConfig)

src/backtest/pipeline.py (ResearchPipeline.run_correlation)
    ↑ imports from ↓
    └── src/backtest/correlation.py (CorrelationAnalyzer, FullCorrelationResult)
```

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/data/historical/parquet_store.py` | Benchmark OHLCV data | Direct method call: `ParquetStore.read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame \| None` | `pd.DataFrame` with UTC `DatetimeIndex` + float64 OHLCV columns. Returns `None` when no file exists. | ✅ Confirmed: `read()` at line 154 — exact signature `(self, symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame | None`. Returns `None` if `_find_existing_file()` yields nothing. |
| `src/data/historical/parquet_store.py` | Date range info | Direct method call: `ParquetStore.get_existing_range(symbol: str, sec_type: str, bar_size: str) -> tuple[datetime, datetime] \| None` | Tuple of UTC-aware `datetime` objects, or `None`. | ✅ Confirmed: `get_existing_range()` at line 193 — returns `(first_bar_utc, last_bar_utc)` with explicit `replace(tzinfo=UTC)`. |
| `src/backtest/vectorbt_screener.py` | Comparison backtest execution | Direct method call: `VectorbtAdapter.execute_vectorized(price_data: dict[str, np.ndarray], param_grid: list[dict[str, float]], indicators: list[IndicatorDef], entry_rule: AnySignalRule, exit_rule: AnySignalRule, short_entry_rule: AnySignalRule \| None = None, short_exit_rule: AnySignalRule \| None = None) -> tuple[np.ndarray, list[np.ndarray], list[np.ndarray]]` | Returns `(equity_curves_2d: np.ndarray shape (n_bars, n_combos), trade_pnls_list: list[np.ndarray], trade_records_list: list[np.ndarray])`. Single-point `param_grid` → column 0 is the target equity curve. | ✅ Confirmed: `execute_vectorized()` at line 222 — exact signature verified. Returns 3-tuple. `VectorbtAdapter.__init__(slippage_bps: float, commission_rate: float, commission_minimum: float, commission_maximum_pct: float)`. |
| `src/backtest/vectorbt_screener.py` | Constructor cost params | Instantiated from `SystemConfig.backtest.{default_slippage_bps, transaction_costs["equities"]}` | Four floats: `slippage_bps`, `commission_rate`, `commission_minimum`, `commission_maximum_pct`. | ✅ Confirmed: Same 4-param pattern used by `StressTestRunner.__init__()` at stress_test.py line 283 and `ResearchPipeline.__init__()` at pipeline.py line 443. |
| `src/core/config.py` | Configuration | Constructor injection: `SystemConfig` (frozen Pydantic model) | `SystemConfig` with new `correlation: CorrelationConfig` field. `backtest.default_slippage_bps` is `int` (cast to `float` at usage), `transaction_costs["equities"]` is `TransactionCostConfig` with `.rate`, `.minimum`, `.maximum_pct` as `float`. | ✅ Confirmed: `BacktestConfig` at config.py line 155 — `default_slippage_bps: int`, `transaction_costs: dict[str, TransactionCostConfig]`. `TransactionCostConfig` has `rate: float`, `minimum: float`, `maximum_pct: float`. |
| `src/strategy/validation_gate.py` | Strategy class resolution | Direct function call: `validate_strategy_module(module_path: Path) -> ValidationResult` | Returns `ValidationResult` dataclass with `.is_valid: bool`, `.strategy_name: str`, `.violations: list[Violation]`. Discovery uses `importlib.util.spec_from_file_location()` + `exec_module()`, finds `BaseStrategy` subclasses. | ✅ Confirmed: `validate_strategy_module()` at line 1022 — exact signature `(module_path: Path) -> ValidationResult`. |
| `strategy_registry.sqlite` | Strategy metadata | SQLite query: `SELECT strategy_name, status, optimized_parameters, metrics_json, is_bar_count FROM strategies WHERE status IN (?, ...)` | `optimized_parameters` is `TEXT` (JSON dict), `metrics_json` is `TEXT` (JSON dict with structured `{"is_metrics": {...}, "oos_metrics": {...}}` format — Feature 3.3b ensures this is the only format; OOS Sharpe accessed via `metrics_data["oos_metrics"]["sharpe"]`). `is_bar_count` is `INTEGER` (number of in-sample bars). All nullable except `strategy_name` and `status`. `status` is TEXT. | ✅ Confirmed: Same columns queried by `StressTestRunner._load_strategy_params()` at stress_test.py line 317. `is_bar_count` column confirmed in DDL at zipline_portfolio_engine.py line 180. |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/backtest/pipeline.py` | Full correlation result | Direct method call: `ResearchPipeline.run_correlation()` returns `FullCorrelationResult \| None` | `FullCorrelationResult` Pydantic model (frozen, strict). `None` on error. | MODIFIED — `run_correlation()` is a new method added to `ResearchPipeline`. Follows existing pattern: `run_sensitivity()` returns `SensitivityResult`, `run_stress_test_scenarios()` returns `list[StressTestResult]`. |
| `strategy_registry.sqlite` | Correlation results | SQLite INSERT/UPSERT to `correlation_results` table | One row per `(strategy_name, compared_to, period_start, period_end, correlation_mode)` with `correlation REAL`, `comparison_type TEXT`, `correlation_mode TEXT` (`'oos'` or `'full'`), `timestamp TEXT`. When mode=`"both"`, two rows per comparison pair. | NEW TABLE — created by `CorrelationAnalyzer._ensure_schema()`. |
| `strategy_registry.sqlite` | Equity curve cache | SQLite INSERT to `equity_curves` table | One row per `(strategy_name, date)` with `portfolio_value REAL`. | NEW TABLE — created by `CorrelationAnalyzer._ensure_schema()`. |
| `research/correlation/{strategy_name}/` | Visualization PNGs | File system write via `pathlib.Path` + plotly `write_image()` | Mode-prefixed filenames: `oos_benchmark_correlation.png`, `full_benchmark_correlation.png`, `oos_strategy_correlation_heatmap.png`, `full_strategy_correlation_heatmap.png` (only generated for computed modes). Single-mode runs use unprefixed names. Headless only. | NEW output directory — created via `Path.mkdir(parents=True, exist_ok=True)`. |
| Feature 6.2 (Dashboard) | `FullCorrelationResult` | PLANNED — not yet implemented | Dashboard reads `FullCorrelationResult` from `correlation_results` table or receives via `ResearchPipeline.run_correlation()`. Rendered as "Portfolio Fit" panel. |
| Feature 7.1 (AI Agent) | `FullCorrelationResult` | PLANNED — not yet implemented | Agent calls `ResearchPipeline.run_correlation()` as final step, composes "Portfolio Fit" narrative section of `AgentDecisionReport`. |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `equity_curves` | INSERT (batch, transactional) | Comparison backtest produces new equity curve or caller provides candidate curve |
| `strategy_registry.sqlite` | `equity_curves` | DELETE + INSERT (transactional) | Stored curve coverage < 90% of requested range — full replacement |
| `strategy_registry.sqlite` | `correlation_results` | INSERT or ON CONFLICT UPDATE | `run_full()`, `run_benchmark_correlation()`, or `run_strategy_correlation()` completes |
| `research/correlation/` | PNG files | CREATE/OVERWRITE | Visualization step of `run_full()` |

---

## Components and Interfaces

### 1. `CorrelationError` Exception (`src/core/errors.py`)

```python
class CorrelationError(Exception):
    """Raised for correlation-specific validation failures.

    Covers: empty equity curve, invalid compare_statuses, strategies table
    inaccessible, and general correlation orchestration errors.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)
```

Added to `src/core/errors.__all__` (alphabetically sorted). Follows the existing pattern of `StressTestError`, `EvaluationError`, etc. — simple exception with a `message` attribute.

### 2. `CorrelationConfig` Pydantic Model (`src/core/config.py`)

```python
class BenchmarkSymbolConfig(BaseModel):
    """A single benchmark symbol definition for correlation analysis."""

    model_config = {"frozen": True}

    name: str = Field(min_length=1, max_length=128)
    symbol: str = Field(min_length=1, max_length=20, pattern=r"^[A-Z0-9._]{1,20}$")
    sec_type: str = "STK"


class CorrelationThresholdsConfig(BaseModel):
    """Redundancy and diversification threshold configuration."""

    model_config = {"frozen": True}

    redundancy_floor: float = Field(default=0.70, ge=0.0, le=1.0)
    diversification_ceiling: float = Field(default=0.20, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_threshold_ordering(self) -> "CorrelationThresholdsConfig":
        if self.diversification_ceiling >= self.redundancy_floor:
            raise ValueError(
                f"diversification_ceiling ({self.diversification_ceiling}) must be "
                f"strictly less than redundancy_floor ({self.redundancy_floor})"
            )
        return self


class CorrelationConfig(BaseModel):
    """Correlation & portfolio fit analysis configuration (Feature 3.9)."""

    model_config = {"frozen": True}

    benchmark_symbols: list[BenchmarkSymbolConfig] = Field(default_factory=list)
    thresholds: CorrelationThresholdsConfig = Field(default_factory=CorrelationThresholdsConfig)
    max_comparisons: int = Field(default=30, ge=1, le=100)
    mode: str = Field(default="both", pattern=r"^(oos|full|both)$")
    classification_basis: str = Field(default="oos", pattern=r"^(oos|full)$")

    @field_validator("benchmark_symbols")
    @classmethod
    def _validate_no_duplicate_symbols(cls, v: list[BenchmarkSymbolConfig]) -> list[BenchmarkSymbolConfig]:
        symbols: list[str] = [b.symbol for b in v]
        seen: set[str] = set()
        duplicates: list[str] = []
        for s in symbols:
            if s in seen:
                duplicates.append(s)
            seen.add(s)
        if duplicates:
            raise ValueError(f"Duplicate benchmark symbols: {sorted(set(duplicates))}")
        return v

    @model_validator(mode="after")
    def _validate_basis_compatible_with_mode(self) -> "CorrelationConfig":
        """classification_basis must be computable under the chosen mode."""
        if self.mode == "oos" and self.classification_basis == "full":
            raise ValueError(
                "classification_basis='full' is incompatible with mode='oos' "
                "(full-period correlations are not computed in OOS-only mode)"
            )
        if self.mode == "full" and self.classification_basis == "oos":
            raise ValueError(
                "classification_basis='oos' is incompatible with mode='full' "
                "(OOS correlations are not computed in full-period-only mode)"
            )
        return self
```

**SystemConfig addition**: A new field `correlation: CorrelationConfig = Field(default_factory=CorrelationConfig)` is added to `SystemConfig`, positioned after the existing `pipeline` field.

**Default benchmarks**: When `benchmark_symbols` is an empty list (no config key or empty list), `CorrelationAnalyzer` internally uses the five hardcoded defaults (SPY, QQQ, IWM, AGG, GLD). This keeps the Pydantic model clean (an empty list is the simplest "no override" sentinel) while the defaults live in business logic where they belong.

### 3. `CorrelationAnalyzer` Class (`src/backtest/correlation.py`)

#### Constructor

```python
class CorrelationAnalyzer:
    """Standalone correlation orchestrator for benchmark profiling and strategy redundancy detection.

    Constructor injection for all external dependencies. VectorbtAdapter
    instantiated ONCE at construction. SQLite connections opened/closed
    per-operation (context manager pattern).
    """

    # ── Valid strategy statuses for compare_statuses validation ────────────
    _VALID_COMPARE_STATUSES: frozenset[str] = frozenset({
        "screened", "evaluated", "agent_review", "discarded", "abandoned",
    })

    _DEFAULT_BENCHMARKS: list[BenchmarkSymbolConfig] = [
        BenchmarkSymbolConfig(name="S&P 500", symbol="SPY", sec_type="STK"),
        BenchmarkSymbolConfig(name="NASDAQ-100", symbol="QQQ", sec_type="STK"),
        BenchmarkSymbolConfig(name="Russell 2000", symbol="IWM", sec_type="STK"),
        BenchmarkSymbolConfig(name="US Bonds", symbol="AGG", sec_type="STK"),
        BenchmarkSymbolConfig(name="Gold", symbol="GLD", sec_type="STK"),
    ]

    _MIN_OVERLAP_OBSERVATIONS: int = 20

    def __init__(
        self,
        system_config: SystemConfig,
        parquet_store: ParquetStore,
        registry_db_path: Path,
        project_root: Path | None = None,
    ) -> None:
```

**Initialization sequence** (order is load-bearing):
1. Store immutable config + resolve `registry_db_path` and `project_root`.
2. Extract correlation config: `system_config.correlation`.
3. Resolve benchmarks: use configured list if non-empty, else `_DEFAULT_BENCHMARKS`.
4. Resolve thresholds: `redundancy_floor`, `diversification_ceiling`, `max_comparisons`.
5. Resolve mode: `mode` (`"oos"`, `"full"`, or `"both"`), `classification_basis` (`"oos"` or `"full"`).
6. Instantiate `VectorbtAdapter` from `system_config.backtest` (same 4-param pattern as `StressTestRunner`).
7. Resolve `strategy_dir` for strategy class discovery.
8. Ensure DDL (`equity_curves` + `correlation_results` tables).

#### Public Methods

```python
def run_benchmark_correlation(
    self,
    equity_curve: np.ndarray,       # 1-D float64, ≥2 values
    period_start: datetime,          # UTC-aware
    period_end: datetime,            # UTC-aware, strictly after period_start
    is_bar_count: int | None = None, # OOS split point (from strategies table)
    mode: str | None = None,         # Override config mode for this call
) -> BenchmarkCorrelationResult:
    """Correlate equity curve log-returns against all configured benchmarks.
    
    When mode includes 'oos', slices equity_curve at is_bar_count to get OOS portion.
    When mode includes 'full', uses the entire equity_curve.
    """

def run_strategy_correlation(
    self,
    strategy_name: str,
    equity_curve: np.ndarray,
    period_start: datetime,
    period_end: datetime,
    compare_statuses: list[str] | None = None,
    is_bar_count: int | None = None,
    mode: str | None = None,
) -> StrategyCorrelationResult:
    """Correlate against registered strategies. Runs comparison backtests if needed.
    
    For each comparison strategy, loads is_bar_count from the strategies table
    to derive its OOS equity curve when mode includes 'oos'.
    """

def run_full(
    self,
    strategy_name: str,
    equity_curve: np.ndarray,
    period_start: datetime,
    period_end: datetime,
    compare_statuses: list[str] | None = None,
    is_bar_count: int | None = None,
    mode: str | None = None,
) -> FullCorrelationResult:
    """Benchmark + strategy correlation in one call. Persists results.
    
    Dispatches per mode: 'oos', 'full', or 'both'. Classification flags
    computed from the classification_basis set only.
    """

def generate_charts(
    self,
    result: FullCorrelationResult,
    strategy_name: str,
) -> list[Path]:
    """Generate PNG charts. Returns list of created file paths. Empty on failure.
    
    When mode='both', generates separate charts per mode with prefixed filenames.
    """
```

#### Key Private Methods

```python
def _ensure_schema(self) -> None:
    """CREATE TABLE IF NOT EXISTS for equity_curves and correlation_results."""

def _load_benchmark_data(
    self,
    benchmark: BenchmarkSymbolConfig,
    period_start: datetime,
    period_end: datetime,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Load from ParquetStore, filter to date range. Returns (close_prices, dates) or None."""

def _load_or_backtest_equity_curve(
    self,
    strategy_name: str,
    period_start: datetime,
    period_end: datetime,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Load cached curve from equity_curves table; backtest if coverage < 90%."""

def _run_comparison_backtest(
    self,
    strategy_name: str,
    period_start: datetime,
    period_end: datetime,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Load strategy class + params from registry, run VectorbtAdapter, downsample to daily."""

def _persist_equity_curve(
    self,
    strategy_name: str,
    dates: np.ndarray,
    values: np.ndarray,
) -> bool:
    """INSERT equity curve rows. Returns True on success, False on SQLite error."""

def _persist_correlation_results(
    self,
    strategy_name: str,
    entries: list[tuple[str, str, float, str, str]],
) -> None:
    """INSERT/UPSERT correlation_results rows. Raises on error."""

def _extract_oos_sharpe(self, metrics_json_str: str | None) -> float | None:
    """Extract OOS Sharpe from metrics_json using structured format.

    Reads metrics_data["oos_metrics"]["sharpe"] (Feature 3.3b ensures
    structured format is the only format). Returns None if missing,
    malformed, or non-finite.
    """

def _derive_oos_equity_curve(
    self,
    equity_curve: np.ndarray,
    is_bar_count: int | None,
    strategy_name: str,
) -> np.ndarray:
    """Derive OOS portion of equity curve by slicing at is_bar_count.

    If is_bar_count is None or invalid, returns the full equity curve
    as a conservative fallback (WARNING logged). If the resulting OOS
    slice has fewer than 2 values, returns the slice anyway — the caller
    handles the insufficient-data case (EC-12).
    """

def _generate_benchmark_chart(
    self,
    correlations: list[BenchmarkCorrelation],
    output_dir: Path,
) -> Path | None:
    """Horizontal bar chart. Returns path or None on failure."""

def _generate_heatmap(
    self,
    strategy_name: str,
    correlations: list[StrategyCorrelation],
    output_dir: Path,
) -> Path | None:
    """Pairwise correlation heatmap. Returns path or None on failure."""

def _derive_trading_days(
    self,
    equity_curve: np.ndarray,
    period_start: datetime,
    period_end: datetime,
    benchmark_dates: np.ndarray,
) -> np.ndarray:
    """Generate daily date index from period bounds, aligned to benchmark trading calendar."""
```

#### Module-Level Helper Functions

These are module-level private functions (prefixed with underscore) that can be tested without constructing a `CorrelationAnalyzer` instance. They take all inputs as parameters and have no side effects.

```python
def _compute_log_returns(values: np.ndarray) -> np.ndarray:
    """np.log(values[1:] / values[:-1]). Filters NaN/inf."""

def _align_and_correlate(
    returns_a: np.ndarray,
    dates_a: np.ndarray,
    returns_b: np.ndarray,
    dates_b: np.ndarray,
) -> float | None:
    """Date-intersection alignment + np.corrcoef. None if < 20 overlap."""

def _downsample_to_daily(
    equity_curve: np.ndarray,
    bar_size: str,
) -> np.ndarray:
    """Intraday → daily: last value per trading day. Daily → as-is."""

def _classify_correlation(
    correlation: float | None,
    candidate_sharpe: float | None,
    comparison_sharpe: float | None,
    redundancy_floor: float,
    diversification_ceiling: float,
) -> tuple[bool, bool, bool]:
    """Returns (is_redundant, is_diversifying, replacement_candidate)."""
```

### 4. Pydantic Result Models (`src/backtest/correlation.py`)

All models use `model_config = {"strict": True, "frozen": True}`.

```python
class BenchmarkCorrelation(BaseModel):
    model_config = {"strict": True, "frozen": True}

    benchmark_name: str = Field(min_length=1, max_length=64)
    benchmark_symbol: str = Field(min_length=1, max_length=16, pattern=r"^[A-Z][A-Z0-9._]*$")
    correlation: float | None = Field(default=None, ge=-1.0, le=1.0)
    interpretation: str = Field(min_length=1, max_length=256)


class StrategyCorrelation(BaseModel):
    model_config = {"strict": True, "frozen": True}

    strategy_name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    status: str
    correlation: float | None = Field(default=None, ge=-1.0, le=1.0)
    is_redundant: bool
    is_diversifying: bool
    replacement_candidate: bool

    @model_validator(mode="after")
    def _none_correlation_must_be_all_false(self) -> "StrategyCorrelation":
        if self.correlation is None:
            if self.is_redundant or self.is_diversifying or self.replacement_candidate:
                raise ValueError(
                    "When correlation is None, is_redundant, is_diversifying, "
                    "and replacement_candidate must all be False"
                )
        return self


class BenchmarkCorrelationResult(BaseModel):
    model_config = {"strict": True, "frozen": True}

    correlations: list[BenchmarkCorrelation]
    period_start: str  # YYYY-MM-DD
    period_end: str    # YYYY-MM-DD


class StrategyCorrelationResult(BaseModel):
    model_config = {"strict": True, "frozen": True}

    correlations: list[StrategyCorrelation]
    period_start: str  # YYYY-MM-DD
    period_end: str    # YYYY-MM-DD


class FullCorrelationResult(BaseModel):
    model_config = {"strict": True, "frozen": True}

    oos_benchmark_correlations: list[BenchmarkCorrelation]
    full_benchmark_correlations: list[BenchmarkCorrelation]
    oos_strategy_correlations: list[StrategyCorrelation]
    full_strategy_correlations: list[StrategyCorrelation]
    highest_correlation: StrategyCorrelation | None
    best_diversifier: bool
    replacement_suggestions: list[str] = Field(default_factory=list, max_length=50)
    classification_basis: str  # "oos" | "full"
    mode: str                  # "oos" | "full" | "both"
    period_start: str  # YYYY-MM-DD
    period_end: str    # YYYY-MM-DD
    timestamp: str     # YYYY-MM-DDTHH:MM:SSZ
```

### 5. `ResearchPipeline.run_correlation()` Addition (`src/backtest/pipeline.py`)

```python
def run_correlation(
    self,
    strategy_name: str,
    equity_curve: np.ndarray,
    period_start: datetime,
    period_end: datetime,
    is_bar_count: int | None = None,
) -> FullCorrelationResult | None:
    """Thin wrapper delegating to CorrelationAnalyzer.run_full().

    Returns FullCorrelationResult on success, None on any error.
    Errors logged at ERROR level — never propagated.
    is_bar_count passed through to CorrelationAnalyzer for OOS slicing.
    """
```

**Initialization**: `CorrelationAnalyzer` is instantiated lazily on first `run_correlation()` call and cached on the `ResearchPipeline` instance (same deferred-instantiation pattern is NOT used here — instead, instantiated in `__init__` alongside the other six engines). This is because `CorrelationAnalyzer.__init__` creates DDL and validates config, matching the fail-fast pattern of `StressTestRunner` and `SensitivityAnalyzer`.

**Pipeline constructor change**: Add to `ResearchPipeline.__init__()` (after Step 4 engine instantiation):

```python
from src.backtest.correlation import CorrelationAnalyzer

self._correlation_analyzer: CorrelationAnalyzer = CorrelationAnalyzer(
    system_config=system_config,
    parquet_store=parquet_store,
    registry_db_path=self._registry_db_path,
    project_root=self._project_root,
)
```

### 6. CLI Handler (`research.py`)

```python
def cmd_correlation(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute correlation analysis CLI subcommand. Returns exit code (0 or 1)."""
```

**Arguments**: `--strategy` (required), `--symbols` (required, comma-separated), `--bar-size` (required), `--start` (optional YYYYMMDD), `--end` (optional YYYYMMDD), `--benchmarks-only` (flag), `--strategies-only` (flag), `--compare-to` (optional comma-separated names).

---

## Data Models

### Database Schema — `equity_curves` Table

```sql
CREATE TABLE IF NOT EXISTS equity_curves (
    strategy_name TEXT NOT NULL,
    date          TEXT NOT NULL,      -- ISO 8601: YYYY-MM-DD
    portfolio_value REAL NOT NULL,
    UNIQUE(strategy_name, date)
);
```

### Database Schema — `correlation_results` Table

```sql
CREATE TABLE IF NOT EXISTS correlation_results (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name   TEXT NOT NULL,
    compared_to     TEXT NOT NULL,
    comparison_type TEXT NOT NULL CHECK(comparison_type IN ('benchmark', 'strategy')),
    correlation     REAL NOT NULL CHECK(correlation >= -1.0 AND correlation <= 1.0),
    correlation_mode TEXT NOT NULL CHECK(correlation_mode IN ('oos', 'full')),
    period_start    TEXT NOT NULL,     -- ISO 8601: YYYY-MM-DD
    period_end      TEXT NOT NULL,     -- ISO 8601: YYYY-MM-DD
    timestamp       TEXT NOT NULL,     -- ISO 8601 UTC: YYYY-MM-DDTHH:MM:SSZ
    UNIQUE(strategy_name, compared_to, period_start, period_end, correlation_mode)
);
```

### Configuration Schema (`config.yaml`)

```yaml
correlation:
  benchmark_symbols:
    - name: "S&P 500"
      symbol: "SPY"
      sec_type: "STK"
    - name: "NASDAQ-100"
      symbol: "QQQ"
      sec_type: "STK"
    - name: "Russell 2000"
      symbol: "IWM"
      sec_type: "STK"
    - name: "US Bonds"
      symbol: "AGG"
      sec_type: "STK"
    - name: "Gold"
      symbol: "GLD"
      sec_type: "STK"
  thresholds:
    redundancy_floor: 0.70
    diversification_ceiling: 0.20
  max_comparisons: 30
  mode: "both"                # "oos" | "full" | "both"
  classification_basis: "oos" # "oos" | "full" — which set drives classification flags
```

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Log-return computation preserves array length invariant

*For any* valid equity curve of length N (N ≥ 2, all values positive and finite), the computed daily log-return array SHALL have length N − 1.

**Validates: Requirements 1.4**

### Property 2: Pearson correlation symmetry and range

*For any* two non-constant daily log-return arrays of equal length (≥ 20), the Pearson correlation coefficient SHALL be in the range [−1.0, 1.0] and SHALL be symmetric: `corr(A, B) == corr(B, A)`.

**Validates: Requirements 1.1, 2.7**

### Property 3: Self-correlation exclusion

*For any* strategy name that appears in both the candidate and comparison sets, the strategy SHALL be excluded from the correlation results — a strategy is never correlated against itself.

**Validates: Edge Case EC-6**

### Property 4: Redundancy and diversification classification consistency

*For any* `StrategyCorrelation` entry with a non-None `correlation` value: (a) `is_redundant` is True if and only if `abs(correlation) > redundancy_floor`; (b) `is_diversifying` is True if and only if `abs(correlation) < diversification_ceiling`; (c) `is_redundant` and `is_diversifying` are never both True simultaneously (since `diversification_ceiling < redundancy_floor` is enforced by config validation).

**Validates: Requirements 3.1, 3.2, 8.6**

### Property 5: None-correlation forces all classification flags to False

*For any* `StrategyCorrelation` entry where `correlation` is `None`, `is_redundant`, `is_diversifying`, and `replacement_candidate` SHALL all be `False`.

**Validates: Requirements 3.1 (None clause), 3.2 (None clause), 12.8**

### Property 6: FullCorrelationResult JSON round-trip

*For any* valid `FullCorrelationResult` instance, `model_validate_json(model_dump_json(instance))` SHALL produce a model instance that is equal to the original, with no data loss.

**Validates: Requirements 12.7**

### Property 7: Benchmark result count equals configured benchmark count

*For any* configuration with N benchmarks and a valid equity curve, the `BenchmarkCorrelationResult.correlations` list SHALL contain exactly N entries per computed mode — one per configured benchmark, including entries with `correlation=None` for missing data. When mode=`"both"`, both `oos_benchmark_correlations` and `full_benchmark_correlations` each contain exactly N entries.

**Validates: Requirements 1.7, 1.10**

### Property 8: Equity curve coverage check determines cache reuse

*For any* stored equity curve, if the count of stored rows within the requested date range divided by the count of trading days in the range is ≥ 0.90, the stored data SHALL be reused without re-running a backtest. If < 0.90, a fresh backtest SHALL run and the stored data SHALL be replaced.

**Validates: Requirements 4.3, 4.4, 4.5**

### Property 9: Replacement candidate requires redundancy AND Sharpe superiority

*For any* `StrategyCorrelation` entry, `replacement_candidate` is True only when `is_redundant` is True AND the candidate's OOS Sharpe is strictly greater than the comparison strategy's OOS Sharpe. If either Sharpe value is missing, `replacement_candidate` SHALL be `False`.

**Validates: Requirements 3.3**

### Property 10: max_comparisons truncation preserves ordering

*For any* comparison set exceeding `max_comparisons`, the truncated set SHALL contain the first `max_comparisons` strategies ordered by `strategy_name` ascending. No strategy outside this truncated set appears in the result.

**Validates: Requirements 2.10, 8.8**

### Property 11: Intraday-to-daily downsampling preserves day count

*For any* intraday equity curve of N bars at a bar size of M minutes, the downsampled daily array SHALL have length `ceil(N / bars_per_day)` where `bars_per_day = floor(390 / M)`, selecting the last equity value of each trading day.

**Validates: Requirements 7.9**

### Property 12: Classification uses only the basis set's correlations

*For any* `FullCorrelationResult` where `classification_basis` is `"oos"`, the classification flags (`is_redundant`, `is_diversifying`, `replacement_candidate` on strategy entries, plus `best_diversifier`, `highest_correlation`, `replacement_suggestions` on the result) SHALL be computed exclusively from the `oos_strategy_correlations` list. The `full_strategy_correlations` list SHALL have no influence on these flags. Symmetrically, when `classification_basis` is `"full"`, classification SHALL use only `full_strategy_correlations`.

**Validates: Requirements 3.6, 8.10**

---

## Error Handling

### Error Classification Matrix

| Error Condition | Exception Type | Severity | Recovery Action |
|---|---|---|---|
| Empty or all-NaN equity curve | `CorrelationError` | Immediate | Raise before any computation |
| Non-positive value in equity curve | `ValueError` | Immediate | Raise before log-return computation |
| Invalid `compare_statuses` value | `CorrelationError` | Immediate | Raise before DB query |
| Benchmark data missing in ParquetStore | — (handled) | WARNING | Skip benchmark, `correlation=None` in result |
| Comparison strategy class unresolvable | — (handled) | ERROR | Skip strategy, `correlation=None` in result |
| Comparison backtest runtime failure | — (handled) | ERROR | Skip strategy, `correlation=None` in result |
| Fewer than 20 overlapping observations | — (handled) | WARNING | Set `correlation=None` for that pair |
| Equity curve persistence SQLite error | — (handled) | ERROR | Roll back transaction, skip correlation for that strategy, continue others |
| Correlation result persistence SQLite error | — (raised) | ERROR | Roll back transaction, raise to caller |
| plotly/kaleido import failure | — (handled) | WARNING | Skip chart generation, return empty path list |
| Individual chart write_image() failure | — (handled) | WARNING | Skip that chart, continue with remaining |
| Strategy correlation exception after benchmark success | — (handled) | ERROR | Return result with empty strategy_correlations, preserve benchmarks |
| OOS equity curve too short after is_bar_count split | — (handled) | WARNING | Set `correlation=None` for that pair in OOS mode; full-period proceeds if computed |

### Error Handling Asymmetry (EC-11)

This asymmetry is **deliberate and documented**:

- **Equity curve persistence** (Req 4, AC 6): Per-strategy caching optimisation. Failure to cache one strategy's curve should not prevent correlating the remaining strategies. Action: log ERROR, set `correlation=None`, continue loop.

- **Correlation result persistence** (Req 5, AC 4): Per-run final output. Partial persistence would leave the `correlation_results` table in an inconsistent state (some pairs saved, others not). Action: roll back the whole transaction, raise to caller.

Implementers SHALL NOT unify these patterns.

---

## Testing Strategy

### Dual Testing Approach

- **Property-based tests** (Hypothesis): Properties 1–12 above. Minimum 100 iterations per property.
- **Unit tests** (pytest): Specific examples, edge cases, integration points.
- **Library**: `hypothesis` for PBT (already installed — `.hypothesis/` directory exists in project root).

### Test File

`tests/unit/backtest/test_correlation.py`

### Test Coverage Targets

- `src/backtest/correlation.py`: 80%+ line coverage (standard path per tech constraints §5).
- Property tests tagged: `# Feature: correlation-portfolio-fit, Property N: <text>`

### Unit Test Plan

| Test ID | Requirement | Description |
|---|---|---|
| `test_log_returns_known_values` | Req 1.4 | Verify log-returns against hand-computed values |
| `test_pearson_correlation_known_pair` | Req 1.1 | Perfectly correlated series → r=1.0 |
| `test_benchmark_missing_data_sets_none` | Req 1.6, EC-1 | ParquetStore returns None → correlation=None |
| `test_insufficient_overlap_sets_none` | Req 1.8, EC-4 | 19 overlapping days → correlation=None |
| `test_non_positive_equity_raises` | Req 1.9 | Zero in equity curve → ValueError |
| `test_empty_equity_raises_correlation_error` | EC-10 | Empty array → CorrelationError |
| `test_self_correlation_excluded` | EC-6 | Candidate in comparison set → excluded |
| `test_redundancy_threshold` | Req 3.1 | abs(r)=0.75 + floor=0.70 → is_redundant=True |
| `test_diversification_threshold` | Req 3.2 | abs(r)=0.15 + ceiling=0.20 → is_diversifying=True |
| `test_replacement_candidate_logic` | Req 3.3 | Redundant + higher Sharpe → replacement_candidate=True |
| `test_replacement_missing_sharpe` | Req 3.3 | Missing OOS sharpe → replacement_candidate=False |
| `test_best_diversifier_flag` | Req 3.4 | No abs(r)>0.50 → best_diversifier=True |
| `test_best_diversifier_empty_set` | Req 3.4 | Empty comparisons → best_diversifier=False |
| `test_equity_curve_cache_reuse` | Req 4.3 | Stored curve at ≥90% coverage → no backtest |
| `test_equity_curve_cache_miss` | Req 4.5 | Coverage <90% → fresh backtest + replace |
| `test_correlation_upsert` | Req 5.3 | Second run overwrites correlation + timestamp |
| `test_run_full_benchmark_failure_continues` | Req 6.4 | All benchmarks skip → strategy correlation still runs |
| `test_run_full_strategy_failure_preserves_benchmarks` | Req 6.6 | Strategy exception → return with benchmarks |
| `test_intraday_downsampling` | Req 7.9 | 5-min curve → daily by 78 bars/day |
| `test_default_benchmarks_when_no_config` | Req 8.3 | Empty config → 5 ETF defaults |
| `test_config_duplicate_symbols_rejected` | Req 8.7 | Duplicate SPY → validation error |
| `test_config_threshold_ordering` | Req 8.6 | ceiling ≥ floor → validation error |
| `test_compare_statuses_validation` | Req 2.2 | Invalid status string → CorrelationError |
| `test_max_comparisons_truncation` | Req 2.10 | 50 strategies + max=30 → first 30 by name |
| `test_pipeline_run_correlation_returns_none_on_error` | Req 10.3 | Exception → None returned |
| `test_pipeline_run_correlation_success` | Req 10.4 | Normal flow → FullCorrelationResult |
| `test_full_correlation_result_round_trip` | Req 12.7 | model_dump_json → model_validate_json identity |
| `test_none_correlation_all_false` | Req 12.8 | correlation=None + any True flag → validation error |
| `test_sql_parameterization` | NFR-7 | Static analysis: no f-strings in SQL |
| `test_no_fig_show_calls` | Req 11.4 | grep: no `fig.show()` in correlation.py |
| `test_plotly_import_failure_graceful` | Req 11.6, EC-8 | Mock import failure → WARNING, empty paths |
| `test_highest_correlation_selection` | Req 3.5 | Largest abs(r) wins, None-skipped |
| `test_equity_curve_persistence_error_skips` | Req 4.6 | SQLite error → skip, continue |
| `test_correlation_persistence_error_raises` | Req 5.4 | SQLite error → raise |
| `test_mode_both_dual_results` | Req 13.1 | mode="both" produces both OOS and full result lists |
| `test_mode_oos_only` | Req 13.2 | mode="oos" → full_* lists empty |
| `test_mode_full_only` | Req 13.3 | mode="full" → oos_* lists empty |
| `test_oos_derived_from_is_bar_count` | Req 13.4 | OOS slice starts at is_bar_count |
| `test_missing_is_bar_count_fallback` | Req 13.5 | NULL is_bar_count → uses full curve as OOS |
| `test_oos_too_short_after_split` | EC-12 | is_bar_count near total → OOS correlation=None |
| `test_classification_basis_oos` | Req 3.6 | basis="oos" uses OOS correlations for flags |
| `test_classification_basis_full` | Req 3.6 | basis="full" uses full correlations for flags |
| `test_config_mode_validation` | Req 8.9 | Invalid mode string rejected |
| `test_config_basis_validation` | Req 8.10 | Invalid basis string rejected |
| `test_config_mode_basis_incompatible` | Req 8.11 | mode="full" + basis="oos" → validation error |
| `test_cli_mode_flag` | Req 9.10 | --mode oos overrides config |
| `test_dual_mode_persistence` | Req 13.6 | Two rows per pair when mode="both" |

### Property-Based Test Plan

Each property-based test uses Hypothesis strategies to generate random equity curves, correlation coefficients, and strategy configurations. Minimum 100 iterations.

| Property | Generator Strategy |
|---|---|
| P1: Log-return length | `st.lists(st.floats(min_value=0.01, max_value=1e6), min_size=2, max_size=500)` |
| P2: Correlation range | Two random float arrays of equal length ≥ 20 |
| P4: Classification consistency | Random r ∈ [-1,1], random thresholds |
| P5: None forces False | Random booleans for flags, correlation=None |
| P6: JSON round-trip | Random `FullCorrelationResult` instances |
| P9: Replacement logic | Random Sharpe pairs, random correlation |
| P10: Truncation ordering | Random strategy name lists of varying length |
| P11: Downsampling length | Random equity curve length, random bar sizes |
| P12: Classification basis | Random dual-mode results with different OOS/full correlations, verify flags use only basis set |

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Closed Bars Only | **N/A** | Research path only. CorrelationAnalyzer reads completed historical data from ParquetStore and cached equity curves. No live bar construction. |
| ☑ 1-Minute Atomic Baseline | **N/A** | No bar aggregation. Correlation analysis operates on daily log-returns regardless of underlying bar size (downsampled at the equity curve level, not the OHLCV level). |
| ☑ UTC Normalization | **PASS** | All timestamps stored as ISO 8601 UTC strings. `period_start`/`period_end` are UTC-aware `datetime` objects at the API boundary, converted to ISO 8601 `YYYY-MM-DD` for storage and Pydantic models. ParquetStore returns UTC DatetimeIndex (confirmed). |
| ☑ Contiguous Index | **N/A** | CorrelationAnalyzer does not construct or validate OHLCV DataFrames. It consumes equity curves (1-D arrays) and benchmark close prices from ParquetStore. Date alignment handles gaps via intersection (non-contiguity is expected between different instruments). |
| ☑ Parquet Filename Metadata | **N/A** | No Parquet writes. CorrelationAnalyzer only reads via `ParquetStore.read()`. |
| ☑ Cross-Timeframe Verification | **N/A** | No multi-timeframe bar aggregation. |
| ☑ Staleness Guard | **N/A** | No live feeds. Research-path historical data only. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Janus Inbound / Direct Outbound | **N/A** | Research path only. No TWS connection, no janus queue, no asyncio event loop. |
| ☑ 3-Policy Order Lifecycle | **N/A** | No orders submitted. |
| ☑ GTC Bracket Children | **N/A** | No orders. |
| ☑ 10-Gate Risk Matrix | **N/A** | No orders. |
| ☑ Signal Freshness Windows | **N/A** | No live signals. |
| ☑ No-Fly Zone (Close) | **N/A** | No live execution. |
| ☑ Daily Strategy Wake | **N/A** | No live scheduling. |
| ☑ Write-Ahead Order Audit | **N/A** | No orders. |
| ☑ PermId Tracking | **N/A** | No orders. |
| ☑ Decimal Money Path | **N/A** | Research path — all computation uses `numpy.float64` per tech constraints §1 (Signal & Indicator Layer). No real money, no position sizes, no fees in the live path. VectorbtAdapter commission parameters are simulation inputs, not live fees. |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture supports 100+ via configurable `max_comparisons`)
- Maximum concurrent strategies: 10 (same scalability via `max_comparisons`)
- Single operator (no multi-tenant)
- Single broker (IBKR only — benchmark data stored as standard Parquet via existing download infrastructure)
- Deployment targets: Windows local host AND headless Linux VPS (Ubuntu/Debian)

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). `pathlib.Path` for all paths. No OS-specific code.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency — N/A: research path is synchronous. No asyncio used.
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications — N/A: research path, no alerts.
- [x] Headless-capable (no GUI dependencies, no `fig.show()`, plotly deferred import)

### Complexity Budget
- [x] No abstract factory patterns (CorrelationAnalyzer is a concrete class)
- [x] No plugin discovery mechanisms (benchmarks configured via YAML, not discovered)
- [x] No generic middleware chains — explicit method calls only
- [x] No event bus abstractions — direct function calls
- [x] No ORM layers — raw SQLite with explicit SQL statements and `?` placeholders
- [x] No multi-broker abstractions — single data source (ParquetStore)

---

## Forward-Compatibility Check (§9a)

Checking the Build Order table for features that list 3.9 as a dependency:

**No feature in §9 directly depends on Feature 3.9.** However, two later features will consume 3.9's output:

| Later Feature | How This Design Accommodates It |
|---|---|
| **6.2 (Dashboard)** | `FullCorrelationResult` is a frozen Pydantic model with `model_dump_json()` serialization (Req 12.7). Dashboard can read from `correlation_results` table (SQL schema defined above) and deserialize `FullCorrelationResult`. `StrategyCorrelation.is_redundant` field enables redundancy badge rendering. No interface changes needed. |
| **7.1 (AI Agent)** | Agent calls `ResearchPipeline.run_correlation()` (return type `FullCorrelationResult | None`) as the final pipeline step. The frozen model is fully serializable for storage in `pipeline_runs.correlation_json` (nullable TEXT column, schema compatible with existing `pipeline_runs` DDL from Feature 3.8). Agent composes the "Portfolio Fit" narrative section from the structured result. |

No tension between forward-compatibility and anti-overengineering identified. The interfaces are minimal and sufficient for both consumers.

---

## Thread Boundary Compliance

**N/A** — Feature 3.9 is entirely research-path. No TWS connection, no janus queue, no asyncio event loop, no threading. All operations are synchronous within the `research.py` CLI process or `ResearchPipeline` method call.

---

## Performance & Initialization Boundaries

| Concern | Decision |
|---|---|
| Config parsing | Parsed once at startup via `SystemConfig` (frozen Pydantic model). `CorrelationConfig` validated atomically with the rest. Mode/basis compatibility checked by `@model_validator`. |
| Benchmark data loading | Loaded once per `run_benchmark_correlation()` call per benchmark — not cached across calls. Benchmarks are small (daily data, ~250 rows/year). |
| VectorbtAdapter | Instantiated once in `CorrelationAnalyzer.__init__()` (same 4-param cost config). Reused for all comparison backtests. |
| SQLite connection | Opened and closed per-operation (context manager pattern: `with sqlite3.connect(...) as conn`). No connection pooling — research path has no concurrency pressure. Retry with backoff on SQLITE_BUSY (matching `ResearchPipeline._execute_with_retry()` pattern, max 3 attempts, `busy_timeout=5000`). |
| plotly imports | Deferred to function scope (`_generate_benchmark_chart`, `_generate_heatmap`). Never at module level. If import fails → WARNING, skip charts, return empty list. |
| Equity curve cache | Checked per comparison strategy via `equity_curves` table query. Coverage ≥ 90% → reuse. < 90% → fresh backtest. Prevents redundant computation across runs. |

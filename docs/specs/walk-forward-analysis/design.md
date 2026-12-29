# Design Document

## Feature 9.4: Walk-Forward Analysis (BT-08)

## Overview

Walk-Forward Analysis (WFA) adds a `WalkForwardAnalyzer` orchestrator class in a single new module `src/backtest/walk_forward.py` that partitions historical OHLCV data into sequential in-sample (IS) / out-of-sample (OOS) window pairs, optimizes strategy parameters on each IS window via the existing `VectorbtAdapter`, tests those parameters on the following OOS window, computes Walk-Forward Efficiency (WFE) and parameter drift metrics, and optionally runs a post-WFA sensitivity pass via the existing `SensitivityAnalyzer`.

The module follows the MonteCarloSimulator pattern: frozen Pydantic result models at the top of the file, a single orchestrator class with constructor-injected dependencies, non-fatal persistence to `strategy_registry.sqlite`, optional JSON export, and optional Markdown report generation. All upstream dependencies are consumed via their public APIs — no existing module is modified.

This is a research-only feature invoked exclusively from `research.py`. No live execution path, no async code, no threading.

---

## Architecture

### Module Placement

Single file: `src/backtest/walk_forward.py`

Supporting changes:
- `src/core/errors.py` — add `WalkForwardError` exception
- `src/backtest/__init__.py` — add re-exports
- `src/cli/research/commands.py` — add `_cmd_walk_forward` handler + parser registration
- `research.py` — re-export new CLI command (backward compatibility)

### Class Hierarchy

```
WalkForwardAnalyzer (standalone orchestrator, no base class)
├── Composes: VectorbtAdapter (from vectorbt_screener.py)
├── Composes: MetricsCalculator (from metrics.py)
├── Composes: SensitivityAnalyzer | None (from sensitivity.py)
├── Reads: ParquetStore (from parquet_store.py — via CLI, not constructor)
├── Uses: build_param_grid() (from parameter_sweep.py)
└── Uses: METRIC_POLARITY, METRIC_REGISTRY (from metrics.py)
```

No inheritance. No ABC. Single responsibility: orchestrate the WFA cycle.

### Data Flow

```
ParquetStore.read() → pd.DataFrame
    ↓
WalkForwardAnalyzer.run()
    ↓
    ├── _resolve_partitioning() → (is_bars, oos_bars, n_windows)
    ├── build_param_grid() → param_grid (built once, reused)
    ├── FOR each window step:
    │   ├── _build_window_bounds() → (is_start, is_end, oos_start, oos_end)
    │   ├── _slice_price_data() → IS price dict
    │   ├── VectorbtAdapter.execute_vectorized(IS data, full grid) → equity curves
    │   ├── MetricsCalculator.compute_all() per combination → select best params
    │   ├── _slice_price_data() → OOS price dict
    │   ├── VectorbtAdapter.execute_vectorized(OOS data, [best params]) → OOS equity
    │   ├── MetricsCalculator.compute_all() on OOS → OOS metrics
    │   └── Accumulate WindowResult
    ├── _compute_wfe() → wfe, wfe_passed, wfe_interpretation
    ├── _compute_parameter_drift() → dict[str, ParameterDrift]
    ├── _build_combined_oos_curve() → combined equity + aggregate metrics
    ├── (optional) SensitivityAnalyzer.analyze()
    ├── _persist_result() → persisted bool
    ├── (optional) _export_json()
    ├── (optional) _generate_report()
    └── WalkForwardResult
```

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/data/historical/parquet_store.py` → `ParquetStore.read()` | OHLCV price data | Method call (CLI loads, passes DataFrame to `run()`) | `pd.DataFrame \| None` with UTC DatetimeIndex, columns: open/high/low/close/volume (float64), optional synthetic (bool) | ✅ Signature: `read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame \| None` |
| `src/backtest/vectorbt_screener.py` → `VectorbtAdapter.execute_vectorized()` | Per-grid-combination equity curves + trade data | Method call | Returns `tuple[NDArray[np.float64], list[NDArray[np.float64]], list[NDArray[np.float64]]]` — (equity_curves_2d shape (n_bars, n_combos), trade_pnls_list, trade_records_list) | ✅ Signature verified |
| `src/backtest/metrics.py` → `MetricsCalculator.compute_all()` | Per-combination metric dictionaries | Method call | `dict[str, float]` (may include NaN) | ✅ Signature: `compute_all(equity_curve, trade_pnls=None, trade_records=None, bar_duration_minutes=5.0, close=None)` |
| `src/backtest/metrics.py` → `METRIC_POLARITY` | Metric selection direction | Module-level dict import | `dict[str, str]` — values `"positive"` or `"negative"` | ✅ 20 metrics, verified |
| `src/backtest/metrics.py` → `METRIC_REGISTRY` | Valid metric name validation | Module-level dict import | `dict[str, MetricFn]` — 20 entries | ✅ Verified |
| `src/backtest/parameter_sweep.py` → `build_param_grid()` | Parameter grid construction | Function call | `build_param_grid(space: ParameterSpace, max_grid_size: int) -> list[dict[str, float]]` | ✅ Raises `SweepConfigurationError` if cardinality exceeds max |
| `src/backtest/parameter_sweep.py` → `ParameterSpace` | Strategy's declared parameter space | Attribute access on `strategy_class.parameter_space` | Pydantic `BaseModel` with fields: `parameters: dict[str, ParamRange]`, `indicators: list[IndicatorDef]`, `entry_rule`, `exit_rule`, `short_entry_rule`, `short_exit_rule` | ✅ Verified |
| `src/backtest/sensitivity.py` → `SensitivityAnalyzer.analyze()` | Optional post-WFA sensitivity result | Method call | `SensitivityResult` Pydantic model | ✅ Signature: `analyze(strategy_name, symbol, bar_size, sec_type, metrics, rerun=False, strategy_path=None, ...)` |
| `src/core/config.py` → `SystemConfig` | Backtest cost configuration | Constructor injection | `SystemConfig.backtest.transaction_costs`, `SystemConfig.backtest.default_slippage_bps` | ✅ Used to construct VectorbtAdapter |
| `src/core/const.py` → `BAR_SIZE_MINUTES` | Bar-to-minutes conversion | Module-level dict import | `dict[str, float]` — `BAR_SIZE_MINUTES.get(bar_size, 5.0)` | ✅ Verified in const.py |
| `src/core/errors.py` → `DataNotAvailableError` | Error for missing Parquet data | Exception raise | Standard exception class | ✅ Exists in errors.py |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/cli/research/commands.py` | `WalkForwardResult` | Return value from `run()` | Frozen Pydantic `BaseModel` | NEW — CLI handler consumes the result to print summary |
| `strategy_registry.sqlite` → `walk_forward_results` | Persisted run data | SQLite INSERT via `_persist_result()` | Single row per `run()` invocation | NEW table |
| `research/walk_forward/{name}/{sym}/` | JSON export + Markdown report files | File write via `_export_json()` / `_generate_report()` | UTF-8 JSON + Markdown | NEW output directory |
| `src/backtest/reporting.py` | Report markdown string | Field on `WalkForwardResult.report_markdown` | `str \| None` | PLANNED — `reporting.py` may embed WFA sub-reports in future |
| `src/backtest/pipeline.py` → `ResearchPipeline` | Programmatic WFA invocation | PLANNED — `ResearchPipeline` may add `run_walk_forward()` method | `WalkForwardResult` | PLANNED — not yet implemented |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `walk_forward_results` | INSERT (append-only) | Every `run()` completion |
| Filesystem | `research/walk_forward/{name}/{sym}/{wfa_id}.json` | CREATE | `export_json=True` |
| Filesystem | `research/walk_forward/{name}/{sym}/{wfa_id}_report.md` | CREATE | `export_json=True` AND `generate_report=True` |

---

## Components and Interfaces

### WalkForwardAnalyzer — Constructor

```python
class WalkForwardAnalyzer:
    """Walk-forward optimization orchestrator.

    Partitions data into sequential IS/OOS windows, optimizes parameters
    on each IS window via VectorbtAdapter, tests on OOS, computes WFE
    and parameter drift. Follows the MonteCarloSimulator pattern.
    """

    def __init__(
        self,
        system_config: SystemConfig,
        registry_db_path: Path | None = None,
        output_dir: Path | None = None,
        sensitivity_analyzer: SensitivityAnalyzer | None = None,
    ) -> None:
        """Initialize WalkForwardAnalyzer.

        Parameters
        ----------
        system_config : SystemConfig
            System configuration for backtest cost parameters.
        registry_db_path : Path | None
            Path to strategy_registry.sqlite. None → skip persistence.
        output_dir : Path | None
            Base directory for JSON export and report files.
            None → skip file export.
        sensitivity_analyzer : SensitivityAnalyzer | None
            Pre-built analyzer instance. Required if run_sensitivity=True.
        """
```

The constructor builds a `VectorbtAdapter` and `MetricsCalculator` internally from `system_config`, matching `SweepEngine`'s cost configuration pattern:

```python
        backtest_cfg = system_config.backtest
        # Default to equities cost profile; run() overrides per sec_type
        self._system_config = system_config
        self._registry_db_path = registry_db_path
        self._output_dir = output_dir
        self._sensitivity_analyzer = sensitivity_analyzer
        self._metrics_calculator = MetricsCalculator()
```

The `VectorbtAdapter` is constructed inside `run()` (not the constructor) because it needs the `sec_type` parameter to select the correct cost profile.

### WalkForwardAnalyzer.run() — Main Entry Point

```python
    def run(  # noqa: PLR0913
        self,
        strategy_class: type,
        price_data: pd.DataFrame,
        symbol: str,
        bar_size: str,
        sec_type: str = "STK",
        *,
        mode: str = "rolling",
        is_bars: int | None = None,
        oos_bars: int | None = None,
        n_windows: int | None = None,
        is_ratio: float | None = None,
        oos_ratio: float = 0.30,
        optimization_metric: str = "sharpe",
        wfe_threshold: float = 0.5,
        max_grid_size: int = 10_000,
        run_sensitivity: bool = False,
        export_json: bool = False,
        generate_report: bool = True,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> WalkForwardResult:
        """Execute walk-forward analysis.

        Parameters
        ----------
        strategy_class : type
            BaseStrategy subclass with a ``parameter_space`` attribute.
        price_data : pd.DataFrame
            OHLCV DataFrame with UTC DatetimeIndex.
        symbol : str
            Trading symbol (validated against ``[A-Z0-9._]+``).
        bar_size : str
            IBKR bar size string (must be in VALID_BAR_SIZES).
        sec_type : str
            Security type: STK, FUT, OPT, CASH.
        mode : str
            Window mode: ``"rolling"`` or ``"anchored"``.
        is_bars : int | None
            IS window size in bars (mode a).
        oos_bars : int | None
            OOS window size in bars (mode a).
        n_windows : int | None
            Fixed window count (mode b).
        is_ratio : float | None
            IS fraction for ratio-based mode (mode c).
        oos_ratio : float
            OOS fraction (modes b and c). Default 0.30.
        optimization_metric : str
            Metric for IS parameter selection. Default ``"sharpe"``.
        wfe_threshold : float
            WFE pass/fail threshold. Default 0.5, range [0.0, 10.0].
        max_grid_size : int
            Maximum parameter grid size passed to ``build_param_grid()``.
        run_sensitivity : bool
            Enable post-WFA sensitivity pass.
        export_json : bool
            Write JSON result file.
        generate_report : bool
            Include Markdown report in result.
        start_date : datetime | None
            Filter data start.
        end_date : datetime | None
            Filter data end.

        Returns
        -------
        WalkForwardResult
            Frozen Pydantic model with all analysis outputs.

        Raises
        ------
        ValueError
            For invalid inputs (mode, partitioning, metric, etc.).
        WalkForwardError
            When all window steps fail.
        DataNotAvailableError
            When price_data is missing (raised by CLI path).
        """
```

### Internal Methods

```python
    @staticmethod
    def _validate_inputs(
        strategy_class: type,
        strategy_name: str,
        symbol: str,
        mode: str,
        optimization_metric: str,
        wfe_threshold: float,
        run_sensitivity: bool,
        sensitivity_analyzer: SensitivityAnalyzer | None,
        is_bars: int | None,
        oos_bars: int | None,
        n_windows: int | None,
        is_ratio: float | None,
        oos_ratio: float,
    ) -> None:
        """Validate all inputs before processing. Raises ValueError."""

    @staticmethod
    def _resolve_partitioning(
        total_bars: int,
        is_bars: int | None,
        oos_bars: int | None,
        n_windows: int | None,
        is_ratio: float | None,
        oos_ratio: float,
    ) -> tuple[int, int, int]:
        """Resolve partitioning mode and compute (is_bars, oos_bars, n_windows).

        Returns
        -------
        tuple[int, int, int]
            (is_bars, oos_bars, n_windows) — all concrete integers.

        Raises
        ------
        ValueError
            For conflicting modes, insufficient data, or minimum violations.
        """

    @staticmethod
    def _build_window_bounds(
        step: int,
        is_bars: int,
        oos_bars: int,
        mode: str,
    ) -> tuple[int, int, int, int]:
        """Compute bar indices for one window step.

        Returns (is_start, is_end, oos_start, oos_end) as half-open intervals.
        """

    @staticmethod
    def _df_to_price_dict(df: pd.DataFrame) -> dict[str, NDArray[np.float64]]:
        """Convert DataFrame slice to the dict format VectorbtAdapter expects.

        Extracts only OHLCV columns (ignores 'synthetic' if present).
        Matches SweepEngine._df_to_price_dict() pattern exactly.
        """

    def _run_is_sweep(
        self,
        adapter: VectorbtAdapter,
        price_dict: dict[str, NDArray[np.float64]],
        param_grid: list[dict[str, float]],
        parameter_space: ParameterSpace,
        optimization_metric: str,
        bar_duration_minutes: float,
    ) -> tuple[dict[str, float] | None, dict[str, float]]:
        """Run IS sweep for one window. Returns (best_params, is_metrics).

        Returns (None, {}) if no combination produces a finite optimization metric.
        """

    def _run_oos_test(
        self,
        adapter: VectorbtAdapter,
        price_dict: dict[str, NDArray[np.float64]],
        best_params: dict[str, float],
        parameter_space: ParameterSpace,
        bar_duration_minutes: float,
    ) -> tuple[dict[str, float], NDArray[np.float64], NDArray[np.float64]]:
        """Run OOS backtest with fixed params. Returns (oos_metrics, equity_curve, trade_pnls)."""

    @staticmethod
    def _compute_wfe(
        per_window_results: list[WindowResult],
        optimization_metric: str,
        wfe_threshold: float,
    ) -> tuple[float | None, bool, str]:
        """Compute WFE from completed window results.

        Returns (wfe_value, wfe_passed, wfe_interpretation).
        wfe_value is None when NaN.
        """

    @staticmethod
    def _compute_parameter_drift(
        per_window_results: list[WindowResult],
        param_names: list[str],
    ) -> tuple[dict[str, ParameterDrift], float | None]:
        """Compute per-parameter drift and overall stability.

        Returns (drift_dict, overall_parameter_stability).
        """

    @staticmethod
    def _build_combined_oos_curve(
        per_window_results: list[WindowResult],
    ) -> tuple[list[float], list[float]]:
        """Chain OOS equity curves multiplicatively.

        Returns (combined_equity_list, concatenated_trade_pnls).
        """

    def _persist_result(self, result: WalkForwardResult) -> bool:
        """Persist to walk_forward_results table. Returns True on success."""

    def _export_json(self, result: WalkForwardResult, symbol: str) -> None:
        """Write result as JSON file to output_dir."""

    @staticmethod
    def _generate_report(result: WalkForwardResult) -> str:
        """Generate Markdown report string from WalkForwardResult."""

    def _build_adapter(self, sec_type: str) -> VectorbtAdapter:
        """Construct VectorbtAdapter with costs from SystemConfig for given sec_type."""
```

### _NumpyJSONEncoder — Custom JSON Encoder

```python
class _NumpyJSONEncoder(json.JSONEncoder):
    """JSON encoder handling numpy types and NaN/Inf → null.

    Matches MonteCarloSimulator's serialization pattern.
    """

    def default(self, o: object) -> object:
        if isinstance(o, np.integer):
            return int(o)
        if isinstance(o, np.floating):
            v = float(o)
            if math.isnan(v) or math.isinf(v):
                return None
            return v
        if isinstance(o, np.bool_):
            return bool(o)
        if isinstance(o, np.ndarray):
            return o.tolist()
        return super().default(o)
```

A module-level helper `_nan_safe_json(obj)` wraps `json.dumps(obj, cls=_NumpyJSONEncoder)` for use in both persistence and export.

---

## Data Models

### WindowResult — Per-Window Detail

```python
class WindowResult(BaseModel):
    """Result of a single WFA window step."""

    model_config = {"frozen": True}

    window_index: int = Field(ge=0)
    is_start: int = Field(ge=0)
    is_end: int = Field(gt=0)
    oos_start: int = Field(ge=0)
    oos_end: int = Field(gt=0)
    optimal_params: dict[str, float] | None = None
    is_metrics: dict[str, float | None] = Field(default_factory=dict)
    oos_metrics: dict[str, float | None] = Field(default_factory=dict)
    status: str  # "completed" | "no_valid_params" | "oos_too_short" | "error"
    error_message: str | None = None
```

### ParameterDrift — Per-Parameter Drift Metrics

```python
class ParameterDrift(BaseModel):
    """Drift metrics for a single parameter across WFA windows."""

    model_config = {"frozen": True}

    param_name: str
    values: list[float] = Field(default_factory=list)
    std_dev: float | None = None       # None when NaN
    max_change: float | None = None     # None when NaN
    drift_coefficient: float | None = None  # None when NaN

    @field_validator("std_dev", "max_change", "drift_coefficient", mode="before")
    @classmethod
    def _nan_to_none(cls, v: object) -> object:
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return None
        return v
```

### WalkForwardResult — Root Result Model

```python
class WalkForwardResult(BaseModel):
    """Complete walk-forward analysis result.

    Frozen Pydantic model returned by WalkForwardAnalyzer.run().
    Follows MonteCarloResult pattern: NaN fields stored as None.
    """

    model_config = {"frozen": True}

    wfa_id: str
    strategy_name: str = Field(
        min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$"
    )
    symbol: str = Field(min_length=1, pattern=r"^[A-Z0-9._]+$")
    bar_size: str
    sec_type: str
    mode: str  # "rolling" | "anchored"
    is_bars: int = Field(ge=50)
    oos_bars: int = Field(ge=10)
    n_windows_completed: int = Field(ge=0)
    optimization_metric: str
    wfe: float | None = None
    wfe_passed: bool = False
    wfe_interpretation: str  # "strong" | "acceptable" | "weak" | "negative" | "indeterminate"
    wfe_threshold: float = Field(ge=0.0, le=10.0)
    overall_parameter_stability: float | None = None
    per_window_results: list[WindowResult]
    parameter_drift: dict[str, ParameterDrift]
    aggregate_oos_metrics: dict[str, float | None]
    oos_mean_metrics: dict[str, float | None]
    oos_std_metrics: dict[str, float | None]
    combined_oos_equity_curve: list[float] = Field(default_factory=list)
    sensitivity_result: SensitivityResult | None = None
    report_markdown: str | None = None
    persisted: bool = False
    data_start: str  # ISO 8601 UTC
    data_end: str    # ISO 8601 UTC
    started_at: str  # ISO 8601 UTC
    completed_at: str  # ISO 8601 UTC
    duration_seconds: float = Field(ge=0.0)

    @field_validator("wfe", "overall_parameter_stability", mode="before")
    @classmethod
    def _nan_to_none(cls, v: object) -> object:
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return None
        return v

    @field_validator("aggregate_oos_metrics", "oos_mean_metrics", "oos_std_metrics", mode="before")
    @classmethod
    def _coerce_nested_nan(cls, v: object) -> object:
        if not isinstance(v, dict):
            return v
        return {k: (None if isinstance(val, float) and (math.isnan(val) or math.isinf(val)) else val) for k, val in v.items()}
```

---

## Database Schema

### walk_forward_results Table (strategy_registry.sqlite)

```sql
CREATE TABLE IF NOT EXISTS walk_forward_results (
    wfa_id TEXT PRIMARY KEY,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    bar_size TEXT NOT NULL,
    sec_type TEXT NOT NULL,
    mode TEXT NOT NULL,
    is_bars INTEGER NOT NULL,
    oos_bars INTEGER NOT NULL,
    n_windows INTEGER NOT NULL,
    optimization_metric TEXT NOT NULL,
    wfe REAL,
    wfe_passed INTEGER NOT NULL,
    wfe_threshold REAL NOT NULL,
    overall_parameter_stability REAL,
    aggregate_oos_metrics_json TEXT NOT NULL,
    per_window_detail_json TEXT NOT NULL,
    parameter_drift_json TEXT NOT NULL,
    sensitivity_result_json TEXT,
    config_snapshot_json TEXT NOT NULL,
    data_start TEXT NOT NULL,
    data_end TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    duration_seconds REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_wfa_strategy ON walk_forward_results(strategy_name);
```

Persistence follows `MonteCarloSimulator._persist_result()` pattern:
- `CREATE TABLE IF NOT EXISTS` on first call per process lifetime
- Single `INSERT` per `run()` invocation (append-only, never overwrite)
- On `sqlite3.Error`: log `[SYSTEM.DATA] ERROR`, set `persisted=False`, return `False`
- `NaN`/`Inf` stored as SQL `NULL` for the `wfe` and `overall_parameter_stability` columns
- JSON columns serialized via `_NumpyJSONEncoder` (NaN → `null`)

### config_snapshot_json Contents

```json
{
    "slippage_bps": 2.0,
    "commission_rate": 0.005,
    "commission_minimum": 1.0,
    "commission_maximum_pct": 0.5,
    "sec_type": "STK",
    "optimization_metric": "sharpe",
    "wfe_threshold": 0.5,
    "mode": "rolling",
    "max_grid_size": 10000
}
```

---

## Configuration Schema

No new `config.yaml` keys are introduced. All WFA parameters are passed via the `run()` method signature or CLI arguments. Cost/slippage configuration is read from the existing `SystemConfig.backtest` section.

The `max_grid_size` parameter defaults to `10_000` (matching the existing `SweepConfig.selection.max_grid_size` default). The CLI handler reads from `SweepConfig` if available; otherwise uses the default.

---

## Error Handling

| Error Condition | Exception Type | Recovery Action | Log Level |
|---|---|---|---|
| Invalid strategy name pattern | `ValueError` | Reject before processing | ERROR |
| Invalid symbol pattern | `ValueError` | Reject before processing | ERROR |
| Invalid mode (not "rolling"/"anchored") | `ValueError` | Reject before processing | ERROR |
| Conflicting partitioning modes | `ValueError` | Reject before processing | ERROR |
| No partitioning mode specified | `ValueError` | Reject before processing | ERROR |
| `optimization_metric` not in METRIC_REGISTRY | `ValueError` | Reject before processing | ERROR |
| `wfe_threshold` outside [0.0, 10.0] | `ValueError` | Reject before processing | ERROR |
| `wfe_threshold` above 2.0 | N/A (accepted) | Continue with warning | WARNING |
| Missing `parameter_space` attribute | `ValueError` | Reject before processing | ERROR |
| Empty `parameters` dict (zero params) | `ValueError` | Reject before processing | ERROR |
| `run_sensitivity=True` but analyzer is None | `ValueError` | Reject before processing | ERROR |
| Non-finite numeric parameter (NaN/Inf) | `ValueError` | Reject before processing | ERROR |
| `start_date > end_date` | `ValueError` | Reject before processing | ERROR |
| `ParquetStore.read()` returns None | `DataNotAvailableError` | Abort for this symbol (CLI continues to next) | ERROR |
| Insufficient data rows | `ValueError` | Abort for this symbol | ERROR |
| Computed windows < 2 | `ValueError` | Abort | ERROR |
| IS/OOS below minimums (50/10 bars) | `ValueError` | Abort | ERROR |
| IS sweep all-NaN for one window | N/A (handled) | Mark `"no_valid_params"`, continue | WARNING |
| OOS window shorter than min_warmup_bars | N/A (handled) | Mark `"oos_too_short"`, continue | WARNING |
| VectorbtAdapter exception on one window | N/A (handled) | Mark `"error"`, continue | ERROR |
| All windows fail | `WalkForwardError` | Raise with summary | ERROR |
| SQLite persistence failure | N/A (non-fatal) | Set `persisted=False`, continue | ERROR |
| JSON export failure | N/A (non-fatal) | Log warning, continue | WARNING |
| SensitivityAnalyzer exception | N/A (non-fatal) | Set `sensitivity_result=None`, continue | WARNING |
| `build_param_grid` exceeds max_grid_size | `SweepConfigurationError` | Propagate (abort run) | ERROR |

---

## Thread Boundary Compliance

Not applicable. WFA is research-only code executed synchronously from `research.py`. No asyncio, no janus queue, no ibapi thread bridge, no shared mutable state across threads.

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
- [x] Cross-platform compatible (Windows + Linux VPS). `pathlib.Path` for all FS ops.
- [x] All paths use `pathlib.Path`
- [x] SQLite for persistence (strategy_registry.sqlite)
- [x] YAML for configuration (reads from existing config.yaml via SystemConfig)
- [x] No asyncio needed (synchronous research path)
- [x] Single-process architecture
- [x] Direct Python imports for module communication
- [x] File-based logging (logging.getLogger)
- [x] No notification integration (research-only)
- [x] Headless-capable (no GUI, no fig.show(), no interactive prompts)

### Complexity Budget
- [x] No abstract factory patterns — direct VectorbtAdapter/MetricsCalculator instantiation
- [x] No plugin discovery — single orchestrator class, no registries
- [x] No generic middleware chains — explicit function calls
- [x] No event bus — direct method calls
- [x] No ORM — raw SQLite with explicit SQL
- [x] No multi-broker abstractions

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Notes |
|---|---|---|
| Closed Bars Only | ✅ COMPLIANT | WFA operates on historical DataFrames from ParquetStore — all bars are closed by definition. No live/partial bar access. |
| 1-Minute Atomic Baseline | N/A | WFA reads pre-aggregated data from ParquetStore at whatever bar_size the user requests. It does not perform aggregation. |
| UTC Normalization | ✅ COMPLIANT | Input DataFrame must have UTC DatetimeIndex (validated). Date filtering uses UTC. All stored timestamps are ISO 8601 UTC. |
| Contiguous Index | N/A | WFA operates on bar arrays by integer index slicing, not by timestamp matching. Contiguity is the responsibility of the data layer (normalizer/ParquetStore). WFA does not insert or modify bars. |
| Parquet Filename Metadata | N/A | WFA reads from ParquetStore but does not write Parquet files. |
| Cross-Timeframe Verification | N/A | WFA operates on a single timeframe per run. No multi-timeframe aggregation. |
| Staleness Guard | N/A | Research-only. No live data feeds. |

## Risk & Execution Safety Verification Checklist

All items are N/A — WFA is a research-only feature with no live execution path, no order submission, no risk gates, no kill switch interaction, and no janus queue involvement.

| Check | Status |
|---|---|
| Janus Inbound / Direct Outbound | N/A — research-only |
| 3-Policy Order Lifecycle | N/A — no orders |
| GTC Bracket Children | N/A — no orders |
| 10-Gate Risk Matrix | N/A — no orders |
| Signal Freshness Windows | N/A — no live signals |
| No-Fly Zone (Close) | N/A — no live execution |
| Daily Strategy Wake | N/A — no live scheduling |
| Write-Ahead Order Audit | N/A — no orders |
| PermId Tracking | N/A — no orders |
| Decimal Money Path | N/A — research uses float64 per tech_constraints.md §1 |

---

## Forward-Compatibility Check (§9a)

Per `spec_generation_framework.md` §9a, checking which later Build Order entries depend on Feature 9.4:

| Later Feature | Dependency on 9.4 | How Current Design Accommodates |
|---|---|---|
| No direct dependents | Feature 9.4 has no downstream entries in the §9 Build Order table | — |

Indirect consumers:
- **Feature 6.2 (Dashboard)**: May display WFA results from `walk_forward_results` table. The schema is self-contained and queryable. `WalkForwardResult.report_markdown` provides a ready-made display artifact. No design change needed.
- **Feature 3.8 (ResearchPipeline)**: The pipeline may add a `run_walk_forward()` method consuming `WalkForwardAnalyzer` programmatically. The `run()` method's clean signature (accepts DataFrame + config params, returns Pydantic model) enables this without API changes.
- **Feature 7.1 (AI Generation)**: The agent could invoke WFA as a post-evaluation validation step. Same programmatic API. No API changes needed.

No tension between forward-compatibility and anti-overengineering — the current design's clean API surface naturally accommodates these future integrations without over-building.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Reflection — Redundancy Elimination

Before writing final properties, the following redundancies were identified and resolved:

1. **Window formula properties (1.2, 1.3, 1.4)** — Each mode has a distinct formula, but they share the same invariant: "for any valid inputs, the computed (is_bars, oos_bars, n_windows) must satisfy the mode's formula." These remain as three separate properties because the formulas differ per mode.
2. **Rolling bounds (2.2) and Anchored bounds (2.3)** — Combined into a single "window bounds correctness" property parameterized by mode, since the invariant (bounds follow the mode's formula) is the same.
3. **Non-overlap (2.4)** — This is implied by correct bounds computation but is an independent structural invariant worth keeping because it catches implementation errors where bounds are computed correctly in isolation but assembled incorrectly.
4. **Conflict detection (1.5) and minimum enforcement (1.6, 1.7)** — These are all validation properties. Combined into a single "partitioning validation" property: for any invalid input, the correct ValueError is raised.
5. **Drift computation (6.1, 6.2, 6.4)** — 6.1 (collection) is subsumed by 6.2 (computation). Combined 6.2 and 6.4 into a single "drift metrics" property.
6. **WFE formula (5.1) and interpretation (5.4)** — Combined into a single WFE property since the interpretation is a deterministic function of the WFE value.
7. **IS slice length (3.3) and window bounds (2.2/2.3)** — IS slice length is implied by correct bounds. Subsumed.
8. **Best param selection (3.5) and WFE (5.1)** — Independent properties: selection is per-window, WFE is aggregate. Keep both.
9. **Report sections (11.1) and result fields (4.3)** — Independent (report is text, result is data model). Keep report property only since result structure is validated by Pydantic.
10. **Determinism (NFR-3) and all other properties** — Determinism is a meta-property. Keep separately.

### Property 1: Mode (a) window count formula

*For any* valid total_bars (≥ 120), is_bars (≥ 50), and oos_bars (≥ 10) where `is_bars + oos_bars ≤ total_bars` and `floor((total_bars - is_bars) / oos_bars) ≥ 2`, the resolved window count SHALL equal `floor((total_bars - is_bars) / oos_bars)`.

**Validates: Requirements 1.2**

### Property 2: Mode (b) IS/OOS derivation formula

*For any* valid total_bars (≥ 120), n_windows (≥ 2), and oos_ratio in (0.0, 1.0), the computed OOS bar count SHALL equal `floor(total_bars / n_windows * oos_ratio)` and IS bar count SHALL equal `floor(total_bars / n_windows * (1.0 - oos_ratio))`, provided both meet the minimum thresholds (IS ≥ 50, OOS ≥ 10).

**Validates: Requirements 1.3**

### Property 3: Mode (c) ratio-based derivation

*For any* valid total_bars (≥ 120), is_ratio in (0.0, 1.0), and oos_ratio in (0.0, 1.0) where `is_ratio + oos_ratio ≤ 1.0`, the resolved (is_bars, oos_bars, n_windows) SHALL follow the four-step deterministic sequence specified in Requirement 1 criterion 4, and the resulting window count SHALL be at least 2 with IS ≥ 50 and OOS ≥ 10.

**Validates: Requirements 1.4**

### Property 4: Partitioning validation — conflicting modes and minimums

*For any* combination of partitioning inputs where (a) more than one mode detection key is non-None, or (b) no mode detection key is non-None, or (c) computed windows < 2, or (d) computed IS < 50 or OOS < 10, or (e) a numeric parameter is NaN or Inf, the resolver SHALL raise a `ValueError`.

**Validates: Requirements 1.5, 1.6, 1.7, NFR-6**

### Property 5: Window bounds correctness

*For any* valid (step, is_bars, oos_bars, mode) combination, the computed window bounds SHALL satisfy: for rolling mode, `is_start = step * oos_bars`, `is_end = step * oos_bars + is_bars`, `oos_start = is_end`, `oos_end = is_end + oos_bars`; for anchored mode, `is_start = 0`, `is_end = is_bars + step * oos_bars`, `oos_start = is_end`, `oos_end = is_end + oos_bars`.

**Validates: Requirements 2.2, 2.3**

### Property 6: Window non-overlap and adjacency

*For any* sequence of window steps produced by WFA (regardless of mode), each step's IS and OOS windows SHALL be non-overlapping (`is_end == oos_start`), and across consecutive steps, windows SHALL have no gaps or overlaps in their OOS coverage.

**Validates: Requirements 2.4**

### Property 7: Best parameter selection respects polarity

*For any* set of per-combination metric values and a given optimization_metric with known polarity, the selected best combination SHALL have the highest value for "positive" polarity metrics or the lowest value for "negative" polarity metrics, excluding NaN values. Ties SHALL resolve to the lowest grid index.

**Validates: Requirements 3.5**

### Property 8: WFE formula and interpretation bands

*For any* set of completed window results with finite IS and OOS metric values for the optimization_metric, the WFE SHALL equal `mean(OOS_values) / mean(IS_values)`, and the interpretation string SHALL be `"strong"` for WFE ≥ 0.8, `"acceptable"` for WFE in [threshold, 0.8), `"weak"` for WFE in [0.0, threshold), `"negative"` for WFE < 0.0, and `"indeterminate"` when WFE is NaN. `wfe_passed` SHALL be True iff WFE ≥ threshold and WFE is not NaN.

**Validates: Requirements 5.1, 5.2, 5.3, 5.4**

### Property 9: Parameter drift computation

*For any* sequence of per-window optimal parameter values across completed windows, the per-parameter drift metrics SHALL satisfy: (a) `std_dev` equals the population standard deviation (ddof=0), (b) `max_change` equals the maximum absolute difference between consecutive values (0.0 for length < 2), (c) `drift_coefficient` equals `std_dev / abs(mean)` when `abs(mean) > 1e-10`, else NaN. The aggregate `overall_parameter_stability` SHALL equal `1.0 - mean(clamp(drift_coeff, 0.0, 1.0))` across parameters with finite drift_coefficients.

**Validates: Requirements 6.2, 6.4**

### Property 10: OOS equity curve multiplicative chaining continuity

*For any* sequence of per-window OOS equity curves from completed windows, the combined curve SHALL satisfy: the first curve is unscaled, and each subsequent curve starts at the value where the previous curve ended (within floating-point tolerance). The combined curve length SHALL equal the sum of individual curve lengths.

**Validates: Requirements 7.1**

### Property 11: Single window failure does not abort run

*For any* WFA configuration with N ≥ 3 windows, if exactly one window step raises an exception during IS/OOS processing, the run SHALL complete with N-1 window results (the failed window marked `status="error"`) and SHALL NOT raise WalkForwardError.

**Validates: Requirements 15.2**

### Property 12: Markdown report contains required sections

*For any* WalkForwardResult with at least one completed window and `generate_report=True`, the generated report string SHALL contain: a summary header with the strategy name and WFE, a per-window table with the correct number of data rows, a parameter drift table, aggregate OOS metrics, and the WFE interpretation text. NaN metric values SHALL be rendered as `"N/A"`.

**Validates: Requirements 11.1**

### Property 13: Deterministic output

*For any* identical (strategy_class, price_data, window parameters, bar_size, sec_type, optimization_metric), two consecutive `run()` invocations SHALL produce WalkForwardResult objects with identical `wfe`, `wfe_passed`, `per_window_results` (all fields except timing), `parameter_drift`, `aggregate_oos_metrics`, and `combined_oos_equity_curve`.

**Validates: NFR-3**

---

## Testing Strategy

### Property-Based Testing

Library: **Hypothesis** (already in use across the project)

Each correctness property maps to a single Hypothesis test with `@settings(max_examples=100)`. Tests tagged with the design property reference:

```python
# Feature: walk-forward-analysis, Property 1: Mode (a) window count formula
```

### Test Classification

| Category | Count | Description |
|---|---|---|
| Property tests | 13 | Universal properties from Correctness Properties section above |
| Unit tests (example) | ~15 | Specific examples: constructor validation, default values, mock adapter calls, OOS skip for warmup, sensitivity delegation |
| Unit tests (edge case) | ~8 | NaN IS metrics, OOS too short, all-windows-fail, zero-trade OOS, single-param grid |
| Integration tests | ~6 | SQLite persistence round-trip, JSON export/import, CLI handler with mocked deps, report file generation |

### Test Boundary Design

The external boundary for WFA is `VectorbtAdapter.execute_vectorized()`. In tests:
- **Mock**: `VectorbtAdapter` — inject a mock that returns synthetic equity curves and trade PnLs of configurable shape.
- **Mock**: `MetricsCalculator.compute_all()` — for property tests that need controlled metric values, mock to return specific metric dicts.
- **Mock**: `SensitivityAnalyzer.analyze()` — mock for sensitivity integration tests (returns a synthetic `SensitivityResult` or raises).
- **Real**: `_resolve_partitioning()`, `_build_window_bounds()`, `_compute_wfe()`, `_compute_parameter_drift()`, `_build_combined_oos_curve()`, `_generate_report()` — all pure functions tested directly.
- **Temp DB**: Use `tmp_path` fixture for SQLite persistence tests.
- **Temp dir**: Use `tmp_path` for JSON/report file export tests.

### Dual Testing Approach

- **Unit tests** verify specific scenarios: correct adapter construction from SystemConfig, mode detection logic with concrete inputs, error message content for specific invalid inputs, sensitivity skip behavior, report formatting edge cases.
- **Property tests** verify universal invariants: window formula correctness across thousands of random inputs, WFE computation across random metric sequences, drift metric formulas across random parameter value sequences, non-overlap across all window configurations.

Together they provide comprehensive coverage: property tests catch generalization bugs that specific examples miss, while unit tests verify integration details and error messages that property tests don't target.

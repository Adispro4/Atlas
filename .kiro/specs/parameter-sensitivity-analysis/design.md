# Design Document — Feature 3.5b: Parameter Sensitivity Analysis

## Overview

`SensitivityAnalyzer` is a single concrete class in `src/backtest/sensitivity.py` that quantifies parameter surface characteristics for strategies that have completed a parameter sweep. It reads the full-grid CSV produced by `SweepEngine --verbose`, computes stability scores, detects cliff-edges, identifies parameter corridors, and generates 2-D heatmaps. Results are persisted as JSON, PNG, and a portable CommonMark sub-report suitable for embedding by Feature 3.5 (Backtest Reporting).

The module composes existing infrastructure — `VectorbtAdapter`, `MetricsCalculator`, and `ParquetStore` — via constructor injection. It introduces no new ABCs, plugins, or config files. All computation is NumPy-vectorized on in-memory arrays. Heatmap rendering uses `plotly.graph_objects.Heatmap` with kaleido for headless PNG export.

---

## Architecture

### Data Flow

```
Full-Grid CSV (from SweepEngine --verbose)
    │
    ▼
┌────────────────────────────────────┐
│  SensitivityAnalyzer.analyze()     │
│  ┌───────────────────────────────┐ │
│  │ 1. Load CSV → pandas DataFrame│ │
│  │ 2. Validate columns & rows    │ │
│  │ 3. Extract NumPy arrays       │ │
│  └───────────────┬───────────────┘ │
│                  ▼                  │
│  ┌───────────────────────────────┐ │
│  │ Per-metric analysis:          │ │
│  │  a. Stability scoring         │ │
│  │  b. np.gradient → cliff-edges │ │
│  │  c. 1-D corridor search       │ │
│  └───────────────┬───────────────┘ │
│                  ▼                  │
│  ┌───────────────────────────────┐ │
│  │ 1-D profile generation        │ │
│  │  (PRIMARY — always produced)  │ │
│  │  → line chart PNGs + data     │ │
│  └───────────────┬───────────────┘ │
│                  ▼                  │
│  ┌───────────────────────────────┐ │
│  │ Heatmap generation (optional) │ │
│  │  (only for 2+ params when     │ │
│  │   --heatmaps enabled)         │ │
│  │  → write_image() → PNG        │ │
│  └───────────────┬───────────────┘ │
│                  ▼                  │
│  ┌───────────────────────────────┐ │
│  │ Assemble SensitivityResult    │ │
│  │  → Pydantic validation        │ │
│  │  → Write JSON + Markdown      │ │
│  └───────────────────────────────┘ │
└────────────────────────────────────┘
```

### Re-Run Path (optional --rerun flag)

```
ParquetStore.read(symbol, sec_type, bar_size)
    │
    ▼
Strategy class.parameter_space → build_param_grid()
    │
    ▼
VectorbtAdapter.execute_vectorized(grid, indicators, rules)
    │
    ▼
MetricsCalculator.compute_all(equity_curve, trade_pnls, trade_records, bar_duration)
    │
    ▼
Constructed DataFrame (same schema as CSV) → continue to main analysis path
```

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|--------------|-----------|-------------------|--------|
| `src/backtest/vectorbt_screener.py` (SweepEngine) | Full-grid CSV | Filesystem read | CSV: param cols + `is_`-prefixed metric cols |
| `src/backtest/vectorbt_screener.py` (VectorbtAdapter) | Equity curves, trade data | Direct method call (re-run path) | NumPy arrays |
| `src/backtest/metrics.py` (MetricsCalculator) | Per-combination metrics | Direct method call (re-run path) | dict[str, float] |
| `src/data/historical/parquet_store.py` (ParquetStore) | OHLCV price data | Direct method call (re-run path) | pandas DataFrame |
| `src/strategy/implementations/*.py` | ParameterSpace definition | Dynamic import via validate_strategy_module | ParameterSpace Pydantic model |
| `src/core/config.py` (SystemConfig) | System configuration | Constructor injection | Pydantic model |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|--------------|-----------|-------------------|--------|
| `src/backtest/reporting.py` (Feature 3.5) | Markdown sub-report | Filesystem read at predictable path | CommonMark `.md` file (H3+ headings) |
| `research.py` CLI user | JSON results + PNG heatmaps | Filesystem output | JSON + PNG files |
| Future: Dashboard (Feature 6.2) | SensitivityResult JSON | Filesystem read or DB query | JSON |
| Future: Agent Decision Report (Feature 7.1) | Stability scores | Programmatic API call | SensitivityResult Pydantic model |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|-------------|-----------|---------------|---------|
| Filesystem: `research/sensitivity/` | JSON + PNG + MD files | CREATE/OVERWRITE | `analyze()` completion |
| Filesystem: `research/sensitivity/` (re-run path) | `_full_grid.csv` | CREATE | `--rerun` flag writes computed grid |

---

## Components and Interfaces

### Module Architecture

| File | Action | Responsibility |
|------|--------|---------------|
| `src/backtest/sensitivity.py` | CREATE | `SensitivityAnalyzer` class + all Pydantic models |
| `src/backtest/__init__.py` | MODIFY | Add exports for public Pydantic models |
| `research.py` | MODIFY | Add `sensitivity` subcommand + `_cmd_sensitivity()` handler |

### Class: `SensitivityAnalyzer`

```python
class SensitivityAnalyzer:
    """Orchestrates parameter sensitivity analysis for a strategy.

    Composes existing infrastructure — no new ABCs, no plugins.
    Constructor injection for all external dependencies.
    """

    def __init__(
        self,
        vectorbt_adapter: VectorbtAdapter,
        metrics_calculator: MetricsCalculator,
        parquet_store: ParquetStore,
    ) -> None: ...

    def analyze(
        self,
        strategy_name: str,
        symbol: str,
        bar_size: str,
        sec_type: str,
        metrics: list[str],
        neighborhood_pct: int = 10,
        cliff_threshold: float = 0.5,
        corridor_floor: float = 1.0,
        rerun: bool = False,
        strategy_path: Path | None = None,
        heatmaps: bool | None = None,  # None = auto (True for 2+ params, False for 1 param)
    ) -> SensitivityResult:
        """Run full sensitivity analysis. Main entry point.

        Parameters
        ----------
        strategy_name : str
            Strategy name matching [a-z][a-z0-9_]*.
        symbol : str
            Symbol matching [A-Z0-9._]+.
        bar_size : str
            Bar size string (must be in VALID_BAR_SIZES).
        sec_type : str
            Security type: STK, FUT, OPT, CASH.
        metrics : list[str]
            Metric names to analyze (must map to is_{metric} columns).
        neighborhood_pct : int
            Percentage for stability neighborhood (1-50).
        cliff_threshold : float
            Gradient magnitude threshold for cliff detection (>0.0).
        corridor_floor : float
            Minimum metric value for corridor identification.
        rerun : bool
            If True, re-runs the grid via VectorbtAdapter instead of reading CSV.
        strategy_path : Path | None
            Path to strategy file (required for re-run path).
        heatmaps : bool | None
            Whether to generate 2-D heatmaps. None = auto (True for 2+ params,
            False for 1-parameter strategies).

        Returns
        -------
        SensitivityResult
            Validated result model containing all analysis outputs.

        Raises
        ------
        FileNotFoundError
            If CSV not found and rerun=False.
        ValueError
            If grid data is insufficient for analysis.
        """
        ...

    def _load_grid_from_csv(
        self,
        strategy_name: str,
        symbol: str,
        bar_size: str,
        sec_type: str,
    ) -> tuple[pd.DataFrame, list[str], list[str]]:
        """Load full-grid CSV and separate param/metric columns.

        Returns
        -------
        tuple
            (dataframe, param_column_names, metric_column_names)
        """
        ...

    def _rerun_grid(
        self,
        strategy_path: Path,
        symbol: str,
        bar_size: str,
        sec_type: str,
    ) -> tuple[pd.DataFrame, list[str], list[str]]:
        """Re-run sweep grid via VectorbtAdapter and MetricsCalculator.

        Returns same tuple format as _load_grid_from_csv.
        """
        ...

    def _compute_stability(
        self,
        grid_values: np.ndarray,
        param_arrays: dict[str, np.ndarray],
        optimal_idx: int,
        metric_name: str,
        neighborhood_pct: int,
    ) -> StabilityScore:
        """Compute stability score for a single metric at the optimal point."""
        ...

    def _detect_cliff_edges(
        self,
        grid_values: np.ndarray,
        param_arrays: dict[str, np.ndarray],
        metric_name: str,
        cliff_threshold: float,
    ) -> list[CliffEdge]:
        """Detect cliff-edges via np.gradient along each parameter axis."""
        ...

    def _compute_corridor(
        self,
        grid_values: np.ndarray,
        param_arrays: dict[str, np.ndarray],
        optimal_idx: int,
        metric_name: str,
        corridor_floor: float,
    ) -> list[ParameterCorridor]:
        """Compute parameter corridors for a single metric."""
        ...

    def _generate_heatmaps(
        self,
        df: pd.DataFrame,
        param_columns: list[str],
        metric_columns: list[str],
        optimal_params: dict[str, float],
        output_dir: Path,
        heatmaps: bool = True,
    ) -> list[str]:
        """Generate 2-D heatmap PNGs. Returns list of relative file paths."""
        ...

    def _generate_1d_profiles(
        self,
        df: pd.DataFrame,
        param_columns: list[str],
        metric_columns: list[str],
        optimal_params: dict[str, float],
        cliff_edges: list[CliffEdge],
        output_dir: Path,
    ) -> tuple[list[str], list[dict]]:
        """Generate 1-D sensitivity profile line charts and data tables.

        For each parameter, produces a line chart showing metric value vs
        parameter value (holding other params at optimal). Also produces
        structured data tables with cliff-edge annotations.

        This is the PRIMARY analysis output — produced for ALL strategies
        regardless of parameter count.

        Returns
        -------
        tuple[list[str], list[dict]]
            (list of relative PNG file paths, list of profile data dicts)
        """
        ...

    def _write_results(
        self,
        result: SensitivityResult,
        output_dir: Path,
    ) -> None:
        """Write JSON and Markdown outputs to disk."""
        ...

    def _generate_markdown_report(
        self,
        result: SensitivityResult,
    ) -> str:
        """Render the portable CommonMark sub-report string."""
        ...
```

### CLI Handler (in `research.py`)

```python
def _cmd_sensitivity(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the sensitivity subcommand.

    Validates arguments, constructs SensitivityAnalyzer with injected
    dependencies, runs analyze(), logs summary, returns exit code.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments.
    config : SystemConfig
        Validated system configuration.

    Returns
    -------
    int
        Exit code: 0 for success, 1 for failure.
    """
    ...
```

---

## Data Models

All models defined in `src/backtest/sensitivity.py`. Frozen Pydantic BaseModels. No vectorbt/plotly/kaleido imports at module level.

```python
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class StabilityScore(BaseModel):
    """Stability score for a single metric at the optimal parameter set."""

    model_config = {"frozen": True}

    metric_name: str
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    neighborhood_size: int = Field(ge=0)
    optimal_value: float | None = None

    @field_validator("score", "optimal_value", mode="before")
    @classmethod
    def _reject_nan_inf(cls, v: float | None) -> float | None:
        """Convert NaN and infinity to None."""
        if v is None:
            return None
        if isinstance(v, float) and (v != v or v == float("inf") or v == float("-inf")):
            return None
        return v


class CliffEdge(BaseModel):
    """A detected cliff-edge point on the parameter surface."""

    model_config = {"frozen": True}

    metric_name: str
    parameter_name: str
    parameter_value: float
    gradient_magnitude: float
    metric_value: float

    @field_validator("gradient_magnitude", "metric_value", "parameter_value", mode="before")
    @classmethod
    def _reject_nan_inf(cls, v: float) -> float:
        if isinstance(v, float) and (v != v or v == float("inf") or v == float("-inf")):
            msg = f"NaN or infinity not allowed: {v}"
            raise ValueError(msg)
        return v


class ParameterCorridor(BaseModel):
    """Contiguous range where a metric stays above the configured floor."""

    model_config = {"frozen": True}

    metric_name: str
    parameter_name: str
    lower_bound: float
    upper_bound: float
    width: float = Field(ge=0.0)

    @field_validator("lower_bound", "upper_bound", "width", mode="before")
    @classmethod
    def _reject_nan_inf(cls, v: float) -> float:
        if isinstance(v, float) and (v != v or v == float("inf") or v == float("-inf")):
            msg = f"NaN or infinity not allowed: {v}"
            raise ValueError(msg)
        return v


class ProfileDataPoint(BaseModel):
    """Single point in a 1-D sensitivity profile."""

    model_config = {"frozen": True}

    parameter_value: float
    metric_value: float
    is_cliff_edge: bool = False


class ParameterProfile(BaseModel):
    """1-D sensitivity profile for a single parameter-metric pair."""

    model_config = {"frozen": True}

    metric_name: str
    parameter_name: str
    data_points: list[ProfileDataPoint]


class SensitivityResult(BaseModel):
    """Root result model composing all sensitivity analysis outputs."""

    model_config = {"frozen": True}

    strategy_name: str
    symbol: str
    bar_size: str
    sec_type: str
    analyzed_metrics: list[str]
    stability_scores: list[StabilityScore]
    cliff_edges: list[CliffEdge]
    corridors: list[ParameterCorridor]
    heatmap_paths: list[str] = Field(default_factory=list)
    profiles: list[ParameterProfile] = Field(default_factory=list)
    profile_chart_paths: list[str] = Field(default_factory=list)
    json_path: str | None = None
    markdown_path: str | None = None
```

---

## Error Handling

### Error Handling Matrix

| Error Condition | Exception Type | Recovery Action | Log Level |
|-----------------|---------------|-----------------|-----------|
| CSV not found (no --rerun) | `FileNotFoundError` | Abort with descriptive message suggesting `--verbose` sweep | ERROR |
| CSV has <1 param cols or 0 metric cols | `ValueError` | Abort with column counts | ERROR |
| <3 valid rows after NaN exclusion | `ValueError` | Abort with row counts | ERROR |
| Strategy class not discoverable (--rerun) | `ValueError` | Abort with strategy name | ERROR |
| ParquetStore has no data (--rerun) | `ValueError` | Abort with symbol/bar_size/sec_type | ERROR |
| VectorbtAdapter execution failure (--rerun) | Re-raised with context | Abort, wrap original exception | ERROR |
| Requested metric not in CSV columns | Skip metric, continue | Log available columns | WARNING |
| All requested metrics invalid | `ValueError` | Abort with metric list + available columns | ERROR |
| Neighborhood has <3 points | Report score as None | Continue analysis | WARNING |
| Parameter axis has <3 grid points | Proceed with unreliable gradient | Continue analysis | WARNING |
| Plotly/kaleido not available | Skip PNG generation | Continue, produce JSON + MD | WARNING |
| Heatmap write_image failure | Skip that heatmap | Continue with remaining | WARNING |
| Pairwise heatmap <2 rows per axis | Skip that pair | Continue with remaining | WARNING |
| Output directory not writable | `PermissionError` / `OSError` | Abort with target path | ERROR |
| Pydantic validation failure on result | `ValidationError` | Abort, no partial output written | ERROR |
| Optimal metric value is NaN | Report score as None | Continue with other metrics | WARNING |
| CLI argument out of valid range | Log error, exit(1) | argparse error or manual validation | ERROR |

---

## Testing Strategy

### Unit Testing

- Test `_load_grid_from_csv` with fixture CSVs (valid, missing, malformed, NaN rows)
- Test `_compute_stability` with known flat and steep surfaces
- Test `_detect_cliff_edges` with synthetic gradient arrays
- Test `_compute_corridor` with known corridor shapes
- Test Pydantic model validators (NaN → None, round-trip serialization)
- Test `_generate_markdown_report` output structure (H3 headings, table format)
- Test CLI argument validation (pattern matching, range checking)
- Test edge cases: single-param strategy (no heatmaps), all-identical metric values, boundary optima

### Integration Testing

- End-to-end: load a real full-grid CSV, run `analyze()`, verify JSON/MD/PNG outputs
- Re-run path: provide a strategy with `parameter_space`, verify grid construction and metric computation
- CLI: invoke `_cmd_sensitivity` with valid args, verify exit code 0 and output files exist

### Property-Based Testing (Hypothesis)

Property-based testing is appropriate for this feature because:
- The core computations (stability scoring, gradient-based cliff detection, corridor search) are pure functions operating on NumPy arrays
- Behavior varies meaningfully with input (different grid shapes, metric surfaces, parameter distributions)
- The input space is large (arbitrary 2-D+ grids with continuous metric values)
- Running 100+ iterations with random grids will surface edge cases that hand-picked examples miss

**Library**: Hypothesis (already in use per `.hypothesis/` directory in workspace root)
**Minimum iterations**: 100 per property test

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Stability score is bounded [0.0, 1.0] or None

*For any* valid grid of metric values with at least 3 neighborhood points, the computed stability score SHALL be a float in the closed interval [0.0, 1.0]. If the neighborhood has fewer than 3 points, the score SHALL be None.

**Validates: Requirements 3.1, 3.3**

### Property 2: Flat surface yields maximum stability

*For any* grid where all metric values are identical (std = 0), the stability score SHALL equal 1.0 (given sufficient neighborhood points exist).

**Validates: Requirements 3.1**

### Property 3: Cliff-edges exceed threshold

*For any* grid point flagged as a cliff-edge, its absolute gradient magnitude along the flagged axis SHALL exceed the configured `cliff_threshold`. Conversely, no unflagged point shall have gradient magnitude exceeding the threshold.

**Validates: Requirements 4.1, 4.2**

### Property 4: Corridor contains the optimal point

*For any* computed parameter corridor with width > 0, the optimal parameter value for that parameter SHALL lie within [lower_bound, upper_bound] inclusive.

**Validates: Requirements 5.1, 5.2**

### Property 5: Corridor floor is respected

*For any* grid point within a reported corridor (parameter value in [lower_bound, upper_bound] with other params at optimal), the target metric value at that point SHALL be at or above the configured `corridor_floor`.

**Validates: Requirements 5.1**

### Property 6: JSON round-trip integrity

*For any* valid `SensitivityResult` instance, serializing to JSON via `model_dump_json()` and deserializing back via `SensitivityResult.model_validate_json()` SHALL produce a model instance equal to the original.

**Validates: Requirements 9.5**

### Property 7: NaN/Inf rejection in models

*For any* float value that is NaN or infinity passed to a `StabilityScore.score` or `StabilityScore.optimal_value` field, the validator SHALL convert it to None. For `CliffEdge` and `ParameterCorridor` numeric fields, the validator SHALL raise `ValidationError`.

**Validates: Requirements 9.4**

### Property 8: 1-D profiles contain all grid points on the slice

*For any* parameter profile, the number of data points SHALL equal the number of unique values for that parameter in the grid slice (with other params at optimal). No grid points are skipped or duplicated.

**Validates: Requirements 12.1, 12.7**

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Research-only feature — single operator, single process, file-based I/O
- No live execution interaction, no dashboard integration in this spec
- No multi-tenant, no distributed compute

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS) — `pathlib.Path` for all paths
- [x] All paths use `pathlib.Path`
- [x] No new SQLite tables — filesystem-based output only
- [x] No new config.yaml keys — all parameters via CLI args with defaults
- [x] Single-process architecture — NumPy vectorized computation
- [x] Direct Python imports for module communication
- [x] File-based logging via `logging.getLogger(__name__)`
- [x] Headless-capable — no `fig.show()`, no GUI, no interactive prompts

### Complexity Budget
- [x] No abstract factory — `SensitivityAnalyzer` is a single concrete class
- [x] No plugin discovery — metric names validated against CSV columns directly
- [x] No generic middleware chains — explicit sequential computation
- [x] No event bus — direct method calls
- [x] No ORM — CSV read via pandas, JSON write via Pydantic `.model_dump_json()`
- [x] No multi-broker abstractions — research-only feature, no broker interaction

---

## MTF/Risk/Data Guardrails Verification

| Check | Status | Justification |
|-------|--------|---------------|
| Closed Bars Only | N/A | Feature reads pre-computed grid data, not live bars |
| 1-Minute Atomic Baseline | N/A | No bar aggregation performed |
| UTC Normalization | N/A | No timestamp processing |
| Contiguous Index | N/A | Operates on parameter grid, not time series |
| Parquet Filename Metadata | N/A | Reads Parquet only via ParquetStore (re-run path) |
| Cross-Timeframe Verification | N/A | No multi-timeframe logic |
| Staleness Guard | N/A | Offline research feature |
| Janus Inbound / Direct Outbound | N/A | No TWS connection |
| 3-Policy Order Lifecycle | N/A | No order submission |
| GTC Bracket Children | N/A | No order submission |
| 10-Gate Risk Matrix | N/A | No order submission |
| Signal Freshness Windows | N/A | No live signals |
| No-Fly Zone | N/A | No live trading |
| Daily Strategy Wake | N/A | CLI-invoked, not scheduled |
| Write-Ahead Order Audit | N/A | No orders |
| PermId Tracking | N/A | No orders |
| Decimal Money Path | N/A | All values are float64 metric scores (research path, not money) |

---

## Implementation Details

### Heavy Import Deferral

Vectorbt, plotly, and kaleido MUST be imported at function scope only — never at module level:

```python
# Module level: only stdlib, numpy, pandas, pydantic, pathlib, logging
import logging
from pathlib import Path

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, field_validator

# Function scope (inside _generate_heatmaps, _rerun_grid, etc.):
def _generate_heatmaps(self, ...):
    import plotly.graph_objects as go  # noqa: PLC0415
    from plotly.io import write_image  # noqa: PLC0415
    ...
```

### Grid Loading Strategy

CSV is loaded ONCE into a pandas DataFrame at the start of `analyze()`. Parameter columns and metric columns are immediately separated into NumPy arrays. All subsequent computation works on these arrays — no repeated DataFrame operations.

```python
# Pseudo-code for grid loading
df = pd.read_csv(csv_path)
# Columns before first "is_" prefix = param columns
# All "is_" prefixed columns = metric columns
param_cols = [c for c in df.columns if not c.startswith("is_")]
metric_cols = [c for c in df.columns if c.startswith("is_")]

# Convert to NumPy for vectorized computation
param_arrays = {col: df[col].to_numpy(dtype=np.float64) for col in param_cols}
metric_arrays = {col: df[col].to_numpy(dtype=np.float64) for col in metric_cols}
```

### Stability Scoring Algorithm

```python
# 1. Find optimal index (row with highest value of primary metric)
optimal_idx = np.argmax(metric_array)
optimal_params = {name: param_arrays[name][optimal_idx] for name in param_cols}

# 2. Compute neighborhood mask
mask = np.ones(len(metric_array), dtype=bool)
for param_name, optimal_val in optimal_params.items():
    if optimal_val == 0.0:
        # Use ±1 grid step for zero-valued parameters
        unique_vals = np.unique(param_arrays[param_name])
        idx_in_unique = np.searchsorted(unique_vals, optimal_val)
        lo = unique_vals[max(0, idx_in_unique - 1)]
        hi = unique_vals[min(len(unique_vals) - 1, idx_in_unique + 1)]
    else:
        lo = optimal_val * (1 - neighborhood_pct / 100)
        hi = optimal_val * (1 + neighborhood_pct / 100)
    mask &= (param_arrays[param_name] >= lo) & (param_arrays[param_name] <= hi)

neighborhood_values = metric_array[mask]

# 3. Compute score
if len(neighborhood_values) < 3:
    return None  # insufficient density
epsilon = 1e-8
std_neighborhood = np.std(neighborhood_values, ddof=0)
metric_at_optimum = metric_array[optimal_idx]
score = max(0.0, min(1.0, 1.0 - (std_neighborhood / max(epsilon, abs(metric_at_optimum)))))
```

### Cliff-Edge Detection Algorithm

```python
# For each parameter axis, reshape the metric surface and compute gradient
for param_name in param_cols:
    unique_vals = np.sort(np.unique(param_arrays[param_name]))
    spacing = np.diff(unique_vals)
    
    # Build 1-D slice along this axis (holding other params at optimal)
    # Or for full grid: compute gradient along the reshaped axis
    gradient = np.gradient(metric_slice, unique_vals)
    
    # Flag points where |gradient| > cliff_threshold
    cliff_mask = np.abs(gradient) > cliff_threshold
    for idx in np.where(cliff_mask)[0]:
        cliff_edges.append(CliffEdge(
            metric_name=metric_name,
            parameter_name=param_name,
            parameter_value=float(unique_vals[idx]),
            gradient_magnitude=float(np.abs(gradient[idx])),
            metric_value=float(metric_slice[idx]),
        ))
```

### Corridor Identification Algorithm

```python
# For each parameter: 1-D slice with other params at optimal
for param_name in param_cols:
    # Filter to rows where all OTHER params match optimal
    slice_mask = np.ones(len(df), dtype=bool)
    for other_param in param_cols:
        if other_param != param_name:
            slice_mask &= (param_arrays[other_param] == optimal_params[other_param])
    
    slice_values = metric_array[slice_mask]
    slice_param_vals = param_arrays[param_name][slice_mask]
    
    # Sort by parameter value
    sort_idx = np.argsort(slice_param_vals)
    sorted_metrics = slice_values[sort_idx]
    sorted_params = slice_param_vals[sort_idx]
    
    # Find optimal index in this slice
    opt_idx_in_slice = np.searchsorted(sorted_params, optimal_params[param_name])
    
    # Expand outward from optimal while metric >= corridor_floor
    lo_idx = opt_idx_in_slice
    hi_idx = opt_idx_in_slice
    while lo_idx > 0 and sorted_metrics[lo_idx - 1] >= corridor_floor:
        lo_idx -= 1
    while hi_idx < len(sorted_metrics) - 1 and sorted_metrics[hi_idx + 1] >= corridor_floor:
        hi_idx += 1
    
    # Check that optimal point itself meets floor
    if sorted_metrics[opt_idx_in_slice] < corridor_floor:
        width = 0.0
        lo_bound = hi_bound = optimal_params[param_name]
    else:
        lo_bound = float(sorted_params[lo_idx])
        hi_bound = float(sorted_params[hi_idx])
        width = hi_bound - lo_bound
```

### Heatmap Generation (Optional — 2+ Parameters)

Heatmaps are only generated when `heatmaps=True` (default for 2+ parameter strategies). Single-parameter strategies skip this section entirely.

For strategies with exactly 2 parameters: single heatmap per metric using the full grid.

For strategies with 3+ parameters: C(n,2) pairwise heatmaps per metric, filtering to rows where unplotted parameters equal their optimal values.

```python
from itertools import combinations

def _generate_heatmaps(self, df, param_columns, metric_columns, optimal_params, output_dir):
    import plotly.graph_objects as go

    heatmap_paths = []
    pairs = list(combinations(param_columns, 2))

    for metric_col in metric_columns:
        metric_name = metric_col.removeprefix("is_")
        for param_x, param_y in pairs:
            # Filter: unplotted params at optimal
            mask = pd.Series(True, index=df.index)
            for p in param_columns:
                if p not in (param_x, param_y):
                    mask &= (df[p] == optimal_params[p])
            subset = df[mask]

            if subset[param_x].nunique() < 2 or subset[param_y].nunique() < 2:
                # Skip — insufficient data for this pair
                continue

            # Pivot to 2-D matrix
            pivot = subset.pivot_table(
                index=param_y, columns=param_x, values=metric_col, aggfunc="first"
            )

            fig = go.Figure(data=go.Heatmap(
                z=pivot.values,
                x=pivot.columns.tolist(),
                y=pivot.index.tolist(),
                colorscale="RdYlGn",
                colorbar=dict(title=metric_name),
            ))
            fig.update_layout(
                title=f"{metric_name}: {param_x} vs {param_y}",
                xaxis_title=param_x,
                yaxis_title=param_y,
            )

            filename = f"heatmap_{metric_name}_{param_x}_vs_{param_y}.png"
            filepath = output_dir / filename
            try:
                fig.write_image(str(filepath), width=800, height=600)
                heatmap_paths.append(filename)
            except Exception:
                logger.warning(
                    "Failed to write heatmap: %s",
                    filename,
                    extra={"domain": "[SYSTEM.DATA]"},
                )

    return heatmap_paths
```

### 1-D Sensitivity Profile Generation (Primary Output)

For each parameter, a 1-D slice is extracted (other params at optimal). This is the SAME slice used internally by corridor and cliff-edge detection — computed ONCE and reused.

```python
def _generate_1d_profiles(self, df, param_columns, metric_columns, optimal_params, cliff_edges, output_dir):
    import plotly.graph_objects as go

    profile_paths = []
    profile_data = []

    for metric_col in metric_columns:
        metric_name = metric_col.removeprefix("is_")
        for param_name in param_columns:
            # Filter to 1-D slice (same as corridor computation)
            mask = pd.Series(True, index=df.index)
            for other_param in param_columns:
                if other_param != param_name:
                    mask &= (df[other_param] == optimal_params[other_param])
            slice_df = df[mask].sort_values(param_name)

            # Build data points with cliff-edge annotation
            param_values = slice_df[param_name].tolist()
            metric_values = slice_df[metric_col].tolist()

            # Mark cliff-edge points
            cliff_set = {
                (ce.parameter_name, ce.parameter_value)
                for ce in cliff_edges
                if ce.metric_name == metric_name and ce.parameter_name == param_name
            }
            data_points = [
                ProfileDataPoint(
                    parameter_value=pv,
                    metric_value=mv,
                    is_cliff_edge=(param_name, pv) in cliff_set,
                )
                for pv, mv in zip(param_values, metric_values)
            ]

            profile_data.append(ParameterProfile(
                metric_name=metric_name,
                parameter_name=param_name,
                data_points=data_points,
            ))

            # Render line chart
            fig = go.Figure(data=go.Scatter(
                x=param_values,
                y=metric_values,
                mode="lines+markers",
                name=f"{metric_name} vs {param_name}",
            ))
            fig.update_layout(
                title=f"{metric_name}: {param_name} sensitivity",
                xaxis_title=param_name,
                yaxis_title=metric_name,
            )

            filename = f"profile_{metric_name}_{param_name}.png"
            filepath = output_dir / filename
            try:
                fig.write_image(str(filepath), width=800, height=400)
                profile_paths.append(filename)
            except Exception:
                logger.warning(
                    "Failed to write profile chart: %s",
                    filename,
                    extra=_DOMAIN,
                )

    return profile_paths, profile_data
```

### Output Directory Structure

```
research/sensitivity/{strategy_name}/{sec_type}/{bar_size}/{symbol}/
├── sensitivity_results.json
├── sensitivity_report.md
├── profile_sharpe_fast_period.png          ← PRIMARY (always)
├── profile_sharpe_slow_period.png          ← PRIMARY (always)
├── profile_max_drawdown_fast_period.png    ← PRIMARY (always)
├── profile_max_drawdown_slow_period.png    ← PRIMARY (always)
├── heatmap_sharpe_fast_period_vs_slow_period.png      ← OPTIONAL (2+ params)
├── heatmap_max_drawdown_fast_period_vs_slow_period.png ← OPTIONAL (2+ params)
└── ...
```

### Markdown Sub-Report Format

```markdown
### Stability Scores

| Metric | Score | Neighborhood Size | Optimal Value |
|--------|-------|-------------------|---------------|
| sharpe | 0.85 | 42 | 1.92 |
| max_drawdown | N/A | 2 | -0.12 |

### Cliff-Edge Warnings

| Metric | Parameter | Value | Gradient | Metric Value |
|--------|-----------|-------|----------|--------------|
| sharpe | fast_period | 14.0 | 0.72 | 1.45 |

### Parameter Corridors

| Metric | Parameter | Lower Bound | Upper Bound | Width |
|--------|-----------|-------------|-------------|-------|
| sharpe | fast_period | 8.0 | 14.0 | 6.0 |
| sharpe | slow_period | 25.0 | 35.0 | 10.0 |

### 1-D Sensitivity Profiles

#### sharpe

![sharpe: fast_period](./profile_sharpe_fast_period.png)
![sharpe: slow_period](./profile_sharpe_slow_period.png)

#### max_drawdown

![max_drawdown: fast_period](./profile_max_drawdown_fast_period.png)
![max_drawdown: slow_period](./profile_max_drawdown_slow_period.png)

### Heatmaps (optional)

![Heatmap](./heatmap_sharpe_fast_period_vs_slow_period.png)
![Heatmap](./heatmap_max_drawdown_fast_period_vs_slow_period.png)
```

### Security Validation (CLI)

All path-forming arguments validated BEFORE file path construction:

```python
import re

STRATEGY_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9._]+$")
VALID_SEC_TYPES = {"STK", "FUT", "OPT", "CASH"}

def _validate_sensitivity_args(args):
    if not STRATEGY_PATTERN.match(args.strategy):
        # log error, return 1
    if not SYMBOL_PATTERN.match(args.symbol):
        # log error, return 1
    if args.sec_type not in VALID_SEC_TYPES:
        # log error, return 1
    if args.bar_size not in VALID_BAR_SIZES:
        # log error, return 1
```

### Logging Convention

All log calls use `{"domain": "[SYSTEM.DATA]"}` extra dict, consistent with other research-path modules:

```python
logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

logger.info("Sensitivity analysis complete for %s/%s", strategy_name, symbol, extra=_DOMAIN)
logger.warning("Excluded %d rows with NaN metrics (total: %d)", excluded, total, extra=_DOMAIN)
```

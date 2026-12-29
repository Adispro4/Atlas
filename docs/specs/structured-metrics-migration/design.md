# Design Document — Feature 3.3b: Structured IS/OOS Metrics Migration

## Overview

This feature migrates the `metrics_json` column in the `strategies` table from a flat format (single merged metrics dict) to a structured format with explicit `is_metrics` and `oos_metrics` separation. The migration touches one writer, three readers, one merger, and nine test files — all within `src/backtest/`. No new files, classes, dependencies, or database tables are created.

The correctness problem: the current flat format stores metrics computed from the **full equity curve** (IS + OOS combined). This means:

1. The `SharpeRatioEvaluator`'s degradation check `(IS_Sharpe - OOS_Sharpe) / IS_Sharpe > 0.35` always computes 0.0 because IS and OOS metrics are copies of each other.
2. All downstream consumers reading "OOS metrics" receive full-period metrics that include in-sample data.

After this migration, the writer splits the equity curve at the IS/OOS boundary, computes `MetricsCalculator.compute_all()` on each slice independently, and persists a structured JSON blob. All readers extract IS and OOS metrics from their respective keys without any flat-format fallback.

---

## Architecture

### Change Topology

```
                          WRITER (split + compute)
                                  │
                  ┌───────────────┼───────────────────┐
                  │               │                   │
                  ▼               ▼                   ▼
            EVAL READER     STRESS READER      PIPELINE READER
         (evaluate_strategy)  (_get_oos)     (_run_post_sweep)
                  │
                  ▼
            EVAL MERGER
       (update_strategy_registry)
```

### Modified Production Files

| File | Responsibility | Change Summary |
|------|----------------|----------------|
| `src/backtest/zipline_portfolio_engine.py` | Writer | Split equity curve at IS/OOS boundary, compute metrics per slice, serialize structured JSON |
| `src/backtest/evaluation.py` | Reader + Merger | Remove flat-format fallback in `evaluate_strategy()`; preserve structured keys in `update_strategy_registry()` |
| `src/backtest/stress_test.py` | Reader | Remove `get("oos_metrics", metrics_data)` fallback in `_get_original_oos_metrics()`; read `bar_size` from top-level in `_load_strategy_params()` |
| `src/backtest/pipeline.py` | Reader | Return `PortfolioSimResult` from `_run_zipline_for_candidate()`; compute IS/OOS split from equity curve instead of `oos_metrics = dict(is_metrics)` |

### Modified Test Files (9 files per Req 6)

| Test File | Fixture Change |
|-----------|---------------|
| `tests/unit/backtest/test_evaluation.py` | Convert flat `{"sharpe": 1.5, ...}` fixtures and default in `_init_pipeline_registry()` |
| `tests/unit/backtest/test_evaluation_cli.py` | Convert flat fixtures in `_init_evaluate_registry()` |
| `tests/unit/backtest/test_stress_test.py` | Convert `{"bar_size": "5 mins"}` fixtures to structured format |
| `tests/unit/backtest/test_stress_test_cli.py` | Convert flat fixtures |
| `tests/unit/backtest/test_pipeline.py` | Convert flat fixtures in pipeline registry helpers |
| `tests/unit/backtest/test_zipline_portfolio_engine.py` | Verify writer output is structured; schema-only fixtures unchanged per Req 6.7 |
| `tests/integration/backtest_pipeline/test_pipeline_e2e.py` | Convert flat fixtures |
| `tests/integration/backtest_pipeline/test_pipeline_real_data.py` | Convert flat fixtures |
| `tests/integration/backtest_pipeline/test_pipeline_zipline.py` | Convert flat fixtures |

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/backtest/zipline_portfolio_engine.py` → `ZiplineSimOutput` | Per-strategy equity curves | `sim_output.per_strategy_equity_curves[name]` | `np.ndarray` (1-D float64) | ✅ `ZiplineSimOutput` dataclass line 139: `per_strategy_equity_curves: dict[str, np.ndarray]` |
| `src/backtest/zipline_portfolio_engine.py` → `ZiplineSimOutput` | Per-strategy trade records | `sim_output.trade_records[name]` | `np.ndarray` with `TRADE_RECORD_DTYPE` (has `exit_bar` as `np.int64`) | ✅ `_numpy_fallback.py` line 28: `TRADE_RECORD_DTYPE` confirmed; `ZiplineSimOutput.trade_records: dict[str, np.ndarray]` |
| `src/backtest/zipline_portfolio_engine.py` → `ZiplineSimOutput` | Per-strategy trade PnLs | `sim_output.trade_pnls[name]` | `np.ndarray` (1-D float64) | ✅ `ZiplineSimOutput.trade_pnls: dict[str, np.ndarray]` |
| `src/backtest/zipline_portfolio_engine.py` → `ZiplineSimOutput` | Per-strategy close prices | `sim_output.per_strategy_close[name]` | `np.ndarray` (1-D float64) | ✅ `ZiplineSimOutput.per_strategy_close: dict[str, np.ndarray]` |
| `src/backtest/metrics.py` → `MetricsCalculator` | Computed metrics for a slice | `compute_all(equity_curve, trade_pnls, trade_records, bar_duration_minutes, close)` → `dict[str, float]` | `dict[str, float]` (may contain NaN) | ✅ `MetricsCalculator.compute_all()` signature verified at line 511 |
| `src/core/config.py` → `SystemConfig.backtest.oos_split_ratio` | OOS split ratio | Python attribute access | `float` (e.g., 0.3) | ✅ Used in current `_persist_to_registry()` as `self._system_config.backtest.oos_split_ratio` |
| `src/backtest/zipline_portfolio_engine.py` → `PortfolioSimResult` | Full sim result including equity curves | Return from `ZiplinePortfolioEngine.run()` | `PortfolioSimResult` (frozen dataclass) | ✅ Verified: has `per_strategy_equity_curves` but does NOT have `trade_records` or `trade_pnls` |
| `strategy_registry.sqlite` → `strategies.metrics_json` | Persisted metrics JSON blob | SQLite `SELECT` | `TEXT` column containing JSON string | ✅ Read by `evaluate_strategy()`, `_get_original_oos_metrics()`, `_load_strategy_params()` |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/backtest/evaluation.py` → `evaluate_strategy()` | Structured metrics JSON | SQLite `SELECT` → `json.loads()` → extract `"is_metrics"` / `"oos_metrics"` | `dict` with `"is_metrics"`, `"oos_metrics"` sub-dicts, plus `"data_start_date"`, `"data_end_date"`, `"bar_size"` at top level | ✅ Current code at line 905 reads `metrics_json_str` and parses. Flat fallback to be removed. |
| `src/backtest/evaluation.py` → `update_strategy_registry()` | Structured metrics + evaluation merge | SQLite `SELECT` → merge `"evaluation"` key → `UPDATE` | Original structured keys preserved; `"evaluation"` added as sibling | ✅ Current code at line 430 reads existing `metrics_json`, adds `"evaluation"` key, writes back |
| `src/backtest/stress_test.py` → `_get_original_oos_metrics()` | OOS metrics for baseline comparison | SQLite `SELECT` → `json.loads()` → extract `"oos_metrics"` | `dict[str, float \| None]` | ✅ Current code at line 1160 uses `metrics_data.get("oos_metrics", metrics_data)`. Fallback to be removed. |
| `src/backtest/stress_test.py` → `_load_strategy_params()` | `bar_size` string for re-simulation | SQLite `SELECT` → `json.loads()` → extract `"bar_size"` from top-level | `str` (e.g., `"5 mins"`) | ✅ Current code at line 418 reads `metrics_data.get("bar_size", original_bar_size)`. Already reads from top level. |
| `src/backtest/pipeline.py` → `_run_post_sweep()` | IS/OOS metrics for in-memory evaluation | In-memory equity curve split from `PortfolioSimResult.per_strategy_equity_curves` → `MetricsCalculator.compute_all()` per slice | `dict[str, float \| None]` for IS and OOS independently | ✅ Current code at line 2048 does `oos_metrics = dict(is_metrics)`. To be replaced with equity curve split. |
| `src/backtest/correlation.py` (Feature 3.9 — PLANNED, not yet built) | `oos_metrics["sharpe"]` from structured format | SQLite `SELECT` → `json.loads()` → `["oos_metrics"]["sharpe"]` | `float \| None` | PLANNED — not yet implemented. spec_phase_issues #27 confirms this feature reads structured format with no fallback. |
| `src/live/drift.py` (Feature 5.3 — PLANNED, not yet built) | OOS metrics from registry for baseline comparison | SQLite `SELECT` → `json.loads()` → `["oos_metrics"]` | `dict[str, float \| None]` | PLANNED — not yet implemented. DR-02 spec confirms automated retrieval of OOS baselines. |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `strategies.metrics_json` | `UPDATE` (via `INSERT OR REPLACE`) | `_persist_to_registry()` writes structured JSON on each Zipline simulation with `persist=True` |
| `strategy_registry.sqlite` | `strategies.metrics_json` | `UPDATE` (merge) | `update_strategy_registry()` adds `"evaluation"` key alongside structured keys |

### Type Consistency Notes

| Interface | Claimed Type | Actual Type | Status |
|---|---|---|---|
| `MetricsCalculator.compute_all()` → return | `dict[str, float]` | `dict[str, float]` (values may be `float('nan')`) | ✅ Match. NaN sanitized to `null` at serialization. |
| `PortfolioSimResult.per_strategy_equity_curves` | `dict[str, np.ndarray]` | `dict[str, np.ndarray]` | ✅ Match. |
| `PortfolioSimResult` — trade data | N/A | Does NOT contain `trade_records` or `trade_pnls` | ✅ Acknowledged. Pipeline passes `None` for trade data when computing IS/OOS from in-memory equity curve. |
| `TRADE_RECORD_DTYPE.exit_bar` | `np.int64` | `np.int64` | ✅ Match. Used for trade partitioning in writer. |

---

## Components and Interfaces

### Component 1: Structured Metrics Writer (`_persist_to_registry` modification)

**File**: `src/backtest/zipline_portfolio_engine.py`

**Current behavior**: Calls `_serialize_metrics_with_dates(metrics, data_start_date, data_end_date)` which produces a flat JSON blob with all metric keys at top level.

**New behavior**: Splits equity curve, computes IS/OOS metrics separately, serializes as structured JSON.

#### Modified Method: `_persist_to_registry`

```python
def _persist_to_registry(
    self,
    db_path: Path,
    strategies: list[BaseStrategy],
    per_strategy_metrics: dict[str, dict[str, float]],
    sim_output: ZiplineSimOutput,
    data_start_date: str | None = None,
    data_end_date: str | None = None,
) -> None:
    """Persist simulation results with structured IS/OOS metrics."""
```

**Signature**: Unchanged. All existing callers (`run()` with `persist=True`) continue to work.

**Internal changes**:

1. For each strategy, extract `equity_curve`, `trade_pnls`, `trade_records`, `close` from `sim_output`.
2. Compute `is_bar_count = floor(total_bar_count * (1.0 - oos_split_ratio))`.
3. Split equity curve: `is_equity = equity_curve[:is_bar_count]`, `oos_equity = equity_curve[is_bar_count:]`.
4. Split close prices (if available): `is_close = close[:is_bar_count]`, `oos_close = close[is_bar_count:]`.
5. Partition trade records by `exit_bar` field: IS trades have `exit_bar < is_bar_count`, OOS trades have `exit_bar >= is_bar_count`. Split `trade_pnls` in parallel using the same mask.
6. Call `MetricsCalculator.compute_all()` on each slice (passing `None` for slices with < 2 bars).
7. Sanitize NaN/Inf → `null` in both dicts.
8. Serialize as structured JSON with 5 top-level keys.

#### New Method: `_serialize_structured_metrics`

Replaces `_serialize_metrics_with_dates` for the persist path.

```python
@staticmethod
def _serialize_structured_metrics(
    is_metrics: dict[str, float],
    oos_metrics: dict[str, float],
    data_start_date: str | None,
    data_end_date: str | None,
    bar_size: str,
) -> str:
    """Serialize IS/OOS metrics to structured JSON with NaN/Inf → null.

    Returns JSON with exactly 5 top-level keys: is_metrics, oos_metrics,
    data_start_date, data_end_date, bar_size.
    """
```

**Note**: `_serialize_metrics_with_dates` is retained for now (it may have other callers or be useful for `_serialize_metrics` which is also static). If dead after migration, removal is a cleanup task but not part of this spec's scope.

#### Trade Partitioning Logic

```python
def _partition_trades(
    trade_records: np.ndarray | None,
    trade_pnls: np.ndarray | None,
    is_bar_count: int,
) -> tuple[
    np.ndarray | None, np.ndarray | None,  # IS records, IS pnls
    np.ndarray | None, np.ndarray | None,  # OOS records, OOS pnls
]:
    """Partition trade arrays by exit_bar boundary.

    Trades with exit_bar < is_bar_count → IS.
    Trades with exit_bar >= is_bar_count → OOS.
    trade_pnls[i] stays paired with trade_records[i] after split.
    """
```

This is a static helper within the module scope (not a class method) to keep the `_persist_to_registry` method readable.

### Component 2: Evaluation Reader (`evaluate_strategy` modification)

**File**: `src/backtest/evaluation.py`

**Current behavior**: Checks for structured format first, then falls back to flat format (iterates top-level numeric keys, copies to both IS and OOS). This fallback is the root cause of the overfitting-detection bypass.

**New behavior**: Expects structured format only. Raises `EvaluationError` if structured keys are absent.

#### Modified Method: `EvaluationPipeline.evaluate_strategy`

```python
def evaluate_strategy(self, strategy_name: str) -> EvaluationResult:
```

**Signature**: Unchanged.

**Internal changes**:

1. After `json.loads(metrics_json_str)`, validate that result is a dict.
2. If `metrics_json_str` is `None`, empty, or invalid JSON → raise `EvaluationError` with `strategy_name`.
3. If parsed dict lacks both `"is_metrics"` and `"oos_metrics"` keys → raise `EvaluationError` indicating re-run needed.
4. Extract `is_metrics = metrics_data["is_metrics"]`, `oos_metrics = metrics_data["oos_metrics"]`.
5. Validate `{"sharpe", "max_drawdown"} ⊆ oos_metrics.keys()` (and same for IS where required).
6. **Remove entirely**: the `else` branch that iterates `metrics_data.items()` and builds `oos_metrics` from flat numeric keys, plus the `is_metrics = dict(oos_metrics)` copy line.

### Component 3: Evaluation Merger (`update_strategy_registry` modification)

**File**: `src/backtest/evaluation.py`

**Current behavior**: Reads existing `metrics_json`, deserializes, adds `"evaluation"` key, serializes back.

**New behavior**: Identical logic — the function already preserves all existing top-level keys (including `"is_metrics"` and `"oos_metrics"`) because it uses dict merge. No code change needed beyond verification.

**Verification**: The current `existing_metrics["evaluation"] = evaluation_data` pattern naturally preserves sibling keys. After migration, the blob will contain `is_metrics`, `oos_metrics`, `data_start_date`, `data_end_date`, `bar_size`, and `evaluation`. The only potential issue is if the function somehow filters keys — it does not (confirmed by code review).

**Action**: Add a unit test assertion per Req 6.6 confirming structured keys survive the merge. No production code change.

### Component 4: Stress Test Reader (`_get_original_oos_metrics` + `_load_strategy_params` modifications)

**File**: `src/backtest/stress_test.py`

#### Modified Method: `StressTestRunner._get_original_oos_metrics`

```python
def _get_original_oos_metrics(self, strategy_name: str) -> dict[str, float | None]:
```

**Signature**: Unchanged.

**Internal changes**:

1. Remove: `oos_metrics = metrics_data.get("oos_metrics", metrics_data)` — the fallback to `metrics_data` is the flat-format compatibility shim.
2. Replace with: If `"oos_metrics"` key present in parsed dict → return filtered numeric/None values from `metrics_data["oos_metrics"]`.
3. If `"oos_metrics"` key absent → return empty dict + log WARNING.
4. If `metrics_json` is NULL/empty/invalid JSON → return empty dict (no WARNING, consistent with existing "no data" path per Req 5.4).

#### Modified Method: `StressTestRunner._load_strategy_params`

```python
def _load_strategy_params(self, strategy_name: str) -> tuple[dict[str, float], str, str]:
```

**Signature**: Unchanged.

**Internal changes**:

1. `bar_size` extraction already reads from top-level: `metrics_data.get("bar_size", original_bar_size)`. This works with structured format since `"bar_size"` is a top-level key.
2. Add a WARNING log when `"bar_size"` is absent and the default `"5 mins"` is used (per Req 5.6).

### Component 5: Pipeline Reader (`_run_zipline_for_candidate` + `_run_post_sweep` modifications)

**File**: `src/backtest/pipeline.py`

#### Modified Method: `ResearchPipeline._run_zipline_for_candidate`

**Current signature**:
```python
def _run_zipline_for_candidate(self, ...) -> dict[str, float]:
```

**New signature**:
```python
def _run_zipline_for_candidate(self, ...) -> tuple[dict[str, float], PortfolioSimResult, str]:
```

**Change**: Instead of discarding the `PortfolioSimResult`, return it alongside the full-period metrics dict and the `instance_name`. The first tuple element is the existing `result.per_strategy_metrics.get(instance_name, {})` (used for ranking/scoring). The second is the full `PortfolioSimResult` (provides equity curve access for IS/OOS splitting). The third is `instance_name` (the strategy instance's `.name` property), which is required by `_run_post_sweep()` to look up the equity curve from `PortfolioSimResult.per_strategy_equity_curves[instance_name]` — this name may differ from the class-level `strategy_name` parameter.

**Impact on callers**: Only `_run_post_sweep` calls this method. The tuple unpacking change is local — `zipline_metrics, sim_result, instance_name = self._run_zipline_for_candidate(...)`.

#### Modified Section: `_run_post_sweep` evaluation step

**Current code** (lines ~2048–2052):
```python
if zipline_metrics is not None:
    is_metrics = {k: float(v) if v is not None else None for k, v in zipline_metrics.items()}
    oos_metrics = dict(is_metrics)
    eval_result = self._evaluate_candidate(strategy_name, is_metrics, oos_metrics)
```

**New code**:
```python
if zipline_metrics is not None and sim_result is not None:
    equity_curve = sim_result.per_strategy_equity_curves.get(instance_name)
    if equity_curve is not None and len(equity_curve) >= 2:
        is_bar_count = floor(len(equity_curve) * (1.0 - self._config.backtest.oos_split_ratio))
        is_equity = equity_curve[:is_bar_count]
        oos_equity = equity_curve[is_bar_count:]
        
        metrics_calc = MetricsCalculator()
        bar_minutes = ...  # from strategy timeframe
        
        is_metrics = metrics_calc.compute_all(is_equity, None, None, bar_minutes, None) if len(is_equity) >= 2 else {}
        oos_metrics = metrics_calc.compute_all(oos_equity, None, None, bar_minutes, None) if len(oos_equity) >= 2 else {}
    else:
        is_metrics = {}
        oos_metrics = {}
    
    eval_result = self._evaluate_candidate(strategy_name, is_metrics, oos_metrics)
```

**Note**: The pipeline passes `None` for `trade_pnls` and `trade_records` because `PortfolioSimResult` does not propagate trade data (confirmed in code review). Equity-curve-based metrics (Sharpe, Sortino, max drawdown, Calmar) will be correctly split. Trade-dependent metrics (win rate, profit factor) will be NaN. This is documented in Req 7.3 and is the expected behavior.

---

## Data Models

### Structured `metrics_json` Schema

```json
{
    "is_metrics": {
        "sharpe": 1.2,
        "sortino": 1.8,
        "max_drawdown": -0.08,
        "calmar": 2.5,
        "win_rate": null,
        "profit_factor": null,
        "num_trades": 0.0,
        "total_return": 0.15,
        "start_equity": 100000.0,
        "end_equity": 115000.0
    },
    "oos_metrics": {
        "sharpe": 0.8,
        "sortino": 1.1,
        "max_drawdown": -0.12,
        "calmar": 1.3,
        "win_rate": null,
        "profit_factor": null,
        "num_trades": 0.0,
        "total_return": 0.05,
        "start_equity": 115000.0,
        "end_equity": 120750.0
    },
    "data_start_date": "2021-01-04",
    "data_end_date": "2024-12-31",
    "bar_size": "5 mins"
}
```

**After evaluation merge** (via `update_strategy_registry()`):

```json
{
    "is_metrics": { ... },
    "oos_metrics": { ... },
    "data_start_date": "2021-01-04",
    "data_end_date": "2024-12-31",
    "bar_size": "5 mins",
    "evaluation": {
        "decision": "pass",
        "discard_reason": null,
        "nan_reason": null,
        "evaluator_results": { ... }
    }
}
```

### Key Constraints

- At initial persist time: exactly 5 top-level keys (`is_metrics`, `oos_metrics`, `data_start_date`, `data_end_date`, `bar_size`).
- After evaluation merge: those 5 + `evaluation` key.
- Both `is_metrics` and `oos_metrics` are `dict[str, float | None]` (NaN/Inf sanitized to `null`).
- `data_start_date` and `data_end_date` are ISO 8601 strings or `null`.
- `bar_size` is a string matching `VALID_BAR_SIZES` (e.g., `"5 mins"`, `"1 day"`).

### No Schema Changes

No columns are added, removed, or renamed in the `strategies` table. The `metrics_json` TEXT column already exists. Only the JSON content format changes.

---

## Forward-Compatibility Check (§9a)

| Later Feature | Dependency on 3.3b | How This Design Accommodates |
|---|---|---|
| **3.9 — Correlation & Portfolio Fit** | Reads `oos_metrics["sharpe"]` from registry for redundancy/diversification analysis (spec_phase_issues #27) | ✅ Structured format places `sharpe` inside `"oos_metrics"` dict. No fallback needed — `metrics_data["oos_metrics"]["sharpe"]` works directly. |
| **5.3 — Live Drift Monitor** | Reads OOS metrics from registry for baseline comparison (DR-02) | ✅ `metrics_data["oos_metrics"]` provides the complete OOS metrics dict as the drift baseline. |
| **3.4b — Position Sizing Evaluation** | Reads `optimized_parameters` and OOS metrics from registry | ✅ `optimized_parameters` column unchanged. OOS metrics available via `"oos_metrics"` key. |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- No new classes — only method modifications within existing classes
- No new files — all changes in 4 existing production files
- No new dependencies — uses existing `MetricsCalculator`, `numpy`, `json`, `sqlite3`
- Single static helper function added (`_partition_trades`) — not a class or ABC
- No configuration changes — reads existing `oos_split_ratio` from config

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible — no OS-specific code introduced
- [x] All paths use `pathlib.Path` — no change to path handling
- [x] SQLite for all persistence — same `strategy_registry.sqlite`
- [x] No new external dependencies
- [x] Single-process architecture maintained
- [x] Direct Python imports only
- [x] File-based logging via `logging.getLogger(__name__)`
- [x] Headless-capable — no GUI changes

### Complexity Budget
- [x] No abstract factory patterns — direct function calls
- [x] No plugin discovery — hardcoded split logic
- [x] No generic middleware — explicit named methods
- [x] No ORM layers — raw SQLite statements
- [x] No new interfaces — modifies existing methods only
- [x] Single `_partition_trades` helper — justified by readability, not abstraction

---

## Timeline & Data Integrity Verification Checklist

All items are N/A for this feature. This is a **research-path-only** migration affecting JSON serialization format in `strategy_registry.sqlite`. No live execution, no market data, no order submission, no position management.

| Check | Status | Justification |
|---|---|---|
| Closed Bars Only | N/A | No bar delivery. Research-path DB format change. |
| 1-Minute Atomic Baseline | N/A | No bar aggregation. |
| UTC Normalization | N/A | No timestamp processing. `data_start_date`/`data_end_date` are passthrough strings. |
| Contiguous Index | N/A | No DataFrame index manipulation. |
| Parquet Filename Metadata | N/A | No Parquet I/O. |
| Cross-Timeframe Verification | N/A | No multi-timeframe logic. |
| Staleness Guard | N/A | No live feed. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| Janus Inbound / Direct Outbound | N/A | No broker communication. Research path only. |
| 3-Policy Order Lifecycle | N/A | No orders. |
| GTC Bracket Children | N/A | No orders. |
| 10-Gate Risk Matrix | N/A | No orders. |
| Signal Freshness Windows | N/A | No signals. |
| No-Fly Zone (Close) | N/A | No trading. |
| Daily Strategy Wake | N/A | No live strategies. |
| Write-Ahead Order Audit | N/A | No orders. |
| PermId Tracking | N/A | No orders. |
| Decimal Money Path | N/A | Research path uses `numpy.float64` per tech_constraints §1. |


---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Equity curve split arithmetic is exhaustive and correct

*For any* equity curve of length N ≥ 2 and *for any* valid `oos_split_ratio` in (0.0, 1.0), the split into IS slice `[0:is_bar_count]` and OOS slice `[is_bar_count:]` SHALL satisfy:
- `is_bar_count == floor(N * (1.0 - oos_split_ratio))`
- `len(is_slice) + len(oos_slice) == N`
- `is_slice` contains exactly the first `is_bar_count` elements of the original curve
- `oos_slice` contains exactly the remaining `N - is_bar_count` elements

This property applies to both the writer (`_persist_to_registry`) and the pipeline reader (`_run_post_sweep`), since both use the same split formula.

**Validates: Requirements 1.1, 4.2, 7.2**

### Property 2: IS and OOS metrics diverge for non-identical segments

*For any* equity curve where the IS segment has a measurably different return profile than the OOS segment (e.g., ascending IS, flat OOS), the Sharpe ratios computed via `MetricsCalculator.compute_all()` on the IS and OOS slices independently SHALL produce different values.

This confirms that the split is actually happening — metrics are computed from two distinct data windows, not copied.

**Validates: Requirements 1.2, 4.1, NFR-6.2**

### Property 3: Trade record partitioning is exhaustive and boundary-correct

*For any* structured trade records array and *for any* non-negative integer boundary `is_bar_count`:
- Every trade with `exit_bar < is_bar_count` SHALL appear in the IS partition and NOT in the OOS partition
- Every trade with `exit_bar >= is_bar_count` SHALL appear in the OOS partition and NOT in the IS partition
- `len(is_trades) + len(oos_trades) == len(all_trades)` (no trades lost or duplicated)
- `trade_pnls[i]` stays paired with `trade_records[i]` after the split (parallel arrays maintain correspondence)

**Validates: Requirements 1.3**

### Property 4: Structured JSON serialization round-trip preserves format and sanitizes non-finite values

*For any* pair of IS and OOS metric dicts (containing arbitrary mixtures of finite floats, NaN, Inf, -Inf, and None), and *for any* valid date strings and bar size string, `_serialize_structured_metrics()` followed by `json.loads()` SHALL produce a dict where:
- Exactly 5 top-level keys exist: `"is_metrics"`, `"oos_metrics"`, `"data_start_date"`, `"data_end_date"`, `"bar_size"`
- No values within `is_metrics` or `oos_metrics` are NaN or Inf (all converted to `None`/`null`)
- All originally finite float values are preserved
- `bar_size` matches the input string

**Validates: Requirements 1.4, 1.5, 1.8**

### Property 5: Evaluation merger preserves structured keys alongside added evaluation key

*For any* valid structured `metrics_json` blob containing `"is_metrics"`, `"oos_metrics"`, `"data_start_date"`, `"data_end_date"`, and `"bar_size"` at the top level, after `update_strategy_registry()` adds the `"evaluation"` key, the resulting `metrics_json` blob SHALL:
- Contain all original top-level keys with their values unchanged (byte-for-byte after JSON round-trip)
- Contain the `"evaluation"` key as a sibling (not nested inside `is_metrics` or `oos_metrics`)
- Have a top-level key set that is exactly `original_keys ∪ {"evaluation"}`

**Validates: Requirements 3.1, 3.2, 3.3**

### Property 6: Evaluation reader rejects any metrics_json that lacks structured format

*For any* `metrics_json` value that is `None`, empty string, invalid JSON, or a valid JSON dict that does not contain both `"is_metrics"` and `"oos_metrics"` keys, `evaluate_strategy()` SHALL raise an `EvaluationError` with the `strategy_name` field populated, before running the evaluator chain.

Additionally, *for any* structured `metrics_json` where either `is_metrics` or `oos_metrics` is missing the required keys `"sharpe"` or `"max_drawdown"`, the reader SHALL raise an `EvaluationError` with the `missing_metrics` field populated.

**Validates: Requirements 2.3, 2.4, 2.5**

### Property 7: Stress test OOS reader returns only numeric/None values from oos_metrics sub-dict

*For any* structured `metrics_json` blob where the `"oos_metrics"` sub-dict contains a mixture of `int`, `float`, `None`, `str`, `list`, and `dict` values, `_get_original_oos_metrics()` SHALL return a dict containing only entries where `isinstance(v, int | float)` or `v is None`, excluding all other types.

**Validates: Requirements 5.1**

---

## Error Handling

### Error Classification Matrix

| Error Condition | Module | Error Type | Severity | Recovery |
|---|---|---|---|---|
| Equity curve length < 2 bars for a slice | Writer (`_persist_to_registry`) | N/A (no exception) | WARNING log | Persist `{}` for the insufficient slice; compute normally for the other |
| Equity curve length == 0 for a strategy | Writer (`_persist_to_registry`) | N/A (no exception) | WARNING log | Skip DB write entirely (existing guard) |
| `metrics_json` is `None`, empty, or invalid JSON | Eval Reader (`evaluate_strategy`) | `EvaluationError` | ERROR | Raise immediately. Caller decides (log + skip, or propagate) |
| `metrics_json` lacks `"is_metrics"` / `"oos_metrics"` keys | Eval Reader (`evaluate_strategy`) | `EvaluationError` | ERROR | Raise with message indicating re-run needed |
| Required metrics (`sharpe`, `max_drawdown`) missing from sub-dict | Eval Reader (`evaluate_strategy`) | `EvaluationError` | ERROR | Raise with `missing_metrics` and `available_metrics` fields |
| `metrics_json` is `None`/empty/invalid JSON | Stress Reader (`_get_original_oos_metrics`) | N/A (no exception) | Silent | Return empty dict (existing "no data" behavior) |
| `"oos_metrics"` key absent from parsed dict | Stress Reader (`_get_original_oos_metrics`) | N/A (no exception) | WARNING log | Return empty dict |
| `"bar_size"` key absent from parsed dict | Stress Reader (`_load_strategy_params`) | N/A (no exception) | WARNING log | Use `"5 mins"` as default |
| Equity curve < 2 bars in pipeline slice | Pipeline Reader (`_run_post_sweep`) | N/A (no exception) | WARNING log | Pass `{}` for insufficient slice to `_evaluate_candidate()` |
| `PortfolioSimResult` missing equity curve for candidate | Pipeline Reader (`_run_post_sweep`) | N/A (no exception) | WARNING log | Pass `{}` for both IS and OOS to `_evaluate_candidate()` |
| `MetricsCalculator.compute_all()` raises on malformed slice | Writer / Pipeline | Exception propagates | ERROR | Let caller handle. Slice length validated before call (≥ 2 bars). |
| SQLite write failure in `_persist_to_registry` | Writer | `sqlite3.Error` | ERROR | Existing behavior: log ERROR, re-raise. No change. |

### Error Handling Principles

1. **Writer is lenient**: Short slices produce `{}`, not exceptions. Zero-length curves skip the DB write. All callers of `_persist_to_registry` continue to work.
2. **Evaluation reader is strict**: Missing structure = `EvaluationError`. This forces re-processing through the Zipline engine, which will produce the correct format.
3. **Stress reader is tolerant**: Missing data = empty dict. Stress tests can proceed without baseline OOS metrics (they just won't show degradation comparison).
4. **Pipeline reader matches writer behavior**: Short slices produce `{}` passed to the evaluator chain, which treats missing required keys as a discard signal.

---

## Testing Strategy

### Dual Testing Approach

This feature uses both **property-based tests** (via Hypothesis) and **example-based unit tests**:

- **Property tests**: Verify universal correctness properties (split arithmetic, trade partitioning, serialization round-trip, merger preservation) across randomized inputs.
- **Unit tests**: Verify specific integration points, edge cases, error conditions, and code structure requirements.

### Property-Based Testing Configuration

- **Library**: Hypothesis (already installed, `.hypothesis/` directory present)
- **Minimum iterations**: 100 per property test (Hypothesis default settings)
- **Tag format**: `# Feature: structured-metrics-migration, Property {N}: {text}`

### Property Test Plan

| Property | Test Location | Generators |
|---|---|---|
| P1: Split arithmetic | `tests/unit/backtest/test_zipline_portfolio_engine.py` | Random `np.ndarray` (length 2–1000), random `oos_split_ratio` (0.05–0.95) |
| P2: IS ≠ OOS metrics | `tests/unit/backtest/test_zipline_portfolio_engine.py` | Synthetic equity curves with ascending IS + flat OOS segments |
| P3: Trade partitioning | `tests/unit/backtest/test_zipline_portfolio_engine.py` | Random `TRADE_RECORD_DTYPE` arrays (0–50 trades, random exit_bar 0–500), random boundary |
| P4: Serialization round-trip | `tests/unit/backtest/test_zipline_portfolio_engine.py` | Random metric dicts with finite floats, NaN, Inf, None values; random date strings; random bar sizes from `VALID_BAR_SIZES` |
| P5: Merger preservation | `tests/unit/backtest/test_evaluation.py` | Random structured metrics_json blobs with varying is_metrics/oos_metrics content |
| P6: Reader rejects invalid format | `tests/unit/backtest/test_evaluation.py` | Random non-structured JSON values: None, "", flat dicts, dicts missing one or both keys, dicts with missing sharpe/max_drawdown |
| P7: OOS reader filters types | `tests/unit/backtest/test_stress_test.py` | Random oos_metrics sub-dicts with mixed value types (int, float, None, str, list, dict) |

### Unit Test Plan

| Test | Location | Validates |
|---|---|---|
| Writer produces structured JSON with correct keys | `test_zipline_portfolio_engine.py` | Req 1.4 |
| Writer splits equity curve correctly for known input | `test_zipline_portfolio_engine.py` | Req 1.1 |
| Writer handles < 2 bar OOS slice | `test_zipline_portfolio_engine.py` | Req 1.7 (EC-1) |
| Writer handles < 2 bar IS slice | `test_zipline_portfolio_engine.py` | Req 1.7 (EC-2) |
| Writer includes bar_size matching strategy.timeframe | `test_zipline_portfolio_engine.py` | Req 1.8 |
| Evaluation reader extracts IS/OOS from structured JSON | `test_evaluation.py` | Req 2.1 |
| Evaluation reader raises on None/empty/invalid JSON | `test_evaluation.py` | Req 2.3 |
| Evaluation reader raises on missing is_metrics/oos_metrics | `test_evaluation.py` | Req 2.4 |
| Evaluation reader raises on missing required keys in sub-dict | `test_evaluation.py` | Req 2.5 |
| Merger preserves structured keys after evaluation merge | `test_evaluation.py` | Req 3.1, 6.6 |
| Merger handles NULL/empty initial metrics_json | `test_evaluation.py` | Req 3.4 (EC-5) |
| Stress reader returns OOS metrics from structured format | `test_stress_test.py` | Req 5.1 |
| Stress reader returns empty dict when oos_metrics absent | `test_stress_test.py` | Req 5.3 |
| Stress reader returns empty dict for NULL/invalid JSON | `test_stress_test.py` | Req 5.4 |
| Stress reader extracts bar_size from top level | `test_stress_test.py` | Req 5.5 |
| Stress reader logs WARNING on missing bar_size | `test_stress_test.py` | Req 5.6 |
| Pipeline returns tuple from _run_zipline_for_candidate | `test_pipeline.py` | Req 7.1 |
| Pipeline computes separate IS/OOS from equity curve | `test_pipeline.py` | Req 4.1, 7.2 |
| Pipeline handles < 2 bar slices | `test_pipeline.py` | Req 4.4, 7.4 |
| Pipeline passes None for trade data | `test_pipeline.py` | Req 7.3 |
| All 9 test files pass after fixture migration | Full test suite | Req 6.5 |

### Test Fixture Migration (Req 6)

All flat-format `metrics_json` fixtures in the 9 target test files are converted to structured format. The default value in helper functions (`_init_pipeline_registry`, `_init_evaluate_registry`, `_create_registry_db`) changes from:

```python
# Before (flat)
s.get("metrics_json", json.dumps({"sharpe": 1.5, "max_drawdown": -0.05}))
```

to:

```python
# After (structured)
s.get("metrics_json", json.dumps({
    "is_metrics": {"sharpe": 1.8, "max_drawdown": -0.03},
    "oos_metrics": {"sharpe": 1.5, "max_drawdown": -0.05},
    "data_start_date": "2021-01-04",
    "data_end_date": "2024-12-31",
    "bar_size": "5 mins",
}))
```

Note: IS and OOS values are intentionally different in the default fixture to ensure tests catch any code path that conflates the two.

**Exceptions** (per Req 6.4, 6.7):
- Error-path test fixtures (None, empty string, `{}`, missing keys) remain unconverted.
- Schema-only fixtures in `test_zipline_portfolio_engine.py` that test column constraints remain as-is.

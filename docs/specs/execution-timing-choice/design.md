# Design Document — Feature 9.9: Execution Timing Choice (Research Only)

## Overview

This feature adds per-strategy backtest execution timing configuration, letting researchers choose between filling orders at the signal bar's close price (`SAME_CLOSE`) or the next bar's open price (`NEXT_OPEN`). It is entirely research-scoped: the setting is stored in `strategy_registry.sqlite` alongside each strategy, it governs engine routing in the research pipeline, and it has zero effect on live execution semantics.

The implementation touches five modules:

1. **`src/strategy/models.py`** — new `BacktestAssumptions` Pydantic model (frozen, strict, forward-compatible).
2. **`src/backtest/zipline_portfolio_engine.py`** — schema migration adding `backtest_assumptions` TEXT column; `_persist_to_registry()` writes the column; `run()` logs a warning for SAME_CLOSE strategies.
3. **`src/backtest/pipeline.py`** — execution-timing resolution, engine routing (SAME_CLOSE → close-fill helper, NEXT_OPEN → Zipline), read/write helpers for the registry.
4. **`src/execution/dispatcher.py`** — informational WARNING on activation of SAME_CLOSE-backtested strategies.
5. **`src/cli/research/commands.py`** — `--execution-timing` flag on `pipeline` subcommand; new `set-timing` subcommand.

No new files are created. No live execution behavior changes.

---

## Architecture

### Engine Routing Decision Flow

```
┌─────────────────────────────────┐
│   ResearchPipeline._run_post_sweep()  │
│                                       │
│  resolve execution_timing:            │
│  1. CLI --execution-timing override?  │
│     → use it                          │
│  2. Registry backtest_assumptions?    │
│     → use execution_timing field      │
│  3. Neither?                          │
│     → default "NEXT_OPEN"             │
│                                       │
│  Log resolved timing + source at INFO │
└────────────┬──────────────────────────┘
             │
     ┌───────┴───────┐
     │               │
     ▼               ▼
  NEXT_OPEN       SAME_CLOSE
     │               │
     ▼               ▼
 _run_zipline_   _run_close_fill_
 for_candidate()  for_candidate()
     │               │
     │               │ Instantiate strategy
     │               │ Load OHLCV from ParquetStore
     │               │ Call generate_signals()
     │               │ Build vbt.Portfolio.from_signals()
     │               │   with close prices as fill prices
     │               │ Extract equity curve
     │               │
     ▼               ▼
  IS/OOS split + MetricsCalculator
  (same code path for both engines)
     │
     ▼
  EvaluationPipeline
  (reads metrics_json — no engine branching)
```

### Module Modification Map

| Module | Change Type | Scope |
|--------|-------------|-------|
| `src/strategy/models.py` | ADD model | `BacktestAssumptions` Pydantic model; update `__all__` |
| `src/backtest/zipline_portfolio_engine.py` | MODIFY | `_ensure_backtest_assumptions_column()`, `_init_registry_db()` calls it, `_persist_to_registry()` writes column, `run()` logs SAME_CLOSE warning |
| `src/backtest/pipeline.py` | MODIFY | `_ensure_schema()` calls migration, `_read_backtest_assumptions()` helper, `_run_close_fill_for_candidate()` method, `_run_post_sweep()` routing logic, `run_full()` new `execution_timing` param |
| `src/execution/dispatcher.py` | MODIFY | `_check_backtest_timing_warning()` method, called from `_activate_single_strategy()` |
| `src/cli/research/commands.py` | MODIFY | `--execution-timing` on pipeline subparser, new `set-timing` subparser, `_cmd_set_timing()` handler |

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/backtest/vectorbt_screener.py` | Sweep candidates with optimized parameters | `SweepOutput.results` list of `PerformanceProfile` | `PerformanceProfile.parameters: dict[str, float]`, `PerformanceProfile.rank: int` | ✅ `SweepOutput` model in vectorbt_screener.py — `results: list[PerformanceProfile]`, `metadata: SweepMetadata` |
| `src/backtest/pipeline.py` | Pipeline orchestration invokes engine routing | Direct method call: `_run_post_sweep()` → routing → `_run_zipline_for_candidate()` or new `_run_close_fill_for_candidate()` | Returns `tuple[dict[str, float], PortfolioSimResult, str]` for Zipline; new close-fill returns `tuple[dict[str, float], NDArray[np.float64]]` | ✅ `_run_zipline_for_candidate()` at line 995 returns `(per_strategy_metrics, PortfolioSimResult, instance_name)` |
| `src/data/historical/parquet_store.py` | OHLCV bar data | `ParquetStore.read(symbol, sec_type, bar_size) -> pd.DataFrame \| None` | UTC DatetimeIndex, columns: open, high, low, close, volume (float64) | ✅ Canonical schema per `data_pipeline.md` §5 |
| `src/backtest/metrics.py` | Metric computation | `MetricsCalculator.compute_all(equity_curve, trade_pnls, trade_records, bar_duration_minutes, close) -> dict[str, float]` | Dict keys from `METRIC_REGISTRY` (sharpe, sortino, max_drawdown, calmar, win_rate, profit_factor, num_trades, etc.) | ✅ Signature at line 515 — `bar_duration_minutes` default 5.0 |
| `src/core/config.py` | System configuration | `SystemConfig.storage.strategy_registry_db` → str path to `strategy_registry.sqlite` | String path | ✅ Used by `drift.py`, `pipeline.py`, etc. |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/backtest/evaluation.py` | IS/OOS metrics from `strategies.metrics_json` | `EvaluationPipeline.evaluate_strategy()` reads `metrics_json` via SQL | 5-key JSON: `{"is_metrics": {...}, "oos_metrics": {...}, "bar_size": ..., "data_start_date": ..., "data_end_date": ...}` | ✅ `evaluate_strategy()` at line ~700 — parses `is_metrics`/`oos_metrics` from JSON. No engine-conditional branching. |
| `src/execution/dispatcher.py` | Informational advisory read | `_check_backtest_timing_warning()` reads `backtest_assumptions` column from `strategy_registry.sqlite` | Raw TEXT column → `BacktestAssumptions.model_validate_json()` | NEW — imports `BacktestAssumptions` from `src.strategy.models` (permitted by `architecture.md` §4 DAG) |
| `src/execution/drift.py` | Existing registry read | `_query_registry_metrics_json()` reads `metrics_json` only | `str \| None` | ✅ No change needed — reads `metrics_json`, not `backtest_assumptions` |
| `src/cli/research/commands.py` | CLI dispatching | `_cmd_pipeline()` passes `execution_timing` to `pipeline.run_full()` | `str \| None` (`"NEXT_OPEN"`, `"SAME_CLOSE"`, or `None`) | NEW — extends existing `_cmd_pipeline()` call at line 2322 |
| `src/backtest/stress_test.py` | Existing stress test flow | No change — stress tests run before engine routing | N/A | ✅ Stress tests operate on vectorbt metrics, pre-engine-routing |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `strategies.backtest_assumptions` | UPDATE (via `INSERT OR REPLACE`) | `_persist_to_registry()` in Zipline engine |
| `strategy_registry.sqlite` | `strategies.backtest_assumptions` | UPDATE | `set-timing` CLI command |
| `strategy_registry.sqlite` | `strategies.backtest_assumptions` | ADD COLUMN (migration) | `_init_registry_db()` or `ResearchPipeline._ensure_schema()` at startup |
| `strategy_registry.sqlite` | `strategies.metrics_json` | UPDATE (via `INSERT OR REPLACE`) | Both Zipline and close-fill paths write same format |
| `strategy_registry.sqlite` | `pipeline_runs` | INSERT | `_persist_run()` — no schema change, `source` field unaffected by engine type |

### Integration Notes

- **Object type consistency**: The close-fill path produces the same `dict[str, float]` metric dicts as the Zipline path. Both use `MetricsCalculator.compute_all()` with the same parameters. The `metrics_json` format is identical (5-key structured JSON). Evaluation, reporting, and drift monitoring consume `metrics_json` identically regardless of which engine produced it.
- **Function signature consistency**: `_run_zipline_for_candidate()` returns `tuple[dict[str, float], PortfolioSimResult, str]`. The new `_run_close_fill_for_candidate()` returns `tuple[dict[str, float], NDArray[np.float64]]` — a different shape because there is no `PortfolioSimResult` (no Zipline involved). The `_run_post_sweep()` caller handles both return types with engine-specific local variables.
- **Units and nullability**: `bar_duration_minutes` is a `float` (minutes per bar); computed from `bar_size` string via `_bar_size_to_minutes()`. The `backtest_assumptions` column is `TEXT DEFAULT NULL` — `None` for all existing strategies.
- **PLANNED dependency**: Feature 6.2b will read `BacktestAssumptions` from the registry to populate a dashboard configuration page. The model's forward-compatible JSON schema (additive fields with defaults, `extra="ignore"`) ensures 6.2b can add fields without breaking existing serialized blobs.

---

## Components and Interfaces

### 1. BacktestAssumptions Model (`src/strategy/models.py`)

```python
class BacktestAssumptions(BaseModel):
    """Per-strategy research configuration stored in strategy_registry.sqlite.

    Strict mode: no type coercion. Frozen: immutable after construction.
    ``extra="ignore"`` for forward-compatibility: future fields in stored
    JSON blobs are silently dropped during deserialization (AC-1.5).

    Attributes
    ----------
    execution_timing:
        Fill timing for backtest simulation. ``"NEXT_OPEN"`` fills at the
        next bar's open (default, Zipline-compatible). ``"SAME_CLOSE"``
        fills at the signal bar's close (requires close-fill simulation path).
    """

    model_config = {"strict": True, "frozen": True, "extra": "ignore"}

    execution_timing: Literal["NEXT_OPEN", "SAME_CLOSE"] = "NEXT_OPEN"
```

- Added to `__all__` in `src/strategy/models.py`.
- `strict=True`: rejects type coercion (AC-1.3).
- `frozen=True`: assignment after construction raises `ValidationError` (AC-1.6).
- `extra="ignore"`: unrecognized fields silently dropped during `model_validate_json()` (AC-1.5 forward-compatibility).
- Default `"NEXT_OPEN"`: no-argument construction valid (AC-1.2).

### 2. Schema Migration (`src/backtest/zipline_portfolio_engine.py`)

```python
def _ensure_backtest_assumptions_column(conn: sqlite3.Connection) -> None:
    """Add ``backtest_assumptions`` TEXT column if absent (AC-2.2, AC-2.6).

    Follows the established ``_ensure_strategy_type_column()`` pattern.
    Idempotent — safe to call repeatedly. Uses ``PRAGMA table_info``
    (source literal table name, no injection surface).

    Parameters
    ----------
    conn:
        Open SQLite connection with an active transaction.

    Raises
    ------
    sqlite3.Error
        Propagated to caller on database failure (AC-2.7).
    """
```

Called from:
- `_init_registry_db()` — after `_ensure_strategy_type_column(conn)`.
- `ResearchPipeline._ensure_schema()` — after existing DDL scripts.

### 3. Registry Write Extension (`src/backtest/zipline_portfolio_engine.py`)

`_persist_to_registry()` gains a new optional parameter:

```python
def _persist_to_registry(
    self,
    db_path: Path,
    strategies: list[BaseStrategy],
    per_strategy_metrics: dict[str, dict[str, float]],
    sim_output: ZiplineSimOutput,
    data_start_date: str | None = None,
    data_end_date: str | None = None,
    backtest_assumptions: BacktestAssumptions | None = None,  # NEW
) -> None:
```

The INSERT OR REPLACE statement is extended to include the `backtest_assumptions` column:

```sql
INSERT OR REPLACE INTO strategies (
    strategy_name, source_hash, optimized_parameters,
    oos_split_ratio, oos_bar_count, is_bar_count,
    timestamp, status, metrics_json, backtest_assumptions
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
```

The 10th parameter is `backtest_assumptions.model_dump_json()` if not None, else `None` (AC-3.1, AC-3.3).

### 4. Zipline Engine SAME_CLOSE Warning (`src/backtest/zipline_portfolio_engine.py`)

In `ZiplinePortfolioEngine.run()`, after strategy instantiation and before simulation:

```python
def _warn_same_close_strategies(
    self,
    strategies: list[BaseStrategy],
    db_path: Path,
) -> None:
    """Log WARNING for each strategy with SAME_CLOSE execution_timing (AC-5.1).

    Reads ``backtest_assumptions`` from the registry for each strategy.
    Silent on any DB error (registry is optional for Zipline operation).
    """
```

Warning message format (AC-5.3):
```
"Strategy '%s' has execution_timing='SAME_CLOSE' but Zipline always fills at next-open. "
"Use 'research.py simulate' with fill_model=SAME_CLOSE for close-price fills, "
"or pass --execution-timing NEXT_OPEN to the pipeline."
```

### 5. Pipeline Engine Routing (`src/backtest/pipeline.py`)

#### Execution Timing Resolution

```python
def _resolve_execution_timing(
    self,
    strategy_name: str,
    cli_override: str | None,
) -> str:
    """Resolve effective execution timing for a pipeline run (AC-6.2–6.4, AC-6.7).

    Priority:
    1. CLI override (if not None) → use directly.
    2. Registry ``backtest_assumptions.execution_timing`` → read and validate.
    3. Default → ``"NEXT_OPEN"``.

    Logs resolved value and source at INFO with ``[SYSTEM.DATA]`` domain.
    Returns ``"NEXT_OPEN"`` or ``"SAME_CLOSE"``.
    On any registry read failure, falls back to ``"NEXT_OPEN"`` with WARNING (EC-3).
    """
```

#### Registry Read Helper

```python
def _read_backtest_assumptions(self, strategy_name: str) -> BacktestAssumptions:
    """Read backtest_assumptions from registry (AC-3.2, AC-3.4, AC-3.5).

    Returns ``BacktestAssumptions()`` (defaults) when:
    - Strategy not found → raise PipelineValidationError (AC-3.6)
    - Column is NULL → return defaults (AC-3.4)
    - JSON blob malformed or fails validation → log WARNING, return defaults (AC-3.5)
    """
```

#### Close-Fill Simulation Method

```python
def _run_close_fill_for_candidate(
    self,
    strategy_class: type,
    params: dict[str, float],
    strategy_name: str,
    symbol: str,
    sec_type: str,
    initial_capital: float,
    bar_size: str,
    start_date: datetime | None,
    end_date: datetime | None,
) -> tuple[dict[str, float], NDArray[np.float64]]:
    """Run a close-price-fill simulation for a SAME_CLOSE candidate (AC-4.1, AC-4.4).

    Steps:
    1. Instantiate strategy with ``params``.
    2. Load OHLCV from ``ParquetStore.read(symbol, sec_type, bar_size)``.
    3. Apply optional date filtering.
    4. Call ``strategy.generate_signals(df)`` for each bar window
       to build entry/exit signal arrays.
    5. Build ``vbt.Portfolio.from_signals()`` with close prices as fill prices
       (setting ``open=close`` forces close-price fills).
    6. Apply friction: slippage via ``slippage`` param, commission via ``fixed_fees``.
    7. Extract equity curve as 1-D ``NDArray[np.float64]``.
    8. Compute full-period metrics via ``MetricsCalculator.compute_all()``.

    Returns
    -------
    tuple[dict[str, float], NDArray[np.float64]]
        (full_period_metrics, equity_curve)

    Raises
    ------
    Any exception propagated to caller for error handling in ``_run_post_sweep()``.
    """
```

**Close-price fill mechanics**: `vbt.Portfolio.from_signals()` uses the `close` parameter as the price series for computing portfolio value. By passing the close array as both `close` and `open` (or using `open=close_array`), fills occur at the bar's close price. This mirrors how the existing `_run_vectorbt_simulation()` in `vectorbt_screener.py` constructs its portfolio — same `vbt.Portfolio.from_signals()` call with different price inputs.

**Signal generation**: The strategy's `generate_signals(df)` is called once on the full DataFrame (as in the existing sweep path). The returned signal dict is converted to entry/exit boolean arrays: `signal == 1` → long entry, `signal == -1` → short entry (if strategy supports it), `signal == 0` → exit.

#### Extended `run_full()` Signature

```python
def run_full(
    self,
    strategy_class: type,
    symbols: list[str],
    bar_size: str,
    sec_type: str = "STK",
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    initial_capital: float = 100_000.0,
    top_n: int | None = None,
    skip_zipline: bool = False,
    dry_run: bool = False,
    with_sensitivity: bool = False,
    source: str = "manual",
    execution_timing: str | None = None,  # NEW (AC-6.1)
) -> PipelineResult:
```

#### Modified `_run_post_sweep()` Flow

Inside the per-candidate loop, after stress gate:

```python
# ── Resolve engine ───────────────────────────────────────
timing = self._resolve_execution_timing(strategy_name, execution_timing)

if timing == "SAME_CLOSE":
    # AC-4.1: Route to close-fill simulation
    try:
        zipline_metrics, equity_curve = self._run_close_fill_for_candidate(...)
        # IS/OOS split + MetricsCalculator (AC-4.5, AC-9.1, AC-9.2)
    except Exception:
        # AC-4.7: Set status error, log, continue
        ...
elif timing == "NEXT_OPEN":
    # AC-4.2: Existing Zipline path
    zipline_metrics, sim_result, instance_name = self._run_zipline_for_candidate(...)
else:
    # AC-4.6: Unrecognized timing value → error
    ...
```

### 6. Dispatcher Warning (`src/execution/dispatcher.py`)

```python
def _check_backtest_timing_warning(self, strategy_name: str) -> None:
    """Log WARNING if strategy was backtested with SAME_CLOSE timing (AC-8.1–8.5).

    Imports ``BacktestAssumptions`` from ``src.strategy.models`` and uses
    ``model_validate_json()`` for validated deserialization of the registry
    column. Import direction ``src.strategy.models`` → ``src.execution.dispatcher``
    is PERMITTED by ``architecture.md`` §4 DAG.

    Uses read-only connection with 1-second ``busy_timeout``.

    Silent on ALL failure modes (AC-8.4):
    - Registry DB file missing (FileNotFoundError, sqlite3.OperationalError)
    - Connection timeout (busy_timeout exceeded)
    - Strategy not in registry (no row returned)
    - NULL backtest_assumptions
    - Malformed JSON / ValidationError

    Does NOT block activation (AC-8.3).
    """
```

Inserted in `_activate_single_strategy()` between Step 7 (DB state check) and Step 8 (register + transition):

```python
# ── Step 7b: Backtest assumptions advisory ────────────────
self._check_backtest_timing_warning(strat_name)
```

Warning message format (AC-8.2):
```
"Strategy '%s' was backtested with execution_timing='SAME_CLOSE' — live execution "
"uses next-open fills regardless. Backtest metrics may not reflect live fill behavior."
```

### 7. CLI Extensions (`src/cli/research/commands.py`)

#### `--execution-timing` on `pipeline` subparser

```python
pl.add_argument(
    "--execution-timing",
    default=None,
    type=str.upper,
    choices=["NEXT_OPEN", "SAME_CLOSE"],
    help="Override execution timing for all strategies in this run",
)
```

`type=str.upper` handles case-insensitive matching (AC-6.1). `argparse` will reject invalid values with a standard error message listing valid choices (AC-6.6).

#### New `set-timing` subparser

```python
st = subparsers.add_parser("set-timing", help="Set execution timing for a strategy")
st.add_argument("--strategy", required=True, type=str, help="Strategy name in registry")
st.add_argument(
    "--timing",
    required=True,
    type=str.upper,
    choices=["NEXT_OPEN", "SAME_CLOSE"],
    help="Execution timing (NEXT_OPEN or SAME_CLOSE)",
)
```

#### `_cmd_set_timing()` handler

```python
def _cmd_set_timing(args: argparse.Namespace, config: SystemConfig) -> int:
    """Handle the ``set-timing`` subcommand (AC-7.1–7.7).

    1. Connect to registry DB.
    2. Verify strategy exists (AC-7.3 → exit 1).
    3. Read existing ``backtest_assumptions`` JSON (treat NULL as ``{}``).
    4. Merge ``execution_timing`` value.
    5. Validate via ``BacktestAssumptions.model_validate()`` (AC-7.5).
    6. Write ``model_dump_json()`` back (AC-7.2 — drops unrecognized keys).
    7. Print confirmation and exit 0 (AC-7.4).

    Errors: DB unreachable → print error, exit 1 (AC-7.7).
    """
```

---

## Data Models

### BacktestAssumptions (Pydantic)

```python
class BacktestAssumptions(BaseModel):
    model_config = {"strict": True, "frozen": True, "extra": "ignore"}

    execution_timing: Literal["NEXT_OPEN", "SAME_CLOSE"] = "NEXT_OPEN"
```

**Serialized form** (stored in `strategies.backtest_assumptions`):
```json
{"execution_timing": "SAME_CLOSE"}
```

**Forward-compatibility**: Missing fields default. Unrecognized fields ignored. Feature 6.2b can add `transaction_cost_model`, `slippage_bps`, `fill_model` as new fields with defaults — existing blobs remain valid (NFR-4).

### Registry Schema Extension

```sql
-- Migration (idempotent, O(1) in SQLite):
ALTER TABLE strategies ADD COLUMN backtest_assumptions TEXT DEFAULT NULL;
```

Column behavior:
- `NULL`: treated as `BacktestAssumptions()` (defaults) everywhere (AC-2.3, AC-2.4).
- Valid JSON: deserialized via `BacktestAssumptions.model_validate_json()`.
- Invalid JSON: log WARNING, return defaults (AC-2.5).

### `_persist_to_registry()` Extended SQL

```sql
INSERT OR REPLACE INTO strategies (
    strategy_name, source_hash, optimized_parameters,
    oos_split_ratio, oos_bar_count, is_bar_count,
    timestamp, status, metrics_json, backtest_assumptions
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
```

The 10th parameter: `backtest_assumptions.model_dump_json()` or `None`.

---

## §5 Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|-------|--------|---------------|
| ☐ Closed Bars Only | N/A | This feature does not modify bar delivery. Both engines (Zipline and close-fill) receive the same closed-bar DataFrames from ParquetStore. No partial bar access introduced. |
| ☐ 1-Minute Atomic Baseline | N/A | This feature does not modify bar aggregation or timeframe fold logic. The close-fill path reads pre-existing Parquet data. |
| ☐ UTC Normalization | PASS | OHLCV data read from ParquetStore is already UTC-normalized. The close-fill path does not introduce any timestamp manipulation. |
| ☐ Contiguous Index | N/A | This feature does not modify DataFrame index construction. Both paths consume data from ParquetStore which maintains contiguity. |
| ☐ Parquet Filename Metadata | N/A | No Parquet files created or renamed. |
| ☐ Cross-Timeframe Verification | N/A | No aggregation performed. Close-fill path reads base-interval bars directly. |
| ☐ Staleness Guard | N/A | Research-only feature. No live feed interaction. |

## §5 Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|-------|--------|---------------|
| ☐ Janus Inbound / Direct Outbound | N/A | No TWS communication. Research-only feature. |
| ☐ 3-Policy Order Lifecycle | N/A | No order submission. |
| ☐ GTC Bracket Children | N/A | No order submission. |
| ☐ 10-Gate Risk Matrix | N/A | No order submission. |
| ☐ Signal Freshness Windows | N/A | Research-only. |
| ☐ No-Fly Zone (Close) | N/A | Research-only. |
| ☐ Daily Strategy Wake | N/A | Research-only. |
| ☐ Write-Ahead Order Audit | N/A | No order submission. |
| ☐ PermId Tracking | N/A | No order submission. |
| ☐ Decimal Money Path | N/A | Research path uses float64 throughout (`tech_constraints.md` §1 — signal/indicator layer). |

**§12 Friction note**: `data_pipeline.md` §12 states "Backtest fills at NEXT bar's open (not same bar's close)." Feature 9.7 introduced `SAME_CLOSE` as a valid research fill model (built, approved). Feature 9.9 makes this configurable per-strategy in the pipeline. `NEXT_OPEN` remains the default; `SAME_CLOSE` is explicit opt-in. This is a documented, accepted deviation for research flexibility. Friction entry logged 2026-11-06.

---

## §9a Forward-Compatibility Check

| Later Feature | Dependency on 9.9 | How This Design Accommodates |
|---|---|---|
| **6.2b — Backtest Assumptions Configuration Page** | Depends on 9.9's `BacktestAssumptions` model and `backtest_assumptions` registry column. | The `BacktestAssumptions` model uses `extra="ignore"` and defaults on all fields. 6.2b can add `transaction_cost_model`, `slippage_bps`, `fill_model` fields with defaults — existing blobs deserialize without error. The `_read_backtest_assumptions()` helper in pipeline.py and the registry column are reusable by 6.2b's UI without modification. |

No other Build Order entries list 9.9 as a dependency.

---

## Error Handling

| Error Condition | Classification | Recovery Action | Log Level |
|---|---|---|---|
| Invalid `execution_timing` literal on `BacktestAssumptions` construction | Validation | Pydantic `ValidationError` propagated to caller | N/A (caller handles) |
| Attribute assignment on frozen `BacktestAssumptions` | Validation | Pydantic error raised | N/A |
| `backtest_assumptions` column already exists during migration | Informational | Skip silently (idempotent) | None |
| Migration `ALTER TABLE` fails (DB error) | Fatal (per-DB) | `sqlite3.Error` propagated to caller (AC-2.7) | ERROR (by caller) |
| NULL `backtest_assumptions` in registry read | Expected | Return `BacktestAssumptions()` defaults (AC-2.4, AC-3.4) | None |
| Malformed JSON in `backtest_assumptions` column | Recoverable | Return defaults + log WARNING (AC-2.5, AC-3.5) | WARNING `[SYSTEM.DATA]` |
| Strategy not found in registry (pipeline read) | Validation | Raise `PipelineValidationError` (AC-3.6) | ERROR (by caller) |
| Strategy not found in registry (dispatcher read) | Informational | Skip check silently (AC-8.4) | None |
| Registry DB missing/unreachable (dispatcher read) | Informational | Skip check silently (AC-8.4) | None |
| Registry DB timeout (dispatcher, 1s busy_timeout) | Informational | Skip check silently (AC-8.4) | None |
| Unrecognized `execution_timing` value in routing | Error | Candidate status set to "error", logged, pipeline continues (AC-4.6) | ERROR `[SYSTEM.DATA]` |
| Portfolio Simulator error during SAME_CLOSE simulation | Error | Candidate status set to "error", logged, pipeline continues (AC-4.7) | ERROR `[SYSTEM.DATA]` |
| Close-fill equity curve < 2 bars for IS or OOS slice | Error | Candidate status set to "error", logged, pipeline continues (AC-9.5) | WARNING `[SYSTEM.DATA]` |
| CLI `--execution-timing` invalid value | Validation | argparse prints error with valid choices, exits code 1 (AC-6.6) | N/A |
| CLI `set-timing --timing` invalid value | Validation | argparse prints error with valid choices, exits code 1 (AC-7.6) | N/A |
| CLI `set-timing` strategy not found | Validation | Print error, exit code 1 (AC-7.3) | None |
| CLI `set-timing` DB unreachable | Fatal (CLI) | Print error, exit code 1 (AC-7.7) | None |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture MUST NOT preclude scaling to 100+ without structural refactoring)
- Maximum concurrent strategies: 10 (same scalability principle applies)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS (Ubuntu/Debian)

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code without `sys.platform` guards.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency (no Celery, no RabbitMQ, no distributed queues) — N/A for this research-only feature
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications (no PagerDuty, no Opsgenie, no multi-channel orchestration) — N/A for this feature
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY — `BacktestAssumptions` is a plain model, not a factory
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY — engine routing is a two-branch `if/elif`, not a registry
- [x] No generic middleware chains — explicit routing in `_run_post_sweep()`
- [x] No event bus abstractions — direct method calls
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — ibapi is the sole broker interface

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: BacktestAssumptions serialization round-trip

*For any* valid `BacktestAssumptions` instance, serializing via `model_dump_json()` and deserializing via `model_validate_json()` SHALL produce an object equal to the original.

**Validates: Requirements 1.4**

### Property 2: BacktestAssumptions rejects invalid execution_timing values

*For any* string value that is not `"NEXT_OPEN"` or `"SAME_CLOSE"`, and for any non-string value (integer, None, boolean, float), constructing `BacktestAssumptions(execution_timing=value)` SHALL raise `ValidationError`.

**Validates: Requirements 1.3**

### Property 3: BacktestAssumptions forward-compatible deserialization

*For any* valid JSON object containing `execution_timing` with a valid value plus zero or more additional keys with arbitrary JSON values, `BacktestAssumptions.model_validate_json()` SHALL succeed, returning an instance with the correct `execution_timing` and ignoring unrecognized keys.

**Validates: Requirements 1.5**

### Property 4: BacktestAssumptions backward-compatible deserialization

*For any* valid JSON object that is missing the `execution_timing` key (including the empty object `{}`), `BacktestAssumptions.model_validate_json()` SHALL succeed, returning an instance with `execution_timing == "NEXT_OPEN"`.

**Validates: Requirements 1.5**

### Property 5: NULL backtest_assumptions always resolves to NEXT_OPEN default

*For any* registry read where the `backtest_assumptions` column is NULL, the system SHALL return a `BacktestAssumptions` instance with `execution_timing == "NEXT_OPEN"`.

**Validates: Requirements 2.4, 3.4**

### Property 6: Malformed JSON falls back to defaults

*For any* non-empty string stored in `backtest_assumptions` that is not valid JSON or that fails `BacktestAssumptions` validation, the system SHALL log a WARNING and return `BacktestAssumptions()` (defaults).

**Validates: Requirements 2.5, 3.5**

### Property 7: Engine routing determinism

*For any* candidate with a resolved `execution_timing` of `"SAME_CLOSE"`, the pipeline SHALL route to the close-fill simulation path. *For any* candidate with `execution_timing` of `"NEXT_OPEN"`, absent, or None, the pipeline SHALL route to the Zipline path.

**Validates: Requirements 4.1, 4.2**

### Property 8: CLI override does not mutate registry

*For any* pipeline invocation with `--execution-timing` provided, the effective timing used for engine routing SHALL match the CLI value, AND the strategy's `backtest_assumptions` in the registry SHALL remain unchanged after the run completes.

**Validates: Requirements 6.2, 6.5**

### Property 9: set-timing merge preserves only model-recognized fields

*For any* existing `backtest_assumptions` JSON blob (including ones with unrecognized keys from future features or manual edits), the `set-timing` command SHALL round-trip through `BacktestAssumptions.model_validate()` → `model_dump_json()`, producing a blob containing only model-defined fields.

**Validates: Requirements 7.2**

### Property 10: Metrics format parity across engines

*For any* strategy routed through the close-fill path, the `metrics_json` written to the registry SHALL have the same 5-key structure (`is_metrics`, `oos_metrics`, `bar_size`, `data_start_date`, `data_end_date`) and the same metric key set within `is_metrics` and `oos_metrics` as a strategy routed through the Zipline path.

**Validates: Requirements 9.2**

### Property 11: Dispatcher warning is non-blocking

*For any* strategy activation in the dispatcher, regardless of the `backtest_assumptions` value, the registry lookup outcome, or the DB connectivity status, the activation flow SHALL complete without being blocked or aborted by the timing check.

**Validates: Requirements 8.3, 8.4**

---

## Testing Strategy

### Property-Based Testing (PBT)

This feature is well-suited for property-based testing. The `BacktestAssumptions` model has clear input/output behavior, and several properties are universally quantified across input spaces.

**Library**: [Hypothesis](https://hypothesis.readthedocs.io/) (already a project dependency in `.hypothesis/` directory).

**Minimum 100 iterations per property test.**

Each property test references its design document property via comment tag:
```python
# Feature: execution-timing-choice, Property N: <property text>
```

#### PBT Tests

| Property | Test Strategy | Generator |
|---|---|---|
| Property 1 (round-trip) | Generate valid `BacktestAssumptions` instances, verify `model_validate_json(model_dump_json(x)) == x` | `st.sampled_from(["NEXT_OPEN", "SAME_CLOSE"])` for `execution_timing` |
| Property 2 (invalid values) | Generate arbitrary values NOT in the valid set, verify `ValidationError` | `st.one_of(st.integers(), st.none(), st.booleans(), st.text().filter(lambda s: s.upper() not in {"NEXT_OPEN", "SAME_CLOSE"}))` |
| Property 3 (forward-compat) | Generate valid JSON with correct `execution_timing` plus random extra keys, verify deserialization ignores extras | `st.dictionaries(st.text(min_size=1), st.one_of(st.integers(), st.text(), st.booleans()))` merged with valid `execution_timing` |
| Property 4 (backward-compat) | Generate JSON objects missing `execution_timing`, verify default | `st.dictionaries(st.text(min_size=1).filter(lambda k: k != "execution_timing"), st.one_of(st.integers(), st.text()))` |
| Property 9 (merge drops unrecognized) | Generate blobs with extra keys, run merge logic, verify only model fields survive | Same as Property 3 generator, applied to merge round-trip |
| Property 10 (metrics parity) | Generate mock equity curves, run MetricsCalculator on both paths, verify key sets match | `st.integers(min_value=10, max_value=500)` for curve length, random walk equity curves |

#### Unit Tests (example-based)

| Test | What It Verifies |
|---|---|
| `test_backtest_assumptions_default_construction` | `BacktestAssumptions()` produces `execution_timing == "NEXT_OPEN"` (AC-1.2) |
| `test_backtest_assumptions_frozen` | Attribute assignment raises error (AC-1.6) |
| `test_ensure_column_idempotent` | Migration runs twice without error (AC-2.6) |
| `test_ensure_column_db_error_propagates` | Read-only DB raises `sqlite3.Error` (AC-2.7) |
| `test_persist_writes_backtest_assumptions` | `_persist_to_registry()` stores valid JSON in column (AC-3.1) |
| `test_persist_null_when_no_assumptions` | `_persist_to_registry()` stores NULL when param is None |
| `test_read_null_returns_default` | `_read_backtest_assumptions()` returns defaults for NULL (AC-3.4) |
| `test_read_nonexistent_strategy_raises` | Raises error for unknown strategy (AC-3.6) |
| `test_routing_same_close` | SAME_CLOSE candidate → close-fill path (AC-4.1) |
| `test_routing_next_open` | NEXT_OPEN candidate → Zipline path (AC-4.2) |
| `test_routing_none_defaults_to_next_open` | None timing → Zipline (AC-4.2) |
| `test_routing_unrecognized_sets_error` | Unknown value → candidate error status (AC-4.6) |
| `test_close_fill_error_continues_pipeline` | Exception in close-fill → candidate error, pipeline continues (AC-4.7) |
| `test_zipline_warns_same_close` | Zipline logs WARNING for SAME_CLOSE strategy (AC-5.1) |
| `test_zipline_no_warn_when_all_next_open` | No WARNING when no SAME_CLOSE strategies (AC-5.4) |
| `test_cli_execution_timing_case_insensitive` | `--execution-timing same_close` accepted (AC-6.1) |
| `test_cli_override_passed_to_pipeline` | CLI value forwarded to `run_full()` (AC-6.2) |
| `test_cli_override_does_not_modify_registry` | Registry unchanged after pipeline run with override (AC-6.5) |
| `test_cmd_set_timing_success` | Updates registry, prints confirmation, exits 0 (AC-7.4) |
| `test_cmd_set_timing_nonexistent_strategy` | Prints error, exits 1 (AC-7.3) |
| `test_cmd_set_timing_db_failure` | Prints error, exits 1 (AC-7.7) |
| `test_dispatcher_warns_same_close` | WARNING logged with `[STRATEGY.EXEC]` domain (AC-8.2) |
| `test_dispatcher_silent_on_missing_db` | No error/warning when DB file missing (AC-8.4) |
| `test_dispatcher_silent_on_timeout` | No error when busy_timeout exceeded (AC-8.4) |
| `test_dispatcher_silent_on_null_column` | No warning for NULL backtest_assumptions (AC-8.4) |
| `test_dispatcher_does_not_block_activation` | Activation completes regardless of check outcome (AC-8.3) |
| `test_metrics_json_format_close_fill` | Close-fill path writes same 5-key JSON structure (AC-9.2) |
| `test_is_oos_split_uses_sweep_ratio` | IS/OOS split ratio matches config (AC-9.1) |
| `test_insufficient_equity_curve_sets_error` | < 2 bars in IS or OOS → candidate error (AC-9.5) |

### Test Coverage Target

80% line coverage per `tech_constraints.md` §5 (standard path). Measured via `pytest-cov`.

### Test Boundary Design

This feature does NOT interact with external services (TWS/IB Gateway). All tests are unit or mocked-integration tier. No `@pytest.mark.requires_tws` tests needed.

Mock boundaries:
- **SQLite**: Use in-memory `sqlite3.connect(":memory:")` databases for registry operations.
- **ParquetStore**: Mock `read()` to return synthetic DataFrames.
- **vectorbt**: Mock `vbt.Portfolio.from_signals()` in unit tests for the close-fill path. Integration tests use real vectorbt with small synthetic data.
- **Strategy class**: Use a minimal concrete `BaseStrategy` subclass with deterministic `generate_signals()`.

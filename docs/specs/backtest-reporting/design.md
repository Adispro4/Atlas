# Design Document — Feature 3.5: Backtest Reporting

## Overview

Feature 3.5 produces comprehensive Markdown reports with embedded vectorbt/plotly charts from parameter sweep and evaluation results. The module lives at `src/backtest/reporting.py` containing two concrete classes: `ReportGenerator` (Markdown assembly, input validation, file I/O) and `ChartRenderer` (vectorbt/plotly chart generation with graceful degradation). It's invoked from `research.py` via CLI (`report` subcommand) and programmatically by downstream features (3.8 Pipeline Orchestrator).

The design follows the anti-overengineering mandate: single file, no template engine, no abstract interfaces, f-string Markdown generation, composition over inheritance.

---

## Architecture

### Module Placement

```
src/backtest/reporting.py      ← NEW: ReportGenerator + ChartRenderer
src/core/errors.py             ← MODIFIED: add ReportingError
src/backtest/__init__.py       ← MODIFIED: add exports
research.py                    ← MODIFIED: add `report` subcommand
```

### Class Diagram

```mermaid
classDiagram
    class ReportGenerator {
        -_parquet_store: ParquetStore
        -_report_base_dir: Path
        +generate(sweep_output, evaluation_result, top_n, portfolios, sensitivity_result) Path
        -_validate_inputs(sweep_output)
        -_build_header(metadata) str
        -_build_executive_summary(results, eval_result) str
        -_build_parameter_table(results, eval_result) str
        -_build_metrics_comparison(candidate, vbt_stats) str
        -_build_is_oos_table(candidate) str
        -_build_trade_analysis(candidate, pf) str
        -_build_action_conclusion(results, eval_result) str
        -_build_appendix(results, metadata) str
    }

    class ChartRenderer {
        -_output_dir: Path
        -_kaleido_available: bool
        +render_equity_curve(pf, rank) str|None
        +render_underwater(pf, rank) str|None
        +render_trade_markers(pf, price_data, rank) str|None
        +render_trade_pnl(pf, rank) str|None
        +render_heatmap(metric_grid, x_label, y_label, metric_name) str|None
    }

    class ReportingError {
        +message: str
    }

    ReportGenerator --> ChartRenderer : creates per report
    ReportGenerator --> ParquetStore : reads OHLCV
    ReportGenerator ..> ReportingError : raises on validation failure
```

### Data Flow

```mermaid
flowchart TD
    A[SweepOutput JSON] --> B[ReportGenerator.generate]
    C[EvaluationResult] --> B
    D[Pre-computed Portfolios] --> B
    B --> E{Input Validation}
    E -->|fail| F[Raise ReportingError]
    E -->|pass| G[Load OHLCV from ParquetStore]
    G --> H[Instantiate ChartRenderer]
    H --> I[Generate Charts per Candidate]
    I --> J[Assemble Markdown Sections]
    J --> K[Write report.md + charts to output dir]
    K --> L[Return output_dir Path]
```

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/backtest/vectorbt_screener.py` | `SweepOutput` (metadata + results) | Direct method call / JSON deserialization | Pydantic model |
| `src/backtest/evaluation.py` | `EvaluationResult` | Direct method call (optional) | Pydantic model |
| `src/data/historical/parquet_store.py` | OHLCV DataFrame | `ParquetStore.read()` | `pd.DataFrame` with UTC DatetimeIndex |
| `src/backtest/zipline_portfolio_engine.py` | Pre-computed Portfolio objects | Optional `PortfolioSimResult.vbt_portfolios` | `dict[str, object]` (vbt.Portfolio) |
| Filesystem | `SweepOutput` JSON | `Path.read_text()` → `SweepOutput.model_validate_json()` | JSON file at `research/optimized_params/{name}_{sec_type}/{bar_size}/{symbol}.json` |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| Operator (human) | Markdown report + charts | File system read | `.md` + `.png` + `.html` |
| Feature 6.2 (Dashboard) | Report directory path | Future API consumption | `Path` |
| Feature 3.8 (Pipeline Orchestrator) | `generate()` return value | Direct method call | `Path` |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| Filesystem | `research/reports/{name}/{symbol}/{timestamp}/` | CREATE (directory + files) | `generate()` call |
| None | — | — | No database writes. Read-only consumer. |

---

## Components and Interfaces

### `ReportingError` (in `src/core/errors.py`)

```python
class ReportingError(Exception):
    """Raised for report-specific input validation failures."""

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)
```

### `ReportGenerator`

```python
class ReportGenerator:
    """Assembles Markdown reports from sweep results and evaluation outcomes."""

    def __init__(
        self,
        parquet_store: ParquetStore,
        report_base_dir: Path = Path("research/reports"),
    ) -> None: ...

    def generate(
        self,
        sweep_output: SweepOutput,
        evaluation_result: EvaluationResult | None = None,
        top_n: int | None = None,
        portfolios: list[object] | None = None,
        sensitivity_result: object | None = None,
    ) -> Path:
        """Generate a full Markdown report. Returns the output directory Path.

        Raises
        ------
        ReportingError
            If input validation fails (missing metadata fields, unsafe chars).
        """
        ...
```

### `ChartRenderer`

```python
class ChartRenderer:
    """Renders vectorbt/plotly charts to PNG and HTML files."""

    def __init__(self, output_dir: Path, kaleido_available: bool) -> None: ...

    def render_equity_curve(self, pf: object, rank: int) -> str | None:
        """Render equity curve. Returns relative filename or None on failure."""
        ...

    def render_underwater(self, pf: object, rank: int) -> str | None:
        """Render underwater plot. Returns relative filename or None on failure."""
        ...

    def render_trade_markers(self, pf: object, price_data: pd.DataFrame, rank: int) -> str | None:
        """Render trade entry/exit markers on price. Returns filename or None."""
        ...

    def render_trade_pnl(self, pf: object, rank: int) -> str | None:
        """Render per-trade PnL bar chart. Returns filename or None."""
        ...

    def render_heatmap(
        self,
        metric_grid: np.ndarray,
        x_label: str,
        y_label: str,
        metric_name: str,
    ) -> str | None:
        """Render 2-D parameter heatmap. Returns filename or None."""
        ...
```

### CLI Integration (`research.py`)

```python
# In _build_parser():
rp = subparsers.add_parser("report", help="Generate backtest report from sweep results")
rp.add_argument("--strategy", required=True, type=str, help="Strategy name")
rp.add_argument("--symbol", required=True, type=str, help="Symbol to report on")
rp.add_argument("--bar-size", default="5 mins", type=str, help="IBKR bar size (default: '5 mins')")
rp.add_argument("--sec-type", default="STK", choices=["STK", "OPT", "FUT"], help="Security type")
rp.add_argument("--top-n", default=None, type=int, help="Limit report to top N candidates")
```

Handler logic:
1. Validate `--strategy` and `--symbol` against `_UNSAFE_PATTERN`
2. Validate `--top-n >= 1` if provided
3. Construct SweepOutput JSON path: `research/optimized_params/{strategy}_{sec_type}/{bar_size}/{symbol}.json`
4. Load and validate SweepOutput
5. Instantiate `ReportGenerator(parquet_store, report_base_dir)`
6. Call `generate(sweep_output, top_n=args.top_n)`
7. Log output directory path at INFO

Auto-report hook (post-sweep): The sweep produces a `SweepOutput` which may have been evaluated via `EvaluationPipeline.evaluate_sweep()` producing a `BatchEvaluationResult`. The auto-report hook passes `evaluation_result=None` to `generate()` — the report will render without evaluation badges. To include evaluation status, the operator should run `research.py evaluate` first, then `research.py report` which queries the registry for evaluation status per strategy. Feature 3.8 (Pipeline Orchestrator) will provide the full integrated path.

---

## Data Models

### Input Models (existing — consumed as-is)

- `SweepOutput` — from `src/backtest/vectorbt_screener.py`
- `SweepMetadata` — contains `strategy_name`, `symbol`, `bar_size`, `sec_type`, `timestamp`, `oos_split_ratio`, `total_combinations`
- `PerformanceProfile` — contains `rank`, `parameters`, `is_metrics`, `oos_metrics`, `composite_score`
- `MetricsProfile` — contains all metric fields (Sharpe, Sortino, max_drawdown, etc.)
- `EvaluationResult` — from `src/backtest/evaluation.py`
- `EvaluatorOutcome` — per-evaluator pass/fail with computed_value and threshold

### Helper Functions (internal)

```python
_UNSAFE_PATTERN: re.Pattern[str] = re.compile(r'[/\\<>:"|?*\x00]')

def _safe_pct(numerator: float | None, denominator: float | None) -> str:
    """Compute percentage safely. Returns 'N/A' on zero, None, NaN, or Inf denominator."""
    if denominator is None or denominator == 0.0:
        return "N/A"
    if numerator is None:
        return "N/A"
    import math
    if not math.isfinite(numerator) or not math.isfinite(denominator):
        return "N/A"
    return f"{(numerator / denominator) * 100:.1f}%"
```

### Report Output Structure

```
research/reports/{strategy_name}/{symbol}/{YYYYMMDD_HHMMSS}/
├── report.md
├── equity_curve_rank1.png
├── equity_curve_rank2.png
├── underwater_rank1.png
├── underwater_rank2.png
├── trade_markers_rank1.png
├── trade_pnl_rank1.png
├── heatmap_sharpe.png
├── heatmap_total_return.png
└── html/
    ├── equity_curve_rank1.html
    ├── underwater_rank1.html
    ├── trade_markers_rank1.html
    ├── trade_pnl_rank1.html
    ├── heatmap_sharpe.html
    └── heatmap_total_return.html
```

### Report Markdown Section Ordering

```markdown
# Backtest Report: {strategy_name} — {symbol}
## Report Metadata
## Executive Summary
## Parameter Comparison Table
## Metrics Comparison
## Equity Curves
## Drawdown Analysis
## Trade Analysis
## Parameter Heatmaps
## Parameter Sensitivity
## IS vs OOS Comparison
## Action Conclusion
## Appendix
```

---

## Validation & Security Boundary

### Path Sanitization (Req 10 AC 5)

Reuses exact `_UNSAFE_PATTERN` regex from `src/data/historical/models.py`:

```python
_UNSAFE_PATTERN = re.compile(r'[/\\<>:"|?*\x00]')
```

Applied to `strategy_name` and `symbol` at the TOP of `generate()` before any Path construction. Failure raises `ReportingError` immediately.

### SweepOutput Input Validation (Req 1 AC 5)

Checks at the start of `generate()`:
- `metadata.strategy_name` is not None and not empty string
- `metadata.symbol` is not None and not empty string
- `metadata.timestamp` is not None and not empty string
- `metadata.bar_size` is not None and not empty string

Failure raises `ReportingError` with descriptive message identifying the missing field.

### Division-by-Zero Guards (Req 3 AC 5, Req 4 AC 4)

`_safe_pct(numerator, denominator)` returns `"N/A"` when denominator is zero, None, NaN, or Inf (and likewise for numerator), otherwise formats the percentage. Used in both discrepancy and degradation calculations.

---

## Vectorbt Portfolio Re-instantiation

When pre-computed portfolios are NOT provided:

1. Load close price array from ParquetStore (single load per unique symbol+date_range, cached in local dict)
2. Re-run `VectorbtAdapter.execute_vectorized()` for each candidate's single parameter set to get signal arrays
3. Construct `vbt.Portfolio.from_signals()` with the same slippage/commission settings from sweep metadata
4. If vectorbt is not importable → skip charts, produce text-only section

When pre-computed portfolios ARE provided:
- Use them directly — no re-instantiation needed
- This is the primary path for Feature 3.8 pipeline integration

If ParquetStore.read() returns None (data not yet fetched): skip all chart generation for that symbol, log a WARNING with the exact `research.py download` command needed, and produce a text-only report with all metrics tables intact.

---

## Heatmap Downsampling (Req 2 AC 8)

For grids exceeding 10,000 combinations:
- Use `pandas.cut()` to bin parameter values into max 100 bins per axis
- Average the metric values within each bin
- Log original dimensions and downsampled dimensions at INFO level
- Output: 100×100 or smaller 2-D ndarray for heatmap rendering

---

## Performance & Initialization Boundaries

### One-Time Initialization (constructor)
- `ChartRenderer.__init__()`: stores `kaleido_available` bool (passed by caller — ReportGenerator checks once via deferred import)
- `ReportGenerator.__init__()`: ParquetStore reference stored, report_base_dir stored

### Per-Report Execution (generate method)
- OHLCV data loaded ONCE per unique (symbol, date_range) — cached in local dict for the duration of `generate()`
- Portfolio re-instantiation: happens per candidate ONLY when pre-computed portfolios are not provided
- No database connections opened. No network I/O. Pure filesystem operations.

### No Budget Violations
- Research-path only (invoked from `research.py`). The 100ms computation budget (RM-06) does NOT apply.
- No asyncio involvement — fully synchronous execution.

---

## Error Handling Matrix

| Error Condition | Classification | Recovery Action |
|---|---|---|
| SweepOutput missing metadata fields | Input validation (fail-fast) | Raise `ReportingError` immediately |
| strategy_name/symbol contains unsafe chars | Input validation (fail-fast) | Raise `ReportingError` immediately |
| --top-n < 1 | CLI validation (fail-fast) | Print error, `sys.exit(1)` |
| SweepOutput JSON file not found | CLI validation (fail-fast) | Raise `ReportingError` with helpful message |
| Plotly/kaleido not importable | Runtime (graceful) | Skip PNG generation, produce text-only report |
| Individual chart render fails | Runtime (graceful) | Log WARNING, skip chart, continue |
| vbt.Portfolio re-instantiation fails | Runtime (graceful) | Log WARNING, produce text-only metrics for that candidate |
| File write fails (PermissionError/OSError) | Runtime (hard fail) | Raise immediately with path context |
| Division by zero in discrepancy/degradation | Runtime (handled) | Display "N/A", log DEBUG |
| ParquetStore returns None (data not downloaded) | Runtime (graceful) | Log WARNING with download command, skip all charts, produce text-only report |
| --top-n exceeds available candidates | Runtime (handled) | Use all available, log WARNING |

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
- [x] Cross-platform compatible (Windows + Linux VPS). pathlib.Path throughout.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for persistence — read-only access to `strategy_registry.sqlite` only
- [x] No new external dependencies (plotly + kaleido already in dep tree via vectorbt)
- [x] Single-process architecture — fully synchronous, invoked from `research.py`
- [x] Direct Python imports for module communication
- [x] File-based logging with [SYSTEM.DATA] domain
- [x] Headless-capable — no `fig.show()`, no interactive prompts, no matplotlib display

### Complexity Budget
- [x] No abstract factory patterns — two concrete classes only
- [x] No plugin discovery mechanisms — single module
- [x] No generic middleware chains — explicit f-string Markdown assembly
- [x] No event bus abstractions — direct method calls
- [x] No ORM layers — read-only SQLite access when needed (for evaluation data)
- [x] No template engine (Jinja2) — Python f-strings for Markdown generation

---

## Timeline & Data Integrity Verification

| Check | Status | Justification |
|---|---|---|
| Closed Bars Only | N/A | Reporting reads completed historical Parquet data, not live bars |
| UTC Normalization | PASS | ParquetStore returns UTC DatetimeIndex; charts use UTC timestamps |
| Contiguous Index | N/A | Report does not validate bar contiguity — consumes data as-is from ParquetStore |
| Parquet Filename Metadata | N/A | Report reads files; does not write to Parquet |
| Cross-Timeframe Verification | N/A | No MTF aggregation in reporting |
| Staleness Guard | N/A | Not a live data consumer |

## Risk & Execution Safety Verification

| Check | Status | Justification |
|---|---|---|
| Janus Inbound / Direct Outbound | N/A | Research-only module, no TWS connection |
| 3-Policy Order Lifecycle | N/A | No order submission |
| 10-Gate Risk Matrix | N/A | No order submission |
| Signal Freshness Windows | N/A | No signal generation |
| Decimal Money Path | N/A | Display-only metrics (float64 acceptable for report display) |
| Write-Ahead Order Audit | N/A | No orders |
| PermId Tracking | N/A | No orders |

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Input validation rejects invalid SweepOutput

*For any* SweepOutput where `metadata.strategy_name`, `metadata.symbol`, `metadata.timestamp`, or `metadata.bar_size` is None or an empty string, calling `generate()` SHALL raise a `ReportingError` without creating any files on disk.

**Validates: Requirements 1.5, 11.3**

### Property 2: Path sanitization rejects unsafe characters

*For any* `strategy_name` or `symbol` string containing characters matching the pattern `[/\\<>:"|?*\x00]`, calling `generate()` SHALL raise a `ReportingError` before constructing any filesystem paths.

**Validates: Requirements 10.5, 8.5**

### Property 3: Division-by-zero safety in discrepancy calculation

*For any* pair of metric values `(our_value, vbt_value)` where `our_value == 0.0`, the discrepancy display SHALL be `"N/A"` and no `ZeroDivisionError` SHALL be raised.

**Validates: Requirements 3.5, 4.4**

### Property 4: Discrepancy flag threshold

*For any* pair of metric values `(our_value, vbt_value)` where `our_value != 0.0`, the discrepancy flag SHALL be present if and only if `abs(our_value - vbt_value) / abs(our_value) > tolerance`.

**Validates: Requirements 3.2, 3.3**

### Property 5: Report contains all required sections for non-empty results

*For any* valid SweepOutput with at least one result, the generated Markdown SHALL contain all standard section headers: Report Metadata, Executive Summary, Parameter Comparison Table, Metrics Comparison, Equity Curves, Drawdown Analysis, Trade Analysis, Parameter Heatmaps, Parameter Sensitivity, IS vs OOS Comparison, Action Conclusion, and Appendix.

**Validates: Requirements 1.1, 9.1**

### Property 6: Parameter table ordering preserved

*For any* set of candidates in a SweepOutput, the parameter table rows in the generated Markdown SHALL appear sorted by composite score in descending order.

**Validates: Requirements 6.2**

### Property 7: Top-N limiting

*For any* `top_n` value and any SweepOutput with `len(results) > 0`, the report SHALL contain exactly `min(top_n, len(results))` candidate entries when `top_n` is provided, or all candidates when `top_n` is None.

**Validates: Requirements 8.3**

### Property 8: IS/OOS degradation formula correctness

*For any* pair of IS and OOS metric values where `IS_value != 0.0`, the computed degradation percentage SHALL equal `(IS_value - OOS_value) / abs(IS_value) * 100`.

**Validates: Requirements 4.2**

### Property 9: Action conclusion verdict determinism

*For any* EvaluationResult where all evaluators passed AND the best candidate's OOS Sharpe is positive, the action conclusion SHALL contain the verdict "Test Further". Conversely, for any EvaluationResult where at least one evaluator triggered discard, the verdict SHALL be "Discard".

**Validates: Requirements 5.2, 5.3**

### Property 10: Win/loss streak computation correctness

*For any* sequence of trades with known PnL values, the reported longest winning streak SHALL equal the maximum number of consecutive positive-PnL trades, and the longest losing streak SHALL equal the maximum number of consecutive negative-PnL trades.

**Validates: Requirements 13.3**

### Property 11: Image references are relative

*For any* generated report containing image references, every Markdown image link (`![...](...)`) SHALL use a relative path (no leading `/`, no drive letter, no `file://` prefix).

**Validates: Requirements 2.3, 10.3**

### Property 12: Pre-computed portfolios bypass re-instantiation

*For any* call to `generate()` where the `portfolios` parameter is provided and non-empty, the Chart_Renderer SHALL use the provided portfolio objects directly without calling `VectorbtAdapter.execute_vectorized()` or `vbt.Portfolio.from_signals()`.

**Validates: Requirements 12.5**

### Property 13: OHLCV data loaded once per unique key

*For any* report run with N candidates for the same (symbol, date_range), the ParquetStore SHALL be called exactly once for that combination (not N times).

**Validates: Requirements 12.4**

### Property 14: Heatmap downsampling for large grids

*For any* parameter grid exceeding 10,000 combinations, the rendered heatmap SHALL have dimensions not exceeding 100×100 cells.

**Validates: Requirements 2.8**

---

## Testing Strategy

### Property-Based Testing (Hypothesis)

PBT is appropriate for this feature because:
- The `ReportGenerator` has clear input/output behavior (SweepOutput → Path + files)
- Several universal properties hold across all valid inputs (section completeness, ordering, formula correctness)
- Input space is large (varying numbers of candidates, parameter combinations, metric values)
- Pure computational functions (discrepancy calculation, degradation formula, streak computation) are ideal PBT targets

**Library**: `hypothesis` (already present in project — see `.hypothesis/` directory)
**Configuration**: minimum 100 iterations per property test
**Tag format**: `# Feature: backtest-reporting, Property {N}: {title}`

### Unit Tests (pytest)

Focus on:
- Specific rendering examples (chart output file existence with mocked plotly)
- CLI parser argument validation
- Empty results edge case (minimal report)
- Missing file error message quality
- Graceful degradation when plotly/kaleido unavailable (mocked import failure)
- Integration with real ParquetStore (using synthetic test data)

### Integration Tests

- End-to-end: construct a real `SweepOutput`, call `generate()`, verify output directory contents
- CLI invocation via subprocess with test fixtures
- Verify report renders correctly in a Markdown viewer (visual spot-check, not automated)

### NFR-1 Testing (Performance Observability)

- Verify that INFO-level log entries are emitted for each major phase with elapsed time
- Use `caplog` fixture to assert timing logs contain expected phase names

---

## NFR-1: Performance Observability Implementation

```python
import time
import logging

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# Inside generate():
t0 = time.perf_counter()
# ... input validation ...
logger.info("Report input validation completed in %.3fs", time.perf_counter() - t0, extra=_DOMAIN)

t1 = time.perf_counter()
# ... portfolio re-instantiation ...
logger.info("Portfolio re-instantiation completed in %.3fs", time.perf_counter() - t1, extra=_DOMAIN)

t2 = time.perf_counter()
# ... chart rendering ...
logger.info("Chart rendering completed in %.3fs (%d charts)", time.perf_counter() - t2, chart_count, extra=_DOMAIN)

t3 = time.perf_counter()
# ... markdown assembly ...
logger.info("Markdown assembly completed in %.3fs", time.perf_counter() - t3, extra=_DOMAIN)

t4 = time.perf_counter()
# ... file I/O ...
logger.info("File I/O completed in %.3fs", time.perf_counter() - t4, extra=_DOMAIN)
```

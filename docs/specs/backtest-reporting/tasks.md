# Implementation Plan: Backtest Reporting (Feature 3.5)

## Overview

Leaf-first implementation of the backtest reporting module, building from pure leaf additions (error class) through utility components (ChartRenderer, helpers) to the main ReportGenerator class, CLI wiring, and finally module exports. Layer 0 contains the pure-leaf `ReportingError` exception with no dependencies; Layer 1 builds the `ChartRenderer` class, `_safe_pct` helper, and path sanitization pattern; Layer 2 implements the full `ReportGenerator` class with validation, Markdown assembly, and file I/O; Layer 3 provides CLI wiring (`research.py report` subcommand) and the auto-report hook after sweep; Layer 4 updates `src/backtest/__init__.py` exports. Property-based tests (Hypothesis) validate the 14 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Pure leaf module (no internal dependencies)
  - [x] 1.1 Add `ReportingError` exception to `src/core/errors.py`
    - Add `ReportingError(Exception)` with `message: str` field and `__init__(self, message: str)` calling `super().__init__(message)`
    - Add `"ReportingError"` to `__all__` list (maintain alphabetical order)
    - 3-line exception class matching existing error patterns in the module
    - **Requirement Trace**: Req 11.3, 11.5
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (pure leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x]* 1.2 Write unit test for `ReportingError`
    - Test `ReportingError` can be raised with a message string
    - Test `ReportingError` is an `Exception` subclass
    - Test `message` attribute is preserved on the instance
    - **Requirement Trace**: Req 11.3
    - **Files Modified**: `tests/unit/backtest/test_reporting.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_reporting.py -v -k "test_reporting_error"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all tests pass: `ruff check src/core/errors.py` & `pytest tests/unit/backtest/test_reporting.py -v -k "test_reporting_error"` and verify 100% pass rate.

- [x] 3. Layer 1 — Leaf utilities (ChartRenderer, helpers, pattern)
  - [x] 3.1 Create `src/backtest/reporting.py` with module-level constants and `_safe_pct` helper
    - Create `src/backtest/reporting.py` module with module docstring
    - Define `_UNSAFE_PATTERN = re.compile(r'[/\\<>:"|?*\x00]')` (copied from data models, NOT imported to avoid circular dep)
    - Define `_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}` for structured logging
    - Implement `_safe_pct(numerator: float | None, denominator: float | None) -> str`: returns `"N/A"` when `denominator` is None, zero, NaN, or Inf, or when `numerator` is None, NaN, or Inf; otherwise `f"{(numerator / denominator) * 100:.1f}%"`
    - Handle None, NaN, and Inf inputs by returning 'N/A' — guard with `math.isfinite()` and None checks
    - Import `logging`, `re`, `time`, `pathlib.Path`; set `logger = logging.getLogger(__name__)`
    - **Requirement Trace**: Req 3.5, 4.4, 10.5, 11.1
    - **Files Modified**: `src/backtest/reporting.py`
    - **Dependencies**: None (leaf utilities)
    - **Testing Criteria**: `ruff check src/backtest/reporting.py`
    - **Estimated Complexity**: Low

  - [x] 3.2 Implement `ChartRenderer` class in `src/backtest/reporting.py`
    - Implement `ChartRenderer.__init__(self, output_dir: Path, kaleido_available: bool)` — stores output_dir and kaleido_available flag
    - Receive `kaleido_available: bool` as constructor parameter (checked by the caller — ReportGenerator checks once and passes the result). Store as `self._kaleido_available`.
    - Implement `render_equity_curve(self, pf: object, rank: int) -> str | None` — uses `pf.plot()` or `pf.plot_cum_returns()`, writes PNG + HTML, returns relative filename or None on failure
    - Implement `render_underwater(self, pf: object, rank: int) -> str | None` — uses `pf.plot_underwater()`, writes PNG + HTML
    - Implement `render_trade_markers(self, pf: object, price_data: pd.DataFrame, rank: int) -> str | None` — uses `pf.trades.plot()` on price data
    - Implement `render_trade_pnl(self, pf: object, rank: int) -> str | None` — uses `pf.plot_trade_pnl()`
    - Implement `render_heatmap(self, metric_grid: np.ndarray, x_label: str, y_label: str, metric_name: str) -> str | None` — renders 2-D plotly heatmap
    - All render methods: wrap in try/except, log WARNING on failure with candidate rank and error details using `_DOMAIN`, return None on any rendering error
    - PNG via `fig.write_image()`, HTML via `fig.write_html()` to `html/` subdirectory
    - All imports of `vectorbt` and `plotly` are DEFERRED (function-scope only inside render methods)
    - If kaleido unavailable: skip PNG generation, log WARNING, still produce HTML if plotly available
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 11.4
    - **Files Modified**: `src/backtest/reporting.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/reporting.py`
    - **Estimated Complexity**: High

  - [x] 3.3 Implement heatmap downsampling logic in `ChartRenderer.render_heatmap()`
    - When parameter grid exceeds 10,000 combinations: use `pandas.cut()` to bin parameter values into max 100 bins per axis
    - Average metric values within each bin to produce ≤100×100 ndarray
    - Log at INFO with original and reduced dimensions using `_DOMAIN`
    - **Requirement Trace**: Req 2.8
    - **Files Modified**: `src/backtest/reporting.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/reporting.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.4 Write property tests for `_safe_pct` and path sanitization
    - **Property 3: Division-by-zero safety in discrepancy calculation** — for any pair `(numerator, denominator)` where `denominator == 0.0`, `_safe_pct()` returns `"N/A"` and no ZeroDivisionError is raised
    - **Validates: Requirements 3.5, 4.4**
    - **Property 2: Path sanitization rejects unsafe characters** — for any string containing chars matching `[/\\<>:"|?*\x00]`, `_UNSAFE_PATTERN.search()` returns a match object (truthy)
    - **Validates: Requirements 10.5, 8.5**
    - Use Hypothesis `floats()` strategy for numerator/denominator pairs (including NaN, inf, zero)
    - Use Hypothesis `from_type(float | None)` and `none()` strategies to cover None inputs in `_safe_pct`
    - Use Hypothesis `text()` strategy with unsafe character injection for path sanitization
    - **Files Modified**: `tests/unit/backtest/test_reporting.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_reporting.py -v -k "property_2 or property_3"`
    - **Estimated Complexity**: Medium

  - [x]* 3.5 Write unit tests for `ChartRenderer`
    - Test `ChartRenderer.__init__()` stores output_dir and kaleido_available correctly
    - Test render methods return None when plotly/vectorbt not importable (mock import failure)
    - Test render methods log WARNING on rendering exceptions (mock plotly raising)
    - Test PNG files are written when kaleido available (mock plotly write_image)
    - Test HTML files are written to `html/` subdirectory (mock plotly write_html)
    - Test heatmap downsampling: grid >10,000 produces output ≤100×100
    - Test heatmap downsampling: grid ≤10,000 passes through unchanged
    - **Requirement Trace**: Req 2.1, 2.5, 2.8, 11.4
    - **Files Modified**: `tests/unit/backtest/test_reporting.py`
    - **Dependencies**: Tasks 3.2, 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_reporting.py -v -k "chart_renderer"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/backtest/reporting.py` & `pytest tests/unit/backtest/test_reporting.py -v` and verify 100% pass rate.

- [x] 5. Layer 2 — ReportGenerator class (validation, Markdown assembly, file I/O)
  - [x] 5.1 Implement `ReportGenerator.__init__()` and input validation
    - Implement `ReportGenerator.__init__(self, parquet_store: ParquetStore, report_base_dir: Path = Path("research/reports"))` — stores references
    - Implement `_validate_inputs(self, sweep_output: SweepOutput)` method:
      - Check `metadata.strategy_name` is not None and not empty string
      - Check `metadata.symbol` is not None and not empty string
      - Check `metadata.timestamp` is not None and not empty string
      - Check `metadata.bar_size` is not None and not empty string
      - Raise `ReportingError` with descriptive message identifying missing field
    - Implement path sanitization at top of `generate()`:
      - Check `strategy_name` and `symbol` against `_UNSAFE_PATTERN`
      - Raise `ReportingError` immediately if match found, identifying offending characters
    - Log input validation elapsed time at INFO with `_DOMAIN` (NFR-1)
    - **Requirement Trace**: Req 1.5, 10.5, 11.2, 11.3, NFR-1
    - **Files Modified**: `src/backtest/reporting.py`
    - **Dependencies**: Tasks 3.1, 3.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/reporting.py`
    - **Estimated Complexity**: Medium

  - [x] 5.2 Implement `ReportGenerator.generate()` method — orchestration and file I/O
    - Implement `generate(self, sweep_output, evaluation_result=None, top_n=None, portfolios=None, sensitivity_result=None) -> Path`
    - Validation phase: call `_validate_inputs()`, sanitize paths
    - Determine effective candidate list: `min(top_n, len(results))` if top_n provided, else all; log WARNING if top_n exceeds available count
    - Handle empty results: produce minimal report with header + "no viable candidates" note
    - Construct output directory: `report_base_dir / strategy_name / symbol / YYYYMMDD_HHMMSS`
    - Create directories via `Path.mkdir(parents=True, exist_ok=True)`
    - Load OHLCV data from ParquetStore ONCE per unique (symbol, date_range) — cache in local dict
    - Instantiate `ChartRenderer` for the output directory
    - Check kaleido availability once via deferred import (`try: import kaleido; kaleido_available = True; except ImportError: kaleido_available = False`) before instantiating ChartRenderer, pass result as constructor arg
    - Portfolio re-instantiation: use pre-computed if provided, else re-instantiate from params
    - Assemble Markdown sections in order (delegate to private `_build_*` methods)
    - Write `report.md` to output directory
    - Log elapsed time per phase at INFO with `_DOMAIN` (NFR-1)
    - If file write fails (PermissionError/OSError): raise immediately with path context
    - Return output directory Path
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 8.1, 8.3, 8.6, 10.1, 10.2, 10.4, 10.6, 11.5, 12.1, 12.4, 12.5, NFR-1
    - **Files Modified**: `src/backtest/reporting.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/reporting.py`
    - **Estimated Complexity**: High

  - [x] 5.3 Implement `_build_header()` and `_build_executive_summary()` methods
    - `_build_header(metadata)` → Markdown string with: strategy name, symbol, bar size, sec type, data date range, OOS split ratio, total parameter combinations, report timestamp (ISO 8601 UTC)
    - `_build_executive_summary(results, eval_result)` → Markdown string with: best candidate rank + params, best OOS Sharpe, best OOS max drawdown, pass/discard counts, overall verdict
    - **Requirement Trace**: Req 7.1, 7.2
    - **Files Modified**: `src/backtest/reporting.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/reporting.py`
    - **Estimated Complexity**: Medium

  - [x] 5.4 Implement `_build_parameter_table()` and `_build_metrics_comparison()` methods
    - `_build_parameter_table(results, eval_result)` → Markdown table with: rank, parameter name-value pairs, composite score, OOS Sharpe, OOS max drawdown, OOS total return, OOS win rate, pass/discard badge if evaluated
    - Sort by composite score descending (matching SweepOutput ranking)
    - `_build_metrics_comparison(candidate, vbt_stats)` → side-by-side table of MetricsCalculator vs pf.stats() values
    - Compute discrepancy: `abs(our_value - vbt_value) / abs(our_value)` — use `_safe_pct()` when our_value is zero
    - Append Discrepancy_Flag marker when discrepancy exceeds tolerance (default 5%)
    - Log at DEBUG when displaying 'N/A' for zero-denominator discrepancy
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 3.5, 6.1, 6.2, 6.3
    - **Files Modified**: `src/backtest/reporting.py`
    - **Dependencies**: Task 5.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/reporting.py`
    - **Estimated Complexity**: High

  - [x] 5.5 Implement `_build_is_oos_table()` and `_build_trade_analysis()` methods
    - `_build_is_oos_table(candidate)` → Markdown table per candidate with: Sharpe, Sortino, max drawdown, Calmar, win rate, profit factor, total return, num trades
    - Degradation column: `(IS_value - OOS_value) / abs(IS_value) * 100` via `_safe_pct()`; display 'N/A' when IS_value is zero
    - Highlight row with warning indicator when degradation >35% for Sharpe or max drawdown exceeds 1.5x IS value
    - `_build_trade_analysis(candidate, pf)` → trade analysis section: total trades, winners/losers, avg win/loss size, best/worst trade, avg duration
    - Win/loss streak computation: iterate trade PnL sequence, compute longest consecutive positive-PnL (winning) and longest consecutive negative-PnL (losing) streaks
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 13.1, 13.2, 13.3
    - **Files Modified**: `src/backtest/reporting.py`
    - **Dependencies**: Task 5.4 must be complete
    - **Testing Criteria**: `ruff check src/backtest/reporting.py`
    - **Estimated Complexity**: High

  - [x] 5.6 Implement `_build_action_conclusion()` and `_build_appendix()` methods
    - `_build_action_conclusion(results, eval_result)` → action conclusion section:
      - Verdict: "Test Further" when all evaluators pass AND OOS Sharpe positive; "Discard" when any evaluator triggers
      - Primary reasoning: which evaluators passed/failed
      - Actionable next steps: stress testing, sensitivity analysis, live paper trial (for "Test Further"); discard reason with computed value, threshold, evaluator name (for "Discard")
      - Risk summary: highest degradation %, max drawdown in OOS, number of failed evaluators
    - `_build_appendix(results, metadata)` → appendix section:
      - Full MetricsProfile dump for each candidate (IS + OOS)
      - Configuration used (OOS split ratio, slippage, commission model, evaluation thresholds)
      - Discrepancy notes subsection when flags were raised
      - Note which metrics have no vectorbt equivalent
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 14.1, 14.2, 14.3
    - **Files Modified**: `src/backtest/reporting.py`
    - **Dependencies**: Task 5.5 must be complete
    - **Testing Criteria**: `ruff check src/backtest/reporting.py`
    - **Estimated Complexity**: High

  - [x] 5.7 Implement `_build_sensitivity_placeholder()` section
    - Render "Parameter Sensitivity" section between parameter heatmap and IS vs OOS comparison sections
    - When no sensitivity data available: render note "Sensitivity analysis not yet available. Run `research.py sensitivity --strategy <name>` after Feature 3.5b is implemented."
    - When sensitivity data is provided (future): render stability scores and cliff-edge warnings (stub for now)
    - **Requirement Trace**: Req 9.1, 9.2, 9.3
    - **Files Modified**: `src/backtest/reporting.py`
    - **Dependencies**: Task 5.6 must be complete
    - **Testing Criteria**: `ruff check src/backtest/reporting.py`
    - **Estimated Complexity**: Low

  - [x]* 5.8 Write property tests for ReportGenerator
    - **Property 1: Input validation rejects invalid SweepOutput** — for any SweepOutput where metadata.strategy_name, metadata.symbol, metadata.timestamp, or metadata.bar_size is None or empty string, calling generate() raises ReportingError without creating any files
    - **Validates: Requirements 1.5, 11.3**
    - **Property 4: Discrepancy flag threshold correctness** — for any pair (our_value, vbt_value) where our_value != 0.0, discrepancy flag present iff `abs(our_value - vbt_value) / abs(our_value) > tolerance`
    - **Validates: Requirements 3.2, 3.3**
    - **Property 5: Report contains all required sections for non-empty results** — for any valid SweepOutput with ≥1 result, generated Markdown contains all section headers
    - **Validates: Requirements 1.1, 9.1**
    - **Property 6: Parameter table ordering preserved** — for any set of candidates, parameter table rows sorted by composite score descending
    - **Validates: Requirements 6.2**
    - **Property 7: Top-N limiting** — for any top_n and SweepOutput with results, report contains exactly min(top_n, len(results)) candidates when top_n provided
    - **Validates: Requirements 8.3**
    - **Property 8: IS/OOS degradation formula correctness** — for any IS/OOS pair where IS_value != 0.0, degradation = (IS - OOS) / abs(IS) * 100
    - **Validates: Requirements 4.2**
    - **Property 9: Action conclusion verdict determinism** — for any EvaluationResult where all pass AND OOS Sharpe > 0, verdict is "Test Further"; any evaluator triggers → "Discard"
    - **Validates: Requirements 5.2, 5.3**
    - Use Hypothesis strategies for generating SweepOutput-like structures, metric values, top_n values
    - **Files Modified**: `tests/unit/backtest/test_reporting.py`
    - **Dependencies**: Tasks 5.1 through 5.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_reporting.py -v -k "property_1 or property_4 or property_5 or property_6 or property_7 or property_8 or property_9"`
    - **Estimated Complexity**: High

  - [x]* 5.9 Write property tests for trade analysis and image references
    - **Property 10: Win/loss streak computation correctness** — for any sequence of trades with known PnL values, longest winning streak = max consecutive positive-PnL trades, longest losing streak = max consecutive negative-PnL trades
    - **Validates: Requirements 13.3**
    - **Property 11: Image references are relative** — for any generated report containing image references, every `![...](...)` uses a relative path (no leading `/`, no drive letter, no `file://`)
    - **Validates: Requirements 2.3, 10.3**
    - Use Hypothesis `lists(floats())` for trade PnL sequences
    - **Files Modified**: `tests/unit/backtest/test_reporting.py`
    - **Dependencies**: Tasks 5.5, 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_reporting.py -v -k "property_10 or property_11"`
    - **Estimated Complexity**: Medium

  - [x]* 5.10 Write unit tests for ReportGenerator
    - Test `_validate_inputs()` raises ReportingError for each missing field independently
    - Test path sanitization raises ReportingError for unsafe characters in strategy_name and symbol
    - Test `generate()` with empty results list produces minimal report with "no viable candidates" note
    - Test `generate()` with valid SweepOutput creates output directory and report.md
    - Test `generate()` with top_n > available candidates uses all available and logs WARNING
    - Test `generate()` with pre-computed portfolios bypasses re-instantiation (mock VectorbtAdapter)
    - Test OHLCV data loaded once per unique key (mock ParquetStore, assert single call)
    - Test file write failure (PermissionError) raises with path context
    - Test graceful degradation: plotly unavailable still produces text-only report
    - Test `generate()` when ParquetStore returns None: produces text-only report, logs WARNING with download command suggestion
    - Test all section headers present in generated Markdown for non-empty results
    - Test parameter table sorted by composite score descending
    - Test IS/OOS degradation warning indicators applied when thresholds exceeded
    - Test action conclusion "Test Further" when all pass + positive Sharpe
    - Test action conclusion "Discard" when evaluator triggers
    - Test sensitivity placeholder section present with stub text
    - Test NFR-1: elapsed time INFO logs emitted (use caplog fixture)
    - **Requirement Trace**: Req 1.1, 1.4, 1.5, 2.5, 4.3, 5.2, 5.3, 8.6, 9.2, 10.5, 11.3, 11.4, 12.4, 12.5, NFR-1
    - **Files Modified**: `tests/unit/backtest/test_reporting.py`
    - **Dependencies**: Tasks 5.1 through 5.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_reporting.py -v -k "test_report_generator"`
    - **Estimated Complexity**: High

- [x] 6. Verify Layer 2
  - Ensure all tests pass: `ruff check src/backtest/reporting.py` & `pytest tests/unit/backtest/test_reporting.py -v` and verify 100% pass rate.

- [x] 7. Checkpoint — Core reporting logic complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_reporting.py -v`

- [x] 8. Layer 3 — CLI wiring and auto-report hook
  - [x] 8.1 Add `report` subcommand to `research.py`
    - Add `report` subparser with: `--strategy` (required), `--symbol` (required), `--bar-size` (default "5 mins"), `--sec-type` (choices STK/OPT/FUT, default STK), `--top-n` (optional int)
    - Validate `--strategy` and `--symbol` against `_UNSAFE_PATTERN` regex — reject with exit code 1 and descriptive error before any file I/O
    - Validate `--top-n >= 1` if provided — reject with exit code 1 if invalid
    - Construct SweepOutput JSON path: `research/optimized_params/{strategy}_{sec_type}/{bar_size}/{symbol}.json`
    - Load JSON via `SweepOutput.model_validate_json(path.read_text())`
    - If file not found: print error message indicating expected path and suggesting `research.py sweep`, exit code 1
    - Instantiate `ReportGenerator(parquet_store, report_base_dir)` using config paths
    - Call `generate(sweep_output, top_n=args.top_n)`
    - Log output directory path at INFO with `_DOMAIN`
    - Handle `ReportingError`: exit code 1 with error message
    - **Requirement Trace**: Req 8.2, 8.3, 8.4, 8.5, 10.5
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Medium

  - [x] 8.2 Wire auto-report after sweep in `research.py`
    - After `_run_sweep_command()` returns successfully, call `ReportGenerator.generate(sweep_output)` on the SweepOutput
    - Construct `ReportGenerator` using same ParquetStore and default report_base_dir
    - Log auto-report start at INFO with `_DOMAIN`
    - Handle report generation failures gracefully: log WARNING, do not abort CLI (sweep already succeeded)
    - Note: The auto-report hook passes `evaluation_result=None` — report renders without pass/discard badges. Full integration with evaluation results is provided by Feature 3.8's pipeline path.
    - **Design note**: This auto-report hook provides immediate visual feedback. Feature 3.8 (Pipeline Orchestrator) will integrate reporting into the full pipeline via `ResearchPipeline.run_full()`.
    - **Requirement Trace**: Req 8.1
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 8.1 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Medium

  - [x]* 8.3 Write property tests for portfolio bypass and data caching
    - **Property 12: Pre-computed portfolios bypass re-instantiation** — for any call to generate() where portfolios parameter is non-empty, ChartRenderer uses provided objects directly without calling VectorbtAdapter or vbt.Portfolio.from_signals()
    - **Validates: Requirements 12.5**
    - **Property 13: OHLCV data loaded once per unique key** — for any report run with N candidates for same (symbol, date_range), ParquetStore called exactly once for that combination
    - **Validates: Requirements 12.4**
    - **Property 14: Heatmap downsampling for large grids** — for any parameter grid exceeding 10,000 combinations, rendered heatmap has dimensions ≤100×100
    - **Validates: Requirements 2.8**
    - Use Hypothesis for generating varying candidate counts and grid sizes
    - **Files Modified**: `tests/unit/backtest/test_reporting.py`
    - **Dependencies**: Tasks 5.2, 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_reporting.py -v -k "property_12 or property_13 or property_14"`
    - **Estimated Complexity**: High

  - [x]* 8.4 Write unit tests for CLI integration
    - Test `report --strategy valid --symbol AAPL` argument parsing
    - Test `report --strategy INVA/LID --symbol AAPL` rejected with exit code 1 (unsafe chars)
    - Test `report --strategy test --symbol AAPL --top-n 0` rejected with exit code 1
    - Test `report --strategy test --symbol AAPL --top-n 5` valid parsing
    - Test missing SweepOutput JSON file: error message with path and suggestion
    - Test auto-report hook called after successful sweep (mock ReportGenerator)
    - Test auto-report failure does not abort CLI (WARNING logged, no exit)
    - **Requirement Trace**: Req 8.2, 8.3, 8.4, 8.5
    - **Files Modified**: `tests/unit/backtest/test_reporting_cli.py`
    - **Dependencies**: Tasks 8.1, 8.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_reporting_cli.py -v`
    - **Estimated Complexity**: Medium

- [x] 9. Verify Layer 3
  - Ensure all tests pass: `ruff check src/backtest/reporting.py research.py` & `pytest tests/unit/backtest/test_reporting.py tests/unit/backtest/test_reporting_cli.py -v` and verify 100% pass rate.

- [x] 10. Layer 4 — Module exports
  - [x] 10.1 Update `src/backtest/__init__.py` with new public exports
    - Add import: `from src.backtest.reporting import ChartRenderer, ReportGenerator`
    - Add to `__all__`: `"ChartRenderer"`, `"ReportGenerator"`
    - Keep `__all__` alphabetically sorted
    - **Requirement Trace**: Req 8.1 (programmatic API)
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `python -c "from src.backtest import ChartRenderer, ReportGenerator; print('OK')"`
    - **Estimated Complexity**: Low

- [x] 11. Verify Layer 4
  - Ensure all tests pass: `ruff check src/backtest/__init__.py` & `python -c "from src.backtest import __all__; assert __all__ == sorted(__all__)"` and verify no violations.

- [x] 12. Final checkpoint — Full lint and test suite
  - Ensure all tests pass: `ruff check src/backtest/reporting.py src/core/errors.py src/backtest/__init__.py research.py` & `pytest tests/unit/backtest/test_reporting.py tests/unit/backtest/test_reporting_cli.py -v`
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate the 14 universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All logging uses `logging.getLogger(__name__)` with `domain="[SYSTEM.DATA]"` extra field
- `_UNSAFE_PATTERN` is COPIED from `src/data/historical/models.py` (not imported) to avoid circular dependency
- vectorbt and plotly imports are DEFERRED to function scope inside ChartRenderer render methods
- kaleido availability checked once in `ReportGenerator.generate()` via deferred import and passed to `ChartRenderer` as constructor arg
- OHLCV data loaded ONCE per unique (symbol, date_range) and cached in a local dict for report duration
- Pre-computed portfolios bypass re-instantiation entirely (primary path for Feature 3.8 pipeline integration)
- No database writes — read-only consumer of existing schemas (ParquetStore + optionally Strategy Registry)
- Research-path only (invoked from `research.py`). The 100ms computation budget does NOT apply
- No asyncio involvement — fully synchronous execution
- Auto-report hook is non-blocking: sweep success is not conditional on report generation success
- No live integration tests needed — this is a research-only offline feature

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2", "3.1"] },
    { "id": 2, "tasks": ["3.2"] },
    { "id": 3, "tasks": ["3.3", "3.4", "3.5"] },
    { "id": 4, "tasks": ["5.1"] },
    { "id": 5, "tasks": ["5.2"] },
    { "id": 6, "tasks": ["5.3"] },
    { "id": 7, "tasks": ["5.4"] },
    { "id": 8, "tasks": ["5.5"] },
    { "id": 9, "tasks": ["5.6"] },
    { "id": 10, "tasks": ["5.7", "5.8", "5.9", "5.10"] },
    { "id": 11, "tasks": ["8.1", "10.1"] },
    { "id": 12, "tasks": ["8.2", "8.3", "8.4"] }
  ]
}
```

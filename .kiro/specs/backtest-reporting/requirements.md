# Requirements Document — Feature 3.5: Backtest Reporting

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| spec_generation_framework.md | PRIMARY | Build order §9 (Feature 3.5 dependencies: 3.3, 3.4), Backtesting Pipeline §7, Anti-overengineering §6 |
| spec_phase_issues.md | PRIMARY | Issue #19 (vectorbt visualization engine), Issue #16 (Strategy Registry convergence) |
| product_requirements (workspace rule) | PRIMARY | RP-01 (Sensitivity analysis), RP-02 (Markdown report output), RP-03 (Action conclusion), BT-03 (metrics) |
| architecture (workspace rule) | SECONDARY | src/backtest/reporting.py location, module isolation, __all__ exports |
| contracts (workspace rule) | SECONDARY | EvaluationResult models, Strategy Registry schema |
| tech_constraints (workspace rule) | SECONDARY | No print(), structured logging, headless-capable, pathlib paths |
| data_pipeline (workspace rule) | NOT APPLICABLE | No live data feeds involved |
| execution_live (workspace rule) | NOT APPLICABLE | Research-only feature, no order submission |

## Spec Phase Issues Cross-Reference

| Issue # | Relevance | Resolution |
|---|---|---|
| #19 (Visualization Engine) | DIRECT | vectorbt/plotly is the primary chart engine. Headless rendering only — no fig.show(). Charts rendered as static PNG (plotly write_image) and companion interactive HTML (plotly write_html). matplotlib retained as fallback only if plotly unavailable. |
| #16 (Strategy Registry Convergence) | TANGENTIAL | Reporting reads from Registry DB (strategies table + metrics_json). No write path needed. Read-only consumer of existing schema. |
| #10 (Zipline Compatibility) | TANGENTIAL | Reporting consumes metrics from either vectorbt SweepOutput or Zipline evaluation path gracefully. MetricsProfile model is the common interface. |

---

## Introduction

Feature 3.5 generates comprehensive Markdown reports with embedded charts for strategy backtest results. Reports are produced after parameter sweeps and evaluation pipeline runs, giving the operator a complete picture of strategy performance, parameter quality, and an actionable conclusion (Test Further vs Discard). The module lives at `src/backtest/reporting.py` and is invoked from `research.py` both automatically (post-sweep) and on-demand via CLI.

---

## Glossary

- **Report_Generator**: The primary class in `src/backtest/reporting.py` responsible for assembling Markdown report content, rendering charts, and writing output files.
- **Chart_Renderer**: The internal component that renders vectorbt/plotly charts to PNG and HTML files using headless-only rendering (kaleido backend).
- **Action_Conclusion**: The final recommendation section of a report that states "Test Further" or "Discard" with reasoning and actionable next steps (satisfies RP-03).
- **Metrics_Comparison**: A side-by-side display of MetricsCalculator output vs vectorbt pf.stats() output with discrepancy flagging.
- **Discrepancy_Flag**: A visual indicator applied when MetricsCalculator and vectorbt pf.stats() values diverge beyond a configurable tolerance (default 5%).
- **Parameter_Heatmap**: A 2-D grid visualization of a key metric (Sharpe, total return) across the parameter space.
- **IS_OOS_Table**: A tabular comparison of in-sample vs out-of-sample metrics with degradation percentages.
- **SweepOutput**: Pydantic model from vectorbt_screener.py containing sweep metadata and ranked PerformanceProfile results.
- **EvaluationResult**: Pydantic model from evaluation.py containing per-evaluator pass/discard outcomes for a strategy candidate.

---

## Requirements

### Requirement 1: Report Generation from Sweep Results

**User Story:** As a researcher, I want a comprehensive Markdown report generated from parameter sweep results, so that I can review strategy performance without manually inspecting JSON files.

#### Acceptance Criteria

1. WHEN a SweepOutput object is provided, THE Report_Generator SHALL produce a Markdown file containing all standard report sections (header, executive summary, parameter table, metrics comparison, equity curve, drawdown analysis, trade analysis, parameter heatmap, IS vs OOS comparison, action conclusion, appendix).
2. THE Report_Generator SHALL write the Markdown file to `research/reports/{strategy_name}/{symbol}/{timestamp}/report.md` using pathlib.Path for all path construction.
3. WHEN an EvaluationResult is provided alongside a SweepOutput, THE Report_Generator SHALL incorporate evaluation outcomes into the action conclusion section.
4. IF a SweepOutput contains zero results (empty results list), THEN THE Report_Generator SHALL produce a minimal report with header and a note stating no viable candidates were found.
5. BEFORE processing, THE Report_Generator SHALL validate that the SweepOutput object's required fields are present and non-empty: `metadata.strategy_name`, `metadata.symbol`, `metadata.timestamp`, and `metadata.bar_size`. IF any required field is None or an empty string, THEN the Report_Generator SHALL raise a ValueError with a descriptive message identifying the missing field.

---

### Requirement 2: Chart Rendering (Headless)

**User Story:** As a researcher, I want performance charts embedded in my reports, so that I can visually assess strategy equity curves, drawdowns, and parameter sensitivity.

#### Acceptance Criteria

1. THE Chart_Renderer SHALL render all charts using plotly write_image() for PNG output and write_html() for interactive HTML output, with no calls to fig.show() or matplotlib.pyplot.show().
2. WHEN vectorbt is available, THE Chart_Renderer SHALL use vectorbt portfolio plotting methods (pf.plot_cum_returns, pf.plot_drawdowns, pf.plot_underwater, pf.trades.plot, pf.plot_trade_pnl) as the primary chart source.
3. THE Chart_Renderer SHALL save PNG files alongside the Markdown report in the same output directory, using relative paths for Markdown image references.
4. THE Chart_Renderer SHALL save companion interactive HTML files in an `html/` subdirectory of the report output directory.
5. IF plotly or kaleido is unavailable for static image export, THEN THE Chart_Renderer SHALL log a WARNING via the module logger and skip PNG generation while still producing the Markdown report text without embedded images.
6. THE Chart_Renderer SHALL generate the following chart set per top-N candidate: equity curve (cumulative returns), underwater plot (drawdown), and trade entry/exit markers on price.
7. THE Chart_Renderer SHALL generate one parameter heatmap per key metric (Sharpe ratio, total return) across the full parameter grid when 2-parameter strategies are reported.
8. WHEN the parameter grid exceeds 10,000 combinations, THE Chart_Renderer SHALL downsample or bin the heatmap to a maximum resolution of 100×100 cells and log at INFO level that downsampling was applied with the original and reduced dimensions.

---

### Requirement 3: Metrics Comparison Display

**User Story:** As a researcher, I want to see MetricsCalculator results alongside vectorbt pf.stats() values, so that I can verify consistency between our custom metrics and the vectorbt engine.

#### Acceptance Criteria

1. WHEN both MetricsCalculator metrics and vectorbt pf.stats() metrics are available for a candidate, THE Report_Generator SHALL display them in a side-by-side table within the metrics comparison section.
2. THE Report_Generator SHALL compute relative discrepancy as `abs(our_value - vbt_value) / abs(our_value)` for each comparable metric.
3. WHEN relative discrepancy exceeds the configured tolerance (default 5%), THE Report_Generator SHALL append a Discrepancy_Flag marker to the affected metric row.
4. THE Report_Generator SHALL note in the appendix which metrics have no vectorbt equivalent and are therefore not compared.
5. WHEN `our_value` is zero, None, NaN, or Inf for any metric in the discrepancy calculation, THE Report_Generator SHALL display 'N/A' for that metric's discrepancy percentage and log at DEBUG level. THE Report_Generator SHALL NOT raise a ZeroDivisionError, TypeError, or ValueError from non-finite inputs.

---

### Requirement 4: IS vs OOS Comparison Section

**User Story:** As a researcher, I want a clear comparison of in-sample vs out-of-sample performance per candidate, so that I can assess overfitting risk.

#### Acceptance Criteria

1. THE Report_Generator SHALL produce an IS_OOS_Table for each top-N candidate containing: Sharpe, Sortino, max drawdown, Calmar, win rate, profit factor, total return, and num trades.
2. THE Report_Generator SHALL compute degradation percentage as `(IS_value - OOS_value) / abs(IS_value) * 100` for each metric and display it in a dedicated column.
3. WHEN degradation exceeds 35% for Sharpe or max drawdown exceeds 1.5x IS value, THE Report_Generator SHALL highlight the row with a warning indicator in the Markdown output.
4. WHEN `IS_value` is zero, None, NaN, or Inf for any metric in the degradation calculation, THE Report_Generator SHALL display 'N/A' for that metric's degradation percentage and log at DEBUG level. THE Report_Generator SHALL NOT raise a ZeroDivisionError, TypeError, or ValueError from non-finite inputs.

---

### Requirement 5: Action Conclusion (RP-03)

**User Story:** As a researcher, I want a clear recommendation at the end of each report telling me whether to continue testing or discard the strategy, so that I can make informed decisions quickly.

#### Acceptance Criteria

1. THE Report_Generator SHALL produce an action conclusion section containing: verdict ("Test Further" or "Discard"), primary reasoning (which evaluators passed/failed), and actionable next steps.
2. WHEN all evaluators pass AND OOS Sharpe is positive, THE Report_Generator SHALL recommend "Test Further" with suggested next steps (stress testing, sensitivity analysis, live paper trial).
3. WHEN any evaluator triggers discard, THE Report_Generator SHALL recommend "Discard" with the specific evaluator name, the computed value, the threshold, and the discard reason.
4. THE Report_Generator SHALL include a risk summary listing: highest metric degradation %, max drawdown in OOS period, and number of evaluators that failed.

---

### Requirement 6: Parameter Table Section

**User Story:** As a researcher, I want to see all top-N candidates with their parameter values and key metrics in a single table, so that I can quickly compare candidates.

#### Acceptance Criteria

1. THE Report_Generator SHALL produce a parameter table with one row per candidate containing: rank, all parameter name-value pairs, composite score, OOS Sharpe, OOS max drawdown, OOS total return, and OOS win rate.
2. THE Report_Generator SHALL sort the table by composite score (descending), matching the ranking from the SweepOutput.
3. WHEN a candidate has been evaluated (EvaluationResult available), THE Report_Generator SHALL append a "Pass" or "Discard" status badge to the row.

---

### Requirement 7: Report Header and Executive Summary

**User Story:** As a researcher, I want the report to clearly identify what was tested and provide key metrics at a glance, so that I can quickly assess relevance without reading the full report.

#### Acceptance Criteria

1. THE Report_Generator SHALL produce a header section containing: strategy name, symbol, bar size, sec type, data date range (start to end), OOS split ratio, total parameter combinations tested, and report generation timestamp (ISO 8601 UTC).
2. THE Report_Generator SHALL produce an executive summary containing: best candidate rank and parameters, best OOS Sharpe, best OOS max drawdown, number of candidates passing evaluation, number discarded, and the overall action conclusion verdict.

---

### Requirement 8: CLI and Programmatic Invocation

**User Story:** As a researcher, I want to generate reports both automatically after sweeps and on-demand via CLI, so that I can review results at any time.

#### Acceptance Criteria

1. WHEN invoked programmatically with a SweepOutput and optional EvaluationResult, THE Report_Generator SHALL return the output directory path as a pathlib.Path.
2. THE Report_Generator SHALL support a standalone CLI invocation via `research.py report --strategy <name> --symbol <symbol>` that loads the most recent SweepOutput JSON for the specified strategy and symbol.
3. WHEN the `--top-n` flag is provided, THE Report_Generator SHALL limit the report to the specified number of top candidates.
4. IF the specified SweepOutput JSON file does not exist, THEN THE Report_Generator SHALL raise an appropriate error with a message indicating which file was expected and suggesting to run `research.py sweep` first.
5. THE CLI parser SHALL validate `--top-n` as a positive integer ≥ 1, and SHALL validate `--strategy` and `--symbol` arguments against the filesystem safety regex pattern `[/\\<>:"|?*\x00]` before invoking Report_Generator. IF validation fails at the CLI level, THEN the parser SHALL print a user-friendly error message and exit with code 1 without invoking Report_Generator.
6. WHEN the `--top-n` value exceeds the number of available candidates in the SweepOutput, THE Report_Generator SHALL use all available candidates and log a WARNING noting the mismatch between requested and available count.

---

### Requirement 9: Sensitivity Analysis Placeholder

**User Story:** As a researcher, I want the report structure to accommodate future sensitivity analysis results, so that Feature 3.5b can integrate without restructuring the report format.

#### Acceptance Criteria

1. THE Report_Generator SHALL include a "Parameter Sensitivity" section placeholder in every report between the parameter heatmap and IS vs OOS comparison sections.
2. WHEN no sensitivity data is available, THE Report_Generator SHALL render the section with a note: "Sensitivity analysis not yet available. Run `research.py sensitivity --strategy <name>` after Feature 3.5b is implemented."
3. WHEN sensitivity data is provided (future SensitivityResult object), THE Report_Generator SHALL render stability scores and cliff-edge warnings in this section.

---

### Requirement 10: Output Directory Structure and File Organization

**User Story:** As a researcher, I want reports organized by strategy, symbol, and timestamp, so that I can maintain a history of report runs and compare across time.

#### Acceptance Criteria

1. THE Report_Generator SHALL create output directories following the pattern `research/reports/{strategy_name}/{symbol}/{YYYYMMDD_HHMMSS}/` preserving historical reports.
2. THE Report_Generator SHALL write the following files to the output directory: `report.md` (main report), `*.png` (chart images), and `html/*.html` (interactive chart files).
3. THE Report_Generator SHALL use relative paths in Markdown image references (e.g., `![Equity Curve](equity_curve_rank1.png)`) so reports are portable.
4. THE Report_Generator SHALL create parent directories as needed using `Path.mkdir(parents=True, exist_ok=True)`.
5. THE Report_Generator SHALL validate `strategy_name` and `symbol` against the filesystem safety regex pattern `[/\\<>:"|?*\x00]` (matching `_UNSAFE_PATTERN` from `src/data/historical/models.py`) before constructing any file paths. IF validation fails, THEN the Report_Generator SHALL raise a ValueError immediately with a message identifying the offending characters.
6. IF any file write operation fails (PermissionError, OSError, or disk-full condition), THEN THE Report_Generator SHALL raise the exception immediately with full path context included in the error message. Report generation SHALL NOT silently produce partial output with missing files.

---

### Requirement 11: Logging and Error Handling

**User Story:** As a researcher, I want report generation failures to be logged clearly without crashing the research pipeline, so that partial results are still available.

#### Acceptance Criteria

1. THE Report_Generator SHALL use `logging.getLogger(__name__)` with domain extra `{"domain": "[SYSTEM.DATA]"}` for all log output.
2. THE Report_Generator SHALL distinguish between input validation errors (hard fail before any file I/O) and runtime rendering errors (graceful degradation after validation passes).
3. IF input validation fails (invalid SweepOutput, missing required fields, unsanitized paths, invalid types), THEN THE Report_Generator SHALL raise a ValueError or ReportingError immediately with no partial output produced. These are fail-fast errors.
4. IF a runtime rendering failure occurs (plotly timeout, kaleido crash, individual chart rendering error, vectorbt Portfolio re-instantiation failure), THEN THE Report_Generator SHALL log a WARNING with the candidate rank, error details, and `{"domain": "[SYSTEM.DATA]"}`, skip the affected chart or section, and continue generating the remainder of the report.
5. IF the entire report generation fails due to an unrecoverable runtime error after validation has passed, THEN THE Report_Generator SHALL log an ERROR with full context and raise a descriptive exception.
6. THE Report_Generator SHALL not use print() statements for any output.

---

### Requirement 12: Vectorbt Portfolio Re-instantiation for Chart Generation

**User Story:** As a researcher, I want charts generated from actual portfolio simulation data, so that visualizations accurately reflect the backtested equity curves and trade history.

#### Acceptance Criteria

1. WHEN generating charts for a candidate, THE Chart_Renderer SHALL re-instantiate a vectorbt Portfolio object from the candidate's optimized parameters and the stored signal/close data.
2. THE Chart_Renderer SHALL load OHLCV price data from ParquetStore for the strategy's symbol and date range to use as the price series for trade overlay charts.
3. IF vectorbt Portfolio re-instantiation fails (e.g., missing data, import error), THEN THE Chart_Renderer SHALL log a WARNING and produce a text-only metrics table for that candidate instead of charts.
4. THE Report_Generator SHALL load OHLCV price data from ParquetStore exactly once per unique (symbol, date_range) combination and reuse the loaded DataFrame across all candidates in the same report run. Redundant file I/O for the same data is prohibited.
5. THE Chart_Renderer SHALL accept an optional list of pre-computed vectorbt Portfolio objects. WHEN pre-computed portfolios are provided, THE Chart_Renderer SHALL use them directly without re-instantiation. WHEN not provided, THE Chart_Renderer SHALL re-instantiate Portfolio objects from the candidate's parameters and stored signal/close data as the fallback path.
6. IF ParquetStore.read() returns None for the specified symbol and bar size (data not yet downloaded), THEN THE Report_Generator SHALL log a WARNING with message 'OHLCV data not found for {symbol}/{bar_size}. Run: research.py download --symbols {symbol} --bar-size {bar_size} then re-run report generation.' and produce a text-only metrics section for all candidates without charts. THE Report_Generator SHALL NOT attempt to download data or establish a TWS connection.

---

### Requirement 13: Trade Analysis Section

**User Story:** As a researcher, I want detailed trade-level analysis including PnL distribution and win/loss patterns, so that I can assess strategy behavior beyond aggregate metrics.

#### Acceptance Criteria

1. THE Report_Generator SHALL produce a trade analysis section per candidate containing: total trades, winners vs losers count, average win/loss size, best/worst trade, and average trade duration.
2. WHEN vectorbt trade data is available, THE Chart_Renderer SHALL generate a per-trade PnL bar chart (pf.plot_trade_pnl) showing individual trade outcomes.
3. THE Report_Generator SHALL include win/loss streak information: longest winning streak and longest losing streak, computed from the candidate's trade sequence.

---

### Requirement 14: Appendix Section

**User Story:** As a researcher, I want a full data dump in the appendix for audit purposes, so that I can trace back any metric to its source data.

#### Acceptance Criteria

1. THE Report_Generator SHALL produce an appendix containing: full MetricsProfile dump (all fields) for each candidate in both IS and OOS periods.
2. THE Report_Generator SHALL include in the appendix: the configuration used (OOS split ratio, slippage, commission model, evaluation thresholds).
3. WHEN Discrepancy_Flags were raised in the metrics comparison, THE Report_Generator SHALL include a discrepancy notes subsection in the appendix explaining which metrics diverged and by how much.

---

## Non-Functional Requirements

### NFR-1: Performance Observability

THE Report_Generator SHALL log elapsed wall-clock time at INFO level for each major phase: input validation, portfolio re-instantiation, chart rendering (aggregate), Markdown assembly, and file I/O. Each log entry SHALL include the `[SYSTEM.DATA]` domain tag.


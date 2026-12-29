# Requirements Document

## Introduction

Feature 3.7: Ad-Hoc Strategy Builder & Single-Pass Backtest. Provides a declarative YAML-based approach for running single-pass backtests without writing a Python strategy class. Module: `src/backtest/adhoc_builder.py`. Entry point: `research.py backtest`.

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| spec_generation_framework.md | PRIMARY | Build order §9 (Feature 3.7 deps: 1.3, 3.1, 2.2), Anti-overengineering §6, Three-file spec §3 |
| tech_constraints.md | PRIMARY | Import security §3 (no eval/exec in YAML parsing), Numeric precision float64 for signal layer §1, Test coverage §5, Headless §7 |
| product_requirements.md | PRIMARY | ParameterSpace (BT-02), Metrics (BT-03), Strategy Registry (SV-01–SV-05), Validation Gate (VG-01–VG-05) |
| contracts.md | PRIMARY | DataFrame-to-Array boundary §3, OOP §1, Determinism §7, Pydantic boundaries §5, Signal Contract §4 |
| architecture.md | PRIMARY | Module responsibilities §3, Cross-contamination prevention §4, Entry point isolation §1, DB isolation §6 |
| data_pipeline.md | SECONDARY | Canonical DataFrame schema §5, Parquet filename convention |
| execution_live.md | NOT APPLICABLE | Feature 3.7 is research-side only; no live orders |
| position_sizing_evaluation.md | SECONDARY | Registry DB convergence — adhoc results in separate table |
| spec_phase_issues.md | PRIMARY | Issue #22 (direct target), #19 (vectorbt viz), #10 (Zipline N/A), #16 (separate table) |

---

## Spec Phase Issues Cross-Reference

| Issue # | Relevance | Resolution |
|---|---|---|
| #22 | DIRECT TARGET | This feature IS issue #22. All pre-decided architecture from that issue is binding: single module `adhoc_builder.py`, reuses VectorbtAdapter/ParameterSpace/MetricsCalculator, YAML Option B (friendly scalars), standalone orchestrator class, optional strategy generation, separate `adhoc_backtest_results` table, CLI `research.py backtest`. |
| #19 | Relevant | Vectorbt native charts used for visualization output (equity curve, drawdown, trade markers). Static HTML via plotly `write_html()`. Headless only — no `fig.show()`. |
| #10 | NOT relevant | Ad-hoc builder uses VectorbtAdapter exclusively. No Zipline dependency. |
| #16 | Relevant | Results stored in SEPARATE `adhoc_backtest_results` table in `strategy_registry.sqlite`. Not merged with `strategies` or `stress_test_results`. |
| #11 | Resolved via existing infrastructure | Indicators referenced by `func` name in `src/indicators/core.py` via `IndicatorDef` path. No `_atr()` helper needed — uses the indicator library directly. |
| #25 | Noted | Ad-hoc runs set `source="adhoc"` if/when promoted to the registry (deferred to Feature 3.8 schema extension). For now, promotion generates a .py file without registry interaction. |

---

## Glossary

- **AdhocBacktestError**: Domain-specific exception in `src/core/errors.py` raised for all ad-hoc backtest validation, configuration, and execution failures. Follows the project's structured exception hierarchy.
- **AdhocBacktestRunner**: The orchestrator class in `src/backtest/adhoc_builder.py` that parses YAML config, constructs a single-combination ParameterSpace, executes via VectorbtAdapter, computes metrics, stores results, and generates visualizations.
- **Adhoc_Config**: A YAML file defining a declarative strategy (indicators, parameters as scalars, entry/exit rules, optional metadata) without requiring a Python strategy class.
- **ParquetStore**: The historical data storage layer at `src/data/historical/parquet_store.py` providing OHLCV DataFrames.
- **VectorbtAdapter**: The vectorized simulation engine at `src/backtest/vectorbt_screener.py` that executes signal rules against price data.
- **ParameterSpace**: The declarative model from `src/backtest/parameter_sweep.py` defining indicators, signal rules, and parameter ranges.
- **MetricsCalculator**: The metrics computation engine at `src/backtest/metrics.py` producing institutional-grade performance metrics.
- **Strategy_Label**: A human-readable identifier for an ad-hoc strategy run, either user-specified in YAML or auto-generated from the config pattern.
- **Config_Hash**: A SHA-256 hash of the normalized YAML config content, used to identify duplicate runs.
- **Scalar_Conversion**: The internal transformation from user-friendly scalar parameter values (e.g., `fast_period: 10`) to single-value `ParamRange(start=10, stop=10, step=0)` objects.

---

## Requirements

### Requirement 1: YAML Configuration Parsing and Validation

**User Story:** As a researcher, I want to define a strategy idea in a simple YAML file with scalar parameter values, so that I can quickly test trading hypotheses without writing Python code.

#### Acceptance Criteria

1. WHEN a valid YAML config file path is provided, THE AdhocBacktestRunner SHALL parse the file into a validated internal configuration model.
2. THE AdhocBacktestRunner SHALL validate all YAML fields against a Pydantic schema before execution begins.
3. WHEN a YAML file contains a `strategy_label` field, THE AdhocBacktestRunner SHALL use the provided label as the run identifier.
4. WHEN a YAML file omits the `strategy_label` field, THE AdhocBacktestRunner SHALL auto-generate a label from the pattern `{primary_indicators}_{active_filters}` (e.g., `sma_crossover_rsi_filter`).
5. IF the YAML file is malformed or fails schema validation, THEN THE AdhocBacktestRunner SHALL raise a descriptive error identifying the failing field and expected format.
6. IF the YAML file references an indicator `func` name that does not exist in `src/indicators/core.py`, THEN THE AdhocBacktestRunner SHALL raise an error identifying the unknown indicator.
7. THE AdhocBacktestRunner SHALL support both long-only and long-short strategy definitions via optional `short_entry_rule` and `short_exit_rule` fields in the YAML.
8. WHEN CLI arguments (`--symbols`, `--bar-size`, `--start`, `--end`) are provided alongside YAML values, THE AdhocBacktestRunner SHALL use CLI arguments as overrides, taking precedence over YAML-specified values.
9. IF the YAML file contains unsafe YAML tags (e.g., `!!python/object`, `!!python/module`), THEN THE AdhocBacktestRunner SHALL raise an `AdhocBacktestError` with message 'YAML contains unsafe tags — execution rejected' rather than propagating a raw `yaml.constructor.ConstructorError`.
10. THE indicator lookup SHALL use `getattr(src.indicators.core, func_name, None)` exclusively. NEVER `eval()`, `exec()`, `importlib.import_module()`, or any dynamic code execution mechanism.
11. THE Pydantic schema SHALL use `model_config = {'extra': 'forbid'}` to reject unknown/misspelled YAML fields immediately. This catches typos at parse time rather than silently ignoring them.
12. THE AdhocBacktestRunner SHALL validate the `sec_type` value against the set `{'STK', 'FUT', 'OPT', 'CASH'}`. IF an invalid sec_type is provided, THEN raise an `AdhocBacktestError` listing valid options.
13. THE Pydantic schema for `AdhocIndicatorDef` SHALL validate `secondary_inputs` dict values against the pattern `^[a-z_][a-z0-9_]*$`, consistent with all other string fields in the model.

---

### Requirement 2: Scalar-to-ParameterSpace Conversion

**User Story:** As a researcher, I want to write parameters as plain scalars (e.g., `fast_period: 10`) instead of range objects, so that the YAML is readable and concise for single-combination testing.

#### Acceptance Criteria

1. WHEN the YAML config contains scalar parameter values, THE AdhocBacktestRunner SHALL convert each scalar `v` into a `ParamRange(start=v, stop=v, step=0)` producing exactly one value.
2. THE AdhocBacktestRunner SHALL construct a valid `ParameterSpace` object from the converted parameters, indicator definitions, and signal rules.
3. THE resulting ParameterSpace SHALL have a grid cardinality of exactly 1 (single combination).
4. FOR ALL valid scalar parameter sets, converting to ParameterSpace then extracting the single grid combination SHALL produce a dict identical to the original scalar values (round-trip property).
5. IF a parameter is referenced as `param_key` in any `IndicatorDef` (used as indicator period) OR as `bar_count_param` in a `TimeInBars` rule (used as bar count), THE AdhocBacktestRunner SHALL validate that its scalar value is a positive integer (≥ 1). Non-period parameters (those referenced only in `threshold_param`) MAY be any finite float.
6. THE Pydantic schema SHALL reject `NaN`, `Infinity`, `-Infinity`, and `null` (None) values for ALL parameter scalars. Only finite numeric values (`int` or `float` where `math.isfinite(v)` is True) are accepted.

---

### Requirement 3: Single-Pass Backtest Execution

**User Story:** As a researcher, I want to run a single-pass backtest with fixed parameters against specified historical data, so that I can immediately see how my strategy idea performs.

#### Acceptance Criteria

1. THE AdhocBacktestRunner SHALL load OHLCV data from ParquetStore for the specified symbol, sec_type, bar_size, and date range.
2. THE AdhocBacktestRunner SHALL pass the constructed ParameterSpace to `VectorbtAdapter.execute_vectorized()` for signal generation and portfolio simulation.
3. THE AdhocBacktestRunner SHALL compute full institutional metrics via `MetricsCalculator.compute_all()` on the simulation results.
4. WHEN `--oos-split` flag is NOT provided (default), THE AdhocBacktestRunner SHALL use the full date range as the simulation window with no IS/OOS split.
5. WHERE the `--oos-split` flag is enabled, THE AdhocBacktestRunner SHALL apply a temporal IS/OOS split using the configured `backtest.oos_split_ratio` (default: 0.3) and report metrics for both segments.
6. IF the requested date range extends beyond the available data in ParquetStore (even partially), THEN THE AdhocBacktestRunner SHALL raise an `AdhocBacktestError` with: the requested start/end dates, the actual available start/end dates, and the exact `research.py download` command to fetch the missing data. The system SHALL NOT silently narrow the date range or proceed with partial data.
7. IF the available data is shorter than the minimum warmup period required by the indicators, THEN THE AdhocBacktestRunner SHALL raise an error specifying the minimum bar count needed.

---

### Requirement 4: Results Storage in Registry Database

**User Story:** As a researcher, I want my ad-hoc backtest results persisted in the strategy registry database, so that I can review past experiments and compare outcomes over time.

#### Acceptance Criteria

1. WHEN a backtest completes successfully, THE AdhocBacktestRunner SHALL insert a result row into the `adhoc_backtest_results` table in `strategy_registry.sqlite`.
2. THE result row SHALL include: config_hash (SHA-256 of normalized YAML), strategy_label, parameters_json, symbol, sec_type, bar_size, start_date, end_date, metrics_json (full MetricsProfile), total_return, sharpe, max_drawdown, num_trades, created_at (ISO 8601 UTC), and optional notes.
3. THE AdhocBacktestRunner SHALL compute the config_hash deterministically from the normalized (sorted keys, stripped whitespace) YAML content, ensuring identical configs produce identical hashes.
4. THE AdhocBacktestRunner SHALL create the `adhoc_backtest_results` table if it does not already exist (schema per pre-decided design).
5. THE AdhocBacktestRunner SHALL NOT write to the `strategies` table or `stress_test_results` table.
6. THE `notes` field SHALL be stored via parameterized SQL (`?` placeholder). Notes exceeding 500 characters SHALL be truncated to 500 characters with a log WARNING.

---

### Requirement 5: Visualization Output

**User Story:** As a researcher, I want equity curves, trade markers, and drawdown plots generated automatically after each backtest, so that I can visually assess strategy behavior without manual plotting.

#### Acceptance Criteria

1. WHEN a backtest completes successfully, THE AdhocBacktestRunner SHALL generate three default charts: equity curve, trade markers on price chart, and drawdown underwater plot.
2. THE AdhocBacktestRunner SHALL save charts as static HTML files to the output path: `research/adhoc/{strategy_label}/{symbol}/{bar_size_sanitized}/`.
3. THE AdhocBacktestRunner SHALL sanitize the bar_size component in file paths by lowercasing and replacing spaces with underscores (e.g., `"5 mins"` → `5_mins`).
4. THE AdhocBacktestRunner SHALL use vectorbt's native plotting capabilities (plotly backend) for chart generation.
5. THE AdhocBacktestRunner SHALL operate in headless mode only — no `fig.show()` calls, no interactive display.
6. IF chart generation fails due to a software error (e.g., plotly rendering exception, missing dependency), THEN THE AdhocBacktestRunner SHALL log the full error at WARNING level and continue execution without charts, still persisting metrics to the database. Chart generation SHALL NOT be skipped or interrupted due to elapsed time.

---

### Requirement 6: CLI Integration with research.py

**User Story:** As a researcher, I want a `research.py backtest` CLI subcommand that accepts my YAML config and data parameters, so that I can run ad-hoc backtests from the terminal.

#### Acceptance Criteria

1. THE research.py CLI SHALL expose a `backtest` subcommand with the following arguments: `--config` (required, path to YAML file), `--symbols` (optional, comma-separated), `--bar-size` (optional), `--start` (optional, YYYYMMDD), `--end` (optional, YYYYMMDD), `--sec-type` (optional, default STK), `--oos-split` (optional flag), `--notes` (optional text annotation).
2. WHEN `--symbols` is not provided on CLI and not present in the YAML, THE CLI SHALL raise an error requiring at least one symbol.
3. THE CLI SHALL validate that the `--config` path exists, is a regular file (not directory or symlink to outside), and has a `.yaml` or `.yml` extension.
4. WHEN execution completes, THE CLI SHALL print a summary table of key metrics (total_return, sharpe, max_drawdown, num_trades, win_rate, profit_factor) to stdout.
5. WHEN execution completes, THE CLI SHALL print the output directory path where charts were saved.
6. IF execution fails, THEN THE CLI SHALL print the error message to stderr and exit with code 1.
7. THE CLI `--notes` argument SHALL be truncated to 500 characters if longer, with a WARNING printed to stderr.

---

### Requirement 7: Optional Strategy File Generation (Promotion)

**User Story:** As a researcher, I want to promote a successful ad-hoc idea into a full BaseStrategy subclass file, so that I can run a proper parameter sweep on it without manually writing boilerplate.

#### Acceptance Criteria

1. WHEN the `--promote` flag is passed to the CLI, THE AdhocBacktestRunner SHALL generate a Python file containing a complete `BaseStrategy` subclass.
2. THE generated strategy file SHALL be placed at `src/strategy/implementations/{strategy_label}.py`.
3. THE generated strategy file SHALL contain a `parameter_space` class attribute with `ParamRange` values derived from the ad-hoc scalars using ±20% perturbation (e.g., scalar `10` → `ParamRange(start=8, stop=12, step=1)`).
4. THE generated strategy file SHALL include all indicator definitions, entry/exit rules, and parameter references from the original YAML config.
5. THE generated strategy file SHALL be immediately runnable via `research.py sweep --strategy {strategy_label}`.
6. THE generated strategy file SHALL pass the Validation Gate (`VG-01` through `VG-04`) without modification.
7. IF a file already exists at the target path, THEN THE AdhocBacktestRunner SHALL raise an error and NOT overwrite the existing file.
8. THE generated file SHALL include a header comment noting it was auto-generated from an ad-hoc config with the config_hash and generation timestamp.
9. THE promotion code generator SHALL validate ALL string values interpolated into generated Python source (indicator `func` names, `output_name`, `indicator_a`, `indicator_b`, `param_key`, `threshold_param`, `bar_count_param`) against the pattern `^[a-z_][a-z0-9_]*$`. Any value failing this pattern SHALL raise an `AdhocBacktestError` identifying the unsafe value.
10. THE promotion code generator SHALL NEVER use string formatting (`f-strings`, `.format()`, `%`) to construct executable Python code from YAML-sourced strings without prior pattern validation per criterion 9.
11. WHEN `--promote` generates a strategy file, THE AdhocBacktestRunner SHALL automatically run `validate_strategy()` from `src/strategy/validation_gate.py` on the generated file. IF validation fails, THE system SHALL delete the generated file and raise an `AdhocBacktestError` with the full violation list.

---

### Requirement 8: Auto-Label Generation

**User Story:** As a researcher, I want meaningful auto-generated labels when I don't specify one, so that I can identify past runs by their strategy pattern.

#### Acceptance Criteria

1. WHEN no `strategy_label` is provided in the YAML, THE AdhocBacktestRunner SHALL generate a label from the configuration content.
2. THE auto-generated label SHALL follow the pattern: `{primary_indicator_funcs}_{filter_indicators}` where primary indicators are those referenced in entry/exit rules and filters are any additional indicators not in the primary rules.
3. THE auto-generated label SHALL use only lowercase alphanumeric characters and underscores.
4. THE auto-generated label SHALL be truncated to a maximum of 64 characters.
5. IF the auto-generated label would be empty or invalid, THE AdhocBacktestRunner SHALL fall back to `adhoc_{YYYYMMDD_HHMMSS}` using the current UTC timestamp.

---

### Requirement 9: Path Sanitation for Cross-Platform Safety

**User Story:** As an operator running on both Windows and Linux VPS, I want output paths to be safe on both platforms, so that results are accessible regardless of deployment environment.

#### Acceptance Criteria

1. THE AdhocBacktestRunner SHALL construct all file paths using `pathlib.Path`.
2. THE AdhocBacktestRunner SHALL sanitize bar_size values in paths by lowercasing and replacing spaces with underscores.
3. THE AdhocBacktestRunner SHALL sanitize strategy_label values in paths by removing or replacing characters unsafe for filesystem use (keeping only `[a-z0-9_]`).
4. THE AdhocBacktestRunner SHALL create output directories recursively if they do not exist.
5. THE AdhocBacktestRunner SHALL NOT use hardcoded path separators (`/` or `\`).
6. IF path sanitation of `strategy_label` produces an empty string or a string starting with an underscore, THE AdhocBacktestRunner SHALL prepend `adhoc_` to the sanitized label to prevent hidden files or empty path components.

---

### Requirement 10: Error Handling and Reporting

**User Story:** As a researcher, I want clear, actionable error messages when something goes wrong, so that I can fix configuration issues and re-run quickly.

#### Acceptance Criteria

1. IF the YAML config file does not exist at the specified path, THEN THE AdhocBacktestRunner SHALL raise `FileNotFoundError` with the attempted path.
2. IF the YAML contains invalid syntax (not parseable), THEN THE AdhocBacktestRunner SHALL raise an error identifying the line/position of the syntax error.
3. IF a required field is missing from the YAML (indicators, entry_rule, exit_rule, parameters), THEN THE AdhocBacktestRunner SHALL raise a validation error listing all missing fields.
4. IF a parameter referenced in signal rules does not exist in the parameters dict, THEN THE AdhocBacktestRunner SHALL raise an error identifying the dangling reference.
5. IF VectorbtAdapter execution produces zero trades, THE AdhocBacktestRunner SHALL log a WARNING, still persist results (with num_trades=0), and note "zero trades" in the output summary.
6. IF an unexpected exception occurs during execution, THEN THE AdhocBacktestRunner SHALL log the full traceback at ERROR level with `[SYSTEM.DATA]` domain tag and re-raise.
7. THE AdhocBacktestRunner SHALL validate that all `indicator_a`/`indicator_b` references in signal rules correspond to defined `output_name` values in the indicators list.

---

### Requirement 11: Multi-Symbol Support

**User Story:** As a researcher, I want to run my ad-hoc strategy against multiple symbols in a single invocation, so that I can quickly assess cross-asset applicability.

#### Acceptance Criteria

1. WHEN multiple symbols are specified (CLI or YAML), THE AdhocBacktestRunner SHALL execute the backtest independently for each symbol.
2. THE AdhocBacktestRunner SHALL store a separate result row in `adhoc_backtest_results` for each symbol.
3. THE AdhocBacktestRunner SHALL generate a separate visualization output directory per symbol.
4. IF one symbol fails (e.g., no data available), THE AdhocBacktestRunner SHALL log a WARNING for that symbol and continue processing remaining symbols.
5. WHEN all symbols complete, THE CLI SHALL print a consolidated summary table showing key metrics per symbol.

---

## Non-Functional Requirements

### NFR-1: Performance

1. THE AdhocBacktestRunner SHALL complete a single-symbol backtest (1 year of 5-min bars, ~20,000 bars) within 10 seconds on commodity hardware.
2. THE AdhocBacktestRunner SHALL use numpy float64 arrays for all indicator computation and signal generation (signal layer precision).
3. THE AdhocBacktestRunner SHALL NOT load data beyond the requested date range into memory.

### NFR-2: Security

1. THE AdhocBacktestRunner SHALL parse YAML using `yaml.safe_load()` exclusively — no `yaml.load()` with untrusted input.
2. THE AdhocBacktestRunner SHALL NOT use `eval()`, `exec()`, or `compile()` on any content from the YAML config.
3. THE AdhocBacktestRunner SHALL validate all string inputs from YAML against expected patterns before use (no path traversal, no SQL injection in notes field).

### NFR-3: Reliability

1. THE AdhocBacktestRunner SHALL handle SQLite write failures gracefully — log ERROR and still output metrics to stdout/charts.
2. THE AdhocBacktestRunner SHALL use atomic file writes for chart output (write to temp file, then rename).
3. THE AdhocBacktestRunner SHALL be idempotent — running the same config twice produces a new result row (no upsert, no duplicate prevention by hash).

### NFR-4: Maintainability

1. THE AdhocBacktestRunner SHALL have no imports from `src/live/`, `src/dashboard/`, or `src/notifications/`.
2. THE AdhocBacktestRunner SHALL use structured logging via `logging.getLogger(__name__)` with `[SYSTEM.DATA]` domain tag.
3. THE module SHALL define `__all__` exporting only the public API.

### NFR-5: Testability

1. All core logic (scalar conversion, label generation, path sanitation, config validation) SHALL be testable as pure functions without filesystem or database access.
2. THE AdhocBacktestRunner constructor SHALL accept injected dependencies (SystemConfig, ParquetStore, db_path) for test isolation. VectorbtAdapter and MetricsCalculator are constructed internally from SystemConfig — testable via config fixtures.

### NFR-6: No Artificial Time Limits

1. THE AdhocBacktestRunner SHALL NOT impose any timeout, deadline, or time-budget constraint on backtest execution, metric computation, or chart generation.
2. THE research pipeline SHALL run to completion regardless of elapsed wall-clock time — there is no maximum execution duration.
3. No component (VectorbtAdapter, MetricsCalculator, chart renderer) SHALL be wrapped in `asyncio.wait_for()`, `signal.alarm()`, or any timer-based interruption mechanism in the research execution path.
4. IF chart generation takes longer than expected, THE system SHALL wait for completion — never skip or abort chart rendering due to elapsed time.

---

### Requirement 12: Domain-Specific Exception Type

**User Story:** As a developer integrating the ad-hoc builder into the research pipeline, I want a dedicated exception type so that I can distinguish ad-hoc builder failures from other system errors programmatically.

#### Acceptance Criteria

1. THE module SHALL define `AdhocBacktestError` in `src/core/errors.py` following the same pattern as `StressTestError` and `SweepConfigurationError`.
2. ALL validation failures, configuration errors, and data availability errors raised by `AdhocBacktestRunner` SHALL use `AdhocBacktestError` (not generic `ValueError` or `RuntimeError`).
3. THE exception SHALL include a `message: str` attribute with a human-readable description of the failure.
4. THE exception SHALL be importable via `from src.core.errors import AdhocBacktestError`.

---

## Edge Cases & Failure Modes

| # | Scenario | Expected Behavior |
|---|---|---|
| E-1 | YAML contains parameter value of 0 (e.g., `threshold: 0.0`) | Convert to `ParamRange(start=0.0, stop=0.0, step=0)` — valid single-value range |
| E-2 | YAML contains negative parameter values (e.g., `z_score_threshold: -2.0`) | Accepted — ParamRange allows negative start/stop when step=0 |
| E-3 | Requested date range extends beyond available data | Fail-fast: raise `AdhocBacktestError` listing the requested range, available range, and the exact `research.py download` command needed to fill the gap. NEVER silently narrow the date range. |
| E-4 | YAML references `short_entry_rule` but omits `short_exit_rule` (or vice versa) | Validation error — short rules must be both present or both absent |
| E-5 | Multiple runs with identical config on same symbol | Each produces a separate row (created_at differs); no deduplication |
| E-6 | Symbols list contains duplicates (e.g., `AAPL,AAPL`) | Deduplicate to unique symbols; log INFO noting dedup |
| E-7 | Strategy label contains special characters (e.g., `my strategy (v2)!`) | Sanitize to `my_strategy_v2` for paths; original stored in DB |
| E-8 | Bar size not in `VALID_BAR_SIZES` | Validation error before execution |
| E-9 | YAML indicators list is empty | Validation error — at least one indicator required |
| E-10 | Generated strategy file would exceed the 64-char filename limit | Truncate filename; full label preserved in the file's docstring |
| E-11 | Promotion with ±20% perturbation on value 0 | Use absolute step of 1 when scalar is 0 (range: -1 to 1 with step=1) |
| E-12 | IS/OOS split produces OOS segment with fewer bars than min_warmup_bars | Error: insufficient data for OOS evaluation; suggest wider date range |
| E-13 | YAML has extra unknown fields not in schema | Validation error: `extra = 'forbid'` rejects unknown fields immediately, catching typos. Future schema additions are made to the Pydantic model itself (not discovered at runtime), so past YAML files remain valid as long as they don't contain newly-required fields without defaults. |
| E-14 | Parameter scalar is NaN, Infinity, or None | Validation error: non-finite values rejected before execution |
| E-15 | Indicator func name contains semicolons or special chars (e.g., `sma; import os`) | Validation error: func must match `^[a-z_][a-z0-9_]*$` |
| E-16 | sec_type is invalid (e.g., `BOND`, `CRYPTO`) | Validation error listing valid options |
| E-17 | YAML contains `!!python/object` unsafe tags | Security error: unsafe tags rejected |
| E-18 | Sanitized strategy_label is empty or starts with underscore | Prepend `adhoc_` to produce valid path component |
| E-19 | Promoted file fails validation gate | Generated .py deleted, error with violation details returned |

---

## Acceptance Criteria (Binary Pass/Fail)

| # | Criterion | Pass Condition |
|---|---|---|
| AC-1 | YAML round-trip | A valid YAML config can be parsed, converted to ParameterSpace, grid extracted, and the single combination matches the original scalar values exactly. |
| AC-2 | Single-pass execution | `research.py backtest --config <valid.yaml> --symbols AAPL --bar-size "5 mins" --start 20220101 --end 20231231` completes without error, prints metrics summary, and produces chart files. |
| AC-3 | Results persistence | After a successful run, `SELECT * FROM adhoc_backtest_results WHERE config_hash=<hash>` returns exactly one row with non-null metrics_json. |
| AC-4 | CLI override | CLI `--symbols` overrides YAML `symbols` field; CLI `--bar-size` overrides YAML `bar_size` field. |
| AC-5 | IS/OOS split | With `--oos-split`, output includes both IS and OOS metric sections; without it, only full-range metrics are reported. |
| AC-6 | Strategy promotion | `--promote` generates a valid .py file that passes `research.py sweep --strategy <label>` without modification. |
| AC-7 | Auto-label | A YAML without `strategy_label` produces a deterministic label derived from indicator function names. |
| AC-8 | Cross-platform paths | Output paths use `pathlib.Path` with sanitized bar_size; tests pass on both Windows and Linux path conventions. |
| AC-9 | Error on invalid YAML | Malformed YAML produces a clear error message and exit code 1; no partial results written to DB. |
| AC-10 | Multi-symbol | Running with `--symbols AAPL,MSFT` produces separate result rows and separate chart directories for each symbol. |
| AC-11 | Zero-trade handling | A config that produces zero trades still completes, persists results with num_trades=0, and logs a WARNING. |
| AC-12 | Headless charts | Chart files are valid HTML; no matplotlib/plotly GUI windows are opened during generation. |
| AC-13 | No cross-contamination | `import src.backtest.adhoc_builder` does NOT transitively import from `src/live/`, `src/dashboard/`, or `src/notifications/`. |
| AC-14 | Config hash determinism | The same YAML content (regardless of key ordering) always produces the same config_hash. |
| AC-15 | Validation Gate compliance | A promoted strategy file passes VG-01 through VG-04 without manual edits. |
| AC-16 | Unsafe YAML tag rejection | A YAML file containing `!!python/object:os.system ['echo pwned']` produces `AdhocBacktestError` with security message and exit code 1. |
| AC-17 | Code injection prevention | A YAML with `func: 'sma; import os'` in indicators fails validation before any backtest execution begins. |
| AC-18 | Non-finite parameter rejection | A YAML with `fast_period: NaN` or `threshold: Infinity` fails Pydantic validation with descriptive error. |
| AC-19 | sec_type validation | `--sec-type INVALID` produces an error listing valid options (STK, FUT, OPT, CASH). |
| AC-20 | Strict YAML schema | A YAML with `stratgy_label: test` (typo) fails validation immediately, identifying the unknown field. |
| AC-21 | Data availability fail-fast | Requesting date range 20200101-20241231 when only 20220101-20231231 exists raises `AdhocBacktestError` with download command. |
| AC-22 | Promotion validation gate | `--promote` with a config that would generate an invalid strategy file (e.g., missing timeframe) raises error and no .py file is left on disk. |

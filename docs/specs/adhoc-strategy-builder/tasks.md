# Implementation Plan: Ad-Hoc Strategy Builder & Single-Pass Backtest (Feature 3.7)

## Overview

Leaf-first implementation of the ad-hoc strategy builder and single-pass backtest feature. Layer 0 contains pure-leaf modules with no internal dependencies (error class, empty test file); Layer 1 builds Pydantic data models and pure helper functions with property-based tests; Layer 2 implements the core `AdhocBacktestRunner` logic (data validation, execution, chart generation, persistence); Layer 3 provides CLI integration, strategy promotion, and public exports. Property-based tests (Hypothesis) validate the 14 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Leaf modules (no internal dependencies)
  - [x] 1.1 Add `AdhocBacktestError` to `src/core/errors.py`
    - Add `AdhocBacktestError(Exception)` with `message: str` field and `__init__(self, message: str)` constructor following the same pattern as `StressTestError` and `SweepConfigurationError`
    - Update `__all__` list to include the new exception (maintain alphabetical order)
    - **Requirement Trace**: Req 12.1, 12.2, 12.3, 12.4
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Create empty test file `tests/unit/backtest/test_adhoc_builder.py`
    - Empty test module to establish test infrastructure for ad-hoc builder
    - Add module docstring: `"""Unit and property tests for ad-hoc strategy builder (Feature 3.7)."""`
    - **Requirement Trace**: N/A (test infrastructure)
    - **Files Modified**: `tests/unit/backtest/test_adhoc_builder.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_adhoc_builder"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all tests pass: `ruff check src/core/errors.py` and verify zero violations.

- [x] 3. Layer 1 — Pydantic data models and pure helper functions
  - [x] 3.1 Implement `AdhocIndicatorDef` model in `src/backtest/adhoc_builder.py`
    - Create `src/backtest/adhoc_builder.py` module with module docstring
    - Import dependencies: `re`, `math`, `hashlib`, `json`, `pathlib.Path`, `datetime`, `logging`, `yaml`, Pydantic `BaseModel`/`Field`/`field_validator`/`model_validator`, `AdhocBacktestError` from `src/core/errors`
    - Implement `AdhocIndicatorDef(BaseModel)` with `model_config = {"frozen": True, "extra": "forbid"}`: `func: str` (pattern `^[a-z_][a-z0-9_]*$`), `input_col: str` (same pattern), `param_key: str` (default `""`, pattern `^[a-z_][a-z0-9_]*$|^$`), `output_name: str` (same pattern), `secondary_inputs: dict[str, str] = Field(default_factory=dict)`
    - Add `@field_validator('secondary_inputs')` validating each dict value against `^[a-z_][a-z0-9_]*$` — raise `ValueError` if any value fails the pattern
    - **Requirement Trace**: Req 1.2, 1.6, 1.10, 1.13, NFR-2.2
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement `AdhocConfig` model in `src/backtest/adhoc_builder.py`
    - Implement `AdhocConfig(BaseModel)` with `model_config = {"frozen": True, "extra": "forbid"}`: `strategy_label: str | None = None`, `symbols: list[str] | None = None`, `bar_size: str | None = None`, `sec_type: str = "STK"`, `start_date: str | None = None`, `end_date: str | None = None`, `parameters: dict[str, float]`, `indicators: list[AdhocIndicatorDef] = Field(min_length=1)`, `entry_rule`, `exit_rule`, `short_entry_rule: ... | None = None`, `short_exit_rule: ... | None = None`
    - Add `@field_validator("parameters")` — `_validate_finite_params`: reject NaN, Infinity, -Infinity via `math.isfinite()`
    - Add `@field_validator("sec_type")` — `_validate_sec_type`: reject values not in `{'STK', 'FUT', 'OPT', 'CASH'}`
    - Add `@model_validator(mode="after")` — `_validate_short_rules_paired`: ensure short rules are both present or both absent
    - **Requirement Trace**: Req 1.2, 1.7, 1.11, 1.12, 2.6, NFR-2.3
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: Medium

  - [x] 3.3 Implement `AdhocBacktestResult` model in `src/backtest/adhoc_builder.py`
    - Implement `AdhocBacktestResult(BaseModel)` with `model_config = {"frozen": True}`: `strategy_label: str`, `symbol: str`, `sec_type: str`, `bar_size: str`, `start_date: str`, `end_date: str`, `config_hash: str`, `parameters: dict[str, float]`, `metrics: dict[str, float | None]`, `total_return: float | None`, `sharpe: float | None`, `max_drawdown: float | None`, `num_trades: int`, `chart_dir: Path | None`, `oos_metrics: dict[str, float | None] | None = None`
    - **Requirement Trace**: Req 4.1, 4.2, 3.3
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: Low

  - [x] 3.4 Implement pure helper functions in `src/backtest/adhoc_builder.py`
    - Implement `sanitize_path_component(value: str) -> str` — keeps only `[a-z0-9_]`, prepends `adhoc_` if empty or starts with underscore
    - Implement `sanitize_bar_size_for_path(bar_size: str) -> str` — lowercase, spaces → underscores
    - Implement `generate_strategy_label(config: AdhocConfig) -> str` — pattern `{primary_indicators}_{filter_indicators}`, truncate to 64 chars, fallback to `adhoc_{YYYYMMDD_HHMMSS}`
    - Implement `compute_config_hash(config: AdhocConfig) -> str` — deterministic SHA-256 hash with recursive key sorting and whitespace stripping
    - Implement `scalars_to_parameter_space(config: AdhocConfig) -> ParameterSpace` — each scalar `v` → `ParamRange(start=v, stop=v, step=0)`, validate period params (`param_key` references) AND bar count params (`bar_count_param` references in TimeInBars rules) are positive integers ≥ 1
    - Implement `parse_adhoc_yaml(yaml_path: Path) -> AdhocConfig` — `yaml.safe_load()` only, pre-scan for `!!python/` tags, validate via Pydantic, wrap errors in `AdhocBacktestError`
    - **Requirement Trace**: Req 1.1, 1.5, 1.9, 2.1, 2.2, 2.3, 2.4, 2.5, 4.3, 8.1, 8.2, 8.3, 8.4, 8.5, 9.2, 9.3, 9.6, NFR-2.1
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Tasks 3.2, 3.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: High

  - [x]* 3.5 Write property tests for Properties 1–10
    - **Property 1: Scalar-to-ParameterSpace round-trip** — for any valid `dict[str, float]` of finite scalars, converting via `scalars_to_parameter_space()` then extracting the single grid combination produces a dict identical to the original values
    - **Validates: Requirements 2.4**
    - **Property 2: Grid cardinality invariant** — for any valid `AdhocConfig` with N ≥ 1 finite scalar parameters, the resulting ParameterSpace has `grid_cardinality() == 1`
    - **Validates: Requirements 2.3**
    - **Property 3: Config hash determinism (key-order independence)** — for any valid AdhocConfig, computing `compute_config_hash()` on configs with identical content but different key orderings produces identical SHA-256 hashes
    - **Validates: Requirements 4.3**
    - **Property 4: Auto-label character invariant** — for any AdhocConfig processed by `generate_strategy_label()`, the result contains only `[a-z0-9_]` with length in `[1, 64]`
    - **Validates: Requirements 8.3, 8.4**
    - **Property 5: Path sanitization safety** — for any arbitrary input string, `sanitize_path_component()` produces a non-empty string matching `[a-z0-9_]` that does NOT start with underscore
    - **Validates: Requirements 9.3, 9.6**
    - **Property 6: Bar size path sanitization** — for any bar size string in `VALID_BAR_SIZES`, `sanitize_bar_size_for_path()` produces a string with no spaces and no uppercase
    - **Validates: Requirements 5.3, 9.2**
    - **Property 7: Notes truncation** — for any string of length N, if N > 500 the stored value has length exactly 500; if N ≤ 500 the stored value equals the original
    - **Validates: Requirements 4.6, 6.7**
    - **Property 8: Unknown field rejection** — for any dict containing all required AdhocConfig fields plus one additional unknown key, Pydantic validation raises `ValidationError`
    - **Validates: Requirements 1.11**
    - **Property 9: Non-finite parameter rejection** — for any parameters dict containing at least one value where `math.isfinite(v)` is False, Pydantic validation raises `ValidationError`
    - **Validates: Requirements 2.6**
    - **Property 10: Invalid sec_type rejection** — for any string not in `{'STK', 'FUT', 'OPT', 'CASH'}`, validation of AdhocConfig raises `ValidationError`
    - **Validates: Requirements 1.12**
    - **Property 15: Secondary inputs value safety** — for any AdhocIndicatorDef with secondary_inputs containing at least one entry, every value in the dict matches `^[a-z_][a-z0-9_]*$`; non-matching values raise ValidationError
    - **Validates: Requirements 1.13**
    - Use Hypothesis `st.text()`, `st.floats()`, `st.dictionaries()` strategies for random generation
    - Minimum 100 iterations per test (`@settings(max_examples=100)`)
    - **Files Modified**: `tests/unit/backtest/test_adhoc_builder.py`
    - **Dependencies**: Tasks 3.2, 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_adhoc_builder.py -v -k "property_1 or property_2 or property_3 or property_4 or property_5 or property_6 or property_7 or property_8 or property_9 or property_10 or property_15"`
    - **Estimated Complexity**: High

  - [x]* 3.6 Write unit tests for model construction and validation
    - Test `AdhocIndicatorDef` valid construction, invalid func (uppercase/special chars) raises `ValidationError`
    - Test `AdhocConfig` valid construction with all fields
    - Test `AdhocConfig` extra fields raises `ValidationError` (extra='forbid')
    - Test `AdhocConfig` NaN/Infinity parameter raises `ValidationError`
    - Test `AdhocConfig` invalid sec_type raises `ValidationError`
    - Test `AdhocConfig` unpaired short rules raises `ValidationError`
    - Test `AdhocConfig` empty indicators list raises `ValidationError`
    - Test `AdhocBacktestResult` valid construction, frozen (immutable)
    - Test `sanitize_path_component` with valid inputs, empty string, special characters, leading underscore
    - Test `sanitize_bar_size_for_path` with valid IBKR bar sizes
    - Test `generate_strategy_label` with explicit label, auto-generation, fallback
    - Test `compute_config_hash` determinism and key-order independence
    - Test `scalars_to_parameter_space` with valid params, period param < 1 raises error
    - Test `parse_adhoc_yaml` with valid file, missing file, syntax error, unsafe tags, validation failure
    - **Requirement Trace**: Req 1.1–1.12, 2.1–2.6, 4.3, 8.1–8.5, 9.2, 9.3, 9.6
    - **Files Modified**: `tests/unit/backtest/test_adhoc_builder.py`
    - **Dependencies**: Tasks 3.1, 3.2, 3.3, 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_adhoc_builder.py -v -k "not property"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/backtest/adhoc_builder.py` & `pytest tests/unit/backtest/test_adhoc_builder.py -v` and verify 100% pass rate.

- [x] 5. Checkpoint — Models and pure functions complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_adhoc_builder.py -v`

- [x] 6. Layer 2 — Core runner logic (AdhocBacktestRunner)
  - [x] 6.1 Implement `AdhocBacktestRunner.__init__()` in `src/backtest/adhoc_builder.py`
    - Constructor accepts: `system_config: SystemConfig`, `parquet_store: ParquetStore`, `db_path: Path`
    - Construct `VectorbtAdapter` instance from `system_config.backtest` (reused across all symbols)
    - Construct `MetricsCalculator` instance (reused across all symbols)
    - Store `db_path` for SQLite persistence
    - Set up `logging.getLogger(__name__)` with `_DOMAIN = {"domain": "[SYSTEM.DATA]"}`
    - Cache `_table_ensured: bool = False` flag for lazy table creation
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, NFR-4.2, NFR-5.2
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Task 3.4 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: Medium

  - [x] 6.2 Implement `_validate_data_availability()` method
    - Accept `symbol: str`, `sec_type: str`, `bar_size: str`, `start_date: datetime | None`, `end_date: datetime | None`
    - Use `ParquetStore.get_existing_range(symbol, sec_type, bar_size)` to check data coverage
    - If data unavailable or partial, raise `AdhocBacktestError` with: requested range, available range, exact `research.py download` command
    - NEVER silently narrow date range — strict fail-fast behavior
    - **Requirement Trace**: Req 3.1, 3.6, 3.7, 10.1
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: Medium

  - [x] 6.3 Implement `_execute_single_symbol()` method
    - Accept `config: AdhocConfig`, `symbol: str`, `bar_size: str`, `sec_type: str`, `start_date`, `end_date`, `param_space: ParameterSpace`, `oos_split: bool`, `notes: str | None`
    - Load OHLCV data via `ParquetStore.read(symbol, sec_type, bar_size)`
    - Slice data to date range, validate sufficient warmup bars
    - Call `VectorbtAdapter.execute_vectorized()` with single-combination grid
    - Call `MetricsCalculator.compute_all()` on simulation results
    - Handle IS/OOS split if `oos_split=True` using `backtest.oos_split_ratio`
    - Handle zero-trades case: log WARNING, continue with `num_trades=0`
    - Return `AdhocBacktestResult`
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 3.5, 3.7, 10.5, NFR-1.1, NFR-1.2
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: High

  - [x] 6.4 Implement `_generate_charts()` method
    - Accept `result: AdhocBacktestResult`, `config: AdhocConfig`, `price_data`, `equity_curve`, `trade_records`
    - Re-instantiate `vbt.Portfolio.from_signals()` from simulation data
    - Generate three charts: equity curve, trade markers on price, drawdown underwater plot
    - Save as static HTML via `plotly.io.write_html()` to `research/adhoc/{label}/{symbol}/{bar_size_sanitized}/`
    - Create output directories recursively via `pathlib.Path.mkdir(parents=True, exist_ok=True)`
    - Headless only — no `fig.show()` calls
    - On chart generation failure: log WARNING, continue without charts, return `None` for chart_dir
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 9.1, 9.4, 9.5
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Task 6.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: Medium

  - [x] 6.5 Implement `_persist_result()` method
    - Accept `result: AdhocBacktestResult`, `notes: str | None`
    - Open SQLite connection to `db_path`
    - Call `_ensure_table()` for lazy `adhoc_backtest_results` table creation (CREATE TABLE IF NOT EXISTS)
    - INSERT result row using parameterized `?` queries (no f-strings, no `.format()`)
    - Truncate `notes` to 500 chars before storage with log WARNING if exceeds
    - Return `True` on success; on `sqlite3.Error` log ERROR, return `False`
    - Close connection in `finally` block
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, NFR-2.3, NFR-3.1, NFR-3.3
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Task 6.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: Medium

  - [x] 6.6 Implement `run()` method
    - Core orchestrator: validates inputs, converts scalars to ParameterSpace, iterates symbols, executes per-symbol, persists results, generates charts
    - Accept: `config: AdhocConfig`, `symbols: list[str]`, `bar_size: str`, `sec_type: str`, `start_date`, `end_date`, `oos_split: bool = False`, `notes: str | None = None`
    - Deduplicate symbols (log INFO noting dedup)
    - Call `scalars_to_parameter_space(config)` ONCE before the symbol loop; pass the constructed ParameterSpace to `_execute_single_symbol()` for each symbol (never reconstruct per-symbol)
    - Validate `bar_size` against `VALID_BAR_SIZES`
    - Validate indicator `func` names against `src.indicators.core` via `getattr()`
    - Validate dangling signal rule references (indicator_a/indicator_b vs output_name)
    - Per-symbol: call `_validate_data_availability()`, `_execute_single_symbol()`, `_generate_charts()`, `_persist_result()`
    - Per-symbol failure: log WARNING, continue with remaining symbols
    - If no symbols succeed: raise `AdhocBacktestError`
    - Return `list[AdhocBacktestResult]`
    - **Requirement Trace**: Req 1.3, 1.4, 1.6, 1.8, 3.1, 10.4, 10.5, 10.6, 10.7, 11.1, 11.2, 11.3, 11.4, NFR-4.1, NFR-6.1, NFR-6.2
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Tasks 6.2, 6.3, 6.4, 6.5 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: High

  - [x]* 6.7 Write property tests for Properties 11–14
    - **Property 11: CLI override precedence** — for any pair of (yaml_symbols, cli_symbols) where both are non-None, the effective symbols list equals cli_symbols regardless of yaml_symbols content
    - **Validates: Requirements 1.8**
    - **Property 12: Promotion perturbation range** — for any finite scalar value `v` where `v != 0`, the generated ParamRange has `start == round(v * 0.8)` and `stop == round(v * 1.2)` (for integer period params); for `v == 0` the range is `ParamRange(start=-1, stop=1, step=1)`
    - **Validates: Requirements 7.3**
    - **Property 13: Promotion string safety** — for any string value interpolated into generated Python source, that value matches `^[a-z_][a-z0-9_]*$`; non-matching values raise `AdhocBacktestError`
    - **Validates: Requirements 7.9**
    - **Property 14: Unknown indicator rejection** — for any `func` name not corresponding to an attribute of `src.indicators.core`, validation raises `AdhocBacktestError`
    - **Validates: Requirements 1.6**
    - Use Hypothesis for generating random symbol lists, parameter values, and string inputs
    - **Files Modified**: `tests/unit/backtest/test_adhoc_builder.py`
    - **Dependencies**: Tasks 6.6, 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_adhoc_builder.py -v -k "property_11 or property_12 or property_13 or property_14"`
    - **Estimated Complexity**: High

  - [x]* 6.8 Write unit tests for each AdhocBacktestRunner method
    - Test `__init__` with valid config, construct VectorbtAdapter and MetricsCalculator
    - Test `_validate_data_availability` with: data available (passes), data missing (raises with download command), partial data (raises with ranges)
    - Test `_execute_single_symbol` with: mocked ParquetStore normal result, zero trades (WARNING logged), insufficient warmup bars (raises)
    - Test `_generate_charts` with: mocked vectorbt Portfolio (success), chart generation failure (returns None, logs WARNING)
    - Test `_persist_result` with: successful INSERT, SQLite error (returns False, logs ERROR), notes truncation (> 500 chars)
    - Test `run` with: single symbol success, multi-symbol with one failure (continues), all symbols fail (raises), duplicate symbols (deduped), invalid bar_size (raises), unknown indicator func (raises), dangling signal reference (raises)
    - Test IS/OOS split mechanics with mocked data
    - **Requirement Trace**: Req 1.1–1.12, 2.1–2.6, 3.1–3.7, 4.1–4.6, 5.1–5.6, 10.1–10.7, 11.1–11.4, NFR-1.1–NFR-3.3
    - **Files Modified**: `tests/unit/backtest/test_adhoc_builder.py`
    - **Dependencies**: Tasks 6.1–6.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_adhoc_builder.py -v -k "not property"`
    - **Estimated Complexity**: High

- [x] 7. Verify Layer 2
  - Ensure all tests pass: `ruff check src/backtest/adhoc_builder.py` & `pytest tests/unit/backtest/test_adhoc_builder.py -v` and verify 100% pass rate.

- [x] 8. Checkpoint — Core runner logic complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_adhoc_builder.py -v`

- [x] 9. Layer 3 — CLI integration, promotion, and public exports
  - [x] 9.1 Implement `_generate_strategy_source()` private helper in `src/backtest/adhoc_builder.py`
    - Accept `config: AdhocConfig`, `strategy_label: str`
    - Validate ALL string values interpolated into generated source against `^[a-z_][a-z0-9_]*$` — raise `AdhocBacktestError` on any failure
    - Apply ±20% perturbation to scalar parameters for sweep ranges: `v != 0` → `ParamRange(start=round(v*0.8), stop=round(v*1.2), step=...)`, `v == 0` → `ParamRange(start=-1, stop=1, step=1)`
    - Generate complete `BaseStrategy` subclass source code via template (no f-strings on YAML-sourced values without prior validation)
    - Include header comment with config_hash and generation timestamp
    - Return generated source as string
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.8, 7.9, 7.10, NFR-2.2
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Task 6.6 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: High

  - [x] 9.2 Implement `promote_to_strategy()` method on `AdhocBacktestRunner`
    - Accept `config: AdhocConfig`, `strategy_label: str`
    - Check if target file exists at `src/strategy/implementations/{strategy_label}.py` — raise `AdhocBacktestError` if exists
    - Call `_generate_strategy_source()` to produce the .py content
    - Write file to target path
    - Run `validate_strategy()` from `src/strategy/validation_gate.py` on the generated file
    - On validation failure: DELETE the generated file, raise `AdhocBacktestError` with full violation list
    - Return `Path` to generated file on success
    - **Requirement Trace**: Req 7.1, 7.2, 7.5, 7.6, 7.7, 7.11
    - **Files Modified**: `src/backtest/adhoc_builder.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/adhoc_builder.py`
    - **Estimated Complexity**: High

  - [x] 9.3 Add `backtest` subcommand to `research.py`
    - Add `backtest` subparser with arguments: `--config` (required, path to YAML), `--symbols` (optional, comma-separated), `--bar-size` (optional), `--start` (optional, YYYYMMDD), `--end` (optional, YYYYMMDD), `--sec-type` (optional, default STK), `--oos-split` (optional flag), `--notes` (optional text), `--promote` (optional flag)
    - Validate `--config` path exists, is a regular file, has `.yaml` or `.yml` extension
    - Validate `--symbols` if provided: split on commas, strip whitespace, reject if empty after filtering
    - Truncate `--notes` to 500 chars with WARNING to stderr if longer
    - **Requirement Trace**: Req 6.1, 6.2, 6.3, 6.7
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 6.6 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: Medium

  - [x] 9.4 Wire argument parsing, execution, and output formatting in `research.py`
    - Load `SystemConfig`, resolve `db_path`, construct `ParquetStore`
    - Construct `AdhocBacktestRunner` with injected dependencies
    - Parse YAML via `parse_adhoc_yaml()`, merge CLI overrides (CLI takes precedence)
    - If `--symbols` not provided on CLI and not in YAML → error requiring at least one symbol
    - Call `runner.run()` with merged config
    - Print summary table of key metrics (total_return, sharpe, max_drawdown, num_trades, win_rate, profit_factor) per symbol to stdout
    - Print output directory path where charts were saved
    - If `--promote`: call `runner.promote_to_strategy()` and print generated file path
    - Handle `AdhocBacktestError` and `FileNotFoundError`: exit code 1 with error message to stderr
    - **Requirement Trace**: Req 1.8, 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 7.1, 11.5
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 9.3 must be complete
    - **Testing Criteria**: `ruff check research.py`
    - **Estimated Complexity**: High

  - [x] 9.5 Update `src/backtest/__init__.py` with new public exports
    - Add to `__all__`: `AdhocBacktestResult`, `AdhocBacktestRunner`, `AdhocConfig`, `AdhocIndicatorDef`
    - Add to `__all__`: `parse_adhoc_yaml`, `scalars_to_parameter_space`, `generate_strategy_label`, `sanitize_path_component`, `sanitize_bar_size_for_path`, `compute_config_hash`
    - Import from `src/backtest/adhoc_builder`
    - Keep `__all__` alphabetically sorted
    - **Requirement Trace**: NFR-4.3
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Task 6.6 must be complete
    - **Testing Criteria**: `python -c "from src.backtest import __all__; assert __all__ == sorted(__all__)"`
    - **Estimated Complexity**: Low

  - [x]* 9.6 Write CLI integration tests
    - Test `backtest --config valid.yaml --symbols AAPL --bar-size "5 mins" --start 20220101 --end 20231231` argument parsing
    - Test `backtest --config nonexistent.yaml` fails with exit code 1
    - Test `backtest --config dir/` (directory, not file) fails with exit code 1
    - Test `backtest --config file.txt` (wrong extension) fails with exit code 1
    - Test `--symbols` with empty/whitespace-only tokens stripped correctly
    - Test `--bar-size` with spaces handled correctly (e.g., `"5 mins"`)
    - Test `--notes` exceeding 500 chars is truncated with WARNING
    - Test `--symbols` override of YAML `symbols` field (CLI precedence)
    - Test missing symbols (neither CLI nor YAML) prints error and exits 1
    - Test `--promote` flag triggers promotion flow
    - Test `--oos-split` flag applies IS/OOS split
    - **Requirement Trace**: Req 6.1–6.7, 1.8, 7.1
    - **Files Modified**: `tests/unit/backtest/test_adhoc_builder_cli.py`
    - **Dependencies**: Tasks 9.3, 9.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_adhoc_builder_cli.py -v`
    - **Estimated Complexity**: Medium

  - [x]* 9.7 Write promotion integration tests
    - Test `promote_to_strategy()` generates valid .py file at correct path
    - Test generated file passes validation gate without modification
    - Test promotion with existing file raises `AdhocBacktestError`
    - Test promotion with unsafe string values (code injection attempt) raises `AdhocBacktestError`
    - Test promotion with `v == 0` parameter produces `ParamRange(start=-1, stop=1, step=1)`
    - Test promotion validation gate failure deletes generated file
    - **Requirement Trace**: Req 7.1–7.11
    - **Files Modified**: `tests/unit/backtest/test_adhoc_builder_cli.py`
    - **Dependencies**: Tasks 9.1, 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_adhoc_builder_cli.py -v -k "promotion"`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 3
  - Ensure all tests pass: `ruff check src/backtest/adhoc_builder.py src/backtest/__init__.py research.py` & `pytest tests/unit/backtest/test_adhoc_builder.py tests/unit/backtest/test_adhoc_builder_cli.py -v` and verify 100% pass rate.

- [x] 11. Final checkpoint — Full lint and test suite
  - Ensure all tests pass: `ruff check src/backtest/ src/core/errors.py research.py` & `pytest tests/unit/backtest/test_adhoc_builder.py tests/unit/backtest/test_adhoc_builder_cli.py -v`
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from the design document (14 properties total)
- Unit tests validate specific examples and edge cases
- All SQL uses parameterized `?` queries — no string interpolation for security
- The feature is research-side only — no asyncio, no janus, no live execution imports
- `AdhocBacktestRunner` uses composition (DI via constructor) for testability

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["3.1"] },
    { "id": 2, "tasks": ["3.2"] },
    { "id": 3, "tasks": ["3.3", "3.4"] },
    { "id": 4, "tasks": ["3.5", "3.6"] },
    { "id": 5, "tasks": ["6.1"] },
    { "id": 6, "tasks": ["6.2"] },
    { "id": 7, "tasks": ["6.3"] },
    { "id": 8, "tasks": ["6.4", "6.5"] },
    { "id": 9, "tasks": ["6.6"] },
    { "id": 10, "tasks": ["6.7", "6.8", "9.1"] },
    { "id": 11, "tasks": ["9.2", "9.3"] },
    { "id": 12, "tasks": ["9.4", "9.5"] },
    { "id": 13, "tasks": ["9.6", "9.7"] }
  ]
}
```

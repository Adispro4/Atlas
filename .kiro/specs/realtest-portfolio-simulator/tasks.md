# Implementation Plan: RealTest-Style Portfolio Simulator (Feature 9.7)

## Overview

Leaf-first implementation of the RealTest-Style Portfolio Simulator. Layer 0 contains pure-leaf modules with no internal dependencies (error class, empty test files); Layer 1 builds all Pydantic data models, the `OpenPosition` dataclass, the `SIMULATION_TRADE_DTYPE` structured array, converter functions, and `SimulationResult` — no engine logic; Layer 2 implements data loading, validation, DataFrame alignment, the indicator dispatch table, and vectorized indicator precomputation; Layer 3 implements signal evaluation semantics (`cross_above`, `cross_below`, `threshold_above`, `threshold_below`) and ranking score dispatch; Layer 4 implements position sizing dispatch (all four rules + all-in default + Kelly cold-start fallback), slippage, commission computation, and fill model branching (NEXT_OPEN, SAME_CLOSE, LIMIT); Layer 5 implements exit handling with OCA bracket priority (stop > limit > rule), direction-aware triggers, and gap-through logic; Layer 6 assembles the core simulation loop in `PortfolioSimulator.run()` including multi-strategy support, short selling, capital constraints, equity curve tracking, and end-of-data closure; Layer 7 adds SQLite persistence to `simulation_runs` table and `MetricsCalculator` integration; Layer 8 adds the `research.py simulate` CLI subcommand, updates `src/backtest/__init__.py` exports, and adds `SimulationError` to `src/core/errors.__all__`; Layer 9 runs final verification (coverage, linting, import isolation). Property-based tests (Hypothesis) validate the 19 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Leaf modules (no internal dependencies)
  - [x] 1.1 Add `SimulationError` to `src/core/errors.py`
    - Add `SimulationError(Exception)` with `message: str` field and `__init__(self, message: str)` constructor, following the exact pattern of `MonteCarloError`
    - Docstring: covers invalid OHLCV data (missing columns, zero/negative prices, non-monotonic index, duplicate timestamps, non-UTC timezone), all-symbols-excluded, and general simulation orchestration errors
    - Update the module-level `__all__` list to include `SimulationError` (maintain alphabetical order)
    - _Requirements: Req 1.5, NFR-5, EC-1, EC-11, EC-16, EC-17, EC-18_
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Create empty test file `tests/unit/backtest/test_portfolio_simulator.py`
    - Empty test module to establish test infrastructure for portfolio simulator unit and property tests
    - Add module docstring: `"""Unit and property tests for RealTest-style Portfolio Simulator (Feature 9.7)."""`
    - _Requirements: N/A (test infrastructure)_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_portfolio_simulator"`
    - **Estimated Complexity**: Low

  - [x] 1.3 Create empty test file `tests/unit/backtest/test_simulation_config.py`
    - Empty test module to establish test infrastructure for Pydantic model validation tests
    - Add module docstring: `"""Unit and property tests for SimulationConfig Pydantic models (Feature 9.7)."""`
    - _Requirements: N/A (test infrastructure)_
    - **Files Modified**: `tests/unit/backtest/test_simulation_config.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_simulation_config"`
    - **Estimated Complexity**: Low

  - [x] 1.4 Create empty test file `tests/unit/backtest/test_simulation_trade_records.py`
    - Empty test module to establish test infrastructure for structured dtype and converter function tests
    - Add module docstring: `"""Unit tests for SIMULATION_TRADE_DTYPE and converter functions (Feature 9.7)."""`
    - _Requirements: N/A (test infrastructure)_
    - **Files Modified**: `tests/unit/backtest/test_simulation_trade_records.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_simulation_trade_records"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all test modules import cleanly and `ruff check src/core/errors.py` passes with zero violations.

- [x] 3. Layer 1 — Pydantic data models, dataclasses, and structured dtypes (no engine logic)
  - [x] 3.1 Create `src/backtest/portfolio_simulator.py` with module skeleton, constants, and `IndicatorRef` + `IndicatorCondition` models
    - Create `src/backtest/portfolio_simulator.py` with module docstring documenting import boundary (ALLOWED: numpy, pandas, pydantic, logging, sqlite3, uuid, pathlib, datetime, src.core.*, src.indicators.*, src.backtest.sizing_rules, src.backtest.metrics, src.backtest._numpy_fallback, src.backtest.trade_analysis, src.data.historical.parquet_store; FORBIDDEN: src.gateway, src.execution, src.dashboard, src.notifications)
    - Set up `logger = logging.getLogger(__name__)` at module level
    - Define `__all__` exporting all public names (to be maintained as classes are added)
    - Define module-level constants: `INDICATOR_DISPATCH` dict (mapping 10 indicator names to `src.indicators.core` functions), `MULTI_OUTPUT_SELECTORS` dict (macd, bollinger_bands, stochastic output selector → index mapping), `INDICATOR_INPUT_COLUMNS` dict (indicator name → list of required OHLCV columns), `_MULTI_OUTPUT_INDICATORS` frozenset
    - Implement `IndicatorRef(BaseModel)` with `model_config = {"frozen": True, "strict": True}`: fields `indicator: str`, `column: str = "close"`, `params: dict[str, int | float] = Field(default_factory=dict)`, `output_selector: str | None = None`
    - Implement `IndicatorCondition(BaseModel)` with `model_config = {"frozen": True, "strict": True}`: fields `left: IndicatorRef`, `right: IndicatorRef | float`, `rule: Literal["cross_above", "cross_below", "threshold_above", "threshold_below"]`
    - _Requirements: Req 2.1, 2.3, 3.1, 3.2_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement `ExitStopConfig`, `ExitLimitConfig`, `RankingConfig`, and `LimitPriceConfig` models in `src/backtest/portfolio_simulator.py`
    - Implement `ExitStopConfig(BaseModel)` with `model_config = {"frozen": True, "strict": True}`: fields `mode: Literal["atr", "pct", "fixed", "absolute"]`, `multiplier: float = Field(default=2.0, gt=0.0)`, `pct: float = Field(default=2.0, gt=0.0)`, `offset: float = Field(default=0.0, gt=0.0)`, `price: float = Field(default=0.0, gt=0.0)`
    - Implement `ExitLimitConfig(BaseModel)` with `model_config = {"frozen": True, "strict": True}`: same structure as `ExitStopConfig` but with `multiplier` default 3.0 and `pct` default 3.0
    - Implement `RankingConfig(BaseModel)` with `model_config = {"frozen": True, "strict": True}`: fields `score: Literal["momentum", "strength", "vol_adj_return", "composite"] = "momentum"`, `period: int = Field(default=14, ge=1)`, `weights: dict[str, float] = Field(default_factory=dict)`, `lookback_periods: dict[str, int] = Field(default_factory=dict)`
    - Implement `LimitPriceConfig(BaseModel)` with `model_config = {"frozen": True, "strict": True}`: fields `mode: Literal["fixed", "offset_pct"]`, `price: float | None = None`, `offset_pct: float | None = None`
    - _Requirements: Req 2.1, 4.1, 7.1, 8.6_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: Medium

  - [x] 3.3 Implement `SimulationConfig` model with all four validators in `src/backtest/portfolio_simulator.py`
    - Implement `SimulationConfig(BaseModel)` with `model_config = {"frozen": True, "strict": True}`: fields `name: str = Field(pattern=r"^[a-z][a-z0-9_]*$", min_length=1, max_length=64)`, `direction: Literal["long", "short", "both"] = "long"`, `entry_setup: list[IndicatorCondition] = Field(min_length=1)`, `entry_rank: RankingConfig = Field(default_factory=RankingConfig)`, `quantity: SizingRuleConfig | None = None`, `exit_rule: list[IndicatorCondition] | None = None`, `exit_stop: ExitStopConfig | None = None`, `exit_limit: ExitLimitConfig | None = None`, `fill_model: Literal["NEXT_OPEN", "SAME_CLOSE", "LIMIT"] = "NEXT_OPEN"`, `limit_price: LimitPriceConfig | None = None`, `atr_period: int = Field(default=14, ge=1)`
    - Import `SizingRuleConfig` from `src.backtest.sizing_rules`
    - Implement `@model_validator(mode="after") _validate_indicator_names()` — verify all indicator names in `entry_setup`, `exit_rule` are in `INDICATOR_DISPATCH` keys (Req 2 AC-7)
    - Implement `@model_validator(mode="after") _validate_multi_output_selectors()` — verify multi-output indicators (macd, bollinger_bands, stochastic) have `output_selector` set (Req 2 AC-8)
    - Implement `@model_validator(mode="after") _validate_limit_fill_model()` — verify `fill_model == "LIMIT"` implies `limit_price is not None` (Req 7 AC-1)
    - Implement `@model_validator(mode="after") _validate_cross_rule_operands()` — verify `cross_above`/`cross_below` have `IndicatorRef` right operand, `threshold_above`/`threshold_below` have `float` right operand
    - _Requirements: Req 2.1, 2.2, 2.3, 2.4, 2.7, 2.8_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Tasks 3.1, 3.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: High

  - [x] 3.4 Implement `OpenPosition` dataclass and `SIMULATION_TRADE_DTYPE` in `src/backtest/portfolio_simulator.py`
    - Implement `@dataclass OpenPosition` (mutable) with fields: `strategy_name: str`, `symbol: str`, `side: str` ("LONG" | "SHORT"), `quantity: float`, `entry_price: float`, `entry_bar: int`, `stop_price: float | None`, `target_price: float | None`, `ranking_score: float`, `sizing_rule: str`, `capital_at_entry: float`, `fill_model: str`, `entry_commission: float`
    - Define `SIMULATION_TRADE_DTYPE = np.dtype([...])` with all 18 fields matching the design: `strategy_name` (U64), `symbol` (U16), `side` (U5), `entry_bar` (int64), `exit_bar` (int64), `entry_price` (float64), `exit_price` (float64), `quantity` (float64), `pnl` (float64), `return_pct` (float64), `duration_bars` (int64), `ranking_score` (float64), `sizing_rule` (U20), `capital_at_entry` (float64), `fill_model` (U10), `exit_type` (U12), `commission` (float64), `slippage_cost` (float64)
    - _Requirements: Req 10.1, 10.5_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: Low

  - [x] 3.5 Implement converter functions `to_trade_records()`, `to_trade_pnls()`, `to_trade_analysis_input()` in `src/backtest/portfolio_simulator.py`
    - Implement `to_trade_records(sim_trades: NDArray) -> NDArray` — extract the 7 fields (`entry_bar`, `exit_bar`, `entry_price`, `exit_price`, `pnl`, `return_pct`, `duration_bars`) from `SIMULATION_TRADE_DTYPE` into `TRADE_RECORD_DTYPE` from `src/backtest/_numpy_fallback.py`
    - Implement `to_trade_pnls(sim_trades: NDArray) -> NDArray[np.float64]` — extract 1-D PnL array for `MonteCarloSimulator.run()` input
    - Implement `to_trade_analysis_input(sim_trades: NDArray, close_prices: NDArray[np.float64]) -> tuple[NDArray, list[str], NDArray[np.float64]]` — return `(TRADE_RECORD_DTYPE array, sides list, close_prices)` for `adapt_from_numpy()` MAE/MFE compatibility
    - Handle empty input (zero trades) → return empty arrays of correct dtype
    - _Requirements: Req 10.2, 10.4, 10.6_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 3.4 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: Medium

  - [x] 3.6 Implement `SimulationResult` frozen Pydantic model in `src/backtest/portfolio_simulator.py`
    - Implement `SimulationResult(BaseModel)` with `model_config = {"frozen": True}` and all fields per design: `run_id: str`, `label: str | None`, `strategies: list[SimulationConfig]`, `symbols: list[str]`, `bar_size: str`, `sec_type: str`, `start_date: str | None`, `end_date: str | None`, `initial_capital: float`, `final_equity: float`, `num_bars: int`, `num_trades: int`, `equity_curve: list[float]`, `metrics: dict[str, float]`, `per_strategy_metrics: dict[str, dict[str, float]]`, `trade_records_list: list[dict[str, object]]`, `started_at: str`, `completed_at: str`, `duration_seconds: float`, `persisted: bool`, `status: str`, `error_message: str | None`
    - Add `@property equity_curve_array` → `NDArray[np.float64]`
    - Add `@property trade_pnls_array` → `NDArray[np.float64]`
    - _Requirements: Req 11.2, 12.1, 12.2_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.7 Write property test for Property 2 (Config round-trip)
    - **Property 2: Config round-trip** — for any valid `SimulationConfig` object, serializing via `model_dump_json()` and deserializing via `model_validate_json()` SHALL produce an object that compares equal to the original via `==`
    - **Validates: Requirements 2.6**
    - Use Hypothesis strategies to generate valid `SimulationConfig` instances with random indicator conditions, direction, fill_model, and sizing rules
    - _Requirements: Req 2.5, 2.6_
    - **Files Modified**: `tests/unit/backtest/test_simulation_config.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_simulation_config.py -v -k "property_2"`
    - **Estimated Complexity**: Medium

  - [x]* 3.8 Write unit tests for Pydantic model validation — valid construction and rejection cases
    - Test `IndicatorRef` valid construction with all indicator names, custom column, params, output_selector
    - Test `IndicatorCondition` valid construction for all four rule types with correct operand types
    - Test `SimulationConfig` valid construction with minimal config (single entry_setup, defaults)
    - Test `SimulationConfig` rejects invalid strategy name (uppercase, special chars, empty, >64 chars)
    - Test `SimulationConfig` rejects unrecognized indicator function name (Req 2 AC-7)
    - Test `SimulationConfig` rejects multi-output indicator without output_selector (Req 2 AC-8, e.g. `macd` without selector)
    - Test `SimulationConfig` rejects `fill_model="LIMIT"` without `limit_price` (Req 7 AC-1)
    - Test `SimulationConfig` rejects `cross_above` with float right operand (must be IndicatorRef)
    - Test `SimulationConfig` rejects `threshold_above` with IndicatorRef right operand (must be float)
    - Test `SimulationConfig` frozen immutability (mutation raises error)
    - Test `ExitStopConfig` and `ExitLimitConfig` all four modes with valid values
    - Test `RankingConfig` valid construction with all score types
    - Test `LimitPriceConfig` both modes
    - _Requirements: Req 2.1–2.8_
    - **Files Modified**: `tests/unit/backtest/test_simulation_config.py`
    - **Dependencies**: Tasks 3.1–3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_simulation_config.py -v -k "not property"`
    - **Estimated Complexity**: Medium

  - [x]* 3.9 Write unit tests for `SIMULATION_TRADE_DTYPE`, converter functions, and `SimulationResult`
    - Test `SIMULATION_TRADE_DTYPE` has all 18 fields with correct dtype names
    - Test `to_trade_records()` extracts correct 7 fields into `TRADE_RECORD_DTYPE` for a hand-crafted simulation trade array
    - Test `to_trade_records()` produces valid array accepted by `adapt_from_numpy()` without raising `TradeAnalysisError` (Property 17 unit verification)
    - Test `to_trade_pnls()` extracts 1-D float64 PnL array
    - Test `to_trade_analysis_input()` returns correct tuple shape
    - Test all converter functions with empty input (zero trades) → empty arrays of correct dtype (Req 10.6)
    - Test `SimulationResult` valid construction and frozen immutability
    - Test `SimulationResult.equity_curve_array` property returns NDArray[np.float64]
    - Test `SimulationResult.trade_pnls_array` property returns NDArray[np.float64]
    - _Requirements: Req 10.1–10.6_
    - **Files Modified**: `tests/unit/backtest/test_simulation_trade_records.py`
    - **Dependencies**: Tasks 3.4–3.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_simulation_trade_records.py -v`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/backtest/portfolio_simulator.py` & `pytest tests/unit/backtest/test_simulation_config.py tests/unit/backtest/test_simulation_trade_records.py -v` and verify 100% pass rate.

- [x] 5. Checkpoint — Data models complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_simulation_config.py tests/unit/backtest/test_simulation_trade_records.py -v`

- [x] 6. Layer 2 — Data loading, validation, alignment, and indicator precomputation
  - [x] 6.1 Implement `_load_and_validate_data()` in `src/backtest/portfolio_simulator.py`
    - Method signature: `_load_and_validate_data(self, symbols: list[str], sec_type: str, bar_size: str, start_date: str | None, end_date: str | None) -> dict[str, pd.DataFrame]`
    - Call `ParquetStore.read(symbol, sec_type, bar_size)` for each symbol; if returns `None` → log WARNING with `[SYSTEM.DATA]` domain, exclude symbol (EC-1)
    - If ALL symbols excluded → raise `SimulationError` (EC-1)
    - Validate each DataFrame: check for required OHLCV columns (`open`, `high`, `low`, `close`, `volume`) — raise `SimulationError` on missing columns (NFR-5 AC-2)
    - Validate monotonically increasing DatetimeIndex → raise `SimulationError` with symbol and first out-of-order timestamp (EC-16, NFR-5 AC-3)
    - Validate no duplicate timestamps → raise `SimulationError` with symbol and first duplicate (EC-17, NFR-5 AC-4)
    - Validate UTC-aware DatetimeIndex (`datetime64[ns, UTC]`) → raise `SimulationError` on timezone-naive or non-UTC (EC-18, NFR-5 AC-5)
    - Validate no zero or negative OHLCV prices → raise `SimulationError` (EC-11)
    - Extract only OHLCV columns by name, ignoring any extra columns like `synthetic` (Req 1.6)
    - Apply optional `start_date`/`end_date` filtering on the DatetimeIndex
    - Log memory budget WARNING if estimated DataFrame size exceeds 2 GB threshold (NFR-1 AC-4)
    - _Requirements: Req 1.5, 1.6, NFR-5.1–5.5, EC-1, EC-11, EC-16, EC-17, EC-18_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 3.6 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: High

  - [x] 6.2 Implement `_align_dataframes()` in `src/backtest/portfolio_simulator.py`
    - Method signature: `_align_dataframes(self, symbol_data: dict[str, pd.DataFrame]) -> tuple[dict[str, pd.DataFrame], pd.DatetimeIndex]`
    - Compute common DatetimeIndex as the union of all available timestamps
    - Reindex each symbol DataFrame to the common index
    - Forward-fill OHLC columns with previous bar's close; fill volume with 0.0
    - For bars preceding a symbol's first available data point (no prior close exists), leave NaN so the simulation loop can skip that symbol at those bars (Req 1.7)
    - Return aligned dict and the common DatetimeIndex
    - _Requirements: Req 1.7_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: Medium

  - [x] 6.3 Implement `_build_indicator_dispatch()` and `_precompute_indicators()` in `src/backtest/portfolio_simulator.py`
    - `_build_indicator_dispatch(self) -> dict[str, Callable[..., Any]]` — return the static `INDICATOR_DISPATCH` dict. This method exists for testability (can be overridden in subclasses if needed).
    - `_precompute_indicators(self, strategies: list[SimulationConfig], symbol_data: dict[str, pd.DataFrame]) -> dict[str, dict[str, NDArray[np.float64]]]` — outer key is symbol, inner key is cache_key string
    - Collect ALL indicator references from ALL strategy `entry_setup`, `exit_rule`, `exit_stop`, `exit_limit` sections across all `SimulationConfig` objects (Req 3.7)
    - Build deterministic cache key per design convention: `"{indicator_name}_{column}_{param1}={val1}[_{output_selector}]"`
    - Deduplicate: skip computation if cache key already exists for this symbol
    - For each unique (symbol, indicator_ref), extract arrays via `DataFrameAdapter.extract()`, call the indicator function, store the result array (or tuple element for multi-output)
    - If indicator computation raises an exception for a symbol, log WARNING and store an all-NaN array of the same length (EC-10, Req 3.5)
    - Log memory estimate at DEBUG level
    - _Requirements: Req 3.1, 3.5, 3.7_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: High

  - [x]* 6.4 Write unit tests for data loading and validation
    - Test `_load_and_validate_data()` with valid synthetic DataFrames → returns dict of DataFrames
    - Test symbol not in ParquetStore (mock returns `None`) → logs WARNING, excludes symbol (EC-1)
    - Test ALL symbols missing → raises `SimulationError` (EC-1)
    - Test missing OHLCV columns → raises `SimulationError` (NFR-5 AC-2)
    - Test non-monotonic DatetimeIndex → raises `SimulationError` (EC-16)
    - Test duplicate timestamps → raises `SimulationError` (EC-17)
    - Test timezone-naive DatetimeIndex → raises `SimulationError` (EC-18)
    - Test non-UTC timezone → raises `SimulationError` (EC-18)
    - Test zero prices → raises `SimulationError` (EC-11)
    - Test negative prices → raises `SimulationError` (EC-11)
    - Test extra columns (e.g. `synthetic`) are ignored (Req 1.6)
    - Test single-bar DataFrame → accepted by `_load_and_validate_data()` (valid OHLCV), but produces no signals during simulation due to insufficient warmup (EC-12)
    - _Requirements: Req 1.5, 1.6, NFR-5, EC-1, EC-11, EC-12, EC-16, EC-17, EC-18_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_load_and_validate"`
    - **Estimated Complexity**: Medium

  - [x]* 6.5 Write unit tests for DataFrame alignment and indicator precomputation
    - Test `_align_dataframes()` produces a common DatetimeIndex spanning all symbols
    - Test forward-fill of OHLC with previous close, volume with 0.0
    - Test symbols with no prior data have NaN at early bars
    - Test `_precompute_indicators()` produces correct cache keys for single-output and multi-output indicators
    - Test cache key deduplication (same indicator+params across strategies computed once)
    - Test indicator exception for one symbol → all-NaN array, other symbols unaffected
    - _Requirements: Req 1.7, 3.1, 3.5, 3.7_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Tasks 6.2, 6.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_align or test_precompute"`
    - **Estimated Complexity**: Medium

  - [x]* 6.6 Write property test for Property 18 (Extra columns invariance)
    - **Property 18: Extra columns invariance** — for any valid simulation, adding non-OHLCV columns to the input DataFrames SHALL not change the equity curve or trade records
    - **Validates: Requirements 1.6**
    - Use Hypothesis strategies to generate OHLCV DataFrames, run simulation with and without extra columns, assert byte-identical results
    - _Requirements: Req 1.6_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Tasks 6.1–6.3 plus Layer 6 core loop must be complete (deferred to after Layer 6 implementation — listed here for layer assignment, executed after task 14.1)
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "property_18"`
    - **Estimated Complexity**: Medium

- [x] 7. Verify Layer 2
  - Ensure all tests pass: `ruff check src/backtest/portfolio_simulator.py` & `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_load_and_validate or test_align or test_precompute"` and verify 100% pass rate.

- [x] 8. Layer 3 — Signal evaluation and ranking
  - [x] 8.1 Implement `_evaluate_entry_signal()` in `src/backtest/portfolio_simulator.py`
    - Method signature: `_evaluate_entry_signal(self, condition: IndicatorCondition, indicator_cache: dict[str, NDArray[np.float64]], bar_idx: int) -> bool`
    - Resolve left operand from `indicator_cache` using the cache key built from `condition.left`
    - Resolve right operand: if `IndicatorRef` → from cache, if `float` → constant
    - Implement `cross_above` semantic: `left[bar_idx-1] <= right[bar_idx-1]` AND `left[bar_idx] > right[bar_idx]` (Req 3.2)
    - Implement `cross_below` semantic: `left[bar_idx-1] >= right[bar_idx-1]` AND `left[bar_idx] < right[bar_idx]` (Req 3.2)
    - Implement `threshold_above` semantic: `left[bar_idx] > right` (Req 3.2)
    - Implement `threshold_below` semantic: `left[bar_idx] < right` (Req 3.2)
    - If any referenced value at `bar_idx` or `bar_idx-1` is NaN or Inf → return `False`, log DEBUG (Req 3.6)
    - If `bar_idx < 1` for crossing rules → return `False` (need prior bar)
    - _Requirements: Req 3.1, 3.2, 3.6_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 6.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: Medium

  - [x] 8.2 Implement `_compute_ranking_score()` in `src/backtest/portfolio_simulator.py`
    - Method signature: `_compute_ranking_score(self, strategy: SimulationConfig, symbol: str, symbol_data: dict[str, pd.DataFrame], bar_idx: int) -> float`
    - Read `strategy.entry_rank.score` to determine which scoring function to call from `src/core/ranking.py`
    - For `"momentum"` → call `momentum_score(close[:bar_idx+1], period)` (Req 4.2)
    - For `"strength"` → call `strength_score(high[:bar_idx+1], low[:bar_idx+1], close[:bar_idx+1], period)` (Req 4.2)
    - For `"vol_adj_return"` → call `vol_adj_return_score(high[:bar_idx+1], low[:bar_idx+1], close[:bar_idx+1], period)` (Req 4.2)
    - For `"composite"` → call `compute_composite_score(close[:bar_idx+1], high[:bar_idx+1], low[:bar_idx+1], weights, lookback_periods)` (Req 4.2)
    - Extract arrays via `DataFrameAdapter.extract()` from the symbol's DataFrame
    - If scoring function returns 0.0, retain the candidate with score 0.0 (Req 4.6)
    - _Requirements: Req 4.1, 4.2, 4.5, 4.6_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 8.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: Medium

  - [x]* 8.3 Write unit tests for signal evaluation semantics
    - Test `_evaluate_entry_signal()` `cross_above` with hand-crafted arrays: fires at correct bar, does not fire when condition not met
    - Test `cross_below` with hand-crafted arrays
    - Test `threshold_above` with scalar right operand
    - Test `threshold_below` with scalar right operand
    - Test NaN in left operand at current bar → returns `False`
    - Test NaN in right operand at prior bar (crossing rule) → returns `False`
    - Test `bar_idx < 1` for crossing rules → returns `False`
    - Test Inf value → returns `False`
    - _Requirements: Req 3.2, 3.6_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 8.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_evaluate_entry_signal"`
    - **Estimated Complexity**: Medium

  - [x]* 8.4 Write property test for Property 5 (Signal rule semantics)
    - **Property 5: Signal rule semantics** — for any indicator arrays `left` and `right`, a `cross_above` signal at bar `t` SHALL imply `left[t-1] <= right[t-1]` AND `left[t] > right[t]`. Equivalent invariants for all four rules.
    - **Validates: Requirements 3.2**
    - Use Hypothesis strategies to generate pairs of float64 arrays and bar indices, verify the semantic implication holds when `_evaluate_entry_signal()` returns `True`
    - _Requirements: Req 3.2_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 8.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "property_5"`
    - **Estimated Complexity**: Medium

  - [x]* 8.5 Write unit tests for ranking score dispatch and property test for Property 8 (Ranking order)
    - Test `_compute_ranking_score()` with "momentum" → produces expected value for known close array
    - Test with "strength" → produces expected value
    - Test with "vol_adj_return" → produces expected value
    - Test with "composite" → produces expected weighted blend
    - Test default ranking (no `entry_rank` specified) uses `momentum_score` with period=14 (Req 4.5)
    - **Property 8: Ranking order with deterministic tie-breaking** — for any bar where multiple entry signals fire and capital is constrained, filled candidates SHALL have scores >= skipped candidates' scores. Equal scores break by symbol name (lexicographic ascending).
    - **Validates: Requirements 4.1, 4.4, 14.2**
    - _Requirements: Req 4.1–4.6, 14.2_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 8.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_compute_ranking or property_8"`
    - **Estimated Complexity**: Medium

- [x] 9. Verify Layer 3
  - Ensure all tests pass: `ruff check src/backtest/portfolio_simulator.py` & `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_evaluate_entry_signal or test_compute_ranking or property_5 or property_8"` and verify 100% pass rate.

- [x] 10. Checkpoint — Signal evaluation and ranking complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_portfolio_simulator.py tests/unit/backtest/test_simulation_config.py tests/unit/backtest/test_simulation_trade_records.py -v`

- [x] 11. Layer 4 — Position sizing, fill model, and transaction costs
  - [x] 11.1 Implement `_compute_position_size()` in `src/backtest/portfolio_simulator.py`
    - Method signature: `_compute_position_size(self, strategy: SimulationConfig, symbol: str, fill_price: float, equity: float, indicator_cache: dict[str, NDArray[np.float64]], bar_idx: int, max_position_pct: float, completed_trades: list[dict[str, float]]) -> float`
    - If `strategy.quantity is None` → all-in sizing: `quantity = (equity * max_position_pct / 100.0) / fill_price` (Req 5.6)
    - Dispatch to sizing rules based on `strategy.quantity.rule_type`:
      - `"fixed_fractional"` → compute ATR stop-loss distance via `src/indicators/core.atr()` with `strategy.atr_period`; `quantity = (equity * risk_pct) / (atr_value * atr_multiplier)` divided by fill_price; if ATR is NaN → skip entry (Req 5.2, EC-3)
      - `"atr_scaled"` → same ATR computation; `quantity = (equity * risk_pct) / (atr * atr_multiplier)`
      - `"vol_targeting"` → compute realised volatility as annualised std of bar-over-bar log returns over `lookback_days` bars; if insufficient bars → skip entry (Req 5.8); `quantity = (equity * target_vol / realized_vol) / fill_price`
      - `"kelly"` → check if enough completed trades exist (≥ `lookback_trades`); if not → fallback to 1% of equity (Req 5.7, EC-15); otherwise full Kelly = `win_rate - (1 - win_rate) / payoff_ratio`, capped; `quantity = equity * full_kelly * kelly_fraction / fill_price`
    - Cap position notional at `max_position_pct / 100.0 * equity` (Req 5.3)
    - If computed quantity ≤ 0, NaN, or Inf → return 0.0, log DEBUG (Req 5.4)
    - _Requirements: Req 5.1–5.8, EC-3, EC-15_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 8.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: High

  - [x] 11.2 Implement `_apply_slippage()` and `_compute_commission()` in `src/backtest/portfolio_simulator.py`
    - `_apply_slippage(self, price: float, is_buy: bool, slippage_bps: int) -> float` — BUY: `price * (1 + slippage_bps / 10000)`, SELL: `price * (1 - slippage_bps / 10000)` (Req 9.1)
    - `_compute_commission(self, quantity: float, price: float, sec_type: str) -> float` — read `self._system_config.backtest.transaction_costs[sec_type]` for model/rate/minimum/maximum_pct; apply per-share, per-contract, or bps model; enforce minimum floor and maximum_pct cap (Req 9.2)
    - _Requirements: Req 9.1, 9.2, 9.3, 9.4_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: Medium

  - [x] 11.3 Implement fill model resolution logic in `src/backtest/portfolio_simulator.py`
    - Implement internal method for fill model branching (called during the simulation loop):
      - `NEXT_OPEN`: entry signal at bar `t` → fill at bar `t+1` open. If signal at final bar → discard pending entry (Req 7.2)
      - `SAME_CLOSE`: fill at current bar's close (Req 7.1)
      - `LIMIT`: check at bar `t+1` whether limit price ∈ `[low, high]`. If within range → fill at limit price. If not → cancel order before bar `t+2`. Reserve tentative notional from capital pool while pending (Req 7.3)
    - Track pending limit orders as a list of `(strategy, symbol, bar_filed, limit_price, reserved_notional)` tuples
    - Return reserved capital to pool on cancellation
    - Exit orders follow exit-specific logic regardless of `fill_model` (Req 7.4)
    - _Requirements: Req 7.1–7.5_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 11.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: High

  - [x]* 11.4 Write unit tests for position sizing, slippage, commission, and fill model
    - Test `_compute_position_size()` with `FixedFractionalRule` → correct size for known equity/ATR/risk_pct
    - Test `ATRScaledRule` sizing → smaller position with higher ATR
    - Test `VolatilityTargetingRule` → correct annualised vol computation
    - Test `FractionalKellyRule` with sufficient trade history → correct Kelly fraction
    - Test Kelly cold-start with zero trades → 1% of equity fallback (EC-15, Req 5.7)
    - Test Kelly with fewer than `lookback_trades` → 1% fallback
    - Test VolatilityTargeting with insufficient bars → skip entry (Req 5.8)
    - Test all-in sizing (quantity=None) → invests all available capital (Req 5.6)
    - Test cap at `max_position_pct` of equity (Req 5.3)
    - Test zero ATR → returns 0.0 (EC-3)
    - Test NaN/Inf quantity → returns 0.0 (Req 5.4)
    - Test `_apply_slippage()` BUY → price increased, SELL → price decreased (Req 9.1)
    - Test slippage_bps=0 → no change (Req 9.3)
    - Test `_compute_commission()` per-share model with floor and cap (Req 9.2)
    - Test fill model NEXT_OPEN: entry at bar `t+1` open
    - Test fill model SAME_CLOSE: entry at bar `t` close
    - Test fill model LIMIT: fills when limit price in [low, high], cancels otherwise
    - Test LIMIT capital reservation returned on cancellation
    - Test PnL formula: long `(exit - entry) * qty - commission - slippage` and short `(entry - exit) * qty - commission - slippage` (Property 15)
    - _Requirements: Req 5.1–5.8, 7.1–7.5, 9.1–9.5, EC-3, EC-15_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Tasks 11.1–11.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_position_size or test_slippage or test_commission or test_fill_model"`
    - **Estimated Complexity**: High

  - [x]* 11.5 Write property test for Property 14 (Friction effect)
    - **Property 14: Friction effect** — for any simulation with at least one trade, running with `slippage_bps > 0` SHALL produce different PnL than `slippage_bps == 0`. Slippage is always adverse: BUY fills higher, SELL fills lower.
    - **Validates: Requirements 9.1**
    - Use Hypothesis to generate valid price, is_buy, and positive slippage_bps; verify slipped price is always worse than raw price for the trade direction
    - _Requirements: Req 9.1_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "property_14"`
    - **Estimated Complexity**: Low

- [x] 12. Verify Layer 4
  - Ensure all tests pass: `ruff check src/backtest/portfolio_simulator.py` & `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_position_size or test_slippage or test_commission or test_fill_model or property_14"` and verify 100% pass rate.

- [x] 13. Layer 5 — Exit handling (OCA bracket)
  - [x] 13.1 Implement `_evaluate_exit_conditions()` in `src/backtest/portfolio_simulator.py`
    - Method signature: `_evaluate_exit_conditions(self, position: OpenPosition, strategy: SimulationConfig, bar_data: dict[str, float], indicator_cache: dict[str, NDArray[np.float64]], bar_idx: int) -> tuple[bool, str, float]` — returns `(triggered, exit_type, exit_price)`
    - Evaluate in strict priority order: `exit_stop` → `exit_limit` → `exit_rule` (Req 8.1, 8.5)
    - For LONG positions:
      - `exit_stop` triggers when `bar_data["low"] <= position.stop_price` → fill at stop price (Req 8.2)
      - `exit_limit` triggers when `bar_data["high"] >= position.target_price` → fill at target price (Req 8.3)
    - For SHORT positions:
      - `exit_stop` triggers when `bar_data["high"] >= position.stop_price` → fill at stop price (Req 15.3)
      - `exit_limit` triggers when `bar_data["low"] <= position.target_price` → fill at target price (Req 15.3)
    - `exit_rule` (indicator-based conditional) → evaluate using same `_evaluate_entry_signal()` logic → close at bar's close price (Req 8.4)
    - Gap-through handling: if bar opens beyond stop or target, fill at the stop/target price (not gap open) (Req 8.8, EC-6)
    - Compute stop/target prices at entry time using ATR with configurable multipliers. For longs: stop = entry − ATR × mult, target = entry + ATR × mult. For shorts: reversed. Absolute prices take precedence when specified (Req 8.6)
    - If no exit conditions specified, return `(False, "", 0.0)` — position held until end-of-data (Req 8.7)
    - _Requirements: Req 8.1–8.8, 15.3, EC-6, EC-7_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 11.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: High

  - [x]* 13.2 Write unit tests for exit handling and property test for Property 13 (Exit priority)
    - Test stop-loss triggers for LONG when low ≤ stop price → fills at stop price
    - Test stop-loss triggers for SHORT when high ≥ stop price → fills at stop price (Req 15.3)
    - Test profit-target triggers for LONG when high ≥ target price → fills at target price
    - Test profit-target triggers for SHORT when low ≤ target price → fills at target price (Req 15.3)
    - Test exit_rule (indicator-based) triggers → closes at bar close
    - Test priority: when both stop and target breach in same bar → stop wins (EC-7, Req 8.5)
    - Test gap-through: bar opens beyond stop → fills at stop price, not gap open (EC-6, Req 8.8)
    - Test no exit conditions → position held (Req 8.7)
    - Test ATR-derived stop/target computation for longs and shorts (Req 8.6)
    - Test absolute price mode takes precedence over ATR-derived (Req 8.6)
    - **Property 13: Exit priority** — for any bar where multiple exit conditions trigger simultaneously, the chosen exit type SHALL follow: `stop` > `limit` > `rule`
    - **Validates: Requirements 8.1, 8.5**
    - _Requirements: Req 8.1–8.8, 15.3, EC-6, EC-7_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_exit or property_13"`
    - **Estimated Complexity**: High

- [x] 14. Verify Layer 5
  - Ensure all tests pass: `ruff check src/backtest/portfolio_simulator.py` & `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_exit or property_13"` and verify 100% pass rate.

- [x] 15. Checkpoint — All building blocks complete (data, signals, sizing, exits)
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_portfolio_simulator.py tests/unit/backtest/test_simulation_config.py tests/unit/backtest/test_simulation_trade_records.py -v`

- [x] 16. Layer 6 — Core simulation loop (`PortfolioSimulator.__init__()` and `run()`)
  - [x] 16.1 Implement `PortfolioSimulator.__init__()` in `src/backtest/portfolio_simulator.py`
    - Constructor signature: `__init__(self, parquet_store: ParquetStore, system_config: SystemConfig, registry_db_path: Path | None = None)`
    - Store injected dependencies as private attributes
    - No global singletons, no mutable global state
    - _Requirements: NFR-3.3, NFR-3.4_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 13.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: Low

  - [x] 16.2 Implement `PortfolioSimulator.run()` — the main simulation loop in `src/backtest/portfolio_simulator.py`
    - Method signature per design: `run(self, strategies, symbols, bar_size, sec_type, start_date, end_date, initial_capital, max_positions, max_positions_per_strategy, max_position_pct, label)`
    - Accept `strategies` as `list[SimulationConfig] | SimulationConfig` — wrap single config in list
    - Generate UUID4 `run_id`, record `started_at` timestamp
    - Phase 1: Validate configs (Pydantic already handles at instantiation)
    - Phase 2: Call `_load_and_validate_data()` (Req 1.5, 1.6)
    - Phase 3: Call `_align_dataframes()` (Req 1.7)
    - Phase 4: Call `_precompute_indicators()` (Req 3.7)
    - Phase 5: Main bar-by-bar loop from `warmup_end` to `num_bars`:
      - 5a. Evaluate EXIT conditions for all open positions; close positions, record trades, return capital (Req 1.2 — exits before entries)
      - 5b. Collect ENTRY candidates: for each strategy × symbol, check warmup (Req 3.3), check not already holding (Req 3.4), evaluate all entry_setup conditions with AND semantics (Req 2.3), score candidate via `_compute_ranking_score()` (Req 4.1)
      - 5c. Handle direction: for `"long"` → normal signal mapping; for `"short"` → invert; for `"both"` → generate both directions per Req 15.1, 15.4
      - 5d. RANK all candidates: sort by descending score, break ties by strategy name then symbol name (Req 4.4, 14.2)
      - 5e. Fill candidates in ranked order: check `max_positions` (Req 6.4), `max_positions_per_strategy` (Req 6.5), compute fill price per fill model, compute position size, check capital sufficiency (Req 6.7 — skip, don't reduce), deduct notional + commission from capital pool (Req 6.2), create `OpenPosition`, compute and store stop/target prices
      - 5f. Process pending LIMIT orders (Req 7.3)
      - 5g. Update equity curve: `cash + sum(position.quantity * close[symbol][bar_idx])` (Req 1.4)
    - Phase 6: Close all remaining positions at final bar's close (EC-8, Req 8.7), `exit_type = "end_of_data"`
    - Phase 7: Build `SIMULATION_TRADE_DTYPE` array from completed trades list
    - Phase 8: Per-trade invariant assertions (Req 10.5): `entry_bar >= 0`, `entry_bar < exit_bar`, `entry_price > 0`, `exit_price > 0`, `quantity > 0`
    - Record `completed_at` timestamp and `duration_seconds`
    - _Requirements: Req 1.1–1.8, 2.3, 3.3, 3.4, 4.1–4.4, 5.1–5.6, 6.1–6.7, 7.1–7.4, 8.1–8.8, 10.5, 14.1–14.4, 15.1–15.4, EC-4, EC-5, EC-8_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 16.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: High

  - [x]* 16.3 Write unit tests for full simulation runs with synthetic data
    - Test SMA crossover simulation on synthetic OHLCV data → produces non-zero trades with correct PnL sign for winning/losing trades (AC-01)
    - Test multi-strategy run: two strategies sharing capital pool produce independent trade lists with correct per-strategy PnL (AC-13, Req 14.4)
    - Test capital constraint: $10K capital with many signals takes fewer positions than $1M (AC-04)
    - Test `max_positions` enforcement: never exceeds limit at any bar (AC-18)
    - Test `max_positions_per_strategy` limit
    - Test end-of-data closure: open positions closed at final bar's close with `exit_type="end_of_data"` (EC-8)
    - Test single bar data → no signals (EC-12)
    - Test insufficient warmup → no signals for that symbol (EC-2)
    - Test short selling: short entries produce positive PnL when price falls and negative when rises (AC-14, Req 15.2)
    - Test direction `"both"`: generates both long and short signals, prevents simultaneous long+short for same (strategy, symbol) pair (Req 15.4)
    - Test multi-strategy same-symbol opposing positions coexist (Req 14.1, EC-13)
    - _Requirements: Req 1.1–1.8, 6.4, 8.7, 14.1–14.4, 15.1–15.4, EC-2, EC-4, EC-5, EC-8, EC-12, EC-13_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 16.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_run"`
    - **Estimated Complexity**: High

  - [x]* 16.4 Write property tests for Properties 1, 3, 4, 7, 9, 10, 11, 12, 16 (core simulation invariants)
    - **Property 1: Determinism** — two identical runs produce byte-identical equity curves and trade records
    - **Validates: Requirements 1.8**
    - **Property 3: Equity invariant** — for any bar t, `equity[t] == cash + sum(position.quantity * close[symbol][t])`
    - **Validates: Requirements 1.4**
    - **Property 4: Exit-before-entry capital reuse** — capital freed by exits at bar t is available for entries at bar t
    - **Validates: Requirements 1.2**
    - **Property 7: Single position per pair** — at most one open position per (strategy_name, symbol) pair at any bar
    - **Validates: Requirements 3.4**
    - **Property 9: Position size cap** — `position_notional <= max_position_pct / 100.0 * equity_at_entry`
    - **Validates: Requirements 5.3, 6.6**
    - **Property 10: Max positions limit** — total open positions never exceed `max_positions`
    - **Validates: Requirements 6.4**
    - **Property 11: Capital sufficiency** — for any filled entry, notional + costs <= available capital
    - **Validates: Requirements 6.7**
    - **Property 12: No lookahead (NEXT_OPEN)** — for NEXT_OPEN fills, `entry_bar > signal_bar`
    - **Validates: Requirements 7.2**
    - **Property 16: Trade record invariants** — for all trades: `entry_bar >= 0`, `entry_bar < exit_bar`, `entry_price > 0`, `exit_price > 0`, `quantity > 0`
    - **Validates: Requirements 10.5**
    - Use Hypothesis custom strategies `st_ohlcv_dataframe(min_bars, max_bars)` and `st_simulation_config()` to generate valid inputs, run simulation, assert invariants on output
    - _Requirements: Req 1.2, 1.4, 1.8, 3.4, 5.3, 6.4, 6.6, 6.7, 7.2, 10.5_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 16.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "property_1 or property_3 or property_4 or property_7 or property_9 or property_10 or property_11 or property_12 or property_16"`
    - **Estimated Complexity**: High

- [x] 17. Verify Layer 6
  - Ensure all tests pass: `ruff check src/backtest/portfolio_simulator.py` & `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_run or property_1 or property_3 or property_4 or property_7 or property_9 or property_10 or property_11 or property_12 or property_16"` and verify 100% pass rate.

- [x] 18. Checkpoint — Core simulation loop complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_portfolio_simulator.py tests/unit/backtest/test_simulation_config.py tests/unit/backtest/test_simulation_trade_records.py -v`

- [x] 19. Layer 7 — Persistence and metrics integration
  - [x] 19.1 Implement `_persist_run()` and `MetricsCalculator` integration in `src/backtest/portfolio_simulator.py`
    - `_persist_run(self, result: SimulationResult) -> bool` — INSERT into `simulation_runs` table in `strategy_registry.sqlite`
    - Create table via `CREATE TABLE IF NOT EXISTS simulation_runs (...)` with schema per design: `run_id TEXT PRIMARY KEY`, `run_label TEXT`, `started_at TEXT NOT NULL`, `completed_at TEXT NOT NULL`, `duration_seconds REAL NOT NULL`, `config_json TEXT NOT NULL`, `symbols_json TEXT NOT NULL`, `bar_size TEXT NOT NULL`, `sec_type TEXT NOT NULL`, `start_date TEXT`, `end_date TEXT`, `initial_capital REAL NOT NULL`, `final_equity REAL NOT NULL`, `num_trades INTEGER NOT NULL`, `metrics_json TEXT NOT NULL`, `status TEXT NOT NULL DEFAULT 'completed'`, `error_message TEXT`
    - INSERT-only: new UUID4 per run, never overwrite (Req 11.3)
    - `config_json` = JSON array of `SimulationConfig.model_dump()` dicts
    - `symbols_json` = JSON array of symbol strings
    - `metrics_json` = JSON dict from `MetricsCalculator.compute_all()`
    - If SQLite persistence fails → log WARNING, set `persisted=False`, return `False` (Req 11.4, EC-14)
    - Integrate `MetricsCalculator.compute_all(equity_curve, trade_pnls, trade_records, bar_duration_minutes)` to compute Sharpe, Sortino, Calmar, etc. (Req 12.1)
    - Derive `bar_duration_minutes` from `bar_size` via `BAR_SIZE_MINUTES` from `src/core/const.py` (Req 12.1)
    - Compute per-strategy metrics by filtering trades per `strategy_name` and calling `MetricsCalculator` per subset
    - Wire metrics + persistence into the tail of `PortfolioSimulator.run()`: compute metrics → build `SimulationResult` → persist → return
    - _Requirements: Req 11.1–11.4, 12.1–12.3, EC-14_
    - **Files Modified**: `src/backtest/portfolio_simulator.py`
    - **Dependencies**: Task 16.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/portfolio_simulator.py`
    - **Estimated Complexity**: High

  - [x]* 19.2 Write unit tests for persistence and metrics integration
    - Test `_persist_run()` with in-memory SQLite (`:memory:`) → row appears in `simulation_runs` table (AC-11)
    - Test `_persist_run()` with same result twice → two distinct rows (UUID uniqueness, Req 11.3)
    - Test SQLite failure → returns `False`, logs WARNING, `result.persisted == False` (EC-14)
    - Test metrics integration: `MetricsCalculator.compute_all()` returns valid dict (AC-15)
    - Test per-strategy metrics are computed for multi-strategy runs
    - Test zero trades → empty metrics with defaults, no crash (Req 10.6)
    - _Requirements: Req 11.1–11.4, 12.1–12.3, EC-14_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 19.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_persist or test_metrics"`
    - **Estimated Complexity**: Medium

  - [x]* 19.3 Write property test for Property 19 (Run ID uniqueness)
    - **Property 19: Run ID uniqueness** — for any two calls to `PortfolioSimulator.run()`, the returned `run_id` values SHALL be distinct UUID4 strings
    - **Validates: Requirements 11.3**
    - Run simulation twice with identical inputs, assert `result1.run_id != result2.run_id` and both are valid UUID4 format
    - _Requirements: Req 11.3_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 19.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "property_19"`
    - **Estimated Complexity**: Low

- [x] 20. Verify Layer 7
  - Ensure all tests pass: `ruff check src/backtest/portfolio_simulator.py` & `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_persist or test_metrics or property_19"` and verify 100% pass rate.

- [x] 21. Layer 8 — CLI integration and public exports
  - [x] 21.1 Add `simulate` subcommand to `src/cli/research/commands.py`
    - Add `simulate` parser to `_build_parser()` with arguments: `--config` (required, path to YAML config file), `--symbols` (required, comma-separated), `--bar-size` (required), `--sec-type` (default "STK", choices `["STK", "FUT", "OPT", "CASH"]`), `--start` (optional YYYYMMDD), `--end` (optional YYYYMMDD), `--capital` (default 100000, float), `--label` (optional string), `--max-positions` (default 20, int), `--max-positions-per-strategy` (optional int), `--max-position-pct` (default 100.0, float)
    - Implement `_cmd_simulate(args, config)` handler:
      - Load YAML file via `yaml.safe_load()` exclusively (Req 13.6, AC-20) — reject unsafe loaders
      - Parse YAML: mapping → single `SimulationConfig`, sequence → list of `SimulationConfig`s (Req 13.2)
      - Handle missing/unreadable/invalid config → log error, `sys.exit(1)` (Req 13.4)
      - Instantiate `PortfolioSimulator` with `ParquetStore` and `SystemConfig`
      - Call `simulator.run()` with CLI arguments
      - Log summary table at INFO: run label, num trades, total return, Sharpe, max drawdown, final equity (Req 13.3)
      - Return exit code 0 on success, 1 on error (Req 13.5)
    - Add `simulate` to command dispatch in `main()`
    - _Requirements: Req 13.1–13.6_
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: Task 19.1 must be complete
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: Medium

  - [x] 21.2 Add backward-compatible re-export to `research.py` and update `src/backtest/__init__.py`
    - Add `_cmd_simulate` to the re-export block in `research.py` (for backward-compatible test imports)
    - Update `src/backtest/__init__.py`: import and add to `__all__` the new public names: `PortfolioSimulator`, `SimulationConfig`, `SimulationResult`, `IndicatorRef`, `IndicatorCondition`, `ExitStopConfig`, `ExitLimitConfig`, `RankingConfig`, `LimitPriceConfig`, `OpenPosition`, `SIMULATION_TRADE_DTYPE`, `to_trade_records`, `to_trade_pnls`, `to_trade_analysis_input` (maintain alphabetical order)
    - Update `src/core/errors.__all__` if not already done in Task 1.1 — ensure `SimulationError` is in the list
    - _Requirements: NFR-3.2_
    - **Files Modified**: `research.py`, `src/backtest/__init__.py`, `src/core/errors.py` (if needed)
    - **Dependencies**: Task 21.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/__init__.py research.py`
    - **Estimated Complexity**: Low

  - [x]* 21.3 Write unit tests for CLI argument parsing and YAML loading
    - Test `_build_parser()` includes `simulate` subcommand with all required/optional arguments
    - Test `_cmd_simulate()` with valid YAML config (single mapping) → exit 0 (AC-12)
    - Test `_cmd_simulate()` with valid YAML config (sequence of configs) → multi-strategy run
    - Test `_cmd_simulate()` with missing config file → exit 1 (Req 13.4)
    - Test `_cmd_simulate()` with invalid YAML (bad syntax) → exit 1
    - Test `_cmd_simulate()` with YAML that fails `SimulationConfig` validation → exit 1 (EC-9)
    - Test YAML loaded with `yaml.safe_load()` only (AC-20)
    - _Requirements: Req 13.1–13.6_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 21.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_cli"`
    - **Estimated Complexity**: Medium

- [x] 22. Verify Layer 8
  - Ensure all tests pass: `ruff check src/backtest/__init__.py src/cli/research/commands.py research.py` & `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "test_cli"` and verify 100% pass rate.

- [x] 23. Layer 9 — Final verification and deferred property tests
  - [x] 23.1 Run deferred property tests (Properties 6, 18)
    - Execute Property 6 (warmup suppression) — verify via full simulation unit tests that no signal fires before warmup end (already implicitly tested in 16.3 but confirm as explicit property assertion)
    - Execute Property 18 (extra columns invariance) — the test defined in task 6.6, now runnable with the full loop
    - _Requirements: Req 3.3, 1.6_
    - **Files Modified**: `tests/unit/backtest/test_portfolio_simulator.py`
    - **Dependencies**: Task 22 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_portfolio_simulator.py -v -k "property_6 or property_18"`
    - **Estimated Complexity**: Medium

  - [x] 23.2 Full test suite, coverage, linting, and import isolation
    - Run full test suite: `pytest tests/unit/backtest/test_portfolio_simulator.py tests/unit/backtest/test_simulation_config.py tests/unit/backtest/test_simulation_trade_records.py -v --tb=short`
    - Run coverage: `pytest tests/unit/backtest/test_portfolio_simulator.py tests/unit/backtest/test_simulation_config.py tests/unit/backtest/test_simulation_trade_records.py --cov=src/backtest/portfolio_simulator --cov-report=term-missing` — target ≥ 80% line coverage (NFR-2.1)
    - Run linting: `ruff check src/backtest/portfolio_simulator.py src/cli/research/commands.py` — zero violations (NFR-3.1)
    - Run formatting: `ruff format --check src/backtest/portfolio_simulator.py` — zero violations (NFR-3.1)
    - Run import isolation: `lint-imports` — verify `src/backtest/portfolio_simulator.py` has no forbidden imports from `src/gateway/`, `src/execution/`, `src/dashboard/`, `src/notifications/` (NFR-3.2)
    - Verify import isolation property: import `src.backtest.portfolio_simulator` and inspect `sys.modules` for forbidden prefixes
    - _Requirements: NFR-1 through NFR-5_
    - **Files Modified**: None (verification only)
    - **Dependencies**: Task 23.1 must be complete
    - **Testing Criteria**: All commands pass with zero failures/violations
    - **Estimated Complexity**: Low

- [x] 24. Final checkpoint — Feature 9.7 complete
  - Ensure all tests pass, ask the user if questions arise.
  - Full verification: `pytest tests/unit/backtest/test_portfolio_simulator.py tests/unit/backtest/test_simulation_config.py tests/unit/backtest/test_simulation_trade_records.py -v && ruff check src/backtest/portfolio_simulator.py && ruff format --check src/backtest/portfolio_simulator.py`

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from the design document (Properties 1–19)
- Unit tests validate specific examples and edge cases (EC-1 through EC-18)
- All 15 requirements are covered: Req 1 (Layer 2+6), Req 2 (Layer 1), Req 3 (Layer 3), Req 4 (Layer 3), Req 5 (Layer 4), Req 6 (Layer 6), Req 7 (Layer 4), Req 8 (Layer 5), Req 9 (Layer 4), Req 10 (Layer 1), Req 11 (Layer 7), Req 12 (Layer 7), Req 13 (Layer 8), Req 14 (Layer 6), Req 15 (Layer 6)
- All 19 correctness properties are mapped: P1 (16.4), P2 (3.7), P3 (16.4), P4 (16.4), P5 (8.4), P6 (23.1), P7 (16.4), P8 (8.5), P9 (16.4), P10 (16.4), P11 (16.4), P12 (16.4), P13 (13.2), P14 (11.5), P15 (11.4), P16 (16.4), P17 (3.9), P18 (6.6/23.1), P19 (19.3)
- The implementation language is Python (design document uses Python throughout)
- `MockParquetStore` for all tests — no file system interaction in unit tests
- SQLite persistence tested with `":memory:"` connections

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.3", "1.4"] },
    { "id": 1, "tasks": ["3.1"] },
    { "id": 2, "tasks": ["3.2", "3.4"] },
    { "id": 3, "tasks": ["3.3", "3.5"] },
    { "id": 4, "tasks": ["3.6", "3.7", "3.8", "3.9"] },
    { "id": 5, "tasks": ["6.1"] },
    { "id": 6, "tasks": ["6.2", "6.4"] },
    { "id": 7, "tasks": ["6.3", "6.5"] },
    { "id": 8, "tasks": ["8.1"] },
    { "id": 9, "tasks": ["8.2", "8.3", "8.4"] },
    { "id": 10, "tasks": ["8.5"] },
    { "id": 11, "tasks": ["11.1"] },
    { "id": 12, "tasks": ["11.2", "11.5"] },
    { "id": 13, "tasks": ["11.3"] },
    { "id": 14, "tasks": ["11.4", "13.1"] },
    { "id": 15, "tasks": ["13.2"] },
    { "id": 16, "tasks": ["16.1"] },
    { "id": 17, "tasks": ["16.2"] },
    { "id": 18, "tasks": ["16.3", "16.4", "19.1"] },
    { "id": 19, "tasks": ["19.2", "19.3", "6.6"] },
    { "id": 20, "tasks": ["21.1"] },
    { "id": 21, "tasks": ["21.2", "21.3"] },
    { "id": 22, "tasks": ["23.1"] },
    { "id": 23, "tasks": ["23.2"] }
  ]
}
```

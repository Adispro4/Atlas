# Implementation Plan: MAE/MFE Trade Analysis (Feature 9.5)

## Overview

Leaf-first implementation of the MAE/MFE Trade Analysis feature. Layer 0 contains pure-leaf modules with no internal dependencies (error class, empty test files); Layer 1 builds Pydantic data models, module constants, and the `INDICATOR_DISPATCH` table; Layer 2 implements the core `TradeAnalyzer` class (constructor, vectorized excursion computation, finer-resolution re-mapping, entry-factor dispatch, aggregate statistics); Layer 3 implements the four adapter functions (`adapt_from_numpy`, `adapt_from_zipline`, `adapt_from_adhoc`, `adapt_from_csv`); Layer 4 adds chart generation (scatter + histogram plots with regression) and persistence (JSON + SQLite); Layer 5 wires the full `analyze()` orchestration method; Layer 6 implements CLI integration (`_cmd_trade_analysis`) and public package exports. Property-based tests (Hypothesis) validate the 13 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Leaf modules (no internal dependencies)
  - [x] 1.1 Add `TradeAnalysisError` to `src/core/errors.py`
    - Add `TradeAnalysisError(Exception)` with `message: str` field and `__init__(self, message: str)` constructor, following the exact pattern of `StressTestError`
    - Docstring: covers invalid trade data, indicator configuration errors, persistence failures, and general MAE/MFE orchestration errors
    - Update the module-level `__all__` list to include `TradeAnalysisError` (maintain alphabetical order)
    - _Requirements: Req 12.1, 12.2_
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Create empty test file `tests/unit/backtest/test_trade_analysis.py`
    - Empty test module to establish test infrastructure for MAE/MFE trade analysis unit tests
    - Add module docstring: `"""Unit tests for MAE/MFE trade analysis (Feature 9.5)."""`
    - _Requirements: N/A (test infrastructure)_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_trade_analysis"`
    - **Estimated Complexity**: Low

  - [x] 1.3 Create empty test file `tests/unit/backtest/test_trade_analysis_properties.py`
    - Empty test module to establish test infrastructure for MAE/MFE property-based tests
    - Add module docstring: `"""Property-based tests for MAE/MFE trade analysis (Feature 9.5)."""`
    - _Requirements: N/A (test infrastructure)_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis_properties.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_trade_analysis_properties"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all tests pass: `ruff check src/core/errors.py` and verify zero violations.

- [x] 3. Layer 1 — Pydantic models, constants, and indicator dispatch table
  - [x] 3.1 Create `src/backtest/trade_analysis.py` with module constants, logger, and `TradeRecord` model
    - Create `src/backtest/trade_analysis.py` module with module docstring
    - Define `__all__` exporting: `AggregateStats`, `EntryFactorConfig`, `ExcursionRecord`, `TradeAnalysisResult`, `TradeAnalyzer`, `TradeRecord`, `adapt_from_adhoc`, `adapt_from_csv`, `adapt_from_numpy`, `adapt_from_zipline`
    - Define module-level constants: `_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}`, `_STRATEGY_NAME_PATTERN`, `_CSV_MAX_SIZE_BYTES = 100 * 1024 * 1024`, `_CSV_REQUIRED_COLUMNS`, `_VALID_VALUE_MODES`
    - Set up `logger = logging.getLogger(__name__)` at module level
    - Import `BAR_PERIOD_SECONDS`, `VALID_BAR_SIZES`, `BAR_SIZE_MINUTES` from `src.core.const`
    - Import `TradeAnalysisError` from `src.core.errors`
    - Import `TRADE_RECORD_DTYPE` from `src.backtest._numpy_fallback`
    - Implement `TradeRecord(BaseModel)` with `model_config = {"frozen": True, "strict": True}`: `entry_bar: int = Field(ge=0)`, `exit_bar: int = Field(ge=0)`, `entry_price: float = Field(gt=0)`, `exit_price: float = Field(gt=0)`, `side: Literal["LONG", "SHORT"]`, `pnl: float`, `quantity: float = Field(gt=0)`, `position_size: float | None = Field(default=None, gt=0)`
    - Add `model_validator(mode="after")` enforcing `entry_bar < exit_bar` with descriptive error
    - Add `model_validator(mode="after")` enforcing `entry_price`, `exit_price`, `pnl`, and `quantity` are finite (not NaN/Inf)
    - _Requirements: Req 1.1–1.7_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement `EntryFactorConfig` and `ExcursionRecord` models in `src/backtest/trade_analysis.py`
    - Implement `EntryFactorConfig(BaseModel)` with `model_config = {"frozen": True, "strict": True}`: `indicator_name: str`, `params: dict[str, int | float] = Field(default_factory=dict)`, `output_index: int = Field(default=0, ge=0)`
    - Implement `ExcursionRecord(BaseModel)` with `model_config = {"frozen": True}`: `entry_bar`, `exit_bar`, `entry_price`, `exit_price`, `side`, `pnl`, `quantity`, `duration_bars` (int), `mae_price`, `mfe_price`, `mae_dollar`, `mfe_dollar`, `mae_pct_entry`, `mfe_pct_entry`, `mae_pct_position`, `mfe_pct_position` (all float), `entry_factor_value: float | None = None`
    - _Requirements: Req 5.1–5.4, 8.1, 9.1_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Implement `AggregateStats` and `TradeAnalysisResult` models in `src/backtest/trade_analysis.py`
    - Implement `AggregateStats(BaseModel)` with `model_config = {"frozen": True}`: 7 fields (`mean`, `median`, `std`, `pct_10`, `pct_25`, `pct_75`, `pct_90`) all typed `float | None = None`
    - Implement `TradeAnalysisResult(BaseModel)` with `model_config = {"frozen": True}` and all fields per the design: `run_id`, `strategy_name`, `symbol`, `bar_size`, `price_bar_size` (optional), `value_mode`, `analysis_start`, `analysis_end`, `total_trade_count`, `qualifying_trade_count`, `skipped_trade_count`, `excursion_records: list[ExcursionRecord]`, `mae_stats: AggregateStats`, `mfe_stats: AggregateStats`, `optimal_stop_distance` (optional), `optimal_target_distance` (optional), `chart_files: list[str]`, `entry_factor_config` (optional), `created_at`, `computation_seconds`
    - _Requirements: Req 9.1–9.4_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Medium

  - [x] 3.4 Define `INDICATOR_DISPATCH` table in `src/backtest/trade_analysis.py`
    - Define module-level `INDICATOR_DISPATCH: dict[str, tuple]` with entries for all 10 indicators: `sma`, `ema`, `rsi`, `macd`, `bollinger_bands`, `atr`, `adx`, `stochastic`, `vwap`, `obv`
    - Each entry: `(function_ref, input_columns_list, is_multi_output, num_outputs)` per design
    - Indicator imports are at module level from `src.indicators.core` (NOT deferred) since `INDICATOR_DISPATCH` is a module-level constant. The `_compute_entry_factors()` method will use the pre-built table.
    - Resolution via `eval()`/`exec()`/`compile()` is strictly prohibited per `tech_constraints.md` §3
    - _Requirements: Req 8.1, 8.5, 8.7_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Low

  - [x]* 3.5 Write unit tests for model construction, validation, and frozen immutability
    - Test `TradeRecord` valid construction with all required fields
    - Test `TradeRecord` frozen (mutation raises error)
    - Test `TradeRecord` rejects `entry_bar >= exit_bar` with descriptive error (Req 1.2)
    - Test `TradeRecord` rejects negative entry_bar or exit_bar (Req 1.2)
    - Test `TradeRecord` rejects non-positive entry_price, exit_price, quantity (Req 1.3)
    - Test `TradeRecord` rejects NaN/Inf in entry_price, exit_price, pnl, quantity (Req 1.3)
    - Test `TradeRecord` rejects invalid side values (not "LONG" or "SHORT") (Req 1.6)
    - Test `TradeRecord` accepts `position_size=None` (Req 1.4)
    - Test `TradeRecord` rejects non-positive or non-finite position_size (Req 1.5)
    - Test `EntryFactorConfig` valid construction, output_index default=0
    - Test `EntryFactorConfig` rejects negative output_index
    - Test `ExcursionRecord` frozen immutability
    - Test `AggregateStats` all-None defaults
    - Test `TradeAnalysisResult` valid construction with all required fields
    - Test `TradeAnalysisResult` frozen immutability
    - Test `INDICATOR_DISPATCH` contains all 10 expected indicator names
    - _Requirements: Req 1.1–1.7, 5.4, 8.1, 9.1_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis.py`
    - **Dependencies**: Tasks 3.1–3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_trade_analysis.py -v -k "test_model"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/backtest/trade_analysis.py` & `pytest tests/unit/backtest/test_trade_analysis.py -v` and verify 100% pass rate.

- [x] 5. Checkpoint — Models and constants complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_trade_analysis.py -v`

- [x] 6. Layer 2 — Core computation engine (TradeAnalyzer)
  - [x] 6.1 Implement `TradeAnalyzer.__init__()` constructor in `src/backtest/trade_analysis.py`
    - Constructor accepts: `registry_db_path: Path | None = None`, `output_dir: Path | None = None`
    - Store both as instance attributes for later use by persistence and charting
    - Follows the `MonteCarloSimulator` constructor-injection pattern: persistence and charting are optional — pass `None` to skip
    - _Requirements: Req 9.2, 9.3, 12.1_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Low

  - [x] 6.2 Implement `_compute_excursions()` in `src/backtest/trade_analysis.py`
    - Accept `trades: list[TradeRecord]`, `high: NDArray[np.float64]`, `low: NDArray[np.float64]`, `n_bars: int`
    - Return `list[ExcursionRecord | None]` parallel to `trades` — `None` for skipped trades
    - Extract high/low arrays once, then slice per trade using `high[entry_bar : exit_bar + 1]` (inclusive both ends)
    - Skip trade if `entry_bar >= n_bars` or `exit_bar >= n_bars` — log WARNING with `_DOMAIN` (Req 3.7)
    - Skip trade if ALL high/low values in holding period are NaN — log WARNING (tolerant NaN approach per design D-3)
    - Use `np.nanmin` / `np.nanmax` for excursion computation to skip individual NaN bars (NFR-2)
    - Side-aware computation: LONG MAE = `max(0.0, entry_price - nanmin(low_slice))`, LONG MFE = `max(0.0, nanmax(high_slice) - entry_price)`; SHORT MAE = `max(0.0, nanmax(high_slice) - entry_price)`, SHORT MFE = `max(0.0, entry_price - nanmin(low_slice))` (Req 3.1–3.4)
    - Compute all three value modes for each trade: price diff, dollar (× quantity), percent_entry (÷ entry_price × 100), percent_position (÷ position_notional × 100) (Req 5.1–5.3)
    - Compute `position_size = entry_price × quantity` when `position_size is None` (Req 1.4)
    - Clamp all excursion values to floor of `0.0` to account for floating-point rounding
    - All computation uses `numpy.float64` per `tech_constraints.md` §1
    - _Requirements: Req 1.4, 3.1–3.8, 5.1–5.4, NFR-1, NFR-2_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: High

  - [x] 6.3 Implement `_remap_to_finer_resolution()` in `src/backtest/trade_analysis.py`
    - Accept `trades: list[TradeRecord]`, `coarse_df: pd.DataFrame`, `fine_df: pd.DataFrame`, `coarse_bar_size: str`
    - Return `tuple[NDArray[np.float64], NDArray[np.float64], list[tuple[int, int]]]` — (fine_high, fine_low, mapped_ranges)
    - Look up `BAR_PERIOD_SECONDS[coarse_bar_size]` for coarse bar duration
    - For each trade: compute time span from coarse entry bar timestamp through coarse exit bar timestamp + coarse duration (exclusive end)
    - Find all fine-resolution bars within the time span using DatetimeIndex boolean masking
    - If zero fine bars in span → append `(-1, -1)` marker and log WARNING (Req 4.6)
    - Use first and last fine bars as mapped entry/exit indices
    - _Requirements: Req 4.1–4.6_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: High

  - [x] 6.4 Implement `_compute_entry_factors()` in `src/backtest/trade_analysis.py`
    - Accept `trades: list[TradeRecord]`, `price_df: pd.DataFrame`, `config: EntryFactorConfig`
    - Return `list[float | None]` parallel to trades — `None` for NaN (warmup period)
    - Look up indicator in `INDICATOR_DISPATCH` by `config.indicator_name`
    - Raise `TradeAnalysisError` if name not in dispatch table (Req 8.6)
    - Extract input arrays via `DataFrameAdapter.extract(price_df, col)` for each required column per `contracts.md` §3
    - Call indicator function with extracted arrays and `**config.params`
    - For multi-output indicators: validate `config.output_index < num_outputs`, raise `TradeAnalysisError` if out of range, select the appropriate output array
    - Extract value at each trade's `entry_bar` index — if NaN, assign `None` (Req 8.4)
    - Wrap indicator call in try/except to catch parameter validation failures and raise `TradeAnalysisError` (Req 8.6)
    - _Requirements: Req 8.1–8.7_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 3.4 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Medium

  - [x] 6.5 Implement `_compute_aggregate_stats()` in `src/backtest/trade_analysis.py`
    - Accept `values: NDArray[np.float64]`
    - Return `AggregateStats` model
    - Filter out NaN/Inf values before computation
    - If no valid values remain, return `AggregateStats()` with all fields `None`
    - Compute mean, median (`np.median`), std (`np.std(ddof=1)`), and percentiles (10th, 25th, 75th, 90th via `np.percentile`)
    - _Requirements: Req 9.1_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Low

  - [x]* 6.6 Write property tests for Properties 1–6 (excursion invariants and value modes)
    - **Property 1: MAE Non-Negativity Invariant** — for any valid trade (LONG or SHORT) and OHLCV data with at least one non-NaN bar, computed MAE ≥ 0
    - **Validates: Requirements 3.1, 3.3**
    - **Property 2: MFE Non-Negativity Invariant** — for any valid trade (LONG or SHORT) and OHLCV data with at least one non-NaN bar, computed MFE ≥ 0
    - **Validates: Requirements 3.2, 3.4**
    - **Property 3: MAE Upper Bound for LONG Trades** — for any LONG trade with entry price P and non-negative lows, MAE (price units) ≤ P
    - **Validates: Requirements 3.1**
    - **Property 4: MFE Consistency with Trade PnL** — for any profitable LONG trade (exit > entry), MFE (price units) ≥ exit_price − entry_price
    - **Validates: Requirements 3.2**
    - **Property 5: Side Symmetry (Metamorphic)** — for same entry price and price data, LONG MAE == SHORT MFE and LONG MFE == SHORT MAE within `math.isclose(rel_tol=1e-9)`
    - **Validates: Requirements 3.1, 3.2, 3.3, 3.4**
    - **Property 6: Value Mode Round-Trip** — for any trade, `mae_dollar / quantity == mae_price` and `mfe_dollar / quantity == mfe_price` within `math.isclose(rel_tol=1e-9)`
    - **Validates: Requirements 5.1, 5.2, 5.3**
    - Use Hypothesis `st.floats()`, `st.integers()`, `st.lists()` for generating random trades and price data
    - Minimum 100 examples per property via `@settings(max_examples=100)`
    - _Requirements: Req 3.1–3.4, 5.1–5.3_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis_properties.py`
    - **Dependencies**: Tasks 6.1, 6.2, 6.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_trade_analysis_properties.py -v -k "property_1 or property_2 or property_3 or property_4 or property_5 or property_6"`
    - **Estimated Complexity**: High

  - [x]* 6.7 Write unit tests for excursion computation edge cases
    - Test LONG trade MAE/MFE with known price data (hand-computed expected values)
    - Test SHORT trade MAE/MFE with known price data (hand-computed expected values)
    - Test trade with entry_bar or exit_bar out of bounds → skipped with WARNING (Req 3.7)
    - Test trade where ALL high/low in holding period are NaN → skipped (design D-3)
    - Test trade with SOME NaN bars in holding period → nanmin/nanmax applied correctly (NFR-2)
    - Test single-bar holding period (entry_bar = N, exit_bar = N+1) → valid excursion from 2 bars
    - Test position_size=None → computed as entry_price × quantity (Req 1.4)
    - Test all three value modes computed correctly for known inputs (Req 5.1–5.3)
    - Test finer-resolution re-mapping with known coarse/fine DataFrames (Req 4.4)
    - Test finer-resolution with zero fine bars in mapped span → trade skipped (Req 4.6)
    - Test entry factor with SMA indicator and known data → correct value at entry bar (Req 8.2–8.3)
    - Test entry factor NaN at entry bar within warmup period → None assigned (Req 8.4)
    - Test entry factor with invalid indicator name → TradeAnalysisError (Req 8.6)
    - Test entry factor with invalid params → TradeAnalysisError (Req 8.6)
    - Test entry factor with multi-output indicator (MACD) and output_index selection (Req 8.1)
    - Test aggregate stats with known values → mean/median/std/percentiles match numpy (Req 9.1)
    - Test aggregate stats with all-NaN input → all fields None
    - _Requirements: Req 1.4, 3.1–3.8, 4.4, 4.6, 5.1–5.3, 8.1–8.6, 9.1, NFR-2_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis.py`
    - **Dependencies**: Tasks 6.1–6.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_trade_analysis.py -v -k "test_excursion or test_remap or test_entry_factor or test_aggregate"`
    - **Estimated Complexity**: High

- [x] 7. Verify Layer 2
  - Ensure all tests pass: `ruff check src/backtest/trade_analysis.py` & `pytest tests/unit/backtest/test_trade_analysis.py tests/unit/backtest/test_trade_analysis_properties.py -v` and verify 100% pass rate.

- [x] 8. Checkpoint — Core computation engine complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_trade_analysis.py tests/unit/backtest/test_trade_analysis_properties.py -v`

- [x] 9. Layer 3 — Adapter functions
  - [x] 9.1 Implement `adapt_from_numpy()` in `src/backtest/trade_analysis.py`
    - Accept `trade_records: NDArray` (TRADE_RECORD_DTYPE), `close_prices: NDArray[np.float64]`, `side: str | list[str]`, `quantity: float = 1.0`
    - Return `list[TradeRecord]`
    - Validate `trade_records.dtype` matches `TRADE_RECORD_DTYPE` — raise `TradeAnalysisError` if mismatch
    - Validate `close_prices` length > max `exit_bar` in records — raise `TradeAnalysisError` if insufficient (Req 2.6)
    - For each record: validate NaN/Inf in numeric fields, non-positive entry/exit prices, `entry_bar >= exit_bar` — raise `TradeAnalysisError` identifying problematic record index and field (Req 2.6)
    - Handle `side` as uniform string or per-trade list — broadcast if single string
    - Set `quantity` from parameter (TRADE_RECORD_DTYPE has no quantity field), compute `position_size = entry_price × quantity` (Req 2.1)
    - Return empty list for zero-length input array without error (Req 2.5)
    - _Requirements: Req 2.1, 2.5, 2.6_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Medium

  - [x] 9.2 Implement `adapt_from_zipline()` and `adapt_from_adhoc()` in `src/backtest/trade_analysis.py`
    - Both delegate to `adapt_from_numpy()` — same `TRADE_RECORD_DTYPE` source format (Req 2.2, 2.3)
    - `adapt_from_zipline()` accepts same parameters, docstring clarifies VectorbtPortfolioAdapter context
    - `adapt_from_adhoc()` accepts same parameters, docstring clarifies AdhocBacktestResult context and notes the result model does not expose individual trade records
    - _Requirements: Req 2.2, 2.3_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Low

  - [x] 9.3 Implement `adapt_from_csv()` in `src/backtest/trade_analysis.py`
    - Accept `csv_path: Path`
    - Return `list[TradeRecord]`
    - Safety constraint 1: validate path resolves to existing regular file (not directory, symlink outside project, device) — raise `TradeAnalysisError` (Req 2.7)
    - Safety constraint 2: validate file size ≤ 100 MB — raise `TradeAnalysisError` (Req 2.7)
    - Safety constraint 3: read first line, validate CSV header contains all required columns (`entry_bar, exit_bar, entry_price, exit_price, side, pnl, quantity`) — raise `TradeAnalysisError` naming missing column (Req 2.7)
    - Extra columns beyond the required set silently ignored (Req 2.4)
    - Parse each row, validate numeric fields for NaN/Inf, non-positive prices, `entry_bar >= exit_bar` — raise `TradeAnalysisError` identifying record index and field (Req 2.6)
    - Return empty list for zero-row CSV (after header) without error (Req 2.5)
    - Use `pathlib.Path` for all path operations (NFR-4)
    - _Requirements: Req 2.4, 2.5, 2.6, 2.7, NFR-4_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.4 Write property tests for Properties 7–8 (adapter round-trips)
    - **Property 7: Adapter Round-Trip (NumPy)** — for any valid `TRADE_RECORD_DTYPE` structured array with non-NaN, non-Inf, positive prices, and `entry_bar < exit_bar`, converting via `adapt_from_numpy()` and extracting `entry_bar`, `exit_bar`, `entry_price`, `exit_price`, `pnl` produces values identical to original
    - **Validates: Requirements 2.1, 2.2, 2.3**
    - **Property 8: CSV Adapter Round-Trip** — for any list of valid TradeRecord objects, writing to CSV and reading back via `adapt_from_csv()` produces identical field values within floating-point tolerance
    - **Validates: Requirements 2.4**
    - Use Hypothesis strategies for generating random valid structured arrays and TradeRecord lists
    - Minimum 100 examples per property via `@settings(max_examples=100)`
    - _Requirements: Req 2.1–2.4_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis_properties.py`
    - **Dependencies**: Tasks 9.1, 9.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_trade_analysis_properties.py -v -k "property_7 or property_8"`
    - **Estimated Complexity**: Medium

  - [x]* 9.5 Write unit tests for adapter edge cases
    - Test `adapt_from_numpy()` with valid TRADE_RECORD_DTYPE → correct TradeRecord list
    - Test `adapt_from_numpy()` with empty array → empty list (Req 2.5)
    - Test `adapt_from_numpy()` with NaN in numeric field → TradeAnalysisError with index (Req 2.6)
    - Test `adapt_from_numpy()` with non-positive price → TradeAnalysisError (Req 2.6)
    - Test `adapt_from_numpy()` with close_prices too short → TradeAnalysisError (Req 2.6)
    - Test `adapt_from_numpy()` with entry_bar >= exit_bar → TradeAnalysisError (Req 2.6)
    - Test `adapt_from_numpy()` with uniform side string → all trades same side
    - Test `adapt_from_numpy()` with per-trade side list → each trade's side set correctly
    - Test `adapt_from_zipline()` delegates correctly to `adapt_from_numpy()`
    - Test `adapt_from_adhoc()` delegates correctly to `adapt_from_numpy()`
    - Test `adapt_from_csv()` with valid CSV → correct TradeRecord list
    - Test `adapt_from_csv()` with empty CSV (header only) → empty list (Req 2.5)
    - Test `adapt_from_csv()` with missing required column → TradeAnalysisError naming column (Req 2.7)
    - Test `adapt_from_csv()` with extra columns → silently ignored (Req 2.4)
    - Test `adapt_from_csv()` with non-existent file → TradeAnalysisError (Req 2.7)
    - Test `adapt_from_csv()` with directory path → TradeAnalysisError (Req 2.7)
    - Test `adapt_from_csv()` with oversized file → TradeAnalysisError (Req 2.7)
    - Test `adapt_from_csv()` with NaN in numeric field → TradeAnalysisError (Req 2.6)
    - _Requirements: Req 2.1–2.7_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis.py`
    - **Dependencies**: Tasks 9.1–9.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_trade_analysis.py -v -k "test_adapt"`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 3
  - Ensure all tests pass: `ruff check src/backtest/trade_analysis.py` & `pytest tests/unit/backtest/test_trade_analysis.py tests/unit/backtest/test_trade_analysis_properties.py -v` and verify 100% pass rate.

- [x] 11. Checkpoint — Adapters complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_trade_analysis.py tests/unit/backtest/test_trade_analysis_properties.py -v`

- [x] 12. Layer 4 — Chart generation and persistence
  - [x] 12.1 Implement `_generate_charts()` and `_write_figure()` in `src/backtest/trade_analysis.py`
    - `_generate_charts()` accepts `records: list[ExcursionRecord]`, `value_mode: str`, `base_name: str`, `histogram_bins: int`, optional `entry_factor: EntryFactorConfig | None`
    - Returns `list[str]` of chart file paths relative to output_dir
    - Skip all chart generation if fewer than 2 qualifying trades — log WARNING (Req 6.8, 7.5)
    - Generate MAE-vs-PnL scatter plot: MAE (selected mode) on x-axis, PnL (percent entry) on y-axis (Req 6.1)
    - Generate MFE-vs-PnL scatter plot: MFE (selected mode) on x-axis, PnL (percent entry) on y-axis (Req 6.2)
    - Generate MAE-vs-MFE joint scatter: MAE on x, MFE on y, color by PnL sign (green=positive, red=zero/negative) — ALWAYS PnL-sign coloring regardless of entry factor (Req 6.3)
    - Overlay linear regression trend line on each scatter: `np.polyfit(x, y, 1)` + `np.corrcoef(x, y)` for R², display slope/intercept/R² in legend rounded to 4 decimal places (Req 6.4)
    - When entry factor configured: color MAE-vs-PnL and MFE-vs-PnL by entry factor value (continuous scale), sort points ascending so higher values on top (Req 6.7)
    - Generate MAE histogram: configurable bins (validated 2–200), vertical mean line annotated to 2 decimal places (Req 7.1, 7.3)
    - Generate MFE histogram: same pattern as MAE (Req 7.2, 7.3)
    - Exclude NaN/Inf from histograms and mean calculation, log WARNING with count (Req 7.6)
    - `_write_figure()` accepts plotly figure and base_name, writes HTML via `write_html()` + PNG via `write_image()` when kaleido available — mirrors `ChartRenderer._write_figure()` pattern
    - If kaleido unavailable → skip PNG, produce HTML only, log WARNING
    - NO `fig.show()` calls — headless rendering only (Req 6.6)
    - All charts rendered using plotly (Req 6.5)
    - _Requirements: Req 6.1–6.8, 7.1–7.7, NFR-4_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Tasks 6.2, 6.5 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: High

  - [x] 12.2 Implement `_persist_json()` in `src/backtest/trade_analysis.py`
    - Accept `result: TradeAnalysisResult`, `strategy_name: str`, `symbol: str`
    - Return `Path` to the written JSON file
    - Write to `research/trade_analysis/{strategy_name}/{symbol}/` (or `output_dir/{strategy_name}/{symbol}/`)
    - Filename: `{strategy_name}_{symbol}_{bar_size}_{UTC_timestamp}.json` with bar_size spaces→underscores, timestamp as `YYYYMMDD_HHMMSS`
    - Atomic write: write to `.tmp` file then `Path.rename()` to final path
    - Create directories with `Path.mkdir(parents=True, exist_ok=True)` (Req 9.5)
    - On failure: clean up `.tmp` file, raise `TradeAnalysisError` (Req 9.7)
    - Serialize via `result.model_dump_json(indent=2)`
    - _Requirements: Req 9.2, 9.5, 9.7_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Medium

  - [x] 12.3 Implement `_persist_sqlite()` in `src/backtest/trade_analysis.py`
    - Accept `result: TradeAnalysisResult`
    - Create `trade_analysis_results` table via `CREATE TABLE IF NOT EXISTS` with schema per design: `run_id` (TEXT PRIMARY KEY), `strategy_name`, `symbol`, `bar_size`, `price_bar_size`, `trade_count`, `qualifying_trade_count`, `mean_mae`, `median_mae`, `mean_mfe`, `median_mfe`, `optimal_stop_distance`, `optimal_target_distance`, `value_mode`, `entry_factor_name`, `created_at`
    - Create index: `CREATE INDEX IF NOT EXISTS idx_ta_strategy ON trade_analysis_results(strategy_name)`
    - INSERT new row per analysis run (append-only, never REPLACE/UPSERT) (Req 9.3)
    - ALL dynamic values use `?` parameterized queries — no string formatting
    - On `sqlite3.Error`: raise `TradeAnalysisError` indicating which output target failed (Req 9.7)
    - Close connection in `finally` block
    - _Requirements: Req 9.3, 9.7_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: Medium

  - [x]* 12.4 Write unit tests for chart generation
    - Test scatter plot generation with ≥2 trades → verify plotly figure has correct traces (x/y data, regression line)
    - Test scatter plot with entry factor → verify continuous color scale applied to MAE-vs-PnL and MFE-vs-PnL
    - Test MAE-vs-MFE scatter always uses PnL-sign coloring regardless of entry factor
    - Test histogram generation → verify plotly figure has bar trace + vertical mean line annotation
    - Test histogram with NaN values → excluded from histogram and mean, WARNING logged (Req 7.6)
    - Test bins outside [2, 200] → TradeAnalysisError (Req 7.7)
    - Test fewer than 2 trades → charts skipped, WARNING logged (Req 6.8, 7.5)
    - Test regression line slope/intercept/R² rounded to 4 decimal places (Req 6.4)
    - Test `_write_figure()` with mock kaleido unavailable → PNG skipped, HTML produced (Req 6.5)
    - Test no `fig.show()` calls (headless) (Req 6.6)
    - _Requirements: Req 6.1–6.8, 7.1–7.7_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis.py`
    - **Dependencies**: Task 12.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_trade_analysis.py -v -k "test_chart or test_histogram or test_write_figure"`
    - **Estimated Complexity**: Medium

  - [x]* 12.5 Write unit tests for JSON and SQLite persistence
    - Test JSON write to tmp_path → file exists, valid JSON, `TradeAnalysisResult` round-trips
    - Test JSON atomic write: verify `.tmp` file cleaned up on success
    - Test JSON write failure (read-only dir) → TradeAnalysisError, no partial `.tmp` remains (Req 9.7)
    - Test JSON filename format: strategy name, symbol, bar size, UTC timestamp
    - Test directory creation with `mkdir(parents=True)` (Req 9.5)
    - Test SQLite INSERT with in-memory SQLite → verify row exists with correct fields
    - Test SQLite parameterized SQL: inspect all SQL strings for `?` placeholders
    - Test SQLite table creation idempotent (call twice)
    - Test SQLite append-only: two analyze() calls produce two rows (Req 9.3)
    - Test SQLite failure on read-only DB → TradeAnalysisError (Req 9.7)
    - Test zero qualifying trades → JSON written with empty records, SQLite row with trade_count=0 (Req 9.6)
    - _Requirements: Req 9.2–9.7_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis.py`
    - **Dependencies**: Tasks 12.2, 12.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_trade_analysis.py -v -k "test_persist or test_json or test_sqlite"`
    - **Estimated Complexity**: Medium

- [x] 13. Verify Layer 4
  - Ensure all tests pass: `ruff check src/backtest/trade_analysis.py` & `pytest tests/unit/backtest/test_trade_analysis.py tests/unit/backtest/test_trade_analysis_properties.py -v` and verify 100% pass rate.

- [x] 14. Checkpoint — Charts and persistence complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_trade_analysis.py tests/unit/backtest/test_trade_analysis_properties.py -v`

- [x] 15. Layer 5 — Full analyzer orchestration
  - [x] 15.1 Implement `analyze()` orchestration method in `src/backtest/trade_analysis.py`
    - Accept all parameters per design signature: `trades`, `price_df`, `bar_size`, `strategy_name`, `symbol`, `value_mode`, `price_bar_size`, `finer_price_df`, `entry_factor`, `histogram_bins`
    - Validate `trades` is non-empty — raise `TradeAnalysisError` (Req 1.7)
    - Validate `value_mode` in `_VALID_VALUE_MODES` — raise `TradeAnalysisError`
    - Validate `histogram_bins` in [2, 200] — raise `TradeAnalysisError` (Req 7.7)
    - Validate `bar_size` in `VALID_BAR_SIZES` — raise `TradeAnalysisError`
    - If `price_bar_size` provided: validate in `VALID_BAR_SIZES`, validate period < backtest bar period (Req 4.5), validate `finer_price_df` coverage or fall back (Req 4.3)
    - Compute `position_size = entry_price × quantity` for trades with `position_size is None` (Req 1.4)
    - If finer resolution: call `_remap_to_finer_resolution()`, run excursion on finer data
    - Otherwise: extract high/low from `price_df`, call `_compute_excursions()` (Req 3.6)
    - If entry factor configured: call `_compute_entry_factors()`, attach values to ExcursionRecords
    - Separate qualifying records from None (skipped trades)
    - Select value array based on `value_mode` from qualifying records
    - Call `_compute_aggregate_stats()` for MAE and MFE arrays
    - Compute optimal stop/target distances as 90th percentile (Req 9.1)
    - If `output_dir` is not None: call `_generate_charts()`, call `_persist_json()`
    - If `registry_db_path` is not None: call `_persist_sqlite()`
    - Build and return `TradeAnalysisResult` with UUID run_id, all metadata, timing
    - Log INFO at completion with total wall-clock time and qualifying trade count
    - Zero qualifying trades → produce result with empty records, NaN stats, still persist (Req 9.6)
    - _Requirements: Req 1.4, 1.7, 3.5, 3.6, 4.1–4.5, 5.4, 7.7, 9.1–9.7_
    - **Files Modified**: `src/backtest/trade_analysis.py`
    - **Dependencies**: Tasks 6.1–6.5, 12.1–12.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/trade_analysis.py`
    - **Estimated Complexity**: High

  - [x]* 15.2 Write property tests for Properties 9–13 (integration properties)
    - **Property 9: Aggregate Statistics Consistency** — for non-empty excursion values, mean equals `sum(values) / count` and median equals `np.median(values)` within floating-point tolerance
    - **Validates: Requirements 9.1**
    - **Property 10: Entry Factor Completeness** — for trades where entry_bar ≥ warmup, entry factor is finite; for trades within warmup, entry factor is NaN/None
    - **Validates: Requirements 8.3, 8.4**
    - **Property 11: Holding Period Inclusivity** — setting bars outside [entry_bar, exit_bar] to extreme values does not affect MAE/MFE
    - **Validates: Requirements 3.5**
    - **Property 12: Percentile Monotonicity** — MAE at Nth percentile ≤ MAE at (N+1)th percentile; same for MFE
    - **Validates: Requirements 9.1**
    - **Property 13: Position Size Default Computation** — when position_size is None, percent_position mode equals `(dollar_excursion / (entry_price × quantity)) × 100`
    - **Validates: Requirements 1.4, 5.3**
    - Use Hypothesis strategies for generating synthetic trade lists and price DataFrames
    - Minimum 100 examples per property via `@settings(max_examples=100)`
    - _Requirements: Req 1.4, 3.5, 5.3, 8.3, 8.4, 9.1_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis_properties.py`
    - **Dependencies**: Task 15.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_trade_analysis_properties.py -v -k "property_9 or property_10 or property_11 or property_12 or property_13"`
    - **Estimated Complexity**: High

  - [x]* 15.3 Write unit tests for full analyze() flow
    - Test full analyze() with synthetic LONG trades → correct excursions, stats, result model
    - Test full analyze() with synthetic SHORT trades → correct side-aware excursions
    - Test full analyze() with mixed LONG/SHORT trades
    - Test analyze() with zero qualifying trades → empty records, NaN stats, JSON+SQLite still persisted (Req 9.6)
    - Test analyze() with single trade → scatter shows single point, no regression line
    - Test analyze() with empty trades list → TradeAnalysisError (Req 1.7)
    - Test analyze() with invalid value_mode → TradeAnalysisError
    - Test analyze() with price_bar_size finer resolution → re-mapped excursions
    - Test analyze() with price_bar_size coarser or equal → TradeAnalysisError (Req 4.5)
    - Test analyze() with price_bar_size unavailable → fallback to backtest bar size (Req 4.3)
    - Test analyze() with entry_factor configured → entry_factor_value populated
    - Test analyze() with output_dir=None → no charts or JSON written
    - Test analyze() with registry_db_path=None → no SQLite written
    - Test result model JSON serialization round-trip
    - _Requirements: Req 1.4, 1.7, 3.1–3.8, 4.1–4.5, 5.1–5.4, 9.1–9.7_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis.py`
    - **Dependencies**: Task 15.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_trade_analysis.py -v -k "test_analyze"`
    - **Estimated Complexity**: High

- [x] 16. Verify Layer 5
  - Ensure all tests pass: `ruff check src/backtest/trade_analysis.py` & `pytest tests/unit/backtest/test_trade_analysis.py tests/unit/backtest/test_trade_analysis_properties.py -v` and verify 100% pass rate.

- [x] 17. Checkpoint — Full analyzer complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_trade_analysis.py tests/unit/backtest/test_trade_analysis_properties.py -v`

- [x] 18. Layer 6 — CLI integration, trade regeneration, and package exports
  - [x] 18.1 Add `_cmd_trade_analysis()` handler and parser entries to `src/cli/research/commands.py`
    - Add `trade-analysis` subparser with arguments per Req 10: `--strategy` (required, `[a-z][a-z0-9_]*` 1–64 chars), `--symbols` (required, via `_parse_symbols_arg()`), `--bar-size` (default `"5 mins"`, validated against `VALID_BAR_SIZES`), `--sec-type` (default `"STK"`, via `_validate_sec_type()`), `--start` (optional, via `_parse_date()`), `--end` (optional, via `_parse_date()`), `--price-bar-size` (optional, validated against `VALID_BAR_SIZES`), `--value-mode` (default `"percent_entry"`, choices: `dollar`, `percent_entry`, `percent_position`), `--bins` (default 30, validated 2–200), `--entry-factor` (optional, validated against `INDICATOR_DISPATCH` keys), `--entry-factor-params` (optional, JSON string)
    - Validate `--strategy` against `^[a-z][a-z0-9_]{0,63}$` BEFORE any DB query — exit code 1 if invalid (Req 10.1)
    - Validate `--start` < `--end` when both provided — exit code 1 if invalid (Req 10.6)
    - Validate `--entry-factor-params` without `--entry-factor` → error exit code 1 (Req 10.4)
    - Validate `--entry-factor-params` JSON parseable → error exit code 1 on malformed JSON (Req 10.5)
    - Validate `--entry-factor-params` is flat `dict[str, int | float]` → error exit code 1 on nested/non-numeric (Req 10.13)
    - Validate `--price-bar-size` period < `--bar-size` period → error exit code 1 (Req 10.12)
    - Trade regeneration flow per Req 11: query `strategies` table for `optimized_parameters` and `metrics_json.bar_size`, load strategy class via `load_strategy_class()`, load OHLCV from ParquetStore, run single-pass backtest via `VectorbtAdapter.execute_vectorized()`, adapt via `adapt_from_numpy()`
    - Determine trade side from strategy `parameter_space` (`short_entry_rules` presence)
    - For each symbol: run analysis, print summary table with trade count, mean/median MAE/MFE, suggested stop/target distances (Req 10.8)
    - On success: print output directory path, exit code 0 (Req 10.9)
    - On strategy not found in registry → error exit code 1 listing available names (Req 10.10)
    - On no price data → error exit code 1 suggesting `research.py download` (Req 10.11)
    - On zero trades → error exit code 1 (Req 11.4)
    - On strategy class load failure → error exit code 1 with reason (Req 11.6)
    - Wire handler into dispatcher in `main()` function
    - Add `_cmd_trade_analysis` to the backward-compatibility re-export block in `research.py` (same `# noqa: F401` pattern as `_cmd_stress_test`, `_cmd_correlation`, etc.)
    - _Requirements: Req 10.1–10.13, 11.1–11.7_
    - **Files Modified**: `src/cli/research/commands.py`, `src/cli/research/parser.py`, `research.py`
    - **Dependencies**: Task 15.1 must be complete
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: High

  - [x] 18.2 Update `src/backtest/__init__.py` with new public exports
    - Add imports from `src.backtest.trade_analysis`: `AggregateStats`, `EntryFactorConfig`, `ExcursionRecord`, `TradeAnalysisResult`, `TradeAnalyzer`, `TradeRecord`, `adapt_from_adhoc`, `adapt_from_csv`, `adapt_from_numpy`, `adapt_from_zipline`
    - Add all names to `__all__` list (maintain alphabetical order)
    - _Requirements: Req 12.3, 12.4_
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Task 15.1 must be complete
    - **Testing Criteria**: `python -c "from src.backtest import __all__; assert __all__ == sorted(__all__); from src.backtest import TradeAnalyzer, TradeRecord, TradeAnalysisResult, ExcursionRecord, AggregateStats, EntryFactorConfig, adapt_from_numpy, adapt_from_zipline, adapt_from_adhoc, adapt_from_csv"`
    - **Estimated Complexity**: Low

  - [x]* 18.3 Write CLI unit tests
    - Test missing `--strategy` → argparse usage error, exit code 2
    - Test invalid strategy name pattern → exit code 1 (Req 10.1)
    - Test missing `--symbols` → argparse usage error, exit code 2
    - Test invalid `--bar-size` → exit code 1 with valid options (Req 10.2)
    - Test invalid `--value-mode` → exit code 1 (Req 10.2)
    - Test `--bins` outside [2, 200] → exit code 1 (Req 10.2)
    - Test `--start` after `--end` → exit code 1 (Req 10.6)
    - Test `--entry-factor-params` without `--entry-factor` → exit code 1 (Req 10.4)
    - Test `--entry-factor-params` malformed JSON → exit code 1 (Req 10.5)
    - Test `--entry-factor-params` with nested objects → exit code 1 (Req 10.13)
    - Test `--entry-factor-params` with string values → exit code 1 (Req 10.13)
    - Test `--entry-factor` invalid name → exit code 1 (Req 10.3)
    - Test `--price-bar-size` coarser than `--bar-size` → exit code 1 (Req 10.12)
    - Test strategy not found in registry → exit code 1 with available names (Req 10.10)
    - Test no price data for symbol → exit code 1 suggesting download (Req 10.11)
    - Test zero trades after backtest → exit code 1 (Req 11.4)
    - Test strategy class load failure → exit code 1 with reason (Req 11.6)
    - Test successful run → exit code 0, summary table printed, output path printed (Req 10.8, 10.9)
    - Test multiple symbols → separate summary per symbol (Req 10.7)
    - _Requirements: Req 10.1–10.13, 11.1–11.7_
    - **Files Modified**: `tests/unit/backtest/test_trade_analysis.py`
    - **Dependencies**: Task 18.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_trade_analysis.py -v -k "test_cli"`
    - **Estimated Complexity**: High

  - [x]* 18.4 Write integration test: full CLI flow with fixture trade data
    - Create synthetic OHLCV price DataFrame and TRADE_RECORD_DTYPE array as fixtures
    - Register a mock strategy in a temporary strategy_registry.sqlite
    - Write fixture OHLCV data to a temporary Parquet store
    - Invoke `_cmd_trade_analysis` with fixture args (strategy, symbol, bar-size, value-mode)
    - Verify: exit code 0, `trade_analysis_results` row exists in DB, JSON file created, chart files created
    - Verify: summary table output contains expected trade count and MAE/MFE values
    - Verify: running analysis twice produces two SQLite rows (append-only)
    - _Requirements: Req 9.2, 9.3, 10.7–10.9, 12.7_
    - **Files Modified**: `tests/integration/backtest_pipeline/test_trade_analysis_integration.py`
    - **Dependencies**: Tasks 18.1, 18.2 must be complete
    - **Testing Criteria**: `pytest tests/integration/backtest_pipeline/test_trade_analysis_integration.py -v`
    - **Estimated Complexity**: High

- [x] 19. Verify Layer 6
  - Ensure all tests pass: `ruff check src/backtest/trade_analysis.py src/backtest/__init__.py src/cli/research/commands.py` & `pytest tests/unit/backtest/test_trade_analysis.py tests/unit/backtest/test_trade_analysis_properties.py tests/integration/backtest_pipeline/test_trade_analysis_integration.py -v` and verify 100% pass rate.

- [x] 20. Final checkpoint — Full lint and test suite
  - Ensure all tests pass: `ruff check src/backtest/ src/core/errors.py src/cli/research/commands.py` & `pytest tests/unit/backtest/test_trade_analysis.py tests/unit/backtest/test_trade_analysis_properties.py tests/integration/backtest_pipeline/test_trade_analysis_integration.py -v`
  - Verify all 13 correctness properties pass
  - Verify pre-existing test suite is unaffected: `pytest tests/ -x --ignore=tests/unit/backtest/test_trade_analysis.py --ignore=tests/unit/backtest/test_trade_analysis_properties.py --ignore=tests/integration/backtest_pipeline/test_trade_analysis_integration.py -q`
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate the 13 universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All logging uses `logging.getLogger(__name__)` with domain extra `{"domain": "[SYSTEM.DATA]"}` (Req 12.5)
- `TradeAnalyzer` is a plain class — no ABC, no inheritance, no plugin discovery
- `TradeAnalyzer` follows the `MonteCarloSimulator` constructor-injection pattern: `registry_db_path` and `output_dir` are optional — pass `None` to skip persistence/charts
- `INDICATOR_DISPATCH` is a module-level static dict — resolution via `eval()`/`exec()`/`compile()` is prohibited per `tech_constraints.md` §3 (Req 8.7)
- Indicator imports from `src/indicators/core` are at module level since `INDICATOR_DISPATCH` references the function objects
- `DataFrameAdapter.extract()` is used for all DataFrame-to-array boundary crossings per `contracts.md` §3 (Req 8.2)
- `BAR_PERIOD_SECONDS`, `VALID_BAR_SIZES`, `BAR_SIZE_MINUTES` imported from `src/core/const` — no private copies (Req 12.6)
- NaN handling uses the tolerant approach (design D-3): `np.nanmin`/`np.nanmax` skip individual NaN bars; trade skipped only if ALL bars in holding period are NaN (NFR-2)
- All excursion computation uses `numpy.float64` per `tech_constraints.md` §1 (signal/indicator layer) (NFR-2)
- ALL SQL uses `?` parameterized queries — no string formatting or concatenation
- Chart files saved as both PNG (when kaleido available) and HTML — mirrors `ChartRenderer._write_figure()` pattern
- JSON persistence uses atomic write (`.tmp` then rename) to prevent partial files (Req 9.7)
- SQLite persistence is append-only: each `analyze()` call inserts a NEW row (Req 9.3)
- `adapt_from_zipline()` and `adapt_from_adhoc()` delegate to `adapt_from_numpy()` — same `TRADE_RECORD_DTYPE` source format
- CSV adapter enforces safety constraints: regular file check, 100 MB size cap, header validation before full read (Req 2.7)
- The feature is purely additive — no modification to any pre-existing module behavior (Req 12.3, 12.7)
- Trade regeneration in CLI follows the same pattern as `MonteCarloSimulator`'s `_regenerate_trade_data()` and `StressTestRunner._load_strategy_params()` + `_execute_simulation()`
- All file paths use `pathlib.Path` for cross-platform compatibility (NFR-4)

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.3"] },
    { "id": 1, "tasks": ["3.1"] },
    { "id": 2, "tasks": ["3.2", "3.4"] },
    { "id": 3, "tasks": ["3.3"] },
    { "id": 4, "tasks": ["3.5"] },
    { "id": 5, "tasks": ["6.1", "9.1"] },
    { "id": 6, "tasks": ["6.2", "6.3", "6.4", "6.5", "9.2", "9.3"] },
    { "id": 7, "tasks": ["6.6", "6.7", "9.4", "9.5"] },
    { "id": 8, "tasks": ["12.1", "12.2", "12.3"] },
    { "id": 9, "tasks": ["12.4", "12.5"] },
    { "id": 10, "tasks": ["15.1"] },
    { "id": 11, "tasks": ["15.2", "15.3"] },
    { "id": 12, "tasks": ["18.1", "18.2"] },
    { "id": 13, "tasks": ["18.3"] },
    { "id": 14, "tasks": ["18.4"] }
  ]
}
```

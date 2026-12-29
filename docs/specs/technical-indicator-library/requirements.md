# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---------------|-----------|--------------------------|
| product.md | PRIMARY | TI-01 through TI-07, DA-02 (min_warmup_bars) |
| system_standards.md | PRIMARY | Section 3 (Data Interface Boundary), Section 2 (OOP — pure functions, no side effects) |
| strategy_generation.md | PRIMARY | Section 1 (Indicator Isolation — pure functions only, DataFrameAdapter routing) |
| structure.md | PRIMARY | src/indicators/ module layout, isolation rules, `__all__` exports |
| tech.md | SECONDARY | Numeric precision (float64 for signal layer), import security denylist |
| spec_phase_issues.md | SECONDARY | Issue #11 (`_atr()` helper resolution) |
| risk_management.md | NOT APPLICABLE | No risk gate interaction at indicator level |
| execution_safety.md | NOT APPLICABLE | No order/execution interaction |
| data_integrity.md | NOT APPLICABLE | No data ingestion at indicator level |
| ibkr_market_data.md | NOT APPLICABLE | No market data interaction |

---

## Spec Phase Issues Cross-Reference

| Issue # | Description | Resolution Status |
|---------|-------------|-------------------|
| #11 | `_atr()` helper method not defined in strategy example | **RESOLVED** — This feature provides `atr()` as a public function in `src/indicators/core.py`. Strategies call `from src.indicators.core import atr` instead of implementing private helpers. The `_atr()` reference in `strategy_generation.md` is replaced by the indicator library's canonical export. |

All other spec_phase_issues (#1–#10, #12–#15) do not intersect with the Technical Indicator Library — they concern live execution, gateway, capital allocation, and backtesting infrastructure that this feature does not touch.

---

## Introduction

The Technical Indicator Library provides a centralized, high-performance collection of stateless pure functions for computing standard technical analysis indicators. All functions accept 1-D `np.ndarray` (dtype `float64`) and return 1-D `np.ndarray` (dtype `float64`). A `DataFrameAdapter` provides the sole sanctioned boundary for extracting columns from `pd.DataFrame` to arrays. A `custom.py` module defines a formal Protocol for user-defined indicators.

---

## Glossary

- **Indicator_Library**: The `src/indicators/` Python package containing `core.py`, `adapter.py`, `custom.py`, and `__init__.py`
- **Indicator_Function**: A stateless pure function accepting `np.ndarray` (1-D float64) and returning `np.ndarray` (1-D float64)
- **DataFrameAdapter**: A static utility class in `src/indicators/adapter.py` that extracts named DataFrame columns as contiguous float64 arrays
- **Custom_Indicator**: A user-defined indicator function conforming to the `IndicatorProtocol` defined in `custom.py`
- **Warmup_Period**: The number of leading array positions that contain `np.nan` because the indicator requires a lookback window before producing valid values
- **Lookback**: The minimum number of input data points an indicator needs to produce its first valid (non-NaN) output
- **Session_Start_Indices**: An integer array marking positions in a price/volume array where intra-session VWAP resets occur

---

## Requirements

### Requirement 1: Pure Function Indicator Interface

**User Story:** As a strategy developer, I want all indicators to be stateless pure functions with a canonical NumPy interface, so that I can use them in both vectorized backtesting and event-driven live execution without side effects.

#### Acceptance Criteria

1. THE Indicator_Library SHALL expose all indicator computations as module-level functions (not methods on class instances)
2. WHEN an Indicator_Function is called, THE Indicator_Function SHALL accept one or more `np.ndarray` parameters (1-D, dtype float64) and return a single `np.ndarray` (1-D, dtype float64) or a tuple of `np.ndarray` for multi-output indicators (MACD, Bollinger Bands, Stochastic)
3. THE Indicator_Function SHALL produce no side effects: no I/O, no logging, no mutation of input arrays, no access to global state
4. THE Indicator_Function SHALL NOT import `pandas`, `src.live`, `src.backtest`, or `src.data`
5. WHEN called with identical inputs, THE Indicator_Function SHALL return a strictly byte-identical output in all cases — no exceptions for floating-point precision variance or non-deterministic code paths are permitted (determinism)
6. THE Indicator_Library SHALL declare `__all__` in `src/indicators/__init__.py` listing all public exports
7. WHEN an Indicator_Function receives an invalid period parameter (negative, zero, or non-integer), THE Indicator_Function SHALL raise a `ValueError` or `TypeError` immediately without modifying any state

### Requirement 2: DataFrameAdapter — Extraction Boundary

**User Story:** As a strategy developer, I want a single adapter that extracts DataFrame columns as contiguous NumPy arrays, so that all indicator inputs are consistent and I never pass pandas types directly to indicator functions.

#### Acceptance Criteria

1. THE DataFrameAdapter SHALL provide a static `extract(df: pd.DataFrame, column: str) -> np.ndarray` method
2. WHEN `extract()` is called with a valid column name, THE DataFrameAdapter SHALL return a 1-D contiguous float64 array via `np.ascontiguousarray()` that is an independent copy not sharing memory with the source DataFrame
3. IF the requested column does not exist in the DataFrame, THEN THE DataFrameAdapter SHALL raise a `KeyError` with a message indicating the missing column name and the available columns
4. IF the requested column contains values that cannot be coerced to float64, THEN THE DataFrameAdapter SHALL raise exclusively a `TypeError` (no other exception type) with a message indicating the column name and its actual dtype — internal error handling MUST NOT allow a different exception type to escape
5. WHEN `extract()` is called on a column containing NaN values, THE DataFrameAdapter SHALL preserve NaN values in their corresponding positions in the returned array without substitution or removal
6. THE DataFrameAdapter SHALL perform extraction only — no reassembly of results back into DataFrames
7. THE DataFrameAdapter SHALL be the sole sanctioned boundary between `pd.DataFrame` and `np.ndarray` for indicator computation

### Requirement 3: NaN Warmup Convention

**User Story:** As a strategy developer, I want indicators to return `np.nan` for positions where insufficient lookback data exists, so that I can rely on a consistent warmup convention without special-casing each indicator.

#### Acceptance Criteria

1. WHEN an Indicator_Function is called with an input array of length N and a lookback period P (where P >= 1), THE Indicator_Function SHALL return an `np.ndarray` of dtype `float64` and length N with the first (P-1) positions set to `np.nan` and valid computed values starting at index (P-1)
2. IF the input array length N is less than the lookback period P, THEN THE Indicator_Function SHALL return an all-NaN `np.ndarray` of dtype `float64` and length N
3. THE Indicator_Function SHALL preserve the input array length in all cases — output length equals input length
4. WHEN an Indicator_Function accepts multiple lookback parameters (e.g., fast_period and slow_period), THE Indicator_Function SHALL use the maximum effective lookback across all parameters to determine the NaN warmup region
5. IF the input array contains `np.nan` values within the non-warmup region, THEN THE Indicator_Function SHALL propagate `np.nan` to all subsequent output positions that depend on the NaN input value

### Requirement 4: Core Indicator Set — SMA

**User Story:** As a strategy developer, I want a Simple Moving Average function, so that I can compute arithmetic mean over a rolling window.

#### Acceptance Criteria

1. WHEN `sma(data, period)` is called with a 1-D `np.ndarray` of dtype `float64` and an integer `period` where `period >= 1` and `period <= len(data)`, THE Indicator_Library SHALL return a 1-D `np.ndarray` of dtype `float64` of the same length as `data` containing the arithmetic mean over a rolling window of size `period`
2. THE `sma` function SHALL return `NaN` for the first `(period - 1)` positions of the output array
3. IF `period < 1`, THEN THE `sma` function SHALL raise a `ValueError`
4. IF `period > len(data)`, THEN THE `sma` function SHALL return an array of the same length as `data` filled entirely with `NaN`
5. IF `data` contains `NaN` values, THEN THE `sma` function SHALL propagate `NaN` into any output window that includes a `NaN` input element
6. THE `sma` function SHALL produce results equivalent to a naive loop implementation within a floating-point tolerance of 1e-10 for all valid inputs

### Requirement 5: Core Indicator Set — EMA

**User Story:** As a strategy developer, I want an Exponential Moving Average function, so that I can compute a smoothing average that weights recent data more heavily.

#### Acceptance Criteria

1. WHEN `ema(data, period)` is called with a 1-D `np.ndarray` of dtype `float64` and an integer `period` in the range 2 to 2000 inclusive, THE Indicator_Library SHALL return a 1-D `np.ndarray` of dtype `float64` with the same length as `data`, containing the exponential moving average computed with multiplier `alpha = 2 / (period + 1)`
2. THE `ema` function SHALL use the simple arithmetic mean of the first `period` values of `data` as the initial EMA seed value at index position `period - 1`
3. THE `ema` function SHALL return NaN for the first `(period - 1)` positions (indices 0 through `period - 2`)
4. THE `ema` function SHALL satisfy the recurrence `ema[i] = data[i] * alpha + ema[i-1] * (1 - alpha)` where `alpha = 2 / (period + 1)` for every index `i` from `period` to `len(data) - 1`
5. IF `data` contains fewer than `period` elements, THEN THE `ema` function SHALL return an array of the same length as `data` filled entirely with NaN values

### Requirement 6: Core Indicator Set — RSI

**User Story:** As a strategy developer, I want a Relative Strength Index function, so that I can identify overbought/oversold conditions.

#### Acceptance Criteria

1. WHEN `rsi(data, period)` is called with a 1-D `np.ndarray` of dtype `float64` and an integer `period >= 2`, THE Indicator_Library SHALL compute the RSI using Wilder's smoothing method (exponential moving average of gains and losses with alpha = 1/period)
2. THE `rsi` function SHALL return a 1-D `np.ndarray` of dtype `float64` with the same length as `data`, containing values in the range [0.0, 100.0] for all non-NaN positions
3. THE `rsi` function SHALL return NaN for the first `period` positions (one extra for the diff operation)
4. WHEN all price changes in the smoothing window are gains (no losses), THE `rsi` function SHALL return 100.0
5. WHEN all price changes in the smoothing window are losses (no gains), THE `rsi` function SHALL return 0.0
6. IF `data` contains fewer than `period + 1` elements, THEN THE `rsi` function SHALL return an all-NaN array of the same length

### Requirement 7: Core Indicator Set — MACD

**User Story:** As a strategy developer, I want a MACD function that returns the MACD line, signal line, and histogram, so that I can identify trend direction and momentum.

#### Acceptance Criteria

1. WHEN `macd(data, fast_period, slow_period, signal_period)` is called with valid parameters, THE Indicator_Library SHALL return a tuple of three `np.ndarray` (dtype float64) arrays: `(macd_line, signal_line, histogram)`, each of the same length as the input `data` array
2. THE `macd_line` SHALL equal `EMA(data, fast_period) - EMA(data, slow_period)`
3. THE `signal_line` SHALL equal `EMA(macd_line, signal_period)` computed only over the non-NaN positions of the macd_line
4. THE `histogram` SHALL equal `macd_line - signal_line`
5. THE `macd` function SHALL return NaN for positions where any component is undefined (warmup = `slow_period + signal_period - 2`)
6. IF `fast_period >= slow_period`, or any period is less than 2, THEN THE Indicator_Library SHALL raise a `ValueError` indicating the invalid parameter

### Requirement 8: Core Indicator Set — Bollinger Bands

**User Story:** As a strategy developer, I want a Bollinger Bands function that returns upper, middle, and lower bands, so that I can identify volatility and mean-reversion opportunities.

#### Acceptance Criteria

1. WHEN `bollinger_bands(data, period, num_std)` is called, THE Indicator_Library SHALL return a tuple of three arrays: `(upper_band, middle_band, lower_band)` where `period` is a positive integer >= 2 and `num_std` is a non-negative float representing the standard deviation multiplier
2. THE `middle_band` SHALL equal the SMA of `data` over `period`
3. THE `upper_band` SHALL equal `middle_band + num_std * rolling_std` where `rolling_std` is the population standard deviation (ddof=0) of `data` computed over the same rolling window of size `period`
4. THE `lower_band` SHALL equal `middle_band - num_std * rolling_std` where `rolling_std` uses the same population standard deviation (ddof=0) as criterion 3
5. THE `bollinger_bands` function SHALL return NaN for the first `(period - 1)` positions in all three output arrays
6. FOR ALL non-NaN positions, THE upper_band SHALL be greater than or equal to the middle_band, and the middle_band SHALL be greater than or equal to the lower_band
7. IF `num_std` is zero, THEN THE Indicator_Library SHALL return all three bands equal to the middle_band (bands collapse to SMA)
8. IF `period` is less than 2, THEN THE Indicator_Library SHALL raise a `ValueError`

### Requirement 9: Core Indicator Set — ATR

**User Story:** As a strategy developer, I want an Average True Range function, so that I can measure volatility for dynamic stop-loss and position sizing.

#### Acceptance Criteria

1. WHEN `atr(high, low, close, period)` is called with valid inputs, THE Indicator_Library SHALL compute the Average True Range using Wilder's smoothing where the initial ATR at index `period` equals the simple mean of the first `period` True Range values, and each subsequent ATR equals `ATR[i-1] * (period - 1) / period + TR[i] / period`
2. THE `atr` function SHALL accept three separate `np.ndarray` (1-D float64) arrays (high, low, close) of equal length plus an integer period parameter with a minimum value of 1
3. THE True Range for each bar at index `i` (where `i >= 1`) SHALL equal `max(high[i] - low[i], abs(high[i] - close[i-1]), abs(low[i] - close[i-1]))`, and for index 0 SHALL equal `high[0] - low[0]`
4. THE `atr` function SHALL return a `np.ndarray` (1-D float64) of the same length as the input arrays, containing NaN for the first `period - 1` positions (indices 0 through period - 2)
5. IF any input array has a different length than the others, or if period is less than 1, THEN THE `atr` function SHALL raise a `ValueError`
6. FOR ALL non-NaN positions in the output array, THE ATR value SHALL be non-negative

### Requirement 10: Core Indicator Set — ADX

**User Story:** As a strategy developer, I want an Average Directional Index function, so that I can measure trend strength regardless of direction.

#### Acceptance Criteria

1. WHEN `adx(high, low, close, period)` is called, THE Indicator_Library SHALL compute the ADX by: (a) calculating Plus Directional Movement (+DM) as `max(high[i] - high[i-1], 0)` when `high[i] - high[i-1] > low[i-1] - low[i]`, else 0; (b) calculating Minus Directional Movement (-DM) as `max(low[i-1] - low[i], 0)` when `low[i-1] - low[i] > high[i] - high[i-1]`, else 0; (c) smoothing +DM, -DM, and True Range over `period` using Wilder's smoothing; (d) computing +DI and -DI as `(smoothed_DM / smoothed_TR) * 100`; (e) computing DX as `abs(+DI - -DI) / (+DI + -DI) * 100`; (f) smoothing DX over `period` using Wilder's smoothing to produce ADX
2. THE `adx` function SHALL return a single 1-D float64 array of the same length as the input arrays, with values in the range [0.0, 100.0] for all non-NaN positions
3. THE `adx` function SHALL accept three separate 1-D float64 arrays (high, low, close) of equal length plus an integer `period` parameter with a minimum value of 2
4. THE `adx` function SHALL return NaN for the first `(2 * period - 1)` positions where insufficient data exists to complete both smoothing passes
5. IF the input arrays have different lengths, THEN THE Indicator_Library SHALL raise a `ValueError` indicating the length mismatch
6. IF `+DI + -DI` equals zero at a given position (no directional movement), THEN THE Indicator_Library SHALL set DX to 0.0 for that position

### Requirement 11: Core Indicator Set — Stochastic Oscillator

**User Story:** As a strategy developer, I want a Stochastic Oscillator function, so that I can identify momentum and potential reversals via %K and %D lines.

#### Acceptance Criteria

1. WHEN `stochastic(high, low, close, k_period, d_period)` is called with 1-D `np.ndarray` (dtype float64) inputs of equal length and integer periods where `k_period >= 1` and `d_period >= 1`, THE Indicator_Library SHALL return a tuple of two 1-D `np.ndarray` (dtype float64) arrays `(percent_k, percent_d)` each of the same length as the input arrays
2. THE `percent_k` SHALL equal `((close - lowest_low) / (highest_high - lowest_low)) * 100` over the `k_period` window, where `lowest_low` is the minimum of `low` over the trailing `k_period` bars and `highest_high` is the maximum of `high` over the trailing `k_period` bars
3. THE `percent_d` SHALL equal the SMA of `percent_k` over `d_period`
4. THE Indicator_Library SHALL set `percent_k` to NaN for the first `k_period - 1` positions and `percent_d` to NaN for the first `k_period + d_period - 2` positions where insufficient data exists for computation
5. THE `percent_k` and `percent_d` arrays SHALL contain values exclusively in the range [0.0, 100.0] at all non-NaN positions
6. IF `highest_high` equals `lowest_low` for a given window (zero range), THEN THE Indicator_Library SHALL return 50.0 for that `percent_k` position
7. IF `k_period < 1` or `d_period < 1`, THEN THE Indicator_Library SHALL raise a `ValueError` indicating the invalid period parameter

### Requirement 12: Core Indicator Set — VWAP

**User Story:** As a strategy developer, I want a Volume-Weighted Average Price function that supports intra-session resets, so that I can compute anchored VWAP for intraday strategies.

#### Acceptance Criteria

1. WHEN `vwap(price, volume, session_start_indices)` is called, THE Indicator_Library SHALL compute the cumulative volume-weighted average price, resetting at each session boundary
2. THE `session_start_indices` parameter SHALL be a 1-D integer array marking array positions where new sessions begin (index 0 is implicitly a session start even if not included in the array)
3. THE VWAP at position `i` SHALL equal `cumulative_sum(price * volume) / cumulative_sum(volume)` since the most recent session start — this formula is a universal invariant that MUST hold at every non-NaN position whenever the function is invoked
4. IF volume is zero at a position AND a previous VWAP value exists within the same session, THEN THE Indicator_Library SHALL carry forward the previous VWAP value for that position
5. IF volume is zero at the first position of a session (no previous VWAP), THEN THE Indicator_Library SHALL return NaN for that position
6. THE `vwap` function SHALL be fully vectorized (no Python loops over array elements)
7. IF `session_start_indices` is empty or None, THEN THE Indicator_Library SHALL treat the entire array as one session
8. IF `price` and `volume` arrays have different lengths, THEN THE Indicator_Library SHALL raise a `ValueError`
9. IF any value in `session_start_indices` is negative or >= `len(price)`, THEN THE Indicator_Library SHALL raise a `ValueError` indicating the out-of-bounds index

### Requirement 13: Core Indicator Set — OBV

**User Story:** As a strategy developer, I want an On-Balance Volume function, so that I can track cumulative volume flow as a leading indicator of price movement.

#### Acceptance Criteria

1. WHEN `obv(close, volume)` is called with two 1-D `np.ndarray` (dtype float64) arrays of equal length, THE Indicator_Library SHALL return a 1-D `np.ndarray` (dtype float64) of the same length containing the cumulative On-Balance Volume
2. WHEN `close[i] > close[i-1]`, THE Indicator_Library SHALL add `volume[i]` to the running OBV total
3. WHEN `close[i] < close[i-1]`, THE Indicator_Library SHALL subtract `volume[i]` from the running OBV total
4. WHEN `close[i] == close[i-1]`, THE Indicator_Library SHALL leave OBV unchanged (OBV[i] = OBV[i-1])
5. THE first position (index 0) SHALL have OBV equal to `volume[0]` since no prior bar exists for comparison
6. IF `close` and `volume` arrays have different lengths, THEN THE Indicator_Library SHALL raise a `ValueError`
7. IF either input array is empty (length 0), THEN THE Indicator_Library SHALL return an empty `np.ndarray` (dtype float64, length 0)

### Requirement 14: Custom Indicator Protocol

**User Story:** As a strategy developer, I want a formal Protocol that defines the contract for user-defined indicators, so that custom indicators integrate through the same interface as built-in ones.

#### Acceptance Criteria

1. THE Indicator_Library SHALL define an `IndicatorProtocol` in `src/indicators/custom.py` using `typing.Protocol`, specifying that conforming callables accept a 1-D `np.ndarray` of dtype `float64` and return a 1-D `np.ndarray` of dtype `float64`
2. THE `IndicatorProtocol` SHALL require a `__call__` signature accepting `np.ndarray` and returning `np.ndarray`, where the returned array has the same length as the input array
3. THE `custom.py` module SHALL provide a `validate_custom_indicator(fn)` function that verifies a callable conforms to the protocol at runtime by invoking `fn` with a synthetic 1-D `float64` test array of 100 elements and checking that the result is a 1-D `np.ndarray` of dtype `float64` with length equal to the input length and that the original input array is not mutated
4. IF a custom indicator violates the protocol (returns a non-ndarray type, returns an array with dtype other than float64, mutates the input array, or returns an array whose length differs from the input length), THEN THE `validate_custom_indicator` function SHALL raise a `TypeError` immediately with a message indicating which specific violation was detected — length mismatches are never tolerated regardless of indicator semantics
5. IF a custom indicator raises an unhandled exception during the validation probe call, THEN THE `validate_custom_indicator` function SHALL raise a `TypeError` with a message indicating that the callable failed execution during validation

### Requirement 15: Module Isolation & Import Boundaries

**User Story:** As a system architect, I want the indicator library to have zero coupling to live execution, backtesting, or data ingestion modules, so that it remains a pure computation leaf dependency.

#### Acceptance Criteria

1. THE Indicator_Library SHALL NOT import from `src.live`, `src.backtest`, or `src.data`
2. THE Indicator_Library SHALL restrict imports in `core.py` and `custom.py` to: `numpy`, Python standard library modules (`math`, `typing`, `dataclasses`, `functools`), and optionally `src.core` for shared type aliases only
3. THE `src/indicators/adapter.py` SHALL be the only file in the package that imports `pandas`; all files in the package (`core.py`, `custom.py`, `adapter.py`) MAY import `numpy`
4. THE Indicator_Library SHALL declare `__all__` in `__init__.py` exposing: all indicator functions defined in `core.py`, the `DataFrameAdapter` class from `adapter.py`, and the `IndicatorProtocol` from `custom.py`

### Requirement 16: GPU-Acceleration Interface Readiness

**User Story:** As a system architect, I want the indicator interface to permit future CuPy array substitution without code changes, so that GPU acceleration can be added later without refactoring.

#### Acceptance Criteria

1. THE Indicator_Function signatures SHALL use `np.ndarray` type annotations but SHALL NOT contain `isinstance` checks against specific array types (e.g., `isinstance(data, np.ndarray)`) or any runtime type guard that would reject a CuPy array input
2. THE Indicator_Library SHALL NOT perform explicit dtype enforcement via `isinstance` checks — all array operations SHALL use duck-typed method calls and operators (arithmetic, indexing, slicing, comparison) that both NumPy and CuPy arrays support
3. WHERE the implementation uses NumPy-specific array construction functions that do not take an existing array as input (e.g., `np.full`, `np.empty`, `np.zeros`, `np.ones`), THE Indicator_Library SHALL instead use the corresponding `_like` variant (e.g., `np.full_like`, `np.empty_like`, `np.zeros_like`) referencing an input array to preserve array backend compatibility
4. THE Indicator_Library SHALL NOT call `np.asarray` coercion that forces conversion to a host NumPy array on inputs

---

## Non-Functional Requirements

### NFR-1: Performance

1. THE Indicator_Library SHALL compute SMA on a 10,000-element array in under 1 millisecond on commodity hardware (single-threaded)
2. THE Indicator_Library SHALL avoid Python-level loops over array elements — all core computations SHALL use vectorized NumPy operations

### NFR-2: Numeric Precision

1. THE Indicator_Library SHALL use float64 precision for all intermediate calculations (per tech.md §1 signal layer rules)
2. THE Indicator_Library SHALL produce results within 1e-10 relative tolerance of reference implementations for known-output test cases

### NFR-3: Memory Efficiency

1. THE Indicator_Library SHALL NOT create unnecessary intermediate array copies — use in-place operations where safe (without mutating inputs)
2. THE DataFrameAdapter SHALL use `np.ascontiguousarray()` to ensure cache-friendly memory layout for downstream computation

### NFR-4: Testability

1. THE Indicator_Library SHALL support property-based testing via Hypothesis (generating random valid arrays and verifying invariants)
2. THE Indicator_Library SHALL support known-output fixture tests comparing against manually computed reference values
3. THE Indicator_Library SHALL include reference oracle tests that compare outputs against `pandas-ta` (dev-only dependency) to verify numerical equivalence within 1e-10 tolerance for indicators where pandas-ta provides a matching implementation

---

## Edge Cases & Failure Modes

| Edge Case | Expected Behavior |
|-----------|-------------------|
| Empty input array (length 0) | Return empty array of same shape |
| Input shorter than lookback period | Return all-NaN array of same length |
| Input contains NaN values | NaN propagates naturally through arithmetic (IEEE 754) |
| Input contains Inf values | Inf propagates naturally; indicators do not reject Inf |
| All-constant input (zero variance) | SMA = constant; std = 0; Bollinger bands collapse to SMA; Stochastic = 50.0 |
| Single-element input | Return NaN (insufficient lookback for any indicator with period > 1) |
| Very large period (period > input length) | Return all-NaN array |
| Negative period parameter | Raise `ValueError` immediately |
| Zero period parameter | Raise `ValueError` immediately |
| Non-integer period parameter | Raise `TypeError` immediately |
| Volume array with all zeros (VWAP) | Carry forward previous VWAP; if no previous value, return NaN |
| session_start_indices empty (VWAP) | Treat entire array as one session |
| Mismatched array lengths (multi-array indicators) | Raise `ValueError` immediately |

---

## Acceptance Criteria (Summary — Binary Pass/Fail)

| # | Criterion | Pass Condition |
|---|-----------|----------------|
| AC-01 | All 10 indicators implemented as pure functions | Each function: no side effects, deterministic, accepts ndarray, returns ndarray |
| AC-02 | DataFrameAdapter.extract() works correctly | Extracts named column as contiguous float64; raises KeyError for missing; raises TypeError for non-numeric |
| AC-03 | NaN warmup convention consistent | Every indicator returns NaN for warmup positions; output length = input length |
| AC-04 | Short input graceful degradation | Input shorter than lookback → all-NaN array of same length |
| AC-05 | No pandas imports in core.py | `grep -r "import pandas" src/indicators/core.py` returns zero matches |
| AC-06 | No forbidden module imports | No imports from src.live, src.backtest, src.data in any indicators/ file |
| AC-07 | `__all__` declared in __init__.py | All public exports listed |
| AC-08 | IndicatorProtocol defined and validate function works | Custom indicator validation catches non-conforming callables |
| AC-09 | Known-output verification tests pass | Each indicator has at least one test with manually verified expected output |
| AC-10 | Hypothesis property-based tests pass | Round-trip and invariant properties hold for generated inputs |
| AC-11 | VWAP session reset works correctly | VWAP resets cumulative calculation at each session_start_index |
| AC-12 | ATR resolves spec_phase_issue #11 | Strategies can `from src.indicators.core import atr` — no private helpers needed |
| AC-13 | Reference oracle tests pass against pandas-ta | All indicators with pandas-ta equivalents produce matching output within 1e-10 tolerance |
